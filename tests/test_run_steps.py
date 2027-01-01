"""A step by hand that a run writes (homelab#4866): a `manual` item that names where its steps
are written, and never a command.

Every repo, path, heading and run here is invented.
"""

from __future__ import annotations

from typing import Any

import psycopg
import pytest
import test_server
from fastmcp.exceptions import ToolError
from helpers import REPO
from test_assess_run import NONE, assessing, pipeline
from test_hook import INCIDENT_RUN
from test_incident_fold import held_page
from test_plan_kind import planning
from test_run_tools import DEPLOY_CHECK, as_run, running
from test_server import AS_OPERATOR, MANUAL, REVIEW, TICKET, WORK, Board

from factory_board.auth import Identity
from factory_board.kinds import RUN_CREATES
from factory_board.store import Store

board = test_server.board

STEPS = {"repo": "example/other", "path": "docs/press.md", "heading": "Oil the press by hand"}
STEPS_URL = "https://github.com/example/other/blob/HEAD/docs/press.md"
STEP: dict[str, Any] = {
    "kind": "manual",
    "ticket": TICKET,
    "summary": "The press needs oil.",
    "machine": "workstation",
    "steps": STEPS,
}
CONFIRMATION = (
    f'manual for issue {REPO}#101: the steps under "Oil the press by hand" in docs/press.md '
    "of example/other"
)
STAGES = sorted(stage for stage, kinds in RUN_CREATES.items() if "decision" in kinds)


async def run_of(stage: str, board: Board, store: Store, conn: psycopg.Connection) -> Identity:
    """A run of the stage, holding an item of it."""
    if stage == "assess":
        return (await assessing(board))[0]
    if stage == "plan":
        return (await planning(board))[0]
    if stage == "incident":
        return as_run((await held_page(store, conn)).id, INCIDENT_RUN, stage)
    item = {"deploy-check": DEPLOY_CHECK, "review": REVIEW, "work": WORK}[stage]
    return (await running(board, item, f"20260101-{stage}-01"))[0]


def test_the_stages_whose_runs_may_write_a_decision() -> None:
    assert STAGES == ["assess", "deploy-check", "incident", "plan", "review", "work"]


@pytest.mark.parametrize("stage", STAGES)
async def test_a_run_that_may_write_a_decision_writes_a_step_and_no_command(
    board: Board, store: Store, conn: psycopg.Connection, stage: str
) -> None:
    run = await run_of(stage, board, store, conn)
    with pytest.raises(ToolError, match=f"{stage} run's manual item holds no command"):
        await board.call(run, "create_item", item=MANUAL)
    with pytest.raises(ToolError):
        await board.call(run, "create_item", item=MANUAL | {"steps": STEPS})
    assert (await board.call(AS_OPERATOR, "list_items"))["items"] == []

    written = await board.call(run, "create_item", item=STEP)
    assert (written["status"], written["confirmation"]) == ("created", CONFIRMATION)
    item = await board.call(AS_OPERATOR, "get_item", item_id=written["item"]["id"])
    assert (item["kind"], item["held_by"], item["created_by"]) == (
        "manual",
        "human:operator",
        run.caller.identity,
    )
    assert (item["steps"], item["url"], item["commands"]) == (STEPS, STEPS_URL, [])
    assert item["urgent"] is (stage == "incident")


@pytest.mark.parametrize(
    "bad",
    [
        {"path": "../press.md"},
        {"path": "docs/../../press.md"},
        {"path": "/docs/press.md"},
        {"path": "docs/press.md\nmake widgets"},
        {"heading": "Oil the press\nmake widgets"},
        {"heading": ""},
        {"command": "make widgets"},
    ],
)
async def test_a_bad_pointer_is_refused(board: Board, bad: dict[str, Any]) -> None:
    run, _, _ = await running(board)
    with pytest.raises(ToolError):
        await board.call(run, "create_item", item=STEP | {"steps": STEPS | bad})
    assert (await board.call(AS_OPERATOR, "list_items"))["items"] == []


@pytest.mark.parametrize(
    ("verb", "arguments", "resolution"),
    [
        ("done", {}, "done"),
        ("reply", {"text": "The press has no oil cap."}, "replied"),
        ("reject", {"reason": "the press is sold"}, "rejected"),
    ],
)
async def test_a_run_s_step_closes_as_any_operator_item(
    board: Board, verb: str, arguments: dict[str, Any], resolution: str
) -> None:
    run, _ = await assessing(board)
    step = (await board.call(run, "create_item", item=STEP))["item"]["id"]
    # It holds its issue: the assess run hands the issue to the operator with it.
    result = NONE | {"outcome": "operator", "items": [step]}
    assert (await board.call(run, "close_my_item", result=result))["status"] == "closed"
    assert await pipeline(board) == []

    closed = await board.call(AS_OPERATOR, verb, item_id=step, **arguments)
    assert closed["confirmation"].startswith(CONFIRMATION)
    shown = await board.call(AS_OPERATOR, "get_item", item_id=step)
    assert (shown["open"], shown["resolution"]) == (False, resolution)
    (woken,) = await pipeline(board)
    assert (woken["kind"], woken["reasons"]) == ("assess", ["operator-items-closed"])
