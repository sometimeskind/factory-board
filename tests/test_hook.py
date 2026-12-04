"""The Alertmanager hook over a real store: what a notification writes, closes and leaves.

Every alert, label, namespace and token here is invented.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import psycopg
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from helpers import DISPATCHER, RECONCILER, as_tier, insert_row, insert_stage_row, seat_of
from prometheus_client import REGISTRY
from psycopg import errors

from factory_board.auth import Identity
from factory_board.hook import build_app
from factory_board.server import build_server
from factory_board.store import Caller, Item, Resolution, RunToken, Store, Subject, Tier

TOKEN = "alertmanager-token-for-tests"
AS_ALERTMANAGER = {"Authorization": f"Bearer {TOKEN}"}
ALERTMANAGER = Caller(Tier.PROCESS, "process:alertmanager")
GROUP_KEY = '{}/{severity="critical"}:{alertname="WidgetPressHot", namespace="widgets"}'
REF = hashlib.sha256(GROUP_KEY.encode()).hexdigest()[:16]
KEY = f"alert:{REF}"
LABELS = {"alertname": "WidgetPressHot", "namespace": "widgets", "severity": "critical"}
FIELDS = {
    "kind": "assess",
    "issue": None,
    "pr": None,
    "alert": {"group_key": GROUP_KEY, "labels": LABELS},
    "note": None,
}
ASSESS_RUN = "20260101-assess-01"


def sha256(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def payload(status: str = "firing", **overrides: Any) -> dict[str, Any]:
    """A version 4 webhook body for one made-up group, with more than the item may carry."""
    labels = LABELS | {"pod": "widget-press-0", "instance": "10.0.0.7:8080"}
    annotations = {"summary": "The widget press runs hot", "runbook": "press-runbook"}
    return {
        "version": "4",
        "groupKey": GROUP_KEY,
        "truncatedAlerts": 0,
        "status": status,
        "receiver": "factory-board",
        "groupLabels": {"alertname": "WidgetPressHot", "namespace": "widgets"},
        "commonLabels": labels,
        "commonAnnotations": annotations,
        "externalURL": "http://alertmanager.example.test",
        "alerts": [
            {
                "status": status,
                "labels": labels,
                "annotations": annotations,
                "startsAt": "2026-01-01T08:00:00Z",
                "endsAt": "0001-01-01T00:00:00Z",
                "generatorURL": "http://prometheus.example.test/graph",
                "fingerprint": "0123456789abcdef",
            }
        ],
    } | overrides


async def post(
    store: Store,
    body: object,
    headers: dict[str, str] | None = None,
    *,
    token_sha256: str | None = None,
    path: str = "/alertmanager",
) -> httpx.Response:
    app = build_app(store, sha256(TOKEN) if token_sha256 is None else token_sha256)
    content = body if isinstance(body, bytes) else json.dumps(body).encode()
    sent = AS_ALERTMANAGER if headers is None else headers
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://board.example.test"
    ) as client:
        return await client.post(
            path, content=content, headers={"Content-Type": "application/json"} | sent
        )


async def notify(store: Store, status: str = "firing", **overrides: Any) -> str:
    """Post a notification that is taken; what the hook did."""
    response = await post(store, payload(status, **overrides))
    assert response.status_code == 200, response.text
    answer = response.json()
    assert answer["status"] == status
    return answer["action"]


async def alert_items(store: Store) -> list[Item]:
    """The open assess items, deferred ones included."""
    listed = await store.list_open(RECONCILER, include_deferred=True)
    return [item for item in listed if item.kind == "assess"]


def notifications(status: str, action: str) -> float:
    return (
        REGISTRY.get_sample_value(
            "factory_board_alert_notifications_total", {"status": status, "action": action}
        )
        or 0.0
    )


def refusals() -> float:
    return (
        REGISTRY.get_sample_value(
            "factory_board_static_token_refused_total", {"token": "alertmanager"}
        )
        or 0.0
    )


async def my_item(store: Store, item_id: str) -> dict[str, Any]:
    """What the assess run holding the item reads with my_item."""
    identity = Identity(
        Caller(Tier.AGENT, f"run:{ASSESS_RUN}"),
        operator_typed=False,
        run=RunToken(ASSESS_RUN, item_id, "assess"),
    )

    async def who() -> Identity:
        return identity

    async with Client(build_server(store, who, "operator")) as client:
        return (await client.call_tool("my_item", {})).data


async def claim(store: Store, conn: psycopg.Connection, item_id: str) -> None:
    """Let the item's five minutes pass, and claim it for an assess run."""
    conn.execute("UPDATE items SET not_before = now() WHERE id = %s", (item_id,))
    claimed = await store.claim_item(
        DISPATCHER, item_id, ASSESS_RUN, 30, seat=seat_of(ASSESS_RUN), seat_type="urgent"
    )
    assert not claimed.stale


# --- Firing ---------------------------------------------------------------------------


async def test_a_firing_group_writes_one_urgent_assess_item(store: Store) -> None:
    before = datetime.now(UTC)
    assert await notify(store) == "written"
    after = datetime.now(UTC)
    [item] = await alert_items(store)
    assert item.assignee == "assess"
    assert item.subject == Subject("alert", REF, None)
    assert item.key == KEY
    assert item.urgent
    assert item.reasons == ("alert",)
    assert item.claimed_by is None
    assert item.created_by == "process:alertmanager"
    assert item.not_before is not None
    assert before + timedelta(minutes=5) <= item.not_before <= after + timedelta(minutes=5)
    # The group's key and three labels, and nothing else of the notification.
    assert item.fields == FIELDS
    text = json.dumps(item.fields)
    for withheld in ("widget-press-0", "10.0.0.7", "runs hot", "press-runbook", "fingerprint"):
        assert withheld not in text
    # Not in the queue before its time.
    assert await store.list_claimable(DISPATCHER) == []


async def test_a_second_firing_notification_writes_nothing(store: Store) -> None:
    assert await notify(store) == "written"
    [first] = await alert_items(store)
    # The group's members changed: still nothing. The run reads the live state.
    changed = LABELS | {"severity": "warning"}
    assert await notify(store, commonLabels=changed, alerts=[{"labels": changed}]) == "repeat"
    assert await alert_items(store) == [first]


async def test_another_group_writes_its_own_item(store: Store) -> None:
    assert await notify(store) == "written"
    other = '{}/{severity="critical"}:{alertname="WidgetPressHot", namespace="gadgets"}'
    assert await notify(store, groupKey=other) == "written"
    keys = sorted(item.key or "" for item in await alert_items(store))
    assert keys == sorted([KEY, f"alert:{hashlib.sha256(other.encode()).hexdigest()[:16]}"])


async def test_a_label_the_alerts_do_not_share_or_no_item_may_carry_is_left_out(
    store: Store,
) -> None:
    common = {"alertname": "WidgetPressHot", "namespace": "widgets\nand more", "pod": "x"}
    assert await notify(store, commonLabels=common) == "written"
    [item] = await alert_items(store)
    assert item.fields["alert"] == {
        "group_key": GROUP_KEY,
        "labels": {"alertname": "WidgetPressHot"},
    }


# --- Resolved -------------------------------------------------------------------------


async def test_a_resolve_closes_an_unclaimed_item_and_a_new_firing_writes_again(
    store: Store,
) -> None:
    assert await notify(store) == "written"
    [item] = await alert_items(store)
    assert await notify(store, "resolved") == "closed"
    closed = await store.get_item(RECONCILER, item.id)
    assert not closed.is_open
    assert closed.resolution is Resolution.SUPERSEDED
    assert closed.result == {"cause": "alert-resolved"}
    assert await alert_items(store) == []
    # A resolve with nothing open does nothing.
    assert await notify(store, "resolved") == "repeat"
    # The group fires again after the item closed: a new item.
    assert await notify(store) == "written"
    [again] = await alert_items(store)
    assert again.id != item.id
    assert again.key == KEY


async def test_a_resolve_leaves_a_claimed_item_open_and_my_item_shows_it(
    store: Store, conn: psycopg.Connection
) -> None:
    assert await notify(store) == "written"
    [item] = await alert_items(store)
    await claim(store, conn, item.id)
    assert "resolved_at" not in await my_item(store, item.id)

    assert await notify(store, "resolved") == "held"
    held = await store.get_item(RECONCILER, item.id)
    assert held.is_open
    assert held.claimed_by == f"run:{ASSESS_RUN}"
    assert held.alert_resolved_at is not None
    shown = await my_item(store, item.id)
    assert shown["open"]
    assert shown["resolved_at"] == held.alert_resolved_at.isoformat()

    # A second resolve keeps the first time, and a firing while held does nothing.
    assert await notify(store, "resolved") == "held"
    assert await notify(store) == "repeat"
    again = await store.get_item(RECONCILER, item.id)
    assert again.alert_resolved_at == held.alert_resolved_at
    assert await alert_items(store) == [again]


async def test_the_metric_counts_each_notification_by_status_and_action(
    store: Store, conn: psycopg.Connection
) -> None:
    cases = [
        ("firing", "written"),
        ("firing", "repeat"),
        ("resolved", "closed"),
        ("resolved", "repeat"),
        ("resolved", "held"),
    ]
    before = {case: notifications(*case) for case in cases}
    await notify(store)
    await notify(store)
    await notify(store, "resolved")
    await notify(store, "resolved")
    await notify(store)
    [item] = await alert_items(store)
    await claim(store, conn, item.id)
    await notify(store, "resolved")
    assert {case: notifications(*case) - before[case] for case in cases} == {
        ("firing", "written"): 2,
        ("firing", "repeat"): 1,
        ("resolved", "closed"): 1,
        ("resolved", "repeat"): 1,
        ("resolved", "held"): 1,
    }


# --- Refused --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Bearer wrong-token"},
        {"Authorization": f"Bearer {TOKEN}x"},
        {"Authorization": f"Basic {TOKEN}"},
        {"Authorization": TOKEN},
        {"Authorization": "Bearer "},
        # The configured hash is not the token.
        {"Authorization": f"Bearer {sha256(TOKEN)}"},
    ],
)
async def test_a_missing_or_wrong_token_is_401_and_counted(
    store: Store, headers: dict[str, str]
) -> None:
    before = refusals()
    response = await post(store, payload(), headers)
    assert response.status_code == 401
    assert refusals() == before + 1
    assert await alert_items(store) == []


async def test_two_authorization_headers_are_refused(store: Store) -> None:
    app = build_app(store, sha256(TOKEN))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://board.example.test"
    ) as client:
        response = await client.post(
            "/alertmanager",
            json=payload(),
            headers=[("Authorization", f"Bearer {TOKEN}"), ("Authorization", f"Bearer {TOKEN}")],
        )
    assert response.status_code == 401
    assert await alert_items(store) == []


async def test_with_no_token_configured_every_request_is_refused(store: Store) -> None:
    app = build_app(store, None)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://board.example.test"
    ) as client:
        response = await client.post("/alertmanager", json=payload(), headers=AS_ALERTMANAGER)
    assert response.status_code == 401


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"not json",
        b"[]",
        payload(version="3"),
        payload(version=4),
        payload(status="pending"),
        payload(groupKey=""),
        payload(groupKey='{}:{alertname="WidgetPressHot"}\nsecond line'),
        payload(commonLabels=["alertname"]),
        payload(commonLabels={"alertname": 7}),
        payload(alerts="none"),
        {key: value for key, value in payload().items() if key != "groupKey"},
        {key: value for key, value in payload().items() if key != "alerts"},
        {key: value for key, value in payload().items() if key != "commonLabels"},
    ],
)
async def test_a_body_that_is_not_a_version_4_payload_is_400(store: Store, body: object) -> None:
    taken = sum(
        notifications(status, action)
        for status in ("firing", "resolved")
        for action in ("written", "repeat", "closed", "held")
    )
    response = await post(store, body)
    assert response.status_code == 400
    assert await alert_items(store) == []
    assert taken == sum(
        notifications(status, action)
        for status in ("firing", "resolved")
        for action in ("written", "repeat", "closed", "held")
    )


async def test_the_hook_serves_its_one_route_only(store: Store) -> None:
    app = build_app(store, sha256(TOKEN))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://board.example.test"
    ) as client:
        assert (await client.get("/alertmanager", headers=AS_ALERTMANAGER)).status_code == 405
        for path in ("/mcp", "/healthz", "/alertmanager/x"):
            response = await client.post(path, json=payload(), headers=AS_ALERTMANAGER)
            assert response.status_code == 404, path


async def test_the_reconciler_writes_no_assess_item_on_an_alert(store: Store) -> None:
    identity = Identity(RECONCILER, operator_typed=False)

    async def who() -> Identity:
        return identity

    async with Client(build_server(store, who, "operator")) as client:
        with pytest.raises(ToolError, match="the Alertmanager hook's to write"):
            await client.call_tool(
                "write_stage_item", {"item": {"kind": "assess", "alert": FIELDS["alert"]}}
            )
    assert await alert_items(store) == []


# --- In the database ------------------------------------------------------------------


def test_the_hook_s_identity_inserts_its_alert_items_only(migrated: None, app_url: str) -> None:
    alertmanager: dict[str, Any] = {"created_by": ALERTMANAGER.identity}
    cases: list[dict[str, Any]] = [
        # An operator's item, and an assess item on an issue.
        {"claimed_by": ALERTMANAGER.identity},
        {"assignee": "assess", "kind": "assess", "claimed_by": None},
        # An alert item under another key, or held.
        {
            "assignee": "assess",
            "kind": "assess",
            "claimed_by": None,
            "subject_repo": None,
            "subject_type": "alert",
            "subject_ref": REF,
            "key": "alert:0000000000000000",
        },
        {
            "assignee": "assess",
            "kind": "assess",
            "claimed_by": ALERTMANAGER.identity,
            "subject_repo": None,
            "subject_type": "alert",
            "subject_ref": REF,
            "key": KEY,
        },
    ]
    for refused in cases:
        with pytest.raises(errors.InsufficientPrivilege), as_tier(app_url, ALERTMANAGER) as tier:
            insert_row(tier, **(alertmanager | refused))
    with as_tier(app_url, ALERTMANAGER) as tier:
        insert_stage_row(
            tier,
            "abcdefgh",
            assignee="assess",
            subject_repo=None,
            subject_type="alert",
            subject_ref=REF,
            key=KEY,
            **alertmanager,
        )
    # Another process is not held to it.
    with as_tier(app_url, RECONCILER) as tier:
        insert_stage_row(tier, "bcdefghj", assignee="assess", created_by=RECONCILER.identity)


def test_the_resolve_is_the_owner_s_function_and_the_processes_may_call_it(
    migrated: None, owner_url: str
) -> None:
    with psycopg.connect(owner_url) as owner:
        row = owner.execute(
            "SELECT prosecdef, proconfig, pg_get_userbyid(proowner), proacl::text "
            "FROM pg_proc WHERE proname = 'alert_resolved'"
        ).fetchone()
    mine = "board_owner=X/board_owner"
    assert row == (
        True,
        ["search_path=pg_catalog, pg_temp"],
        "board_owner",
        f"{{{mine},board_process=X/board_owner}}",
    )


def test_only_the_hook_resolves_an_alert(migrated: None, app_url: str) -> None:
    for caller in (RECONCILER, DISPATCHER):
        with pytest.raises(errors.InsufficientPrivilege), as_tier(app_url, caller) as tier:
            tier.execute("SELECT * FROM alert_resolved(%s)", (KEY,))
    agent = Caller(Tier.AGENT, f"run:{ASSESS_RUN}")
    with pytest.raises(errors.InsufficientPrivilege), as_tier(app_url, agent) as tier:
        tier.execute("SELECT * FROM alert_resolved(%s)", (KEY,))
    for bad in ("alert:XYZ", f"finding:{REF}", REF):
        with pytest.raises(errors.CheckViolation), as_tier(app_url, ALERTMANAGER) as tier:
            tier.execute("SELECT * FROM alert_resolved(%s)", (bad,))
    with as_tier(app_url, ALERTMANAGER) as tier:
        row = tier.execute("SELECT * FROM alert_resolved(%s)", (KEY,)).fetchone()
    assert row == ("none", None)
