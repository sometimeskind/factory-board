"""A Matrix client that acts as the board's bot, `@factory` (homelab#4066).

The bot is an application service's user: every request sends the service's token as the
bearer and names the bot in the `user_id` query parameter. There is no login and no device.
The settings are `ServerSettings.matrix` (factory_board/config.py); without them the board
has no client, and `client_for` answers None. The token is read from its file for each
request: while there is none, a call fails as `no-token` and no request is made.

The calls sit behind `Matrix`, a protocol, so a caller's tests can hand it a double. Their one
caller is the sender of the incident rooms (factory_board/rooms.py). No call reads a message.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Protocol, cast
from urllib.parse import quote

import httpx

from factory_board.config import MATRIX_TOKEN_FILE_VAR, MatrixSettings, ServerSettings

log = logging.getLogger(__name__)

CLIENT_API = "/_matrix/client/v3"
HTTP_TIMEOUT_SECONDS = 10.0
# In a room's `m.room.create` event: which room of the board's it is. Room creation has no
# transaction ID, so this is how a room is found again whose creation got no answer.
KEY_FIELD = "io.github.sometimeskind.factory_board.key"

# In a message to the Operations room: what it tells, for the daemon that reads the room
# (homelab#4820, its contract): an object with its `kind`, and an `item` and a `cause` where
# they apply.
EVENT_FIELD = "id.prins.event"

_ERRCODE = re.compile(r"[A-Z][A-Z0-9_]{0,63}")


class MatrixError(Exception):
    """Synapse could not be reached, refused a call, or answered with something unreadable.

    `code` is the reason as a short name: Synapse's error code, `http-<status>` without one,
    or `timeout`, `unreachable`, `bad-answer` or `no-token`. `status` is None when no answer
    came.
    """

    def __init__(
        self,
        message: str,
        code: str,
        status: int | None = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status = status
        # How long Synapse asked the caller to wait, in seconds.
        self.retry_after = retry_after

    @property
    def outage(self) -> bool:
        """Whether the next call would fail as this one did, whatever it asks for."""
        return self.status is None or self.status in (401, 429) or self.status >= 500


class Matrix(Protocol):
    """What the board does in Matrix as its bot."""

    async def whoami(self) -> str:
        """The user ID Synapse takes the calls for."""
        ...

    async def create_room(self, name: str, key: str, space: str | None = None) -> str:
        """A new private room with this name, marked with `key`, the operator invited; in
        `space` when one is given. Answers the room's ID."""
        ...

    async def create_space(self, name: str, key: str) -> str:
        """A new private Space, as `create_room` makes a room."""
        ...

    async def joined_rooms(self) -> list[str]:
        """The rooms the bot is in, Spaces included."""
        ...

    async def key_of(self, room: str) -> str | None:
        """The key a room was made with, or None for a room the bot did not make."""
        ...

    async def ensure_invited(self, room: str) -> None:
        """Invites the operator to a room they are neither in nor invited to."""
        ...

    async def add_to_space(self, space: str, room: str) -> str:
        """Lists `room` as a child of `space`. Answers the state event's ID."""
        ...

    async def room_of(self, alias: str) -> str | None:
        """The ID of the room an alias names, or None for an alias that names none."""
        ...

    async def maker_of(self, room: str) -> str | None:
        """The user ID of the account that made a room the bot is in."""
        ...

    async def send(
        self,
        room: str,
        txn_id: str,
        text: str,
        *,
        notice: bool = False,
        thread: str | None = None,
        event: dict[str, str] | None = None,
    ) -> str:
        """Sends `text` to `room` as a plain message: an `m.text`, or an `m.notice`, which
        pushes nothing, and in the thread under the event `thread` when one is given. `event`
        goes along as the content's `EVENT_FIELD`. The caller's transaction ID makes a retry
        the same message. Answers the event's ID."""
        ...


def _segment(value: str) -> str:
    """One path segment: a room ID holds `!` and `:`, an event type dots."""
    return quote(value, safe="")


class MatrixClient:
    """`Matrix` over httpx. The caller owns the httpx client and closes it."""

    def __init__(self, http: httpx.AsyncClient, settings: MatrixSettings, invitee: str) -> None:
        self._http = http
        self._settings = settings
        self._invitee = invitee

    @property
    def invitee(self) -> str:
        """Whom a new room invites: the operator."""
        return self._invitee

    async def _call(
        self,
        what: str,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        query: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        token = self._settings.token()
        if token is None:
            raise MatrixError(f"{what}: the token file holds no token", "no-token")
        try:
            response = await self._http.request(
                method,
                f"{self._settings.url}{CLIENT_API}{path}",
                params={**(query or {}), "user_id": self._settings.user_id},
                headers={"Authorization": f"Bearer {token}"},
                json=body,
                timeout=HTTP_TIMEOUT_SECONDS,
            )
        except httpx.HTTPError as exc:
            code = "timeout" if isinstance(exc, httpx.TimeoutException) else "unreachable"
            raise MatrixError(f"{what}: Synapse could not be reached", code) from exc
        try:
            answer: object = response.json()
        except ValueError:
            answer = None
        document = cast(dict[str, Any], answer) if isinstance(answer, dict) else None
        if response.is_error:
            status = response.status_code
            errcode = document.get("errcode") if document is not None else None
            known = isinstance(errcode, str) and _ERRCODE.fullmatch(errcode) is not None
            wait = document.get("retry_after_ms") if document is not None else None
            raise MatrixError(
                f"{what}: Synapse answered {status}" + (f" {errcode}" if known else ""),
                cast(str, errcode) if known else f"http-{status}",
                status,
                wait / 1000 if isinstance(wait, int | float) and wait > 0 else None,
            )
        if document is None:
            raise MatrixError(
                f"{what}: Synapse's answer is not a JSON object", "bad-answer", response.status_code
            )
        return document

    @staticmethod
    def _text(what: str, document: dict[str, Any], name: str) -> str:
        value = document.get(name)
        if not isinstance(value, str) or not value:
            raise MatrixError(f"{what}: Synapse's answer has no {name}", "bad-answer", 200)
        return value

    async def whoami(self) -> str:
        answer = await self._call("whoami", "GET", "/account/whoami")
        return self._text("whoami", answer, "user_id")

    async def _create(self, what: str, name: str, content: dict[str, Any], **more: Any) -> str:
        body: dict[str, Any] = {
            "name": name,
            "preset": "private_chat",
            "visibility": "private",
            "invite": [self._invitee],
            "creation_content": content,
            **more,
        }
        return self._text(what, await self._call(what, "POST", "/createRoom", body), "room_id")

    async def create_room(self, name: str, key: str, space: str | None = None) -> str:
        if space is None:
            return await self._create("create_room", name, {KEY_FIELD: key})
        parent = {
            "type": "m.space.parent",
            "state_key": space,
            "content": {"via": [self._settings.server_name], "canonical": True},
        }
        return await self._create("create_room", name, {KEY_FIELD: key}, initial_state=[parent])

    async def create_space(self, name: str, key: str) -> str:
        return await self._create("create_space", name, {KEY_FIELD: key, "type": "m.space"})

    async def joined_rooms(self) -> list[str]:
        answer = await self._call("joined_rooms", "GET", "/joined_rooms")
        rooms: object = answer.get("joined_rooms")
        if not isinstance(rooms, list):
            raise MatrixError(
                "joined_rooms: Synapse's answer has no joined_rooms", "bad-answer", 200
            )
        return [room for room in cast(list[object], rooms) if isinstance(room, str)]

    async def key_of(self, room: str) -> str | None:
        # The whole event: its sender is who made the room, and a local user can make one with
        # any content and put the bot in it.
        path = f"/rooms/{_segment(room)}/state/m.room.create/"
        event = await self._call("key_of", "GET", path, query={"format": "event"})
        content: object = event.get("content")
        if event.get("sender") != self._settings.user_id or not isinstance(content, dict):
            return None
        key = cast(dict[str, object], content).get(KEY_FIELD)
        return key if isinstance(key, str) else None

    async def ensure_invited(self, room: str) -> None:
        member = f"/rooms/{_segment(room)}/state/m.room.member/{_segment(self._invitee)}"
        try:
            membership = (await self._call("ensure_invited", "GET", member)).get("membership")
        except MatrixError as exc:
            if exc.status != 404:
                raise
            membership = None
        if membership not in ("join", "invite"):
            path = f"/rooms/{_segment(room)}/invite"
            await self._call("ensure_invited", "POST", path, {"user_id": self._invitee})

    async def add_to_space(self, space: str, room: str) -> str:
        path = f"/rooms/{_segment(space)}/state/m.space.child/{_segment(room)}"
        answer = await self._call(
            "add_to_space", "PUT", path, {"via": [self._settings.server_name]}
        )
        return self._text("add_to_space", answer, "event_id")

    async def room_of(self, alias: str) -> str | None:
        try:
            answer = await self._call("room_of", "GET", f"/directory/room/{_segment(alias)}")
        except MatrixError as exc:
            if exc.status != 404:
                raise
            return None
        return self._text("room_of", answer, "room_id")

    async def maker_of(self, room: str) -> str | None:
        # The event's sender, as for `key_of`: what its content says anybody can write.
        path = f"/rooms/{_segment(room)}/state/m.room.create/"
        event = await self._call("maker_of", "GET", path, query={"format": "event"})
        sender: object = event.get("sender")
        return sender if isinstance(sender, str) else None

    async def send(
        self,
        room: str,
        txn_id: str,
        text: str,
        *,
        notice: bool = False,
        thread: str | None = None,
        event: dict[str, str] | None = None,
    ) -> str:
        if not txn_id:
            raise ValueError("a send needs a transaction ID")
        content: dict[str, Any] = {"msgtype": "m.notice" if notice else "m.text", "body": text}
        if event is not None:
            content[EVENT_FIELD] = event
        if thread is not None:
            # `thread` is the thread's root. A client without threads shows a reply to it.
            content["m.relates_to"] = {
                "rel_type": "m.thread",
                "event_id": thread,
                "is_falling_back": True,
                "m.in_reply_to": {"event_id": thread},
            }
        path = f"/rooms/{_segment(room)}/send/m.room.message/{_segment(txn_id)}"
        return self._text("send", await self._call("send", "PUT", path, content), "event_id")


def client_for(settings: ServerSettings, http: httpx.AsyncClient) -> MatrixClient | None:
    """The board's Matrix client over `http`, or None without the Matrix settings. A token file
    that holds no token is logged and stops nothing: the client reads it for each call."""
    invitee = settings.matrix_operator()
    if settings.matrix is None or invitee is None:
        return None
    if settings.matrix.token() is None:
        log.error(
            "%s is missing, empty or unreadable: posts to Matrix wait until it holds a token",
            MATRIX_TOKEN_FILE_VAR,
        )
    return MatrixClient(http, settings.matrix, invitee)
