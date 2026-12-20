"""The tick's status snapshot and the runs' records (homelab#3672): only the dispatcher
writes them and the operator reads them, the snapshot keeps `gate_since`, a claim takes one
record, both tools refuse what is not typed and bounded, and the metrics export the snapshot
(homelab#4144). Every name and number here is invented.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any, LiteralString

import psycopg
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from helpers import DISPATCHER, NIGHTLY, OPERATOR, RECONCILER, RUN, SESSION, as_tier, pr, stage
from prometheus_client import REGISTRY
from psycopg import errors

from factory_board import metrics
from factory_board.auth import Identity
from factory_board.server import build_server
from factory_board.store import (
    Caller,
    NewRunRecord,
    NotPermitted,
    RecordConflict,
    RunToken,
    Store,
    Tier,
    UnknownRun,
)

AS_OPERATOR = Identity(OPERATOR, operator_typed=True)
AS_SESSION = Identity(SESSION, operator_typed=True)
AS_NIGHTLY = Identity(NIGHTLY, operator_typed=False)
AS_RECONCILER = Identity(RECONCILER, operator_typed=False)
AS_DISPATCHER = Identity(DISPATCHER, operator_typed=False)
AS_RUN = Identity(RUN, operator_typed=False, run=RunToken("20260101-work-01", "abcdefgh", "work"))
METRICS = Caller(Tier.PROCESS, "process:metrics")
# Everyone but the dispatcher, through the tools and through the store.
REFUSED = [AS_OPERATOR, AS_SESSION, AS_NIGHTLY, AS_RECONCILER, AS_RUN]
REFUSED_CALLERS = [OPERATOR, SESSION, RUN, NIGHTLY, RECONCILER]

PASS = datetime(2026, 1, 1, 8, 0, tzinfo=UTC)
CLAIMED = "20260101-review-01"


def status(at: datetime, gate: str | None = "usage-share", **more: Any) -> dict[str, Any]:
    """A pass's status: the dispatcher held, by `gate`, or started a run when gate is None."""
    decision: dict[str, Any] = {"action": "started", "item": "abcdefgh"}
    if gate is not None:
        decision = {"action": "held", "gate": gate}
    return {"at": at.isoformat(), "decision": decision} | more


FULL_STATUS = status(
    PASS,
    usage={
        "w5": {"points": 41.5, "resets_at": (PASS + timedelta(hours=3)).isoformat()},
        "w7": {"points": 12},
    },
    seats=[
        {
            "seat": "tokyo",
            "run": CLAIMED,
            "turns": 14,
            "tool_calls": {"Bash": 6, "Read": 3, "mcp__grafana__grafana_execute": 2},
            "last_event_age_seconds": 30,
        }
    ],
)

RECORD: dict[str, Any] = {
    "run": CLAIMED,
    "outcome": "ready",
    "cost_usd": 1.25,
    "w5_start": 40,
    "w5_end": 43.5,
    "w7_start": 11,
    "w7_end": 12.25,
    "minutes": 12,
    "model": "claude-opus-5-5[1m]",
}


class Board:
    """The server with a caller the test switches."""

    def __init__(self, store: Store) -> None:
        self.identity = AS_SESSION
        self.server = build_server(store, self.who, "operator")

    async def who(self) -> Identity:
        return self.identity

    async def call(self, identity: Identity, tool: str, **arguments: Any) -> dict[str, Any]:
        self.identity = identity
        async with Client(self.server) as client:
            return (await client.call_tool(tool, arguments)).data


@pytest.fixture
def board(store: Store) -> Board:
    return Board(store)


@pytest.fixture
def owner(migrated: None, owner_url: str) -> Any:
    with psycopg.connect(owner_url, autocommit=True) as connection:
        yield connection


async def claim(store: Store, run: str = CLAIMED, number: int = 202) -> str:
    """A review item on a made-up PR, claimed for `run`."""
    item = (await store.create_item(RECONCILER, replace(stage("review"), subject=pr(number)))).item
    seat = {CLAIMED: "tokyo"}.get(run, "seoul")
    await store.claim_item(DISPATCHER, item.id, run, 30, seat=seat, seat_type="normal")
    return item.id


def counts(owner: psycopg.Connection) -> tuple[Any, ...]:
    row = owner.execute(
        "SELECT (SELECT count(*) FROM tick_status), (SELECT count(*) FROM run_records)"
    ).fetchone()
    assert row is not None
    return row


# ---- who writes and who reads ----


async def test_the_dispatcher_writes_both_and_the_operator_reads_them(
    board: Board, store: Store
) -> None:
    item_id = await claim(store)
    reported = await board.call(AS_DISPATCHER, "report_status", status=FULL_STATUS)
    assert reported["status"] == "stored"
    assert datetime.fromisoformat(reported["gate_since"]) == PASS

    recorded = await board.call(AS_DISPATCHER, "report_run", record=RECORD)
    assert recorded == {"status": "recorded", "run": CLAIMED}

    snapshot = await store.tick_status(OPERATOR)
    assert snapshot is not None
    assert snapshot.snapshot["seats"][0]["tool_calls"] == {
        "Bash": 6,
        "Read": 3,
        "mcp__grafana__grafana_execute": 2,
    }
    assert snapshot.snapshot["usage"]["w5"]["points"] == 41.5
    assert (snapshot.pass_at, snapshot.gate, snapshot.gate_since) == (PASS, "usage-share", PASS)
    assert datetime.now(UTC) - snapshot.received_at < timedelta(minutes=1)

    now = datetime.now(UTC)
    runs = await store.run_records(OPERATOR, now - timedelta(hours=1), now + timedelta(hours=1))
    assert len(runs) == 1
    (run,) = runs
    assert run.record == NewRunRecord(**RECORD)
    assert (run.item_id, run.stage, run.seat) == (item_id, "review", "tokyo")


@pytest.mark.parametrize("identity", REFUSED, ids=lambda i: i.caller.identity)
async def test_no_other_caller_has_the_two_tools(
    board: Board, store: Store, owner: psycopg.Connection, identity: Identity
) -> None:
    await claim(store)
    with pytest.raises(ToolError, match="not a tool of this caller's tier"):
        await board.call(identity, "report_status", status=FULL_STATUS)
    with pytest.raises(ToolError, match="not a tool of this caller's tier"):
        await board.call(identity, "report_run", record=RECORD)
    assert counts(owner) == (0, 0)


@pytest.mark.parametrize("caller", REFUSED_CALLERS, ids=lambda c: c.identity)
async def test_postgres_refuses_every_other_writer_too(
    store: Store, owner: psycopg.Connection, caller: Caller
) -> None:
    await claim(store)
    with pytest.raises(NotPermitted):
        await store.report_status(caller, PASS, "usage-share", {"at": PASS.isoformat()})
    with pytest.raises(NotPermitted):
        await store.report_run(caller, NewRunRecord(**RECORD))
    assert counts(owner) == (0, 0)
    # Nor may they change what the dispatcher wrote.
    await store.report_status(DISPATCHER, PASS, "usage-share", {"at": PASS.isoformat()})
    with pytest.raises(NotPermitted):
        await store.report_status(caller, PASS + timedelta(minutes=1), None, {"at": "x"})
    snapshot = await store.tick_status(DISPATCHER)
    assert snapshot is not None and snapshot.pass_at == PASS


@pytest.mark.parametrize("caller", [*REFUSED_CALLERS, DISPATCHER], ids=lambda c: c.identity)
def test_only_the_process_tier_writes_and_the_agent_tier_reads_neither(
    app_url: str, owner: psycopg.Connection, caller: Caller
) -> None:
    insert_status: LiteralString = (
        "INSERT INTO tick_status (pass_at, gate, snapshot) VALUES (now(), NULL, '{}')"
    )
    if caller is DISPATCHER:
        with as_tier(app_url, caller) as conn:
            conn.execute(insert_status)
        assert counts(owner) == (1, 0)
    else:
        with pytest.raises(errors.InsufficientPrivilege), as_tier(app_url, caller) as conn:
            conn.execute(insert_status)
        assert counts(owner) == (0, 0)
    reads: list[LiteralString] = ["SELECT * FROM tick_status", "SELECT * FROM run_records"]
    for read in reads:
        if caller.tier is Tier.AGENT:
            with pytest.raises(errors.InsufficientPrivilege), as_tier(app_url, caller) as conn:
                conn.execute(read)
        else:
            with as_tier(app_url, caller) as conn:
                conn.execute(read).fetchall()
    # No tier deletes, none changes a record, and none writes the two stamps.
    writes: list[LiteralString] = [
        "DELETE FROM tick_status",
        "DELETE FROM run_records",
        "UPDATE tick_status SET gate_since = now()",
        "UPDATE tick_status SET received_at = now()",
        "UPDATE run_records SET outcome = 'ready'",
    ]
    for statement in writes:
        with pytest.raises(errors.InsufficientPrivilege), as_tier(app_url, caller) as conn:
            conn.execute(statement)


def test_the_two_tables_are_forced_under_row_security(owner: psycopg.Connection) -> None:
    rows = owner.execute(
        "SELECT relname, relrowsecurity, relforcerowsecurity, pg_get_userbyid(relowner) "
        "FROM pg_class WHERE relname IN ('tick_status', 'run_records') ORDER BY relname"
    ).fetchall()
    assert rows == [
        ("run_records", True, True, "board_owner"),
        ("tick_status", True, True, "board_owner"),
    ]


# ---- report_status ----


async def test_a_report_replaces_the_snapshot_and_gate_since_follows_the_gate(
    board: Board, store: Store, owner: psycopg.Connection
) -> None:
    passes: list[tuple[datetime, str | None, datetime]] = [
        # The pass, its gate, and the gate_since the board answers with.
        (PASS, "usage-share", PASS),
        (PASS + timedelta(minutes=1), "usage-share", PASS),
        (PASS + timedelta(minutes=2), "usage-share", PASS),
        (PASS + timedelta(minutes=3), "seats-full", PASS + timedelta(minutes=3)),
        (PASS + timedelta(minutes=4), None, PASS + timedelta(minutes=4)),
        (PASS + timedelta(minutes=5), None, PASS + timedelta(minutes=4)),
        (PASS + timedelta(minutes=6), "usage-share", PASS + timedelta(minutes=6)),
    ]
    for at, gate, since in passes:
        reported = await board.call(AS_DISPATCHER, "report_status", status=status(at, gate))
        assert datetime.fromisoformat(reported["gate_since"]) == since, at
        snapshot = await store.tick_status(OPERATOR)
        assert snapshot is not None
        assert (snapshot.pass_at, snapshot.gate, snapshot.gate_since) == (at, gate, since)
        assert datetime.fromisoformat(snapshot.snapshot["at"]) == at
        assert counts(owner) == (1, 0)
    # The last pass's snapshot is the one kept, with nothing of the earlier ones.
    snapshot = await store.tick_status(OPERATOR)
    assert snapshot is not None
    assert snapshot.snapshot["decision"] == {"action": "held", "gate": "usage-share", "item": None}
    assert snapshot.snapshot["seats"] is None


async def test_there_is_no_snapshot_before_the_first_report(store: Store) -> None:
    assert await store.tick_status(OPERATOR) is None


def test_the_board_stamps_gate_since_and_received_at_whatever_is_written(
    owner: psycopg.Connection,
) -> None:
    owner.execute(
        "INSERT INTO tick_status (pass_at, gate, gate_since, snapshot, received_at) "
        "VALUES ('2026-01-01T08:00:00Z', 'usage-share', '2020-01-01T00:00:00Z', '{}', "
        "'2020-01-01T00:00:00Z')"
    )
    row = owner.execute(
        "SELECT gate_since, received_at > now() - interval '1 minute' FROM tick_status"
    ).fetchone()
    assert row == (PASS, True)
    with pytest.raises(errors.CheckViolation):
        owner.execute(
            "INSERT INTO tick_status (only_row, pass_at, snapshot) VALUES (false, now(), '{}')"
        )
    with pytest.raises(errors.UniqueViolation):
        owner.execute("INSERT INTO tick_status (pass_at, snapshot) VALUES (now(), '{}')")


# ---- the metrics (homelab#4144) ----

TICK_GAUGES = (
    "factory_board_tick_status_timestamp_seconds",
    "factory_board_tick_status_received_timestamp_seconds",
    "factory_board_dispatch_decision",
    "factory_board_dispatch_gate_since_timestamp_seconds",
    "factory_board_usage_points",
    "factory_board_usage_resets_timestamp_seconds",
    "factory_board_seat_busy",
    "factory_board_seat_last_event_age_seconds",
)
# The labels the tick's gauges may carry: no run, item or tool name.
TICK_LABELS = {"action", "gate", "window", "seat"}

Series = dict[tuple[tuple[str, str], ...], float]


def series(name: str) -> Series:
    """Each series of a gauge as the registry exports it, by its labels."""
    found: Series = {}
    for family in REGISTRY.collect():
        for sample in family.samples:
            if sample.name == name:
                found[tuple(sorted(sample.labels.items()))] = sample.value
    return found


async def test_the_tick_gauges_are_absent_before_any_snapshot(store: Store) -> None:
    metrics.show(await store.stats(METRICS))
    for name in TICK_GAUGES:
        assert series(name) == {}, name


async def test_the_tick_gauges_reflect_the_stored_snapshot(board: Board, store: Store) -> None:
    reset = PASS + timedelta(hours=3)
    two_seats = status(
        PASS,
        usage={"w5": {"points": 41.5, "resets_at": reset.isoformat()}, "w7": {"points": 12}},
        seats=[
            seat(turns=14, tool_calls={"Bash": 6, "Read": 3}, last_event_age_seconds=30),
            seat(seat="seoul", run="20260101-review-02"),
        ],
    )
    await board.call(AS_DISPATCHER, "report_status", status=two_seats)
    metrics.show(await store.stats(METRICS))

    assert series("factory_board_tick_status_timestamp_seconds") == {(): PASS.timestamp()}
    (received,) = series("factory_board_tick_status_received_timestamp_seconds").values()
    assert abs(received - datetime.now(UTC).timestamp()) < 60
    assert series("factory_board_dispatch_decision") == {
        (("action", "held"), ("gate", "usage-share")): 1,
    }
    assert series("factory_board_dispatch_gate_since_timestamp_seconds") == {(): PASS.timestamp()}
    assert series("factory_board_usage_points") == {
        (("window", "w5"),): 41.5,
        (("window", "w7"),): 12,
    }
    # The weekly window was read with no reset time: no series for it.
    assert series("factory_board_usage_resets_timestamp_seconds") == {
        (("window", "w5"),): reset.timestamp(),
    }
    assert series("factory_board_seat_busy") == {
        (("seat", "seoul"),): 1,
        (("seat", "tokyo"),): 1,
    }
    # Seoul's last event has no age in the snapshot: no series for it.
    assert series("factory_board_seat_last_event_age_seconds") == {(("seat", "tokyo"),): 30}
    for name in TICK_GAUGES:
        for labels in series(name):
            assert {label for label, _ in labels} <= TICK_LABELS, name

    # A pass no gate held, with no usage and no seat, replaces all of it.
    later = PASS + timedelta(minutes=5)
    await board.call(AS_DISPATCHER, "report_status", status=status(later, None))
    metrics.show(await store.stats(METRICS))
    assert series("factory_board_tick_status_timestamp_seconds") == {(): later.timestamp()}
    assert series("factory_board_dispatch_decision") == {(("action", "started"), ("gate", "")): 1}
    assert series("factory_board_dispatch_gate_since_timestamp_seconds") == {(): later.timestamp()}
    for name in (
        "factory_board_usage_points",
        "factory_board_usage_resets_timestamp_seconds",
        "factory_board_seat_busy",
        "factory_board_seat_last_event_age_seconds",
    ):
        assert series(name) == {}, name


# ---- report_run ----


async def test_a_run_with_no_claim_is_refused(board: Board, owner: psycopg.Connection) -> None:
    with pytest.raises(ToolError, match="no claim was made for run 20260101-review-01"):
        await board.call(AS_DISPATCHER, "report_run", record=RECORD)
    assert counts(owner) == (0, 0)


async def test_the_same_record_again_is_accepted_and_changes_nothing(
    board: Board, store: Store, owner: psycopg.Connection
) -> None:
    await claim(store)
    assert (await board.call(AS_DISPATCHER, "report_run", record=RECORD))["status"] == "recorded"
    before = owner.execute("SELECT * FROM run_records").fetchall()
    again = await board.call(AS_DISPATCHER, "report_run", record=RECORD)
    assert again == {"status": "already-recorded", "run": CLAIMED}
    assert owner.execute("SELECT * FROM run_records").fetchall() == before


@pytest.mark.parametrize(
    "change",
    [
        {"outcome": "gave-up"},
        {"cost_usd": 1.5},
        {"cost_usd": None},
        {"w7_end": 12.5},
        {"minutes": 13},
        {"model": "claude-sonnet-5-5"},
    ],
)
async def test_a_different_record_for_the_same_claim_is_refused(
    board: Board, store: Store, owner: psycopg.Connection, change: dict[str, Any]
) -> None:
    await claim(store)
    await board.call(AS_DISPATCHER, "report_run", record=RECORD)
    before = owner.execute("SELECT * FROM run_records").fetchall()
    with pytest.raises(ToolError, match="has a record already, and it differs"):
        await board.call(AS_DISPATCHER, "report_run", record=RECORD | change)
    with pytest.raises(RecordConflict):
        await store.report_run(DISPATCHER, NewRunRecord(**(RECORD | change)))
    assert owner.execute("SELECT * FROM run_records").fetchall() == before


async def test_a_record_needs_only_its_outcome_and_minutes(board: Board, store: Store) -> None:
    await claim(store)
    bare = {"run": CLAIMED, "outcome": "expired", "minutes": 40.5}
    assert (await board.call(AS_DISPATCHER, "report_run", record=bare))["status"] == "recorded"
    now = datetime.now(UTC)
    (run,) = await store.run_records(DISPATCHER, now - timedelta(hours=1), now + timedelta(hours=1))
    assert run.record == NewRunRecord(CLAIMED, "expired", 40.5)


async def test_the_records_are_read_over_a_time_range(store: Store) -> None:
    await claim(store)
    await claim(store, "20260101-review-02", 203)
    await store.report_run(DISPATCHER, NewRunRecord(CLAIMED, "ready", 12))
    await store.report_run(DISPATCHER, NewRunRecord("20260101-review-02", "gave-up", 30))
    now = datetime.now(UTC)
    runs = await store.run_records(OPERATOR, now - timedelta(hours=1), now + timedelta(hours=1))
    assert [run.record.run for run in runs] == [CLAIMED, "20260101-review-02"]
    day = timedelta(days=1)
    assert await store.run_records(OPERATOR, now - 2 * day, now - day) == []
    assert await store.run_records(OPERATOR, now + timedelta(hours=1), now + day) == []
    with pytest.raises(UnknownRun):
        await store.report_run(DISPATCHER, NewRunRecord("20260101-review-03", "ready", 1))


# ---- typed and bounded ----


def seat(**change: Any) -> dict[str, Any]:
    return {"seat": "tokyo", "run": CLAIMED, "turns": 1, "tool_calls": {"Bash": 1}} | change


# Thirty-six seats, each once: past the thirty a snapshot may list.
MANY_SEATS = [seat(seat=f"seat-{a}{b}") for a in "abcdef" for b in "abcdef"]

BAD_STATUSES: dict[str, dict[str, Any]] = {
    "unknown field": FULL_STATUS | {"note": "x"},
    "unknown decision field": status(PASS) | {"decision": {"action": "held", "why": "x"}},
    "unknown usage field": status(PASS, usage={"w5": {"points": 1}, "w9": {"points": 1}}),
    "unknown seat field": status(PASS, seats=[seat(prompt="x")]),
    "action outside its pattern": status(PASS) | {"decision": {"action": "Held it"}},
    "gate outside its pattern": status(PASS, gate="usage share"),
    "item outside its pattern": status(PASS) | {"decision": {"action": "started", "item": "x"}},
    "seat outside its pattern": status(PASS, seats=[seat(seat="Tokyo")]),
    "run outside its pattern": status(PASS, seats=[seat(run="../x")]),
    "tool name outside its pattern": status(PASS, seats=[seat(tool_calls={"rm -rf": 1})]),
    "points past the bound": status(PASS, usage={"w5": {"points": 1000.5}}),
    "negative points": status(PASS, usage={"w7": {"points": -1}}),
    "points as a string": status(PASS, usage={"w7": {"points": "12"}}),
    "turns below the bound": status(PASS, seats=[seat(turns=-1)]),
    "a count as a string": status(PASS, seats=[seat(tool_calls={"Bash": "3"})]),
    "an age past the bound": status(PASS, seats=[seat(last_event_age_seconds=7 * 86400 + 1)]),
    "too many seats": status(PASS, seats=MANY_SEATS),
    "too many tools": status(PASS, seats=[seat(tool_calls={f"Tool{i}": 1 for i in range(51)})]),
    "a seat twice": status(PASS, seats=[seat(), seat(run="20260101-review-02")]),
    "a time with no offset": status(PASS) | {"at": "2026-01-01T08:00:00"},
}


@pytest.mark.parametrize("bad", BAD_STATUSES.values(), ids=list(BAD_STATUSES))
async def test_report_status_refuses_what_is_not_typed_and_bounded(
    board: Board, owner: psycopg.Connection, bad: dict[str, Any]
) -> None:
    with pytest.raises(ToolError):
        await board.call(AS_DISPATCHER, "report_status", status=bad)
    assert counts(owner) == (0, 0)


BAD_RECORDS: dict[str, dict[str, Any]] = {
    "unknown field": RECORD | {"note": "x"},
    "outcome outside its pattern": RECORD | {"outcome": "Ready"},
    "model outside its pattern": RECORD | {"model": "claude opus"},
    "run outside its pattern": RECORD | {"run": "../x"},
    "minutes past the bound": RECORD | {"minutes": 2881},
    "negative minutes": RECORD | {"minutes": -1},
    "minutes as a string": RECORD | {"minutes": "12"},
    "cost past the bound": RECORD | {"cost_usd": 1000.01},
    "negative cost": RECORD | {"cost_usd": -0.01},
    "points past the bound": RECORD | {"w5_start": 1001},
    "negative points": RECORD | {"w7_end": -0.5},
    "no outcome": {key: value for key, value in RECORD.items() if key != "outcome"},
    "no minutes": {key: value for key, value in RECORD.items() if key != "minutes"},
}


@pytest.mark.parametrize("bad", BAD_RECORDS.values(), ids=list(BAD_RECORDS))
async def test_report_run_refuses_what_is_not_typed_and_bounded(
    board: Board, store: Store, owner: psycopg.Connection, bad: dict[str, Any]
) -> None:
    await claim(store)
    with pytest.raises(ToolError):
        await board.call(AS_DISPATCHER, "report_run", record=bad)
    assert counts(owner) == (0, 0)


async def test_an_unknown_argument_beside_either_one_is_refused(
    board: Board, store: Store, owner: psycopg.Connection
) -> None:
    await claim(store)
    with pytest.raises(ToolError):
        await board.call(AS_DISPATCHER, "report_status", status=FULL_STATUS, note="x")
    with pytest.raises(ToolError):
        await board.call(AS_DISPATCHER, "report_run", record=RECORD, note="x")
    assert counts(owner) == (0, 0)


@pytest.mark.parametrize(
    "column, value",
    [
        ("outcome", "Ready"),
        ("model", "claude opus"),
        ("minutes", 2881),
        ("cost_usd", -1),
        ("w5_start", 1001),
        ("w5_end", -1),
        ("w7_start", 1001),
        ("w7_end", -1),
    ],
)
async def test_the_table_holds_the_same_bounds(
    store: Store, owner: psycopg.Connection, column: str, value: Any
) -> None:
    await claim(store)
    row = RECORD | {column: value}
    with pytest.raises(errors.CheckViolation):
        owner.execute(
            "INSERT INTO run_records (run, outcome, cost_usd, w5_start, w5_end, w7_start, w7_end, "
            "minutes, model) VALUES (%(run)s, %(outcome)s, %(cost_usd)s, %(w5_start)s, "
            "%(w5_end)s, %(w7_start)s, %(w7_end)s, %(minutes)s, %(model)s)",
            row,
        )
