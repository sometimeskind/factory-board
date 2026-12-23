"""The sender of the incident rooms (homelab#4063): it takes the posts the board queued
(migrations/0036_matrix_outbox.sql) and writes them to Matrix as the bot.

It is one task beside the server, started only when Matrix is configured, and shares nothing
with the callers that queue a post: the Alertmanager hook and a run's close write a row and
are done, whatever Matrix does.

- **One post at a time**, over every process there is: the database leases one row, and the
  posts of a room go in the order they were queued.
- **A room per alert group**, in the `Incidents` Space, made with the group's first post. Its
  ID is recorded before the post is sent. Creating a room can't be repeated safely, as a send
  can, so each room carries its key: before one is made, the rooms the bot is in and the board
  has no record of are looked through for it, which finds a room whose creation got no answer.
- **A failed try** is tried again after 30 seconds, then twice as long each time to 30
  minutes, for a day. When Synapse is down or refuses the bot altogether, or the board has no
  token, the pass ends: at most one try goes out every POLL_SECONDS however many posts wait.
- **A new page invites the operator again** when they have left the group's room. No other post
  does, and an invite that fails costs the page nothing.
- **A room Synapse no longer serves** is made again, once per post.

Nothing here reads a message.
"""

from __future__ import annotations

import asyncio
import logging

from factory_board.matrix import Matrix, MatrixError
from factory_board.store import Caller, RoomPost, Store, Tier

log = logging.getLogger(__name__)

CALLER = Caller(Tier.PROCESS, "process:matrix")
SPACE_KEY = "space:incidents"
SPACE_NAME = "Incidents"

POLL_SECONDS = 5.0
# After an error that is not Matrix's: the database is away, or a bug.
ERROR_SECONDS = 30.0
# How long one try may take, all its calls together, and how long its lease runs. The try ends
# well before the lease, so two never overlap.
TRY_SECONDS = 60.0
LEASE_SECONDS = 120
# How much of a try the invite before a page may take.
INVITE_SECONDS = 20.0
MAX_WAIT_SECONDS = 1800.0


class RoomSender:
    def __init__(self, store: Store, matrix: Matrix) -> None:
        self._store = store
        self._matrix = matrix

    async def run(self) -> None:
        """Send what is due, for as long as the server runs."""
        log.info("the Matrix sender started")
        while True:
            try:
                wait = await self.send_due()
            except Exception:
                log.exception("the Matrix sender failed")
                wait = ERROR_SECONDS
            await asyncio.sleep(max(wait, POLL_SECONDS))

    async def send_due(self) -> float:
        """One pass: every post that is due, until none is or Synapse is out. Answers how many
        seconds Synapse asked to be left alone, 0 for none."""
        while (post := await self._store.take_post(CALLER, LEASE_SECONDS)) is not None:
            try:
                async with asyncio.timeout(TRY_SECONDS):
                    await self._deliver(post)
            except Exception as exc:
                failure = exc if isinstance(exc, MatrixError) else None
                if failure is not None:
                    code = failure.code
                elif isinstance(exc, TimeoutError):
                    code = "timeout"
                else:
                    log.exception("a post could not be tried")
                    code = "internal"
                wait = None if failure is None else failure.retry_after
                await self._store.post_failed(CALLER, post, code, wait)
                log.warning(
                    "[MATRIX] post=%s room=%s verb=failed attempt=%s reason=%s",
                    post.id,
                    post.room_key,
                    post.attempt,
                    code,
                )
                if failure is None or failure.outage:
                    return min(wait or 0.0, MAX_WAIT_SECONDS)
            else:
                await self._store.post_sent(CALLER, post)
                log.info(
                    "[MATRIX] post=%s room=%s verb=sent attempt=%s",
                    post.id,
                    post.room_key,
                    post.attempt,
                )
        return 0.0

    async def _deliver(self, post: RoomPost) -> None:
        room = post.room_id
        if room is None:
            room = await self._open_room(post)
        elif post.kind == "page":
            await self._invite(post, room)
        try:
            await self._matrix.send(room, post.txn_id, post.body)
        except MatrixError as exc:
            if not await self._forgotten(post, post.room_key, room, exc):
                raise
            room = await self._open_room(post)
            await self._matrix.send(room, post.txn_id, post.body)

    async def _invite(self, post: RoomPost, room: str) -> None:
        """Invites the operator to a room they have left, before the page is sent to it, so
        that it reaches them. Whatever goes wrong is logged, and the page is sent."""
        try:
            async with asyncio.timeout(INVITE_SECONDS):
                await self._matrix.ensure_invited(room)
        except (MatrixError, TimeoutError) as exc:
            log.warning(
                "[MATRIX] post=%s room=%s verb=invite-failed attempt=%s reason=%s",
                post.id,
                post.room_key,
                post.attempt,
                exc.code if isinstance(exc, MatrixError) else "timeout",
            )

    async def _open_room(self, post: RoomPost) -> str:
        """The room of the post's group, made or found, listed in the Space and recorded."""
        space = await self._open_space()
        room = await self._find(post.room_key)
        if room is None:
            room = await self._matrix.create_room(post.room_name, post.room_key, space)
        # Before the record: a try that ends in between finds the room and does this again.
        try:
            await self._matrix.add_to_space(space, room)
        except MatrixError as exc:
            if not await self._forgotten(post, SPACE_KEY, space, exc):
                raise
            await self._matrix.add_to_space(await self._open_space(), room)
        await self._store.room_made(CALLER, post.room_key, room)
        return room

    async def _open_space(self) -> str:
        recorded = (await self._store.rooms(CALLER)).get(SPACE_KEY)
        if recorded is not None:
            return recorded
        space = await self._find(SPACE_KEY)
        if space is None:
            space = await self._matrix.create_space(SPACE_NAME, SPACE_KEY)
        await self._store.room_made(CALLER, SPACE_KEY, space)
        return space

    async def _find(self, key: str) -> str | None:
        """The room that was made for a key and never recorded, if there is one."""
        known = (await self._store.rooms(CALLER)).values()
        for room in await self._matrix.joined_rooms():
            if room not in known and await self._matrix.key_of(room) == key:
                # Synapse may have been stopped before it invited anybody.
                await self._matrix.ensure_invited(room)
                return room
        return None

    async def _forgotten(self, post: RoomPost, key: str, room: str, exc: MatrixError) -> bool:
        """Whether a refused call may mean the room is gone, and the board forgot it. If it is
        not (Synapse answers the same 403 to a bot it refuses), `_find` finds it again."""
        if exc.status not in (403, 404):
            return False
        return await self._store.room_gone(CALLER, post, key, room)
