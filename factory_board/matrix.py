"""A Matrix client that acts as the board's bot, `@factory` (homelab#4066).

The bot is an application service's user: every request sends the service's token as the
bearer and names the bot in the `user_id` query parameter. There is no login and no device.
The settings are `ServerSettings.matrix` (factory_board/config.py); without them the board
has no client, and `client_for` answers None.

The calls sit behind `Matrix`, a protocol, so a caller's tests can hand it a double. Nothing
calls the client yet.
"""

from __future__ import annotations

from typing import Any, Protocol, cast
from urllib.parse import quote

import httpx

from factory_board.config import MatrixSettings, ServerSettings

CLIENT_API = "/_matrix/client/v3"
HTTP_TIMEOUT_SECONDS = 10.0


class MatrixError(Exception):
    """Synapse could not be reached, refused a call, or answered with something unreadable."""


class Matrix(Protocol):
    """What the board does in Matrix as its bot."""

    async def whoami(self) -> str:
        """The user ID Synapse takes the calls for."""
        ...

    async def create_room(self, name: str, space: str | None = None) -> str:
        """A new private room with this name, the operator invited; in `space` when one is
        given. Answers the room's ID."""
        ...

    async def add_to_space(self, space: str, room: str) -> str:
        """Lists `room` as a child of `space`. Answers the state event's ID."""
        ...

    async def send(self, room: str, txn_id: str, text: str) -> str:
        """Sends `text` to `room` as a plain message. The caller's transaction ID makes a
        retry the same message. Answers the event's ID."""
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
        self, what: str, method: str, path: str, body: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        try:
            response = await self._http.request(
                method,
                f"{self._settings.url}{CLIENT_API}{path}",
                params={"user_id": self._settings.user_id},
                headers={"Authorization": f"Bearer {self._settings.token}"},
                json=body,
                timeout=HTTP_TIMEOUT_SECONDS,
            )
        except httpx.HTTPError as exc:
            raise MatrixError(f"{what}: Synapse could not be reached") from exc
        try:
            answer: object = response.json()
        except ValueError:
            answer = None
        document = cast(dict[str, Any], answer) if isinstance(answer, dict) else None
        if response.is_error:
            errcode = document.get("errcode") if document is not None else None
            code = f" {errcode}" if isinstance(errcode, str) else ""
            raise MatrixError(f"{what}: Synapse answered {response.status_code}{code}")
        if document is None:
            raise MatrixError(f"{what}: Synapse's answer is not a JSON object")
        return document

    @staticmethod
    def _text(what: str, document: dict[str, Any], name: str) -> str:
        value = document.get(name)
        if not isinstance(value, str) or not value:
            raise MatrixError(f"{what}: Synapse's answer has no {name}")
        return value

    async def whoami(self) -> str:
        answer = await self._call("whoami", "GET", "/account/whoami")
        return self._text("whoami", answer, "user_id")

    async def create_room(self, name: str, space: str | None = None) -> str:
        body: dict[str, Any] = {
            "name": name,
            "preset": "private_chat",
            "visibility": "private",
            "invite": [self._invitee],
        }
        if space is not None:
            body["initial_state"] = [
                {
                    "type": "m.space.parent",
                    "state_key": space,
                    "content": {"via": [self._settings.server_name], "canonical": True},
                }
            ]
        answer = await self._call("create_room", "POST", "/createRoom", body)
        return self._text("create_room", answer, "room_id")

    async def add_to_space(self, space: str, room: str) -> str:
        path = f"/rooms/{_segment(space)}/state/m.space.child/{_segment(room)}"
        answer = await self._call(
            "add_to_space", "PUT", path, {"via": [self._settings.server_name]}
        )
        return self._text("add_to_space", answer, "event_id")

    async def send(self, room: str, txn_id: str, text: str) -> str:
        if not txn_id:
            raise ValueError("a send needs a transaction ID")
        path = f"/rooms/{_segment(room)}/send/m.room.message/{_segment(txn_id)}"
        answer = await self._call("send", "PUT", path, {"msgtype": "m.text", "body": text})
        return self._text("send", answer, "event_id")


def client_for(settings: ServerSettings, http: httpx.AsyncClient) -> MatrixClient | None:
    """The board's Matrix client over `http`, or None without the Matrix settings."""
    invitee = settings.matrix_operator()
    if settings.matrix is None or invitee is None:
        return None
    return MatrixClient(http, settings.matrix, invitee)
