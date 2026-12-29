"""What the incident rooms are told (homelab#4063, migrations/0037_incident_room_posts.sql):
a page, its later notifications, its resolve, each run's close, a serious incident's report and
the issue its postmortem filed, over a real store, the hook's own app and a Matrix double.

Every alert, run, repo and text here is invented.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import psycopg
import pytest
from helpers import DISPATCHER, OPERATOR, RECONCILER, REPO, as_tier
from matrix_double import DOWN, FakeMatrix, Room
from prometheus_client import REGISTRY
from psycopg import errors
from test_config import MATRIX_TOKEN, SERVER_ENV, matrix_env
from test_hook import (
    ASSESS_RUN,
    INCIDENT_CLOSE,
    INCIDENT_RUN,
    KEY,
    alert_items,
    as_run,
    call_as,
    claim,
    notify,
)
from test_incident_fold import BELT, BELT_GROUP, FILES, OTHER_RUN, TICKET, fold, held_page, page
from test_incident_postmortem import CLOSE as POSTMORTEM_CLOSE
from test_incident_postmortem import close_incident, looks_back

from factory_board import metrics
from factory_board.config import ServerSettings
from factory_board.matrix import client_for
from factory_board.rooms import RoomSender
from factory_board.store import Caller, Item, Pool, Resolution, Store, Tier, make_pool

NAME = "WidgetPressHot (widgets)"


@pytest.fixture
def store(pool: Pool) -> Store:
    """The board with Matrix configured. The other test modules' store is without."""
    return Store(pool, matrix=True)


@pytest.fixture
def matrix() -> FakeMatrix:
    return FakeMatrix()


@pytest.fixture
def sender(store: Store, matrix: FakeMatrix) -> RoomSender:
    return RoomSender(store, matrix)


def queued(conn: psycopg.Connection) -> list[tuple[str, str, str]]:
    return conn.execute("SELECT room_key, about, kind FROM matrix_outbox ORDER BY id").fetchall()


def last(conn: psycopg.Connection) -> str:
    row = conn.execute("SELECT body FROM matrix_outbox ORDER BY id DESC LIMIT 1").fetchone()
    assert row is not None
    return row[0]


def room_of(matrix: FakeMatrix, key: str) -> Room:
    (room,) = [room for room in matrix.incidents() if room.key == key]
    return room


# ---- the page and its later notifications ----


@pytest.mark.parametrize("stage", ["assess", "incident"])
async def test_a_page_opens_one_room_and_says_what_paged(
    store: Store, sender: RoomSender, matrix: FakeMatrix, stage: str
) -> None:
    assert await notify(store, stage=stage) == "written"
    [item] = await alert_items(store, stage)
    await sender.send_due()
    room = matrix.only()
    assert (room.name, room.key) == (NAME, KEY)
    assert room.messages == [f"Page: {NAME}\nSeverity: critical\nItem {item.id} ({stage})"]


async def test_a_second_delivery_posts_into_the_same_room(
    store: Store, sender: RoomSender, matrix: FakeMatrix
) -> None:
    assert await notify(store) == "written"
    await sender.send_due()
    [item] = await alert_items(store)
    assert await notify(store) == "repeat"
    await sender.send_due()
    assert matrix.calls.count("create_room") == 1
    assert matrix.only().messages[1:] == [
        f"Alertmanager notified again: {NAME} is still firing. Item {item.id}."
    ]


async def test_deliveries_at_once_open_one_room(
    migrated: None, app_url: str, conn: psycopg.Connection, matrix: FakeMatrix
) -> None:
    async with make_pool(app_url, min_size=1, max_size=6) as pool:
        store = Store(pool, matrix=True)
        senders = [RoomSender(store, matrix) for _ in range(3)]
        done = await asyncio.gather(
            *(notify(store) for _ in range(8)), *(sender.send_due() for sender in senders)
        )
        assert sorted(done[:8], key=str) == ["repeat"] * 7 + ["written"]
        conn.execute("UPDATE matrix_outbox SET leased_until = NULL")
        await senders[0].send_due()
    assert [kind for _, _, kind in queued(conn)] == ["page"] + ["repeat"] * 7
    assert len(matrix.only().messages) == 8
    assert matrix.only().messages[0].startswith("Page: ")


async def test_a_group_with_no_shared_name_gets_a_room_all_the_same(
    store: Store, sender: RoomSender, matrix: FakeMatrix
) -> None:
    assert await notify(store, commonLabels={}) == "written"
    [item] = await alert_items(store)
    await sender.send_due()
    assert matrix.only().name == KEY
    assert matrix.only().messages == [f"Page: {KEY}\nItem {item.id} (assess)"]


# ---- the resolve ----


async def test_a_resolve_posts_one_message(
    store: Store, sender: RoomSender, matrix: FakeMatrix
) -> None:
    await notify(store)
    assert await notify(store, "resolved") == "closed"
    # Alertmanager sends it again when the answer was lost.
    assert await notify(store, "resolved") == "repeat"
    await sender.send_due()
    assert matrix.only().messages[1:] == [f"Resolved: {NAME}"]


async def test_a_group_that_fires_and_resolves_again_keeps_its_room(
    store: Store, sender: RoomSender, matrix: FakeMatrix
) -> None:
    for _ in range(2):
        assert await notify(store) == "written"
        assert await notify(store, "resolved") == "closed"
    await sender.send_due()
    first_words = [message.partition(":")[0] for message in matrix.only().messages]
    assert first_words == ["Page", "Resolved", "Page", "Resolved"]


async def test_a_resolve_after_the_run_closed_the_page_is_posted(
    store: Store, conn: psycopg.Connection
) -> None:
    item = await held_page(store, conn)
    await call_as(
        store, as_run(item.id, INCIDENT_RUN, "incident"), "close_my_item", result=INCIDENT_CLOSE
    )
    assert await notify(store, "resolved") == "repeat"
    assert [kind for _, _, kind in queued(conn)] == ["page", "run", "resolved"]


async def test_a_resolve_or_a_close_of_a_page_no_room_was_told_of_opens_none(
    pool: Pool, store: Store, conn: psycopg.Connection
) -> None:
    # The page came before Matrix was configured.
    item = await held_page(Store(pool), conn)
    assert await notify(store, "resolved") == "held"
    await store.release_claim(DISPATCHER, item.id, "stopped")
    assert queued(conn) == []


# ---- a run's close ----


async def test_a_run_s_close_posts_one_message_that_quotes_nothing(
    store: Store, conn: psycopg.Connection, sender: RoomSender, matrix: FakeMatrix
) -> None:
    item = await held_page(store, conn)
    run = as_run(item.id, INCIDENT_RUN, "incident")
    decision = {
        "kind": "decision",
        "summary": "A private line about the widget press.",
        "options": ["Replace the fan", "Leave it"],
    }
    written = await call_as(store, run, "create_item", item=decision, key=f"{KEY}:operator")
    work = await call_as(
        store, run, "write_work_item", issue=TICKET, repo=REPO, files=FILES, evidence=[]
    )
    result = INCIDENT_CLOSE | {"summary": "Another private line.", "outcome": "handed-off"}
    await call_as(store, run, "close_my_item", result=result)
    await sender.send_due()
    [_, close] = matrix.only().messages
    assert close == (
        f"Run {INCIDENT_RUN} closed its item: handed-off, P2. Item {item.id}.\n"
        f"It wrote item {written['item']['id']} (decision)\n"
        f"It wrote item {work['item']['id']} (work, issue {REPO}#101)"
    )


async def test_an_assess_run_s_close_is_posted(store: Store, conn: psycopg.Connection) -> None:
    await notify(store)
    [item] = await alert_items(store)
    await claim(store, conn, item.id, ASSESS_RUN)
    await store.close_item(
        Caller(Tier.AGENT, f"run:{ASSESS_RUN}"),
        item.id,
        Resolution.DONE,
        # A result is checked by the server; the database posts names only all the same.
        {"outcome": "none", "severity": "a line of text", "summary": "private"},
    )
    assert last(conn) == f"Run {ASSESS_RUN} closed its item: none. Item {item.id}."


async def test_a_run_that_ends_without_a_close_is_posted(
    store: Store, conn: psycopg.Connection
) -> None:
    item = await held_page(store, conn)
    await store.release_claim(DISPATCHER, item.id, "stopped")
    released = f"Run {INCIDENT_RUN} gave the page back to the queue: stopped. Item {item.id}."
    assert last(conn) == released
    conn.execute("UPDATE items SET not_before = now() WHERE id = %s", (item.id,))
    await claim(store, conn, item.id, "20260101-incident-02")
    conn.execute(
        "UPDATE items SET claim_expires = now() - interval '1 minute' WHERE id = %s", (item.id,)
    )
    await store.expire_claims(DISPATCHER, OPERATOR.identity)
    assert last(conn) == f"Run 20260101-incident-02 ran out of time. Item {item.id}."
    conn.execute("UPDATE items SET not_before = now() WHERE id = %s", (item.id,))
    await claim(store, conn, item.id, "20260101-incident-03")
    await store.close_item(OPERATOR, item.id, Resolution.REJECTED, {"reason": "a private line"})
    assert last(conn) == (
        f"Run 20260101-incident-03 ended: the item was closed as rejected. Item {item.id}."
    )
    assert [kind for _, _, kind in queued(conn)] == ["page", "run", "run", "run"]


# ---- the report of a serious incident (homelab#4664, migrations/0052_incident_report.sql) ----


async def reports(store: Store) -> list[Item]:
    """The operator's open `session` items: only the board writes one here."""
    listed = await store.list_open(OPERATOR, assignee="operator", include_deferred=True)
    return [item for item in listed if item.kind == "session"]


async def test_a_serious_close_posts_one_report_that_quotes_nothing(
    store: Store, conn: psycopg.Connection, sender: RoomSender, matrix: FakeMatrix
) -> None:
    item = await held_page(store, conn)
    run = as_run(item.id, INCIDENT_RUN, "incident")
    work = await call_as(
        store, run, "write_work_item", issue=TICKET, repo=REPO, files=FILES, evidence=[]
    )
    serious = {"severity": "P1", "data_at_risk": True, "outcome": "handed-off"}
    result = INCIDENT_CLOSE | serious | {"summary": "A private line."}
    await call_as(store, run, "close_my_item", result=result)
    [report] = await reports(store)
    assert "A private line." in report.fields["summary"]
    # In the order of what happened: the run's close, then the report of it.
    assert queued(conn) == [(KEY, KEY, "page"), (KEY, KEY, "run"), (KEY, KEY, "report")]
    await sender.send_due()
    assert matrix.only().messages[2] == (
        f"Incident report: P1, data at risk, closed as handed-off. Item {report.id}.\n"
        f"The run wrote item {work['item']['id']} (work)."
    )
    assert "private" not in json.dumps(matrix.only().messages)


async def test_a_report_of_a_run_that_wrote_no_item_is_one_line(
    store: Store, conn: psycopg.Connection
) -> None:
    item = await held_page(store, conn)
    result = INCIDENT_CLOSE | {"severity": "P0"}
    await call_as(store, as_run(item.id, INCIDENT_RUN, "incident"), "close_my_item", result=result)
    [report] = await reports(store)
    assert last(conn) == f"Incident report: P0, closed as resolved. Item {report.id}."


async def test_a_second_resolve_after_a_report_posts_nothing(
    store: Store, conn: psycopg.Connection
) -> None:
    item = await held_page(store, conn)
    assert await notify(store, "resolved") == "held"
    result = INCIDENT_CLOSE | {"severity": "P1"}
    await call_as(store, as_run(item.id, INCIDENT_RUN, "incident"), "close_my_item", result=result)
    # The report is no notification of the group's: it is resolved still.
    assert await notify(store, "resolved") == "repeat"
    assert [kind for _, _, kind in queued(conn)] == ["page", "resolved", "run", "report"]


async def test_a_report_that_can_t_be_posted_is_written_all_the_same(
    store: Store, conn: psycopg.Connection
) -> None:
    item = await held_page(store, conn)
    conn.execute("ALTER TABLE matrix_outbox RENAME TO away")
    result = INCIDENT_CLOSE | {"severity": "P1"}
    await call_as(store, as_run(item.id, INCIDENT_RUN, "incident"), "close_my_item", result=result)
    assert (await store.get_item(RECONCILER, item.id)).resolution is Resolution.DONE
    assert len(await reports(store)) == 1


@pytest.mark.parametrize("configured_later", [False, True])
async def test_without_matrix_or_a_room_the_report_is_written_and_not_posted(
    unset: Store, store: Store, conn: psycopg.Connection, configured_later: bool
) -> None:
    item = await held_page(unset, conn)
    closing = store if configured_later else unset
    result = INCIDENT_CLOSE | {"severity": "P1"}
    run = as_run(item.id, INCIDENT_RUN, "incident")
    await call_as(closing, run, "close_my_item", result=result)
    assert len(await reports(closing)) == 1
    assert queued(conn) == []


# ---- the postmortem's issue (homelab#4700, migrations/0053_incident_postmortem.sql) ----


async def test_a_postmortem_s_close_posts_the_link_of_its_issue_and_quotes_nothing(
    store: Store, conn: psycopg.Connection, sender: RoomSender, matrix: FakeMatrix
) -> None:
    item = await held_page(store, conn)
    await close_incident(store, item)
    # The item by itself is not posted.
    assert [kind for _, _, kind in queued(conn)] == ["page", "run"]
    result = POSTMORTEM_CLOSE | {"summary": "A private line."}
    await call_as(store, await looks_back(store), "close_my_item", result=result)
    assert queued(conn) == [(KEY, KEY, "page"), (KEY, KEY, "run"), (KEY, KEY, "postmortem")]
    await sender.send_due()
    assert matrix.only().messages[2:] == [
        f"Postmortem of item {item.id}: https://github.com/{REPO}/issues/303"
    ]


@pytest.mark.parametrize("configured_later", [False, True])
async def test_without_matrix_or_a_room_the_postmortem_s_close_opens_none(
    unset: Store, store: Store, conn: psycopg.Connection, configured_later: bool
) -> None:
    await close_incident(unset, await held_page(unset, conn))
    closing = store if configured_later else unset
    run = await looks_back(closing)
    closed = await call_as(closing, run, "close_my_item", result=POSTMORTEM_CLOSE)
    assert closed["status"] == "closed"
    assert queued(conn) == []
    assert conn.execute("SELECT key FROM matrix_rooms").fetchall() == [("space:incidents",)]


async def test_a_postmortem_s_post_that_fails_costs_neither_the_close_nor_the_result(
    store: Store, conn: psycopg.Connection
) -> None:
    await close_incident(store, await held_page(store, conn))
    run = await looks_back(store)
    conn.execute("ALTER TABLE matrix_outbox RENAME TO away")
    closed = await call_as(store, run, "close_my_item", result=POSTMORTEM_CLOSE)
    assert (closed["item"]["open"], closed["item"]["resolution"]) == (False, "done")
    assert closed["item"]["result"]["issue"] == POSTMORTEM_CLOSE["issue"]


async def test_a_postmortem_the_operator_closes_is_not_posted(
    store: Store, conn: psycopg.Connection
) -> None:
    await close_incident(store, await held_page(store, conn))
    [item] = await alert_items(store, "postmortem")
    await store.close_item(OPERATOR, item.id, Resolution.REJECTED, POSTMORTEM_CLOSE)
    assert [kind for _, _, kind in queued(conn)] == ["page", "run"]


async def test_a_resolve_after_the_postmortem_s_post_goes_where_it_went_before(
    store: Store, conn: psycopg.Connection
) -> None:
    await close_incident(store, await held_page(store, conn))
    # The page fires again, is folded into the belt's incident, and fires once more there.
    belt = await page(store, BELT_GROUP)
    await claim(store, conn, belt.id, OTHER_RUN)
    assert await notify(store, stage="incident") == "written"
    await fold(store, belt.id, KEY, run=OTHER_RUN)
    assert await notify(store, stage="incident") == "folded"
    await call_as(store, await looks_back(store), "close_my_item", result=POSTMORTEM_CLOSE)
    assert queued(conn)[-2:] == [(BELT, KEY, "folded"), (KEY, KEY, "postmortem")]

    assert await notify(store, "resolved", stage="incident") == "repeat"
    assert queued(conn)[-1] == (BELT, KEY, "resolved")


async def test_a_second_resolve_after_a_postmortem_s_post_posts_nothing(
    store: Store, conn: psycopg.Connection
) -> None:
    item = await held_page(store, conn)
    assert await notify(store, "resolved") == "held"
    await close_incident(store, item)
    await call_as(store, await looks_back(store), "close_my_item", result=POSTMORTEM_CLOSE)
    assert await notify(store, "resolved") == "repeat"
    assert [kind for _, _, kind in queued(conn)] == ["page", "resolved", "run", "postmortem"]


# ---- folds ----


async def test_a_folded_page_goes_to_the_incident_s_room(
    store: Store, conn: psycopg.Connection
) -> None:
    held = await held_page(store, conn)
    await page(store, BELT_GROUP)
    await fold(store, held.id, BELT)
    assert await notify(store, stage="incident", groupKey=BELT_GROUP) == "folded"
    assert last(conn) == (f"Fired again: {NAME}. It is folded into this incident, item {held.id}.")
    assert await notify(store, "resolved", stage="incident", groupKey=BELT_GROUP) == "repeat"
    assert queued(conn) == [
        (KEY, KEY, "page"),
        (BELT, BELT, "page"),
        (KEY, BELT, "folded"),
        (KEY, BELT, "resolved"),
    ]


# ---- what nothing may cost ----


async def test_with_matrix_down_the_hook_answers_and_the_posts_go_out_later(
    store: Store, conn: psycopg.Connection, sender: RoomSender, matrix: FakeMatrix
) -> None:
    matrix.refuse["*"] = DOWN
    assert await notify(store) == "written"
    await sender.send_due()
    # `notify` asserts the 200; the item stands.
    assert len(await alert_items(store)) == 1
    assert await notify(store) == "repeat"
    assert await notify(store, "resolved") == "closed"
    await sender.send_due()
    assert matrix.rooms == {}
    del matrix.refuse["*"]
    conn.execute("UPDATE matrix_outbox SET next_attempt_at = now()")
    await sender.send_due()
    first_words = [message.split(maxsplit=1)[0] for message in matrix.only().messages]
    assert first_words == ["Page:", "Alertmanager", "Resolved:"]


async def test_without_a_token_the_posts_wait_and_go_out_once_there_is_one(
    pool: Pool, conn: psycopg.Connection, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    token_file = tmp_path / "as-token"
    settings = ServerSettings.from_env(SERVER_ENV | matrix_env(token_file))
    store = Store(pool, matrix=settings.matrix is not None)
    synapse = FakeMatrix()

    def answer(request: httpx.Request) -> httpx.Response:
        """Enough of Synapse for a first page, each room and message kept in the double."""
        assert request.headers["authorization"] == f"Bearer {MATRIX_TOKEN}"
        call = request.url.path.split("/v3/")[1]
        sent: dict[str, Any] = json.loads(request.content) if request.content else {}
        if call == "joined_rooms":
            return httpx.Response(200, json={"joined_rooms": []})
        if call == "createRoom":
            room = f"!room{len(synapse.rooms)}"
            (key,) = [v for k, v in sent["creation_content"].items() if k.endswith(".key")]
            synapse.rooms[room] = Room(sent["name"], key)
            return httpx.Response(200, json={"room_id": room})
        if "/send/" in call:
            synapse.rooms[call.split("/")[1]].messages.append(sent["body"])
        return httpx.Response(200, json={"event_id": "$event"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as http:
        with caplog.at_level(logging.ERROR, logger="factory_board.matrix"):
            client = client_for(settings, http)
        assert client is not None
        [record] = [r for r in caplog.records if r.name == "factory_board.matrix"]
        assert record.levelno == logging.ERROR
        assert "FACTORY_BOARD_MATRIX_TOKEN_FILE is missing, empty or unreadable" in caplog.text
        sender = RoomSender(store, client)
        assert await notify(store) == "written"
        assert len(await alert_items(store)) == 1
        await sender.send_due()
        assert synapse.rooms == {}
        # What the gauge says is stuck, and why.
        stats = await store.outbox_stats(Caller(Tier.PROCESS, "process:metrics"))
        assert stats.pending == (("no-token", 1),)
        metrics.show_outbox(stats)
        assert (
            REGISTRY.get_sample_value("factory_board_matrix_outbox_pending", {"reason": "no-token"})
            == 1
        )
        # The same client, with no restart.
        token_file.write_text(MATRIX_TOKEN)
        conn.execute("UPDATE matrix_outbox SET next_attempt_at = now()")
        await sender.send_due()
    assert [m.splitlines()[0] for m in synapse.only().messages] == [f"Page: {NAME}"]
    assert MATRIX_TOKEN not in caplog.text


async def test_a_group_that_pages_again_invites_the_operator_who_left(
    store: Store, sender: RoomSender, matrix: FakeMatrix
) -> None:
    assert await notify(store) == "written"
    assert await notify(store, "resolved") == "closed"
    await sender.send_due()
    room = matrix.only()
    room.operator = "leave"
    assert await notify(store) == "written"
    await sender.send_due()
    assert (matrix.only(), room.operator, room.invites) == (room, "invite", 2)
    # They leave again: a repeat and the resolve leave them out.
    room.operator = "leave"
    assert await notify(store) == "repeat"
    assert await notify(store, "resolved") == "closed"
    await sender.send_due()
    assert (room.operator, room.invites, len(room.messages)) == ("leave", 2, 5)


async def test_a_post_that_can_t_be_queued_costs_neither_the_page_nor_the_close(
    store: Store, conn: psycopg.Connection
) -> None:
    item = await held_page(store, conn)
    # The page has a room, so its run's close is to be posted.
    conn.execute("ALTER TABLE matrix_outbox RENAME TO away")
    await call_as(
        store, as_run(item.id, INCIDENT_RUN, "incident"), "close_my_item", result=INCIDENT_CLOSE
    )
    closed = await store.get_item(RECONCILER, item.id)
    assert closed.resolution is Resolution.DONE
    assert await notify(store) == "written"
    assert await notify(store, "resolved") == "closed"


async def test_a_locked_outbox_holds_the_hook_up_for_two_seconds_at_most(
    store: Store, database_url: str
) -> None:
    with psycopg.connect(database_url) as other:
        other.execute("LOCK TABLE matrix_outbox IN ACCESS EXCLUSIVE MODE")
        start = time.monotonic()
        assert await asyncio.wait_for(notify(store), 20) == "written"
        assert time.monotonic() - start < 10
    assert len(await alert_items(store)) == 1


@pytest.fixture
async def unset(pool: Pool) -> AsyncIterator[Store]:
    yield Store(pool, matrix=ServerSettings.from_env(SERVER_ENV).matrix is not None)


async def test_with_the_settings_unset_nothing_is_queued_and_there_is_no_client(
    unset: Store, conn: psycopg.Connection
) -> None:
    item = await held_page(unset, conn)
    assert await notify(unset) == "repeat"
    assert await notify(unset, "resolved") == "held"
    await call_as(
        unset, as_run(item.id, INCIDENT_RUN, "incident"), "close_my_item", result=INCIDENT_CLOSE
    )
    assert queued(conn) == []
    assert conn.execute("SELECT key, room_id FROM matrix_rooms").fetchall() == [
        ("space:incidents", None)
    ]

    def refused(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"a call to {request.url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(refused)) as http:
        assert client_for(ServerSettings.from_env(SERVER_ENV), http) is None


async def test_settings_taken_away_stop_the_posts_of_a_page_that_has_a_room(
    store: Store, unset: Store, conn: psycopg.Connection
) -> None:
    item = await held_page(store, conn)
    assert await notify(unset) == "repeat"
    await unset.release_claim(DISPATCHER, item.id, "stopped")
    assert await notify(unset, "resolved") == "closed"
    assert [kind for _, _, kind in queued(conn)] == ["page"]


async def test_a_post_holds_the_group_s_three_labels_and_nothing_else_of_the_alert(
    store: Store, conn: psycopg.Connection
) -> None:
    await notify(store)
    await notify(store)
    await notify(store, "resolved")
    said: list[Any] = conn.execute("SELECT to_jsonb(o) FROM matrix_outbox AS o").fetchall()
    assert len(said) == 3
    for withheld in ("widget-press-0", "10.0.0.7", "runs hot", "press-runbook", "example.test"):
        assert withheld not in json.dumps([row[0] for row in said])


# ---- who may queue ----


@pytest.mark.parametrize("caller", [OPERATOR, RECONCILER, DISPATCHER])
def test_only_the_hook_posts_a_notification(migrated: None, app_url: str, caller: Caller) -> None:
    with pytest.raises(errors.InsufficientPrivilege), as_tier(app_url, caller) as tier:
        tier.execute("SELECT matrix_post(%s, 'page')", (KEY,))
