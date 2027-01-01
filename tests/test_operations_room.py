"""Incidents in the one Operations room (homelab#4822, migrations/0058_operations_room.sql): a
page and what ends it in the main timeline, everything between in the page's thread, and no room
made, over a real store, the hook's own app and a Matrix double.

Every alert, run, repo, room and text here is invented.
"""

from __future__ import annotations

import psycopg
import pytest
from helpers import DISPATCHER, OPERATOR
from matrix_double import FakeMatrix, Room, Sent
from prometheus_client import REGISTRY
from test_hook import INCIDENT_CLOSE, INCIDENT_RUN, KEY, as_run, call_as, claim, notify
from test_incident_fold import BELT, BELT_GROUP, fold, held_page, page
from test_incident_postmortem import CLOSE as POSTMORTEM_CLOSE
from test_incident_postmortem import looks_back

from factory_board import metrics
from factory_board.config import OperationsRoom
from factory_board.matrix import MatrixError
from factory_board.rooms import RoomSender
from factory_board.store import Caller, Pool, Resolution, Store, Tier

ALIAS = "#operations:example.test"
PILOT = "@pilot:example.test"
ROOM = "!operations"
SECOND_RUN = "20260101-incident-02"
THIRD_RUN = "20260101-incident-03"


@pytest.fixture
def store(pool: Pool) -> Store:
    """The board with Matrix configured."""
    return Store(pool, matrix=True)


@pytest.fixture
def matrix() -> FakeMatrix:
    """A Synapse with the Operations room, which the other bot made and the board is in."""
    double = FakeMatrix()
    double.rooms[ROOM] = Room("Operations", "", maker=PILOT)
    double.aliases[ALIAS] = ROOM
    return double


@pytest.fixture
def sender(store: Store, matrix: FakeMatrix) -> RoomSender:
    return RoomSender(store, matrix, OperationsRoom(ALIAS, PILOT))


def sent(matrix: FakeMatrix) -> list[Sent]:
    """What is in the Operations room, once it is sure that no other room was made."""
    assert list(matrix.rooms) == [ROOM]
    assert not {"create_room", "create_space", "add_to_space", "ensure_invited"} & {*matrix.calls}
    return matrix.rooms[ROOM].sent


def how(messages: list[Sent]) -> list[tuple[str, bool, str | None]]:
    """Each message's first word, whether it is a notice, and its thread."""
    return [(one.text.split(maxsplit=1)[0], one.notice, one.thread) for one in messages]


def kinds(conn: psycopg.Connection) -> list[tuple[str, str]]:
    return conn.execute("SELECT kind, event_kind FROM matrix_outbox ORDER BY id").fetchall()


def make_due(conn: psycopg.Connection) -> None:
    conn.execute("UPDATE matrix_outbox SET next_attempt_at = now()")


# ---- what goes where ----


async def test_each_post_of_an_incident_goes_to_its_place(
    store: Store, conn: psycopg.Connection, sender: RoomSender, matrix: FakeMatrix
) -> None:
    item = await held_page(store, conn)
    assert await notify(store, stage="incident") == "repeat"
    await store.release_claim(DISPATCHER, item.id, "stopped")
    conn.execute("UPDATE items SET not_before = now() WHERE id = %s", (item.id,))
    await claim(store, conn, item.id, SECOND_RUN)
    conn.execute(
        "UPDATE items SET claim_expires = now() - interval '1 minute' WHERE id = %s", (item.id,)
    )
    await store.expire_claims(DISPATCHER, OPERATOR.identity)
    conn.execute("UPDATE items SET not_before = now() WHERE id = %s", (item.id,))
    await claim(store, conn, item.id, THIRD_RUN)
    run = as_run(item.id, THIRD_RUN, "incident")
    await call_as(store, run, "close_my_item", result=INCIDENT_CLOSE | {"severity": "P1"})
    await call_as(store, await looks_back(store), "close_my_item", result=POSTMORTEM_CLOSE)
    assert await notify(store, "resolved", stage="incident") == "repeat"

    await sender.send_due()
    assert kinds(conn) == [
        ("page", "incident-start"),
        ("repeat", "incident-update"),
        ("run", "incident-update"),
        ("run", "incident-update"),
        ("run", "incident-close"),
        ("report", "incident-update"),
        ("postmortem", "incident-postmortem"),
        ("resolved", "incident-update"),
    ]
    messages = sent(matrix)
    start = messages[0].id
    assert how(messages) == [
        ("Page:", False, None),
        ("Alertmanager", True, start),
        ("Run", True, start),
        ("Run", True, start),
        ("Run", False, None),
        ("Incident", True, start),
        ("Postmortem", False, None),
        ("Resolved:", True, start),
    ]
    # Each says what it tells, and which incident it is about.
    assert [one.event for one in messages] == [
        {"kind": kind, "item": item.id} for _, kind in kinds(conn)
    ]
    # The rooms per group stay without one.
    assert conn.execute("SELECT room_id FROM matrix_rooms").fetchall() == [(None,), (None,)]


async def test_an_item_the_operator_closes_under_a_run_is_a_close(
    store: Store, conn: psycopg.Connection, sender: RoomSender, matrix: FakeMatrix
) -> None:
    item = await held_page(store, conn)
    await store.close_item(OPERATOR, item.id, Resolution.REJECTED, {"reason": "a private line"})
    await sender.send_due()
    assert kinds(conn)[1:] == [("run", "incident-close")]
    assert how(sent(matrix))[1:] == [("Run", False, None)]


async def test_a_second_page_of_a_group_starts_a_thread_of_its_own(
    store: Store, sender: RoomSender, matrix: FakeMatrix
) -> None:
    for _ in range(2):
        assert await notify(store) == "written"
        assert await notify(store) == "repeat"
        assert await notify(store, "resolved") == "closed"
        await sender.send_due()
    messages = sent(matrix)
    first, second = messages[0].id, messages[3].id
    assert how(messages) == [
        ("Page:", False, None),
        ("Alertmanager", True, first),
        ("Resolved:", True, first),
        ("Page:", False, None),
        ("Alertmanager", True, second),
        ("Resolved:", True, second),
    ]


async def test_a_folded_firing_and_its_resolve_land_in_the_incident_s_thread(
    store: Store, conn: psycopg.Connection, sender: RoomSender, matrix: FakeMatrix
) -> None:
    held = await held_page(store, conn)
    await page(store, BELT_GROUP)
    await fold(store, held.id, BELT)
    assert await notify(store, stage="incident", groupKey=BELT_GROUP) == "folded"
    assert await notify(store, "resolved", stage="incident", groupKey=BELT_GROUP) == "repeat"
    await sender.send_due()
    messages = sent(matrix)
    (incident,) = [one.id for one in messages if held.id in one.text and not one.notice]
    assert how([one for one in messages if one.notice]) == [
        ("Fired", True, incident),
        ("Resolved:", True, incident),
    ]
    # The incident's item, not the folded page's.
    update = {"kind": "incident-update", "item": held.id}
    assert [one.event for one in messages if one.notice] == [update, update]


async def test_a_folded_group_s_resolve_stays_with_the_page_its_firing_was_told_under(
    store: Store, conn: psycopg.Connection, sender: RoomSender, matrix: FakeMatrix
) -> None:
    held = await held_page(store, conn)
    await page(store, BELT_GROUP)
    await fold(store, held.id, BELT)
    assert await notify(store, stage="incident", groupKey=BELT_GROUP) == "folded"
    run = as_run(held.id, INCIDENT_RUN, "incident")
    await call_as(store, run, "close_my_item", result=INCIDENT_CLOSE)
    # The incident's group pages again before the folded one resolves.
    assert await notify(store, stage="incident") == "written"
    assert await notify(store, "resolved", stage="incident", groupKey=BELT_GROUP) == "repeat"
    await sender.send_due()
    messages = sent(matrix)
    (incident,) = [one.id for one in messages if one.text.endswith(f"Item {held.id} (incident)")]
    assert [one.thread for one in messages if one.text.startswith("Resolved:")] == [incident]


# ---- a page that is not in the room ----


async def test_a_thread_whose_page_was_never_sent_is_told_in_the_main_timeline(
    store: Store, conn: psycopg.Connection, sender: RoomSender, matrix: FakeMatrix
) -> None:
    assert await notify(store) == "written"
    conn.execute("UPDATE matrix_outbox SET created_at = now() - interval '25 hours'")
    assert await notify(store) == "repeat"
    await sender.send_due()
    assert how(sent(matrix)) == [("Alertmanager", True, None)]


async def test_a_page_told_in_its_group_s_room_heads_no_thread_and_its_room_is_left_alone(
    store: Store, conn: psycopg.Connection, sender: RoomSender, matrix: FakeMatrix
) -> None:
    assert await notify(store) == "written"
    # The setting is unset still.
    await RoomSender(store, matrix).send_due()
    (group,) = [room for room in matrix.rooms.values() if room.key == KEY]
    assert how(group.sent) == [("Page:", False, None)]
    before = conn.execute("SELECT key, room_id FROM matrix_rooms ORDER BY key").fetchall()
    calls = len(matrix.calls)

    assert await notify(store) == "repeat"
    await sender.send_due()
    assert how(matrix.rooms[ROOM].sent) == [("Alertmanager", True, None)]
    assert len(group.sent) == 1
    assert matrix.calls[calls:] == ["room_of", "joined_rooms", "maker_of", "send"]
    after = conn.execute("SELECT key, room_id FROM matrix_rooms ORDER BY key").fetchall()
    assert after == before


async def test_without_the_setting_every_post_is_plain_text_in_the_group_s_room(
    store: Store, matrix: FakeMatrix
) -> None:
    assert await notify(store) == "written"
    assert await notify(store) == "repeat"
    assert await notify(store, "resolved") == "closed"
    await RoomSender(store, matrix).send_due()
    (group,) = [room for room in matrix.rooms.values() if room.key == KEY]
    assert how(group.sent) == [
        ("Page:", False, None),
        ("Alertmanager", False, None),
        ("Resolved:", False, None),
    ]
    assert [one.event for one in group.sent] == [None, None, None]
    assert matrix.rooms[ROOM].sent == []
    assert "room_of" not in matrix.calls


async def test_a_post_from_before_the_migration_is_an_update_that_names_no_item(
    store: Store, conn: psycopg.Connection, sender: RoomSender, matrix: FakeMatrix
) -> None:
    assert await notify(store) == "written"
    # As 0058 leaves the rows it finds.
    conn.execute("UPDATE matrix_outbox SET page_item = NULL, event_kind = DEFAULT")
    await sender.send_due()
    assert how(sent(matrix)) == [("Page:", True, None)]
    assert [one.event for one in sent(matrix)] == [{"kind": "incident-update"}]


# ---- a room that is not right yet ----


@pytest.mark.parametrize(
    "reason",
    ["operations-room-missing", "operations-room-not-joined", "operations-room-wrong-maker"],
)
async def test_posts_wait_with_a_reason_until_the_room_is_right(
    store: Store, conn: psycopg.Connection, sender: RoomSender, matrix: FakeMatrix, reason: str
) -> None:
    room = matrix.rooms[ROOM]
    if reason == "operations-room-missing":
        matrix.aliases.clear()
    elif reason == "operations-room-not-joined":
        room.joined = False
    else:
        room.maker = "@mallory:example.test"
    assert await notify(store) == "written"
    assert await notify(store, groupKey=BELT_GROUP) == "written"
    await sender.send_due()
    assert sent(matrix) == []
    # The pass ended with the first: the other would have failed the same way.
    tries = conn.execute("SELECT attempts, last_error FROM matrix_outbox ORDER BY id").fetchall()
    assert tries == [(1, reason), (0, None)]
    stats = await store.outbox_stats(Caller(Tier.PROCESS, "process:metrics"))
    metrics.show_outbox(stats)
    pending = "factory_board_matrix_outbox_pending"
    assert REGISTRY.get_sample_value(pending, {"reason": reason}) == 1

    matrix.aliases[ALIAS] = ROOM
    room.joined, room.maker = True, PILOT
    make_due(conn)
    await sender.send_due()
    assert how(sent(matrix)) == [("Page:", False, None), ("Page:", False, None)]


async def test_a_page_whose_answer_was_lost_is_one_message_and_heads_its_thread(
    store: Store, conn: psycopg.Connection, sender: RoomSender, matrix: FakeMatrix
) -> None:
    matrix.lose["send"] = MatrixError("no answer", "timeout")
    assert await notify(store) == "written"
    assert await notify(store) == "repeat"
    await sender.send_due()
    make_due(conn)
    await sender.send_due()
    messages = sent(matrix)
    assert how(messages) == [("Page:", False, None), ("Alertmanager", True, messages[0].id)]


async def test_a_refused_send_makes_no_room(
    store: Store, conn: psycopg.Connection, sender: RoomSender, matrix: FakeMatrix
) -> None:
    matrix.refuse["send"] = MatrixError("no", "M_FORBIDDEN", 403)
    assert await notify(store) == "written"
    await sender.send_due()
    assert sent(matrix) == []
    assert conn.execute("SELECT last_error FROM matrix_outbox").fetchall() == [("M_FORBIDDEN",)]
