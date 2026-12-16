"""A deploy-check written closed with the outcome of the deploy-check that carried its change
(homelab#3785): a satellite's merge goes live inside homelab's digest PR, and its record
copies that PR's checked outcome, so the wake is the one a run's close would give.

Through the tools against the database, so the wake is the trigger's. The board, the items
and the claim helpers are test_server.py's and test_run_tools.py's. Every repo, number and
run here is invented.
"""

from __future__ import annotations

from typing import Any

import pytest
import test_server
from fastmcp.exceptions import ToolError
from helpers import REPO, SHA_A
from test_assess_run import pipeline
from test_run_tools import DEPLOY_CHECK, RUN_DECISION, STUCK, running
from test_server import AS_OPERATOR, AS_RECONCILER, MANUAL, RESULT, Board

board = test_server.board

# The digest PR that carries the satellite's image, and the issue it references itself.
DIGEST = {"repo": REPO, "number": 300}
CARRIER: dict[str, Any] = DEPLOY_CHECK | {
    "number": DIGEST["number"],
    "merge_sha": SHA_A,
    "issues": [{"repo": REPO, "number": 900}],
}
UNHEALTHY = RESULT | {"outcome": "unhealthy", "summary": "The widget press restarts in a loop."}


async def carrier(board: Board, outcome: str) -> str:
    """The digest PR's deploy-check, closed by its run with `outcome`; its ID."""
    run, item_id, _ = await running(board, CARRIER, "20260101-deploy-check-09")
    if outcome == "stuck":
        decision = RUN_DECISION | {"ticket": CARRIER["issues"][0]}
        written = await board.call(run, "create_item", item=decision)
        result = STUCK | {"decision": written["item"]["id"]}
    else:
        result = RESULT | {"outcome": outcome}
    await board.call(run, "close_my_item", result=result)
    return item_id


async def record(board: Board, closed_as: str, carried_by: str | None) -> dict[str, Any]:
    """The satellite PR's deploy-check (issue 101), written closed."""
    arguments: dict[str, Any] = {"item": DEPLOY_CHECK, "closed_as": closed_as}
    if carried_by is not None:
        arguments["carried_by"] = carried_by
    return (await board.call(AS_RECONCILER, "write_stage_item", **arguments))["item"]


async def assess_101(board: Board) -> list[tuple[list[str], bool]]:
    """Issue 101's open assess items: (reasons, urgent)."""
    return [
        (entry["reasons"], entry["urgent"])
        for entry in await pipeline(board)
        if entry["open"] and entry["kind"] == "assess" and entry["subject"] == f"issue {REPO}#101"
    ]


@pytest.mark.parametrize(("outcome", "urgent"), [("unhealthy", True), ("healthy", False)])
async def test_a_record_carries_the_outcome_and_wakes_as_a_run_s_close_would(
    board: Board, outcome: str, urgent: bool
) -> None:
    carried_by = await carrier(board, outcome)
    written = await record(board, outcome, carried_by)
    assert written["open"] is False
    assert written["result"] == {"outcome": outcome, "carried_by": carried_by}
    shown = await board.call(AS_OPERATOR, "get_item", item_id=written["id"])
    assert (shown["open"], shown["result"]) == (False, written["result"])
    assert await assess_101(board) == [(["deploy-checks-closed"], urgent)]


async def test_a_healthy_record_waits_while_the_operator_holds_the_issue(board: Board) -> None:
    # homelab#3499, as for a run's healthy close: the operator's item holds the issue.
    await board.create(MANUAL)
    await record(board, "healthy", await carrier(board, "healthy"))
    assert await assess_101(board) == []


async def test_a_stuck_record_wakes_assess_on_an_issue_the_operator_holds(board: Board) -> None:
    await board.create(MANUAL)
    await record(board, "stuck", await carrier(board, "stuck"))
    assert await assess_101(board) == [(["deploy-checks-closed"], False)]


async def test_a_record_of_an_unhealthy_change_on_no_issue_wakes_assess_on_its_pr(
    board: Board,
) -> None:
    carried_by = await carrier(board, "unhealthy")
    written = await board.call(
        AS_RECONCILER,
        "write_stage_item",
        item=DEPLOY_CHECK | {"issues": []},
        closed_as="unhealthy",
        carried_by=carried_by,
    )
    assert written["item"]["open"] is False
    assert [
        (entry["subject"], entry["urgent"])
        for entry in await pipeline(board)
        if entry["open"] and entry["kind"] == "assess" and entry["subject"].startswith("pr ")
    ] == [(f"pr {REPO}#202", True)]


async def test_a_deploy_outcome_needs_carried_by(board: Board) -> None:
    with pytest.raises(ToolError, match="name it in carried_by"):
        await record(board, "healthy", None)
    assert await pipeline(board) == []


async def test_carried_by_is_for_a_deploy_outcome_only(board: Board) -> None:
    carried_by = await carrier(board, "healthy")
    with pytest.raises(ToolError, match="carried_by is for a deploy-check written closed"):
        await record(board, "deploys-through-homelab", carried_by)
    with pytest.raises(ToolError, match="carried_by is for a deploy-check written closed"):
        await board.call(
            AS_RECONCILER, "write_stage_item", item=DEPLOY_CHECK, carried_by=carried_by
        )
    assert await assess_101(board) == []


async def test_the_carrier_must_be_a_deploy_check_a_run_closed_with_that_outcome(
    board: Board,
) -> None:
    refused = "is not a deploy-check a run closed as healthy"
    # Open: the digest PR's check has not run yet.
    still_open = CARRIER | {"number": 303}
    opened = (await board.call(AS_RECONCILER, "write_stage_item", item=still_open))["item"]["id"]
    # Not a deploy-check.
    manual = await board.create(MANUAL | {"ticket": {"repo": REPO, "number": 901}})
    await board.call(AS_OPERATOR, "done", item_id=manual)
    # A record, which no run closed.
    other = DEPLOY_CHECK | {"number": 301, "issues": [{"repo": REPO, "number": 902}]}
    written = await board.call(
        AS_RECONCILER, "write_stage_item", item=other, closed_as="nothing-to-deploy"
    )
    # A run closed it, with another outcome.
    unhealthy = await carrier(board, "unhealthy")
    for carried_by in (opened, manual, written["item"]["id"], unhealthy):
        with pytest.raises(ToolError, match=refused):
            await record(board, "healthy", carried_by)
    with pytest.raises(ToolError, match="no item"):
        await record(board, "healthy", "zzzzzzzz")
    assert await assess_101(board) == []


async def test_the_existing_records_are_as_before(board: Board) -> None:
    written = await record(board, "deploys-through-homelab", None)
    assert written["result"] == {"outcome": "deploys-through-homelab"}
    assert await assess_101(board) == [(["deploy-checks-closed"], False)]
