"""The Matrix client: each call's method, path, bearer, `user_id` and body.

Synapse is an httpx.MockTransport that records each request. Every token, ID and name here
is invented.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest
from test_config import SERVER_ENV

from factory_board.config import MatrixSettings, ServerSettings
from factory_board.matrix import (
    KEY_FIELD,
    Matrix,
    MatrixClient,
    MatrixError,
    Message,
    Read,
    client_for,
)

TOKEN = "as-token-for-tests"
BOT = "@factory:example.test"
INVITEE = "@olive:example.test"
ROOM = "!room:example.test"
SPACE = "!space:example.test"
API = "/_matrix/client/v3"
KEY = "alert:0123456789abcdef"
# The IDs as one path segment each, their `!` and `:` percent-encoded.
ROOM_SEGMENT = "%21room%3Aexample.test"
SPACE_SEGMENT = "%21space%3Aexample.test"


@dataclass
class Synapse:
    """A stand-in for Synapse: it records each request and answers `status` with `body`."""

    status: int = 200
    body: Any = None
    requests: list[httpx.Request] = field(default_factory=list[httpx.Request])

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if isinstance(self.body, bytes):
            return httpx.Response(self.status, content=self.body)
        return httpx.Response(self.status, json=self.body)

    def only(self) -> httpx.Request:
        assert len(self.requests) == 1
        return self.requests[0]


@pytest.fixture
def synapse() -> Synapse:
    return Synapse()


@pytest.fixture
def token_file(tmp_path: Path) -> Path:
    path = tmp_path / "as_token"
    path.write_text(f"{TOKEN}\n")
    return path


@pytest.fixture
def settings(token_file: Path) -> MatrixSettings:
    return MatrixSettings(url="http://synapse.example.test", user_id=BOT, token_file=token_file)


@pytest.fixture
async def matrix(synapse: Synapse, settings: MatrixSettings) -> AsyncIterator[MatrixClient]:
    async with httpx.AsyncClient(transport=httpx.MockTransport(synapse)) as http:
        yield MatrixClient(http, settings, INVITEE)


def assert_as_bot(request: httpx.Request) -> None:
    """Every call goes to the configured Synapse, with the bot's token and the bot named."""
    assert request.url.scheme == "http"
    assert request.url.host == "synapse.example.test"
    assert request.headers["authorization"] == f"Bearer {TOKEN}"
    assert request.url.params.get_list("user_id") == [BOT]


def raw_path(request: httpx.Request) -> str:
    """The path as it went on the wire, still percent-encoded."""
    return request.url.raw_path.decode().partition("?")[0]


def body(request: httpx.Request) -> Any:
    return json.loads(request.content) if request.content else None


async def test_whoami(matrix: MatrixClient, synapse: Synapse) -> None:
    synapse.body = {"user_id": BOT}
    assert await matrix.whoami() == BOT
    request = synapse.only()
    assert_as_bot(request)
    assert request.method == "GET"
    assert raw_path(request) == f"{API}/account/whoami"
    assert body(request) is None


async def test_create_room_invites_the_operator(matrix: MatrixClient, synapse: Synapse) -> None:
    synapse.body = {"room_id": ROOM}
    assert await matrix.create_room("An incident", KEY) == ROOM
    request = synapse.only()
    assert_as_bot(request)
    assert request.method == "POST"
    assert raw_path(request) == f"{API}/createRoom"
    assert body(request) == {
        "name": "An incident",
        "preset": "private_chat",
        "visibility": "private",
        "invite": [INVITEE],
        "creation_content": {KEY_FIELD: KEY},
    }


async def test_create_room_in_a_space(matrix: MatrixClient, synapse: Synapse) -> None:
    synapse.body = {"room_id": ROOM}
    assert await matrix.create_room("An incident", KEY, space=SPACE) == ROOM
    request = synapse.only()
    assert_as_bot(request)
    assert request.method == "POST"
    assert raw_path(request) == f"{API}/createRoom"
    assert body(request) == {
        "name": "An incident",
        "preset": "private_chat",
        "visibility": "private",
        "invite": [INVITEE],
        "creation_content": {KEY_FIELD: KEY},
        "initial_state": [
            {
                "type": "m.space.parent",
                "state_key": SPACE,
                "content": {"via": ["example.test"], "canonical": True},
            }
        ],
    }


async def test_create_space(matrix: MatrixClient, synapse: Synapse) -> None:
    synapse.body = {"room_id": SPACE}
    assert await matrix.create_space("Incidents", "space:incidents") == SPACE
    request = synapse.only()
    assert_as_bot(request)
    assert raw_path(request) == f"{API}/createRoom"
    assert body(request) == {
        "name": "Incidents",
        "preset": "private_chat",
        "visibility": "private",
        "invite": [INVITEE],
        "creation_content": {KEY_FIELD: "space:incidents", "type": "m.space"},
    }


async def test_joined_rooms(matrix: MatrixClient, synapse: Synapse) -> None:
    synapse.body = {"joined_rooms": [SPACE, ROOM]}
    assert await matrix.joined_rooms() == [SPACE, ROOM]
    request = synapse.only()
    assert_as_bot(request)
    assert (request.method, raw_path(request)) == ("GET", f"{API}/joined_rooms")


@pytest.mark.parametrize(
    ("event", "key"),
    [
        ({"sender": BOT, "content": {KEY_FIELD: KEY, "room_version": "12"}}, KEY),
        ({"sender": BOT, "content": {"room_version": "12"}}, None),
        ({"sender": BOT}, None),
        # A room somebody else made says nothing about the board's.
        ({"sender": "@mallory:example.test", "content": {KEY_FIELD: KEY}}, None),
    ],
)
async def test_the_key_of_a_room_the_bot_made(
    matrix: MatrixClient, synapse: Synapse, event: dict[str, Any], key: str | None
) -> None:
    synapse.body = event
    assert await matrix.key_of(ROOM) == key
    request = synapse.only()
    assert_as_bot(request)
    assert request.method == "GET"
    assert raw_path(request) == f"{API}/rooms/{ROOM_SEGMENT}/state/m.room.create/"
    assert request.url.params["format"] == "event"


@pytest.mark.parametrize(
    ("status", "answer", "invited"),
    [
        (200, {"membership": "join"}, False),
        (200, {"membership": "invite"}, False),
        (200, {"membership": "leave"}, True),
        (404, {"errcode": "M_NOT_FOUND"}, True),
    ],
)
async def test_the_operator_is_invited_once(
    settings: MatrixSettings, status: int, answer: dict[str, Any], invited: bool
) -> None:
    requests: list[httpx.Request] = []

    def synapse(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.method == "GET":
            return httpx.Response(status, json=answer)
        return httpx.Response(200, json={})

    async with httpx.AsyncClient(transport=httpx.MockTransport(synapse)) as http:
        await MatrixClient(http, settings, INVITEE).ensure_invited(ROOM)
    for request in requests:
        assert_as_bot(request)
    member = f"{API}/rooms/{ROOM_SEGMENT}/state/m.room.member/%40olive%3Aexample.test"
    assert raw_path(requests[0]) == member
    posts = [(raw_path(r), body(r)) for r in requests[1:]]
    assert posts == (
        [(f"{API}/rooms/{ROOM_SEGMENT}/invite", {"user_id": INVITEE})] if invited else []
    )


async def test_add_to_space(matrix: MatrixClient, synapse: Synapse) -> None:
    synapse.body = {"event_id": "$child"}
    assert await matrix.add_to_space(SPACE, ROOM) == "$child"
    request = synapse.only()
    assert_as_bot(request)
    assert request.method == "PUT"
    assert raw_path(request) == f"{API}/rooms/{SPACE_SEGMENT}/state/m.space.child/{ROOM_SEGMENT}"
    assert request.url.path == f"{API}/rooms/{SPACE}/state/m.space.child/{ROOM}"
    assert body(request) == {"via": ["example.test"]}


async def test_send_puts_under_the_caller_s_transaction_id(
    matrix: MatrixClient, synapse: Synapse
) -> None:
    synapse.body = {"event_id": "$message"}
    assert await matrix.send(ROOM, "txn-1", "The page fired.") == "$message"
    # A retry with the same transaction ID is the same request: Synapse keeps one message.
    assert await matrix.send(ROOM, "txn-1", "The page fired.") == "$message"
    first, again = synapse.requests
    for request in (first, again):
        assert_as_bot(request)
        assert request.method == "PUT"
        assert raw_path(request) == f"{API}/rooms/{ROOM_SEGMENT}/send/m.room.message/txn-1"
        assert body(request) == {"msgtype": "m.text", "body": "The page fired."}


async def test_send_a_notice_in_a_thread(matrix: MatrixClient, synapse: Synapse) -> None:
    synapse.body = {"event_id": "$message"}
    await matrix.send(ROOM, "txn-1", "It fired again.", notice=True, thread="$page")
    assert body(synapse.only()) == {
        "msgtype": "m.notice",
        "body": "It fired again.",
        "m.relates_to": {
            "rel_type": "m.thread",
            "event_id": "$page",
            "is_falling_back": True,
            "m.in_reply_to": {"event_id": "$page"},
        },
    }


async def test_send_an_event_s_field(matrix: MatrixClient, synapse: Synapse) -> None:
    synapse.body = {"event_id": "$message"}
    event = {"kind": "incident-start", "item": "aaaaaaaa"}
    await matrix.send(ROOM, "txn-1", "The page fired.", event=event)
    assert body(synapse.only()) == {
        "msgtype": "m.text",
        "body": "The page fired.",
        "id.prins.event": {"kind": "incident-start", "item": "aaaaaaaa"},
    }


async def test_the_room_an_alias_names(matrix: MatrixClient, synapse: Synapse) -> None:
    synapse.body = {"room_id": ROOM, "servers": ["example.test"]}
    assert await matrix.room_of("#operations:example.test") == ROOM
    request = synapse.only()
    assert_as_bot(request)
    assert request.method == "GET"
    assert raw_path(request) == f"{API}/directory/room/%23operations%3Aexample.test"


async def test_an_alias_that_names_no_room_is_none_and_a_refusal_an_error(
    matrix: MatrixClient, synapse: Synapse
) -> None:
    synapse.status = 404
    synapse.body = {"errcode": "M_NOT_FOUND"}
    assert await matrix.room_of("#operations:example.test") is None
    synapse.status = 403
    synapse.body = {"errcode": "M_FORBIDDEN"}
    with pytest.raises(MatrixError, match=r"^room_of: Synapse answered 403 M_FORBIDDEN$"):
        await matrix.room_of("#operations:example.test")


async def test_the_maker_of_a_room_is_its_create_event_s_sender(
    matrix: MatrixClient, synapse: Synapse
) -> None:
    synapse.body = {"sender": "@pilot:example.test", "content": {"creator": BOT}}
    assert await matrix.maker_of(ROOM) == "@pilot:example.test"
    request = synapse.only()
    assert_as_bot(request)
    assert request.method == "GET"
    assert raw_path(request) == f"{API}/rooms/{ROOM_SEGMENT}/state/m.room.create/"
    assert request.url.params["format"] == "event"


async def test_the_end_of_a_room(matrix: MatrixClient, synapse: Synapse) -> None:
    synapse.body = {"chunk": [{"event_id": "$last"}], "start": "t9", "end": "t8"}
    assert await matrix.end_of(ROOM) == "t9"
    request = synapse.only()
    assert_as_bot(request)
    assert (request.method, raw_path(request)) == ("GET", f"{API}/rooms/{ROOM_SEGMENT}/messages")
    assert request.url.params["dir"] == "b"
    assert "from" not in request.url.params


def wrote(text: str = "1", /, **content: Any) -> dict[str, Any]:
    """A text message of the operator's, as Synapse hands it out."""
    return {
        "type": "m.room.message",
        "event_id": "$written",
        "sender": INVITEE,
        "content": {"msgtype": "m.text", "body": text} | content,
    }


REPLY = {"m.in_reply_to": {"event_id": "$decision"}}
THREAD = {
    "rel_type": "m.thread",
    "event_id": "$decision",
    "is_falling_back": True,
    "m.in_reply_to": {"event_id": "$another"},
}
# A reply to one message of the thread, as a client with threads sends it.
IN_THREAD = THREAD | {"is_falling_back": False}
UNFLAGGED = {name: value for name, value in THREAD.items() if name != "is_falling_back"}
QUOTED = f"> <{BOT}> Decision\n> 1. cool it\n\n2"


def about_decision(text: str, replied_to: str | None) -> Message:
    """The message read from a text to do with the decision."""
    return Message("$written", INVITEE, text, "$decision", replied_to)


@pytest.mark.parametrize(
    ("event", "message"),
    [
        (wrote(), Message("$written", INVITEE, "1")),
        (wrote(**{"m.relates_to": REPLY}), about_decision("1", "$decision")),
        # The thread's root, and not the message a client without threads shows it under, which
        # nobody chose to reply to.
        (wrote(**{"m.relates_to": THREAD}), about_decision("1", None)),
        (wrote(**{"m.relates_to": THREAD | {"is_falling_back": "no"}}), about_decision("1", None)),
        # A reply in the thread is to the message it names. Left out, the flag is false.
        (wrote(**{"m.relates_to": IN_THREAD}), about_decision("1", "$another")),
        (wrote(**{"m.relates_to": UNFLAGGED}), about_decision("1", "$another")),
        # The quoted message some clients put before a reply is no part of its text.
        (wrote(QUOTED, **{"m.relates_to": REPLY}), about_decision("2", "$decision")),
        (wrote(QUOTED), Message("$written", INVITEE, QUOTED)),
        # An edit, a notice, a file, and things no client should write.
        (wrote(**{"m.relates_to": {"rel_type": "m.replace", "event_id": "$decision"}}), None),
        (wrote(msgtype="m.notice"), None),
        (wrote(msgtype="m.file"), None),
        (wrote(body=7), None),
        (wrote(**{"m.relates_to": "$decision"}), Message("$written", INVITEE, "1")),
        (wrote() | {"content": {"body": "1"}}, None),
        (wrote() | {"type": "m.reaction"}, None),
    ],
)
async def test_the_next_message_of_a_sender(
    matrix: MatrixClient, synapse: Synapse, event: dict[str, Any], message: Message | None
) -> None:
    synapse.body = {"chunk": [event], "start": "t1", "end": "t2"}
    assert await matrix.read_on(ROOM, "t1", INVITEE) == Read("t2", message)
    request = synapse.only()
    assert_as_bot(request)
    assert (request.method, raw_path(request)) == ("GET", f"{API}/rooms/{ROOM_SEGMENT}/messages")
    params = request.url.params
    assert (params["dir"], params["from"], params["limit"]) == ("f", "t1", "1")
    # Nobody else's messages are asked for.
    assert json.loads(params["filter"]) == {"types": ["m.room.message"], "senders": [INVITEE]}


async def test_a_room_with_nothing_new_and_a_step_past_nothing(
    matrix: MatrixClient, synapse: Synapse
) -> None:
    nothing: dict[str, Any] = {"chunk": [], "start": "t1"}
    synapse.body = nothing
    assert await matrix.read_on(ROOM, "t1", INVITEE) is None
    synapse.body = nothing | {"end": "t1"}
    assert await matrix.read_on(ROOM, "t1", INVITEE) is None
    synapse.body = nothing | {"end": "t2"}
    assert await matrix.read_on(ROOM, "t1", INVITEE) == Read("t2")


@pytest.mark.parametrize("answer", [{"start": "t1", "end": "t2"}, {"chunk": [wrote()]}])
async def test_a_page_that_leads_nowhere_is_an_error(
    matrix: MatrixClient, synapse: Synapse, answer: dict[str, Any]
) -> None:
    synapse.body = answer
    with pytest.raises(MatrixError) as raised:
        await matrix.read_on(ROOM, "t1", INVITEE)
    assert raised.value.code == "bad-answer"


async def test_what_the_bot_s_own_message_tells(matrix: MatrixClient, synapse: Synapse) -> None:
    told = {"kind": "decision", "item": "aaaaaaaa"}
    synapse.body = {"sender": BOT, "content": {"body": "Decision", "id.prins.event": told}}
    assert await matrix.told_in(ROOM, "$decision") == told
    request = synapse.only()
    assert_as_bot(request)
    path = f"{API}/rooms/{ROOM_SEGMENT}/event/%24decision"
    assert (request.method, raw_path(request)) == ("GET", path)
    # Anybody can write the field: only the bot's own says something.
    synapse.body = {"sender": INVITEE, "content": {"id.prins.event": told}}
    assert await matrix.told_in(ROOM, "$decision") is None
    synapse.body = {"sender": BOT, "content": {"body": "Decision"}}
    assert await matrix.told_in(ROOM, "$decision") is None
    synapse.status, synapse.body = 404, {"errcode": "M_NOT_FOUND"}
    assert await matrix.told_in(ROOM, "$decision") is None
    synapse.status, synapse.body = 403, {"errcode": "M_FORBIDDEN"}
    with pytest.raises(MatrixError):
        await matrix.told_in(ROOM, "$decision")


async def test_send_needs_a_transaction_id(matrix: MatrixClient, synapse: Synapse) -> None:
    with pytest.raises(ValueError, match="transaction ID"):
        await matrix.send(ROOM, "", "The page fired.")
    assert synapse.requests == []


async def test_a_refusal_is_an_error_without_the_token(
    matrix: MatrixClient, synapse: Synapse
) -> None:
    synapse.status = 403
    synapse.body = {"errcode": "M_FORBIDDEN", "error": "not allowed"}
    with pytest.raises(MatrixError, match=r"^send: Synapse answered 403 M_FORBIDDEN$") as raised:
        await matrix.send(ROOM, "txn-1", "The page fired.")
    assert TOKEN not in str(raised.value)
    assert (raised.value.code, raised.value.status) == ("M_FORBIDDEN", 403)
    assert not raised.value.outage


@pytest.mark.parametrize(
    ("status", "answer", "code", "retry_after"),
    [
        (429, {"errcode": "M_LIMIT_EXCEEDED", "retry_after_ms": 2500}, "M_LIMIT_EXCEEDED", 2.5),
        (401, {"errcode": "M_UNKNOWN_TOKEN"}, "M_UNKNOWN_TOKEN", None),
        (502, b"<html>", "http-502", None),
        # The code goes into a metric's label and a column: nothing but a code gets there.
        (500, {"errcode": "no code: a line of text"}, "http-500", None),
    ],
)
async def test_an_outage_says_so(
    matrix: MatrixClient,
    synapse: Synapse,
    status: int,
    answer: Any,
    code: str,
    retry_after: float | None,
) -> None:
    synapse.status = status
    synapse.body = answer
    with pytest.raises(MatrixError) as raised:
        await matrix.whoami()
    assert raised.value.outage
    assert (raised.value.code, raised.value.retry_after) == (code, retry_after)


@pytest.mark.parametrize(
    ("status", "answer", "message"),
    [
        (500, b"oops", "^whoami: Synapse answered 500$"),
        (200, b"not json", "^whoami: Synapse's answer is not a JSON object$"),
        (200, [BOT], "^whoami: Synapse's answer is not a JSON object$"),
        (200, {"user": BOT}, "^whoami: Synapse's answer has no user_id$"),
    ],
)
async def test_an_unreadable_answer_is_an_error(
    matrix: MatrixClient, synapse: Synapse, status: int, answer: Any, message: str
) -> None:
    synapse.status = status
    synapse.body = answer
    with pytest.raises(MatrixError, match=message):
        await matrix.whoami()


async def test_synapse_out_of_reach_is_an_error(settings: MatrixSettings) -> None:
    def unreachable(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(unreachable)) as http:
        matrix = MatrixClient(http, settings, INVITEE)
        with pytest.raises(MatrixError, match=r"^whoami: Synapse could not be reached$"):
            await matrix.whoami()


@pytest.mark.parametrize("content", [None, "", "two\nlines-of-it"])
async def test_without_a_token_no_request_is_made_until_there_is_one(
    matrix: MatrixClient, synapse: Synapse, token_file: Path, content: str | None
) -> None:
    if content is None:
        token_file.unlink()
    else:
        token_file.write_text(content)
    with pytest.raises(MatrixError, match=r"^whoami: the token file holds no token$") as raised:
        await matrix.whoami()
    assert (raised.value.code, raised.value.outage) == ("no-token", True)
    assert synapse.requests == []
    token_file.write_text(TOKEN)
    synapse.body = {"user_id": BOT}
    assert await matrix.whoami() == BOT
    assert_as_bot(synapse.only())


async def test_the_board_s_client_comes_from_its_settings(token_file: Path) -> None:
    settings = ServerSettings.from_env(
        SERVER_ENV
        | {
            "FACTORY_BOARD_MATRIX_URL": "http://synapse.example.test/",
            "FACTORY_BOARD_MATRIX_USER_ID": BOT,
            "FACTORY_BOARD_MATRIX_TOKEN_FILE": str(token_file),
        }
    )
    synapse = Synapse(body={"room_id": ROOM})
    async with httpx.AsyncClient(transport=httpx.MockTransport(synapse)) as http:
        client = client_for(settings, http)
        assert client is not None
        # The operator is the Pocket ID username on the bot's server.
        assert client.invitee == "@olive:example.test"
        # Callers hold the protocol, so their tests can hand them a double.
        matrix: Matrix = client
        assert await matrix.create_room("An incident", KEY) == ROOM
    request = synapse.only()
    assert_as_bot(request)
    assert raw_path(request) == f"{API}/createRoom"


async def test_without_the_settings_the_board_has_no_client() -> None:
    settings = ServerSettings.from_env(SERVER_ENV)
    async with httpx.AsyncClient(transport=httpx.MockTransport(Synapse())) as http:
        assert client_for(settings, http) is None
