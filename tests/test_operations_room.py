"""The one Operations room, over a real store, the hook's own app and a Matrix double.

Incidents (homelab#4822, migrations/0058_operations_room.sql): a page and what ends it in the main
timeline, everything between in the page's thread, and no room made. Decisions (homelab#4901,
migrations/0060_operations_decisions.sql): each in the main timeline once it can be acted on, and
its close in its thread. Answers (migrations/0063_operations_answers.sql): what the operator writes
there closes a decision, once, and nothing else anybody writes does anything. Proposed answers
(homelab#4969, migrations/0064_operations_proposals.sql): a session's draft is posted and changes
nothing, and the operator's yes to that post records it.

Every alert, run, repo, room, decision and text here is invented.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
import pytest
from fastmcp.exceptions import ToolError
from helpers import (
    DISPATCHER,
    NIGHTLY,
    OPERATOR,
    RECONCILER,
    REPO,
    RUN,
    SESSION,
    issue,
    manual,
)
from matrix_double import FakeMatrix, Room, Sent
from prometheus_client import REGISTRY
from test_config import OPERATIONS_ENV, SERVER_ENV, matrix_env
from test_hook import INCIDENT_CLOSE, INCIDENT_RUN, KEY, as_run, call_as, claim, notify
from test_incident_fold import BELT, BELT_GROUP, fold, held_page, page
from test_incident_postmortem import CLOSE as POSTMORTEM_CLOSE
from test_incident_postmortem import looks_back

from factory_board import metrics
from factory_board.answers import RoomReader, reader_for
from factory_board.auth import Identity
from factory_board.config import OperationsRoom, ServerSettings
from factory_board.matrix import MatrixError
from factory_board.rooms import CALLER, ERROR_SECONDS, RoomSender
from factory_board.server import Verbs
from factory_board.store import (
    Caller,
    InvalidItem,
    NewItem,
    NotPermitted,
    Pool,
    Resolution,
    RunToken,
    Store,
    Tier,
)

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


# ---- decisions ----

AHEAD = datetime.now(UTC) + timedelta(days=30)
SUMMARY = "The press runs hot."
OPTIONS = ["cool it", "leave it"]


async def ask(
    store: Store,
    number: int = 101,
    *,
    by: Caller = SESSION,
    held_by: str = OPERATOR.identity,
    after: tuple[str, ...] = (),
    not_before: datetime | None = None,
    key: str | None = None,
    **fields: Any,
) -> str:
    """Write a decision about a made-up issue, or under `key` about none. Its ID."""
    created = await store.create_item(
        by,
        NewItem(
            assignee="operator",
            kind="decision",
            subject=issue(number) if key is None else None,
            key=key,
            fields={"kind": "decision", "summary": SUMMARY, "options": OPTIONS} | fields,
            claimed_by=held_by,
            after=after,
            not_before=not_before,
        ),
    )
    assert not created.existing
    return created.item.id


def asked(item: str, number: int = 101) -> str:
    """What the room is told of a decision `ask` wrote."""
    return f"Decision {item} about issue {REPO}#{number}\n{SUMMARY}\n1. cool it\n2. leave it"


def count_of(said: str) -> str:
    return f"Decisions are posted here from now on. {said}"


def told(matrix: FakeMatrix) -> list[str]:
    return [one.text for one in sent(matrix)]


async def test_a_decision_is_posted_once_with_its_options_and_the_recommended_one(
    store: Store, sender: RoomSender, matrix: FakeMatrix
) -> None:
    await sender.send_due()
    # Nothing was open when the posts began, so there is no count to give.
    assert sent(matrix) == []
    item = await ask(store, recommended=2, recommended_reason="It cools by itself.")
    await sender.send_due()
    await sender.send_due()
    # A new process, which knows only what the database holds.
    await RoomSender(store, matrix, OperationsRoom(ALIAS, PILOT)).send_due()
    (message,) = sent(matrix)
    assert message.text == asked(item) + " (recommended: It cools by itself.)"
    assert (message.notice, message.thread) == (False, None)
    assert message.event == {"kind": "decision", "item": item}


async def test_a_decision_with_no_recommendation_and_no_issue_is_posted_plain(
    store: Store, sender: RoomSender, matrix: FakeMatrix
) -> None:
    await sender.send_due()
    first = await ask(store)
    second = await ask(store, key="finding:widget-press-hot")
    await sender.send_due()
    about = asked(second).replace(f"issue {REPO}#101", "finding:widget-press-hot")
    assert told(matrix) == [asked(first), about]


async def test_the_longest_decision_fits_a_post(
    store: Store, sender: RoomSender, matrix: FakeMatrix
) -> None:
    await sender.send_due()
    options = [f"{number}{'x' * 499}" for number in range(10)]
    await ask(
        store, summary="s" * 500, options=options, recommended=10, recommended_reason="r" * 500
    )
    await sender.send_due()
    (text,) = told(matrix)
    assert all(option in text for option in options)
    assert text.endswith(f"(recommended: {'r' * 500})")


async def test_a_waiting_decision_is_posted_once_it_can_be_acted_on(
    store: Store, sender: RoomSender, matrix: FakeMatrix
) -> None:
    await sender.send_due()
    step = (await store.create_item(SESSION, manual(102))).item.id
    item = await ask(store, after=(step,))
    await sender.send_due()
    assert sent(matrix) == []
    await store.close_item(OPERATOR, step, Resolution.DONE)
    await sender.send_due()
    await sender.send_due()
    assert told(matrix) == [asked(item)]


async def test_a_deferred_decision_is_posted_once_it_is_due(
    store: Store, conn: psycopg.Connection, sender: RoomSender, matrix: FakeMatrix
) -> None:
    await sender.send_due()
    item = await ask(store, not_before=AHEAD)
    await sender.send_due()
    assert sent(matrix) == []
    conn.execute("UPDATE items SET not_before = now() WHERE id = %s", (item,))
    await sender.send_due()
    assert told(matrix) == [asked(item)]
    # Put off after it was posted: it is not posted again.
    await store.set_not_before(OPERATOR, item, AHEAD)
    await sender.send_due()
    conn.execute("UPDATE items SET not_before = now() WHERE id = %s", (item,))
    await sender.send_due()
    assert told(matrix) == [asked(item)]


async def test_what_the_operator_can_t_answer_is_not_posted(
    store: Store, sender: RoomSender, matrix: FakeMatrix
) -> None:
    await sender.send_due()
    # `answer` is refused on an item a process holds.
    await ask(store, by=NIGHTLY, held_by=NIGHTLY.identity, key="finding:widget-press-hot")
    await store.create_item(SESSION, manual())
    await sender.send_due()
    assert sent(matrix) == []


async def test_the_decisions_already_open_give_one_count_and_no_post(
    store: Store, conn: psycopg.Connection, sender: RoomSender, matrix: FakeMatrix
) -> None:
    first, second = await ask(store, 101), await ask(store, 102)
    deferred = await ask(store, 103, not_before=AHEAD)
    gone = await ask(store, 104)
    await store.close_item(OPERATOR, gone, Resolution.REJECTED, {"reason": "no"})
    await sender.send_due()
    await sender.send_due()
    (count,) = sent(matrix)
    assert count.text == count_of("2 were open already and have no posts of their own.")
    assert (count.notice, count.thread, count.event) == (False, None, {"kind": "decision"})

    # One written later, and the one that comes due later, are posted.
    later = await ask(store, 105)
    await sender.send_due()
    conn.execute("UPDATE items SET not_before = now() WHERE id = %s", (deferred,))
    # What was never posted closes without a word.
    for item in (first, second):
        await store.close_item(OPERATOR, item, Resolution.ANSWERED, {"answer": "sell the press"})
    await sender.send_due()
    assert told(matrix)[1:] == [asked(later, 105), asked(deferred, 103)]


async def test_a_count_the_room_never_got_is_taken_again(
    store: Store, conn: psycopg.Connection, sender: RoomSender, matrix: FakeMatrix
) -> None:
    """The setting may be there days before the room is."""
    matrix.aliases.clear()
    await ask(store, 101)
    await sender.send_due()
    await ask(store, 102)
    await sender.send_due()
    conn.execute("UPDATE matrix_outbox SET created_at = now() - interval '25 hours'")
    await sender.send_due()
    matrix.aliases[ALIAS] = ROOM
    await sender.send_due()
    assert told(matrix) == [count_of("2 were open already and have no posts of their own.")]


async def test_a_count_taken_again_with_nothing_open_takes_no_later_decision_in(
    store: Store, conn: psycopg.Connection, sender: RoomSender, matrix: FakeMatrix
) -> None:
    matrix.aliases.clear()
    gone = await ask(store, 101)
    await sender.send_due()
    await store.close_item(OPERATOR, gone, Resolution.ANSWERED, {"answer": "sell the press"})
    conn.execute("UPDATE matrix_outbox SET created_at = now() - interval '25 hours'")
    await sender.send_due()
    matrix.aliases[ALIAS] = ROOM
    await sender.send_due()
    assert sent(matrix) == []
    later = await ask(store, 102)
    await sender.send_due()
    assert told(matrix) == [asked(later, 102)]


async def test_one_decision_already_open_is_counted_as_one(
    store: Store, sender: RoomSender, matrix: FakeMatrix
) -> None:
    await ask(store)
    await sender.send_due()
    assert told(matrix) == [count_of("1 was open already and has no post of its own.")]


async def test_a_decision_whose_post_was_given_up_is_posted_while_it_is_open(
    store: Store, conn: psycopg.Connection, sender: RoomSender, matrix: FakeMatrix
) -> None:
    await sender.send_due()
    matrix.refuse["*"] = MatrixError("Synapse could not be reached", "unreachable")
    kept, closed = await ask(store, 101), await ask(store, 102)
    await sender.send_due()
    await store.close_item(OPERATOR, closed, Resolution.ANSWERED, {"answer": "sell the press"})
    conn.execute("UPDATE matrix_outbox SET created_at = now() - interval '25 hours'")
    del matrix.refuse["*"]
    # This pass gives the two up, and the next one queues the open one again.
    await sender.send_due()
    await sender.send_due()
    assert told(matrix) == [asked(kept)]


@pytest.mark.parametrize(
    ("route", "said"),
    [
        ("option", "answered: 2. leave it"),
        ("note", "answered: 2. leave it (note: until Friday)"),
        ("text", "answered: sell the press"),
        ("reject", "closed as rejected"),
        ("reply", "closed as replied"),
        ("supersede", "withdrawn: closed"),
    ],
)
async def test_a_posted_decision_s_close_is_told_in_its_thread(
    store: Store, sender: RoomSender, matrix: FakeMatrix, route: str, said: str
) -> None:
    await sender.send_due()
    other = await ask(store, 102)
    # A key whose decision the reconciler takes back once the issue closed.
    item = await ask(store, by=RECONCILER, key="orphaned-limit:repo:101")
    await sender.send_due()
    answers: dict[str, dict[str, Any]] = {
        "option": {"option": 2, "answer": "leave it"},
        "note": {"option": 2, "answer": "leave it", "note": "until Friday"},
        "text": {"answer": "sell the press"},
    }
    if route in answers:
        await store.close_item(OPERATOR, item, Resolution.ANSWERED, answers[route])
    elif route == "reject":
        await store.close_item(OPERATOR, item, Resolution.REJECTED, {"reason": "a private line"})
    elif route == "reply":
        await store.reply_and_close(OPERATOR, item, "a private line")
    else:
        await store.supersede_decision(RECONCILER, item, "closed")
    await sender.send_due()
    await sender.send_due()
    first, second, close = sent(matrix)
    assert [first.event, second.event] == [
        {"kind": "decision", "item": other},
        {"kind": "decision", "item": item},
    ]
    assert close.text == f"Decision {item} was {said}"
    assert (close.notice, close.thread) == (True, second.id)
    assert close.event == {"kind": "decision-closed", "item": item}


async def test_a_decision_that_closes_before_its_post_goes_out_is_closed_after_it(
    store: Store, conn: psycopg.Connection, sender: RoomSender, matrix: FakeMatrix
) -> None:
    await sender.send_due()
    matrix.refuse["*"] = MatrixError("Synapse could not be reached", "unreachable")
    item = await ask(store)
    await sender.send_due()
    await store.close_item(OPERATOR, item, Resolution.ANSWERED, {"option": 1, "answer": "cool it"})
    del matrix.refuse["*"]
    make_due(conn)
    await sender.send_due()
    await sender.send_due()
    first, close = sent(matrix)
    assert (first.text, close.text) == (asked(item), f"Decision {item} was answered: 1. cool it")
    assert close.thread == first.id


async def test_without_the_setting_no_decision_is_posted(
    store: Store, conn: psycopg.Connection, matrix: FakeMatrix
) -> None:
    await ask(store)
    await RoomSender(store, matrix).send_due()
    assert matrix.calls == []
    assert kinds(conn) == []


async def test_a_decision_s_post_waits_when_the_setting_goes_and_no_room_is_made_for_it(
    store: Store, conn: psycopg.Connection, sender: RoomSender, matrix: FakeMatrix
) -> None:
    await sender.send_due()
    matrix.refuse["*"] = MatrixError("Synapse could not be reached", "unreachable")
    await ask(store)
    await sender.send_due()
    del matrix.refuse["*"]
    make_due(conn)
    matrix.calls.clear()
    await RoomSender(store, matrix).send_due()
    assert matrix.calls == []
    assert sent(matrix) == []


async def test_an_error_about_the_decisions_costs_a_page_nothing(
    store: Store,
    conn: psycopg.Connection,
    sender: RoomSender,
    matrix: FakeMatrix,
    caplog: pytest.LogCaptureFixture,
) -> None:
    conn.execute("ALTER TABLE matrix_decisions_start RENAME TO away")
    assert await notify(store) == "written"
    await sender.send_due()
    assert how(sent(matrix)) == [("Page:", False, None)]
    assert "the posts about the decisions could not be queued" in caplog.text


def test_no_tier_reads_or_writes_where_the_decisions_began(
    migrated: None, conn: psycopg.Connection
) -> None:
    # No ACL at all: nobody but the owner was ever granted anything.
    assert conn.execute(
        "SELECT relrowsecurity, relforcerowsecurity, pg_get_userbyid(relowner), relacl::text "
        "FROM pg_class WHERE relname = 'matrix_decisions_start'"
    ).fetchall() == [(True, True, "board_owner", None)]


# ---- answers ----

# The operator's own account: the localpart is their name on the board.
ACCOUNT = "@operator:example.test"


def new_reader(store: Store, matrix: FakeMatrix) -> RoomReader:
    """A reader as a process starts it: it knows only what the database holds."""
    room, verbs = OperationsRoom(ALIAS, PILOT), Verbs(store, gateway=False)
    return RoomReader(store, matrix, room, verbs, "operator", ACCOUNT)


@pytest.fixture
def reader(store: Store, matrix: FakeMatrix) -> RoomReader:
    return new_reader(store, matrix)


async def posted(
    store: Store, sender: RoomSender, reader: RoomReader, matrix: FakeMatrix, **fields: Any
) -> tuple[str, str]:
    """A decision in the room, which is read from before it: its ID, and its post's event."""
    await reader.read_due()
    await sender.send_due()
    item = await ask(store, **fields)
    await sender.send_due()
    return item, sent(matrix)[-1].id


async def still_open(store: Store, item: str) -> bool:
    return (await store.get_item(OPERATOR, item)).is_open


OPTION = {"option": 2, "answer": "leave it"}


@pytest.mark.parametrize("command", [False, True], ids=["in the thread", "by its ID"])
@pytest.mark.parametrize(
    ("text", "result", "said"),
    [
        ("2", OPTION, "2. leave it"),
        (" 2\n", OPTION, "2. leave it"),
        (
            "2, but until Friday",
            OPTION | {"note": "but until Friday"},
            "2. leave it (note: but until Friday)",
        ),
        (
            "2 But\nuntil Friday",
            OPTION | {"note": "But\nuntil Friday"},
            "2. leave it (note: But\nuntil Friday)",
        ),
        ("2: until Friday", OPTION | {"note": "until Friday"}, "2. leave it (note: until Friday)"),
    ],
)
async def test_an_option_closes_the_decision_and_the_thread_repeats_it(
    store: Store,
    sender: RoomSender,
    reader: RoomReader,
    matrix: FakeMatrix,
    command: bool,
    text: str,
    result: dict[str, Any],
    said: str,
) -> None:
    other = await posted(store, sender, reader, matrix, number=102)
    item, post = await posted(store, sender, reader, matrix)
    if command:
        # Anywhere in the room, another decision's thread included.
        matrix.write(ROOM, ACCOUNT, f"Answer {item} {text}", other[1])
    else:
        matrix.write(ROOM, ACCOUNT, text, post)
    assert await reader.read_due() == 0
    closed = await store.get_item(OPERATOR, item)
    assert (closed.resolution, closed.result) == (Resolution.ANSWERED, result)
    assert closed.closed_by == OPERATOR.identity
    assert await still_open(store, other[0])

    await sender.send_due()
    confirmed, close = sent(matrix)[2:]
    assert confirmed.text == f"Recorded: decision {item} is answered with {said}"
    assert (confirmed.notice, confirmed.thread) == (True, post)
    assert confirmed.event == {"kind": "answer-result", "item": item}
    assert close.event == {"kind": "decision-closed", "item": item}


async def test_a_text_alone_is_taken_with_the_decision_s_id(
    store: Store, sender: RoomSender, reader: RoomReader, matrix: FakeMatrix
) -> None:
    item, post = await posted(store, sender, reader, matrix)
    matrix.write(ROOM, ACCOUNT, f"answer {item} sell the press")
    await reader.read_due()
    assert (await store.get_item(OPERATOR, item)).result == {"answer": "sell the press"}
    await sender.send_due()
    confirmed = sent(matrix)[1]
    assert confirmed.text == f"Recorded: decision {item} is answered with sell the press"
    assert confirmed.thread == post


async def test_a_decision_with_no_post_is_answered_by_its_id_and_confirmed_in_the_main_timeline(
    store: Store, sender: RoomSender, reader: RoomReader, matrix: FakeMatrix
) -> None:
    item = await ask(store)
    await reader.read_due()
    await sender.send_due()
    (count,) = sent(matrix)
    # The count of those already open names no decision, so a number under it picks nothing.
    matrix.write(ROOM, ACCOUNT, "1", count.id)
    await reader.read_due()
    assert await still_open(store, item)
    matrix.write(ROOM, ACCOUNT, f"answer {item} 1")
    await reader.read_due()
    await sender.send_due()
    confirmed = sent(matrix)[1]
    assert confirmed.text == f"Recorded: decision {item} is answered with 1. cool it"
    assert (confirmed.notice, confirmed.thread) == (True, None)


@pytest.mark.parametrize(
    ("text", "why"),
    [
        ("3", "has 2 options"),
        ("0", "has 2 options"),
        ("1", "option 1 asks for a fact, which can't be given in this room: room ID."),
        ("2: " + "x" * 4001, "at most 4000 characters"),
        ("answer {item} 3 days is fine", "starts with a number"),
        ("answer {item} 2, until Friday", "starts with a number"),
        ("answer {item} " + "x" * 4001, "at most 4000 characters"),
    ],
)
async def test_a_refused_answer_says_why_and_leaves_the_decision_open(
    store: Store, sender: RoomSender, reader: RoomReader, matrix: FakeMatrix, text: str, why: str
) -> None:
    label = {"option": 1, "label": "room ID"}
    item, post = await posted(store, sender, reader, matrix, fact_labels=[label])
    matrix.write(ROOM, ACCOUNT, text.format(item=item), post)
    await reader.read_due()
    await reader.read_due()
    assert await still_open(store, item)
    await sender.send_due()
    (refused,) = sent(matrix)[1:]
    assert refused.text.startswith("Not recorded: ")
    assert why in refused.text
    assert (refused.notice, refused.thread) == (True, post)
    assert refused.event == {"kind": "answer-result", "item": item}


async def test_a_closed_or_waiting_decision_and_an_unknown_id_are_refused(
    store: Store, sender: RoomSender, reader: RoomReader, matrix: FakeMatrix
) -> None:
    item, post = await posted(store, sender, reader, matrix)
    step = (await store.create_item(SESSION, manual(102))).item.id
    waiting = await ask(store, 103, after=(step,))
    first = {"option": 1, "answer": "cool it"}
    await store.close_item(OPERATOR, item, Resolution.ANSWERED, first)
    matrix.write(ROOM, ACCOUNT, "2", post)
    matrix.write(ROOM, ACCOUNT, f"answer {waiting} 1")
    matrix.write(ROOM, ACCOUNT, "answer abcdefgh 1")
    matrix.write(ROOM, ACCOUNT, f"answer {step} 1")
    await reader.read_due()
    assert (await store.get_item(OPERATOR, item)).result == first
    assert await still_open(store, waiting) and await still_open(store, step)
    await sender.send_due()
    refused = [one for one in sent(matrix) if (one.event or {})["kind"] == "answer-result"]
    assert [one.text.startswith("Not recorded: ") for one in refused] == [True] * 4
    assert refused[0].text == f"Not recorded: item {item} is closed"
    assert refused[2].text == "Not recorded: no item abcdefgh"
    # No such item, so the message names none.
    assert refused[2].event == {"kind": "answer-result"}


@pytest.mark.parametrize(
    "text",
    [
        "2 weeks is fine",
        "1, until Friday",
        "1, but",
        "1:",
        "10:30 suits me",
        "1.",
        "1\0",
        "yes",
        "the first one",
        "answer 1",
        "answer {item}",
        "please answer {item} 1",
        "done {item}",
        "reject {item} no",
        "reply {item} no",
        "defer {item}",
    ],
)
async def test_any_other_text_is_conversation(
    store: Store, sender: RoomSender, reader: RoomReader, matrix: FakeMatrix, text: str
) -> None:
    item, post = await posted(store, sender, reader, matrix)
    matrix.write(ROOM, ACCOUNT, text.format(item=item), post)
    await reader.read_due()
    await sender.send_due()
    assert await still_open(store, item)
    assert len(sent(matrix)) == 1


async def test_a_number_that_is_about_no_decision_s_post_is_conversation(
    store: Store, sender: RoomSender, reader: RoomReader, matrix: FakeMatrix
) -> None:
    assert await notify(store) == "written"
    item, _ = await posted(store, sender, reader, matrix)
    page = sent(matrix)[0]
    assert (page.event or {})["kind"] == "incident-start"
    for about in (None, page.id, "$nowhere"):
        matrix.write(ROOM, ACCOUNT, "1", about)
    await reader.read_due()
    await sender.send_due()
    assert await still_open(store, item)
    assert len(sent(matrix)) == 2


@pytest.mark.parametrize("account", [PILOT, "@operator:elsewhere.test", "@factory:example.test"])
async def test_the_same_words_from_another_account_change_nothing(
    store: Store, sender: RoomSender, reader: RoomReader, matrix: FakeMatrix, account: str
) -> None:
    item, post = await posted(store, sender, reader, matrix)
    matrix.write(ROOM, account, "1", post)
    matrix.write(ROOM, account, f"answer {item} 1")
    await reader.read_due()
    await sender.send_due()
    assert await still_open(store, item)
    assert len(sent(matrix)) == 1
    # They hold back nothing the operator says after them.
    matrix.write(ROOM, ACCOUNT, "1", post)
    await reader.read_due()
    assert not await still_open(store, item)


async def test_the_same_words_in_another_room_change_nothing(
    store: Store, sender: RoomSender, reader: RoomReader, matrix: FakeMatrix
) -> None:
    item, post = await posted(store, sender, reader, matrix)
    matrix.rooms["!lobby"] = Room("Lobby", "", maker=PILOT)
    matrix.write("!lobby", ACCOUNT, "1", post)
    matrix.write("!lobby", ACCOUNT, f"answer {item} 1")
    await reader.read_due()
    await sender.send_due()
    assert await still_open(store, item)
    assert len(matrix.rooms[ROOM].sent) == 1


async def test_a_message_seen_again_after_a_restart_records_nothing_more(
    store: Store, sender: RoomSender, reader: RoomReader, matrix: FakeMatrix
) -> None:
    item, post = await posted(store, sender, reader, matrix)
    matrix.write(ROOM, ACCOUNT, "3", post)
    matrix.write(ROOM, ACCOUNT, "1", post)
    await reader.read_due()
    await new_reader(store, matrix).read_due()
    await sender.send_due()
    await new_reader(store, matrix).read_due()
    await sender.send_due()
    assert [(one.event or {})["kind"] for one in sent(matrix)] == [
        "decision",
        "answer-result",
        "answer-result",
        "decision-closed",
    ]
    # Nor does another process that was on the same message and comes second.
    assert await store.read_position(CALLER, ROOM) == "t2"
    assert not await store.read_to(CALLER, ROOM, "t1", "t2", item, "said twice")
    await sender.send_due()
    assert len(sent(matrix)) == 4


async def test_an_answer_whose_confirmation_was_not_queued_is_confirmed_after_the_restart(
    store: Store,
    sender: RoomSender,
    reader: RoomReader,
    matrix: FakeMatrix,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    item, post = await posted(store, sender, reader, matrix)
    matrix.write(ROOM, ACCOUNT, "2: until Friday", post)

    async def stopped(*_: object) -> bool:
        raise RuntimeError("the process stopped")

    with monkeypatch.context() as patched:
        patched.setattr(store, "read_to", stopped)
        with pytest.raises(RuntimeError):
            await reader.read_due()
    assert not await still_open(store, item)
    await new_reader(store, matrix).read_due()
    await sender.send_due()
    results = [one.text for one in sent(matrix) if (one.event or {})["kind"] == "answer-result"]
    said = f"Recorded: decision {item} is answered with 2. leave it (note: until Friday)"
    assert results == [said]


async def test_what_was_written_before_the_first_read_is_not_read(
    store: Store, reader: RoomReader, matrix: FakeMatrix
) -> None:
    item = await ask(store)
    matrix.write(ROOM, ACCOUNT, f"answer {item} 1")
    await reader.read_due()
    await reader.read_due()
    assert await still_open(store, item)


async def test_an_answer_waits_while_synapse_is_out(
    store: Store,
    sender: RoomSender,
    reader: RoomReader,
    matrix: FakeMatrix,
    caplog: pytest.LogCaptureFixture,
) -> None:
    item, post = await posted(store, sender, reader, matrix)
    matrix.write(ROOM, ACCOUNT, "1", post)
    matrix.refuse["told_in"] = MatrixError("Synapse could not be reached", "unreachable")
    assert await reader.read_due() == ERROR_SECONDS
    assert await reader.read_due() == ERROR_SECONDS
    assert await still_open(store, item)
    # The log has one line for the two.
    assert caplog.text.count("verb=read-failed reason=unreachable") == 1
    del matrix.refuse["told_in"]
    assert await reader.read_due() == 0
    assert not await still_open(store, item)


async def test_a_room_another_account_made_is_not_read(
    store: Store, reader: RoomReader, matrix: FakeMatrix
) -> None:
    await reader.read_due()
    item = await ask(store)
    matrix.write(ROOM, ACCOUNT, f"answer {item} 1")
    matrix.rooms[ROOM].maker = "@mallory:example.test"
    matrix.calls.clear()
    await reader.read_due()
    assert "read_on" not in matrix.calls
    assert await still_open(store, item)


async def test_without_the_setting_no_message_is_read(
    store: Store, matrix: FakeMatrix, tmp_path: Path
) -> None:
    verbs = Verbs(store, gateway=False)
    with_matrix = SERVER_ENV | matrix_env(tmp_path / "as_token")
    for env in (SERVER_ENV, with_matrix):
        # No reader is started.
        assert reader_for(ServerSettings.from_env(env), store, matrix, verbs) is None
    settings = ServerSettings.from_env(with_matrix | OPERATIONS_ENV)
    assert reader_for(settings, store, matrix, verbs) is not None
    # And the sender, which is, reads none.
    await RoomSender(store, matrix).send_due()
    assert matrix.calls == []


# ---- proposed answers ----

AS_SESSION = Identity(SESSION, operator_typed=True)
AS_RUN = Identity(RUN, operator_typed=False, run=RunToken("20260101-work-01", "abcdefgh", "work"))
AS_NIGHTLY = Identity(NIGHTLY, operator_typed=False)
# The three things an agent may propose: what it gives the tool, what the room is shown, and what
# the operator's yes records.
DRAFTS: list[tuple[dict[str, Any], str, dict[str, Any], str]] = [
    ({"option": 2}, "2. leave it", OPTION, "2. leave it"),
    (
        {"option": 2, "note": " but\nuntil Friday "},
        "2. leave it\nNote: but\nuntil Friday",
        OPTION | {"note": "but\nuntil Friday"},
        "2. leave it (note: but\nuntil Friday)",
    ),
    (
        {"text": "sell the press\nto the museum\n"},
        "Text: sell the press\nto the museum",
        {"answer": "sell the press\nto the museum"},
        "sell the press\nto the museum",
    ),
]


async def propose(pool: Pool, item: str, by: Identity = AS_SESSION, **draft: Any) -> dict[str, Any]:
    """Call the tool on a board that has the Operations room configured."""
    board = Store(pool, matrix=True, operations=True)
    return await call_as(board, by, "propose_answer", item_id=item, **draft)


async def proposed(
    pool: Pool, sender: RoomSender, matrix: FakeMatrix, item: str, **draft: Any
) -> str:
    """A proposal that is in the room: its post's event."""
    await propose(pool, item, **draft)
    await sender.send_due()
    return sent(matrix)[-1].id


def results(matrix: FakeMatrix) -> list[str]:
    """What the room was told of the answers given in it."""
    return [one.text for one in sent(matrix) if (one.event or {})["kind"] == "answer-result"]


@pytest.mark.parametrize(("draft", "shown", "result", "said"), DRAFTS)
async def test_a_proposal_is_posted_once_in_full_and_changes_nothing(
    pool: Pool,
    store: Store,
    sender: RoomSender,
    reader: RoomReader,
    matrix: FakeMatrix,
    draft: dict[str, Any],
    shown: str,
    result: dict[str, Any],
    said: str,
) -> None:
    item, post = await posted(store, sender, reader, matrix)
    before = await store.get_item(OPERATOR, item)
    answered = await propose(pool, item, **draft)
    await sender.send_due()
    await sender.send_due()
    (proposal,) = sent(matrix)[1:]
    assert proposal.text == (
        f"Proposed answer to decision {item}, drafted by an agent. Nothing is recorded yet: reply "
        f"`yes` to this message to record exactly what follows.\n{shown}"
    )
    assert answered["posted"] == proposal.text
    assert (proposal.notice, proposal.thread) == (True, post)
    assert proposal.event == {"kind": "answer-proposal", "item": item}
    assert await store.get_item(OPERATOR, item) == before


@pytest.mark.parametrize("text", ["yes", " Yes\n"])
@pytest.mark.parametrize("threaded", [True, False], ids=["in the thread", "outside it"])
@pytest.mark.parametrize(("draft", "shown", "result", "said"), DRAFTS)
async def test_a_yes_to_a_proposal_records_exactly_what_was_posted(
    pool: Pool,
    store: Store,
    sender: RoomSender,
    reader: RoomReader,
    matrix: FakeMatrix,
    text: str,
    threaded: bool,
    draft: dict[str, Any],
    shown: str,
    result: dict[str, Any],
    said: str,
) -> None:
    item, post = await posted(store, sender, reader, matrix)
    proposal = await proposed(pool, sender, matrix, item, **draft)
    matrix.write(ROOM, ACCOUNT, text, post if threaded else proposal, proposal)
    await reader.read_due()
    closed = await store.get_item(OPERATOR, item)
    assert (closed.resolution, closed.result) == (Resolution.ANSWERED, result)
    assert closed.closed_by == OPERATOR.identity
    await sender.send_due()
    confirmed, close = sent(matrix)[2:]
    assert confirmed.text == f"Recorded: decision {item} is answered with {said}"
    assert (confirmed.notice, confirmed.thread) == (True, post)
    assert confirmed.event == {"kind": "answer-result", "item": item}
    assert close.event == {"kind": "decision-closed", "item": item}


@pytest.mark.parametrize("by", [AS_RUN, AS_NIGHTLY], ids=["a run", "a process"])
async def test_only_a_session_proposes(
    pool: Pool,
    store: Store,
    sender: RoomSender,
    reader: RoomReader,
    matrix: FakeMatrix,
    by: Identity,
) -> None:
    item, _ = await posted(store, sender, reader, matrix)
    with pytest.raises(ToolError, match="not a tool of this caller's tier"):
        await propose(pool, item, by, option=1)
    # Nor past the server: a run shares the session's role.
    with pytest.raises(NotPermitted):
        board = Store(pool, matrix=True, operations=True)
        await board.propose_answer(by.caller, item, option=1)
    await sender.send_due()
    assert len(sent(matrix)) == 1


@pytest.mark.parametrize(
    ("draft", "why"),
    [
        ({"option": 1}, r"option 1 asks for a fact \(room ID\), which can't be given in the"),
        ({"option": 3}, "has 2 options"),
        ({}, "give an option or a text, and not both"),
        ({"option": 2, "text": "sell the press"}, "give an option or a text, and not both"),
        ({"text": "sell the press", "note": "soon"}, "a note goes with an option"),
        ({"text": "3 days is fine"}, "starts with a number"),
        ({"text": " 2, until Friday"}, "starts with a number"),
        ({"text": " \n"}, "the text is empty"),
        ({"option": 2, "note": " "}, "the note is empty"),
        ({"text": "sell\0it"}, "the text holds a NUL character"),
        ({"text": "x" * 4001}, "the text has 4001 characters, .* posted whole: at most 4000 fit"),
        ({"option": 2, "note": "x" * 4001}, "the note has 4001 characters"),
    ],
)
async def test_a_draft_the_room_would_not_record_is_refused(
    pool: Pool,
    store: Store,
    sender: RoomSender,
    reader: RoomReader,
    matrix: FakeMatrix,
    draft: dict[str, Any],
    why: str,
) -> None:
    label = {"option": 1, "label": "room ID"}
    item, _ = await posted(store, sender, reader, matrix, fact_labels=[label])
    with pytest.raises(ToolError, match=why):
        await propose(pool, item, **draft)
    await sender.send_due()
    assert len(sent(matrix)) == 1
    assert await still_open(store, item)


async def test_the_longest_draft_fits_a_post_and_a_longer_one_is_not_cut(
    pool: Pool, store: Store, sender: RoomSender, reader: RoomReader, matrix: FakeMatrix
) -> None:
    options = ["x" * 500, "leave it"]
    item, _ = await posted(store, sender, reader, matrix, options=options)
    await propose(pool, item, option=1, note="n" * 4000)
    await sender.send_due()
    assert sent(matrix)[-1].text.endswith(f"1. {'x' * 500}\nNote: {'n' * 4000}")
    with pytest.raises(InvalidItem, match="too long for one post"):
        board = Store(pool, matrix=True, operations=True)
        await board.propose_answer(SESSION, item, text="x" * 12000)
    await sender.send_due()
    assert len(sent(matrix)) == 2


async def test_a_decision_that_can_t_be_answered_in_the_room_takes_no_proposal(
    pool: Pool, store: Store, sender: RoomSender, reader: RoomReader, matrix: FakeMatrix
) -> None:
    unposted = await ask(store, 102)
    closed, _ = await posted(store, sender, reader, matrix)
    await store.close_item(OPERATOR, closed, Resolution.ANSWERED, OPTION)
    step = (await store.create_item(SESSION, manual(103))).item.id
    waiting = await ask(store, 104, after=(step,))
    theirs = await ask(store, by=NIGHTLY, held_by=NIGHTLY.identity, key="finding:widget-press-hot")
    # Queued and not sent yet, so there is no thread either.
    queued = await ask(store, 105)
    await store.queue_decisions(CALLER)
    for item, why in (
        (unposted, "has no post in the Operations room"),
        (queued, "has no post in the Operations room"),
        (closed, "is closed"),
        (waiting, f"can't be answered yet: it waits on {step}"),
        (theirs, "is held by process:nightly"),
        ("abcdefgh", "no item abcdefgh"),
    ):
        with pytest.raises(ToolError, match=why):
            await propose(pool, item, option=1)
    await sender.send_due()
    assert "answer-proposal" not in {(one.event or {})["kind"] for one in sent(matrix)}


async def test_without_the_operations_room_s_settings_a_proposal_is_refused(
    store: Store,
    conn: psycopg.Connection,
    sender: RoomSender,
    reader: RoomReader,
    matrix: FakeMatrix,
) -> None:
    item, _ = await posted(store, sender, reader, matrix)
    with pytest.raises(ToolError, match="the Operations room is not configured"):
        await call_as(store, AS_SESSION, "propose_answer", item_id=item, option=1)
    assert kinds(conn) == [("decision", "decision")]


async def test_a_yes_anywhere_but_in_a_reply_to_the_proposal_is_conversation(
    pool: Pool, store: Store, sender: RoomSender, reader: RoomReader, matrix: FakeMatrix
) -> None:
    item, post = await posted(store, sender, reader, matrix)
    # Another post of the board's in the thread, which says why nothing was recorded.
    matrix.write(ROOM, ACCOUNT, "3", post)
    await reader.read_due()
    await sender.send_due()
    refusal = sent(matrix)[-1].id
    proposal = await proposed(pool, sender, matrix, item, option=1)
    before = len(sent(matrix))

    matrix.write(ROOM, ACCOUNT, "yes")
    matrix.write(ROOM, ACCOUNT, "yes", post)
    for replied_to in (post, refusal, "$written0", "$nowhere"):
        matrix.write(ROOM, ACCOUNT, "yes", post, replied_to)
        matrix.write(ROOM, ACCOUNT, "yes", replied_to, replied_to)
    for text in ("yes please", "yes.", "ok", "no", "y", "> yes", f"yes {item}"):
        matrix.write(ROOM, ACCOUNT, text, post, proposal)
    for account in (PILOT, "@operator:elsewhere.test", "@factory:example.test"):
        matrix.write(ROOM, account, "yes", post, proposal)
    matrix.rooms["!lobby"] = Room("Lobby", "", maker=PILOT)
    matrix.write("!lobby", ACCOUNT, "yes", post, proposal)
    await reader.read_due()
    await sender.send_due()
    assert await still_open(store, item)
    assert len(matrix.rooms[ROOM].sent) == before

    # They hold back nothing: the yes that counts still does.
    matrix.write(ROOM, ACCOUNT, "yes", post, proposal)
    await reader.read_due()
    assert not await still_open(store, item)


async def test_a_yes_to_a_replaced_proposal_is_refused_and_one_to_the_newest_recorded(
    pool: Pool, store: Store, sender: RoomSender, reader: RoomReader, matrix: FakeMatrix
) -> None:
    other, _ = await posted(store, sender, reader, matrix, number=102)
    item, post = await posted(store, sender, reader, matrix)
    older = await proposed(pool, sender, matrix, item, option=1)
    newer = await proposed(pool, sender, matrix, item, option=2)
    # One for another decision replaces nothing here.
    await proposed(pool, sender, matrix, other, option=1)
    matrix.write(ROOM, ACCOUNT, "yes", post, older)
    await reader.read_due()
    await sender.send_due()
    assert await still_open(store, item)
    (refused,) = results(matrix)
    assert refused.startswith(f"Not recorded: a newer proposal for decision {item} has replaced")
    assert sent(matrix)[-1].thread == post

    matrix.write(ROOM, ACCOUNT, "yes", post, newer)
    await reader.read_due()
    assert (await store.get_item(OPERATOR, item)).result == OPTION
    assert await still_open(store, other)


async def test_a_proposal_that_was_never_posted_replaces_none(
    pool: Pool,
    store: Store,
    conn: psycopg.Connection,
    sender: RoomSender,
    reader: RoomReader,
    matrix: FakeMatrix,
) -> None:
    item, post = await posted(store, sender, reader, matrix)
    older = await proposed(pool, sender, matrix, item, option=2)
    await propose(pool, item, option=1)
    conn.execute(
        "UPDATE matrix_outbox SET created_at = now() - interval '25 hours' WHERE sent_at IS NULL"
    )
    await sender.send_due()
    matrix.write(ROOM, ACCOUNT, "yes", post, older)
    await reader.read_due()
    assert (await store.get_item(OPERATOR, item)).result == OPTION


@pytest.mark.parametrize("option", [1, 2], ids=["another answer", "the very same answer"])
async def test_a_yes_once_the_decision_is_closed_is_refused(
    pool: Pool,
    store: Store,
    sender: RoomSender,
    reader: RoomReader,
    matrix: FakeMatrix,
    option: int,
) -> None:
    item, post = await posted(store, sender, reader, matrix)
    proposal = await proposed(pool, sender, matrix, item, option=option)
    await store.close_item(OPERATOR, item, Resolution.ANSWERED, OPTION)
    matrix.write(ROOM, ACCOUNT, "yes", post, proposal)
    await reader.read_due()
    await sender.send_due()
    assert (await store.get_item(OPERATOR, item)).result == OPTION
    assert results(matrix) == [f"Not recorded: item {item} is closed"]


async def test_a_yes_seen_again_after_a_restart_records_nothing_more(
    pool: Pool,
    store: Store,
    sender: RoomSender,
    reader: RoomReader,
    matrix: FakeMatrix,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    item, post = await posted(store, sender, reader, matrix)
    proposal = await proposed(pool, sender, matrix, item, option=2)
    matrix.write(ROOM, ACCOUNT, "yes", post, proposal)

    async def stopped(*_: object) -> bool:
        raise RuntimeError("the process stopped")

    # It stops after the answer, and before it is done with the message.
    with monkeypatch.context() as patched:
        patched.setattr(store, "read_to", stopped)
        with pytest.raises(RuntimeError):
            await reader.read_due()
    answered = await store.get_item(OPERATOR, item)
    assert answered.result == OPTION
    said = f"Recorded: decision {item} is answered with 2. leave it"
    for _ in range(2):
        await new_reader(store, matrix).read_due()
        await sender.send_due()
        assert results(matrix) == [said]
    assert await store.get_item(OPERATOR, item) == answered
    # A second yes is another message, and the decision is closed by then.
    matrix.write(ROOM, ACCOUNT, "yes", post, proposal)
    await new_reader(store, matrix).read_due()
    await sender.send_due()
    assert results(matrix) == [said, f"Not recorded: item {item} is closed"]


async def test_a_yes_waits_until_the_board_knows_which_message_it_sent(
    pool: Pool,
    store: Store,
    conn: psycopg.Connection,
    sender: RoomSender,
    reader: RoomReader,
    matrix: FakeMatrix,
) -> None:
    item, post = await posted(store, sender, reader, matrix)
    matrix.lose["send"] = MatrixError("no answer", "timeout")
    proposal = await proposed(pool, sender, matrix, item, option=2)
    matrix.write(ROOM, ACCOUNT, "yes", post, proposal)
    assert await reader.read_due() == 0
    assert await still_open(store, item)
    make_due(conn)
    await sender.send_due()
    await reader.read_due()
    assert (await store.get_item(OPERATOR, item)).result == OPTION


async def test_a_yes_to_a_post_the_board_has_no_record_of_is_refused(
    pool: Pool,
    store: Store,
    conn: psycopg.Connection,
    sender: RoomSender,
    reader: RoomReader,
    matrix: FakeMatrix,
) -> None:
    item, post = await posted(store, sender, reader, matrix)
    matrix.lose["send"] = MatrixError("no answer", "timeout")
    proposal = await proposed(pool, sender, matrix, item, option=2)
    # The retry is given up, so the message it became is never known.
    conn.execute(
        "UPDATE matrix_outbox SET created_at = now() - interval '25 hours' WHERE sent_at IS NULL"
    )
    await sender.send_due()
    matrix.write(ROOM, ACCOUNT, "yes", post, proposal)
    await reader.read_due()
    await sender.send_due()
    assert await still_open(store, item)
    (refused,) = results(matrix)
    assert refused.startswith("Not recorded: the board has no record of that post")


def test_propose_answer_is_the_owner_s_and_for_agents_only(
    migrated: None, conn: psycopg.Connection
) -> None:
    assert conn.execute(
        "SELECT prosecdef, proconfig, pg_get_userbyid(proowner), proacl::text "
        "FROM pg_proc WHERE proname = 'propose_answer'"
    ).fetchall() == [
        (
            True,
            ["search_path=pg_catalog, pg_temp"],
            "board_owner",
            "{board_owner=X/board_owner,board_agent=X/board_owner}",
        )
    ]
