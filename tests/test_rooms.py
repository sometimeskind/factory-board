"""The incident rooms' outbox and its sender, over a real store and a Matrix double.

The posts are rows the tests insert as the tables' owner. Every key, name and text is invented.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from typing import Any, LiteralString

import psycopg
import pytest
from helpers import DISPATCHER, OPERATOR, RECONCILER, SESSION, as_tier
from matrix_double import DOWN, FakeMatrix, Room
from prometheus_client import REGISTRY
from psycopg import errors

from factory_board import metrics, rooms
from factory_board.matrix import MatrixError
from factory_board.rooms import CALLER, LEASE_SECONDS, RoomSender
from factory_board.store import Caller, NotPermitted, Store, Tier, make_pool

PRESS = "alert:0123456789abcdef"
LATHE = "alert:fedcba9876543210"
NAMES = {PRESS: "WidgetPressHot (widgets)", LATHE: "LatheDown (lathes)"}
METRICS = Caller(Tier.PROCESS, "process:metrics")


@pytest.fixture
def owner(migrated: None, owner_url: str) -> Iterator[psycopg.Connection]:
    with psycopg.connect(owner_url, autocommit=True) as connection:
        yield connection


@pytest.fixture
def matrix() -> FakeMatrix:
    return FakeMatrix()


@pytest.fixture
def sender(store: Store, matrix: FakeMatrix) -> RoomSender:
    return RoomSender(store, matrix)


def queue(owner: psycopg.Connection, body: str, key: str = PRESS, kind: str = "page") -> None:
    owner.execute(
        "INSERT INTO matrix_rooms (key, name) VALUES (%s, %s) ON CONFLICT DO NOTHING",
        (key, NAMES[key]),
    )
    owner.execute(
        "INSERT INTO matrix_outbox (room_key, about, kind, body) VALUES (%s, %s, %s, %s)",
        (key, key, kind, body),
    )


def make_due(owner: psycopg.Connection) -> None:
    owner.execute("UPDATE matrix_outbox SET next_attempt_at = now(), leased_until = NULL")


def states(owner: psycopg.Connection) -> list[tuple[Any, ...]]:
    return owner.execute(
        "SELECT body, attempts, last_error, sent_at IS NOT NULL, gave_up_at IS NOT NULL "
        "FROM matrix_outbox ORDER BY id"
    ).fetchall()


async def test_the_first_post_makes_the_space_and_one_room(
    owner: psycopg.Connection, sender: RoomSender, matrix: FakeMatrix, store: Store
) -> None:
    queue(owner, "one")
    await sender.send_due()
    room = matrix.only()
    assert (room.name, room.key, room.messages) == (NAMES[PRESS], PRESS, ["one"])
    recorded = await store.rooms(CALLER)
    space = matrix.rooms[recorded["space:incidents"]]
    assert (space.name, space.children) == ("Incidents", {recorded[PRESS]})
    assert room.space == recorded["space:incidents"]
    assert states(owner) == [("one", 1, None, True, False)]


async def test_later_posts_go_to_the_same_room_and_other_groups_to_their_own(
    owner: psycopg.Connection, sender: RoomSender, matrix: FakeMatrix, store: Store
) -> None:
    queue(owner, "one")
    await sender.send_due()
    queue(owner, "two")
    queue(owner, "lathe", LATHE)
    # A new process, which knows only what the database holds.
    await RoomSender(store, matrix).send_due()
    assert {room.key: room.messages for room in matrix.incidents()} == {
        PRESS: ["one", "two"],
        LATHE: ["lathe"],
    }
    assert matrix.calls.count("create_space") == 1


async def test_with_nothing_queued_there_is_no_call(
    owner: psycopg.Connection, sender: RoomSender, matrix: FakeMatrix
) -> None:
    await sender.send_due()
    assert matrix.calls == []


async def test_a_failed_send_waits_and_goes_out_later(
    owner: psycopg.Connection, sender: RoomSender, matrix: FakeMatrix
) -> None:
    queue(owner, "one")
    matrix.refuse["*"] = DOWN
    await sender.send_due()
    assert states(owner) == [("one", 1, "unreachable", False, False)]
    del matrix.refuse["*"]
    calls = len(matrix.calls)
    # Not due yet.
    await sender.send_due()
    assert len(matrix.calls) == calls
    make_due(owner)
    await sender.send_due()
    assert matrix.only().messages == ["one"]
    assert states(owner) == [("one", 2, "unreachable", True, False)]


async def test_a_failed_post_holds_back_the_later_ones_of_its_room_only(
    owner: psycopg.Connection, sender: RoomSender, matrix: FakeMatrix
) -> None:
    queue(owner, "one")
    await sender.send_due()
    queue(owner, "two")
    queue(owner, "three")
    matrix.refuse["send"] = MatrixError("too large", "M_TOO_LARGE", 413)
    await sender.send_due()
    # The third was not tried.
    assert [row[1] for row in states(owner)] == [1, 1, 0]
    del matrix.refuse["send"]
    queue(owner, "lathe", LATHE)
    await sender.send_due()
    rooms_now = {room.key: room.messages for room in matrix.incidents()}
    assert rooms_now == {PRESS: ["one"], LATHE: ["lathe"]}
    make_due(owner)
    await sender.send_due()
    assert matrix.incidents()[0].messages == ["one", "two", "three"]


async def test_an_outage_ends_the_pass(
    owner: psycopg.Connection, sender: RoomSender, matrix: FakeMatrix
) -> None:
    queue(owner, "one")
    queue(owner, "lathe", LATHE)
    matrix.refuse["*"] = MatrixError("slow down", "M_LIMIT_EXCEEDED", 429, retry_after=90)
    assert await sender.send_due() == 90
    assert len(matrix.calls) == 1
    assert [row[1] for row in states(owner)] == [1, 0]


@pytest.mark.parametrize(
    ("attempts", "wait", "seconds"),
    [
        (1, None, 30),
        (2, None, 60),
        (6, None, 960),
        (7, None, 1800),
        (40, None, 1800),
        # What Synapse asks for counts when it is longer.
        (1, 90.0, 90),
        (1, 99999.0, 1800),
        (1, 1.0, 30),
    ],
)
async def test_the_back_off(
    owner: psycopg.Connection, store: Store, attempts: int, wait: float | None, seconds: int
) -> None:
    queue(owner, "one")
    owner.execute("UPDATE matrix_outbox SET attempts = %s", (attempts - 1,))
    post = await store.take_post(CALLER, LEASE_SECONDS)
    assert post is not None and post.attempt == attempts
    assert await store.post_failed(CALLER, post, "unreachable", wait)
    row = owner.execute(
        "SELECT extract(epoch FROM next_attempt_at - clock_timestamp())::float8 FROM matrix_outbox"
    ).fetchone()
    assert row is not None and row[0] == pytest.approx(seconds, abs=5)


async def test_a_post_is_given_up_after_a_day_and_lets_the_next_go(
    owner: psycopg.Connection, sender: RoomSender, matrix: FakeMatrix
) -> None:
    queue(owner, "old")
    owner.execute(
        "UPDATE matrix_outbox SET created_at = now() - interval '25 hours', last_error = 'timeout'"
    )
    queue(owner, "new")
    await sender.send_due()
    assert matrix.only().messages == ["new"]
    assert states(owner) == [("old", 0, "timeout", False, True), ("new", 1, None, True, False)]


# ---- lost answers and restarts ----


async def test_a_room_whose_creation_got_no_answer_is_found_again(
    owner: psycopg.Connection, sender: RoomSender, matrix: FakeMatrix
) -> None:
    queue(owner, "one")
    lost = MatrixError("no answer", "timeout")
    matrix.lose["create_room"] = lost
    matrix.lose["create_space"] = lost
    matrix.lose["add_to_space"] = lost
    matrix.lose["send"] = lost
    for _ in range(5):
        await sender.send_due()
        make_due(owner)
    assert matrix.lose == {}
    assert matrix.only().messages == ["one"]
    assert len(matrix.rooms) == 2
    # A creation that was cut off may have invited nobody.
    assert "ensure_invited" in matrix.calls


async def test_a_try_cut_off_leaves_its_post_to_the_next_one(
    owner: psycopg.Connection, store: Store, matrix: FakeMatrix
) -> None:
    queue(owner, "one")
    hanging = asyncio.Event()

    class Stuck(FakeMatrix):
        async def send(self, room: str, txn_id: str, text: str, **how: Any) -> str:
            sent = await super().send(room, txn_id, text, **how)
            if not hanging.is_set():
                hanging.set()
                await asyncio.Future[None]()
            return sent

    stuck = Stuck()
    task = asyncio.create_task(RoomSender(store, stuck).send_due())
    await asyncio.wait_for(hanging.wait(), 10)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    # The lease still runs: nobody else tries it, and nothing overtakes it.
    queue(owner, "two")
    after = RoomSender(store, stuck)
    stuck_calls = len(stuck.calls)
    await after.send_due()
    assert len(stuck.calls) == stuck_calls
    # Once it ran out the post goes again, under the same transaction ID.
    make_due(owner)
    await after.send_due()
    assert stuck.only().messages == ["one", "two"]


async def test_a_slow_synapse_ends_the_try(
    owner: psycopg.Connection,
    sender: RoomSender,
    matrix: FakeMatrix,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    queue(owner, "one")

    async def never() -> list[str]:
        return await asyncio.Future[list[str]]()

    monkeypatch.setattr(matrix, "joined_rooms", never)
    monkeypatch.setattr(rooms, "TRY_SECONDS", 0.05)
    await asyncio.wait_for(sender.send_due(), 10)
    assert states(owner) == [("one", 1, "timeout", False, False)]
    assert rooms.LEASE_SECONDS > 60


async def test_two_senders_at_once_make_one_room_and_one_space(
    owner: psycopg.Connection, app_url: str, matrix: FakeMatrix
) -> None:
    for number in range(4):
        queue(owner, f"press {number}")
        queue(owner, f"lathe {number}", LATHE)
    async with make_pool(app_url, min_size=1, max_size=6) as pool:
        store = Store(pool)
        senders = [RoomSender(store, matrix) for _ in range(6)]

        async def drain(sender: RoomSender) -> None:
            while any(not row[3] for row in states(owner)):
                await sender.send_due()
                await asyncio.sleep(0.01)

        await asyncio.wait_for(asyncio.gather(*(drain(one) for one in senders)), 30)
    assert {room.key: room.messages for room in matrix.incidents()} == {
        PRESS: [f"press {number}" for number in range(4)],
        LATHE: [f"lathe {number}" for number in range(4)],
    }
    assert len(matrix.rooms) == 3


async def test_a_mark_from_an_overtaken_try_changes_nothing(
    owner: psycopg.Connection, store: Store
) -> None:
    queue(owner, "one")
    first = await store.take_post(CALLER, LEASE_SECONDS)
    assert first is not None
    assert await store.take_post(CALLER, LEASE_SECONDS) is None
    owner.execute("UPDATE matrix_outbox SET leased_until = now() - interval '1 second'")
    second = await store.take_post(CALLER, LEASE_SECONDS)
    assert second is not None
    assert (second.attempt, second.txn_id) == (2, first.txn_id)
    assert not await store.post_failed(CALLER, first, "timeout")
    assert not await store.post_sent(CALLER, first)
    assert not await store.room_gone(CALLER, first, PRESS, "!room1")
    assert await store.post_sent(CALLER, second)


# ---- a room that is gone ----


async def test_a_room_synapse_no_longer_serves_is_made_again(
    owner: psycopg.Connection, sender: RoomSender, matrix: FakeMatrix
) -> None:
    queue(owner, "one")
    await sender.send_due()
    # The server was emptied: the room and the Space are both gone.
    matrix.rooms.clear()
    queue(owner, "two")
    await sender.send_due()
    assert matrix.only().messages == ["two"]
    assert len(matrix.rooms) == 2
    space = next(room for room in matrix.rooms.values() if room.key == "space:incidents")
    assert len(space.children) == 1


async def test_a_refusal_in_a_room_the_bot_is_in_makes_no_new_one(
    owner: psycopg.Connection, sender: RoomSender, matrix: FakeMatrix
) -> None:
    queue(owner, "one")
    await sender.send_due()
    queue(owner, "two")
    matrix.refuse["send"] = MatrixError("no", "M_FORBIDDEN", 403)
    await sender.send_due()
    assert len(matrix.rooms) == 2
    assert states(owner)[1] == ("two", 1, "M_FORBIDDEN", False, False)


async def test_a_post_has_its_room_made_again_once(owner: psycopg.Connection, store: Store) -> None:
    queue(owner, "one")

    class Vanishing(FakeMatrix):
        async def send(self, room: str, txn_id: str, text: str, **how: Any) -> str:
            self.rooms.pop(room, None)
            return await super().send(room, txn_id, text, **how)

    matrix = Vanishing()
    for _ in range(4):
        await RoomSender(store, matrix).send_due()
        make_due(owner)
    assert matrix.calls.count("create_room") == 2
    assert states(owner) == [("one", 4, "M_FORBIDDEN", False, False)]


# ---- the sender's task, and the metrics ----


# ---- the operator who left a room ----


async def left_room(owner: psycopg.Connection, sender: RoomSender, matrix: FakeMatrix) -> Room:
    """The press's room, with one post, which the operator has left."""
    queue(owner, "one")
    await sender.send_due()
    room = matrix.only()
    room.operator = "leave"
    return room


async def test_a_new_page_invites_the_operator_who_left_to_the_same_room(
    owner: psycopg.Connection, sender: RoomSender, matrix: FakeMatrix
) -> None:
    room = await left_room(owner, sender, matrix)
    matrix.calls.clear()
    queue(owner, "two")
    await sender.send_due()
    assert matrix.only() is room
    assert (room.operator, room.invites, room.messages) == ("invite", 2, ["one", "two"])
    # First the invite, so that the page finds them there.
    assert matrix.calls == ["ensure_invited", "send"]
    # They are invited, then in the room: no other invite.
    queue(owner, "three")
    await sender.send_due()
    room.operator = "join"
    queue(owner, "four")
    await sender.send_due()
    assert (room.operator, room.invites) == ("join", 2)


@pytest.mark.parametrize("kind", ["repeat", "folded", "resolved", "run", "report", "postmortem"])
async def test_no_other_post_invites_the_operator_who_left(
    owner: psycopg.Connection, sender: RoomSender, matrix: FakeMatrix, kind: str
) -> None:
    room = await left_room(owner, sender, matrix)
    queue(owner, "two", kind=kind)
    await sender.send_due()
    assert (room.operator, room.invites, room.messages) == ("leave", 1, ["one", "two"])


@pytest.mark.parametrize("refusal", [MatrixError("no", "M_FORBIDDEN", 403), DOWN])
async def test_a_failed_invite_costs_the_page_nothing(
    owner: psycopg.Connection,
    sender: RoomSender,
    matrix: FakeMatrix,
    caplog: pytest.LogCaptureFixture,
    refusal: MatrixError,
) -> None:
    room = await left_room(owner, sender, matrix)
    matrix.refuse["ensure_invited"] = refusal
    queue(owner, "two")
    await sender.send_due()
    await sender.send_due()
    assert room.messages == ["one", "two"]
    assert states(owner)[1] == ("two", 1, None, True, False)
    assert f"verb=invite-failed attempt=1 reason={refusal.code}" in caplog.text


async def test_an_invite_that_hangs_is_cut_off_and_the_page_goes_out(
    owner: psycopg.Connection,
    sender: RoomSender,
    matrix: FakeMatrix,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    room = await left_room(owner, sender, matrix)

    async def hang(room: str) -> None:
        await asyncio.sleep(3600)

    monkeypatch.setattr(matrix, "ensure_invited", hang)
    monkeypatch.setattr(rooms, "INVITE_SECONDS", 0.05)
    queue(owner, "two")
    await asyncio.wait_for(sender.send_due(), 20)
    assert room.messages == ["one", "two"]


async def test_a_page_tried_again_invites_once_and_is_one_message(
    owner: psycopg.Connection, sender: RoomSender, matrix: FakeMatrix
) -> None:
    room = await left_room(owner, sender, matrix)
    matrix.lose["send"] = DOWN
    queue(owner, "two")
    await sender.send_due()
    make_due(owner)
    await sender.send_due()
    assert (room.invites, room.messages) == (2, ["one", "two"])
    assert states(owner)[1] == ("two", 2, "unreachable", True, False)


async def test_the_task_outlives_an_error_of_the_board_s_own(
    owner: psycopg.Connection,
    store: Store,
    matrix: FakeMatrix,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(rooms, "POLL_SECONDS", 0.01)
    monkeypatch.setattr(rooms, "ERROR_SECONDS", 0.01)
    take = store.take_post
    failures = iter([RuntimeError("the database is away")])

    async def flaky(caller: Caller, lease_seconds: int, *, operations: bool = False) -> Any:
        for failure in failures:
            raise failure
        return await take(caller, lease_seconds, operations=operations)

    monkeypatch.setattr(store, "take_post", flaky)
    queue(owner, "one")
    task = asyncio.create_task(RoomSender(store, matrix).run())
    try:
        async with asyncio.timeout(10):
            while not states(owner)[0][3]:
                await asyncio.sleep(0.01)
    finally:
        task.cancel()
    assert matrix.only().messages == ["one"]


async def test_the_outbox_s_metrics(owner: psycopg.Connection, store: Store) -> None:
    prefix = "factory_board_matrix_outbox"

    def value(name: str, reason: str | None = None) -> float | None:
        labels = {} if reason is None else {"reason": reason}
        return REGISTRY.get_sample_value(f"{prefix}_{name}", labels)

    metrics.show_outbox(await store.outbox_stats(METRICS))
    assert (value("pending", ""), value("failed", ""), value("sent")) == (0, 0, 0)
    assert value("oldest_pending_timestamp_seconds") == 0
    for body in ("sent", "given up", "stuck", "waiting"):
        queue(owner, body)
    changes: list[LiteralString] = [
        "UPDATE matrix_outbox SET sent_at = now() WHERE body = 'sent'",
        "UPDATE matrix_outbox SET gave_up_at = now(), last_error = 'timeout' "
        "WHERE body = 'given up'",
        "UPDATE matrix_outbox SET last_error = 'M_FORBIDDEN', created_at = to_timestamp(1000) "
        "WHERE body = 'stuck'",
    ]
    for change in changes:
        owner.execute(change)
    metrics.show_outbox(await store.outbox_stats(METRICS))
    assert (value("pending", ""), value("pending", "M_FORBIDDEN")) == (1, 1)
    assert (value("sent"), value("failed", "timeout")) == (1, 1)
    assert value("oldest_pending_timestamp_seconds") == 1000


# ---- who may do what ----


@pytest.mark.parametrize("caller", [OPERATOR, SESSION, DISPATCHER, RECONCILER, METRICS])
async def test_only_the_sender_works_the_outbox(store: Store, caller: Caller) -> None:
    with pytest.raises(NotPermitted):
        await store.take_post(caller, LEASE_SECONDS)
    with pytest.raises(NotPermitted):
        await store.queue_decisions(caller)
    with pytest.raises(NotPermitted):
        await store.read_to(caller, "!operations", None, "t1")
    with pytest.raises(NotPermitted):
        await store.take_yes(caller, "!operations", "$proposal", "abcdefgh", "$yes")
    with pytest.raises(NotPermitted):
        await store.room_made(caller, "space:incidents", "!mine")


@pytest.mark.parametrize("caller", [OPERATOR, SESSION, RECONCILER, CALLER])
def test_no_tier_writes_a_post_or_reads_one_s_text(
    owner: psycopg.Connection, app_url: str, caller: Caller
) -> None:
    queue(owner, "one")
    statements: list[LiteralString] = [
        "SELECT body FROM matrix_outbox",
        "INSERT INTO matrix_outbox (room_key, about, kind, body) "
        "VALUES ('alert:0123456789abcdef', 'alert:0123456789abcdef', 'page', 'mine')",
        "UPDATE matrix_outbox SET body = 'mine'",
        "DELETE FROM matrix_outbox",
        "UPDATE matrix_rooms SET room_id = '!mine'",
        "UPDATE matrix_read SET position = 'mine'",
        "SELECT post FROM matrix_proposals",
        "INSERT INTO matrix_proposals (post, answer) VALUES (1, 'mine')",
        "UPDATE matrix_proposals SET answer = 'mine'",
    ]
    for statement in statements:
        with pytest.raises(errors.InsufficientPrivilege), as_tier(app_url, caller) as tier:
            tier.execute(statement)


def test_a_process_that_is_no_sender_sees_no_room(owner: psycopg.Connection, app_url: str) -> None:
    owner.execute("UPDATE matrix_rooms SET room_id = '!space1'")
    with as_tier(app_url, RECONCILER) as tier:
        assert tier.execute("SELECT key FROM matrix_rooms").fetchall() == []


def test_the_outbox_s_tables_are_forced_under_row_security(owner: psycopg.Connection) -> None:
    assert owner.execute(
        "SELECT relname, relrowsecurity, relforcerowsecurity, pg_get_userbyid(relowner) "
        "FROM pg_class WHERE relname IN "
        "('matrix_outbox', 'matrix_proposals', 'matrix_read', 'matrix_rooms') ORDER BY relname"
    ).fetchall() == [
        ("matrix_outbox", True, True, "board_owner"),
        ("matrix_proposals", True, True, "board_owner"),
        ("matrix_read", True, True, "board_owner"),
        ("matrix_rooms", True, True, "board_owner"),
    ]


def test_no_function_of_the_outbox_is_everybody_s(owner: psycopg.Connection) -> None:
    rows = owner.execute(
        "SELECT proname, proacl::text, array_to_string(proconfig, ';'), prosecdef FROM pg_proc "
        "WHERE proname LIKE 'matrix\\_%' ORDER BY proname"
    ).fetchall()
    assert len(rows) >= 6
    for name, acl, config, definer in rows:
        assert "{=X" not in acl and ",=X" not in acl, name  # nothing for PUBLIC
        assert "search_path=pg_catalog, pg_temp" in config, name
        assert ("board_process=X" in acl) == definer, name
        assert "board_agent" not in acl and "board_operator" not in acl, name
