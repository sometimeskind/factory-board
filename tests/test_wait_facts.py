"""What a wait waits for (homelab#4115): an assess run's `wait.on`, the `waits_on` the board
keeps on the dated item, the reconciler's wake of it with `waited-fact` and `woken_by`, and
the board's own wake on `item-closed` and `pr-live` (migrations/0034_wait_facts_wake.sql).

The board, the items and the helpers are test_server.py's, test_assess_run.py's,
test_run_tools.py's and test_carried_deploy_check.py's. Every repo, number and item here is
invented.
"""

from __future__ import annotations

from typing import Any

import pytest
import test_server
from fastmcp.exceptions import ToolError
from helpers import REPO
from pydantic import ValidationError
from test_assess_run import NONE, ahead, assessing, pipeline, waiting
from test_carried_deploy_check import carrier
from test_kinds import ALERT
from test_run_tools import DEPLOY_CHECK, UNHEALTHY, running
from test_server import (
    AS_DISPATCHER,
    AS_OPERATOR,
    AS_RECONCILER,
    MANUAL,
    RESULT,
    TICKET,
    Board,
    claimable,
)

from factory_board.kinds import Assess, AssessResult, parse_stage_item

board = test_server.board

ISSUE_CLOSED: dict[str, Any] = {"fact": "issue-closed", "repo": REPO, "number": 7}
PR_MERGED: dict[str, Any] = {"fact": "pr-merged", "repo": REPO, "number": 202}
PR_LIVE: dict[str, Any] = {"fact": "pr-live", "repo": REPO, "number": 203}
ITEM_CLOSED: dict[str, Any] = {"fact": "item-closed", "id": "abcdefgh"}
# Chunk 2 of the Order list of the parent issue 8.
CHUNK_CLOSED: dict[str, Any] = {"fact": "chunk-closed", "repo": REPO, "number": 8, "chunk": 2}
FACTS = [ISSUE_CLOSED, PR_MERGED, PR_LIVE, ITEM_CLOSED, CHUNK_CLOSED]


def waiting_on(*facts: dict[str, Any], days: int = 7) -> dict[str, Any]:
    """A wait close that names its facts."""
    result = waiting(ahead(days=days))
    return result | {"wait": result["wait"] | {"on": list(facts)}}


# ---- the model ----


def test_a_wait_names_the_five_facts() -> None:
    result = waiting_on(*FACTS)
    parsed = AssessResult.model_validate(result)
    assert parsed.wait is not None and parsed.wait.on is not None
    assert [fact.fact for fact in parsed.wait.on] == [
        "issue-closed",
        "pr-merged",
        "pr-live",
        "item-closed",
        "chunk-closed",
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
        ([{"fact": "chunk-closed", "number": 8, "chunk": 2}], r"chunk-closed\.repo"),
        ([{"fact": "chunk-closed", "repo": REPO, "chunk": 2}], r"chunk-closed\.number"),
        ([{"fact": "chunk-closed", "repo": REPO, "number": 8}], r"chunk-closed\.chunk"),
        ([CHUNK_CLOSED | {"chunk": 0}], r"chunk-closed\.chunk"),
        ([CHUNK_CLOSED | {"chunk": -1}], r"chunk-closed\.chunk"),
        ([CHUNK_CLOSED | {"chunk": 1.5}], r"chunk-closed\.chunk"),
        ([CHUNK_CLOSED | {"chunk": "2"}], r"chunk-closed\.chunk"),
        ([CHUNK_CLOSED | {"chunk": True}], r"chunk-closed\.chunk"),
        ([CHUNK_CLOSED | {"chunk": None}], r"chunk-closed\.chunk"),
        ([ISSUE_CLOSED | {"chunk": 2}], r"issue-closed\.chunk"),
        ([ISSUE_CLOSED, ISSUE_CLOSED], "a fact is named twice"),
        ([CHUNK_CLOSED, CHUNK_CLOSED], "a fact is named twice"),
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
    assert len(parsed.waits_on) == len(FACTS)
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


async def test_the_reconciler_wakes_a_wait_on_a_chunk(board: Board) -> None:
    # Two facts that differ only in `chunk` are two facts, on the wait and on the wake.
    third = CHUNK_CLOSED | {"chunk": 3}
    dated = await dated_waiting(board, CHUNK_CLOSED, third)
    written: dict[str, Any] = {}
    for fact, woken_by in (
        (CHUNK_CLOSED, [CHUNK_CLOSED]),
        (third, [CHUNK_CLOSED, third]),
        (CHUNK_CLOSED, [CHUNK_CLOSED, third]),
    ):
        written = await board.call(
            AS_RECONCILER, "write_stage_item", item=woken(fact), reasons=["waited-fact"]
        )
        assert (written["status"], written["item"]["id"]) == ("already open", dated)
        assert written["item"]["fields"]["woken_by"] == woken_by
    item = written["item"]
    assert (item["reasons"], item["deferred_until"]) == (["dated", "waited-fact"], None)
    assert item["fields"]["waits_on"] == [CHUNK_CLOSED, third]
    assert await claimable(board) == [dated]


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


# ---- the board wakes a wait on a fact it sees ----

# An operator's item on another issue, so its close wakes nothing on issue 101 itself.
ELSEWHERE: dict[str, Any] = MANUAL | {"ticket": {"repo": REPO, "number": 901}}
# PR 203's deploy-check, which names no issue: its close wakes no issue's assess item.
LIVE_CHECK: dict[str, Any] = DEPLOY_CHECK | {"number": PR_LIVE["number"], "issues": []}


def closed(item_id: str) -> dict[str, Any]:
    return {"fact": "item-closed", "id": item_id}


async def issue_101(board: Board) -> list[dict[str, Any]]:
    """Issue 101's open assess items."""
    return [
        entry
        for entry in await pipeline(board)
        if entry["open"] and entry["kind"] == "assess" and entry["subject"] == f"issue {REPO}#101"
    ]


async def dated_on(board: Board, *facts: dict[str, Any]) -> str:
    """Issue 101's dated assess item, written by a run's wait on `facts`; its ID."""
    run, _ = await assessing(board)
    await board.call(run, "close_my_item", result=waiting_on(*facts))
    (dated,) = await issue_101(board)
    return dated["id"]


async def assert_woken(board: Board, dated: str, *facts: dict[str, Any]) -> None:
    (item,) = await issue_101(board)
    assert item["id"] == dated
    assert (item["reasons"], item["deferred_until"]) == (["dated", "waited-fact"], None)
    assert item["fields"]["woken_by"] == list(facts)
    assert item["urgent"] is False
    assert dated in await claimable(board)


async def assert_still_dated(board: Board, dated: str) -> None:
    (item,) = await issue_101(board)
    assert item["id"] == dated
    assert item["reasons"] == ["dated"]
    assert item["deferred_until"] is not None
    assert "woken_by" not in item["fields"]
    assert dated not in await claimable(board)


@pytest.mark.parametrize("verb", ["done", "reject"])
async def test_an_item_s_close_wakes_the_wait_on_it(board: Board, verb: str) -> None:
    mine = await board.create(ELSEWHERE)
    dated = await dated_on(board, closed(mine), PR_MERGED)
    arguments = {"reason": "not needed"} if verb == "reject" else {}
    await board.call(AS_OPERATOR, verb, item_id=mine, **arguments)
    await assert_woken(board, dated, closed(mine))
    (item,) = await issue_101(board)
    assert item["fields"]["waits_on"] == [closed(mine), PR_MERGED]
    # The fields are still the model's.
    parsed = parse_stage_item(item["fields"])
    assert isinstance(parsed, Assess) and parsed.woken_by is not None


async def test_another_item_s_close_wakes_nothing(board: Board) -> None:
    mine = await board.create(ELSEWHERE)
    other = await board.create(MANUAL | {"ticket": {"repo": REPO, "number": 902}})
    dated = await dated_on(board, closed(mine))
    await board.call(AS_OPERATOR, "done", item_id=other)
    await assert_still_dated(board, dated)


async def test_a_healthy_run_s_close_of_the_pr_s_deploy_check_wakes_its_pr_live_wait(
    board: Board,
) -> None:
    dated = await dated_on(board, PR_LIVE, ISSUE_CLOSED)
    run, _, _ = await running(board, LIVE_CHECK)
    await board.call(run, "close_my_item", result=RESULT)
    await assert_woken(board, dated, PR_LIVE)


async def test_a_healthy_record_carried_by_another_pr_wakes_the_pr_live_wait(
    board: Board,
) -> None:
    carried_by = await carrier(board, "healthy")
    dated = await dated_on(board, PR_LIVE)
    written = await board.call(
        AS_RECONCILER,
        "write_stage_item",
        item=LIVE_CHECK,
        closed_as="healthy",
        carried_by=carried_by,
    )
    assert written["item"]["open"] is False
    await assert_woken(board, dated, PR_LIVE)


async def test_an_unhealthy_close_or_a_record_for_a_fact_wakes_no_pr_live_wait(
    board: Board,
) -> None:
    dated = await dated_on(board, PR_LIVE)
    run, _, _ = await running(board, LIVE_CHECK)
    await board.call(run, "close_my_item", result=UNHEALTHY)
    await assert_still_dated(board, dated)
    await board.call(
        AS_RECONCILER, "write_stage_item", item=LIVE_CHECK, closed_as="nothing-to-deploy"
    )
    await assert_still_dated(board, dated)
    # Another PR's healthy close is not this one's.
    other, _, _ = await running(board, LIVE_CHECK | {"number": 204}, "20260101-deploy-check-02")
    await board.call(other, "close_my_item", result=RESULT)
    await assert_still_dated(board, dated)


async def test_a_wait_on_an_item_closed_already_is_woken_at_once(board: Board) -> None:
    mine = await board.create(ELSEWHERE)
    await board.call(AS_OPERATOR, "done", item_id=mine)
    dated = await dated_on(board, PR_MERGED, closed(mine))
    await assert_woken(board, dated, closed(mine))


async def test_a_wait_on_a_pr_live_already_is_woken_at_once(board: Board) -> None:
    run, _, _ = await running(board, LIVE_CHECK)
    await board.call(run, "close_my_item", result=RESULT)
    dated = await dated_on(board, PR_LIVE)
    await assert_woken(board, dated, PR_LIVE)


async def test_a_wait_on_a_fact_not_true_yet_stays_dated(board: Board) -> None:
    # The item is open, and the PR's deploy-check is open.
    mine = await board.create(ELSEWHERE)
    await board.call(AS_RECONCILER, "write_stage_item", item=LIVE_CHECK)
    dated = await dated_on(board, closed(mine), PR_LIVE, CHUNK_CLOSED)
    await assert_still_dated(board, dated)


async def test_a_wait_on_a_pr_whose_last_check_was_not_healthy_stays_dated(
    board: Board,
) -> None:
    run, _, _ = await running(board, LIVE_CHECK)
    await board.call(run, "close_my_item", result=UNHEALTHY)
    dated = await dated_on(board, PR_LIVE)
    await assert_still_dated(board, dated)


async def test_a_wake_on_a_held_item_waits_and_goes_to_the_next_item(board: Board) -> None:
    mine = await board.create(ELSEWHERE)
    dated = await dated_on(board, closed(mine))
    # A wake made the dated item due, and a run holds it.
    run, held = await assessing(board, 2)
    assert held == dated
    await board.call(AS_OPERATOR, "done", item_id=mine)
    shown = await board.call(run, "my_item")
    assert shown["pending_reasons"] == ["waited-fact"]
    assert shown["reasons"] == ["dated"]
    # The run's close hands the wake to the issue's next assess item, with the fact.
    await board.call(run, "close_my_item", result=NONE)
    (item,) = await issue_101(board)
    assert item["id"] != held
    assert (item["reasons"], item["deferred_until"]) == (["waited-fact"], None)
    assert item["fields"]["woken_by"] == [closed(mine)]


# ---- a wake is not the operator acting on the woken issue ----


def acts(conn: Any) -> list[tuple[str, str]]:
    """The issues `operator_acts` says the operator acted on."""
    return conn.execute(
        "SELECT subject_repo, subject_ref FROM operator_acts ORDER BY subject_ref::int"
    ).fetchall()


@pytest.mark.parametrize("verb", ["done", "reject"])
async def test_the_operator_s_close_that_wakes_a_wait_is_no_act_on_the_woken_issue(
    board: Board, conn: Any, verb: str
) -> None:
    mine = await board.create(ELSEWHERE)
    dated = await dated_on(board, closed(mine))
    assert acts(conn) == []
    arguments = {"reason": "not needed"} if verb == "reject" else {}
    await board.call(AS_OPERATOR, verb, item_id=mine, **arguments)
    await assert_woken(board, dated, closed(mine))
    # The close is the operator's act on its own issue (901), not on issue 101 it woke, so
    # 101's fix-forward count does not start again.
    assert acts(conn) == [(REPO, "901")]
    # The operator's own verb on the woken item is an act on its issue.
    await board.call(AS_OPERATOR, "bump", item_id=dated)
    assert acts(conn) == [(REPO, "101"), (REPO, "901")]


async def test_the_operator_s_close_that_wakes_a_held_item_is_no_act_on_its_issue(
    board: Board, conn: Any
) -> None:
    mine = await board.create(ELSEWHERE)
    dated = await dated_on(board, closed(mine))
    run, held = await assessing(board, 2)
    assert held == dated
    await board.call(AS_OPERATOR, "done", item_id=mine)
    assert (await board.call(run, "my_item"))["pending_reasons"] == ["waited-fact"]
    assert acts(conn) == [(REPO, "901")]
    # The run's close hands the wake on; that is no act of the operator's either.
    await board.call(run, "close_my_item", result=NONE)
    (item,) = await issue_101(board)
    assert item["fields"]["woken_by"] == [closed(mine)]
    assert acts(conn) == [(REPO, "901")]
