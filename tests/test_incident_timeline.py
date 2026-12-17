"""An incident's timeline (homelab#4003, migrations/0029_incident_timeline.sql): the run that
holds the page adds notes, actions and severities, the board adds the close and the resolve,
and nothing changes or removes an entry.

Every alert, run and text here is invented.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, LiteralString

import psycopg
import pytest
from fastmcp.exceptions import ToolError
from helpers import OPERATOR, RECONCILER, SESSION, as_tier, insert_stage_row
from psycopg import errors
from psycopg.types.json import Jsonb
from test_hook import (
    ALERTMANAGER,
    INCIDENT_CLOSE,
    INCIDENT_RUN,
    alert_items,
    as_run,
    call_as,
    claim,
    my_item,
    notify,
)

from factory_board.auth import Identity
from factory_board.store import Caller, Item, Store, Tier

HOLDER = Caller(Tier.AGENT, f"run:{INCIDENT_RUN}")
OTHER_RUN = "20260101-incident-02"
AS_OPERATOR = Identity(OPERATOR, operator_typed=True)
AS_RECONCILER = Identity(RECONCILER, operator_typed=False)
ENTRIES = [
    ("note", "The widget press runs hot since the fan stopped."),
    ("action", "Restarted the widget press's fan."),
    ("severity", "P2: one press is slow, nothing is lost."),
]
ADD = "SELECT add_timeline_entry(%s, %s, %s)"
# One entry, as a tier would try to write it past the function.
EXTRA = Jsonb([{"at": "2026-01-01T08:00:00+00:00", "by": "x", "kind": "note", "text": "x"}])
# Changes that remove or rewrite an entry, which not even the owner makes.
OWNER_CHANGES: tuple[LiteralString, ...] = (
    "UPDATE items SET timeline = '[]'::jsonb WHERE id = %(id)s",
    "UPDATE items SET timeline = jsonb_set(timeline, '{0,text}', '\"changed\"') "
    "WHERE id = %(id)s",
    "UPDATE items SET timeline = (timeline - 0) || %(extra)s WHERE id = %(id)s",
)


async def held_page(store: Store, conn: psycopg.Connection) -> Item:
    """An incident item the hook wrote, claimed by INCIDENT_RUN."""
    assert await notify(store, stage="incident") == "written"
    [item] = await alert_items(store, "incident")
    await claim(store, conn, item.id, INCIDENT_RUN)
    return item


async def add(store: Store, item_id: str, kind: str, text: str, run: str = INCIDENT_RUN) -> Any:
    identity = as_run(item_id, run, "incident")
    return await call_as(store, identity, "add_timeline_entry", kind=kind, text=text)


async def timeline_of(store: Store, item_id: str) -> list[dict[str, Any]]:
    return list((await store.get_item(RECONCILER, item_id)).timeline)


def shown(entries: list[dict[str, Any]]) -> list[tuple[str, str, str]]:
    """The entries without their times: writer, kind, text."""
    return [(entry["by"], entry["kind"], entry["text"]) for entry in entries]


# ---- a run's entries ----


async def test_a_run_s_entries_are_appended_in_order_and_every_read_shows_them(
    store: Store, conn: psycopg.Connection
) -> None:
    item = await held_page(store, conn)
    assert (await my_item(store, item.id, INCIDENT_RUN, "incident"))["timeline"] == []

    for count, (kind, text) in enumerate(ENTRIES, start=1):
        added = await add(store, item.id, kind, text)
        assert added["status"] == "added"
        assert len(added["timeline"]) == count

    expected = [(f"run:{INCIDENT_RUN}", kind, text) for kind, text in ENTRIES]
    mine = (await my_item(store, item.id, INCIDENT_RUN, "incident"))["timeline"]
    assert shown(mine) == expected
    assert all(set(entry) == {"at", "by", "kind", "text"} for entry in mine)
    times = [datetime.fromisoformat(entry["at"]) for entry in mine]
    assert times == sorted(times)
    assert len(set(times)) == len(times)

    got = await call_as(store, AS_OPERATOR, "get_item", item_id=item.id)
    assert got["timeline"] == mine
    listed = (await call_as(store, AS_RECONCILER, "list_pipeline_items"))["items"]
    [entry] = [one for one in listed if one["id"] == item.id]
    assert entry["timeline"] == mine
    assert await timeline_of(store, item.id) == mine


async def test_an_item_of_another_kind_shows_no_timeline(store: Store) -> None:
    assert await notify(store) == "written"
    [item] = await alert_items(store)
    got = await call_as(store, AS_OPERATOR, "get_item", item_id=item.id)
    assert "timeline" not in got
    assert item.timeline == ()


async def test_only_the_run_holding_the_incident_adds_and_only_its_own_kinds(
    store: Store, conn: psycopg.Connection
) -> None:
    item = await held_page(store, conn)
    await add(store, item.id, "note", "First look.")
    # The fold and close entries are the board's.
    for kind in ("fold", "close"):
        with pytest.raises(ToolError, match="entries are the board's"):
            await add(store, item.id, kind, "Not the run's to write.")
    # A run that does not hold the item.
    with pytest.raises(ToolError, match="is not held by"):
        await add(store, item.id, "note", "Not my page.", run=OTHER_RUN)
    # A run of another stage.
    assess = as_run(item.id, "20260101-assess-01", "assess")
    with pytest.raises(ToolError, match="an incident run's tool"):
        await call_as(store, assess, "add_timeline_entry", kind="note", text="Not my stage.")
    # Not one line, too long, or empty.
    for text in ("two\nlines", "x" * 501, ""):
        with pytest.raises(ToolError):
            await add(store, item.id, "note", text)
    assert shown(await timeline_of(store, item.id)) == [
        (f"run:{INCIDENT_RUN}", "note", "First look.")
    ]


# ---- the board's entries ----


async def test_the_resolve_while_held_and_the_run_s_close_are_written_by_the_board(
    store: Store, conn: psycopg.Connection
) -> None:
    item = await held_page(store, conn)
    await add(store, item.id, "action", "Restarted the widget press's fan.")
    assert await notify(store, "resolved", stage="incident") == "held"
    # A second resolve writes nothing more.
    assert await notify(store, "resolved", stage="incident") == "held"
    run = as_run(item.id, INCIDENT_RUN, "incident")
    closed = await call_as(store, run, "close_my_item", result=INCIDENT_CLOSE)
    assert closed["status"] == "closed"
    resolved = "The alert group resolved while a run held the page."
    assert shown(await timeline_of(store, item.id)) == [
        (f"run:{INCIDENT_RUN}", "action", "Restarted the widget press's fan."),
        ("process:alertmanager", "note", resolved),
        (f"run:{INCIDENT_RUN}", "close", f"resolved, P2: {INCIDENT_CLOSE['summary']}"),
    ]
    # A closed item takes no entry.
    with pytest.raises(ToolError):
        await add(store, item.id, "note", "Too late.")


async def test_a_resolve_that_closes_the_item_writes_its_close_entry(store: Store) -> None:
    assert await notify(store, stage="incident") == "written"
    [item] = await alert_items(store, "incident")
    assert await notify(store, "resolved", stage="incident") == "closed"
    assert shown(await timeline_of(store, item.id)) == [
        ("process:alertmanager", "close", "superseded: alert-resolved")
    ]


async def test_any_close_writes_a_close_entry_cut_to_one_line(
    store: Store, conn: psycopg.Connection
) -> None:
    """The board writes the close entry however the item closes, and never fails the close."""
    item = await held_page(store, conn)
    conn.execute(
        "UPDATE items SET closed_at = now(), resolution = 'done', result = %s WHERE id = %s",
        (Jsonb({"outcome": "none", "summary": "a\nb" + "c" * 600}), item.id),
    )
    [entry] = await timeline_of(store, item.id)
    assert (entry["by"], entry["kind"]) == ("process:board", "close")
    assert entry["text"].startswith("none: a b")
    assert len(entry["text"]) == 500


# ---- in the database ----


async def test_no_tier_writes_the_column_and_no_role_changes_an_entry(
    store: Store, conn: psycopg.Connection, app_url: str, owner_url: str
) -> None:
    item = await held_page(store, conn)
    await add(store, item.id, "note", "First look.")
    before = await timeline_of(store, item.id)
    for caller in (OPERATOR, SESSION, HOLDER, RECONCILER, ALERTMANAGER):
        with pytest.raises(errors.InsufficientPrivilege), as_tier(app_url, caller) as tier:
            tier.execute(
                "UPDATE items SET timeline = timeline || %s WHERE id = %s", (EXTRA, item.id)
            )
        with pytest.raises(errors.InsufficientPrivilege), as_tier(app_url, caller) as tier:
            tier.execute("UPDATE items SET timeline = '[]' WHERE id = %s", (item.id,))
    for change in OWNER_CHANGES:
        with (
            pytest.raises(errors.InsufficientPrivilege, match="append-only"),
            psycopg.connect(owner_url) as owner,
        ):
            owner.execute(change, {"id": item.id, "extra": EXTRA})
    assert await timeline_of(store, item.id) == before


async def test_the_function_is_the_holding_run_s_only(
    store: Store, conn: psycopg.Connection, app_url: str
) -> None:
    item = await held_page(store, conn)
    # No grant for the operator's or the process tier.
    for caller in (OPERATOR, RECONCILER, ALERTMANAGER):
        with pytest.raises(errors.InsufficientPrivilege), as_tier(app_url, caller) as tier:
            tier.execute(ADD, (item.id, "note", "x"))
    # An agent that is not the holding run.
    for caller in (SESSION, Caller(Tier.AGENT, f"run:{OTHER_RUN}")):
        with pytest.raises(errors.InsufficientPrivilege), as_tier(app_url, caller) as tier:
            tier.execute(ADD, (item.id, "note", "x"))
    # The holder, with the board's kinds, or text that is not one line.
    for kind, text in (("fold", "x"), ("close", "x"), ("note", "a\nb"), ("note", "")):
        with pytest.raises(errors.CheckViolation), as_tier(app_url, HOLDER) as tier:
            tier.execute(ADD, (item.id, kind, text))
    with as_tier(app_url, HOLDER) as tier:
        assert tier.execute(ADD, (item.id, "note", "x")).fetchone() == (1,)
        assert tier.execute(ADD, (item.id, "action", "y")).fetchone() == (2,)
    assert shown(await timeline_of(store, item.id)) == [
        (HOLDER.identity, "note", "x"),
        (HOLDER.identity, "action", "y"),
    ]


def test_only_an_incident_item_has_a_timeline(migrated: None, owner_url: str) -> None:
    with (
        pytest.raises(errors.CheckViolation, match="items_timeline_list"),
        psycopg.connect(owner_url) as owner,
    ):
        insert_stage_row(owner, "bcdefghj", timeline=Jsonb([{"kind": "note"}]))


def test_the_functions_run_as_the_owner(migrated: None, owner_url: str) -> None:
    with psycopg.connect(owner_url) as owner:
        rows = owner.execute(
            "SELECT proname, prosecdef, proconfig, pg_get_userbyid(proowner), proacl::text "
            "FROM pg_proc WHERE proname IN "
            "('add_timeline_entry', 'items_incident_timeline_close', 'board_timeline_entry') "
            "ORDER BY proname"
        ).fetchall()
    assert [row[0] for row in rows] == [
        "add_timeline_entry",
        "board_timeline_entry",
        "items_incident_timeline_close",
    ]
    for name, definer, config, function_owner, acl in rows:
        assert config == ["search_path=pg_catalog, pg_temp"], name
        assert function_owner == "board_owner", name
        assert definer is (name != "board_timeline_entry"), name
        assert "{=X" not in acl and ",=X" not in acl, name  # nothing for PUBLIC
        assert "board_operator" not in acl and "board_process" not in acl, name
        assert ("board_agent=X" in acl) is (name == "add_timeline_entry"), name
