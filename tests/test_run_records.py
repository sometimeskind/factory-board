"""The runs' records widened (homelab#3677): a record also holds how the harness said the run
ended, its calls through the Grafana gate, what the egress check did with its writes, and
what it wanted, and since homelab#3107 the variant it ran under; the board stores it on the
claim, and factory_history returns each claim with its record. The board and its helpers are
test_server.py's. Every name and number here is invented.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest
import test_server
from fastmcp.exceptions import ToolError
from helpers import REPO, SHA_A
from psycopg import errors
from psycopg.types.json import Jsonb
from test_server import AS_DISPATCHER, AS_RECONCILER, ASSESS, Board, claim, staged

from factory_board.auth import Identity
from factory_board.store import Caller, NewRunRecord, RecordConflict, Store, Tier

board = test_server.board

AS_GATEWAY = Identity(Caller(Tier.PROCESS, "process:gateway"), operator_typed=False)
DISPATCHER = AS_DISPATCHER.caller
ASKER = "20260101-assess-01"
RECORDED = "20260101-review-01"
UNRECORDED = "20260101-review-02"

VARIANT_FIELDS = ("effort", "harness", "role_sha")
NEW_FIELDS = ("harness_end", "grafana", "egress", "wanted", *VARIANT_FIELDS)
WANT: dict[str, Any] = {"capability": "web", "effect": "blocked", "why": "the upstream changelog"}
WIDE: dict[str, Any] = {
    "run": RECORDED,
    "outcome": "ready",
    "cost_usd": 1.25,
    "w5_start": 40,
    "w5_end": 43.5,
    "w7_start": 11,
    "w7_end": 12.25,
    "minutes": 12,
    "model": "claude-opus-5-5",
    "harness_end": "error_max_turns",
    "grafana": {"calls": 4, "refused": 1, "line_queries": 2},
    "egress": {"checked": 9, "refused": 0},
    "wanted": [{"capability": "metrics", "effect": "slower", "why": "in Prometheus only"}],
    "effort": "high",
    "harness": "claude",
    "role_sha": "0123456789ab",
}


@pytest.fixture
def owner(migrated: None, owner_url: str) -> Any:
    with psycopg.connect(owner_url, autocommit=True) as connection:
        yield connection


async def review(board: Board, run: str, number: int) -> str:
    """A review item on a made-up PR, claimed for `run`; its ID."""
    item = {"kind": "review", "repo": REPO, "number": number, "head_sha": SHA_A}
    item_id = await staged(board, item)
    await claim(board, item_id, run)
    return item_id


async def asking(board: Board) -> str:
    """The assess run the history is read for, with its live claim; the item's ID."""
    written = await board.call(AS_RECONCILER, "write_stage_item", item=ASSESS)
    item_id = written["item"]["id"]
    await claim(board, item_id, ASKER, input_hash="hash-1")
    return item_id


def records(owner: psycopg.Connection) -> list[tuple[Any, ...]]:
    return owner.execute("SELECT * FROM run_records ORDER BY run").fetchall()


def hour_around() -> tuple[datetime, datetime]:
    now = datetime.now(UTC)
    return now - timedelta(hours=1), now + timedelta(hours=1)


async def test_a_claim_keeps_the_widened_record_it_was_reported_with(
    board: Board, store: Store
) -> None:
    item_id = await review(board, RECORDED, 202)
    recorded = await board.call(AS_DISPATCHER, "report_run", record=WIDE)
    assert recorded == {"status": "recorded", "run": RECORDED}
    (run,) = await store.run_records(DISPATCHER, *hour_around())
    assert run.record == NewRunRecord(**WIDE)
    assert (run.record.harness_end, run.record.grafana, run.record.egress) == (
        "error_max_turns",
        {"calls": 4, "refused": 1, "line_queries": 2},
        {"checked": 9, "refused": 0},
    )
    assert run.record.wanted == WIDE["wanted"]
    assert (run.item_id, run.stage) == (item_id, "review")


async def test_factory_history_returns_each_claim_with_its_record(board: Board) -> None:
    await asking(board)
    await review(board, RECORDED, 202)
    await review(board, UNRECORDED, 203)
    await board.call(AS_DISPATCHER, "report_run", record=WIDE)
    since = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    history = await board.call(AS_GATEWAY, "factory_history", run=ASKER, since=since)
    claims = {entry["run"]: entry for entry in history["claims"]}
    assert set(claims) == {ASKER, RECORDED, UNRECORDED}
    record = claims[RECORDED]["record"]
    assert record is not None
    assert NewRunRecord(**record) == NewRunRecord(**WIDE)
    assert claims[RECORDED]["recorded_at"] is not None
    assert claims[RECORDED]["stage"] == "review"
    assert claims[RECORDED]["subject"] == f"pr {REPO}#202"
    # A run the tick has not reported has its claim and no record.
    for run in (ASKER, UNRECORDED):
        assert (claims[run]["record"], claims[run]["recorded_at"]) == (None, None)
    # Newest first.
    assert [entry["run"] for entry in history["claims"]] == [UNRECORDED, RECORDED, ASKER]


async def test_a_record_without_the_new_fields_is_stored_as_before(
    board: Board, store: Store
) -> None:
    await review(board, RECORDED, 202)
    bare = {key: value for key, value in WIDE.items() if key not in NEW_FIELDS}
    await board.call(AS_DISPATCHER, "report_run", record=bare)
    (run,) = await store.run_records(DISPATCHER, *hour_around())
    assert run.record == NewRunRecord(**bare)
    assert (run.record.harness_end, run.record.grafana, run.record.egress) == (None, None, None)
    assert run.record.wanted is None
    assert (run.record.effort, run.record.harness, run.record.role_sha) == (None, None, None)


async def test_the_same_widened_record_again_changes_nothing(
    board: Board, owner: psycopg.Connection
) -> None:
    await review(board, RECORDED, 202)
    await board.call(AS_DISPATCHER, "report_run", record=WIDE)
    before = records(owner)
    again = await board.call(AS_DISPATCHER, "report_run", record=WIDE)
    assert again == {"status": "already-recorded", "run": RECORDED}
    assert records(owner) == before


@pytest.mark.parametrize(
    "change",
    [
        {"harness_end": "success"},
        {"harness_end": None},
        {"grafana": {"calls": 5, "refused": 1, "line_queries": 2}},
        {"egress": None},
        {"wanted": []},
        {"wanted": None},
        {"effort": "medium"},
        {"harness": None},
        {"role_sha": "ba9876543210"},
    ],
)
async def test_a_record_that_differs_in_a_new_field_is_refused(
    board: Board, store: Store, owner: psycopg.Connection, change: dict[str, Any]
) -> None:
    await review(board, RECORDED, 202)
    await board.call(AS_DISPATCHER, "report_run", record=WIDE)
    before = records(owner)
    with pytest.raises(ToolError, match="has a record already, and it differs"):
        await board.call(AS_DISPATCHER, "report_run", record=WIDE | change)
    with pytest.raises(RecordConflict):
        await store.report_run(DISPATCHER, NewRunRecord(**(WIDE | change)))
    assert records(owner) == before


SIX_WANTS = [
    WANT | {"capability": name}
    for name in ("web", "run-code", "render", "cluster", "music", "github")
]

BAD_RECORDS: dict[str, dict[str, Any]] = {
    "harness end outside its pattern": WIDE | {"harness_end": "Error max turns"},
    "a count name outside its pattern": WIDE | {"grafana": {"Calls": 1}},
    "a count as a string": WIDE | {"grafana": {"calls": "4"}},
    "a negative count": WIDE | {"egress": {"refused": -1}},
    "a count past the bound": WIDE | {"egress": {"refused": 1_000_001}},
    "a count that is not whole": WIDE | {"grafana": {"calls": 1.5}},
    "too many counts": WIDE | {"grafana": {f"count-{n}": 1 for n in range(21)}},
    "counts as a list": WIDE | {"egress": [1, 2]},
    "a capability wanted twice": WIDE | {"wanted": [WANT, WANT]},
    "six wants": WIDE | {"wanted": SIX_WANTS},
    "an unknown capability": WIDE | {"wanted": [WANT | {"capability": "root"}]},
    "an unknown field in a want": WIDE | {"wanted": [WANT | {"note": "x"}]},
    "an effort outside its pattern": WIDE | {"effort": "High"},
    "a harness with a space": WIDE | {"harness": "claude code"},
    "a role hash in capitals": WIDE | {"role_sha": "0123456789AB"},
    "a whole role hash": WIDE | {"role_sha": "0" * 64},
    "a want on two lines": WIDE | {"wanted": [WANT | {"why": "one\ntwo"}]},
}


@pytest.mark.parametrize("bad", BAD_RECORDS.values(), ids=list(BAD_RECORDS))
async def test_report_run_refuses_a_new_field_that_is_not_typed_and_bounded(
    board: Board, owner: psycopg.Connection, bad: dict[str, Any]
) -> None:
    await review(board, RECORDED, 202)
    with pytest.raises(ToolError):
        await board.call(AS_DISPATCHER, "report_run", record=bad)
    assert records(owner) == []


INSERT = (
    "INSERT INTO run_records (run, outcome, minutes, harness_end, grafana, egress, wanted, "
    "effort, harness, role_sha) "
    "VALUES (%(run)s, 'ready', 12, %(harness_end)s, %(grafana)s, %(egress)s, %(wanted)s, "
    "%(effort)s, %(harness)s, %(role_sha)s)"
)


@pytest.mark.parametrize(
    "column, value",
    [
        ("harness_end", "Error"),
        ("harness_end", "x" * 41),
        ("grafana", Jsonb({"Calls": 1})),
        ("grafana", Jsonb({"calls": -1})),
        ("grafana", Jsonb({"calls": 1.5})),
        ("grafana", Jsonb({"calls": "1"})),
        ("grafana", Jsonb({"calls": 1_000_001})),
        ("grafana", Jsonb([1])),
        ("egress", Jsonb({"refused": None})),
        ("egress", Jsonb({"refused": {"deep": 1}})),
        ("egress", Jsonb(3)),
        ("wanted", Jsonb({"capability": "web"})),
        ("wanted", Jsonb([WANT] * 6)),
        ("effort", "High"),
        ("harness", "claude code"),
        ("role_sha", "0123456789AB"),
        ("role_sha", "0123456789a"),
    ],
)
async def test_the_table_holds_the_new_fields_bounds(
    board: Board, owner: psycopg.Connection, column: str, value: Any
) -> None:
    await review(board, RECORDED, 202)
    row: dict[str, Any] = {"run": RECORDED} | dict.fromkeys(NEW_FIELDS)
    with pytest.raises(errors.CheckViolation):
        owner.execute(INSERT, row | {column: value})
    # The same row with good values goes in.
    good = {
        "harness_end": "error_max_turns",
        "grafana": Jsonb({"calls": 0, "line_queries": 1_000_000}),
        "egress": Jsonb({}),
        "wanted": Jsonb([WANT]),
        "effort": "high",
        "harness": "agy",
        "role_sha": "0123456789ab",
    }
    owner.execute(INSERT, row | good)
    assert len(records(owner)) == 1
