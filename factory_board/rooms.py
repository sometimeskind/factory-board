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

With the Operations room configured (homelab#4822, `OperationsRoom` in config.py) every post goes
to that one room instead, and no room is made, invited to or looked for by its key:

- **The room is another bot's.** Before each post its alias is resolved, and the board checks that
  it is in the room and that the configured bot made it. Until all three hold, the posts wait under
  the retries above, with a reason that says which one does not.
- **A page, a run's close and a postmortem's link** go to the main timeline. Every other post is a
  notice in its page's thread, or in the main timeline when that page was never sent there. Each
  carries what it tells in a field of its own (`EVENT_FIELD` in matrix.py), for the daemon that
  reads the room.
- **Decisions are posted too** (homelab#4901, migrations/0060_operations_decisions.sql). Each pass
  first has the database queue what the room is owed: a post for each decision the operator can
  act on, and a notice in its thread once it closed. An error there costs the other posts nothing.
- **The factory's stops are posted too** (homelab#4902, migrations/0061_operations_stops.sql): a
  pause and its resume, and a gate, each in the main timeline, and a notice in the gate's thread
  once a run starts.
- **So is what became of an answer** (homelab#4901, migrations/0063_operations_answers.sql), a
  notice in its decision's thread. The reader (factory_board/answers.py) queues it.
- **And an answer a session proposes** (homelab#4969, migrations/0064_operations_proposals.sql), a
  notice in its decision's thread. The session's tool `propose_answer` queues it.

Nothing here reads a message.
"""

from __future__ import annotations

import asyncio
import logging

from factory_board.config import OperationsRoom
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

# The kinds of event that go in a thread, as a notice: a page's (migrations/0058), a decision's
# (migrations/0060, 0063 and 0064) and a gate's (migrations/0061).
IN_THREAD = frozenset(
    {"incident-update", "decision-closed", "answer-result", "answer-proposal", "gate-open"}
)
# Why a post waits for the Operations room, as the metric's `reason`: its alias names no room,
# the board is not in that room, or another account than the configured bot made it.
NO_ROOM = "operations-room-missing"
NOT_IN_ROOM = "operations-room-not-joined"
WRONG_MAKER = "operations-room-wrong-maker"


async def operations_room(matrix: Matrix, operations: OperationsRoom) -> str:
    """The Operations room's ID, looked up for each use: the alias may come to name another room.
    A room that is not right yet is an outage: every other call would fail as this one."""
    room = await matrix.room_of(operations.alias)
    if room is None:
        raise MatrixError("the Operations room's alias names no room", NO_ROOM)
    if room not in await matrix.joined_rooms():
        raise MatrixError("the board is not in the Operations room", NOT_IN_ROOM)
    if await matrix.maker_of(room) != operations.maker:
        raise MatrixError("another account made the Operations room", WRONG_MAKER)
    return room


class RoomSender:
    def __init__(
        self, store: Store, matrix: Matrix, operations: OperationsRoom | None = None
    ) -> None:
        self._store = store
        self._matrix = matrix
        self._operations = operations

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
        operations = self._operations is not None
        if operations:
            await self._queue_decisions()
        while (
            post := await self._store.take_post(CALLER, LEASE_SECONDS, operations=operations)
        ) is not None:
            try:
                async with asyncio.timeout(TRY_SECONDS):
                    if self._operations is None:
                        event, room = await self._deliver(post)
                    else:
                        event, room = await self._deliver_to(self._operations, post)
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
                await self._store.post_sent(CALLER, post, event, room)
                log.info(
                    "[MATRIX] post=%s room=%s verb=sent attempt=%s",
                    post.id,
                    post.room_key,
                    post.attempt,
                )
        return 0.0

    async def _queue_decisions(self) -> None:
        """Queue what the room is owed about the decisions. Whatever goes wrong is logged, and
        the pass goes on: a page never waits on a decision. The next pass tries again."""
        try:
            queued = await self._store.queue_decisions(CALLER)
        except Exception:
            log.exception("the posts about the decisions could not be queued")
        else:
            if queued:
                log.info("[MATRIX] verb=queued-decisions posts=%s", queued)

    async def _deliver_to(self, operations: OperationsRoom, post: RoomPost) -> tuple[str, str]:
        """Sends a post to the Operations room. Answers the message's event and the room's ID."""
        room = await operations_room(self._matrix, operations)
        event, head = await self._store.post_place(CALLER, post, room)
        threaded = event["kind"] in IN_THREAD
        sent = await self._matrix.send(
            room,
            post.txn_id,
            post.body,
            notice=threaded,
            thread=head if threaded else None,
            event=event,
        )
        return sent, room

    async def _deliver(self, post: RoomPost) -> tuple[str, str]:
        """Sends a post to its group's room. Answers the message's event and the room's ID."""
        room = post.room_id
        if room is None:
            room = await self._open_room(post)
        elif post.kind == "page":
            await self._invite(post, room)
        try:
            return await self._matrix.send(room, post.txn_id, post.body), room
        except MatrixError as exc:
            if not await self._forgotten(post, post.room_key, room, exc):
                raise
            room = await self._open_room(post)
            return await self._matrix.send(room, post.txn_id, post.body), room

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
