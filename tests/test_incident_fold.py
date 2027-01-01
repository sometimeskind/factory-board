"""Folding a page into an incident, and what an incident run may write (homelab#4003,
migrations/0030_incident_fold_and_run_writes.sql): a later page with the same cause goes to
the open incident instead of starting a second one; an incident run writes an urgent work
item the fix-forward limit does not count, and an item that does not hold the page.

Every alert, run, repo and text here is invented.
"""

from __future__ import annotations

import hashlib
from typing import Any

import psycopg
import pytest
from fastmcp.exceptions import ToolError
from helpers import (
    DISPATCHER,
    OPERATOR,
    RECONCILER,
    REPO,
    SESSION,
    as_tier,
    insert_row,
    insert_stage_row,
)
from psycopg import errors
from psycopg.types.json import Jsonb
from test_hook import (
    ALERTMANAGER,
    ASSESS_RUN,
    INCIDENT_CLOSE,
    INCIDENT_RUN,
    KEY,
    REF,
    alert_items,
    as_run,
    call_as,
    claim,
    notifications,
    notify,
)

from factory_board.store import Caller, Item, Resolution, Store, Tier

OTHER_RUN = "20260101-incident-02"
WORK_RUN = "20260101-work-01"
HOLDER = Caller(Tier.AGENT, f"run:{INCIDENT_RUN}")
HOLDS_FALSE_POLICY = "items_insert_holds_false_for_incident_run"
HOLDS_FALSE_CHECK = "items_holds_false_on_operator_issue"


def key_of(group_key: str) -> str:
    return f"alert:{hashlib.sha256(group_key.encode()).hexdigest()[:16]}"


def group(alertname: str) -> tuple[str, str]:
    """A made-up group's key, and its item's key."""
    group_key = f'{{}}/{{severity="critical"}}:{{alertname="{alertname}", namespace="widgets"}}'
    return group_key, key_of(group_key)


BELT_GROUP, BELT = group("WidgetBeltSlips")
FAN_GROUP, FAN = group("WidgetFanStopped")
OIL_GROUP, OIL = group("WidgetOilLow")
TICKET = {"repo": REPO, "number": 101}
FILES = ["press/config.yaml"]
DECISION = {
    "kind": "decision",
    "summary": "Whether to replace the widget press's belt.",
    "options": ["Replace the belt", "Leave it"],
}
SESSION_ITEM = {
    "kind": "session",
    "summary": "Look at the widget press with the operator.",
    "prompt": "Walk through the widget press's belt with the operator.",
}
STEP: dict[str, Any] = {
    "kind": "manual",
    "summary": "The widget press's belt needs a new one.",
    "machine": "workstation",
    "steps": {"repo": REPO, "path": "docs/press.md", "heading": "Replace the belt"},
}


async def page(store: Store, group_key: str, stage: str | None = "incident") -> Item:
    """The item a firing notification of the group wrote."""
    assert await notify(store, stage=stage, groupKey=group_key) == "written"
    listed = await store.list_open(RECONCILER, include_deferred=True)
    [item] = [one for one in listed if one.key == key_of(group_key)]
    return item


async def held_page(store: Store, conn: psycopg.Connection) -> Item:
    """The test group's incident item, claimed by INCIDENT_RUN."""
    assert await notify(store, stage="incident") == "written"
    [item] = await alert_items(store, "incident")
    await claim(store, conn, item.id, INCIDENT_RUN)
    return item


async def fold(store: Store, held: str, ref: str, run: str = INCIDENT_RUN) -> Any:
    return await call_as(store, as_run(held, run, "incident"), "fold_page", group_key_ref=ref)


async def item_of(store: Store, item_id: str) -> Item:
    return await store.get_item(RECONCILER, item_id)


def shown(item: Item) -> list[tuple[str, str, str]]:
    """The timeline without its times: writer, kind, text."""
    return [(entry["by"], entry["kind"], entry["text"]) for entry in item.timeline]


def open_under(listed: list[Item], key: str) -> list[Item]:
    return [item for item in listed if item.key == key]


# ---- fold_page ----


async def test_a_fold_closes_the_page_s_item_and_writes_a_fold_entry(
    store: Store, conn: psycopg.Connection
) -> None:
    held = await held_page(store, conn)
    later = await page(store, BELT_GROUP)

    answer = await fold(store, held.id, BELT)
    assert answer["status"] == "folded"
    assert answer["page"]["id"] == later.id
    assert answer["page"]["open"] is False
    assert "note" not in answer
    closed = await item_of(store, later.id)
    assert closed.resolution is Resolution.SUPERSEDED
    assert closed.result == {"cause": "folded", "into": held.id}
    text = f"Page {BELT} (item {later.id}) is folded into this incident."
    folded = (f"run:{INCIDENT_RUN}", "fold", text)
    assert shown(await item_of(store, held.id)) == [folded]
    assert answer["timeline"] == list((await item_of(store, held.id)).timeline)
    # The page's own item says why it closed.
    assert shown(closed) == [(f"run:{INCIDENT_RUN}", "close", "superseded: folded")]

    # The ref alone names the page too; a repeat writes nothing.
    again = await fold(store, held.id, BELT.removeprefix("alert:"))
    assert again["status"] == "repeat"
    assert again["page"]["id"] == later.id
    assert shown(await item_of(store, held.id)) == [folded]
    # Nothing paused.
    assert await store.pause_state(RECONCILER) is None


async def test_a_later_firing_of_a_folded_page_writes_a_fold_entry_and_no_item(
    store: Store, conn: psycopg.Connection
) -> None:
    held = await held_page(store, conn)
    await page(store, BELT_GROUP)
    await fold(store, held.id, BELT)
    before = notifications("firing", "folded")

    # Whatever the setting: the page is the incident's.
    assert await notify(store, stage="incident", groupKey=BELT_GROUP) == "folded"
    assert await notify(store, groupKey=BELT_GROUP) == "folded"
    assert notifications("firing", "folded") - before == 2
    assert open_under(await store.list_open(RECONCILER, include_deferred=True), BELT) == []
    text = f"Page {BELT} fired again, and is folded into this incident."
    again = ("process:alertmanager", "fold", text)
    assert shown(await item_of(store, held.id))[1:] == [again, again]
    # Its resolve finds no item open under its key.
    assert await notify(store, "resolved", groupKey=BELT_GROUP) == "repeat"

    # Once the incident closes, the page's next firing writes an item of its own again.
    run = as_run(held.id, INCIDENT_RUN, "incident")
    await call_as(store, run, "close_my_item", result=INCIDENT_CLOSE)
    assert await notify(store, stage="incident", groupKey=BELT_GROUP) == "written"
    assert len(open_under(await alert_items(store, "incident"), BELT)) == 1


async def test_a_page_another_run_holds_stays_with_it_and_its_firings_come_here(
    store: Store, conn: psycopg.Connection
) -> None:
    held = await held_page(store, conn)
    later = await page(store, BELT_GROUP)
    await claim(store, conn, later.id, OTHER_RUN)

    answer = await fold(store, held.id, BELT)
    assert answer["status"] == "folded"
    assert answer["page"]["open"] is True
    assert f"held by run:{OTHER_RUN}" in answer["note"]
    assert (await item_of(store, later.id)).claimed_by == f"run:{OTHER_RUN}"
    assert [entry[1] for entry in shown(await item_of(store, held.id))] == ["fold"]
    assert (await fold(store, held.id, BELT))["status"] == "repeat"

    # While its own item is open a firing is a repeat; once that run closes it, the page's
    # firings go to the incident.
    assert await notify(store, stage="incident", groupKey=BELT_GROUP) == "repeat"
    other = as_run(later.id, OTHER_RUN, "incident")
    await call_as(store, other, "close_my_item", result=INCIDENT_CLOSE | {"outcome": "none"})
    assert await notify(store, stage="incident", groupKey=BELT_GROUP) == "folded"


async def test_what_was_folded_into_a_page_goes_on_with_it(
    store: Store, conn: psycopg.Connection
) -> None:
    held = await held_page(store, conn)
    belt = await page(store, BELT_GROUP)
    await claim(store, conn, belt.id, OTHER_RUN)
    await page(store, FAN_GROUP)
    # The belt's run folds the fan's page into the belt's incident, and is then stopped.
    assert (await fold(store, belt.id, FAN, run=OTHER_RUN))["status"] == "folded"
    await store.release_claim(DISPATCHER, belt.id, "stopped")
    # The held incident folds the belt's page: the fan's goes with it.
    assert (await fold(store, held.id, BELT))["status"] == "folded"
    assert not (await item_of(store, belt.id)).is_open
    assert await notify(store, stage="incident", groupKey=FAN_GROUP) == "folded"
    assert shown(await item_of(store, held.id))[-1][2].startswith(f"Page {FAN} fired again")


async def test_a_fold_of_a_closed_page_its_own_page_or_another_kind_is_refused(
    store: Store, conn: psycopg.Connection
) -> None:
    held = await held_page(store, conn)
    # Its own page.
    with pytest.raises(ToolError, match="does not fold into itself"):
        await fold(store, held.id, KEY)
    with pytest.raises(ToolError, match="does not fold into itself"):
        await fold(store, held.id, REF)
    # A page whose item closed.
    resolved = await page(store, BELT_GROUP)
    assert await notify(store, "resolved", groupKey=BELT_GROUP) == "closed"
    with pytest.raises(ToolError, match="is closed"):
        await fold(store, held.id, BELT)
    assert not (await item_of(store, resolved.id)).is_open
    # A page whose item is an assess item: the setting was at its default.
    assessed = await page(store, FAN_GROUP, stage=None)
    with pytest.raises(ToolError, match="only an incident is folded"):
        await fold(store, held.id, FAN)
    assert (await item_of(store, assessed.id)).is_open
    # A page no item was written for.
    with pytest.raises(ToolError, match="no item was written"):
        await fold(store, held.id, OIL)
    # Not a page's key.
    with pytest.raises(ToolError):
        await fold(store, held.id, "finding:widget-press-hot")
    # A run that does not hold the incident, and a run of another stage.
    later = await page(store, OIL_GROUP)
    with pytest.raises(ToolError, match="is not held by"):
        await fold(store, held.id, OIL, run=OTHER_RUN)
    assessing = as_run(held.id, ASSESS_RUN, "assess")
    with pytest.raises(ToolError, match="fold_page is an incident run's tool"):
        await call_as(store, assessing, "fold_page", group_key_ref=OIL)
    assert (await item_of(store, later.id)).is_open
    assert (await item_of(store, held.id)).timeline == ()


# ---- an incident run's work item ----


async def test_an_incident_run_writes_an_urgent_work_item_for_the_issue_it_names(
    store: Store, conn: psycopg.Connection
) -> None:
    held = await held_page(store, conn)
    run = as_run(held.id, INCIDENT_RUN, "incident")
    with pytest.raises(ToolError, match="names the issue"):
        await call_as(store, run, "write_work_item", repo=REPO, files=FILES)

    written = await call_as(
        store,
        run,
        "write_work_item",
        repo=REPO,
        files=FILES,
        issue=TICKET,
        pull_requests=2,
    )
    assert written["status"] == "created"
    work = written["item"]
    assert (work["kind"], work["assignee"]) == ("work", "work")
    assert work["subject"] == f"issue {REPO}#101"
    assert work["urgent"] is True
    assert work["held_by"] is None
    assert work["created_by"] == f"run:{INCIDENT_RUN}"
    assert work["fields"]["issue"] == TICKET
    assert work["fields"]["pull_requests"] == 2
    assert "input_hash" not in work

    # While it is open, the same issue's write returns it.
    again = await call_as(store, run, "write_work_item", repo=REPO, files=FILES, issue=TICKET)
    assert (again["status"], again["item"]["id"]) == ("already open", work["id"])
    # One per issue in the run's life: a second, once the first is over, is refused.
    conn.execute(
        "UPDATE items SET closed_at = now(), resolution = 'superseded' WHERE id = %s",
        (work["id"],),
    )
    with pytest.raises(ToolError, match="items_insert_no_run_stage_item"):
        await call_as(store, run, "write_work_item", repo=REPO, files=FILES, issue=TICKET)
    # Another issue's is written.
    other_issue = TICKET | {"number": 102}
    other = await call_as(store, run, "write_work_item", repo=REPO, files=FILES, issue=other_issue)
    assert other["status"] == "created"


async def test_the_fix_forward_limit_neither_counts_nor_refuses_an_incident_run_s_work(
    store: Store, conn: psycopg.Connection
) -> None:
    # Three work items the issue's assess runs wrote, all over: the issue is at the limit.
    for number in (2, 3, 4):
        insert_stage_row(
            conn,
            f"bcdefgh{number}",
            created_by=f"run:20260101-assess-0{number}",
            closed_at="2026-01-01T08:00:00+00:00",
            resolution="superseded",
        )
    limit = "SELECT work_items, at_limit FROM fix_forward WHERE subject_ref = '101'"
    assert conn.execute(limit).fetchone() == (3, True)

    held = await held_page(store, conn)
    run = as_run(held.id, INCIDENT_RUN, "incident")
    written = await call_as(store, run, "write_work_item", repo=REPO, files=FILES, issue=TICKET)
    assert written["status"] == "created"
    assert conn.execute(limit).fetchone() == (3, True)
    # An assess run's work item on the issue is still refused.
    conn.execute(
        "UPDATE items SET closed_at = now(), resolution = 'superseded' WHERE id = %s",
        (written["item"]["id"],),
    )
    with pytest.raises(psycopg.Error, match="three work items"):
        insert_stage_row(conn, "bcdefgh5", created_by="run:20260101-assess-05")


# ---- an incident run's item that does not hold the page ----


async def test_an_incident_run_s_item_that_does_not_hold_the_page_is_keyed_by_it(
    store: Store, conn: psycopg.Connection
) -> None:
    held = await held_page(store, conn)
    run = as_run(held.id, INCIDENT_RUN, "incident")
    decision = await call_as(store, run, "create_item", item=DECISION, key=f"{KEY}:1", holds=False)
    assert decision["status"] == "created"
    assert decision["item"]["holds"] is False
    assert decision["item"]["urgent"] is True
    assert decision["item"]["key"] == f"{KEY}:1"
    assert decision["item"]["held_by"] == OPERATOR.identity
    session = await call_as(
        store,
        run,
        "create_item",
        item=SESSION_ITEM,
        key=f"{KEY}:2",
        holds=False,
    )
    assert session["item"]["holds"] is False
    # A step that names where its steps are written too (homelab#4866, migrations/0059).
    step = await call_as(store, run, "create_item", item=STEP, key=f"{KEY}:3", holds=False)
    assert (step["status"], step["item"]["holds"], step["item"]["urgent"]) == (
        "created",
        False,
        True,
    )
    assert step["item"]["steps"] == STEP["steps"]
    # Another page's key, a key that is not `<page>:<n>`, or the page's own.
    for key in (f"{BELT}:1", f"{KEY}:operator", f"{KEY}:0", KEY, "finding:widget-press-hot"):
        for item in (DECISION, STEP):
            with pytest.raises(ToolError, match="keyed"):
                await call_as(store, run, "create_item", item=item, key=key, holds=False)
    with pytest.raises(ToolError, match="a ticket or a key"):
        await call_as(store, run, "create_item", item=DECISION, holds=False)


async def test_the_same_item_from_an_assess_or_a_work_run_is_still_refused(
    store: Store, conn: psycopg.Connection
) -> None:
    # An assess run on a page, with the setting at its default.
    assessed = await page(store, BELT_GROUP, stage=None)
    await claim(store, conn, assessed.id)
    assessing = as_run(assessed.id, ASSESS_RUN, "assess")
    with pytest.raises(ToolError, match="holds=false is for an item on an issue"):
        await call_as(
            store,
            assessing,
            "create_item",
            item=DECISION,
            key=f"{BELT}:1",
            holds=False,
        )
    # Nor does an assess run name the issue of its work item: it is the one it assesses.
    with pytest.raises(ToolError, match="for the issue it assesses"):
        await call_as(store, assessing, "write_work_item", repo=REPO, files=FILES, issue=TICKET)
    # A work run, on the work item an incident run wrote.
    held = await held_page(store, conn)
    incident = as_run(held.id, INCIDENT_RUN, "incident")
    written = await call_as(
        store,
        incident,
        "write_work_item",
        repo=REPO,
        files=FILES,
        issue=TICKET,
    )
    work_id = written["item"]["id"]
    await claim(store, conn, work_id, WORK_RUN)
    working = as_run(work_id, WORK_RUN, "work")
    with pytest.raises(ToolError, match="holds=false is for an item on an issue"):
        await call_as(store, working, "create_item", item=DECISION, key=f"{KEY}:1", holds=False)
    assert await store.list_open(OPERATOR, assignee="operator") == []


# ---- in the database ----


def holds_false_row(**overrides: Any) -> dict[str, Any]:
    """An incident run's decision that does not hold the page, as a row."""
    return {
        "id": "bcdefghj",
        "subject_repo": None,
        "subject_type": "finding",
        "subject_ref": f"{KEY}:1",
        "key": f"{KEY}:1",
        "kind": "decision",
        "holds": False,
        "created_by": HOLDER.identity,
        "created_run": INCIDENT_RUN,
    } | overrides


async def test_only_the_run_holding_the_page_writes_an_item_that_does_not_hold_it(
    store: Store, conn: psycopg.Connection, app_url: str
) -> None:
    await held_page(store, conn)
    other = Caller(Tier.AGENT, f"run:{OTHER_RUN}")
    for caller in (SESSION, other):
        mine = {"created_by": caller.identity, "created_run": caller.identity.partition(":")[2]}
        with (
            pytest.raises(errors.InsufficientPrivilege, match=HOLDS_FALSE_POLICY),
            as_tier(app_url, caller) as tier,
        ):
            insert_row(tier, **holds_false_row(**mine))
    # The holding run, under another page's key.
    with (
        pytest.raises(errors.InsufficientPrivilege, match=HOLDS_FALSE_POLICY),
        as_tier(app_url, HOLDER) as tier,
    ):
        insert_row(tier, **holds_false_row(key=f"{BELT}:1", subject_ref=f"{BELT}:1"))
    # The check holds the key's shape, whoever writes it.
    for bad in (f"{KEY}:x", f"{KEY}:0"):
        with (
            pytest.raises(errors.CheckViolation, match=HOLDS_FALSE_CHECK),
            as_tier(app_url, HOLDER) as tier,
        ):
            insert_row(tier, **holds_false_row(key=bad, subject_ref=bad))
    # And a step by hand holds no command (migrations/0059_run_step_items.sql).
    command = {"command": "make widgets", "machine": "workstation"}
    for fields in (command, command | {"steps": STEP["steps"]}, {"machine": "workstation"}):
        with (
            pytest.raises(errors.CheckViolation, match=HOLDS_FALSE_CHECK),
            as_tier(app_url, HOLDER) as tier,
        ):
            insert_row(tier, **holds_false_row(kind="manual", fields=Jsonb(fields)))
    with as_tier(app_url, HOLDER) as tier:
        insert_row(tier, **holds_false_row())
        second = {"id": "bcdefghk", "key": f"{KEY}:2", "subject_ref": f"{KEY}:2"}
        insert_row(tier, **holds_false_row(kind="manual", fields=Jsonb(STEP), **second))
    for item_id in ("bcdefghj", "bcdefghk"):
        assert (await item_of(store, item_id)).holds is False


async def test_no_tier_writes_a_fold_past_the_functions(
    store: Store, conn: psycopg.Connection, app_url: str
) -> None:
    held = await held_page(store, conn)
    await page(store, BELT_GROUP)
    for caller in (OPERATOR, SESSION, HOLDER, RECONCILER, ALERTMANAGER):
        with pytest.raises(errors.InsufficientPrivilege), as_tier(app_url, caller) as tier:
            tier.execute(
                "INSERT INTO alert_folds (key, into_id, folded_by) VALUES (%s, %s, %s)",
                (BELT, held.id, HOLDER.identity),
            )
    # fold_page is the agent tier's, and only the holding run's.
    for caller in (OPERATOR, SESSION, RECONCILER, ALERTMANAGER):
        with pytest.raises(errors.InsufficientPrivilege), as_tier(app_url, caller) as tier:
            tier.execute("SELECT fold_page(%s, %s)", (held.id, BELT))
    # alert_fold_firing is the hook's.
    for caller in (OPERATOR, SESSION, HOLDER, RECONCILER):
        with pytest.raises(errors.InsufficientPrivilege), as_tier(app_url, caller) as tier:
            tier.execute("SELECT alert_fold_firing(%s)", (BELT,))
    with as_tier(app_url, HOLDER) as tier:
        folded = tier.execute("SELECT action FROM fold_page(%s, %s)", (held.id, BELT))
        assert folded.fetchone() == ("folded",)
    with as_tier(app_url, ALERTMANAGER) as tier:
        assert tier.execute("SELECT alert_fold_firing(%s)", (BELT,)).fetchone() == (held.id,)
    with as_tier(app_url, RECONCILER) as tier:
        assert tier.execute("SELECT key, into_id FROM alert_folds").fetchall() == [(BELT, held.id)]


def test_the_fold_functions_run_as_the_owner(migrated: None, owner_url: str) -> None:
    with psycopg.connect(owner_url) as owner:
        rows = owner.execute(
            "SELECT proname, prosecdef, proconfig, pg_get_userbyid(proowner), proacl::text "
            "FROM pg_proc WHERE proname IN ('fold_page', 'alert_fold_firing') ORDER BY proname"
        ).fetchall()
        forced = owner.execute(
            "SELECT relrowsecurity, relforcerowsecurity, pg_get_userbyid(relowner) "
            "FROM pg_class WHERE relname = 'alert_folds'"
        ).fetchone()
    assert [row[0] for row in rows] == ["alert_fold_firing", "fold_page"]
    grantee = {"alert_fold_firing": "board_process", "fold_page": "board_agent"}
    for name, definer, config, function_owner, acl in rows:
        assert definer is True, name
        assert config == ["search_path=pg_catalog, pg_temp"], name
        assert function_owner == "board_owner", name
        assert "{=X" not in acl and ",=X" not in acl, name  # nothing for PUBLIC
        for role in ("board_operator", "board_agent", "board_process"):
            assert (f"{role}=X" in acl) is (role == grantee[name]), name
    assert forced == (True, True, "board_owner")
