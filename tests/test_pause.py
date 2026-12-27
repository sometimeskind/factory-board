"""The pause flag: the operator sets and lifts it, the reconciler sets it too, every tier
reads it, the dispatcher gets it with the queue, a claim is refused under it, and the
metrics export it. The run that holds an incident sets one that records the incident
(migrations/0048_incident_pause.sql), and that one lets the incident's fix through
(migrations/0049_incident_pause_claims.sql). Every name and reason here is invented.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any, LiteralString

import psycopg
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from helpers import (
    DISPATCHER,
    NIGHTLY,
    OPERATOR,
    RECONCILER,
    REPO,
    RUN,
    SESSION,
    SHA_A,
    SHA_B,
    as_tier,
    pr,
    seat_of,
    stage,
)
from prometheus_client import REGISTRY
from psycopg import errors
from test_hook import INCIDENT_RUN, as_run, claim
from test_incident_fold import (
    BELT_GROUP,
    FAN_GROUP,
    FILES,
    HOLDER,
    OTHER_RUN,
    TICKET,
    WORK_RUN,
    held_page,
    page,
)
from test_server import AS_GATEWAY, RESULT, WORK
from test_work_run import READY

from factory_board import metrics
from factory_board.auth import Identity
from factory_board.server import build_server
from factory_board.store import Caller, NotPermitted, Paused, Resolution, Store, Tier

AS_OPERATOR = Identity(OPERATOR, operator_typed=True)
AS_SESSION = Identity(SESSION, operator_typed=True)
AS_NIGHTLY = Identity(NIGHTLY, operator_typed=False)
AS_RECONCILER = Identity(RECONCILER, operator_typed=False)
AS_DISPATCHER = Identity(DISPATCHER, operator_typed=False)
METRICS = Caller(Tier.PROCESS, "process:metrics")
OTHERS = [SESSION, RUN, NIGHTLY, RECONCILER, DISPATCHER]
# Who may not pause: everyone but the operator and the reconciler.
NO_PAUSE = [SESSION, RUN, NIGHTLY, DISPATCHER]
WHY = "the widget press is being moved"
SET: LiteralString = "SELECT * FROM set_pause(%s)"
LIFT: LiteralString = "SELECT * FROM lift_pause()"
FOR_INCIDENT: LiteralString = "SELECT * FROM pause_for_incident(%s, %s, %s, %s)"
# The merges two incidents blame, and an incident run's reason.
MERGE: dict[str, Any] = {"repo": REPO, "number": 202}
OTHER_MERGE: dict[str, Any] = {"repo": "example/other", "number": 7}
BLAMES = "the merge stopped the widget press"
ASK: LiteralString = "SELECT ask_incident_work(%s)"
# The PR of an incident's fix (test_server.py's WORK is a continuation item on it), and the
# close of the run that opened it.
FIX: dict[str, Any] = {"repo": REPO, "number": 203}
FIXED: dict[str, Any] = READY | {"pr": FIX}
# A digest PR, in a repo of its own.
DIGEST: dict[str, Any] = {"repo": "example/cluster", "number": 31}


class Board:
    """The server with a caller the test switches."""

    def __init__(self, store: Store) -> None:
        self.identity = AS_SESSION
        self.server = build_server(store, self.who, "operator")

    async def who(self) -> Identity:
        return self.identity

    async def call(self, identity: Identity, tool: str, **arguments: Any) -> dict[str, Any]:
        self.identity = identity
        async with Client(self.server) as client:
            return (await client.call_tool(tool, arguments)).data


@pytest.fixture
def board(store: Store) -> Board:
    return Board(store)


@pytest.fixture
def owner(migrated: None, owner_url: str) -> Any:
    with psycopg.connect(owner_url, autocommit=True) as connection:
        yield connection


# ---- the rules, with plain SQL past the store ----


def test_the_operator_pauses_and_a_second_pause_keeps_the_first(
    app_url: str, owner: psycopg.Connection
) -> None:
    with as_tier(app_url, OPERATOR) as conn:
        first = conn.execute(SET, (WHY,)).fetchone()
    assert first is not None
    assert first[1:] == (OPERATOR.identity, WHY, True)
    with as_tier(app_url, OPERATOR) as conn:
        second = conn.execute(SET, ("something else",)).fetchone()
    assert second == (first[0], OPERATOR.identity, WHY, False)
    assert owner.execute("SELECT only_row, paused_at, paused_by, reason FROM pause").fetchall() == [
        (True, first[0], OPERATOR.identity, WHY)
    ]


def test_the_operator_lifts_the_pause_and_lifting_none_returns_no_row(
    app_url: str, owner: psycopg.Connection
) -> None:
    with as_tier(app_url, OPERATOR) as conn:
        assert conn.execute(LIFT).fetchall() == []
        paused = conn.execute(SET, (WHY,)).fetchone()
    assert paused is not None
    with as_tier(app_url, OPERATOR) as conn:
        assert conn.execute(LIFT).fetchall() == [(paused[0], OPERATOR.identity, WHY, [])]
    assert owner.execute("SELECT count(*) FROM pause").fetchone() == (0,)


@pytest.mark.parametrize("caller", OTHERS, ids=lambda c: c.identity)
def test_only_the_operator_lifts_and_only_the_reconciler_pauses_besides(
    app_url: str, owner: psycopg.Connection, caller: Caller
) -> None:
    if caller in NO_PAUSE:
        with pytest.raises(errors.InsufficientPrivilege), as_tier(app_url, caller) as conn:
            conn.execute(SET, (WHY,))
        assert owner.execute("SELECT count(*) FROM pause").fetchone() == (0,)
    with as_tier(app_url, OPERATOR) as conn:
        conn.execute(SET, (WHY,))
    with pytest.raises(errors.InsufficientPrivilege), as_tier(app_url, caller) as conn:
        conn.execute(LIFT)
    assert owner.execute("SELECT count(*) FROM pause").fetchone() == (1,)


@pytest.mark.parametrize("caller", [OPERATOR, *OTHERS], ids=lambda c: c.identity)
def test_every_tier_reads_the_pause_and_none_writes_the_table(
    app_url: str, owner: psycopg.Connection, caller: Caller
) -> None:
    owner.execute(
        "INSERT INTO pause (paused_at, paused_by, reason) VALUES (now(), 'human:operator', %s)",
        (WHY,),
    )
    with as_tier(app_url, caller) as conn:
        assert conn.execute("SELECT paused_by, reason FROM pause").fetchall() == [
            ("human:operator", WHY)
        ]
    writes: list[LiteralString] = [
        "INSERT INTO pause (paused_at, paused_by, reason) VALUES (now(), 'human:operator', 'x')",
        "UPDATE pause SET reason = 'x'",
        "DELETE FROM pause",
    ]
    for statement in writes:
        with pytest.raises(errors.InsufficientPrivilege), as_tier(app_url, caller) as conn:
            conn.execute(statement)


@pytest.mark.parametrize("reason", ["", "x" * 501])
def test_a_reason_is_one_to_five_hundred_characters(
    migrated: None, app_url: str, reason: str
) -> None:
    with pytest.raises(errors.CheckViolation), as_tier(app_url, OPERATOR) as conn:
        conn.execute(SET, (reason,))


def test_the_table_holds_one_row_at_most(owner: psycopg.Connection) -> None:
    insert: LiteralString = (
        "INSERT INTO pause (only_row, paused_at, paused_by, reason) "
        "VALUES (%s, now(), 'human:operator', 'x')"
    )
    with pytest.raises(errors.CheckViolation):
        owner.execute(insert, (False,))
    owner.execute(insert, (True,))
    with pytest.raises(errors.UniqueViolation):
        owner.execute(insert, (True,))


def test_the_reconciler_pauses_under_its_own_name_and_no_other_process_does(
    app_url: str, owner: psycopg.Connection
) -> None:
    with as_tier(app_url, RECONCILER) as conn:
        row = conn.execute(SET, (WHY,)).fetchone()
    assert row is not None and (row[1], row[2], row[3]) == (RECONCILER.identity, WHY, True)
    # The operator's pause after it keeps the reconciler's, and the operator lifts it.
    with as_tier(app_url, OPERATOR) as conn:
        row = conn.execute(SET, ("something else",)).fetchone()
        assert row is not None and (row[1], row[3]) == (RECONCILER.identity, False)
        assert conn.execute(LIFT).fetchone() is not None
    # The table takes a person's name, the reconciler's or a run's, whatever the function checks.
    for name in ("process:dispatcher", "process:reconciler2", "session:0a1b2c3d"):
        with pytest.raises(errors.CheckViolation, match="pause_paused_by_format"):
            owner.execute(
                "INSERT INTO pause (paused_at, paused_by, reason) VALUES (now(), %s, %s)",
                (name, WHY),
            )


def test_a_pause_has_incidents_exactly_when_a_run_set_it(owner: psycopg.Connection) -> None:
    entry = '[{"incident": "abcdefgh", "repo": "example/repo", "number": 202}]'
    for name, incidents in (
        (HOLDER.identity, "[]"),
        (HOLDER.identity, "{}"),
        (OPERATOR.identity, entry),
        (RECONCILER.identity, entry),
    ):
        with pytest.raises(errors.CheckViolation, match="pause_incidents_on_a_run_s"):
            owner.execute(
                "INSERT INTO pause (paused_at, paused_by, reason, incidents) "
                "VALUES (now(), %s, %s, %s::jsonb)",
                (name, WHY, incidents),
            )


def test_the_functions_are_the_owner_s_and_each_is_granted_to_its_callers_tiers(
    owner: psycopg.Connection,
) -> None:
    rows = owner.execute(
        "SELECT proname, prosecdef, proconfig, pg_get_userbyid(proowner), proacl::text "
        "FROM pg_proc WHERE pronamespace = 'public'::regnamespace "
        "AND proname IN ('set_pause', 'lift_pause', 'pause_for_incident', 'ask_incident_work') "
        "ORDER BY proname"
    ).fetchall()
    path = ["search_path=pg_catalog, pg_temp"]
    acl = "{board_owner=X/board_owner,board_operator=X/board_owner"
    agents = "{board_owner=X/board_owner,board_agent=X/board_owner}"
    assert rows == [
        ("ask_incident_work", True, path, "board_owner", agents),
        ("lift_pause", True, path, "board_owner", acl + "}"),
        ("pause_for_incident", True, path, "board_owner", agents),
        ("set_pause", True, path, "board_owner", acl + ",board_process=X/board_owner}"),
    ]


# ---- through the store and the tools ----


async def test_the_operator_pauses_and_resumes_with_the_tools(board: Board, store: Store) -> None:
    assert await store.pause_state(DISPATCHER) is None
    assert await board.call(AS_OPERATOR, "resume") == {"status": "not-paused"}

    before = datetime.now(UTC) - timedelta(seconds=5)
    paused = await board.call(AS_OPERATOR, "pause", reason=WHY)
    assert paused["status"] == "paused"
    standing = paused["paused"]
    assert (standing["by"], standing["reason"]) == (OPERATOR.identity, WHY)
    assert before < datetime.fromisoformat(standing["since"]) < before + timedelta(seconds=10)

    again = await board.call(AS_OPERATOR, "pause", reason="something else")
    assert again == {"status": "already-paused", "paused": standing}

    for caller in (OPERATOR, SESSION, NIGHTLY, RECONCILER, DISPATCHER):
        state = await store.pause_state(caller)
        assert state is not None and state.reason == WHY

    assert await board.call(AS_OPERATOR, "resume") == {"status": "resumed", "was": standing}
    assert await store.pause_state(DISPATCHER) is None


async def test_nobody_else_has_the_two_tools(board: Board, store: Store) -> None:
    for identity in (AS_SESSION, AS_NIGHTLY, AS_DISPATCHER):
        with pytest.raises(ToolError, match="not a tool of this caller's tier"):
            await board.call(identity, "pause", reason=WHY)
    for identity in (AS_SESSION, AS_NIGHTLY, AS_RECONCILER, AS_DISPATCHER):
        with pytest.raises(ToolError, match="not a tool of this caller's tier"):
            await board.call(identity, "resume")
    for caller in NO_PAUSE:
        with pytest.raises(NotPermitted):
            await store.set_pause(caller, WHY)
    for caller in OTHERS:
        with pytest.raises(NotPermitted):
            await store.lift_pause(caller)
    assert await store.pause_state(OPERATOR) is None


async def test_the_reconciler_pauses_with_the_tool_and_the_operator_resumes(
    board: Board, store: Store
) -> None:
    paused = await board.call(AS_RECONCILER, "pause", reason=WHY)
    assert paused["status"] == "paused"
    assert paused["paused"]["by"] == RECONCILER.identity
    with pytest.raises(NotPermitted):
        await store.lift_pause(RECONCILER)
    resumed = await board.call(AS_OPERATOR, "resume")
    assert resumed == {"status": "resumed", "was": paused["paused"]}


async def test_a_claim_is_refused_while_paused_but_for_health_and_digest(
    board: Board, store: Store
) -> None:
    review = (await store.create_item(RECONCILER, replace(stage("review"), subject=pr(202)))).item
    urgent = replace(stage("deploy-check"), subject=pr(203), urgent=True)
    bumped = (await store.create_item(RECONCILER, urgent)).item
    health = (await store.create_item(RECONCILER, stage("health"))).item
    digest = (await store.create_item(RECONCILER, stage("digest"))).item
    await store.set_pause(RECONCILER, WHY)

    # Urgent or not, and the item is left as it was.
    for item, run, seat_type in (
        (review, "20260101-review-01", "normal"),
        (bumped, "20260101-deploy-check-01", "urgent"),
    ):
        with pytest.raises(Paused, match="the factory is paused"):
            await store.claim_item(DISPATCHER, item.id, run, 30, seat="tokyo", seat_type=seat_type)
        assert await store.get_item(OPERATOR, item.id) == item
    with pytest.raises(ToolError, match="the factory is paused"):
        await board.call(
            AS_DISPATCHER,
            "claim",
            item_id=review.id,
            run_id="20260101-review-01",
            cap_minutes=30,
            seat="tokyo",
            seat_type="normal",
        )
    assert await store.list_claims(OPERATOR, review.id) == []

    await store.claim_item(
        DISPATCHER, health.id, "20260101-health-01", 30, seat="lisbon", seat_type="normal"
    )
    await store.claim_item(
        DISPATCHER, digest.id, "20260101-digest-01", 30, seat="athens", seat_type="normal"
    )
    # A run that is going is not stopped: it closes its item under the pause.
    health_run = Caller(Tier.AGENT, "run:20260101-health-01")
    await store.close_item(health_run, health.id, Resolution.DONE, {"findings": []})

    await store.lift_pause(OPERATOR)
    # The refused run never claimed, so its ID is still free.
    claimed = await store.claim_item(
        DISPATCHER, review.id, "20260101-review-01", 30, seat="tokyo", seat_type="normal"
    )
    assert not claimed.stale


@pytest.mark.parametrize("reason", ["", "x" * 501])
async def test_the_tool_refuses_a_reason_out_of_bounds(board: Board, reason: str) -> None:
    with pytest.raises(ToolError):
        await board.call(AS_OPERATOR, "pause", reason=reason)


async def test_the_dispatcher_reads_the_pause_with_the_queue(board: Board) -> None:
    assert (await board.call(AS_DISPATCHER, "list_claimable"))["paused"] is None
    standing = (await board.call(AS_OPERATOR, "pause", reason=WHY))["paused"]
    assert (await board.call(AS_DISPATCHER, "list_claimable"))["paused"] == standing
    await board.call(AS_OPERATOR, "resume")
    assert (await board.call(AS_DISPATCHER, "list_claimable"))["paused"] is None


# ---- an incident's pause (homelab#4587) ----


async def two_incidents(store: Store, conn: psycopg.Connection) -> tuple[Identity, Identity]:
    """Two pages' incident items, and the runs that hold them. Both are claimed first: under
    the operator's or the reconciler's pause neither would be."""
    first = await held_page(store, conn)
    second = await page(store, BELT_GROUP)
    await claim(store, conn, second.id, OTHER_RUN)
    return (
        as_run(first.id, INCIDENT_RUN, "incident"),
        as_run(second.id, OTHER_RUN, "incident"),
    )


def named(run: Identity, merge: dict[str, Any]) -> dict[str, Any]:
    """The run's incident and the merge it blames, as the pause shows them."""
    assert run.run is not None
    return {"incident": run.run.item_id, "merge": merge}


async def test_an_incident_run_sets_a_pause_that_records_its_incident_and_merge(
    board: Board, store: Store, conn: psycopg.Connection
) -> None:
    run, _ = await two_incidents(store, conn)
    answer = await board.call(run, "pause_for_incident", **MERGE, reason=BLAMES)
    assert answer["status"] == "paused"
    standing = answer["paused"]
    assert (standing["by"], standing["reason"]) == (HOLDER.identity, BLAMES)
    assert standing["incidents"] == [named(run, MERGE)]
    # The row itself, with the run and the time beside them.
    state = await store.pause_state(OPERATOR)
    assert state is not None and run.run is not None
    [entry] = state.incidents
    assert entry.pop("at").startswith("20")
    assert entry == {"incident": run.run.item_id, "by": HOLDER.identity} | MERGE


async def test_a_second_incident_joins_an_incident_s_pause_and_a_repeat_adds_nothing(
    board: Board, store: Store, conn: psycopg.Connection
) -> None:
    run, other = await two_incidents(store, conn)
    first = (await board.call(run, "pause_for_incident", **MERGE, reason=BLAMES))["paused"]

    added = await board.call(other, "pause_for_incident", **OTHER_MERGE, reason="the belt too")
    assert added["status"] == "added"
    both = first | {"incidents": [named(run, MERGE), named(other, OTHER_MERGE)]}
    # The pause keeps its time, its name and its reason.
    assert added["paused"] == both

    # From either incident, and whatever merge it names now.
    before = await store.pause_state(OPERATOR)
    for caller, merge in ((run, MERGE), (other, OTHER_MERGE), (run, OTHER_MERGE)):
        again = await board.call(caller, "pause_for_incident", **merge, reason="once more")
        assert again == {"status": "repeat", "paused": both}
    assert await store.pause_state(OPERATOR) == before


@pytest.mark.parametrize("theirs", [AS_OPERATOR, AS_RECONCILER], ids=lambda i: i.caller.identity)
async def test_an_incident_run_changes_nothing_of_the_operator_s_or_the_reconciler_s_pause(
    board: Board, store: Store, conn: psycopg.Connection, theirs: Identity
) -> None:
    run, _ = await two_incidents(store, conn)
    standing = (await board.call(theirs, "pause", reason=WHY))["paused"]
    before = await store.pause_state(OPERATOR)

    answer = await board.call(run, "pause_for_incident", **MERGE, reason=BLAMES)
    assert answer["status"] == "already-paused"
    assert answer["paused"] == standing
    assert answer["paused"]["by"] == theirs.caller.identity
    assert "incidents" not in answer["paused"]
    assert theirs.caller.identity in answer["note"]
    assert await store.pause_state(OPERATOR) == before


@pytest.mark.parametrize("theirs", [AS_OPERATOR, AS_RECONCILER], ids=lambda i: i.caller.identity)
async def test_a_pause_by_the_operator_or_the_reconciler_makes_an_incident_s_theirs(
    board: Board, store: Store, conn: psycopg.Connection, theirs: Identity
) -> None:
    run, other = await two_incidents(store, conn)
    incident_s = (await board.call(run, "pause_for_incident", **MERGE, reason=BLAMES))["paused"]

    taken = await board.call(theirs, "pause", reason=WHY)
    assert taken["status"] == "paused"
    standing = taken["paused"]
    assert (standing["by"], standing["reason"]) == (theirs.caller.identity, WHY)
    assert "incidents" not in standing
    assert datetime.fromisoformat(standing["since"]) > datetime.fromisoformat(incident_s["since"])
    state = await store.pause_state(OPERATOR)
    assert state is not None and state.incidents == ()

    # From then on it is kept as any of theirs is: from both incidents, and from each other.
    for caller in (run, other):
        late = await board.call(caller, "pause_for_incident", **MERGE, reason=BLAMES)
        assert (late["status"], late["paused"]) == ("already-paused", standing)
    for identity in (AS_OPERATOR, AS_RECONCILER):
        again = await board.call(identity, "pause", reason="something else")
        assert again == {"status": "already-paused", "paused": standing}


async def test_only_the_run_that_holds_the_incident_pauses_for_it(
    board: Board, store: Store, conn: psycopg.Connection, app_url: str
) -> None:
    held = await held_page(store, conn)
    work = (await store.create_item(RECONCILER, replace(stage("work"), urgent=True))).item
    await claim(store, conn, work.id, WORK_RUN)

    # By the tool: a run of another stage, and an incident run that does not hold the item.
    for item_id in (work.id, held.id):
        with pytest.raises(ToolError, match="pause_for_incident is an incident run's tool"):
            await board.call(
                as_run(item_id, WORK_RUN, "work"), "pause_for_incident", **MERGE, reason=BLAMES
            )
    with pytest.raises(ToolError, match="is not held by"):
        await board.call(
            as_run(held.id, OTHER_RUN, "incident"), "pause_for_incident", **MERGE, reason=BLAMES
        )

    # By the database, for the item each run holds and for the one it does not.
    worker = Caller(Tier.AGENT, f"run:{WORK_RUN}")
    other = Caller(Tier.AGENT, f"run:{OTHER_RUN}")
    for caller, item_id, why in (
        (worker, work.id, "is a work item"),
        (worker, held.id, "is not held by"),
        (other, held.id, "is not held by"),
        (HOLDER, "zzzzzzzz", "is not held by"),
        (SESSION, held.id, "only the run that holds an incident item"),
        (OPERATOR, held.id, "permission denied"),
        (NIGHTLY, held.id, "permission denied"),
        (RECONCILER, held.id, "permission denied"),
        (DISPATCHER, held.id, "permission denied"),
    ):
        with (
            pytest.raises(errors.InsufficientPrivilege, match=why),
            as_tier(app_url, caller) as tier,
        ):
            tier.execute(FOR_INCIDENT, (item_id, *MERGE.values(), BLAMES))

    # Nor the holding run, once its claim has run out.
    conn.execute(
        "UPDATE items SET claim_expires = now() - interval '1 minute' WHERE id = %s", (held.id,)
    )
    with pytest.raises(ToolError, match="is not held by"):
        await board.call(
            as_run(held.id, INCIDENT_RUN, "incident"), "pause_for_incident", **MERGE, reason=BLAMES
        )
    assert await store.pause_state(OPERATOR) is None


async def test_an_incident_s_pause_names_a_merge_and_a_reason(
    board: Board, store: Store, conn: psycopg.Connection, app_url: str
) -> None:
    held = await held_page(store, conn)
    run = as_run(held.id, INCIDENT_RUN, "incident")
    good = MERGE | {"reason": BLAMES}
    for bad in ({"repo": "press"}, {"number": 0}, {"reason": ""}, {"reason": "x" * 501}):
        with pytest.raises(ToolError):
            await board.call(run, "pause_for_incident", **good | bad)
    for repo, number, reason in (
        ("press", 202, BLAMES),
        (None, 202, BLAMES),
        (REPO, 0, BLAMES),
        (REPO, None, BLAMES),
        (REPO, 202, ""),
    ):
        with pytest.raises(errors.CheckViolation), as_tier(app_url, HOLDER) as tier:
            tier.execute(FOR_INCIDENT, (held.id, repo, number, reason))
    assert await store.pause_state(OPERATOR) is None


async def test_the_operator_resumes_an_incident_s_pause_and_a_later_one_has_none_of_it(
    board: Board, store: Store, conn: psycopg.Connection
) -> None:
    run, other = await two_incidents(store, conn)
    standing = (await board.call(run, "pause_for_incident", **MERGE, reason=BLAMES))["paused"]
    # The run can't lift its own.
    with pytest.raises(ToolError, match="not a tool of this caller's tier"):
        await board.call(run, "resume")
    assert await board.call(AS_OPERATOR, "resume") == {"status": "resumed", "was": standing}
    assert await store.pause_state(OPERATOR) is None

    later = (await board.call(AS_OPERATOR, "pause", reason=WHY))["paused"]
    assert later["by"] == OPERATOR.identity
    assert "incidents" not in later
    await board.call(AS_OPERATOR, "resume")
    # Nor does another incident's pause name the first incident.
    again = await board.call(other, "pause_for_incident", **OTHER_MERGE, reason=BLAMES)
    assert again["status"] == "paused"
    assert again["paused"]["incidents"] == [named(other, OTHER_MERGE)]


async def test_the_dispatcher_reads_the_incidents_and_merges_with_the_queue(
    board: Board, store: Store, conn: psycopg.Connection
) -> None:
    run, other = await two_incidents(store, conn)
    review = (await store.create_item(RECONCILER, replace(stage("review"), subject=pr(202)))).item
    await board.call(run, "pause_for_incident", **MERGE, reason=BLAMES)
    await board.call(other, "pause_for_incident", **OTHER_MERGE, reason=BLAMES)

    paused = (await board.call(AS_DISPATCHER, "list_claimable"))["paused"]
    assert paused["incidents"] == [named(run, MERGE), named(other, OTHER_MERGE)]
    # The other fields are as in any pause, and the blamed merge is no part of the fix.
    assert (paused["by"], paused["reason"]) == (HOLDER.identity, BLAMES)
    assert datetime.fromisoformat(paused["since"]).tzinfo is not None
    with pytest.raises(Paused, match="the factory is paused"):
        await store.claim_item(
            DISPATCHER, review.id, "20260101-review-01", 30, seat="tokyo", seat_type="normal"
        )


# ---- what an incident's pause lets through (homelab#4598) ----


async def let_in(
    store: Store, conn: psycopg.Connection, item_id: str, run: str, seat_type: str = "normal"
) -> bool:
    """Whether the pause lets the item be claimed for the run, which then holds it. A page's
    five minutes are over."""
    conn.execute("UPDATE items SET not_before = now() WHERE id = %s", (item_id,))
    try:
        await store.claim_item(DISPATCHER, item_id, run, 30, seat=seat_of(run), seat_type=seat_type)
    except Paused:
        return False
    return True


async def written(board: Board, item: dict[str, Any]) -> str:
    """A stage's item, as the reconciler writes it; its ID."""
    created = await board.call(AS_RECONCILER, "write_stage_item", item=item)
    assert created["status"] == "created", created
    return created["item"]["id"]


def review(pull: dict[str, Any], **fields: Any) -> dict[str, Any]:
    return {"kind": "review", "head_sha": SHA_A} | pull | fields


def deploy_check(pull: dict[str, Any], **fields: Any) -> dict[str, Any]:
    return {"kind": "deploy-check", "merge_sha": SHA_B} | pull | fields


async def paused_for_an_incident(
    board: Board, store: Store, conn: psycopg.Connection
) -> tuple[Identity, Identity]:
    """The first incident's pause: its run, and the run of an incident that is not in it."""
    run, other = await two_incidents(store, conn)
    await board.call(run, "pause_for_incident", **MERGE, reason=BLAMES)
    return run, other


async def ask_for_work(board: Board, run: Identity, issue: int = 101) -> dict[str, Any]:
    """The answer to an incident run that writes the issue's work item."""
    ticket = TICKET | {"number": issue}
    return await board.call(run, "write_work_item", repo=REPO, files=FILES, issue=ticket)


async def close_work(board: Board, item_id: str, run: str, result: dict[str, Any]) -> None:
    await board.call(as_run(item_id, run, "work"), "close_my_item", result=result)


async def fix_opened(board: Board, store: Store, conn: psycopg.Connection, run: Identity) -> None:
    """The incident run's work item, whose own run has closed naming the fix's PR."""
    work = (await ask_for_work(board, run))["item"]["id"]
    assert await let_in(store, conn, work, WORK_RUN)
    await close_work(board, work, WORK_RUN, FIXED)


async def test_an_incident_s_pause_lets_any_incident_health_and_digest_item_through(
    board: Board, store: Store, conn: psycopg.Connection
) -> None:
    await paused_for_an_incident(board, store, conn)
    later = await page(store, FAN_GROUP)
    health = (await store.create_item(RECONCILER, stage("health"))).item
    digest = (await store.create_item(RECONCILER, stage("digest"))).item
    assess = (await store.create_item(RECONCILER, stage("assess"))).item

    assert await let_in(store, conn, later.id, "20260101-incident-03")
    assert await let_in(store, conn, health.id, "20260101-health-01")
    assert await let_in(store, conn, digest.id, "20260101-digest-01")
    assert not await let_in(store, conn, assess.id, "20260101-assess-01")


async def test_an_incident_s_pause_lets_an_approver_through_for_an_incident_s_run_only(
    board: Board, store: Store, conn: psycopg.Connection
) -> None:
    work = (await store.create_item(RECONCILER, replace(stage("work", 102), urgent=True))).item
    await claim(store, conn, work.id, WORK_RUN)
    await paused_for_an_incident(board, store, conn)

    async def opened(request: str, run: str) -> str:
        answer = await board.call(AS_GATEWAY, "open_approver", request=request, run=run)
        assert answer["status"] == "opened"
        return answer["item"]["id"]

    for_incident = await opened("press-restart-1", INCIDENT_RUN)
    # An incident that is not in the pause counts too.
    for_other = await opened("press-restart-2", OTHER_RUN)
    for_work = await opened("press-restart-3", WORK_RUN)
    assert await let_in(store, conn, for_incident, "20260101-approver-01", "approver")
    assert await let_in(store, conn, for_other, "20260101-approver-02", "approver")
    assert not await let_in(store, conn, for_work, "20260101-approver-03", "approver")


async def test_an_incident_s_pause_lets_the_fix_s_work_and_its_continuations_through(
    board: Board, store: Store, conn: psycopg.Connection
) -> None:
    run, _ = await paused_for_an_incident(board, store, conn)
    more = FIXED | {"more": True}
    second, third, never = (f"20260101-work-0{number}" for number in (2, 3, 9))

    first = (await ask_for_work(board, run))["item"]["id"]
    another = (await store.create_item(RECONCILER, stage("work", 102))).item
    assert not await let_in(store, conn, another.id, never)
    # The PR is not the fix's until a run of the fix has named it.
    continuation = await written(board, WORK)
    assert not await let_in(store, conn, continuation, never)

    assert await let_in(store, conn, first, WORK_RUN)
    await close_work(board, first, WORK_RUN, more)
    assert await let_in(store, conn, continuation, second)
    await close_work(board, continuation, second, more)
    elsewhere = await written(board, WORK | {"number": 204})
    assert not await let_in(store, conn, elsewhere, never)

    # The PR is live and more follows: the board writes the issue's next item.
    checker = "20260101-deploy-check-01"
    check = await written(board, deploy_check(FIX, issues=[TICKET]))
    assert await let_in(store, conn, check, checker)
    await board.call(as_run(check, checker, "deploy-check"), "close_my_item", result=RESULT)
    [follows] = [
        item for item in await store.list_open(RECONCILER) if item.created_by == "process:board"
    ]
    assert (follows.kind, follows.fields["follows"]) == ("work", FIX)
    assert await let_in(store, conn, follows.id, third)


async def test_an_incident_s_pause_lets_through_the_work_of_its_own_incidents_only(
    board: Board, store: Store, conn: psycopg.Connection
) -> None:
    _, other = await paused_for_an_incident(board, store, conn)
    theirs = (await ask_for_work(board, other, 103))["item"]["id"]
    assert not await let_in(store, conn, theirs, WORK_RUN)
    # Once its incident joins the pause, the work it wrote before does too.
    await board.call(other, "pause_for_incident", **OTHER_MERGE, reason=BLAMES)
    assert await let_in(store, conn, theirs, WORK_RUN)


async def test_an_incident_s_pause_lets_an_open_work_item_through_once_its_run_was_returned_it(
    board: Board, store: Store, conn: psycopg.Connection
) -> None:
    run, _ = await paused_for_an_incident(board, store, conn)
    standing = (await store.create_item(RECONCILER, stage("work"))).item
    assert not await let_in(store, conn, standing.id, WORK_RUN)

    answer = await ask_for_work(board, run)
    assert (answer["status"], answer["item"]["id"]) == ("already open", standing.id)
    # The item still says who wrote it.
    assert (await store.get_item(OPERATOR, standing.id)).created_by == RECONCILER.identity
    assert await let_in(store, conn, standing.id, WORK_RUN)


async def test_an_incident_s_pause_lets_the_fix_s_pr_be_reviewed_and_checked(
    board: Board, store: Store, conn: psycopg.Connection
) -> None:
    run, _ = await paused_for_an_incident(board, store, conn)
    await fix_opened(board, store, conn, run)
    for item, reviewer in (
        (review(FIX), "20260101-review-01"),
        (deploy_check(FIX), "20260101-deploy-check-01"),
    ):
        assert await let_in(store, conn, await written(board, item), reviewer)
    # Another PR: the one the incident blames, and one of the same number elsewhere.
    for pull in (MERGE, {"repo": "example/other", "number": FIX["number"]}):
        for item, reviewer in (
            (review(pull), "20260101-review-02"),
            (deploy_check(pull), "20260101-deploy-check-02"),
        ):
            assert not await let_in(store, conn, await written(board, item), reviewer)


async def test_an_incident_s_pause_lets_a_digest_pr_through_that_carries_the_fix(
    board: Board, store: Store, conn: psycopg.Connection
) -> None:
    run, _ = await paused_for_an_incident(board, store, conn)
    await fix_opened(board, store, conn, run)
    for number, (item, reviewer) in enumerate(
        ((review, "20260101-review-0"), (deploy_check, "20260101-deploy-check-0")), start=1
    ):
        carrying = await written(board, item(DIGEST, carries=[OTHER_MERGE, FIX]))
        assert await let_in(store, conn, carrying, f"{reviewer}{number}")
        # One that names no merge, and one that names another.
        silent = await written(board, item(DIGEST | {"number": 32}))
        assert "carries" not in (await store.get_item(OPERATOR, silent)).fields
        assert not await let_in(store, conn, silent, f"{reviewer}8")
        another = await written(board, item(DIGEST | {"number": 33}, carries=[OTHER_MERGE]))
        assert not await let_in(store, conn, another, f"{reviewer}9")


async def test_the_dispatcher_reads_what_an_incident_s_pause_lets_through(
    board: Board, store: Store, conn: psycopg.Connection
) -> None:
    async def listed() -> dict[str, Any]:
        return await board.call(AS_DISPATCHER, "list_claimable")

    plain = await listed()
    assert "let_through" not in plain
    run, _ = await paused_for_an_incident(board, store, conn)
    assert (await listed())["let_through"] == {"items": [], "prs": []}
    await fix_opened(board, store, conn, run)
    of_fix = await written(board, review(FIX))
    of_blamed = await written(board, review(MERGE))
    of_digest = await written(board, review(DIGEST, carries=[FIX]))
    health = (await store.create_item(RECONCILER, stage("health"))).item

    answer = await listed()
    # The whole queue, with the pause as it was, and beside them what is let through.
    assert [entry["id"] for entry in answer["items"]] == [health.id, of_fix, of_blamed, of_digest]
    assert set(answer) == set(plain) | {"let_through"}
    assert set(answer["paused"]) == {"since", "by", "reason", "incidents"}
    assert answer["let_through"] == {
        "items": [health.id, of_fix, of_digest],
        "prs": [DIGEST, FIX],
    }

    # A digest PR is named after its review closed, until a newer item says it carries none.
    await store.close_item(RECONCILER, of_digest, Resolution.SUPERSEDED, {"cause": "head-moved"})
    assert (await listed())["let_through"] == {"items": [health.id, of_fix], "prs": [DIGEST, FIX]}
    await written(board, review(DIGEST))
    assert (await listed())["let_through"] == {"items": [health.id, of_fix], "prs": [FIX]}

    await board.call(AS_OPERATOR, "resume")
    assert set(await listed()) == set(plain)


@pytest.mark.parametrize("taken_over", [True, False])
@pytest.mark.parametrize("theirs", [AS_OPERATOR, AS_RECONCILER], ids=lambda i: i.caller.identity)
async def test_the_operator_s_and_the_reconciler_s_pause_let_health_and_digest_through_only(
    board: Board, store: Store, conn: psycopg.Connection, theirs: Identity, taken_over: bool
) -> None:
    run, _ = await two_incidents(store, conn)
    if taken_over:
        await board.call(run, "pause_for_incident", **MERGE, reason=BLAMES)
    await fix_opened(board, store, conn, run)
    asked = await board.call(
        AS_GATEWAY, "open_approver", request="press-restart-1", run=INCIDENT_RUN
    )
    held_back = [
        ((await page(store, FAN_GROUP)).id, "20260101-incident-03", "normal"),
        (asked["item"]["id"], "20260101-approver-01", "approver"),
        (await written(board, WORK), "20260101-work-02", "normal"),
        (await written(board, review(FIX)), "20260101-review-01", "normal"),
        (await written(board, deploy_check(FIX)), "20260101-deploy-check-01", "normal"),
        (await written(board, review(DIGEST, carries=[FIX])), "20260101-review-02", "normal"),
    ]
    health = (await store.create_item(RECONCILER, stage("health"))).item
    digest = (await store.create_item(RECONCILER, stage("digest"))).item

    paused = await board.call(theirs, "pause", reason=WHY)
    assert paused["paused"]["by"] == theirs.caller.identity
    for item_id, claimer, seat_type in held_back:
        assert not await let_in(store, conn, item_id, claimer, seat_type)
    assert "let_through" not in await board.call(AS_DISPATCHER, "list_claimable")
    assert await let_in(store, conn, health.id, "20260101-health-01")
    assert await let_in(store, conn, digest.id, "20260101-digest-01")


async def test_only_an_incident_s_run_asks_for_a_work_item(
    store: Store, conn: psycopg.Connection, app_url: str
) -> None:
    held = await held_page(store, conn)
    work = (await store.create_item(RECONCILER, replace(stage("work", 102), urgent=True))).item
    await claim(store, conn, work.id, WORK_RUN)
    standing = (await store.create_item(RECONCILER, stage("work"))).item
    other_kind = (await store.create_item(RECONCILER, stage("review"))).item

    worker = Caller(Tier.AGENT, f"run:{WORK_RUN}")
    for caller, why in (
        (worker, "only the run that holds an incident item"),
        (SESSION, "only the run that holds an incident item"),
        (OPERATOR, "permission denied"),
        (RECONCILER, "permission denied"),
        (DISPATCHER, "permission denied"),
    ):
        with (
            pytest.raises(errors.InsufficientPrivilege, match=why),
            as_tier(app_url, caller) as tier,
        ):
            tier.execute(ASK, (standing.id,))
    for item_id in (held.id, other_kind.id, "zzzzzzzz"):
        with (
            pytest.raises(errors.CheckViolation, match="is not an issue's work item"),
            as_tier(app_url, HOLDER) as tier,
        ):
            tier.execute(ASK, (item_id,))

    asked: LiteralString = "SELECT item_id, incident_id FROM incident_asks"
    assert conn.execute(asked).fetchall() == []
    # Asked twice, it is recorded once; a closed item is not the fix's.
    with as_tier(app_url, HOLDER) as tier:
        for _ in range(2):
            assert tier.execute(ASK, (standing.id,)).fetchone() == (True,)
    await store.close_item(RECONCILER, standing.id, Resolution.SUPERSEDED, {"cause": "closed"})
    with as_tier(app_url, HOLDER) as tier:
        assert tier.execute(ASK, (standing.id,)).fetchone() == (False,)
    assert conn.execute(asked).fetchall() == [(standing.id, held.id)]

    # The process tier reads the table, and no tier writes it.
    with as_tier(app_url, DISPATCHER) as tier:
        assert tier.execute(asked).fetchall() == [(standing.id, held.id)]
    refused: list[tuple[Caller, LiteralString]] = [(OPERATOR, asked), (HOLDER, asked)]
    for caller in (OPERATOR, HOLDER, DISPATCHER):
        refused.append((caller, "INSERT INTO incident_asks SELECT id, id FROM items"))
        refused.append((caller, "DELETE FROM incident_asks"))
    for caller, statement in refused:
        with pytest.raises(errors.InsufficientPrivilege), as_tier(app_url, caller) as tier:
            tier.execute(statement)
    assert conn.execute(
        "SELECT relrowsecurity, relforcerowsecurity, pg_get_userbyid(relowner) "
        "FROM pg_class WHERE relname = 'incident_asks'"
    ).fetchone() == (True, True, "board_owner")


async def test_the_metrics_export_the_pause(board: Board, store: Store) -> None:
    def exported() -> float | None:
        return REGISTRY.get_sample_value("factory_board_paused")

    assert (await store.stats(METRICS)).paused is False
    metrics.show(await store.stats(METRICS))
    assert exported() == 0
    await board.call(AS_OPERATOR, "pause", reason=WHY)
    metrics.show(await store.stats(METRICS))
    assert exported() == 1
    await board.call(AS_OPERATOR, "resume")
    metrics.show(await store.stats(METRICS))
    assert exported() == 0
