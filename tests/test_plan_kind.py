"""The plan stage (homelab#4046): the `plan` item the board writes from an assess close that
names `plan`, its claim under the issue's hash, what a plan run reads and writes, and the
assess item its close wakes (migrations/0031_plan_kind.sql). Plain SQL past the store, then
the runs through the board's tools.

The board, the items and the claim helper are test_server.py's. Every repo, number, item and
run here is invented.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import TYPE_CHECKING, Any

import psycopg
import pytest
import test_server
from fastmcp.exceptions import ToolError
from helpers import OPERATOR, RECONCILER, REPO, RUN, SESSION, as_tier, insert_stage_row
from psycopg import errors, sql
from psycopg.types.json import Jsonb
from test_assess_run import NONE, PLANNING, PR_ASSESS, SESSION_ITEM, assessing, pipeline
from test_run_tools import as_run
from test_server import AS_OPERATOR, DECISION, MANUAL, TICKET, claim, queue

from factory_board.auth import Identity
from factory_board.kinds import Plan
from factory_board.store import Caller

if TYPE_CHECKING:
    from test_server import Board

board = test_server.board

CLOSE_AS = "UPDATE items SET closed_at = now(), resolution = %s, result = %s WHERE id = %s"
ASSESSED = "aaaaaaaa"
PLANNED_ITEM = "pppppppp"
PLAN_RUN = "20260101-plan-01"
PLAN_CLOSE: dict[str, Any] = NONE | {"outcome": "plan", "plan": PLANNING}
PLANNED: dict[str, Any] = {
    "kind": "plan",
    "outcome": "planned",
    "summary": "Filed a chunk per repository.",
}


@pytest.fixture
def owner(migrated: None, owner_url: str) -> Iterator[psycopg.Connection]:
    with psycopg.connect(owner_url, autocommit=True) as connection:
        yield connection


def open_items(owner: psycopg.Connection) -> list[tuple[Any, ...]]:
    """(kind, subject_ref, reasons, input_hash, created_by) of every open stage item."""
    return owner.execute(
        "SELECT kind, subject_ref, reasons, input_hash, created_by FROM items "
        "WHERE closed_at IS NULL AND assignee <> 'operator' ORDER BY created_at, id"
    ).fetchall()


def assess_item(owner: psycopg.Connection, **overrides: Any) -> None:
    """The issue's open assess item, assessed under the hash `h1`."""
    insert_stage_row(owner, ASSESSED, **{"assignee": "assess", "input_hash": "h1"} | overrides)


# ---- the plan item, in the database ----


def test_an_assess_close_with_plan_writes_the_plan_item(owner: psycopg.Connection) -> None:
    assess_item(owner, urgent=True)
    owner.execute(CLOSE_AS, ("done", Jsonb(PLAN_CLOSE), ASSESSED))
    assert open_items(owner) == [("plan", "101", [], "h1", "process:board")]
    row = owner.execute(
        "SELECT assignee, subject_repo, subject_type, fields, urgent, claimed_by, not_before "
        "FROM items WHERE kind = 'plan'"
    ).fetchone()
    assert row == (
        "plan",
        REPO,
        "issue",
        {"kind": "plan", "issue": TICKET} | PLANNING,
        True,
        None,
        None,
    )
    assert row is not None
    assert Plan.model_validate(row[3]).subject.label == f"issue {REPO}#101"


@pytest.mark.parametrize(
    ("resolution", "result"),
    [
        ("done", NONE | {"outcome": "plan", "items": ["abcdefgh"]}),
        ("done", PLAN_CLOSE | {"plan": "repositories"}),
        ("done", PLAN_CLOSE | {"outcome": "none"}),
        ("superseded", PLAN_CLOSE),
    ],
    ids=["a session instead", "not an object", "another outcome", "not a run's close"],
)
def test_any_other_close_writes_no_plan_item(
    owner: psycopg.Connection, resolution: str, result: dict[str, Any]
) -> None:
    assess_item(owner)
    owner.execute(CLOSE_AS, (resolution, Jsonb(result), ASSESSED))
    assert open_items(owner) == []


def test_an_open_plan_item_stays_the_issue_s_one(owner: psycopg.Connection) -> None:
    insert_stage_row(owner, PLANNED_ITEM, assignee="plan", input_hash="h0")
    assess_item(owner)
    owner.execute(CLOSE_AS, ("done", Jsonb(PLAN_CLOSE), ASSESSED))
    assert open_items(owner) == [("plan", "101", [], "h0", "session:0a1b2c3d")]


@pytest.mark.parametrize("urgent", [False, True], ids=["ordinary", "urgent"])
def test_a_plan_item_s_close_as_planned_wakes_assess(
    owner: psycopg.Connection, urgent: bool
) -> None:
    insert_stage_row(owner, PLANNED_ITEM, assignee="plan", input_hash="h1", urgent=urgent)
    owner.execute(CLOSE_AS, ("done", Jsonb(PLANNED), PLANNED_ITEM))
    assert open_items(owner) == [("assess", "101", ["planned"], None, "process:board")]
    woken = owner.execute("SELECT urgent, fields FROM items WHERE kind = 'assess'").fetchall()
    assert woken == [(urgent, {"kind": "assess", "issue": TICKET, "pr": None, "note": None})]


def test_the_wake_merges_into_the_issue_s_open_assess_item(owner: psycopg.Connection) -> None:
    assess_item(owner, reasons=["new"])
    insert_stage_row(owner, PLANNED_ITEM, assignee="plan", subject_ref="101")
    owner.execute(CLOSE_AS, ("done", Jsonb(PLANNED), PLANNED_ITEM))
    assert open_items(owner) == [("assess", "101", ["new", "planned"], "h1", "session:0a1b2c3d")]


@pytest.mark.parametrize(
    ("resolution", "result"),
    [
        ("done", PLANNED | {"outcome": "operator", "decision": "abcdefgh"}),
        ("superseded", {"cause": "stale", "input_hash": "h2"}),
        ("rejected", {"reason": "no plan"}),
    ],
    ids=["operator", "stale", "rejected"],
)
def test_any_other_close_of_a_plan_item_wakes_nothing(
    owner: psycopg.Connection, resolution: str, result: dict[str, Any]
) -> None:
    insert_stage_row(owner, PLANNED_ITEM, assignee="plan")
    owner.execute(CLOSE_AS, (resolution, Jsonb(result), PLANNED_ITEM))
    assert open_items(owner) == []


def test_no_run_inserts_a_plan_item(app_url: str, owner: psycopg.Connection) -> None:
    # A run that holds the issue's assess item still writes only its work item (0016).
    assess_item(owner, claimed_by=RUN.identity)
    owner.execute("UPDATE items SET claim_expires = now() + interval '1 hour'")
    with (
        pytest.raises(errors.InsufficientPrivilege, match="items_insert_no_run_stage_item"),
        as_tier(app_url, RUN) as conn,
    ):
        insert_stage_row(
            conn,
            PLANNED_ITEM,
            assignee="plan",
            created_by=RUN.identity,
            created_run=RUN.identity.partition(":")[2],
        )


@pytest.mark.parametrize("name", ["items_write_plan_item", "items_wake_assess_on_plan"])
def test_the_triggers_functions_are_the_owner_s_and_nobody_calls_them(
    app_url: str, owner: psycopg.Connection, name: str
) -> None:
    row = owner.execute(
        "SELECT prosecdef, proconfig, pg_get_userbyid(proowner), proacl::text FROM pg_proc "
        "WHERE pronamespace = 'public'::regnamespace AND proname = %s",
        (name,),
    ).fetchone()
    assert row == (
        True,
        ["search_path=pg_catalog, pg_temp"],
        "board_owner",
        "{board_owner=X/board_owner}",
    )
    callers: list[Caller] = [OPERATOR, SESSION, RECONCILER, RUN]
    for caller in callers:
        with pytest.raises(errors.InsufficientPrivilege), as_tier(app_url, caller) as conn:
            conn.execute(sql.SQL("SELECT {}()").format(sql.Identifier(name)))


# ---- through the board ----


async def plan_item(board: Board, urgent: bool = False) -> dict[str, Any]:
    """An assess run on the issue closes as plan with `plan`: the plan item the board wrote."""
    run, _ = await assessing(board, urgent=urgent)
    await board.call(run, "close_my_item", result=PLAN_CLOSE)
    (plan,) = await pipeline(board)
    return plan


async def planning(board: Board) -> tuple[Identity, str]:
    """The issue's plan item, claimed for a run under the hash it was assessed under: the run
    as a caller, and the item's ID."""
    plan = await plan_item(board)
    claimed = await claim(board, plan["id"], PLAN_RUN, input_hash="hash-1")
    assert claimed["status"] == "claimed"
    return as_run(PLAN_RUN, plan["id"], "plan"), plan["id"]


async def test_an_assess_run_closes_as_plan_and_the_board_writes_the_plan_item(
    board: Board,
) -> None:
    run, item_id = await assessing(board)
    closed = await board.call(run, "close_my_item", result=PLAN_CLOSE)
    assert (closed["item"]["id"], closed["item"]["result"]) == (item_id, PLAN_CLOSE)
    (plan,) = await pipeline(board)
    assert (plan["kind"], plan["subject"], plan["held_by"], plan["created_by"]) == (
        "plan",
        f"issue {REPO}#101",
        None,
        "process:board",
    )
    assert (plan["input_hash"], plan["urgent"], plan["fields"]) == (
        "hash-1",
        False,
        {"kind": "plan", "issue": TICKET} | PLANNING,
    )
    # Queued after assess.
    listed = (await queue(board))["items"]
    assert [(entry["id"], entry["rank"]) for entry in listed] == [(plan["id"], 7)]


async def test_an_urgent_assess_item_s_plan_is_urgent(board: Board) -> None:
    assert (await plan_item(board, urgent=True))["urgent"] is True


async def test_plan_is_for_an_assess_item_on_an_issue(board: Board) -> None:
    run, _ = await assessing(board, 1, PR_ASSESS)
    with pytest.raises(ToolError, match="`plan` is for an assess item on an issue"):
        await board.call(run, "close_my_item", result=PLAN_CLOSE)
    assert (await board.call(run, "my_item"))["open"]


async def test_a_plan_close_without_plan_still_needs_the_session_item(board: Board) -> None:
    run, _ = await assessing(board)
    decision = (await board.call(run, "create_item", item=DECISION))["item"]["id"]
    refused = NONE | {"outcome": "plan", "items": [decision]}
    with pytest.raises(ToolError, match="plan needs `plan`, or a session item"):
        await board.call(run, "close_my_item", result=refused)
    session = (await board.call(run, "create_item", item=SESSION_ITEM))["item"]["id"]
    closed = await board.call(run, "close_my_item", result=refused | {"items": [session]})
    assert "plan" not in closed["item"]["result"]
    # No plan item: the operator's session plans it.
    assert await pipeline(board) == []


async def test_a_plan_item_goes_stale_when_the_issue_changed_after_assess(board: Board) -> None:
    plan = await plan_item(board)
    stale = await claim(board, plan["id"], PLAN_RUN, input_hash="hash-2")
    assert (stale["status"], stale["item"]["open"], stale["item"]["result"]) == (
        "stale",
        False,
        {"cause": "stale", "input_hash": "hash-2"},
    )
    assert "token" not in stale
    # A stale plan wakes nothing: the issue's change wakes assess, from the reconciler.
    assert await pipeline(board) == []


async def test_a_plan_run_reads_the_items_about_its_issue(board: Board) -> None:
    mine = await board.create(MANUAL)
    elsewhere = await board.create(DECISION | {"ticket": {"repo": REPO, "number": 102}})
    run, plan_id = await planning(board)
    shown = await board.call(run, "my_issue_items")
    assert (shown["subject"], shown["more"]) == (f"issue {REPO}#101", False)
    listed = {entry["id"]: entry for entry in shown["items"]}
    assert {mine, plan_id} <= set(listed)
    assert elsewhere not in listed
    # The assess item that handed the issue over, with its result.
    (assessed,) = [entry for entry in shown["items"] if entry["kind"] == "assess"]
    assert assessed["result"]["plan"] == PLANNING
    held = await board.call(run, "my_item")
    assert held["fields"] == {"kind": "plan", "issue": TICKET} | PLANNING


async def test_a_plan_run_s_close_as_planned_wakes_assess(board: Board) -> None:
    run, plan_id = await planning(board)
    with pytest.raises(ToolError, match="a plan run closes with a plan result"):
        await board.call(run, "close_my_item", result=NONE)
    closed = await board.call(run, "close_my_item", result=PLANNED)
    assert (closed["item"]["id"], closed["item"]["result"]) == (
        plan_id,
        PLANNED | {"wanted": [], "friction": [], "decision": None},
    )
    (woken,) = await pipeline(board)
    assert (woken["kind"], woken["subject"], woken["reasons"], woken["created_by"]) == (
        "assess",
        f"issue {REPO}#101",
        ["planned"],
        "process:board",
    )


async def test_a_plan_run_hands_a_choice_to_the_operator(board: Board) -> None:
    run, _ = await planning(board)
    for item, message in (
        (MANUAL, "a plan run's manual item holds no command"),
        (SESSION_ITEM, "a plan run writes decision or manual items, not a session"),
    ):
        with pytest.raises(ToolError, match=message):
            await board.call(run, "create_item", item=item)
    with pytest.raises(ToolError, match="write_work_item is an assess or an incident run's"):
        await board.call(run, "write_work_item", repo=REPO, files=["press/config.yaml"])
    theirs = await board.create(DECISION)
    with pytest.raises(ToolError, match=f"item {theirs} is not a decision item this run wrote"):
        await board.call(
            run, "close_my_item", result=PLANNED | {"outcome": "operator", "decision": theirs}
        )
    mine = (await board.call(run, "create_item", item=DECISION))["item"]["id"]
    result = PLANNED | {"outcome": "operator", "decision": mine}
    assert (await board.call(run, "close_my_item", result=result))["status"] == "closed"
    # The plan's close wakes nothing: the decisions hold the issue, and the last one's close
    # wakes assess.
    assert await pipeline(board) == []
    for decision in (theirs, mine):
        await board.call(AS_OPERATOR, "answer", item_id=decision, option=1)
    (woken,) = await pipeline(board)
    assert woken["reasons"] == ["operator-items-closed"]
