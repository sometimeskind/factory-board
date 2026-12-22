"""factory_history (homelab#3677): the claims with their records and the closed items, read
by the history gate for an assess run that holds a live claim. It filters by repo, issue, PR,
stage, kind and time, holds its window to 30 days, caps its rows, and is refused to every
other caller and to a run with no live assess claim. The board and its helpers are
test_server.py's. Every repo, number and run here is invented.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest
import test_server
from fastmcp.exceptions import ToolError
from helpers import REPO, SHA_A, SHA_B
from test_run_tools import RUN_ID, as_run, running
from test_server import (
    AS_DISPATCHER,
    AS_GATEWAY,
    AS_NIGHTLY,
    AS_OPERATOR,
    AS_RECONCILER,
    AS_SESSION,
    ASSESS,
    DECISION,
    RESULT,
    Board,
    claim,
    lapse,
    staged,
)

from factory_board.auth import Identity
from factory_board.store import (
    MAX_HISTORY_DAYS,
    MAX_HISTORY_ROWS,
    Caller,
    HistoryQuery,
    NoLiveAssessClaim,
    NotPermitted,
    Store,
    Tier,
)

board = test_server.board

GATE = Caller(Tier.PROCESS, "process:history-gate")
AS_GATE = Identity(GATE, operator_typed=False)
OTHER_REPO = "example/other"
ASKER = "20260101-assess-01"


def review(number: int, repo: str = REPO) -> dict[str, Any]:
    return {"kind": "review", "repo": repo, "number": number, "head_sha": SHA_A}


async def asking(board: Board, run: str = ASKER) -> str:
    """An assess item on issue 101, claimed for `run`: the run the history is read for."""
    written = await board.call(AS_RECONCILER, "write_stage_item", item=ASSESS)
    item_id = written["item"]["id"]
    await claim(board, item_id, run, input_hash="hash-1")
    return item_id


async def history(board: Board, run: str = ASKER, **arguments: Any) -> dict[str, Any]:
    since = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    arguments = {"since": since} | arguments
    return await board.call(AS_GATE, "factory_history", run=run, **arguments)


def runs(answer: dict[str, Any]) -> set[str]:
    return {entry["run"] for entry in answer["claims"]}


def closed(answer: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {entry["id"]: entry for entry in answer["items"]}


class World:
    """What the filters pick from: claims on two repos and items closed by three hands."""

    def __init__(self, ids: dict[str, str]) -> None:
        self.ids = ids


@pytest.fixture
async def world(board: Board) -> World:
    ids: dict[str, str] = {"asker": await asking(board)}
    # Two review runs on this repo's PR 202 and the other repo's PR 303.
    ids["review"] = await staged(board, review(202))
    await claim(board, ids["review"], "20260101-review-01")
    ids["other"] = await staged(board, review(303, OTHER_REPO))
    await claim(board, ids["other"], "20260101-review-02")
    # The reconciler closes a review item nobody holds: the head moved.
    ids["moved"] = await staged(board, review(204))
    await board.call(AS_RECONCILER, "close_for_fact", item_id=ids["moved"], cause="head-moved")
    # A deploy-check on PR 205 that lists issue 105, closed by the reconciler.
    check = {"kind": "deploy-check", "repo": REPO, "number": 205, "merge_sha": SHA_B}
    ids["check"] = await staged(board, check | {"issues": [{"repo": REPO, "number": 105}]})
    await board.call(AS_RECONCILER, "close_for_fact", item_id=ids["check"], cause="reverted")
    # A decision on issue 101 the operator rejects.
    created = await board.call(AS_SESSION, "create_item", item=DECISION)
    ids["decision"] = created["item"]["id"]
    await board.call(AS_OPERATOR, "reject", item_id=ids["decision"], reason="not now")
    return World(ids)


# ---- what it returns ----


async def test_it_returns_the_claims_and_the_closed_items_with_who_closed_them(
    board: Board, world: World
) -> None:
    ids = world.ids
    answer = await history(board)
    assert runs(answer) == {ASKER, "20260101-review-01", "20260101-review-02"}
    items = closed(answer)
    assert set(items) == {ids["moved"], ids["check"], ids["decision"]}
    assert items[ids["moved"]] | {"closed_at": None} == {
        "id": ids["moved"],
        "kind": "review",
        "assignee": "review",
        "subject": f"pr {REPO}#204",
        "created_by": "process:reconciler",
        "closed_at": None,
        "closed_by": "process:reconciler",
        "resolution": "superseded",
        "result": {"cause": "head-moved"},
    }
    assert items[ids["decision"]]["closed_by"] == "human:operator"
    assert items[ids["decision"]]["result"] == {"reason": "not now"}
    assert (answer["claims_more"], answer["items_more"]) == (False, False)


async def test_the_item_view_says_who_closed_an_item_and_who_held_it(
    board: Board, world: World
) -> None:
    # homelab#3107: the invariant check reads the closer with the reconciler's token, which
    # has no factory_history.
    ids = world.ids
    since = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    listed = await board.call(AS_RECONCILER, "list_pipeline_items", closed_since=since)
    items = {entry["id"]: entry for entry in listed["items"]}
    assert (items[ids["moved"]]["closed_by"], items[ids["moved"]]["held_by"]) == (
        "process:reconciler",
        None,
    )
    assert items[ids["check"]]["closed_by"] == "process:reconciler"
    # An open item has no closer, and no key for one.
    assert items[ids["review"]]["open"] and "closed_by" not in items[ids["review"]]
    # Every reader of an item gets the same view; the operator closed the one they held.
    for reader in (AS_OPERATOR, AS_SESSION, AS_RECONCILER, AS_DISPATCHER):
        shown = await board.call(reader, "get_item", item_id=ids["decision"])
        assert (shown["closed_by"], shown["held_by"]) == ("human:operator", "human:operator")


async def test_a_run_s_close_answers_the_item_with_the_run_as_its_closer(board: Board) -> None:
    await asking(board)
    checker, item_id, _ = await running(board)
    answer = await board.call(checker, "close_my_item", result=RESULT)
    assert (answer["item"]["closed_by"], answer["item"]["held_by"]) == (
        f"run:{RUN_ID}",
        f"run:{RUN_ID}",
    )
    shown = await board.call(AS_RECONCILER, "get_item", item_id=item_id)
    assert (shown["closed_by"], shown["held_by"]) == (f"run:{RUN_ID}", f"run:{RUN_ID}")


async def test_a_run_s_own_close_is_the_run_s(board: Board) -> None:
    await asking(board)
    checker, item_id, _ = await running(board)
    await board.call(checker, "close_my_item", result=RESULT)
    entry = closed(await history(board))[item_id]
    assert (entry["closed_by"], entry["resolution"]) == (f"run:{RUN_ID}", "done")
    assert entry["result"]["outcome"] == "healthy"


# ---- the filters ----


async def test_it_filters_by_repo(board: Board, world: World) -> None:
    ids = world.ids
    answer = await history(board, repo=REPO)
    assert runs(answer) == {ASKER, "20260101-review-01"}
    assert set(closed(answer)) == {ids["moved"], ids["check"], ids["decision"]}
    answer = await history(board, repo=OTHER_REPO)
    assert runs(answer) == {"20260101-review-02"}
    assert closed(answer) == {}


async def test_it_filters_by_issue(board: Board, world: World) -> None:
    ids = world.ids
    answer = await history(board, repo=REPO, issue=101)
    # The assess item is about the issue; the decision names it as its ticket.
    assert runs(answer) == {ASKER}
    assert set(closed(answer)) == {ids["decision"]}
    # A deploy-check is about each issue it lists.
    answer = await history(board, repo=REPO, issue=105)
    assert runs(answer) == set()
    assert set(closed(answer)) == {ids["check"]}
    # The same number in another repo is another issue.
    answer = await history(board, repo=OTHER_REPO, issue=101)
    assert (runs(answer), closed(answer)) == (set(), {})


async def test_it_filters_by_pr(board: Board, world: World) -> None:
    ids = world.ids
    answer = await history(board, repo=REPO, pr=202)
    assert runs(answer) == {"20260101-review-01"}
    assert closed(answer) == {}
    answer = await history(board, repo=REPO, pr=204)
    assert runs(answer) == set()
    assert set(closed(answer)) == {ids["moved"]}
    answer = await history(board, repo=REPO, pr=303)
    assert (runs(answer), closed(answer)) == (set(), {})


async def test_it_filters_the_claims_by_stage(board: Board, world: World) -> None:
    answer = await history(board, stage="review")
    assert runs(answer) == {"20260101-review-01", "20260101-review-02"}
    assert runs(await history(board, stage="assess")) == {ASKER}
    assert runs(await history(board, stage="work")) == set()


async def test_it_filters_the_closed_items_by_kind(board: Board, world: World) -> None:
    ids = world.ids
    assert set(closed(await history(board, kind="decision"))) == {ids["decision"]}
    assert set(closed(await history(board, kind="deploy-check"))) == {ids["check"]}
    assert closed(await history(board, kind="pr-merge")) == {}


async def test_it_filters_by_time(board: Board, world: World) -> None:
    ids = world.ids
    answer = await history(board)
    other = next(entry for entry in answer["claims"] if entry["run"] == "20260101-review-02")
    decision = closed(answer)[ids["decision"]]
    # The window is from `since` up to `until`, `until` left out.
    before = await history(board, until=other["claimed_at"])
    assert "20260101-review-02" not in runs(before)
    assert ids["decision"] not in closed(before)
    after = await history(board, since=other["claimed_at"])
    assert runs(after) == {"20260101-review-02"}
    assert ids["decision"] in closed(after)
    last = await history(board, since=decision["closed_at"])
    assert (runs(last), set(closed(last))) == (set(), {ids["decision"]})
    # A window in the past holds nothing of this.
    long_ago = datetime.now(UTC) - timedelta(days=10)
    a_day_on = (long_ago + timedelta(days=1)).isoformat()
    empty = await history(board, since=long_ago.isoformat(), until=a_day_on)
    assert (empty["claims"], empty["items"]) == ([], [])


# ---- the window and the cap ----


async def test_the_window_is_at_most_thirty_days(board: Board) -> None:
    await asking(board)
    assert MAX_HISTORY_DAYS == 30
    end = datetime.now(UTC)
    until = end.isoformat()
    thirty = (end - timedelta(days=30)).isoformat()
    past_thirty = (end - timedelta(days=30, seconds=1)).isoformat()
    assert runs(await history(board, since=thirty, until=until)) == {ASKER}
    with pytest.raises(ToolError, match="the window is at most 30 days"):
        await history(board, since=past_thirty, until=until)
    with pytest.raises(ToolError, match="the window is at most 30 days"):
        # Left out, `until` is now.
        await history(board, since=(end - timedelta(days=31)).isoformat())
    with pytest.raises(ToolError, match="until is not after since"):
        await history(board, since=until, until=until)
    with pytest.raises(ToolError, match="UTC offset"):
        await history(board, since="2026-01-01T08:00:00")


async def test_an_issue_or_a_pr_needs_its_repo(board: Board) -> None:
    await asking(board)
    numbered: list[dict[str, Any]] = [{"issue": 101}, {"pr": 202}]
    for argument in numbered:
        with pytest.raises(ToolError, match="needs its repo"):
            await history(board, **argument)


async def test_the_rows_are_capped_and_the_newest_kept(
    board: Board, store: Store, conn: psycopg.Connection
) -> None:
    await asking(board)
    assert MAX_HISTORY_ROWS == 100
    # 101 closed review items, closed a second apart, the newest the first.
    conn.execute(
        "INSERT INTO items (id, assignee, subject_repo, subject_type, subject_ref, kind, "
        "created_by, closed_at, resolution) "
        "SELECT 'cap' || translate(lpad(n::text, 5, '0'), '01', 'ab'), 'review', %s, 'pr', "
        "(1000 + n)::text, 'review', 'process:reconciler', "
        "now() - n * interval '1 second', 'superseded' "
        "FROM generate_series(1, 101) AS n",
        (REPO,),
    )
    answer = await history(board)
    assert len(answer["items"]) == MAX_HISTORY_ROWS
    assert answer["items_more"] is True
    assert answer["items"][0]["subject"] == f"pr {REPO}#1001"
    assert answer["items"][-1]["subject"] == f"pr {REPO}#1100"
    assert answer["claims_more"] is False
    # The claims are capped the same way.
    for number in (202, 203):
        item_id = await staged(board, review(number))
        await claim(board, item_id, f"20260101-review-0{number - 201}")
    now = datetime.now(UTC)
    query = HistoryQuery(since=now - timedelta(hours=1), until=now + timedelta(hours=1))
    capped = await store.factory_history(GATE, ASKER, query, limit=2)
    assert [entry.claim.run for entry in capped.claims] == [
        "20260101-review-02",
        "20260101-review-01",
    ]
    assert capped.claims_more is True
    assert (len(capped.items), capped.items_more) == (2, True)
    whole = await store.factory_history(GATE, ASKER, query, limit=3)
    assert (len(whole.claims), whole.claims_more) == (3, False)


# ---- who may read it ----

OTHERS = [AS_OPERATOR, AS_SESSION, AS_NIGHTLY, AS_RECONCILER, AS_DISPATCHER, AS_GATEWAY]


@pytest.mark.parametrize("identity", OTHERS, ids=lambda i: i.caller.identity)
async def test_every_other_caller_is_refused(board: Board, identity: Identity) -> None:
    await asking(board)
    since = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    with pytest.raises(ToolError, match="not a tool of this caller's tier"):
        await board.call(identity, "factory_history", run=ASKER, since=since)


async def test_a_run_s_own_token_is_refused(board: Board) -> None:
    """The assess run itself reads the history through the gate, never with its token."""
    item_id = await asking(board)
    assessor = as_run(ASKER, item_id, "assess")
    since = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    with pytest.raises(ToolError, match="not a tool of this caller's tier"):
        await board.call(assessor, "factory_history", run=ASKER, since=since)


@pytest.mark.parametrize("identity", OTHERS, ids=lambda i: i.caller.identity)
async def test_the_store_refuses_every_other_caller_too(
    board: Board, store: Store, identity: Identity
) -> None:
    await asking(board)
    now = datetime.now(UTC)
    query = HistoryQuery(since=now - timedelta(hours=1), until=now)
    with pytest.raises(NotPermitted, match="history-gate only"):
        await store.factory_history(identity.caller, ASKER, query)


async def test_a_run_with_no_claim_is_refused(board: Board) -> None:
    await asking(board)
    with pytest.raises(ToolError, match="run 20260101-assess-09 holds no live assess claim"):
        await history(board, run="20260101-assess-09")


async def test_a_run_whose_claim_is_not_an_assess_one_is_refused(board: Board) -> None:
    item_id = await staged(board, review(202))
    await claim(board, item_id, "20260101-review-01")
    with pytest.raises(ToolError, match="holds no live assess claim"):
        await history(board, run="20260101-review-01")


async def test_a_run_whose_claim_ran_out_is_refused(
    board: Board, store: Store, conn: psycopg.Connection
) -> None:
    item_id = await asking(board)
    assert runs(await history(board)) == {ASKER}
    lapse(conn, item_id)
    with pytest.raises(ToolError, match="holds no live assess claim"):
        await history(board)
    now = datetime.now(UTC)
    query = HistoryQuery(since=now - timedelta(hours=1), until=now)
    with pytest.raises(NoLiveAssessClaim):
        await store.factory_history(GATE, ASKER, query)


async def test_a_run_whose_claim_ended_is_refused(board: Board) -> None:
    item_id = await asking(board)
    await board.call(AS_DISPATCHER, "release", item_id=item_id, reason="stopped")
    with pytest.raises(ToolError, match="holds no live assess claim"):
        await history(board)
    # A later claim of the same item is another run's: the first stays refused.
    await claim(board, item_id, "20260101-assess-02", input_hash="hash-1")
    assert runs(await history(board, run="20260101-assess-02")) == {ASKER, "20260101-assess-02"}
    with pytest.raises(ToolError, match="holds no live assess claim"):
        await history(board)


async def test_a_run_whose_item_closed_is_refused(board: Board) -> None:
    item_id = await asking(board)
    await board.call(AS_OPERATOR, "reject", item_id=item_id, reason="stop")
    with pytest.raises(ToolError, match="holds no live assess claim"):
        await history(board)
