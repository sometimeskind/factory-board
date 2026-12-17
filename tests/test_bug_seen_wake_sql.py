"""A bug a run saw in passing wakes assess (homelab#3987): when a stage's item closes as done
with a `bug-seen` entry in its result's `friction`, the board writes an `assess` item about
each entry (migrations/0027_bug_seen_wake.sql). Plain SQL past the store, then one run's
close through the board's tools.

Every repo, number, item, run and entry here is invented.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from typing import TYPE_CHECKING, Any

import psycopg
import pytest
import test_server
from fastmcp.exceptions import ToolError
from helpers import (
    OPERATOR,
    RECONCILER,
    REPO,
    RUN,
    SESSION,
    as_tier,
    insert_row,
    insert_stage_row,
)
from psycopg import errors
from psycopg.types.json import Jsonb
from test_run_tools import as_run, running
from test_server import AS_DISPATCHER, AS_RECONCILER, RESULT, TICKET, claim

from factory_board.kinds import Assess, parse_stage_item
from factory_board.store import Caller

if TYPE_CHECKING:
    from test_server import Board

board = test_server.board

CLOSE_AS = "UPDATE items SET closed_at = now(), resolution = %s, result = %s WHERE id = %s"
CLOSED = "wwwwwwww"
OTHER_CLOSED = "xxxxxxxx"
ON_ISSUE = f"issue {REPO}#101"
SEEN: dict[str, Any] = {
    "kind": "bug-seen",
    "where": "example/repo: scripts/count_widgets.py",
    "cost": "minutes",
    "why": "it counts each widget twice",
}
ELSEWHERE: dict[str, Any] = SEEN | {"where": "example/repo: press check", "cost": "wrong-turn"}
NOT_A_BUG: list[dict[str, Any]] = [
    SEEN | {"kind": kind} for kind in ("slow", "misleading", "flaky", "toil")
]


@pytest.fixture
def owner(migrated: None, owner_url: str) -> Iterator[psycopg.Connection]:
    with psycopg.connect(owner_url, autocommit=True) as connection:
        yield connection


def close(
    owner: psycopg.Connection,
    friction: list[Any] | None,
    resolution: str = "done",
    item_id: str = CLOSED,
) -> None:
    """Close a stage's item with a work run's result that holds this `friction` (None: the
    result has no `friction` key)."""
    result: dict[str, Any] = {"kind": "work", "outcome": "gave-up", "summary": "CI can't be read"}
    if friction is not None:
        result["friction"] = friction
    done = owner.execute(CLOSE_AS, (resolution, Jsonb(result), item_id))
    assert done.rowcount == 1


def key_of(item_id: str, where: str) -> str:
    return f"bug-seen:{item_id}:{hashlib.sha256(where.encode()).hexdigest()[:16]}"


def bug_seen_items(owner: psycopg.Connection) -> list[tuple[Any, ...]]:
    """The assess items about a bug seen, by key: (key, fields, reasons, urgent, holder,
    creator, open, not_before)."""
    return owner.execute(
        "SELECT key, fields, reasons, urgent, claimed_by, created_by, closed_at IS NULL, "
        "not_before FROM items WHERE kind = 'assess' AND key LIKE 'bug-seen:%' ORDER BY key"
    ).fetchall()


def fields_for(entry: dict[str, Any], subject: str | None, stage: str = "work") -> dict[str, Any]:
    return {
        "kind": "assess",
        "issue": None,
        "pr": None,
        "bug_seen": {"item": CLOSED, "stage": stage, "subject": subject} | entry,
        "note": None,
    }


# ---- One entry, one item ----


def test_a_close_with_one_bug_seen_entry_writes_one_assess_item(owner: psycopg.Connection) -> None:
    insert_stage_row(owner, CLOSED)
    assert bug_seen_items(owner) == []
    close(owner, [SEEN])
    fields = fields_for(SEEN, ON_ISSUE)
    key = key_of(CLOSED, SEEN["where"])
    assert bug_seen_items(owner) == [
        (key, fields, ["bug-seen"], False, None, "process:board", True, None)
    ]
    # No subject and no ticket: the key names it.
    row = owner.execute(
        "SELECT subject_repo, subject_type, subject_ref, assignee FROM items WHERE key = %s",
        (key,),
    ).fetchone()
    assert row == (None, None, None, "assess")
    # The fields are the `Assess` model's, as the factory's assess role takes them.
    parsed = parse_stage_item(fields)
    assert isinstance(parsed, Assess) and parsed.bug_seen is not None
    assert (parsed.issue, parsed.pr, parsed.alert) == (None, None, None)
    assert parsed.model_dump(mode="json") == fields
    # The closed work item's issue gets no assess item from it.
    count = owner.execute("SELECT count(*) FROM items WHERE kind = 'assess'").fetchone()
    assert count == (1,)


@pytest.mark.parametrize(
    ("stage", "subject", "label"),
    [
        ("work", {"subject_type": "issue", "subject_ref": "101"}, ON_ISSUE),
        ("deploy-check", {"subject_type": "pr", "subject_ref": "202"}, f"pr {REPO}#202"),
        (
            "assess",
            {
                "subject_type": "alert",
                "subject_repo": None,
                "subject_ref": "0123456789abcdef",
                "key": "alert:0123456789abcdef",
            },
            "alert 0123456789abcdef",
        ),
        (
            "review",
            {
                "subject_type": None,
                "subject_repo": None,
                "subject_ref": None,
                "key": "finding:widget-press-hot",
            },
            None,
        ),
    ],
    ids=["issue", "pr", "alert", "no-subject"],
)
def test_every_stage_s_close_wakes_and_names_its_item(
    owner: psycopg.Connection, stage: str, subject: dict[str, Any], label: str | None
) -> None:
    insert_stage_row(owner, CLOSED, assignee=stage, **subject)
    close(owner, [SEEN])
    expected = fields_for(SEEN, label, stage)
    assert [row[1] for row in bug_seen_items(owner)] == [expected]
    assert isinstance(parse_stage_item(expected), Assess)


# ---- No entry, no item ----


@pytest.mark.parametrize(
    "friction",
    [None, [], NOT_A_BUG[:1], NOT_A_BUG],
    ids=["no-key", "empty", "slow", "every-other-kind"],
)
def test_a_close_with_no_bug_seen_entry_writes_none(
    owner: psycopg.Connection, friction: list[Any] | None
) -> None:
    insert_stage_row(owner, CLOSED)
    close(owner, friction)
    assert bug_seen_items(owner) == []


def test_a_close_with_no_result_writes_none(owner: psycopg.Connection) -> None:
    insert_stage_row(owner, CLOSED)
    owner.execute(CLOSE_AS, ("done", None, CLOSED))
    assert bug_seen_items(owner) == []


@pytest.mark.parametrize("resolution", ["superseded", "rejected", "replied"])
def test_a_close_that_is_not_done_writes_none(owner: psycopg.Connection, resolution: str) -> None:
    insert_stage_row(owner, CLOSED)
    close(owner, [SEEN], resolution)
    assert bug_seen_items(owner) == []


def test_an_operator_s_item_writes_none(owner: psycopg.Connection) -> None:
    insert_row(owner, id=CLOSED)
    close(owner, [SEEN])
    assert bug_seen_items(owner) == []


def test_an_entry_that_is_not_one_is_skipped_and_the_close_goes_through(
    owner: psycopg.Connection,
) -> None:
    insert_stage_row(owner, CLOSED)
    broken = ["bug-seen", SEEN | {"where": 5}, SEEN | {"why": None}, SEEN | {"where": ""}]
    close(owner, [*broken, SEEN])
    assert [row[0] for row in bug_seen_items(owner)] == [key_of(CLOSED, SEEN["where"])]


# ---- Once per close, once per place ----


def test_two_entries_in_two_places_write_two_and_one_place_twice_writes_one(
    owner: psycopg.Connection,
) -> None:
    insert_stage_row(owner, CLOSED)
    again = SEEN | {"why": "and the total is off as well", "cost": "wrong-turn"}
    close(owner, [SEEN, ELSEWHERE, again, NOT_A_BUG[0]])
    rows = bug_seen_items(owner)
    by_key = {row[0]: row[1]["bug_seen"] for row in rows}
    # The first entry in a place is the one written.
    assert by_key == {
        key_of(CLOSED, SEEN["where"]): fields_for(SEEN, ON_ISSUE)["bug_seen"],
        key_of(CLOSED, ELSEWHERE["where"]): fields_for(ELSEWHERE, ON_ISSUE)["bug_seen"],
    }
    assert [row[2] for row in rows] == [["bug-seen"], ["bug-seen"]]


def test_the_same_close_seen_again_writes_nothing_more(owner: psycopg.Connection) -> None:
    insert_stage_row(owner, CLOSED)
    close(owner, [SEEN])
    (first,) = bug_seen_items(owner)

    def replay() -> None:
        # Only the owner may reopen a closed item; nothing on the board does.
        owner.execute(
            "UPDATE items SET closed_at = NULL, resolution = NULL, result = NULL WHERE id = %s",
            (CLOSED,),
        )
        close(owner, [SEEN])

    # While the item about it is open.
    replay()
    assert bug_seen_items(owner) == [first]
    # And once it closed: the key stops it all the same.
    owner.execute(
        "UPDATE items SET closed_at = now(), resolution = 'done', result = '{}' WHERE key = %s",
        (first[0],),
    )
    replay()
    assert [row[0] for row in bug_seen_items(owner)] == [first[0]]


def test_another_item_s_close_in_the_same_place_writes_its_own(owner: psycopg.Connection) -> None:
    insert_stage_row(owner, CLOSED)
    insert_stage_row(owner, OTHER_CLOSED, subject_ref="102")
    close(owner, [SEEN])
    close(owner, [SEEN], item_id=OTHER_CLOSED)
    keys = [row[0] for row in bug_seen_items(owner)]
    assert len(keys) == 2
    assert set(keys) == {key_of(CLOSED, SEEN["where"]), key_of(OTHER_CLOSED, SEEN["where"])}


# ---- The other wakes are left alone ----


def test_the_issue_s_open_assess_item_is_not_touched(owner: psycopg.Connection) -> None:
    insert_stage_row(owner, "aaaaaaaa", assignee="assess", reasons=["changed"])
    insert_stage_row(owner, CLOSED)
    close(owner, [SEEN])
    row = owner.execute(
        "SELECT reasons, pending_reasons, urgent FROM items WHERE id = %s", ("aaaaaaaa",)
    ).fetchone()
    assert row == (["changed"], [], False)
    assert len(bug_seen_items(owner)) == 1


# ---- Whose function it is ----


def test_the_wake_is_the_owner_s_and_no_tier_calls_it(
    app_url: str, owner: psycopg.Connection
) -> None:
    row = owner.execute(
        "SELECT prosecdef, proconfig, pg_get_userbyid(proowner), proacl::text FROM pg_proc "
        "WHERE pronamespace = 'public'::regnamespace AND proname = %s",
        ("items_wake_assess_on_bug_seen",),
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
            conn.execute("SELECT items_wake_assess_on_bug_seen()")


# ---- Through the board ----


async def test_a_run_s_close_wakes_assess_and_the_item_is_claimed_without_a_hash(
    board: Board,
) -> None:
    run, item_id, _ = await running(board)
    await board.call(run, "close_my_item", result=RESULT | {"friction": [SEEN]})
    listed = await board.call(AS_DISPATCHER, "list_claimable")
    (item,) = [entry for entry in listed["items"] if (entry["key"] or "").startswith("bug-seen:")]
    assert item["key"] == key_of(item_id, SEEN["where"])
    assert (item["subject"], item["reasons"], item["urgent"]) == (None, ["bug-seen"], False)
    expected = {"item": item_id, "stage": "deploy-check", "subject": f"pr {REPO}#202"} | SEEN
    assert item["fields"]["bug_seen"] == expected
    # It is claimed with no issue's hash, as an item on an alert is, and its run reads it.
    claimed = await claim(board, item["id"], "20260101-assess-01")
    assert claimed["status"] == "claimed"
    mine = await board.call(as_run("20260101-assess-01", item["id"], "assess"), "my_item")
    assert mine["fields"] == item["fields"]


async def test_the_reconciler_writes_no_bug_seen_wake(board: Board) -> None:
    with pytest.raises(ToolError, match="the board's to write"):
        await board.call(AS_RECONCILER, "write_stage_item", item=fields_for(SEEN, ON_ISSUE))
    with pytest.raises(ToolError, match="the board's to write"):
        await board.call(
            AS_RECONCILER,
            "write_stage_item",
            item={"kind": "assess", "issue": TICKET},
            reasons=["bug-seen"],
        )
