"""An assess run: its result, the work item it writes, the items it reads, and the dated
item the board writes from a `wait`.

The board, the items and the claim helper are test_server.py's. Every repo, number and run
here is invented.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import test_server
from fastmcp.exceptions import ToolError
from helpers import REPO, SHA_A, SHA_B
from psycopg.types.json import Jsonb
from pydantic import ValidationError
from test_alert_leads import page
from test_kinds import PROMQL
from test_run_tools import PASSED, as_run
from test_server import (
    AS_DISPATCHER,
    AS_OPERATOR,
    AS_RECONCILER,
    AS_SESSION,
    ASSESS,
    DECISION,
    MANUAL,
    REVIEW,
    TICKET,
    Board,
    claim,
    staged,
)

from factory_board.auth import Identity
from factory_board.kinds import NOT_PLANNED, AssessResult, IssueWork
from factory_board.store import Item, Store

board = test_server.board

RUBRIC: list[dict[str, Any]] = [
    {"check": name, "outcome": "pass", "note": None}
    for name in ("verifiable", "one-behaviour", "prs-alone", "located")
]
# A row as an assess run wrote it before kinds: nothing on how the item is verified.
BARE = {"item": "1", "state": "unmet", "evidence": "the widgets Application"}
UNMET = BARE | {"kind": None, "probe": None}
MET = UNMET | {"state": "met"}
NOT_YET = UNMET | {"state": "cannot-judge"}
# The same rows with how each is verified, as assess writes them from homelab#3638 on.
PROBED = UNMET | {"kind": "probe", "probe": PROMQL}
TESTED = UNMET | {"item": "2", "kind": "ci", "probe": None}
# The rows as the work item carries them: no state, no evidence.
CHECKS = [
    {"item": "1", "kind": "probe", "probe": PROMQL},
    {"item": "2", "kind": "ci", "probe": None},
]
NONE: dict[str, Any] = {
    "kind": "assess",
    "wanted": [],
    "friction": [],
    "outcome": "none",
    "summary": "An open work item covers the issue.",
    "done_when": [UNMET],
    "rubric": RUBRIC,
    "work": None,
    "items": [],
    "wait": None,
    "comment": None,
    "not_planned": None,
}
SESSION_ITEM: dict[str, Any] = {
    "kind": "session",
    "ticket": TICKET,
    "summary": "The issue needs a plan.",
    "prompt": "Plan the widget press move.",
}
PR_ASSESS: dict[str, Any] = {"kind": "assess", "pr": {"repo": REPO, "number": 202}}
# What an assess close hands the plan stage (homelab#4046).
PLANNING: dict[str, Any] = {
    "why": "repositories",
    "repos": [REPO, "example/other"],
    "note": "The press and its feeder change together.",
}
FILES = ["press/config.yaml", "docs/press.md"]


def ahead(**delta: int) -> str:
    return (datetime.now(UTC) + timedelta(**delta)).isoformat()


def waiting(when: str, note: str = "The soak has run a week.") -> dict[str, Any]:
    return NONE | {
        "outcome": "wait",
        "done_when": [NOT_YET],
        "wait": {"not_before": when, "note": note},
    }


def failed(check: str = "located") -> list[dict[str, Any]]:
    return [
        row | {"outcome": "fail", "note": "No file is named."} if row["check"] == check else row
        for row in RUBRIC
    ]


async def assessing(
    board: Board,
    number: int = 1,
    item: dict[str, Any] = ASSESS,
    urgent: bool = False,
    **claimed: Any,
) -> tuple[Identity, str]:
    """An assess item, claimed for a run: the run as a caller, and the item's ID."""
    run_id = f"20260101-assess-0{number}"
    # The board may have written the issue's assess item itself, on a wake.
    written = await board.call(AS_RECONCILER, "write_stage_item", item=item, urgent=urgent)
    item_id = written["item"]["id"]
    if "issue" in item:
        # An assess item on an issue is claimed with the issue's hash.
        claimed = {"input_hash": "hash-1"} | claimed
    await claim(board, item_id, run_id, **claimed)
    return as_run(run_id, item_id, "assess"), item_id


async def pipeline(board: Board) -> list[dict[str, Any]]:
    return (await board.call(AS_RECONCILER, "list_pipeline_items"))["items"]


# ---- the models ----


def test_an_assess_result_fits_its_outcome() -> None:
    assert AssessResult.model_validate(NONE).model_dump(mode="json") == NONE
    bare = {k: v for k, v in NONE.items() if k in ("outcome", "summary", "rubric")}
    assert AssessResult.model_validate(bare).done_when == ()
    assert AssessResult.model_validate(NONE | {"outcome": "work", "work": "abcdefgh"}).work
    assert AssessResult.model_validate(waiting(ahead(days=7))).wait is not None
    closed = NONE | {"outcome": "close", "done_when": [MET], "comment": 4_000_000_001}
    assert AssessResult.model_validate(closed).comment == 4_000_000_001
    # A close as not planned names the operator's answer, and its rows needn't be met.
    dropped = closed | {"done_when": [UNMET], "not_planned": "abcdefgh"}
    assert AssessResult.model_validate(dropped).not_planned == "abcdefgh"
    assert AssessResult.model_validate(dropped | {"done_when": []}).not_planned == "abcdefgh"


def test_a_plan_close_names_the_plan_or_the_operator_s_session() -> None:
    # homelab#4046: with `plan`, no item for the operator is needed; the board writes the
    # issue's plan item from it.
    planned = NONE | {"outcome": "plan", "plan": PLANNING}
    parsed = AssessResult.model_validate(planned)
    assert parsed.plan is not None and parsed.plan.repos == (REPO, "example/other")
    assert parsed.model_dump(mode="json") == planned
    # A plan through the operator's session item still fits, and its result has no `plan`.
    session = NONE | {"outcome": "plan", "items": ["abcdefgh"]}
    assert "plan" not in AssessResult.model_validate(session).model_dump(mode="json")
    # Both at once fit too.
    assert AssessResult.model_validate(planned | {"items": ["abcdefgh"]}).plan is not None


def test_an_assess_result_says_how_each_done_when_item_is_verified() -> None:
    result = NONE | {"outcome": "work", "work": "abcdefgh", "done_when": [PROBED, TESTED]}
    parsed = AssessResult.model_validate(result)
    assert parsed.model_dump(mode="json") == result
    assert [row.kind for row in parsed.done_when] == ["probe", "ci"]
    # A row with no kind is an assess run's from before kinds, and still fits.
    (old,) = AssessResult.model_validate(NONE | {"done_when": [BARE]}).done_when
    assert (old.kind, old.probe) == (None, None)


@pytest.mark.parametrize(
    ("result", "message"),
    [
        (NONE | {"outcome": "work"}, "work needs `work`"),
        (NONE | {"work": "abcdefgh"}, "`work` is for the outcome work only"),
        (NONE | {"outcome": "work", "work": "abcdefgh", "rubric": failed()}, "no failed check"),
        (NONE | {"rubric": RUBRIC[:3]}, "rubric"),
        (NONE | {"rubric": [*RUBRIC[:3], RUBRIC[0]]}, "every check once"),
        (NONE | {"rubric": [*RUBRIC[:3], RUBRIC[3] | {"outcome": "fail"}]}, "needs a `note`"),
        (NONE | {"outcome": "operator"}, "operator needs `items`"),
        (NONE | {"outcome": "plan"}, r"plan needs `plan` \(the board writes .*\) or `items`"),
        (NONE | {"plan": PLANNING}, "`plan` is for the outcome plan only"),
        (NONE | {"outcome": "operator", "items": ["abcdefgh"], "plan": PLANNING}, "plan only"),
        (NONE | {"outcome": "plan", "plan": PLANNING | {"why": "big"}}, "why"),
        (NONE | {"items": ["abcdefgh"]}, "none writes nothing"),
        (NONE | {"outcome": "operator", "items": ["abcdefgh", "abcdefgh"]}, "named twice"),
        (NONE | {"outcome": "wait"}, "wait needs `wait`"),
        (waiting(ahead(days=7)) | {"done_when": [UNMET]}, "can't be judged yet"),
        (waiting("2026-01-31T08:00:00"), "not_before"),
        (NONE | {"outcome": "close", "done_when": [MET]}, "close needs `comment`"),
        (NONE | {"outcome": "close", "comment": 7}, "every done-when item met"),
        (NONE | {"outcome": "close", "comment": 7, "done_when": [MET, UNMET]}, "every done-when"),
        (NONE | {"not_planned": "abcdefgh"}, "`not_planned` is for the outcome close only"),
        (NONE | {"outcome": "close", "not_planned": "abcdefgh"}, "close needs `comment`"),
        (NONE | {"done_when": [UNMET | {"kind": "probe"}]}, "the kind probe needs `probe`"),
        (NONE | {"done_when": [TESTED | {"probe": PROMQL}]}, "for the kind probe only"),
        (NONE | {"done_when": [UNMET | {"probe": PROMQL}]}, "for the kind probe only"),
        (NONE | {"outcome": "done"}, "outcome"),
        (NONE | {"verdict": "pass"}, "verdict"),
    ],
)
def test_an_assess_result_that_does_not_fit_is_refused(
    result: dict[str, Any], message: str
) -> None:
    with pytest.raises(ValidationError, match=message):
        AssessResult.model_validate(result)


def test_an_issue_s_work_item_names_a_repo_and_its_files() -> None:
    work = IssueWork.model_validate({"issue": TICKET, "repo": REPO, "files": FILES})
    assert (work.kind, work.subject.label, work.evidence) == ("work", f"issue {REPO}#101", ())
    no_files: list[str] = []
    for files in (no_files, ["a"] * 2, ["../a"], ["/a"], ["a/"], ["a//b"], ["a b"], ["f"] * 31):
        with pytest.raises(ValidationError, match="file"):
            IssueWork.model_validate({"issue": TICKET, "repo": REPO, "files": files})


# ---- the work item ----


async def test_an_assess_run_writes_its_issue_s_work_item_and_closes_with_it(
    board: Board,
) -> None:
    run, item_id = await assessing(board, input_hash="hash-1")
    written = await board.call(
        run, "write_work_item", repo=REPO, files=FILES, evidence=["the widgets Application"]
    )
    work = written["item"]
    assert (written["status"], work["kind"], work["subject"]) == (
        "created",
        "work",
        f"issue {REPO}#101",
    )
    assert (work["held_by"], work["created_by"], work["input_hash"]) == (
        None,
        "run:20260101-assess-01",
        "hash-1",
    )
    assert work["fields"] == {
        "kind": "work",
        "issue": TICKET,
        "repo": REPO,
        "files": FILES,
        "evidence": ["the widgets Application"],
        "pull_requests": 1,
        "follows": None,
        "done_when": [],
    }
    # A second write answers with the open one.
    again = await board.call(run, "write_work_item", repo=REPO, files=["other.md"])
    assert (again["status"], again["item"]["id"]) == ("already open", work["id"])
    assert "outcome none" in again["note"]

    # The close names a work item this run wrote, for this issue.
    theirs = await board.create(DECISION)
    for named in (theirs, "abcdefgh"):
        with pytest.raises(ToolError, match=r"not a work item this run wrote|no item"):
            await board.call(run, "close_my_item", result=NONE | {"outcome": "work", "work": named})
    result = NONE | {"outcome": "work", "work": work["id"]}
    closed = await board.call(run, "close_my_item", result=result)
    assert (closed["item"]["id"], closed["item"]["result"]) == (item_id, result)
    # The work item waits in the queue; nothing else was written.
    assert [(entry["kind"], entry["open"]) for entry in await pipeline(board)] == [("work", True)]
    queue = await board.call(test_server.AS_DISPATCHER, "list_claimable")
    assert [entry["kind"] for entry in queue["items"]] == ["work"]


async def test_the_work_item_carries_the_close_s_done_when_rows(board: Board) -> None:
    run, _ = await assessing(board)
    for rows in ([PROBED], [CHECKS[0] | {"probe": None}], [CHECKS[1] | {"probe": PROMQL}]):
        with pytest.raises(ToolError):
            await board.call(run, "write_work_item", repo=REPO, files=FILES, done_when=rows)
    written = await board.call(run, "write_work_item", repo=REPO, files=FILES, done_when=CHECKS)
    assert written["item"]["fields"]["done_when"] == CHECKS
    assert IssueWork.model_validate(written["item"]["fields"]).done_when[0].probe is not None


async def test_the_work_item_tool_is_an_assess_run_s_on_an_issue(board: Board) -> None:
    review_id = await staged(board, REVIEW)
    await claim(board, review_id, "20260101-review-01")
    reviewer = as_run("20260101-review-01", review_id, "review")
    for tool, arguments, whose in (
        ("write_work_item", {"repo": REPO, "files": FILES}, "an assess or an incident run's"),
        ("my_issue_items", {}, "an assess or a plan run's"),
    ):
        with pytest.raises(ToolError, match=f"{tool} is {whose} tool, not a review run's"):
            await board.call(reviewer, tool, **arguments)
    with pytest.raises(ToolError, match="a review run closes with a review result"):
        await board.call(reviewer, "close_my_item", result=NONE)

    on_pr, _ = await assessing(board, 2, PR_ASSESS)
    with pytest.raises(ToolError, match="about a PR: a work item needs an issue"):
        await board.call(on_pr, "write_work_item", repo=REPO, files=FILES)
    with pytest.raises(ToolError, match="an assess run closes with an assess result"):
        await board.call(on_pr, "close_my_item", result=PASSED)
    assert [entry["kind"] for entry in await pipeline(board)] == ["review", "assess"]


# ---- a PR sent back to work (homelab#3662) ----


@pytest.mark.parametrize("urgent", [True, False], ids=["urgent", "ordinary"])
async def test_an_assess_run_sends_its_pr_back_to_work(board: Board, urgent: bool) -> None:
    orphaned = await board.call(
        AS_RECONCILER, "write_stage_item", item=PR_ASSESS, reasons=["orphaned"], urgent=urgent
    )
    assert orphaned["item"]["reasons"] == ["orphaned"]
    run, item_id = await assessing(board, item=PR_ASSESS, urgent=urgent)
    assert item_id == orphaned["item"]["id"]
    written = await board.call(run, "write_continuation_item", head_sha=SHA_A, cause="review-block")
    work = written["item"]
    assert (written["status"], work["kind"], work["subject"]) == (
        "created",
        "work",
        f"pr {REPO}#202",
    )
    assert (work["held_by"], work["urgent"], work["created_by"]) == (
        None,
        urgent,
        "run:20260101-assess-01",
    )
    assert work["fields"] == {
        "kind": "work",
        "repo": REPO,
        "number": 202,
        "head_sha": SHA_A,
        "cause": "review-block",
    }
    # A second write answers with the open one, as it was.
    again = await board.call(run, "write_continuation_item", head_sha=SHA_B, cause="conflict")
    assert (again["status"], again["item"]["id"]) == ("already open", work["id"])
    assert again["item"]["fields"] == work["fields"]
    assert "name it in the close" in again["note"] and "outcome none" not in again["note"]

    no_rows: list[dict[str, Any]] = []
    result = NONE | {"outcome": "work", "done_when": no_rows, "work": work["id"]}
    closed = await board.call(run, "close_my_item", result=result)
    assert (closed["item"]["id"], closed["item"]["result"]) == (item_id, result)
    queue = await board.call(test_server.AS_DISPATCHER, "list_claimable")
    assert [(entry["kind"], entry["subject"]) for entry in queue["items"]] == [
        ("work", f"pr {REPO}#202")
    ]


async def test_another_s_open_continuation_is_told_apart_from_the_run_s_own(board: Board) -> None:
    run, _ = await assessing(board, item=PR_ASSESS)
    other = {"kind": "work", "repo": REPO, "number": 202, "head_sha": SHA_A, "cause": "conflict"}
    written = await board.call(AS_RECONCILER, "write_stage_item", item=other)
    found = await board.call(run, "write_continuation_item", head_sha=SHA_A, cause="conflict")
    assert found["item"]["id"] == written["item"]["id"]
    assert "not this run's" in found["note"] and "outcome none" in found["note"]


async def test_the_continuation_tool_is_an_assess_run_s_on_a_pr(board: Board) -> None:
    arguments = {"head_sha": SHA_A, "cause": "conflict"}
    review_id = await staged(board, REVIEW)
    await claim(board, review_id, "20260101-review-01")
    reviewer = as_run("20260101-review-01", review_id, "review")
    with pytest.raises(ToolError, match="is an assess run's tool, not a review run's"):
        await board.call(reviewer, "write_continuation_item", **arguments)
    on_issue, _ = await assessing(board, 2)
    with pytest.raises(ToolError, match="not about a PR"):
        await board.call(on_issue, "write_continuation_item", **arguments)
    assert [entry["kind"] for entry in await pipeline(board)] == ["review", "assess"]


async def test_the_board_refuses_a_fourth_work_item_through_the_tool(
    board: Board, conn: Any
) -> None:
    for number in (1, 2, 3):
        run, _ = await assessing(board, number)
        work = (await board.call(run, "write_work_item", repo=REPO, files=FILES))["item"]["id"]
        await board.call(run, "close_my_item", result=NONE | {"outcome": "work", "work": work})
        # The work is over, however it ended.
        conn.execute(
            "UPDATE items SET closed_at = now(), resolution = 'superseded' WHERE id = %s", (work,)
        )
    run, _ = await assessing(board, 4)
    with pytest.raises(ToolError, match=r"three work items.*decision item.*outcome operator"):
        await board.call(run, "write_work_item", repo=REPO, files=FILES)
    # The way on: a decision item with the evidence, and a close as operator.
    decision = (await board.call(run, "create_item", item=DECISION))["item"]["id"]
    result = NONE | {"outcome": "operator", "items": [decision]}
    assert (await board.call(run, "close_my_item", result=result))["status"] == "closed"


# ---- the operator's items ----


@pytest.mark.parametrize("urgent", [True, False], ids=["urgent", "ordinary"])
async def test_an_assess_run_s_items_are_urgent_exactly_when_the_item_it_holds_is(
    board: Board, urgent: bool
) -> None:
    # homelab#3556: a page's urgency reaches the decision and the work item without a bump.
    run, _ = await assessing(board, urgent=urgent)
    decision = (await board.call(run, "create_item", item=DECISION))["item"]
    session = (await board.call(run, "create_item", item=SESSION_ITEM))["item"]
    work = (await board.call(run, "write_work_item", repo=REPO, files=FILES))["item"]
    assert (decision["urgent"], session["urgent"], work["urgent"]) == (urgent, urgent, urgent)


async def test_an_open_work_item_keeps_its_own_urgency(board: Board) -> None:
    ordinary, _ = await assessing(board)
    work = (await board.call(ordinary, "write_work_item", repo=REPO, files=FILES))["item"]
    result = NONE | {"outcome": "work", "work": work["id"]}
    await board.call(ordinary, "close_my_item", result=result)
    # An urgent run on the issue gets the open work item back, as it was.
    urgent, _ = await assessing(board, 2, urgent=True)
    again = await board.call(urgent, "write_work_item", repo=REPO, files=FILES)
    assert (again["status"], again["item"]["id"], again["item"]["urgent"]) == (
        "already open",
        work["id"],
        False,
    )


async def test_an_assess_run_writes_decision_and_session_items_and_no_command(
    board: Board,
) -> None:
    run, _ = await assessing(board)
    with pytest.raises(ToolError, match="an assess run's manual item holds no command"):
        await board.call(run, "create_item", item=MANUAL)
    scan = {"kind": "music-tool", "ticket": TICKET, "summary": "Scan.", "tool": "start_scan"}
    with pytest.raises(
        ToolError, match="an assess run writes decision or manual or session items, not a music"
    ):
        await board.call(run, "create_item", item=scan)
    decision = (await board.call(run, "create_item", item=DECISION))["item"]["id"]
    session = (await board.call(run, "create_item", item=SESSION_ITEM))["item"]["id"]
    theirs = await board.create(DECISION)
    loose = (await board.call(run, "create_item", item=DECISION, holds=False))["item"]["id"]

    def result(outcome: str, *items: str) -> dict[str, Any]:
        return NONE | {"outcome": outcome, "items": list(items)}

    for refused, message in (
        (result("operator", theirs), "not an item this run wrote for the operator"),
        (result("operator", "abcdefgh"), "no item"),
        (result("plan", decision), "plan needs `plan`, or a session item"),
        (result("operator", loose), "operator needs an item that holds the issue"),
    ):
        with pytest.raises(ToolError, match=message):
            await board.call(run, "close_my_item", result=refused)
    assert (await board.call(run, "my_item"))["open"]
    closed = await board.call(run, "close_my_item", result=result("plan", decision, session))
    assert closed["item"]["result"]["items"] == [decision, session]


# ---- a page's operator item (homelab#3700) ----

# A decision on a page has no issue: the runner keys it `<page>:operator`.
PAGE_DECISION: dict[str, Any] = DECISION | {"ticket": None}
OPERATOR_CLOSE: dict[str, Any] = NONE | {"outcome": "operator"}


async def paged(board: Board, store: Store, conn: Any, run_id: str) -> tuple[Identity, Item]:
    """The Alertmanager hook's item for a firing group, its five minutes passed, claimed by
    an assess run: the run as a caller, and the item."""
    item = await page(store)
    conn.execute("UPDATE items SET not_before = now() WHERE id = %s", (item.id,))
    await claim(board, item.id, run_id, seat_type="urgent")
    return as_run(run_id, item.id, "assess"), item


async def keyed_decision(board: Board, run: Identity, key: str) -> str:
    created = await board.call(run, "create_item", item=PAGE_DECISION, key=key)
    return created["item"]["id"]


async def test_a_repage_names_the_open_operator_item_an_earlier_page_s_run_wrote(
    board: Board, store: Store, conn: Any
) -> None:
    # The group pages, its run hands the operator a decision and closes.
    first, item = await paged(board, store, conn, "20260101-assess-01")
    key = f"{item.key}:operator"
    decision = await keyed_decision(board, first, key)
    await board.call(first, "close_my_item", result=OPERATOR_CLOSE | {"items": [decision]})
    # It pages again while the operator has not answered: the create hands the decision back,
    # and the new run's close names it.
    second, again = await paged(board, store, conn, "20260101-assess-02")
    assert (again.id != item.id, again.key) == (True, item.key)
    assert await keyed_decision(board, second, key) == decision
    closed = await board.call(
        second, "close_my_item", result=OPERATOR_CLOSE | {"items": [decision]}
    )
    assert closed["item"]["result"]["items"] == [decision]


async def test_a_retry_on_the_same_page_names_the_item_the_refused_run_wrote(
    board: Board, store: Store, conn: Any
) -> None:
    first, item = await paged(board, store, conn, "20260101-assess-01")
    key = f"{item.key}:operator"
    decision = await keyed_decision(board, first, key)
    second_key = f"{item.key}:operator-2"
    other = await keyed_decision(board, first, second_key)
    # The run's close was refused, and the dispatcher gave the item back.
    await board.call(AS_DISPATCHER, "release", item_id=item.id, reason="result-refused")
    await claim(board, item.id, "20260101-assess-02", seat_type="urgent")
    second = as_run("20260101-assess-02", item.id, "assess")
    assert await keyed_decision(board, second, key) == decision
    assert await keyed_decision(board, second, second_key) == other
    result = OPERATOR_CLOSE | {"items": [decision, other]}
    assert (await board.call(second, "close_my_item", result=result))["status"] == "closed"


async def test_a_page_s_run_still_names_only_its_page_s_items(
    board: Board, store: Store, conn: Any
) -> None:
    run, item = await paged(board, store, conn, "20260101-assess-01")
    # Another writer's items under keys that are not this page's operator keys.
    elsewhere = await board.call(
        AS_SESSION, "create_item", item=PAGE_DECISION, key="alert:0123456789abcdef:operator"
    )
    near = await board.call(
        AS_SESSION, "create_item", item=PAGE_DECISION, key=f"{item.key}:operators"
    )
    sibling = await board.call(AS_SESSION, "create_item", item=PAGE_DECISION, key=f"{item.key}:x")
    for theirs in (elsewhere, near, sibling):
        result = OPERATOR_CLOSE | {"items": [theirs["item"]["id"]]}
        with pytest.raises(ToolError, match="not an item this run wrote for the operator"):
            await board.call(run, "close_my_item", result=result)
    assert (await board.call(run, "my_item"))["open"]


async def test_an_issue_s_run_does_not_name_a_page_s_operator_item(
    board: Board, store: Store, conn: Any
) -> None:
    page_run, item = await paged(board, store, conn, "20260101-assess-01")
    decision = await keyed_decision(board, page_run, f"{item.key}:operator")
    run, _ = await assessing(board, 2)
    with pytest.raises(ToolError, match="not an item this run wrote for the operator"):
        await board.call(run, "close_my_item", result=OPERATOR_CLOSE | {"items": [decision]})


# ---- a close as not planned ----

SHOULD_IT: dict[str, Any] = DECISION | {
    "summary": "The issue repeats an open one.",
    "options": [NOT_PLANNED, "Do it as written", "Revise it"],
}


async def answered(
    board: Board, option: int | None, item: dict[str, Any] = SHOULD_IT, text: str | None = None
) -> str:
    """A decision item about the issue, answered by the operator with the option or text."""
    item_id = await board.create(item)
    await board.call(AS_OPERATOR, "answer", item_id=item_id, option=option, text=text)
    return item_id


def not_planned(item_id: str) -> dict[str, Any]:
    return NONE | {"outcome": "close", "comment": 7, "not_planned": item_id}


async def test_a_close_as_not_planned_names_the_operator_s_answer(board: Board) -> None:
    keep = await answered(board, 2)
    close = await answered(board, 1)
    elsewhere = await answered(board, 1, SHOULD_IT | {"ticket": {"repo": REPO, "number": 102}})
    # The words alone, typed on a decision that never offered them, are not the answer.
    typed = await answered(board, None, DECISION, text=NOT_PLANNED)
    still_open = await board.create(SHOULD_IT)
    other = await board.create(MANUAL)
    run, _ = await assessing(board)

    for refused in (keep, elsewhere, typed, still_open, other):
        with pytest.raises(ToolError, match=f"item {refused} is not a decision item on this"):
            await board.call(run, "close_my_item", result=not_planned(refused))
    with pytest.raises(ToolError, match="no item"):
        await board.call(run, "close_my_item", result=not_planned("abcdefgh"))
    assert (await board.call(run, "my_item"))["open"]
    # The item was written by another run, or a session: it is the operator's answer that counts.
    closed = await board.call(run, "close_my_item", result=not_planned(close))
    assert (closed["item"]["result"]["not_planned"], closed["item"]["result"]["done_when"]) == (
        close,
        [UNMET],
    )


async def test_a_note_on_the_answer_leaves_it_a_close_as_not_planned(board: Board) -> None:
    close = await board.create(SHOULD_IT)
    await board.call(
        AS_OPERATOR, "answer", item_id=close, option=1, note="The press is sold anyway."
    )
    run, _ = await assessing(board)
    closed = await board.call(run, "close_my_item", result=not_planned(close))
    assert closed["item"]["result"]["not_planned"] == close


async def test_a_later_answer_to_the_same_question_takes_the_close_back(board: Board) -> None:
    close = await answered(board, 1)
    keep = await answered(board, 2)
    run, _ = await assessing(board)
    with pytest.raises(ToolError, match=f"item {keep} asked the operator the same later"):
        await board.call(run, "close_my_item", result=not_planned(close))
    assert (await board.call(run, "my_item"))["open"]


async def test_an_answer_past_the_newest_fifty_still_takes_the_close_back(
    board: Board, conn: Any
) -> None:
    # Asked long ago and answered last: older than the newest fifty items on the issue, which
    # is all my_issue_items shows, so the board must not judge from that list.
    keep = await board.create(SHOULD_IT)
    conn.execute("UPDATE items SET created_at = now() - interval '90 days' WHERE id = %s", (keep,))
    conn.execute(
        "INSERT INTO items (id, assignee, kind, subject_repo, subject_type, subject_ref, "
        "claimed_by, created_by, fields, created_at) "
        "SELECT board_new_item_id(), 'operator', 'decision', %s, 'issue', '101', "
        "'human:operator', 'session:0a1b2c3d', %s, now() - make_interval(days => 60 - n) "
        "FROM generate_series(1, 55) AS n",
        (REPO, Jsonb(DECISION)),
    )
    close = await answered(board, 1)
    await board.call(AS_OPERATOR, "answer", item_id=keep, option=2)
    run, _ = await assessing(board)
    shown = await board.call(run, "my_issue_items")
    assert shown["more"] and keep not in {entry["id"] for entry in shown["items"]}
    with pytest.raises(ToolError, match=f"item {keep} asked the operator the same later"):
        await board.call(run, "close_my_item", result=not_planned(close))
    assert (await board.call(run, "my_item"))["open"]


# ---- the wait ----


async def test_a_wait_makes_the_board_write_the_dated_assess_item(board: Board) -> None:
    run, item_id = await assessing(board)
    for when, message in (
        (ahead(minutes=-1), "is ahead"),
        (ahead(days=91), "at most 90 days ahead"),
    ):
        with pytest.raises(ToolError, match=message):
            await board.call(run, "close_my_item", result=waiting(when))
    when = ahead(days=7)
    await board.call(run, "close_my_item", result=waiting(when))
    (dated,) = await pipeline(board)
    assert dated["id"] != item_id
    assert (dated["kind"], dated["subject"], dated["reasons"], dated["created_by"]) == (
        "assess",
        f"issue {REPO}#101",
        ["dated"],
        "process:board",
    )
    assert datetime.fromisoformat(dated["deferred_until"]) == datetime.fromisoformat(when)
    assert dated["fields"] == {
        "kind": "assess",
        "issue": TICKET,
        "pr": None,
        "note": "The soak has run a week.",
    }
    # It is in no queue before its date.
    assert (await board.call(test_server.AS_DISPATCHER, "list_claimable"))["items"] == []


async def test_a_wake_that_waited_keeps_the_dated_item_due_now(board: Board) -> None:
    mine = await board.create(MANUAL)
    run, _ = await assessing(board)
    # The operator's last item on the issue closes while the run holds the assess item.
    await board.call(AS_OPERATOR, "done", item_id=mine)
    assert (await board.call(run, "my_item"))["pending_reasons"] == ["operator-items-closed"]
    await board.call(run, "close_my_item", result=waiting(ahead(days=7), "Look at the press."))
    (woken,) = await pipeline(board)
    assert (woken["reasons"], woken["deferred_until"], woken["fields"]["note"]) == (
        ["operator-items-closed", "dated"],
        None,
        "Look at the press.",
    )


async def test_a_wait_on_a_pr_dates_the_pr_s_assess_item(board: Board) -> None:
    run, _ = await assessing(board, 1, PR_ASSESS)
    await board.call(run, "close_my_item", result=waiting(ahead(days=1)))
    (dated,) = await pipeline(board)
    assert (dated["subject"], dated["fields"]["pr"], dated["fields"]["issue"]) == (
        f"pr {REPO}#202",
        {"repo": REPO, "number": 202},
        None,
    )


# ---- what the run reads ----


async def test_an_assess_run_reads_the_items_about_its_issue(board: Board) -> None:
    done = await board.create(MANUAL)
    await board.call(AS_OPERATOR, "reply", item_id=done, text="The press was restocked.")
    elsewhere = await board.create(DECISION | {"ticket": {"repo": REPO, "number": 102}})
    approve = (
        await board.call(
            AS_SESSION,
            "create_item",
            item=test_server.PR_APPROVE | {"ticket": TICKET},
        )
    )["item"]["id"]
    await staged(board, REVIEW)
    run, item_id = await assessing(board)
    shown = await board.call(run, "my_issue_items")
    assert (shown["subject"], shown["more"]) == (f"issue {REPO}#101", False)
    listed = {entry["id"]: entry for entry in shown["items"]}
    # The issue's own items and the PR item that names it as its ticket; not another
    # issue's, and not a stage's item about the PR.
    assert set(listed) == {done, approve, item_id}
    assert elsewhere not in listed
    assert (listed[done]["open"], listed[done]["resolution"]) == (False, "replied")
    assert [reply["text"] for reply in listed[done]["replies"]] == ["The press was restocked."]
    assert listed[approve]["kind"] == "pr-approve"


async def test_an_assess_run_reads_the_note_beside_the_option(board: Board) -> None:
    noted = await board.create(DECISION)
    await board.call(
        AS_OPERATOR, "answer", item_id=noted, option=1, note="but not before the restock"
    )
    bare = await answered(board, 2, DECISION)
    run, _ = await assessing(board)
    shown = await board.call(run, "my_issue_items")
    results = {entry["id"]: entry.get("result") for entry in shown["items"]}
    assert results[noted] == {
        "option": 1,
        "answer": "cool it",
        "note": "but not before the restock",
    }
    assert results[bare] == {"option": 2, "answer": "leave it"}


async def test_the_list_is_the_newest_fifty(board: Board, conn: Any) -> None:
    run, item_id = await assessing(board)
    conn.execute(
        "INSERT INTO items (id, assignee, kind, subject_repo, subject_type, subject_ref, "
        "claimed_by, created_by, fields, created_at) "
        "SELECT board_new_item_id(), 'operator', 'decision', %s, 'issue', '101', "
        "'human:operator', 'session:0a1b2c3d', %s, now() - make_interval(days => 60 - n) "
        "FROM generate_series(1, 55) AS n",
        (REPO, Jsonb(DECISION)),
    )
    shown = await board.call(run, "my_issue_items")
    assert (len(shown["items"]), shown["more"]) == (50, True)
    # The run's own item is the newest; the oldest six are left out.
    assert shown["items"][-1]["id"] == item_id
    assert all(entry["kind"] == "decision" for entry in shown["items"][:-1])
