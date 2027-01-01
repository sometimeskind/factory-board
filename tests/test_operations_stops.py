"""The factory's stops in the Operations room (homelab#4902, migrations/0061_operations_stops.sql):
a pause and its resume, the usage gates, a start limit that holds for long, and the run that ends
either, over a real store and a Matrix double.

No test waits: a pass says its own time. Every run, repo, number, reason and reading is invented.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest
import test_operations_room
from helpers import DISPATCHER, OPERATOR, RECONCILER, pr, seat_of, stage
from matrix_double import FakeMatrix, Sent
from test_operations_room import ALIAS, PILOT, ROOM, kinds, make_due, sent
from test_pause import (
    AS_OPERATOR,
    AS_RECONCILER,
    BLAMES,
    MERGE,
    OTHER_MERGE,
    WHY,
    Board,
    two_incidents,
)
from test_pause_lift import incident_of, lift, proven

from factory_board.config import OperationsRoom
from factory_board.matrix import MatrixError
from factory_board.rooms import RoomSender
from factory_board.store import Caller, Pool, Store

matrix = test_operations_room.matrix

PASS = datetime(2026, 1, 1, 8, 0, tzinfo=UTC)
USAGE_GATES = ["usage-share", "own-share", "usage-backoff"]
# The posts this file is about: an incident's pause comes with the posts of its page.
STOPS = {"pause", "resume", "gate", "gate-open"}


@pytest.fixture
def store(pool: Pool) -> Store:
    """The board with the Operations room configured."""
    return Store(pool, matrix=True, operations=True, operator=OPERATOR.identity)


@pytest.fixture
def sender(store: Store, matrix: FakeMatrix) -> RoomSender:
    return RoomSender(store, matrix, OperationsRoom(ALIAS, PILOT))


@pytest.fixture
def board(store: Store) -> Board:
    return Board(store)


def stops(matrix: FakeMatrix) -> list[Sent]:
    return [one for one in sent(matrix) if one.event is not None and one.event["kind"] in STOPS]


def utc(moment: datetime) -> str:
    return f"{moment.astimezone(UTC):%Y-%m-%d %H:%M} UTC"


async def ticked(
    store: Store, minutes: int, gate: str | None, usage: dict[str, Any] | None = None
) -> None:
    """The dispatcher reports the pass it made so many minutes after the first."""
    at = PASS + timedelta(minutes=minutes)
    await store.report_status(DISPATCHER, at, gate, {"at": at.isoformat(), "usage": usage})


async def started(store: Store, number: int = 1) -> str:
    """A run starts on an item of its own; its ID."""
    run = f"20260101-review-0{number}"
    new = replace(stage("review"), subject=pr(200 + number))
    item = (await store.create_item(RECONCILER, new)).item
    claimed = await store.claim_item(
        DISPATCHER, item.id, run, 30, seat=seat_of(run), seat_type="normal"
    )
    assert not claimed.stale
    return run


async def since(store: Store) -> str:
    """Since when the pause that stands does, as a post says it."""
    pause = await store.pause_state(OPERATOR)
    assert pause is not None
    return utc(pause.paused_at)


# ---- the setting ----


@pytest.mark.parametrize("with_matrix", [False, True])
async def test_without_the_operations_settings_nothing_is_posted(
    pool: Pool, conn: psycopg.Connection, with_matrix: bool
) -> None:
    store = Store(pool, matrix=with_matrix)
    await store.set_pause(OPERATOR, WHY)
    await store.lift_pause(OPERATOR)
    await ticked(store, 0, "usage-share")
    await ticked(store, 1, "start-limit")
    await ticked(store, 30, "start-limit")
    await started(store)
    assert kinds(conn) == []
    assert conn.execute("SELECT key FROM matrix_rooms").fetchall() == [("space:incidents",)]


async def test_a_stop_s_post_waits_when_the_setting_goes_and_no_room_is_made_for_it(
    store: Store, conn: psycopg.Connection, matrix: FakeMatrix, sender: RoomSender
) -> None:
    await store.set_pause(OPERATOR, WHY)
    await RoomSender(store, matrix).send_due()
    assert matrix.calls == []
    await sender.send_due()
    assert [one.event for one in sent(matrix)] == [{"kind": "pause", "cause": "operator"}]


# ---- a pause and its resume ----


@pytest.mark.parametrize(
    ("caller", "who", "cause"),
    [(OPERATOR, "the operator", "operator"), (RECONCILER, "the reconciler", "tripwire")],
)
async def test_a_pause_and_its_resume_are_each_posted_once(
    store: Store, sender: RoomSender, matrix: FakeMatrix, caller: Caller, who: str, cause: str
) -> None:
    await store.set_pause(caller, WHY)
    # The one that stands is kept, so nothing was paused.
    await store.set_pause(OPERATOR, "something else")
    paused_since = await since(store)
    await store.lift_pause(OPERATOR)
    assert await store.lift_pause(OPERATOR) is None
    await sender.send_due()
    pause, resume = sent(matrix)
    assert pause.text == f"Factory paused by {who}: {WHY}"
    assert pause.event == {"kind": "pause", "cause": cause}
    assert resume.text == f"Factory resumed by the operator. It was paused since {paused_since}."
    assert resume.event == {"kind": "resume"}
    for one in (pause, resume):
        assert (one.notice, one.thread) == (False, None)


async def test_an_incident_s_pause_is_posted_once_however_many_incidents_join_it(
    board: Board, store: Store, conn: psycopg.Connection, sender: RoomSender, matrix: FakeMatrix
) -> None:
    run, other = await two_incidents(store, conn)
    await board.call(run, "pause_for_incident", **MERGE, reason=BLAMES)
    await board.call(run, "pause_for_incident", **MERGE, reason=BLAMES)
    await board.call(other, "pause_for_incident", **OTHER_MERGE, reason="the belt too")
    await board.call(AS_OPERATOR, "resume")
    await sender.send_due()
    pause, resume = stops(matrix)
    item = incident_of(run)
    assert pause.text == (
        f"Factory paused for an incident: {BLAMES}\n"
        f"Item {item} blames the merge {MERGE['repo']}#{MERGE['number']}."
    )
    assert pause.event == {"kind": "pause", "item": item, "cause": "incident"}
    # In the main timeline, though its incident has a thread.
    assert (pause.notice, pause.thread) == (False, None)
    assert resume.event == {"kind": "resume"}


async def test_the_reconciler_s_lift_of_an_incident_s_pause_is_posted(
    board: Board, store: Store, conn: psycopg.Connection, sender: RoomSender, matrix: FakeMatrix
) -> None:
    await proven(board, store, conn)
    paused_since = await since(store)
    assert (await lift(board))["status"] == "lifted"
    assert (await lift(board))["status"] == "not-paused"
    await sender.send_due()
    pause, resume = stops(matrix)
    assert pause.event is not None and pause.event["cause"] == "incident"
    assert resume.text == f"Factory resumed by the reconciler. It was paused since {paused_since}."


async def test_a_lift_the_checks_refuse_posts_nothing(
    board: Board, store: Store, conn: psycopg.Connection, sender: RoomSender, matrix: FakeMatrix
) -> None:
    run, _ = await two_incidents(store, conn)
    await board.call(run, "pause_for_incident", **MERGE, reason=BLAMES)
    assert (await lift(board))["status"] == "waiting"
    await sender.send_due()
    assert len(stops(matrix)) == 1


@pytest.mark.parametrize(
    ("taker", "who", "cause"),
    [(AS_OPERATOR, "the operator", "operator"), (AS_RECONCILER, "the reconciler", "tripwire")],
)
async def test_a_pause_that_takes_an_incident_s_over_is_a_pause_of_its_own(
    board: Board,
    store: Store,
    conn: psycopg.Connection,
    sender: RoomSender,
    matrix: FakeMatrix,
    taker: Any,
    who: str,
    cause: str,
) -> None:
    run, _ = await two_incidents(store, conn)
    await board.call(run, "pause_for_incident", **MERGE, reason=BLAMES)
    await board.call(taker, "pause", reason=WHY)
    await sender.send_due()
    _, taken = stops(matrix)
    assert taken.text == (
        f"Factory paused by {who}: {WHY}\nIt takes the place of the incident's pause."
    )
    assert taken.event == {"kind": "pause", "cause": cause}


# ---- the usage gates ----


@pytest.mark.parametrize("gate", USAGE_GATES)
async def test_a_usage_gate_is_posted_at_once_with_the_reset_times(
    store: Store, sender: RoomSender, matrix: FakeMatrix, gate: str
) -> None:
    reset = PASS + timedelta(hours=3)
    usage = {
        "w5": {"points": 41.5, "resets_at": reset.isoformat()},
        "w7": {"points": 12.0, "resets_at": (reset + timedelta(days=2)).isoformat()},
    }
    await ticked(store, 0, gate, usage)
    await sender.send_due()
    (post,) = sent(matrix)
    assert post.text == (
        f"Usage stop: no run starts. The gate {gate} holds.\n"
        "5-hour window: 41.5 points, resets 2026-01-01 11:00 UTC.\n"
        "Weekly window: 12 points, resets 2026-01-03 11:00 UTC."
    )
    assert (post.notice, post.thread, post.event) == (False, None, {"kind": "gate"})


@pytest.mark.parametrize(
    "usage", [None, {"w5": None, "w7": None}, {"w5": {"points": 41.5, "resets_at": None}}]
)
async def test_a_usage_gate_with_no_known_reset_is_posted_without_one(
    store: Store, sender: RoomSender, matrix: FakeMatrix, usage: dict[str, Any] | None
) -> None:
    await ticked(store, 0, "own-share", usage)
    await sender.send_due()
    assert [one.text for one in sent(matrix)] == [
        "Usage stop: no run starts. The gate own-share holds."
    ]


async def test_a_usage_stretch_is_posted_once_until_a_run_starts(
    store: Store, sender: RoomSender, matrix: FakeMatrix
) -> None:
    # Whichever of the three holds, and though a pass in between reports another gate or none.
    for minute, gate in enumerate(
        ["usage-share", "usage-share", None, "own-share", "seat", "usage-backoff", None]
    ):
        await ticked(store, minute, gate)
    await sender.send_due()
    (first,) = sent(matrix)
    assert first.event == {"kind": "gate"}

    run = await started(store, 1)
    # The start's own pass, and a run after it, end nothing more.
    await ticked(store, 7, None)
    await started(store, 2)
    await sender.send_due()
    (_, opened) = sent(matrix)
    assert opened.text == f"Running again: run {run} started."
    assert (opened.notice, opened.thread) == (True, first.id)
    assert opened.event == {"kind": "gate-open"}

    # The next stretch is a post of its own, with an end of its own.
    await ticked(store, 8, "usage-share")
    await ticked(store, 9, "usage-share")
    await started(store, 3)
    await sender.send_due()
    _, _, second, again = sent(matrix)
    assert second.event == {"kind": "gate"}
    assert (again.event, again.thread) == ({"kind": "gate-open"}, second.id)


async def test_a_run_s_start_with_no_stretch_posted_posts_nothing(
    store: Store, conn: psycopg.Connection
) -> None:
    await ticked(store, 0, "start-limit")
    await started(store)
    assert kinds(conn) == []


# ---- the start limit ----


async def test_the_start_limit_is_posted_once_it_has_held_for_15_minutes(
    store: Store, sender: RoomSender, matrix: FakeMatrix
) -> None:
    for minute in (0, 5, 14):
        await ticked(store, minute, "start-limit")
    await sender.send_due()
    assert sent(matrix) == []
    for minute in (15, 16, 40):
        await ticked(store, minute, "start-limit")
    await sender.send_due()
    (post,) = sent(matrix)
    assert post.text == (
        "Start limit: no run starts. The gate start-limit has held since 2026-01-01 08:00 UTC."
    )
    assert (post.notice, post.thread, post.event) == (False, None, {"kind": "gate"})

    run = await started(store)
    await sender.send_due()
    (_, opened) = sent(matrix)
    assert opened.text == f"Running again: run {run} started."
    assert (opened.notice, opened.thread) == (True, post.id)


@pytest.mark.parametrize("between", [None, "seat"])
async def test_a_break_starts_the_start_limit_s_15_minutes_again(
    store: Store, conn: psycopg.Connection, between: str | None
) -> None:
    await ticked(store, 0, "start-limit")
    await ticked(store, 10, between)
    await ticked(store, 11, "start-limit")
    await ticked(store, 25, "start-limit")
    assert kinds(conn) == []
    await ticked(store, 26, "start-limit")
    assert kinds(conn) == [("start-limit", "gate")]


async def test_a_run_ends_a_usage_stretch_and_a_start_limit_s_each_in_its_thread(
    store: Store, sender: RoomSender, matrix: FakeMatrix
) -> None:
    await ticked(store, 0, "usage-share")
    await ticked(store, 1, "start-limit")
    await ticked(store, 16, "start-limit")
    await started(store)
    await sender.send_due()
    usage, limit, *opened = sent(matrix)
    assert [one.thread for one in opened] == [usage.id, limit.id]


@pytest.mark.parametrize("gate", ["empty", "seat", "paused", "infra-window", "stage-off"])
async def test_no_other_gate_is_posted(store: Store, conn: psycopg.Connection, gate: str) -> None:
    await ticked(store, 0, gate)
    await ticked(store, 60, gate)
    await started(store)
    assert kinds(conn) == []


# ---- a Matrix that is out ----


async def test_a_stretch_that_ends_before_its_post_goes_out_reads_in_order(
    store: Store, conn: psycopg.Connection, sender: RoomSender, matrix: FakeMatrix
) -> None:
    matrix.refuse["*"] = MatrixError("Synapse could not be reached", "unreachable")
    await ticked(store, 0, "usage-share")
    await sender.send_due()
    await started(store)
    del matrix.refuse["*"]
    make_due(conn)
    await sender.send_due()
    gate, opened = sent(matrix)
    assert (opened.event, opened.thread) == ({"kind": "gate-open"}, gate.id)


async def test_a_stretch_whose_post_was_given_up_is_posted_again_and_no_end_is_told_of_it(
    store: Store, conn: psycopg.Connection, sender: RoomSender, matrix: FakeMatrix
) -> None:
    matrix.aliases.clear()
    await ticked(store, 0, "usage-share")
    conn.execute("UPDATE matrix_outbox SET created_at = now() - interval '25 hours'")
    await sender.send_due()
    await started(store)
    assert kinds(conn) == [("usage-gate", "gate")]
    matrix.aliases[ALIAS] = ROOM
    await ticked(store, 1, "usage-share")
    await sender.send_due()
    assert [one.event for one in sent(matrix)] == [{"kind": "gate"}]


async def test_a_post_that_can_t_be_queued_costs_nothing_it_tells_of(
    store: Store, conn: psycopg.Connection
) -> None:
    conn.execute("ALTER TABLE matrix_outbox RENAME TO away")
    await store.set_pause(OPERATOR, WHY)
    assert await store.pause_state(OPERATOR) is not None
    assert await store.lift_pause(OPERATOR) is not None
    await ticked(store, 0, "usage-share")
    status = await store.tick_status(OPERATOR)
    assert status is not None and status.gate == "usage-share"
    run = await started(store)
    assert conn.execute("SELECT run FROM claims").fetchall() == [(run,)]


# ---- who may do what ----


def test_the_triggers_functions_are_the_owner_s_and_nobody_calls_them(
    migrated: None, conn: psycopg.Connection
) -> None:
    rows = conn.execute(
        "SELECT proname, prosecdef, proconfig, pg_get_userbyid(proowner), proacl::text "
        "FROM pg_proc WHERE proname IN "
        "('claims_post_gate_open', 'pause_post', 'tick_status_post_gate') ORDER BY proname"
    ).fetchall()
    settings = ["search_path=pg_catalog, pg_temp", "lock_timeout=2s"]
    acl = "{board_owner=X/board_owner}"
    assert rows == [
        (name, True, settings, "board_owner", acl)
        for name in ("claims_post_gate_open", "pause_post", "tick_status_post_gate")
    ]
