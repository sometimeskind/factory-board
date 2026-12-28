"""The reconciler lifts an incident's pause on three checks, and only such a pause
(homelab#4653, migrations/0051_incident_pause_lift.sql): the fix is live and healthy, the pages
are quiet, and a run closed the incident as resolved. The operator is told of the lift, and
when an incident in the pause closes in a way that leaves it to them.

The helpers are test_pause.py's. No test waits: a group's state is made older with SQL. Every
name, alert, repo and number here is invented.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, LiteralString

import psycopg
import pytest
import test_pause
from fastmcp.exceptions import ToolError
from helpers import (
    DISPATCHER,
    NIGHTLY,
    OPERATOR,
    RECONCILER,
    RUN,
    SESSION,
    as_tier,
    insert_stage_row,
    stage,
)
from psycopg import errors
from test_hook import (
    ALERTMANAGER,
    GROUP_KEY,
    INCIDENT_CLOSE,
    KEY,
    LABELS,
    REF,
    as_run,
    claim,
    notify,
)
from test_incident_fold import (
    BELT,
    BELT_GROUP,
    FAN_GROUP,
    HOLDER,
    OTHER_RUN,
    fold,
    held_page,
    page,
)
from test_pause import (
    AS_DISPATCHER,
    AS_NIGHTLY,
    AS_OPERATOR,
    AS_RECONCILER,
    AS_SESSION,
    BLAMES,
    DIGEST,
    FIX,
    FIXED,
    MERGE,
    OTHER_MERGE,
    WHY,
    Board,
    ask_for_work,
    close_work,
    deploy_check,
    let_in,
    paused_for_an_incident,
    two_incidents,
    written,
)
from test_server import AS_GATEWAY, RESULT

from factory_board.auth import Identity
from factory_board.config import DEFAULT_MIGRATIONS_DIR
from factory_board.kinds import Session, parse_operator_item
from factory_board.migrate import apply_migrations
from factory_board.store import Item, NotPermitted, Pool, Resolution, Store

board = test_pause.board

LIFT: LiteralString = "SELECT action FROM lift_incident_pause()"
STATES: LiteralString = "SELECT key, state FROM alert_states ORDER BY key"
FIX_LIVE, PAGES_QUIET, CLOSED_RESOLVED = "fix-live", "pages-quiet", "closed-resolved"
OTHER_FIX = FIX | {"number": 204}


def incident_of(run: Identity) -> str:
    assert run.run is not None
    return run.run.item_id


async def lift(board: Board) -> dict[str, Any]:
    return await board.call(AS_RECONCILER, "lift_incident_pause")


async def failing(board: Board) -> list[list[str]]:
    """The checks that fail, per incident in the pause's order; the pause still stands."""
    before = await board.call(AS_DISPATCHER, "list_claimable")
    answer = await lift(board)
    assert answer["status"] == "waiting", answer
    assert answer["paused"] == before["paused"]
    assert [entry["incident"] for entry in answer["incidents"]] == [
        entry["incident"] for entry in answer["paused"]["incidents"]
    ]
    after = await board.call(AS_DISPATCHER, "list_claimable")
    assert after["paused"] == before["paused"]
    return [entry["failing"] for entry in answer["incidents"]]


async def told(store: Store) -> list[Item]:
    """The operator's open `session` items: no test here writes one itself."""
    return [
        item
        for item in await store.list_open(OPERATOR, include_deferred=True)
        if item.kind == "session"
    ]


def aged(conn: psycopg.Connection, by: str = "31 minutes") -> None:
    """Every group has been in its state for so long."""
    conn.execute("UPDATE alert_states SET since = now() - %s::interval", (by,))


async def resolved(store: Store, group_key: str = GROUP_KEY) -> None:
    await notify(store, "resolved", stage="incident", groupKey=group_key)


async def merged(
    board: Board,
    store: Store,
    conn: psycopg.Connection,
    run: Identity,
    *,
    issue: int = 101,
    pull: dict[str, Any] = FIX,
    number: int = 1,
) -> None:
    """The incident run's work item, whose own run has closed naming the PR."""
    work = (await ask_for_work(board, run, issue))["item"]["id"]
    worker = f"20260101-work-0{number}"
    assert await let_in(store, conn, work, worker)
    await close_work(board, work, worker, FIXED | {"pr": pull})


async def checked(
    board: Board,
    store: Store,
    conn: psycopg.Connection,
    *,
    pull: dict[str, Any] = FIX,
    number: int = 1,
    outcome: str = "healthy",
    **fields: Any,
) -> str:
    """The PR's deploy-check, closed by its run; its ID."""
    check = await written(board, deploy_check(pull, **fields))
    checker = f"20260101-deploy-check-0{number}"
    assert await let_in(store, conn, check, checker)
    result = RESULT | {"outcome": outcome}
    await board.call(as_run(check, checker, "deploy-check"), "close_my_item", result=result)
    return check


async def close_incident(board: Board, run: Identity, outcome: str = "resolved") -> None:
    await board.call(run, "close_my_item", result=INCIDENT_CLOSE | {"outcome": outcome})


async def proven(board: Board, store: Store, conn: psycopg.Connection) -> Identity:
    """One incident's pause, for which all three checks hold; the incident's run."""
    run, _ = await paused_for_an_incident(board, store, conn)
    await merged(board, store, conn, run)
    await checked(board, store, conn)
    await close_incident(board, run)
    await resolved(store)
    aged(conn)
    return run


# ---- the lift ----


async def test_the_reconciler_lifts_an_incident_s_pause_when_the_three_checks_hold(
    board: Board, store: Store, conn: psycopg.Connection
) -> None:
    await proven(board, store, conn)
    review = (await store.create_item(RECONCILER, stage("review"))).item
    standing = (await board.call(AS_DISPATCHER, "list_claimable"))["paused"]
    assert not await let_in(store, conn, review.id, "20260101-review-01")

    assert await lift(board) == {"status": "lifted", "was": standing}
    assert await store.pause_state(OPERATOR) is None
    assert await let_in(store, conn, review.id, "20260101-review-01")
    # There is nothing to lift after it, and the operator is told once.
    assert await lift(board) == {"status": "not-paused"}
    assert len(await told(store)) == 1


async def test_the_operator_is_told_of_the_lift_by_an_urgent_item_that_holds_no_page(
    board: Board, store: Store, conn: psycopg.Connection
) -> None:
    run = await proven(board, store, conn)
    assert await told(store) == []
    await lift(board)

    [item] = await told(store)
    assert (item.assignee, item.urgent, item.holds) == ("operator", True, False)
    assert (item.claimed_by, item.created_by) == (OPERATOR.identity, "process:board")
    assert item.key == f"{KEY}:999999"
    parsed = parse_operator_item(item.fields)
    assert isinstance(parsed, Session)
    assert parsed.ticket is None
    for text in (parsed.summary, parsed.prompt):
        assert incident_of(run) in text
        assert f"{MERGE['repo']}#{MERGE['number']}" in text
    assert "The reconciler lifted" in parsed.summary
    # The page's next firing gets an item of its own, and the operator closes this one.
    assert await notify(store, stage="incident") == "written"
    await board.call(AS_OPERATOR, "done", item_id=item.id)
    assert await told(store) == []


async def test_a_satellite_s_pr_counts_by_the_record_of_the_digest_pr_s_check(
    board: Board, store: Store, conn: psycopg.Connection
) -> None:
    run, _ = await paused_for_an_incident(board, store, conn)
    await merged(board, store, conn, run)
    await close_incident(board, run)
    await resolved(store)
    aged(conn)
    carrier = await checked(board, store, conn, pull=DIGEST, carries=[FIX])
    # The digest PR's check is not the satellite PR's until its record is written.
    assert await failing(board) == [[FIX_LIVE]]
    await board.call(
        AS_RECONCILER,
        "write_stage_item",
        item=deploy_check(FIX),
        closed_as="healthy",
        carried_by=carrier,
    )
    assert (await lift(board))["status"] == "lifted"


# ---- the fix is live and healthy ----


async def test_an_incident_with_no_fix_pr_keeps_the_pause(
    board: Board, store: Store, conn: psycopg.Connection
) -> None:
    run, _ = await paused_for_an_incident(board, store, conn)
    await close_incident(board, run)
    await resolved(store)
    aged(conn)
    assert await failing(board) == [[FIX_LIVE]]


async def test_an_open_work_item_of_the_fix_keeps_the_pause(
    board: Board, store: Store, conn: psycopg.Connection
) -> None:
    run, _ = await paused_for_an_incident(board, store, conn)
    await merged(board, store, conn, run)
    await checked(board, store, conn)
    second = (await ask_for_work(board, run, 102))["item"]["id"]
    await close_incident(board, run)
    await resolved(store)
    aged(conn)
    assert await failing(board) == [[FIX_LIVE]]
    # Closed without a PR of its own, it is no longer in the way.
    await store.close_item(RECONCILER, second, Resolution.SUPERSEDED, {"cause": "closed"})
    assert (await lift(board))["status"] == "lifted"


async def test_each_pr_of_the_fix_needs_a_healthy_deploy_check(
    board: Board, store: Store, conn: psycopg.Connection
) -> None:
    run, _ = await paused_for_an_incident(board, store, conn)
    await merged(board, store, conn, run)
    await merged(board, store, conn, run, issue=102, pull=OTHER_FIX, number=2)
    await close_incident(board, run)
    await resolved(store)
    aged(conn)
    # None, then one of the two.
    assert await failing(board) == [[FIX_LIVE]]
    await checked(board, store, conn)
    assert await failing(board) == [[FIX_LIVE]]
    await checked(board, store, conn, pull=OTHER_FIX, number=2)
    assert (await lift(board))["status"] == "lifted"


async def test_the_newest_deploy_check_of_a_fix_s_pr_must_have_closed_as_healthy(
    board: Board, store: Store, conn: psycopg.Connection
) -> None:
    run, _ = await paused_for_an_incident(board, store, conn)
    await merged(board, store, conn, run)
    await close_incident(board, run)
    await resolved(store)
    aged(conn)

    await checked(board, store, conn, outcome="unhealthy")
    assert await failing(board) == [[FIX_LIVE]]
    # A record of a merge that deploys nothing is no healthy check.
    await board.call(
        AS_RECONCILER, "write_stage_item", item=deploy_check(FIX), closed_as="nothing-to-deploy"
    )
    assert await failing(board) == [[FIX_LIVE]]
    # Healthy once, and a newer check is open.
    await checked(board, store, conn, number=2)
    newer = await written(board, deploy_check(FIX))
    assert await failing(board) == [[FIX_LIVE]]
    # A check that closed as superseded says nothing about the deploy.
    await store.close_item(RECONCILER, newer, Resolution.SUPERSEDED, {"cause": "closed"})
    assert await failing(board) == [[FIX_LIVE]]
    await checked(board, store, conn, number=3)
    assert (await lift(board))["status"] == "lifted"


# ---- the pages are quiet ----


async def test_a_group_that_fires_or_resolved_less_than_30_minutes_ago_keeps_the_pause(
    board: Board, store: Store, conn: psycopg.Connection
) -> None:
    run, _ = await paused_for_an_incident(board, store, conn)
    await merged(board, store, conn, run)
    await checked(board, store, conn)
    await close_incident(board, run)
    # However long it has fired.
    aged(conn, "3 hours")
    assert await failing(board) == [[PAGES_QUIET]]
    # The resolve comes after the incident closed, and counts from its own time.
    await resolved(store)
    assert await failing(board) == [[PAGES_QUIET]]
    aged(conn, "29 minutes")
    assert await failing(board) == [[PAGES_QUIET]]
    # A repeated resolve does not start it again.
    aged(conn)
    await resolved(store)
    assert (await lift(board))["status"] == "lifted"


async def test_a_firing_after_the_resolve_ends_it(
    board: Board, store: Store, conn: psycopg.Connection
) -> None:
    await proven(board, store, conn)
    # The incident is closed, so the firing writes an item of its own.
    assert await notify(store, stage="incident") == "written"
    assert await failing(board) == [[PAGES_QUIET]]
    aged(conn)
    assert await failing(board) == [[PAGES_QUIET]]
    await resolved(store)
    assert await failing(board) == [[PAGES_QUIET]]
    aged(conn)
    assert (await lift(board))["status"] == "lifted"


async def test_a_group_the_board_has_not_heard_of_is_not_quiet(
    board: Board, store: Store, conn: psycopg.Connection
) -> None:
    await proven(board, store, conn)
    conn.execute("DELETE FROM alert_states")
    assert await failing(board) == [[PAGES_QUIET]]


async def test_a_folded_group_that_fires_or_resolved_lately_keeps_the_pause(
    board: Board, store: Store, conn: psycopg.Connection
) -> None:
    held = await held_page(store, conn)
    await page(store, BELT_GROUP)
    await fold(store, held.id, BELT)
    run = as_run(held.id, HOLDER.identity.removeprefix("run:"), "incident")
    await board.call(run, "pause_for_incident", **MERGE, reason=BLAMES)
    await merged(board, store, conn, run)
    await checked(board, store, conn)
    await close_incident(board, run)
    await resolved(store)
    aged(conn)
    assert await failing(board) == [[PAGES_QUIET]]

    # Its next firing is folded into another incident: it is still a page of the first.
    assert await notify(store, stage="incident", groupKey=BELT_GROUP) == "written"
    later = await page(store, FAN_GROUP)
    await claim(store, conn, later.id, OTHER_RUN)
    assert (await fold(store, later.id, BELT, run=OTHER_RUN))["status"] == "folded"
    assert await failing(board) == [[PAGES_QUIET]]
    await resolved(store, BELT_GROUP)
    assert await failing(board) == [[PAGES_QUIET]]
    # The other incident's own page is no page of this one, and goes on firing.
    aged(conn)
    assert (await lift(board))["status"] == "lifted"


async def test_the_board_keeps_each_group_s_state_whatever_is_open_under_its_key(
    store: Store, conn: psycopg.Connection
) -> None:
    since: LiteralString = "SELECT since FROM alert_states"
    # A resolve with no item, a firing that writes one, a repeat, and a resolve that closes it.
    assert await notify(store, "resolved") == "repeat"
    assert conn.execute(STATES).fetchall() == [(KEY, "resolved")]
    assert await notify(store) == "written"
    assert conn.execute(STATES).fetchall() == [(KEY, "firing")]
    first = conn.execute(since).fetchone()
    assert await notify(store) == "repeat"
    assert conn.execute(since).fetchone() == first
    assert await notify(store, "resolved") == "closed"
    assert conn.execute(STATES).fetchall() == [(KEY, "resolved")]
    second = conn.execute(since).fetchone()
    assert first is not None and second is not None and second > first
    assert await notify(store, "resolved") == "repeat"
    assert conn.execute(since).fetchone() == second


async def test_a_group_whose_rule_turned_routine_still_fires(
    board: Board, store: Store, conn: psycopg.Connection
) -> None:
    await proven(board, store, conn)
    routine: dict[str, Any] = {"commonLabels": LABELS | {"routine": "true"}}
    # The chore is no page, and the group is not quiet for all that (homelab#4657).
    assert await notify(store, stage="incident", **routine) == "written"
    assert (KEY, "firing") in conn.execute(STATES).fetchall()
    aged(conn)
    assert await failing(board) == [[PAGES_QUIET]]
    assert await notify(store, "resolved", stage="incident", **routine) == "closed"
    assert await failing(board) == [[PAGES_QUIET]]
    aged(conn)
    assert (await lift(board))["status"] == "lifted"


def test_only_the_hook_says_whether_a_group_fires(migrated: None, app_url: str) -> None:
    note: LiteralString = "SELECT alert_noted(%s, %s)"
    for caller in (OPERATOR, SESSION, HOLDER, RECONCILER, DISPATCHER):
        with pytest.raises(errors.InsufficientPrivilege), as_tier(app_url, caller) as tier:
            tier.execute(note, (KEY, "resolved"))
    for key, state in ((REF, "firing"), (f"routine:{REF}", "firing"), (KEY, "quiet")):
        with pytest.raises(errors.CheckViolation), as_tier(app_url, ALERTMANAGER) as tier:
            tier.execute(note, (key, state))


# ---- the incident is closed as resolved ----


async def test_an_open_incident_keeps_the_pause(
    board: Board, store: Store, conn: psycopg.Connection
) -> None:
    run, _ = await paused_for_an_incident(board, store, conn)
    # Nothing holds yet, and each check is named.
    assert await failing(board) == [[FIX_LIVE, PAGES_QUIET, CLOSED_RESOLVED]]
    await merged(board, store, conn, run)
    await checked(board, store, conn)
    await resolved(store)
    aged(conn)
    assert await failing(board) == [[CLOSED_RESOLVED]]
    assert await told(store) == []


@pytest.mark.parametrize("outcome", ["handed-off", "none"])
async def test_an_incident_a_run_closed_otherwise_leaves_the_pause_to_the_operator(
    board: Board, store: Store, conn: psycopg.Connection, outcome: str
) -> None:
    run, _ = await paused_for_an_incident(board, store, conn)
    await merged(board, store, conn, run)
    await checked(board, store, conn)
    await resolved(store)
    aged(conn)
    await close_incident(board, run, outcome)

    # The operator is told at the close, before any lift is tried.
    [item] = await told(store)
    assert (item.urgent, item.holds, item.key) == (True, False, f"{KEY}:999999")
    assert (item.claimed_by, item.created_by) == (OPERATOR.identity, "process:board")
    parsed = parse_operator_item(item.fields)
    assert isinstance(parsed, Session)
    for text in (parsed.summary, parsed.prompt):
        assert incident_of(run) in text
        assert f"{MERGE['repo']}#{MERGE['number']}" in text
        assert f"closed as {outcome}" in text
    assert "stands" in parsed.summary

    assert await failing(board) == [[CLOSED_RESOLVED]]
    assert await told(store) == [item]
    assert (await board.call(AS_OPERATOR, "resume"))["status"] == "resumed"


async def test_a_superseded_incident_leaves_the_pause_to_the_operator(
    board: Board, store: Store, conn: psycopg.Connection
) -> None:
    run, _ = await paused_for_an_incident(board, store, conn)
    await store.release_claim(DISPATCHER, incident_of(run), "stopped")
    assert await notify(store, "resolved", stage="incident") == "closed"
    [item] = await told(store)
    assert "closed as superseded: alert-resolved" in item.fields["summary"]
    aged(conn)
    assert await failing(board) == [[FIX_LIVE, CLOSED_RESOLVED]]


async def test_nothing_is_said_of_an_incident_that_closes_as_resolved_or_is_in_no_pause(
    board: Board, store: Store, conn: psycopg.Connection
) -> None:
    run, other = await paused_for_an_incident(board, store, conn)
    await close_incident(board, run)
    # An incident beside the one the pause names.
    await close_incident(board, other, "handed-off")
    assert await told(store) == []


@pytest.mark.parametrize("theirs", [AS_OPERATOR, AS_RECONCILER], ids=lambda i: i.caller.identity)
async def test_nothing_is_said_when_the_pause_was_taken_over(
    board: Board, store: Store, conn: psycopg.Connection, theirs: Identity
) -> None:
    run, _ = await paused_for_an_incident(board, store, conn)
    await board.call(theirs, "pause", reason=WHY)
    await close_incident(board, run, "handed-off")
    assert await told(store) == []


async def test_a_board_that_knows_no_operator_holds_the_item_itself(
    pool: Pool, conn: psycopg.Connection
) -> None:
    store = Store(pool)
    board = Board(store)
    run, _ = await paused_for_an_incident(board, store, conn)
    await close_incident(board, run, "handed-off")
    [item] = await told(store)
    assert item.claimed_by == "process:board"
    # `done` is for an item they hold; `reject` closes any.
    await board.call(AS_OPERATOR, "reject", item_id=item.id, reason="seen")
    assert await told(store) == []


# ---- more than one incident ----


async def test_one_incident_whose_check_fails_keeps_the_pause_for_all(
    board: Board, store: Store, conn: psycopg.Connection
) -> None:
    run, other = await two_incidents(store, conn)
    await board.call(run, "pause_for_incident", **MERGE, reason=BLAMES)
    await board.call(other, "pause_for_incident", **OTHER_MERGE, reason=BLAMES)
    await merged(board, store, conn, run)
    await checked(board, store, conn)
    for closing, group_key in ((run, GROUP_KEY), (other, BELT_GROUP)):
        await close_incident(board, closing)
        await resolved(store, group_key)
    aged(conn)
    # One incident's fix is not the other's.
    assert await failing(board) == [[], [FIX_LIVE]]
    assert await told(store) == []


async def test_a_pause_with_two_incidents_is_lifted_when_the_checks_hold_for_both(
    board: Board, store: Store, conn: psycopg.Connection
) -> None:
    run, other = await two_incidents(store, conn)
    await board.call(run, "pause_for_incident", **MERGE, reason=BLAMES)
    await board.call(other, "pause_for_incident", **OTHER_MERGE, reason=BLAMES)
    await merged(board, store, conn, run)
    await merged(board, store, conn, other, issue=103, pull=OTHER_FIX, number=2)
    await checked(board, store, conn)
    await checked(board, store, conn, pull=OTHER_FIX, number=2)
    for closing, group_key in ((run, GROUP_KEY), (other, BELT_GROUP)):
        await close_incident(board, closing)
        await resolved(store, group_key)
    aged(conn)
    assert (await lift(board))["status"] == "lifted"
    [item] = await told(store)
    summary = item.fields["summary"]
    for closed, merge in ((run, MERGE), (other, OTHER_MERGE)):
        assert f"item {incident_of(closed)} (merge {merge['repo']}#{merge['number']})" in summary


# ---- the pauses it does not lift, and who may call it ----


@pytest.mark.parametrize("taken_over", [True, False])
@pytest.mark.parametrize("theirs", [AS_OPERATOR, AS_RECONCILER], ids=lambda i: i.caller.identity)
async def test_the_operator_s_and_the_reconciler_s_pause_is_never_lifted_on_the_checks(
    board: Board,
    store: Store,
    conn: psycopg.Connection,
    app_url: str,
    theirs: Identity,
    taken_over: bool,
) -> None:
    await proven(board, store, conn)
    if not taken_over:
        await board.call(AS_OPERATOR, "resume")
    standing = (await board.call(theirs, "pause", reason=WHY))["paused"]
    before = await store.pause_state(OPERATOR)

    assert await lift(board) == {"status": "not-an-incidents", "paused": standing}
    with as_tier(app_url, RECONCILER) as tier:
        assert tier.execute(LIFT).fetchone() == ("kept",)
        with pytest.raises(errors.InsufficientPrivilege), tier.transaction():
            tier.execute("SELECT * FROM lift_pause()")
        with pytest.raises(errors.InsufficientPrivilege), tier.transaction():
            tier.execute("DELETE FROM pause")
    assert await store.pause_state(OPERATOR) == before
    assert await told(store) == []


async def test_no_pause_is_nothing_to_lift(board: Board, store: Store) -> None:
    assert await lift(board) == {"status": "not-paused"}
    assert await store.lift_incident_pause(RECONCILER) == ("none", None, ())


async def test_nobody_but_the_reconciler_lifts_a_pause_on_the_checks(
    board: Board, store: Store, conn: psycopg.Connection, app_url: str
) -> None:
    run = await proven(board, store, conn)
    for identity in (AS_OPERATOR, AS_SESSION, AS_NIGHTLY, AS_DISPATCHER, AS_GATEWAY, run):
        with pytest.raises(ToolError, match="not a tool of this caller's tier"):
            await board.call(identity, "lift_incident_pause")
    for caller in (OPERATOR, SESSION, RUN, HOLDER, NIGHTLY, DISPATCHER, ALERTMANAGER):
        with pytest.raises(NotPermitted):
            await store.lift_incident_pause(caller)
        with pytest.raises(errors.InsufficientPrivilege), as_tier(app_url, caller) as tier:
            tier.execute(LIFT)
    assert await store.pause_state(OPERATOR) is not None


def test_the_lift_runs_as_the_owner_and_no_tier_calls_or_reads_what_it_uses(
    migrated: None, owner_url: str, app_url: str
) -> None:
    mine = "board_owner=X/board_owner"
    with psycopg.connect(owner_url) as owner:
        functions = owner.execute(
            "SELECT proname, prosecdef, proconfig, pg_get_userbyid(proowner), proacl::text "
            "FROM pg_proc WHERE pronamespace = 'public'::regnamespace AND proname IN "
            "('alert_folds_keep', 'alert_noted', 'board_incident_resolved', 'board_note_alert', "
            "'board_write_pause_item','incident_failing_checks', 'items_tell_of_standing_pause', "
            "'lift_incident_pause') ORDER BY proname"
        ).fetchall()
        tables = owner.execute(
            "SELECT relname, relrowsecurity, relforcerowsecurity, pg_get_userbyid(relowner) "
            "FROM pg_class WHERE relname IN ('alert_states', 'incident_folds') ORDER BY relname"
        ).fetchall()
    path = ["search_path=pg_catalog, pg_temp"]
    only_mine = f"{{{mine}}}"
    processes = f"{{{mine},board_process=X/board_owner}}"
    assert functions == [
        ("alert_folds_keep", False, path, "board_owner", only_mine),
        ("alert_noted", True, path, "board_owner", processes),
        ("board_incident_resolved", False, path, "board_owner", only_mine),
        ("board_note_alert", False, path, "board_owner", only_mine),
        ("board_write_pause_item", False, path, "board_owner", only_mine),
        ("incident_failing_checks", False, path, "board_owner", only_mine),
        ("items_tell_of_standing_pause", True, path, "board_owner", only_mine),
        ("lift_incident_pause", True, path, "board_owner", processes),
    ]
    assert tables == [
        ("alert_states", True, True, "board_owner"),
        ("incident_folds", True, True, "board_owner"),
    ]
    reads: list[LiteralString] = ["SELECT * FROM alert_states", "SELECT * FROM incident_folds"]
    for caller in (OPERATOR, SESSION, RECONCILER, ALERTMANAGER):
        for statement in reads:
            with pytest.raises(errors.InsufficientPrivilege), as_tier(app_url, caller) as tier:
                tier.execute(statement)


def test_what_the_operator_is_told_is_cut_to_what_an_item_holds(
    migrated: None, conn: psycopg.Connection
) -> None:
    conn.execute("SELECT board_write_pause_item(%s, %s, %s)", (KEY, "word " * 500, "word " * 500))
    # A second item about the page takes the next number.
    conn.execute("SELECT board_write_pause_item(%s, 'short', 'short')", (KEY,))
    rows = conn.execute("SELECT key, fields FROM items ORDER BY key DESC").fetchall()
    assert [key for key, _ in rows] == [f"{KEY}:999999", f"{KEY}:999998"]
    parsed = parse_operator_item(rows[0][1])
    assert isinstance(parsed, Session)
    assert (len(parsed.summary), len(parsed.prompt)) == (499, 1999)


def test_0051_keeps_the_folds_that_stood_before_it(
    owner_url: str, tmp_path: Path, conn: psycopg.Connection
) -> None:
    for path in DEFAULT_MIGRATIONS_DIR.glob("*.sql"):
        if int(path.name[:4]) < 51:
            (tmp_path / path.name).write_text(path.read_text())
    apply_migrations(owner_url, tmp_path)
    insert_stage_row(
        conn,
        "aaaaaaaa",
        assignee="incident",
        subject_repo=None,
        subject_type="alert",
        subject_ref=REF,
        key=KEY,
    )
    conn.execute(
        "INSERT INTO alert_folds (key, into_id, folded_by) VALUES (%s, 'aaaaaaaa', %s)",
        (BELT, HOLDER.identity),
    )
    assert apply_migrations(owner_url, DEFAULT_MIGRATIONS_DIR)[0] == "0051_incident_pause_lift"
    kept = conn.execute("SELECT incident_id, key FROM incident_folds").fetchall()
    assert kept == [("aaaaaaaa", BELT)]
