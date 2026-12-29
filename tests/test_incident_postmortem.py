"""An incident's postmortem (homelab#4700, migrations/0053_incident_postmortem.sql): a run's
close of an `incident` item writes one `postmortem` item that names it, its run reads that
incident item and closes with the issue it filed. The post in the incident's room is in
test_incident_rooms.py.

Every alert, run, repo and text here is invented.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest
from fastmcp.exceptions import ToolError
from helpers import DISPATCHER, OPERATOR, RECONCILER, REPO, insert_stage_row, seat_of, stage
from psycopg import errors
from psycopg.types.json import Jsonb
from pydantic import ValidationError
from test_hook import INCIDENT_CLOSE, INCIDENT_RUN, KEY, alert_items, as_run, call_as, claim, notify
from test_incident_fold import (
    BELT,
    BELT_GROUP,
    DECISION,
    OTHER_RUN,
    SESSION_ITEM,
    fold,
    held_page,
    page,
)
from test_run_tools import later
from test_server import AS_GATEWAY, RESULT

from factory_board.auth import Identity
from factory_board.kinds import STAGE_RESULTS, Postmortem, PostmortemResult, StageResult
from factory_board.store import Item, Resolution, Store

POSTMORTEM_RUN = "20260101-postmortem-01"
FILED = {"repo": REPO, "number": 303}
CLOSE: dict[str, Any] = {
    "kind": "postmortem",
    "summary": "Nothing watched the widget press's fan.",
    "issue": FILED,
}


async def close_incident(
    store: Store, item: Item, run: str = INCIDENT_RUN, **result: Any
) -> dict[str, Any]:
    """The run that holds the incident closes it."""
    holder = as_run(item.id, run, "incident")
    return await call_as(store, holder, "close_my_item", result=INCIDENT_CLOSE | result)


async def postmortems(store: Store) -> list[Item]:
    """The open `postmortem` items."""
    return await alert_items(store, "postmortem")


async def looks_back(store: Store, run: str = POSTMORTEM_RUN) -> Identity:
    """The one open `postmortem` item, claimed for a run: the run as a caller."""
    [item] = await postmortems(store)
    await store.claim_item(DISPATCHER, item.id, run, 30, seat=seat_of(run), seat_type="normal")
    return as_run(item.id, run, "postmortem")


def incident_of(run: Identity) -> str:
    assert run.run is not None
    return run.run.item_id


def fits(model: type[StageResult], data: dict[str, Any]) -> bool:
    try:
        model.model_validate(data)
    except ValidationError:
        return False
    return True


# ---- which closes write one ----


@pytest.mark.parametrize("outcome", ["resolved", "handed-off", "none"])
async def test_a_run_s_close_writes_one_item_that_names_the_incident_and_is_not_urgent(
    store: Store, conn: psycopg.Connection, outcome: str
) -> None:
    held = await held_page(store, conn)
    # The page was urgent; the look back at it is not.
    assert held.urgent
    assert await postmortems(store) == []
    await close_incident(store, held, outcome=outcome)

    [item] = await postmortems(store)
    assert (item.assignee, item.kind, item.urgent) == ("postmortem", "postmortem", False)
    assert item.fields == {"kind": "postmortem", "incident": held.id}
    assert Postmortem.model_validate(item.fields).incident == held.id
    assert (item.subject, item.key) == (None, f"postmortem:{held.id}")
    assert (item.claimed_by, item.not_before, item.created_by) == (None, None, "process:board")


async def test_a_page_that_fires_again_gets_one_for_each_incident(
    store: Store, conn: psycopg.Connection
) -> None:
    first = await held_page(store, conn)
    await close_incident(store, first)
    assert await notify(store, stage="incident") == "written"
    [second] = await alert_items(store, "incident")
    await claim(store, conn, second.id, OTHER_RUN)
    await close_incident(store, second, OTHER_RUN)
    named = [item.fields["incident"] for item in await postmortems(store)]
    assert sorted(named) == sorted([first.id, second.id])


async def test_a_folded_page_gets_none(store: Store, conn: psycopg.Connection) -> None:
    held = await held_page(store, conn)
    folded = await page(store, BELT_GROUP)
    await fold(store, held.id, BELT)
    assert not (await store.get_item(OPERATOR, folded.id)).is_open
    assert await postmortems(store) == []
    # The incident it was folded into gets the one there is.
    await close_incident(store, held)
    assert [item.fields["incident"] for item in await postmortems(store)] == [held.id]


@pytest.mark.parametrize("resolution", [Resolution.DONE, Resolution.REJECTED])
async def test_an_incident_the_operator_closes_gets_none(
    store: Store, conn: psycopg.Connection, resolution: Resolution
) -> None:
    held = await held_page(store, conn)
    await store.close_item(OPERATOR, held.id, resolution, {"outcome": "resolved"})
    assert not (await store.get_item(OPERATOR, held.id)).is_open
    assert await postmortems(store) == []


async def test_a_released_an_expired_and_a_resolved_page_get_none(
    store: Store, conn: psycopg.Connection
) -> None:
    held = await held_page(store, conn)
    await store.release_claim(DISPATCHER, held.id, "stopped")
    await claim(store, conn, held.id, OTHER_RUN)
    conn.execute(
        "UPDATE items SET claim_expires = now() - interval '1 minute' WHERE id = %s", (held.id,)
    )
    await store.expire_claims(DISPATCHER, OPERATOR.identity)
    assert (await store.get_item(OPERATOR, held.id)).is_open
    # The alert resolves while nobody holds the item, which closes it.
    assert await notify(store, "resolved", stage="incident") == "closed"
    assert await postmortems(store) == []


async def test_an_item_that_can_t_be_written_costs_the_run_nothing(
    store: Store, conn: psycopg.Connection
) -> None:
    held = await held_page(store, conn)
    conn.execute("ALTER TABLE items ADD CONSTRAINT none_today CHECK (kind <> 'postmortem')")
    assert (await close_incident(store, held))["status"] == "closed"
    closed = await store.get_item(OPERATOR, held.id)
    assert closed.resolution is Resolution.DONE
    assert closed.result is not None
    assert closed.result["summary"] == INCIDENT_CLOSE["summary"]
    assert await postmortems(store) == []


# ---- the item in the queue ----


async def test_it_waits_last_in_the_queue_and_nothing_is_said_of_it(
    store: Store, conn: psycopg.Connection
) -> None:
    await close_incident(store, await held_page(store, conn))
    await store.create_item(RECONCILER, stage("retro"))
    conn.execute(
        "UPDATE items SET created_at = now() - interval '30 days' WHERE kind = 'postmortem'"
    )
    queue = [(entry.item.kind, entry.rank) for entry in await store.list_claimable(DISPATCHER)]
    assert queue == [("retro", 9), ("postmortem", 10)]
    assert await store.expire_claims(DISPATCHER, OPERATOR.identity) == []
    assert await store.list_open(OPERATOR, assignee="operator", include_deferred=True) == []


async def test_nobody_else_takes_its_key(store: Store, conn: psycopg.Connection) -> None:
    held = await held_page(store, conn)
    run = as_run(held.id, INCIDENT_RUN, "incident")
    key = f"postmortem:{held.id}"
    with pytest.raises(ToolError, match="items_postmortem_key_is_the_board_s"):
        await call_as(store, run, "create_item", item=SESSION_ITEM, key=key)
    # So nothing is in the way of the incident's own.
    await close_incident(store, held)
    [item] = await postmortems(store)
    assert (item.key, item.created_by) == (key, "process:board")


FITS: dict[str, Any] = {
    "assignee": "postmortem",
    "subject_repo": None,
    "subject_type": None,
    "subject_ref": None,
    "key": "postmortem:bbbbbbbb",
    "fields": Jsonb({"kind": "postmortem", "incident": "bbbbbbbb"}),
    "created_by": "process:board",
}


@pytest.mark.parametrize(
    "change",
    [
        {"subject_type": "alert", "subject_ref": KEY.removeprefix("alert:")},
        {"key": "postmortem:cccccccc"},
        {"key": "finding:widget-press"},
        {"fields": Jsonb({"kind": "postmortem"})},
        {"fields": Jsonb({"kind": "postmortem", "incident": 7})},
        {"fields": Jsonb({"kind": "postmortem", "incident": "bbbbbbbb", "note": "hot"})},
    ],
    ids=["a subject", "another key", "no key of its own", "no incident", "a number", "a note"],
)
def test_the_item_names_an_incident_and_nothing_else(
    migrated: None, owner_url: str, change: dict[str, Any]
) -> None:
    with (
        pytest.raises(errors.CheckViolation, match="items_postmortem_on_incident"),
        psycopg.connect(owner_url) as owner,
    ):
        insert_stage_row(owner, "aaaaaaaa", **(FITS | change))


def test_an_incident_has_one_ever(migrated: None, owner_url: str) -> None:
    with psycopg.connect(owner_url, autocommit=True) as owner:
        insert_stage_row(owner, "aaaaaaaa", **FITS)
        owner.execute("UPDATE items SET closed_at = now(), resolution = 'done'")
        with pytest.raises(errors.UniqueViolation, match="items_postmortem_once"):
            insert_stage_row(owner, "cccccccc", **FITS)


# ---- the run ----


async def test_its_run_reads_the_incident_item_and_no_other(
    store: Store, conn: psycopg.Connection
) -> None:
    held = await held_page(store, conn)
    other = await page(store, BELT_GROUP)
    holder = as_run(held.id, INCIDENT_RUN, "incident")
    await call_as(store, holder, "add_timeline_entry", text="The fan had stopped.", kind="note")
    await call_as(
        store,
        AS_GATEWAY,
        "record_refusal",
        run=INCIDENT_RUN,
        capability="delete",
        reason="The press is stuck.",
    )
    await call_as(
        store,
        AS_GATEWAY,
        "record_grant",
        grant="press-restart-1",
        run=INCIDENT_RUN,
        capability="rollout-restart",
        target="widgets/deployment/press",
        justification="The press is stuck.",
        granted_by="policy",
        expires=(datetime.now(UTC) + timedelta(hours=1)).isoformat(),
    )
    await close_incident(store, held)

    run = await looks_back(store)
    assert (await call_as(store, run, "my_item"))["fields"]["incident"] == held.id
    shown = await call_as(store, run, "get_item", item_id=held.id)
    assert (shown["id"], shown["open"]) == (held.id, False)
    assert [entry["kind"] for entry in shown["timeline"]] == ["note", "close"]
    assert shown["result"]["summary"] == INCIDENT_CLOSE["summary"]
    [claimed] = shown["claims"]
    assert claimed["run"] == INCIDENT_RUN
    assert [entry["capability"] for entry in claimed["wanted"]] == ["delete"]
    assert [entry["capability"] for entry in claimed["grants"]] == ["rollout-restart"]

    for item_id in (other.id, incident_of(run), "zzzzzzzz"):
        with pytest.raises(ToolError, match="the incident item its own item names"):
            await call_as(store, run, "get_item", item_id=item_id)
    # An incident run has no such read, not even of its own item.
    await claim(store, conn, other.id, OTHER_RUN)
    with pytest.raises(ToolError, match="not a tool of this caller's tier"):
        await call_as(store, as_run(other.id, OTHER_RUN, "incident"), "get_item", item_id=other.id)


async def test_its_run_closes_with_the_issue_it_filed_and_writes_no_item(
    store: Store, conn: psycopg.Connection
) -> None:
    await close_incident(store, await held_page(store, conn))
    run = await looks_back(store)
    with pytest.raises(ToolError, match="a postmortem run writes no items"):
        await call_as(store, run, "create_item", item=DECISION, key=f"{KEY}:1")
    with pytest.raises(ToolError, match="not a postmortem run's"):
        await call_as(store, run, "write_work_item", repo=REPO, files=["press/config.yaml"])
    with pytest.raises(ToolError, match="a postmortem run does not release its item"):
        await call_as(store, run, "release_my_item", reason="not-live", not_before=later())
    with pytest.raises(ToolError, match="a postmortem run closes with a postmortem result"):
        await call_as(store, run, "close_my_item", result=RESULT)

    closed = await call_as(store, run, "close_my_item", result=CLOSE)
    assert closed["status"] == "closed"
    done = await store.get_item(OPERATOR, incident_of(run))
    assert done.resolution is Resolution.DONE
    assert done.result == CLOSE | {"wanted": [], "friction": []}
    # Its close writes nothing: no postmortem of a postmortem.
    assert await store.list_open(OPERATOR, include_deferred=True) == []


async def test_a_close_without_its_issue_leaves_the_item_open(
    store: Store, conn: psycopg.Connection
) -> None:
    await close_incident(store, await held_page(store, conn))
    run = await looks_back(store)
    for close, _ in REFUSED:
        with pytest.raises(ToolError):
            await call_as(store, run, "close_my_item", result=close)
    assert (await call_as(store, run, "my_item"))["open"]


# ---- the result's fields ----


REFUSED: list[tuple[dict[str, Any], str]] = [
    ({name: value for name, value in CLOSE.items() if name != "issue"}, "issue"),
    (CLOSE | {"issue": None}, "issue"),
    (CLOSE | {"issue": {"repo": REPO}}, "number"),
    (CLOSE | {"issue": {"number": 303}}, "repo"),
    (CLOSE | {"issue": FILED | {"number": 0}}, "number"),
    (CLOSE | {"issue": FILED | {"number": "303"}}, "number"),
    (CLOSE | {"issue": FILED | {"repo": "press"}}, "repo"),
    (CLOSE | {"issue": FILED | {"title": "Watch the fan"}}, "title"),
    ({name: value for name, value in CLOSE.items() if name != "summary"}, "summary"),
    (CLOSE | {"summary": "two\nlines"}, "summary"),
    (CLOSE | {"outcome": "resolved"}, "outcome"),
    (CLOSE | {"kind": "incident"}, "kind"),
]


@pytest.mark.parametrize(("close", "message"), REFUSED)
def test_a_postmortem_close_that_does_not_fit_is_refused(
    close: dict[str, Any], message: str
) -> None:
    with pytest.raises(ValidationError, match=message):
        PostmortemResult.model_validate(close)


def test_a_postmortem_close_fits_its_own_result_and_no_other() -> None:
    parsed = PostmortemResult.model_validate(CLOSE)
    assert (parsed.issue.repo, parsed.issue.number) == (REPO, 303)
    # Also one that leaves `kind` out.
    bare = {name: value for name, value in CLOSE.items() if name != "kind"}
    assert [name for name, model in STAGE_RESULTS.items() if fits(model, bare)] == ["postmortem"]


# ---- in the database ----


def test_the_postmortem_s_functions_are_nobody_s_to_call(migrated: None, owner_url: str) -> None:
    with psycopg.connect(owner_url) as owner:
        rows = owner.execute(
            "SELECT proname, prosecdef, proconfig, pg_get_userbyid(proowner), proacl::text "
            "FROM pg_proc WHERE pronamespace = 'public'::regnamespace AND proname IN "
            "('items_write_postmortem', 'items_post_postmortem') ORDER BY proname"
        ).fetchall()
    path = "search_path=pg_catalog, pg_temp"
    mine = "{board_owner=X/board_owner}"
    assert rows == [
        ("items_post_postmortem", True, [path, "lock_timeout=2s"], "board_owner", mine),
        ("items_write_postmortem", True, [path], "board_owner", mine),
    ]
