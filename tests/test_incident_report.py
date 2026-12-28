"""The report of a serious incident (homelab#4664, migrations/0052_incident_report.sql): a run's
close at P0 or P1, or with data at risk, writes the operator one urgent item that says what was
done and what is left. Its post in the page's room is in test_incident_rooms.py.

Every alert, run, repo and text here is invented.
"""

from __future__ import annotations

from typing import Any

import psycopg
import pytest
from fastmcp.exceptions import ToolError
from helpers import DISPATCHER, OPERATOR, REPO
from test_hook import INCIDENT_CLOSE, INCIDENT_RUN, KEY, as_run, call_as, claim, notify
from test_incident_fold import (
    BELT,
    BELT_GROUP,
    DECISION,
    FILES,
    OTHER_RUN,
    SESSION_ITEM,
    TICKET,
    fold,
    held_page,
    page,
)

from factory_board.kinds import Session, parse_operator_item
from factory_board.store import Item, Pool, Resolution, Store


async def close(store: Store, item: Item, **result: Any) -> None:
    """The run that holds the incident closes it."""
    run = as_run(item.id, INCIDENT_RUN, "incident")
    await call_as(store, run, "close_my_item", result=INCIDENT_CLOSE | result)


async def for_the_operator(store: Store) -> list[Item]:
    """Every open item of the operator's, whoever wrote it."""
    return await store.list_open(OPERATOR, assignee="operator", include_deferred=True)


def session_of(item: Item) -> Session:
    parsed = parse_operator_item(item.fields)
    assert isinstance(parsed, Session)
    return parsed


# ---- which closes are reported ----


@pytest.mark.parametrize("outcome", ["resolved", "handed-off", "none"])
@pytest.mark.parametrize("severity", ["P0", "P1"])
async def test_a_close_at_p0_or_p1_writes_one_urgent_item_that_holds_no_page(
    store: Store, conn: psycopg.Connection, severity: str, outcome: str
) -> None:
    held = await held_page(store, conn)
    await close(store, held, severity=severity, outcome=outcome)

    [item] = await for_the_operator(store)
    assert (item.kind, item.urgent, item.holds) == ("session", True, False)
    assert item.key == f"{KEY}:report:{held.id}"
    assert (item.claimed_by, item.created_by) == (OPERATOR.identity, "process:board")
    parsed = session_of(item)
    assert parsed.ticket is None
    assert parsed.summary == (
        f"Incident report: {severity}, closed as {outcome}. {INCIDENT_CLOSE['summary']}"
    )


@pytest.mark.parametrize("severity", ["P2", "P3"])
async def test_a_lesser_close_is_reported_only_with_data_at_risk(
    store: Store, conn: psycopg.Connection, severity: str
) -> None:
    await close(store, await held_page(store, conn), severity=severity)
    assert await for_the_operator(store) == []

    # Another group pages, and this time data is at risk.
    held = await page(store, BELT_GROUP)
    await claim(store, conn, held.id, OTHER_RUN)
    run = as_run(held.id, OTHER_RUN, "incident")
    result = INCIDENT_CLOSE | {"severity": severity, "data_at_risk": True}
    await call_as(store, run, "close_my_item", result=result)
    [item] = await for_the_operator(store)
    assert item.key == f"{BELT}:report:{held.id}"
    assert session_of(item).summary.startswith(
        f"Incident report: {severity}, data at risk, closed as resolved. "
    )


async def test_a_folded_page_or_one_that_resolved_before_any_run_is_not_reported(
    store: Store, conn: psycopg.Connection
) -> None:
    held = await held_page(store, conn)
    folded = await page(store, BELT_GROUP)
    await fold(store, held.id, BELT)
    assert not (await store.get_item(OPERATOR, folded.id)).is_open
    await store.release_claim(DISPATCHER, held.id, "stopped")
    assert await notify(store, "resolved", stage="incident") == "closed"
    assert not (await store.get_item(OPERATOR, held.id)).is_open
    assert await for_the_operator(store) == []


async def test_a_released_or_an_expired_claim_is_not_reported(
    store: Store, conn: psycopg.Connection
) -> None:
    held = await held_page(store, conn)
    await store.release_claim(DISPATCHER, held.id, "stopped")
    assert await for_the_operator(store) == []
    await claim(store, conn, held.id, OTHER_RUN)
    conn.execute(
        "UPDATE items SET claim_expires = now() - interval '1 minute' WHERE id = %s", (held.id,)
    )
    await store.expire_claims(DISPATCHER, OPERATOR.identity)
    after = await store.get_item(OPERATOR, held.id)
    assert (after.is_open, after.claimed_by) == (True, None)
    assert await for_the_operator(store) == []


async def test_a_close_that_is_no_run_s_is_not_reported(
    store: Store, conn: psycopg.Connection
) -> None:
    held = await held_page(store, conn)
    await store.close_item(OPERATOR, held.id, Resolution.REJECTED, {"severity": "P0"})
    assert await for_the_operator(store) == []


# ---- what the report says ----


async def test_the_prompt_names_the_incident_and_the_items_the_run_wrote(
    store: Store, conn: psycopg.Connection
) -> None:
    held = await held_page(store, conn)
    run = as_run(held.id, INCIDENT_RUN, "incident")
    decision = await call_as(store, run, "create_item", item=DECISION, key=f"{KEY}:1", holds=False)
    work = await call_as(store, run, "write_work_item", issue=TICKET, repo=REPO, files=FILES)
    await close(store, held, severity="P1", outcome="handed-off", data_at_risk=True)

    [item] = [one for one in await for_the_operator(store) if one.kind == "session"]
    assert session_of(item).prompt == (
        f"Go through an incident's report with me: item {held.id}, P1, data at risk, closed as "
        "handed-off. It is information and needs no answer. Read the item with get_item: its "
        "timeline says what was done. What is left is in the items the run wrote: "
        f"item {decision['item']['id']} (decision), item {work['item']['id']} (work)."
    )


async def test_a_run_that_wrote_no_item_leaves_none(store: Store, conn: psycopg.Connection) -> None:
    await close(store, await held_page(store, conn), severity="P0")
    [item] = await for_the_operator(store)
    assert session_of(item).prompt.endswith("The run wrote no items.")


async def test_a_long_summary_is_cut_to_what_an_item_holds(
    store: Store, conn: psycopg.Connection
) -> None:
    said = "word " * 99 + "word"
    await close(store, await held_page(store, conn), severity="P0", summary=said)
    [item] = await for_the_operator(store)
    # Read back through the kind's own model, which refuses a longer one.
    summary = session_of(item).summary
    assert len(summary) == 500
    assert summary.startswith("Incident report: P0, closed as resolved. word word")
    assert summary.endswith("...")


# ---- the item ----


async def test_the_operator_closes_it_and_the_page_goes_on_as_before(
    store: Store, conn: psycopg.Connection
) -> None:
    await close(store, await held_page(store, conn), severity="P1")
    [item] = await for_the_operator(store)
    # The report does not stand in for the page: its next firing writes an item of its own.
    assert await notify(store, stage="incident") == "written"
    await store.close_item(OPERATOR, item.id, Resolution.DONE)
    assert await for_the_operator(store) == []


async def test_a_board_that_knows_no_operator_holds_the_report_itself(
    pool: Pool, conn: psycopg.Connection
) -> None:
    store = Store(pool)
    await close(store, await held_page(store, conn), severity="P1")
    [item] = await for_the_operator(store)
    assert item.claimed_by == "process:board"


async def test_a_run_can_t_take_the_report_s_key(store: Store, conn: psycopg.Connection) -> None:
    held = await held_page(store, conn)
    run = as_run(held.id, INCIDENT_RUN, "incident")
    key = f"{KEY}:report:{held.id}"
    with pytest.raises(ToolError, match="keyed"):
        await call_as(store, run, "create_item", item=SESSION_ITEM, key=key, holds=False)
    with pytest.raises(ToolError, match="items_report_key_is_the_board_s"):
        await call_as(store, run, "create_item", item=SESSION_ITEM, key=key)
    # So nothing is in the way of the report, or of the close.
    await close(store, held, severity="P1")
    [item] = await for_the_operator(store)
    assert (item.key, item.created_by) == (key, "process:board")


def test_the_report_s_functions_are_nobody_s_to_call(migrated: None, owner_url: str) -> None:
    with psycopg.connect(owner_url) as owner:
        rows = owner.execute(
            "SELECT proname, prosecdef, proconfig, pg_get_userbyid(proowner), proacl::text "
            "FROM pg_proc WHERE pronamespace = 'public'::regnamespace AND proname IN "
            "('board_cut', 'items_write_incident_report', 'matrix_queue_report') ORDER BY proname"
        ).fetchall()
    path = "search_path=pg_catalog, pg_temp"
    mine = "{board_owner=X/board_owner}"
    assert rows == [
        ("board_cut", False, [path], "board_owner", mine),
        ("items_write_incident_report", True, [path], "board_owner", mine),
        ("matrix_queue_report", False, [path, "lock_timeout=2s"], "board_owner", mine),
    ]
