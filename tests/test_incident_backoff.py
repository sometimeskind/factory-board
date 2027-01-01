"""An urgent incident item whose runs fail twice in a row (homelab#4568,
migrations/0047_incident_retry_backoff.sql): it is tried again after a back-off, and the
operator gets one decision that does not hold it.

Every alert, run and text here is invented. Time is moved by the owner; nothing here sleeps.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import psycopg
import pytest
from helpers import DISPATCHER, OPERATOR, as_tier, insert_row, insert_stage_row
from psycopg.types.json import Jsonb
from test_claims_sql import (
    claim,
    claims_of,
    close_as,
    decision_of,
    disbelieved,
    expire,
    lapse,
    queue,
    refused,
    release,
    run_out,
    state,
)
from test_hook import (
    ALERTMANAGER,
    INCIDENT_CLOSE,
    INCIDENT_FIELDS,
    INCIDENT_RUN,
    KEY,
    ON_ALERT,
    alert_items,
    as_run,
    call_as,
    notify,
)
from test_hook import claim as claim_page

from factory_board.kinds import Decision, parse_operator_item
from factory_board.store import Resolution, Store

ITEM = "aaaaaaaa"
OWN = "bbbbbbbb"
TOP_KEY = f"{KEY}:999999"
RESOLVE = "SELECT action FROM alert_resolved(%s)"


@pytest.fixture
def owner(migrated: None, owner_url: str) -> Iterator[psycopg.Connection]:
    with psycopg.connect(owner_url, autocommit=True) as connection:
        yield connection


@pytest.fixture
def page(owner: psycopg.Connection) -> str:
    """An open urgent `incident` item that nobody holds."""
    insert_stage_row(
        owner, ITEM, assignee="incident", urgent=True, fields=Jsonb(INCIDENT_FIELDS), **ON_ALERT
    )
    return ITEM


def run_id(number: int) -> str:
    return f"20260101-incident-{number:02}"


def backoff(owner: psycopg.Connection, run: str) -> timedelta | None:
    """How long after the run's end the page is out of the queue; both are written at once."""
    row = owner.execute(
        "SELECT i.not_before - c.ended_at FROM claims AS c JOIN items AS i ON i.id = c.item_id "
        "WHERE c.run = %s",
        (run,),
    ).fetchone()
    assert row is not None
    return row[0]


def wait_out(owner: psycopg.Connection, item_id: str) -> None:
    """Move time: the item's back-off ended a second ago."""
    owner.execute(
        "UPDATE items SET not_before = now() - interval '1 second' WHERE id = %s", (item_id,)
    )


def decisions(owner: psycopg.Connection) -> list[tuple[Any, ...]]:
    """(id, open) of every decision, oldest first."""
    return owner.execute(
        "SELECT id, closed_at IS NULL FROM items WHERE kind = 'decision' ORDER BY created_at, id"
    ).fetchall()


def closing_of(owner: psycopg.Connection, item: str) -> tuple[Any, ...]:
    """(resolution, result) of an item."""
    row = owner.execute("SELECT resolution, result FROM items WHERE id = %s", (item,)).fetchone()
    assert row is not None
    return row


def fail_twice(owner: psycopg.Connection, app_url: str, item_id: str) -> str:
    """Two runs that ran out of time; the decision they wrote."""
    assert run_out(owner, app_url, item_id, run_id(1)) is None
    decision = run_out(owner, app_url, item_id, run_id(2))
    assert decision is not None
    return decision


# ---- The back-off ----


@pytest.mark.parametrize("how", ["expired", "refused", "usage"])
def test_an_urgent_page_that_failed_twice_comes_back_after_the_back_off(
    app_url: str, owner: psycopg.Connection, page: str, how: str
) -> None:
    def fail(run: str) -> None:
        if how == "expired":
            run_out(owner, app_url, page, run)
        elif how == "refused":
            refused(app_url, page, run)
        else:
            disbelieved(app_url, page, run)

    # The first failed run changes nothing: the page is in the queue at once.
    fail(run_id(1))
    assert queue(app_url) == [page]
    assert decisions(owner) == []

    fail(run_id(2))
    assert backoff(owner, run_id(2)) == timedelta(minutes=10)
    assert queue(app_url) == []
    with pytest.raises(psycopg.Error) as early:
        claim(app_url, page, run_id(3))
    assert early.value.sqlstate == "BRD03"
    # It waits on time alone: nothing holds it.
    assert owner.execute("SELECT count(*) FROM item_after").fetchone() == (0,)
    decision = decision_of(owner, page)
    holds = owner.execute("SELECT holds FROM items WHERE id = %s", (decision,)).fetchone()
    assert holds == (False,)

    # The decision is still open, and the page is claimed all the same.
    wait_out(owner, page)
    assert queue(app_url) == [page]
    assert claim(app_url, page, run_id(3)) == "claimed"


def test_the_back_off_doubles_from_10_minutes_to_2_hours_and_the_tries_go_on(
    app_url: str, owner: psycopg.Connection, page: str
) -> None:
    decision = fail_twice(owner, app_url, page)
    minutes = [backoff(owner, run_id(2))]
    for number in range(3, 10):
        wait_out(owner, page)
        assert queue(app_url) == [page]
        # The failed runs alternate between an expiry and a refused result.
        if number % 2:
            assert run_out(owner, app_url, page, run_id(number)) is None
        else:
            refused(app_url, page, run_id(number))
        minutes.append(backoff(owner, run_id(number)))
    assert minutes == [timedelta(minutes=m) for m in (10, 20, 40, 80, 120, 120, 120, 120)]
    # One decision through all of them, and every failed run names it.
    assert decisions(owner) == [(decision, True)]
    assert [row[3] for row in claims_of(owner, page)] == [decision] * 9


def test_a_release_that_is_no_failed_run_neither_waits_nor_counts(
    app_url: str, owner: psycopg.Connection, page: str
) -> None:
    decision = fail_twice(owner, app_url, page)
    wait_out(owner, page)
    assert claim(app_url, page, run_id(3)) == "claimed"
    release(app_url, page, "infra-window")
    assert queue(app_url) == [page]
    assert run_out(owner, app_url, page, run_id(4)) is None
    assert backoff(owner, run_id(4)) == timedelta(minutes=20)
    assert [row[3] for row in claims_of(owner, page)] == [decision, decision, None, decision]


# ---- The decision ----


def test_the_decision_tells_the_operator_and_does_not_hold_the_page(
    app_url: str, owner: psycopg.Connection, page: str
) -> None:
    decision = fail_twice(owner, app_url, page)
    row = owner.execute(
        "SELECT assignee, claimed_by, created_by, urgent, holds, subject_repo, subject_type, "
        "subject_ref, key, not_before, closed_at, fields FROM items WHERE id = %s",
        (decision,),
    ).fetchone()
    assert row is not None
    assert row[:11] == (
        "operator",
        OPERATOR.identity,
        DISPATCHER.identity,
        True,
        False,
        None,
        "finding",
        TOP_KEY,
        TOP_KEY,
        None,
        None,
    )
    parsed = parse_operator_item(row[11])
    assert isinstance(parsed, Decision)
    assert parsed.ticket is None
    assert len(parsed.options) == 2
    assert parsed.options[0].startswith("Try again")
    assert parsed.options[1] == "Stop: close the item as superseded"
    assert f"The incident item {page} failed twice in a row (" in parsed.summary
    assert "goes on being retried" in parsed.summary
    for run in (run_id(1), run_id(2)):
        assert f"run {run} ran out of time" in parsed.summary


def test_an_incident_run_s_own_items_and_the_board_s_decision_keep_their_keys(
    app_url: str, owner: psycopg.Connection, page: str
) -> None:
    """A key that is taken is passed over, and an answer to a run's own item stops nothing."""
    own = {
        "kind": "decision",
        "holds": False,
        "subject_repo": None,
        "subject_type": "finding",
        "subject_ref": TOP_KEY,
        "key": TOP_KEY,
    }
    insert_row(owner, id=OWN, **own)
    decision = fail_twice(owner, app_url, page)
    keyed = owner.execute("SELECT key FROM items WHERE id = %s", (decision,)).fetchone()
    assert keyed == (f"{KEY}:999998",)
    close_as(app_url, OWN, "rejected", None)
    assert state(owner, page)[4] is True
    assert decisions(owner).count((decision, True)) == 1


# ---- What an answer does ----


@pytest.mark.parametrize("note", [{}, {"note": "the vent is open"}], ids=["alone", "with-a-note"])
def test_try_again_ends_the_back_off_and_starts_the_count_over(
    app_url: str, owner: psycopg.Connection, page: str, note: dict[str, str]
) -> None:
    decision = fail_twice(owner, app_url, page)
    assert queue(app_url) == []
    close_as(app_url, decision, "answered", {"option": 1, "answer": "Try again now"} | note)
    assert queue(app_url) == [page]
    # Two more runs, then a second decision and the first back-off again.
    assert run_out(owner, app_url, page, run_id(3)) is None
    assert queue(app_url) == [page]
    second = run_out(owner, app_url, page, run_id(4))
    assert second is not None and second != decision
    assert backoff(owner, run_id(4)) == timedelta(minutes=10)
    assert sorted(decisions(owner)) == sorted([(decision, False), (second, True)])


@pytest.mark.parametrize("held", [False, True], ids=["waiting", "held-by-a-run"])
@pytest.mark.parametrize(
    ("resolution", "result"),
    [
        ("answered", {"option": 2, "answer": "Stop: close the item as superseded"}),
        ("answered", {"answer": "sell the press"}),
        ("rejected", {"reason": "not this one"}),
        ("replied", None),
    ],
    ids=["option-2", "own-text", "reject", "reply"],
)
def test_any_other_answer_stops_the_page(
    app_url: str,
    owner: psycopg.Connection,
    page: str,
    held: bool,
    resolution: str,
    result: dict[str, Any] | None,
) -> None:
    decision = fail_twice(owner, app_url, page)
    if held:
        wait_out(owner, page)
        assert claim(app_url, page, run_id(3)) == "claimed"
    close_as(app_url, decision, resolution, result)
    after = {"cause": "after", "item": decision, "resolution": resolution}
    assert closing_of(owner, page) == ("superseded", after)
    # The operator's answer stays on the decision, and a run's claim ended with the item.
    assert closing_of(owner, decision) == (resolution, result)
    assert queue(app_url) == []
    assert owner.execute("SELECT count(*) FROM claims WHERE ended_at IS NULL").fetchone() == (0,)


# ---- The item's close ----


def test_the_resolve_of_the_alert_closes_the_page_and_its_decision(
    app_url: str, owner: psycopg.Connection, page: str
) -> None:
    decision = fail_twice(owner, app_url, page)
    with as_tier(app_url, ALERTMANAGER) as tier:
        assert tier.execute(RESOLVE, (KEY,)).fetchone() == ("closed",)
    assert closing_of(owner, page) == ("superseded", {"cause": "alert-resolved"})
    assert closing_of(owner, decision) == (
        "superseded",
        {"cause": "item-closed", "item": page},
    )


async def test_a_run_s_close_of_the_page_closes_its_decision_over_the_store(
    store: Store, conn: psycopg.Connection
) -> None:
    """The whole way with the server's own calls: the page's item from the hook, two refused
    results, a further run that finishes."""
    assert await notify(store, stage="incident") == "written"
    [item] = await alert_items(store, "incident")
    for number in (2, 3):
        await claim_page(store, conn, item.id, run_id(number))
        await store.release_claim(DISPATCHER, item.id, "result-refused", holder=OPERATOR.identity)
    assert await store.list_claimable(DISPATCHER) == []
    [decision] = await store.list_open(OPERATOR, assignee="operator")
    assert (decision.kind, decision.holds, decision.urgent) == ("decision", False, True)
    waiting = await store.get_item(OPERATOR, item.id)
    assert waiting.waiting_on == ()
    assert waiting.not_before is not None

    await claim_page(store, conn, item.id, INCIDENT_RUN)
    run = as_run(item.id, INCIDENT_RUN, "incident")
    await call_as(store, run, "close_my_item", result=INCIDENT_CLOSE)
    assert (await store.get_item(OPERATOR, item.id)).resolution is Resolution.DONE
    closed = await store.get_item(OPERATOR, decision.id)
    assert closed.resolution is Resolution.SUPERSEDED
    assert closed.result == {"cause": "item-closed", "item": item.id}
    assert await store.list_open(OPERATOR, assignee="operator") == []


async def test_a_reject_of_the_decision_names_the_page_it_closed(
    store: Store, conn: psycopg.Connection
) -> None:
    assert await notify(store, stage="incident") == "written"
    [item] = await alert_items(store, "incident")
    for number in (2, 3):
        await claim_page(store, conn, item.id, run_id(number))
        await store.release_claim(DISPATCHER, item.id, "result-refused", holder=OPERATOR.identity)
    [decision] = await store.list_open(OPERATOR, assignee="operator")
    await store.close_item(OPERATOR, decision.id, Resolution.REJECTED, {"reason": "leave it"})
    assert [one.id for one in await store.list_cascaded(OPERATOR, decision.id)] == [item.id]


def test_the_two_trigger_functions_are_the_owner_s_alone(owner: psycopg.Connection) -> None:
    rows = owner.execute(
        "SELECT proname, prosecdef, proconfig, pg_get_userbyid(proowner), proacl::text "
        "FROM pg_proc WHERE proname IN ('items_close_retry_decision', 'items_retry_at_once') "
        "ORDER BY proname"
    ).fetchall()
    path = ["search_path=pg_catalog, pg_temp"]
    mine = "{board_owner=X/board_owner}"
    assert rows == [
        ("items_close_retry_decision", True, path, "board_owner", mine),
        ("items_retry_at_once", True, path, "board_owner", mine),
    ]


# ---- Every other item ----


@pytest.mark.parametrize(
    "about",
    [
        {"assignee": "incident", "urgent": False, "fields": Jsonb(INCIDENT_FIELDS), **ON_ALERT},
        {"assignee": "assess", "urgent": True, **ON_ALERT},
        {"assignee": "work", "urgent": True},
    ],
    ids=["incident-not-urgent", "assess-on-an-alert", "work"],
)
def test_a_non_urgent_page_and_another_kind_still_wait_on_the_decision(
    app_url: str, owner: psycopg.Connection, about: dict[str, Any]
) -> None:
    insert_stage_row(owner, ITEM, **about)
    decision = fail_twice(owner, app_url, ITEM)
    row = owner.execute(
        "SELECT holds, urgent, key, fields ->> 'summary' FROM items WHERE id = %s", (decision,)
    ).fetchone()
    assert row is not None
    assert row[:3] == (True, True, None)
    assert "does not start it again by itself" in row[3]
    assert owner.execute("SELECT * FROM item_after").fetchall() == [(ITEM, decision)]
    due = owner.execute("SELECT not_before FROM items WHERE id = %s", (ITEM,)).fetchone()
    assert due == (None,)
    assert queue(app_url) == []
    # Time does not bring it back; the operator's first option does.
    assert expire(app_url) == []
    close_as(app_url, decision, "answered", {"option": 1, "answer": "Try again"})
    assert queue(app_url) == [ITEM]


def test_a_page_bumped_after_one_failed_run_is_retried(
    app_url: str, owner: psycopg.Connection
) -> None:
    """What counts is the urgency when the run fails."""
    insert_stage_row(owner, ITEM, assignee="incident", fields=Jsonb(INCIDENT_FIELDS), **ON_ALERT)
    assert run_out(owner, app_url, ITEM, run_id(1)) is None
    assert claim(app_url, ITEM, run_id(2)) == "claimed"
    owner.execute("UPDATE items SET urgent = true WHERE id = %s", (ITEM,))
    lapse(owner, ITEM)
    [(_, _, decision)] = expire(app_url)
    assert decision is not None
    assert backoff(owner, run_id(2)) == timedelta(minutes=10)
    assert owner.execute("SELECT count(*) FROM item_after").fetchone() == (0,)
