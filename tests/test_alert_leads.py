"""Leads on a page (homelab#3697): the reconciler records a factory merge or an operator's
apply on an open assess or incident item about an alert, once per PR, and the run working the
page reads it. Nothing is paused.

Every alert, namespace, repo and number here is invented.
"""

from __future__ import annotations

from typing import Any

import psycopg
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from helpers import DISPATCHER, NIGHTLY, OPERATOR, RECONCILER, SESSION, as_tier, seat_of, stage
from psycopg import errors
from psycopg.types.json import Jsonb

from factory_board.auth import Identity
from factory_board.hook import Notification, take
from factory_board.server import build_server
from factory_board.store import Caller, Item, NewItem, Resolution, RunToken, Store, Subject, Tier

GROUP_KEY = '{}/{severity="critical"}:{alertname="WidgetPressHot", namespace="widgets"}'
LABELS = {"alertname": "WidgetPressHot", "namespace": "widgets", "severity": "critical"}
ASSESS_RUN = "20260101-assess-01"
# The run of each stage a page's item may go to (homelab#3696).
PAGE_RUNS = {"assess": ASSESS_RUN, "incident": "20260101-incident-01"}
# Each test that takes `kind` runs on an assess item and on an incident item.
EITHER_KIND = pytest.mark.parametrize("kind", ["assess", "incident"])


def lead(number: int = 501, **overrides: Any) -> dict[str, Any]:
    return {
        "repo": "example/homelab",
        "number": number,
        "merged_at": "2026-01-01T07:30:00Z",
        "namespaces": ["widgets"],
    } | overrides


class Board:
    """The server with a caller the test switches."""

    def __init__(self, store: Store) -> None:
        self.identity = Identity(RECONCILER, operator_typed=False)
        self.server = build_server(store, self.who, "operator")

    async def who(self) -> Identity:
        return self.identity

    async def call(self, identity: Identity, tool: str, **arguments: Any) -> dict[str, Any]:
        self.identity = identity
        async with Client(self.server) as client:
            return (await client.call_tool(tool, arguments)).data

    async def record(self, item_id: str, one: dict[str, Any]) -> dict[str, Any]:
        return await self.call(
            Identity(RECONCILER, operator_typed=False), "record_lead", item_id=item_id, lead=one
        )


@pytest.fixture
def board(store: Store) -> Board:
    return Board(store)


async def page(store: Store, stage: str = "assess") -> Item:
    """The Alertmanager hook's item for a firing group, of the stage the board is set to."""
    notification = Notification.model_validate(
        {
            "version": "4",
            "groupKey": GROUP_KEY,
            "status": "firing",
            "commonLabels": LABELS,
            "alerts": [{"labels": LABELS}],
        }
    )
    _, item_id = await take(store, notification, stage)
    assert item_id is not None
    return await store.get_item(RECONCILER, item_id)


# ---- recording ----


@EITHER_KIND
async def test_a_lead_is_recorded_and_shown_on_the_item(
    store: Store, board: Board, kind: str
) -> None:
    item = await page(store, kind)
    assert item.kind == kind
    assert "leads" not in (
        await board.call(Identity(OPERATOR, operator_typed=True), "get_item", item_id=item.id)
    )

    answer = await board.record(item.id, lead())
    assert answer["status"] == "recorded"
    assert answer["item"]["leads"] == [lead()]
    assert (await store.get_item(RECONCILER, item.id)).alert_leads == (lead(),)
    # Recording pauses nothing.
    assert await store.pause_state(RECONCILER) is None
    # The reconciler's own read shows it, and so does the operator's.
    listed = await board.call(Identity(RECONCILER, operator_typed=False), "list_pipeline_items")
    [shown] = [one for one in listed["items"] if one["id"] == item.id]
    assert shown["leads"] == [lead()]
    got = await board.call(Identity(OPERATOR, operator_typed=True), "get_item", item_id=item.id)
    assert got["leads"] == [lead()]


@EITHER_KIND
async def test_one_lead_per_pr_and_another_pr_adds_one(
    store: Store, board: Board, kind: str
) -> None:
    item = await page(store, kind)
    assert (await board.record(item.id, lead()))["status"] == "recorded"
    again = await board.record(item.id, lead(namespaces=["widgets", "gadgets"]))
    assert again["status"] == "repeat"
    assert again["item"]["leads"] == [lead()]
    other = await board.record(item.id, lead(502))
    assert other["status"] == "recorded"
    assert (await store.get_item(RECONCILER, item.id)).alert_leads == (lead(), lead(502))


@EITHER_KIND
async def test_an_item_takes_ten_leads_at_most(store: Store, board: Board, kind: str) -> None:
    item = await page(store, kind)
    for number in range(1, 11):
        assert (await board.record(item.id, lead(number)))["status"] == "recorded"
    full = await board.record(item.id, lead(11))
    assert full["status"] == "full"
    assert len(full["item"]["leads"]) == 10


@EITHER_KIND
async def test_a_held_item_takes_a_lead_and_the_run_reads_it(
    store: Store, board: Board, conn: psycopg.Connection, kind: str
) -> None:
    item = await page(store, kind)
    run = PAGE_RUNS[kind]
    conn.execute("UPDATE items SET not_before = now() WHERE id = %s", (item.id,))
    claimed = await store.claim_item(
        DISPATCHER, item.id, run, 30, seat=seat_of(run), seat_type="urgent"
    )
    assert not claimed.stale
    assert (await board.record(item.id, lead()))["status"] == "recorded"
    as_run = Identity(
        Caller(Tier.AGENT, f"run:{run}"),
        operator_typed=False,
        run=RunToken(run, item.id, kind),
    )
    mine = await board.call(as_run, "my_item")
    assert mine["leads"] == [lead()]
    assert mine["held_by"] == f"run:{run}"


@EITHER_KIND
async def test_a_closed_item_is_left_as_it_is(store: Store, board: Board, kind: str) -> None:
    item = await page(store, kind)
    await store.close_item(RECONCILER, item.id, Resolution.SUPERSEDED, {"cause": "alert-resolved"})
    answer = await board.record(item.id, lead())
    assert answer["status"] == "closed"
    assert "leads" not in answer["item"]
    assert (await store.get_item(RECONCILER, item.id)).alert_leads == ()


# ---- refusals ----


async def test_an_item_that_is_no_alert_assess_item_is_refused(store: Store, board: Board) -> None:
    on_issue = await store.create_item(RECONCILER, stage("assess"))
    with pytest.raises(ToolError, match="an assess or an incident item about an alert only"):
        await board.record(on_issue.item.id, lead())
    # An item of another stage, though about an alert, is refused too.
    on_alert = await store.create_item(
        RECONCILER,
        NewItem(assignee="review", kind="review", subject=Subject("alert", "0123456789abcdef")),
    )
    with pytest.raises(ToolError, match="an assess or an incident item about an alert only"):
        await board.record(on_alert.item.id, lead())
    with pytest.raises(ToolError, match="no item"):
        await board.record("zzzzzzzz", lead())


async def test_a_lead_needs_its_pr_an_aware_time_and_a_namespace(
    store: Store, board: Board
) -> None:
    item = await page(store)
    for bad in (
        lead(merged_at="2026-01-01T07:30:00"),
        lead(namespaces=[]),
        lead(namespaces=["two\nlines"]),
        lead(repo="not a repo"),
        lead(number=0),
        lead(extra="no"),
    ):
        with pytest.raises(ToolError):
            await board.record(item.id, bad)
    assert (await store.get_item(RECONCILER, item.id)).alert_leads == ()


@pytest.mark.parametrize("caller", [SESSION, NIGHTLY, DISPATCHER, OPERATOR])
async def test_only_the_reconciler_has_the_tool(store: Store, board: Board, caller: Caller) -> None:
    item = await page(store)
    with pytest.raises(ToolError, match="not a tool of this caller's tier"):
        await board.call(
            Identity(caller, operator_typed=False), "record_lead", item_id=item.id, lead=lead()
        )


async def test_in_the_database_only_the_reconciler_records_and_no_tier_writes_the_column(
    store: Store, app_url: str
) -> None:
    item = await page(store)
    for caller in (NIGHTLY, DISPATCHER, Caller(Tier.PROCESS, "process:alertmanager")):
        with pytest.raises(errors.InsufficientPrivilege), as_tier(app_url, caller) as conn:
            conn.execute("SELECT record_alert_lead(%s, %s)", (item.id, Jsonb(lead())))
    for caller in (SESSION, OPERATOR):
        with pytest.raises(errors.InsufficientPrivilege), as_tier(app_url, caller) as conn:
            conn.execute("SELECT record_alert_lead(%s, %s)", (item.id, Jsonb(lead())))
    for caller in (RECONCILER, OPERATOR, SESSION):
        with pytest.raises(errors.InsufficientPrivilege), as_tier(app_url, caller) as conn:
            conn.execute(
                "UPDATE items SET alert_leads = %s WHERE id = %s", (Jsonb([lead()]), item.id)
            )
    # The function checks the lead names its PR.
    with pytest.raises(errors.CheckViolation), as_tier(app_url, RECONCILER) as conn:
        conn.execute("SELECT record_alert_lead(%s, %s)", (item.id, Jsonb({"number": 1})))
    assert (await store.get_item(RECONCILER, item.id)).alert_leads == ()


def test_the_function_runs_as_the_owner_for_the_process_tier_only(
    migrated: None, owner_url: str
) -> None:
    with psycopg.connect(owner_url) as owner:
        row = owner.execute(
            "SELECT prosecdef, proconfig, pg_get_userbyid(proowner), proacl::text "
            "FROM pg_proc WHERE proname = 'record_alert_lead'"
        ).fetchone()
    assert row is not None
    security_definer, config, function_owner, acl = row
    assert security_definer is True
    assert config == ["search_path=pg_catalog, pg_temp"]
    assert function_owner == "board_owner"
    assert "board_process=X" in acl
    for other in ("board_agent", "board_operator"):
        assert other not in acl
    assert "{=X" not in acl and ",=X" not in acl  # nothing for PUBLIC
