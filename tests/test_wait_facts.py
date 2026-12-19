"""What a wait waits for (homelab#4115): an assess run's `wait.on`, the `waits_on` the board
keeps on the dated item, and the reconciler's wake of it with `waited-fact` and `woken_by`.

The board, the items and the helpers are test_server.py's and test_assess_run.py's. Every
repo, number and item here is invented.
"""

from __future__ import annotations

from typing import Any

import pytest
import test_server
from fastmcp.exceptions import ToolError
from helpers import REPO
from pydantic import ValidationError
from test_assess_run import ahead, assessing, pipeline, waiting
from test_kinds import ALERT
from test_server import AS_DISPATCHER, AS_RECONCILER, TICKET, Board, claimable

from factory_board.kinds import Assess, AssessResult, parse_stage_item

board = test_server.board

ISSUE_CLOSED: dict[str, Any] = {"fact": "issue-closed", "repo": REPO, "number": 7}
PR_MERGED: dict[str, Any] = {"fact": "pr-merged", "repo": REPO, "number": 202}
PR_LIVE: dict[str, Any] = {"fact": "pr-live", "repo": REPO, "number": 203}
ITEM_CLOSED: dict[str, Any] = {"fact": "item-closed", "id": "abcdefgh"}
FACTS = [ISSUE_CLOSED, PR_MERGED, PR_LIVE, ITEM_CLOSED]


def waiting_on(*facts: dict[str, Any], days: int = 7) -> dict[str, Any]:
    """A wait close that names its facts."""
    result = waiting(ahead(days=days))
    return result | {"wait": result["wait"] | {"on": list(facts)}}


# ---- the model ----


def test_a_wait_names_the_four_facts() -> None:
    result = waiting_on(*FACTS)
    parsed = AssessResult.model_validate(result)
    assert parsed.wait is not None and parsed.wait.on is not None
    assert [fact.fact for fact in parsed.wait.on] == [
        "issue-closed",
        "pr-merged",
        "pr-live",
        "item-closed",
    ]
    assert parsed.model_dump(mode="json")["wait"]["on"] == FACTS
    # Without `on` the wait reads as before: no key in the result.
    plain = AssessResult.model_validate(waiting(ahead(days=7)))
    assert plain.wait is not None and plain.wait.on is None
    assert "on" not in plain.model_dump(mode="json")["wait"]


@pytest.mark.parametrize(
    ("facts", "message"),
    [
        ([], "at least 1"),
        ([ISSUE_CLOSED | {"number": number} for number in range(1, 12)], "at most 10"),
        ([ISSUE_CLOSED | {"fact": "pr-closed"}], "does not match any of the expected"),
        ([{"repo": REPO, "number": 7}], "fact"),
        ([{"fact": "issue-closed", "repo": REPO}], r"issue-closed\.number"),
        ([{"fact": "pr-merged", "number": 7}], r"pr-merged\.repo"),
        ([{"fact": "pr-live", "repo": REPO}], r"pr-live\.number"),
        ([{"fact": "item-closed"}], r"item-closed\.id"),
        ([{"fact": "item-closed", "id": "ABC"}], r"item-closed\.id"),
        ([ITEM_CLOSED | {"repo": REPO}], r"item-closed\.repo"),
        ([ISSUE_CLOSED, ISSUE_CLOSED], "a fact is named twice"),
    ],
)
def test_a_wait_refuses_any_other_fact(facts: list[dict[str, Any]], message: str) -> None:
    result = waiting(ahead(days=7))
    with pytest.raises(ValidationError, match=message):
        AssessResult.model_validate(result | {"wait": result["wait"] | {"on": facts}})


def test_an_assess_item_on_an_alert_or_a_bug_seen_waits_on_nothing() -> None:
    on_issue = parse_stage_item({"kind": "assess", "issue": TICKET, "waits_on": FACTS})
    assert isinstance(on_issue, Assess) and on_issue.waits_on is not None
    on_pr = parse_stage_item(
        {"kind": "assess", "pr": {"repo": REPO, "number": 202}, "woken_by": [ISSUE_CLOSED]}
    )
    assert isinstance(on_pr, Assess) and on_pr.woken_by is not None
    for field in ("waits_on", "woken_by"):
        with pytest.raises(ValidationError, match="for an item on an issue or a PR"):
            parse_stage_item({"kind": "assess", "alert": ALERT, field: [ISSUE_CLOSED]})


# ---- the dated item keeps them ----


async def test_a_wait_s_facts_go_onto_the_dated_item(board: Board) -> None:
    run, _ = await assessing(board)
    await board.call(run, "close_my_item", result=waiting_on(*FACTS))
    (dated,) = await pipeline(board)
    assert dated["reasons"] == ["dated"]
    assert dated["deferred_until"] is not None
    assert dated["fields"] == {
        "kind": "assess",
        "issue": TICKET,
        "pr": None,
        "note": "The soak has run a week.",
        "waits_on": FACTS,
    }
    # The fields are the model's.
    parsed = parse_stage_item(dated["fields"])
    assert isinstance(parsed, Assess) and parsed.waits_on is not None
    assert len(parsed.waits_on) == 4
    # It is still in no queue before its date.
    assert (await board.call(AS_DISPATCHER, "list_claimable"))["items"] == []


async def test_a_wake_that_waited_takes_the_facts_too(board: Board) -> None:
    mine = await board.create(test_server.MANUAL)
    run, _ = await assessing(board)
    await board.call(test_server.AS_OPERATOR, "done", item_id=mine)
    await board.call(run, "close_my_item", result=waiting_on(PR_MERGED))
    (woken,) = await pipeline(board)
    assert (woken["reasons"], woken["deferred_until"], woken["fields"]["waits_on"]) == (
        ["operator-items-closed", "dated"],
        None,
        [PR_MERGED],
    )


async def test_a_wait_on_a_pr_keeps_its_facts(board: Board) -> None:
    run, _ = await assessing(board, 1, {"kind": "assess", "pr": {"repo": REPO, "number": 202}})
    await board.call(run, "close_my_item", result=waiting_on(PR_LIVE, days=1))
    (dated,) = await pipeline(board)
    assert (dated["subject"], dated["fields"]["waits_on"]) == (f"pr {REPO}#202", [PR_LIVE])


# ---- the reconciler wakes a wait on a fact GitHub shows ----


async def dated_waiting(board: Board, *facts: dict[str, Any]) -> str:
    run, _ = await assessing(board)
    await board.call(run, "close_my_item", result=waiting_on(*facts))
    (dated,) = await pipeline(board)
    return dated["id"]


def woken(*facts: dict[str, Any]) -> dict[str, Any]:
    return {"kind": "assess", "issue": TICKET, "woken_by": list(facts)}


async def test_the_reconciler_wakes_the_dated_item_with_waited_fact(board: Board) -> None:
    dated = await dated_waiting(board, ISSUE_CLOSED, PR_MERGED)
    written = await board.call(
        AS_RECONCILER, "write_stage_item", item=woken(ISSUE_CLOSED), reasons=["waited-fact"]
    )
    item = written["item"]
    assert (written["status"], item["id"]) == ("already open", dated)
    assert (item["reasons"], item["deferred_until"]) == (["dated", "waited-fact"], None)
    assert item["fields"]["waits_on"] == [ISSUE_CLOSED, PR_MERGED]
    assert item["fields"]["woken_by"] == [ISSUE_CLOSED]
    assert await claimable(board) == [dated]
    # The second fact is appended; the first again changes nothing.
    for fact in (PR_MERGED, ISSUE_CLOSED):
        written = await board.call(
            AS_RECONCILER, "write_stage_item", item=woken(fact), reasons=["waited-fact"]
        )
    assert written["item"]["reasons"] == ["dated", "waited-fact"]
    assert written["item"]["fields"]["woken_by"] == [ISSUE_CLOSED, PR_MERGED]
    parsed = parse_stage_item(written["item"]["fields"])
    assert isinstance(parsed, Assess) and parsed.woken_by is not None


async def test_a_waited_fact_with_no_open_item_writes_one(board: Board) -> None:
    written = await board.call(
        AS_RECONCILER, "write_stage_item", item=woken(PR_MERGED), reasons=["waited-fact"]
    )
    assert written["status"] == "created"
    assert written["item"]["reasons"] == ["waited-fact"]
    assert written["item"]["fields"]["woken_by"] == [PR_MERGED]
    assert "waits_on" not in written["item"]["fields"]


@pytest.mark.parametrize(
    ("item", "reasons", "message"),
    [
        ({"kind": "assess", "issue": TICKET}, ["waited-fact"], "goes with woken_by"),
        (woken(ISSUE_CLOSED), [], "goes with woken_by"),
        (woken(ISSUE_CLOSED), ["changed"], "goes with woken_by"),
        (woken(ITEM_CLOSED), ["waited-fact"], "the board's to wake"),
        (woken(PR_LIVE), ["waited-fact"], "the board's to wake"),
        (
            {"kind": "assess", "issue": TICKET, "waits_on": [ISSUE_CLOSED]},
            [],
            "waits_on is the board's",
        ),
    ],
)
async def test_the_reconciler_s_waited_fact_names_a_github_fact(
    board: Board, item: dict[str, Any], reasons: list[str], message: str
) -> None:
    with pytest.raises(ToolError, match=message):
        await board.call(AS_RECONCILER, "write_stage_item", item=item, reasons=reasons)
    assert await pipeline(board) == []
