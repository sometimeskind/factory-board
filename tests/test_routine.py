"""A routine alert (homelab#4657): the hook writes the operator a chore, and no page.

Every alert, label and path here is invented.
"""

from __future__ import annotations

from typing import Any

import psycopg
import pytest
from fastmcp.exceptions import ToolError
from helpers import OPERATOR, RECONCILER, as_tier, insert_row
from psycopg import errors
from test_hook import ALERTMANAGER, REF, call_as, notify

from factory_board.auth import Identity
from factory_board.store import Item, Pool, Resolution, Store, Subject

KEY = f"routine:{REF}"
LABELS = {
    "alertname": "WidgetKeyExpiring",
    "severity": "warning",
    "routine": "true",
    "runbook": "docs/widgets/runbook-widget-key.md#renew",
}


async def tell(store: Store, status: str = "firing", **labels: str) -> str:
    said = LABELS | labels
    return await notify(
        store, status, stage="incident", commonLabels=said, alerts=[{"labels": said}]
    )


async def open_items(store: Store) -> list[Item]:
    return await store.list_open(RECONCILER, include_deferred=True)


async def test_a_routine_group_writes_the_operator_one_chore_and_no_page(store: Store) -> None:
    assert await tell(store) == "written"
    [item] = await open_items(store)
    assert (item.assignee, item.kind, item.key) == ("operator", "manual", KEY)
    assert item.subject == Subject("finding", KEY, None)
    assert item.claimed_by == item.created_by == "process:alertmanager"
    assert not item.urgent
    assert item.not_before is None
    assert "WidgetKeyExpiring" in item.fields["summary"]
    assert "docs/widgets/runbook-widget-key.md#renew" in item.fields["command"]


async def test_a_critical_chore_is_not_urgent_either(store: Store) -> None:
    assert await tell(store, severity="critical") == "written"
    [item] = await open_items(store)
    assert not item.urgent


async def test_a_repeat_writes_nothing_and_the_resolve_closes_the_chore(store: Store) -> None:
    assert await tell(store) == "written"
    [item] = await open_items(store)
    assert await tell(store) == "repeat"
    assert await open_items(store) == [item]

    assert await tell(store, "resolved") == "closed"
    closed = await store.get_item(RECONCILER, item.id)
    assert closed.resolution is Resolution.SUPERSEDED
    assert closed.result == {"cause": "alert-resolved"}
    assert await tell(store, "resolved") == "repeat"

    # Due again next time.
    assert await tell(store) == "written"
    [again] = await open_items(store)
    assert again.id != item.id


async def test_the_operator_can_not_mark_a_chore_done(store: Store) -> None:
    """What README.md says of it: only the alert's resolve shows that the chore was done."""
    assert await tell(store) == "written"
    [item] = await open_items(store)
    with pytest.raises(ToolError):
        await call_as(store, Identity(OPERATOR, operator_typed=False), "done", item_id=item.id)
    assert await open_items(store) == [item]


@pytest.mark.parametrize(
    "runbook", ["", "../etc/passwd", "docs/a.md\nrm -rf", "https://x.test/a", "docs/a.md#B c"]
)
async def test_a_runbook_that_is_no_path_is_left_out(store: Store, runbook: str) -> None:
    assert await tell(store, runbook=runbook) == "written"
    [item] = await open_items(store)
    assert "the alert's rule" in item.fields["command"]
    assert not runbook or runbook not in item.fields["command"]


@pytest.mark.parametrize("value", ["false", "yes", ""])
async def test_any_other_value_of_the_label_is_a_page(store: Store, value: str) -> None:
    assert await tell(store, routine=value) == "written"
    [item] = await open_items(store)
    assert item.kind == "incident"


async def test_a_chore_queues_no_post_to_a_room(pool: Pool, conn: psycopg.Connection) -> None:
    store = Store(pool, matrix=True)
    await tell(store)
    await tell(store, "resolved")
    assert conn.execute("SELECT count(*) FROM matrix_outbox").fetchone() == (0,)


def test_the_database_holds_the_hook_to_a_chore_of_its_own(migrated: None, app_url: str) -> None:
    chore: dict[str, Any] = {
        "assignee": "operator",
        "kind": "manual",
        "subject_type": "finding",
        "subject_repo": None,
        "subject_ref": KEY,
        "key": KEY,
        "claimed_by": ALERTMANAGER.identity,
        "created_by": ALERTMANAGER.identity,
    }
    for refused in (
        {"kind": "decision"},
        {"urgent": True},
        {"key": "finding:other", "subject_ref": "finding:other"},
        {"claimed_by": "human:operator"},
    ):
        with pytest.raises(errors.InsufficientPrivilege), as_tier(app_url, ALERTMANAGER) as tier:
            insert_row(tier, **(chore | refused))
    with as_tier(app_url, ALERTMANAGER) as tier:
        insert_row(tier, **chore)
