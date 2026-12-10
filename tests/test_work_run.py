"""A work run: its result, and the issue's next work item, which the board writes when a PR
whose work run said `more` is live and healthy.

The board, the items and the claim helper are test_server.py's. Every repo, number and run
here is invented.
"""

from __future__ import annotations

from typing import Any

import pytest
import test_server
from fastmcp.exceptions import ToolError
from helpers import REPO, SHA_A
from psycopg.types.json import Jsonb
from pydantic import ValidationError
from test_assess_run import CHECKS, FILES, NONE, assessing, pipeline
from test_run_tools import DEPLOY_CHECK, as_run, running
from test_server import AS_OPERATOR, DECISION, MANUAL, RESULT, TICKET, WORK, Board, claim, staged

from factory_board.auth import Identity
from factory_board.kinds import IssueWork, WorkResult

board = test_server.board

PR = {"repo": REPO, "number": 202}
READY: dict[str, Any] = {
    "kind": "work",
    "wanted": [],
    "friction": [],
    "outcome": "ready",
    "summary": "The press config is moved.",
    "pr": PR,
    "head_sha": SHA_A,
    "more": False,
    "decision": None,
    "note": None,
}
MORE = READY | {"more": True}
GAVE_UP = READY | {
    "outcome": "gave-up",
    "summary": "CI fails on a test the diff does not touch.",
    "head_sha": None,
}
UNHEALTHY = RESULT | {"outcome": "unhealthy", "summary": "The widget press restarts in a loop."}


async def working(board: Board, number: int = 1, **work: Any) -> tuple[Identity, str]:
    """The issue's work item, written by an assess run and claimed for a work run: the run
    as a caller, and the item's ID."""
    run, _ = await assessing(board, number)
    written = await board.call(run, "write_work_item", repo=REPO, files=FILES, **work)
    item_id = written["item"]["id"]
    await board.call(run, "close_my_item", result=NONE | {"outcome": "work", "work": item_id})
    return await taken(board, item_id, number, input_hash="hash-1")


async def taken(board: Board, item_id: str, number: int, **claimed: Any) -> tuple[Identity, str]:
    """A work item claimed for a run. An issue's item is claimed with the issue's hash; a
    continuation item takes none."""
    run_id = f"20260101-work-0{number}"
    await claim(board, item_id, run_id, **claimed)
    return as_run(run_id, item_id, "work"), item_id


async def live(board: Board, result: dict[str, Any] = RESULT, number: int = 1) -> None:
    """The PR's deploy check, closed by its run."""
    run, _, _ = await running(board, DEPLOY_CHECK, f"20260101-deploy-check-0{number}")
    await board.call(run, "close_my_item", result=result)


async def open_items(board: Board) -> list[tuple[str, str]]:
    return [(e["kind"], e["created_by"]) for e in await pipeline(board) if e["open"]]


# ---- the models ----


def test_a_work_result_fits_its_outcome() -> None:
    assert WorkResult.model_validate(READY).model_dump(mode="json") == READY
    # `kind` and the empty fields may be left out.
    short = {"outcome": "ready", "summary": "Done.", "pr": PR, "head_sha": SHA_A}
    assert WorkResult.model_validate(short).more is False
    assert WorkResult.model_validate(MORE | {"note": "The press chart pins its CRDs."}).more is True
    # A run may give up before it has a PR.
    assert WorkResult.model_validate(GAVE_UP | {"pr": None}).pr is None
    fork = GAVE_UP | {"outcome": "fork", "decision": "abcdefgh"}
    assert WorkResult.model_validate(fork).decision == "abcdefgh"


@pytest.mark.parametrize(
    ("result", "message"),
    [
        (READY | {"pr": None}, "ready needs `pr` and `head_sha`"),
        (READY | {"head_sha": None}, "ready needs `pr` and `head_sha`"),
        (READY | {"decision": "abcdefgh"}, "`decision` is for the outcome fork only"),
        (GAVE_UP | {"head_sha": SHA_A}, "`head_sha` is for the outcome ready only"),
        (GAVE_UP | {"more": True}, "`more` is for the outcome ready only"),
        (GAVE_UP | {"outcome": "fork"}, "fork needs `decision`"),
        (READY | {"note": "x" * 301}, "note"),
        (READY | {"note": "two\nlines"}, "note"),
        (READY | {"merged": True}, "merged"),
    ],
)
def test_a_work_result_that_does_not_fit_is_refused(result: dict[str, Any], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        WorkResult.model_validate(result)


def test_an_issue_s_work_item_says_how_many_prs_it_takes() -> None:
    base = {"issue": TICKET, "repo": REPO, "files": FILES}
    assert IssueWork.model_validate(base).pull_requests == 1
    assert IssueWork.model_validate(base | {"pull_requests": 3, "follows": PR}).follows is not None
    for count in (0, 4):
        with pytest.raises(ValidationError, match="pull_requests"):
            IssueWork.model_validate(base | {"pull_requests": count})


# ---- the close ----


async def test_a_work_run_closes_with_its_pr(board: Board) -> None:
    run, item_id = await working(board, pull_requests=2)
    with pytest.raises(ToolError, match="a work run closes with a work result"):
        await board.call(run, "close_my_item", result=RESULT)
    closed = await board.call(run, "close_my_item", result=MORE)
    assert (closed["status"], closed["item"]["id"], closed["item"]["result"]) == (
        "closed",
        item_id,
        MORE,
    )
    # Nothing follows from the close itself: the PR is reviewed, merged and checked first.
    assert await open_items(board) == []


async def test_a_continuation_item_s_run_closes_with_a_work_result_too(board: Board) -> None:
    item_id = await staged(board, WORK)
    run, _ = await taken(board, item_id, 2)
    # The PR is the item's own.
    with pytest.raises(ToolError, match=f"`pr` is the PR this item is about: {REPO}#203"):
        await board.call(run, "close_my_item", result=READY)
    result = READY | {"pr": {"repo": REPO, "number": 203}}
    assert (await board.call(run, "close_my_item", result=result))["status"] == "closed"


async def test_an_issue_s_work_run_names_a_pr_in_the_item_s_repo(board: Board) -> None:
    run, _ = await working(board)
    elsewhere = READY | {"pr": {"repo": "example/other", "number": 202}}
    with pytest.raises(ToolError, match=f"`pr` is a PR in the work item's repo, {REPO}"):
        await board.call(run, "close_my_item", result=elsewhere)


async def test_a_fork_names_a_decision_item_the_run_wrote(board: Board) -> None:
    run, _ = await working(board)
    with pytest.raises(ToolError, match="a work run writes decision items, not a manual"):
        await board.call(run, "create_item", item=MANUAL)
    fork = GAVE_UP | {"outcome": "fork", "summary": "The issue does not say which press."}
    theirs = await board.create(DECISION)
    with pytest.raises(ToolError, match="not a decision item this run wrote"):
        await board.call(run, "close_my_item", result=fork | {"decision": theirs})
    decision = (await board.call(run, "create_item", item=DECISION))["item"]["id"]
    closed = await board.call(run, "close_my_item", result=fork | {"decision": decision})
    assert closed["status"] == "closed"


async def test_the_work_item_tool_takes_the_number_of_prs(board: Board) -> None:
    run, _ = await assessing(board)
    for count in (0, 4):
        with pytest.raises(ToolError):
            await board.call(run, "write_work_item", repo=REPO, files=FILES, pull_requests=count)
    written = await board.call(run, "write_work_item", repo=REPO, files=FILES, pull_requests=3)
    assert written["item"]["fields"]["pull_requests"] == 3


# ---- the issue's next work item ----


async def test_a_healthy_pr_whose_run_said_more_gets_the_issue_s_next_work_item(
    board: Board,
) -> None:
    run, first = await working(
        board, pull_requests=2, evidence=["the widgets Application"], done_when=CHECKS
    )
    await board.call(run, "close_my_item", result=MORE)
    await live(board)
    (item,) = [entry for entry in await pipeline(board) if entry["open"]]
    # The issue's work goes on: no assess item, and the next item is made from the first.
    assert (item["kind"], item["subject"], item["created_by"], item["held_by"]) == (
        "work",
        f"issue {REPO}#101",
        "process:board",
        None,
    )
    assert item["id"] != first and item["input_hash"] == "hash-1"
    assert item["fields"] == {
        "kind": "work",
        "issue": TICKET,
        "repo": REPO,
        "files": FILES,
        "evidence": ["the widgets Application"],
        "pull_requests": 2,
        "follows": PR,
        "done_when": CHECKS,
    }
    assert IssueWork.model_validate(item["fields"]).follows is not None
    queue = await board.call(test_server.AS_DISPATCHER, "list_claimable")
    assert [entry["kind"] for entry in queue["items"]] == ["work"]


@pytest.mark.parametrize(
    ("close", "check", "urgent"),
    [
        (READY, RESULT, False),
        (MORE, UNHEALTHY, True),
        (GAVE_UP, RESULT, False),
    ],
)
async def test_without_more_or_with_an_unhealthy_change_assess_is_woken(
    board: Board, close: dict[str, Any], check: dict[str, Any], urgent: bool
) -> None:
    run, _ = await working(board)
    await board.call(run, "close_my_item", result=close)
    await live(board, check)
    assert [(e["kind"], e["reasons"], e["urgent"]) for e in await pipeline(board) if e["open"]] == [
        ("assess", ["deploy-checks-closed"], urgent)
    ]


async def test_the_last_work_run_on_the_pr_is_the_one_that_counts(board: Board) -> None:
    run, _ = await working(board)
    await board.call(run, "close_my_item", result=MORE)
    # The PR went back to work (a review block), and that run no longer says more.
    again, _ = await taken(board, await staged(board, WORK | {"number": 202}), 2)
    await board.call(again, "close_my_item", result=READY)
    await live(board)
    assert await open_items(board) == [("assess", "process:board")]


async def test_a_run_on_another_issue_can_t_speak_for_this_one(board: Board, conn: Any) -> None:
    # Issue 101 has had its work item, and its PR 202 was closed on without `more`.
    run, _ = await working(board)
    await board.call(run, "close_my_item", result=READY)
    # A run that held another issue's work item names 202 with `more`, later.
    conn.execute(
        """
        INSERT INTO items (id, assignee, subject_repo, subject_type, subject_ref, kind, fields,
                           created_by, closed_at, resolution, result)
        VALUES ('zzzzzzzz', 'work', %s, 'issue', '999', 'work', %s, 'run:20260101-assess-09',
                now() + interval '1 minute', 'done', %s)
        """,
        (
            REPO,
            Jsonb(
                {
                    "kind": "work",
                    "issue": {"repo": REPO, "number": 999},
                    "repo": REPO,
                    "files": FILES,
                }
            ),
            Jsonb(MORE),
        ),
    )
    await live(board)
    assert await open_items(board) == [("assess", "process:board")]


async def test_a_pr_no_work_run_closed_on_wakes_assess_as_before(board: Board) -> None:
    await live(board)
    assert await open_items(board) == [("assess", "process:board")]


async def test_the_board_writes_no_fourth_work_item(board: Board, conn: Any) -> None:
    run, _ = await working(board, 1, pull_requests=3)
    await board.call(run, "close_my_item", result=MORE)
    await live(board, number=1)
    for number in (2, 3):
        (item,) = [entry for entry in await pipeline(board) if entry["open"]]
        assert (item["kind"], item["created_by"]) == ("work", "process:board")
        run, _ = await taken(board, item["id"], number, input_hash="hash-1")
        await board.call(run, "close_my_item", result=MORE)
        await live(board, number=number)
    # Three work items on the issue: the fourth PR is a question for assess, which at the
    # limit can only write a decision item.
    assert await open_items(board) == [("assess", "process:board")]
    assert conn.execute("SELECT work_items, at_limit FROM fix_forward").fetchall() == [(3, True)]
    # Once the operator has acted on the issue, the count starts again.
    manual = await board.create(MANUAL)
    await board.call(AS_OPERATOR, "done", item_id=manual)
    assert conn.execute("SELECT count(*) FROM fix_forward").fetchone() == (0,)


async def test_an_open_work_item_on_the_issue_is_the_next_one(board: Board) -> None:
    run, _ = await working(board)
    await board.call(run, "close_my_item", result=MORE)
    # Assess was woken for another reason meanwhile and wrote the next work item itself.
    assess, _ = await assessing(board, 2)
    await board.call(assess, "write_work_item", repo=REPO, files=FILES)
    await live(board)
    kinds = sorted(await open_items(board))
    assert kinds == [("assess", "process:reconciler"), ("work", "run:20260101-assess-02")]
