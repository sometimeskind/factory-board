"""What the tool gateway granted a run (homelab#4471): the gateway alone sends the board its
copy, typed and bounded, for a run that was claimed; a later send can only mark it ended, and
add its undo and the outcome (homelab#4539); the operator alone revokes one, and the gateway
reads that back until the change is undone, with the grants whose item closed; the run's claim,
its item and the operator's list show it, and a change that stays writes the operator an item.
The board and its helpers are test_server.py's. Every repo, number, run and name here is
invented.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import Any, LiteralString

import psycopg
import pytest
import test_server
from fastmcp import Client
from fastmcp.exceptions import ToolError
from helpers import DISPATCHER, NIGHTLY, OPERATOR, RECONCILER, RUN, SESSION, as_tier
from psycopg import errors
from test_run_tools import RUN_ID, as_run, running
from test_server import (
    AS_DISPATCHER,
    AS_GATEWAY,
    AS_NIGHTLY,
    AS_OPERATOR,
    AS_RECONCILER,
    AS_SESSION,
    RESULT,
    REVIEW,
    Board,
    claim,
    lapse,
)

from factory_board.auth import Identity
from factory_board.store import (
    Caller,
    GrantConflict,
    InvalidItem,
    NewGrant,
    NotPermitted,
    Store,
    UnknownGrant,
    UnknownRun,
)

board = test_server.board

GATEWAY = AS_GATEWAY.caller
SECOND_RUN = "20260101-deploy-check-02"
REVIEW_RUN = "20260101-review-01"
NOW = datetime.now(UTC)
EXPIRES = NOW + timedelta(hours=6)
ID = "press-restart-1"
GRANT: dict[str, Any] = {
    "grant": ID,
    "run": RUN_ID,
    "capability": "rollout-restart",
    "target": "widgets/deployment/press",
    "justification": "The press did not take its new config.",
    "granted_by": "policy: rollout-restart",
    "expires": EXPIRES.isoformat(),
}
ENDS = ["expired", "revoked", "claim-ended"]
UNDO = "The press goes back to 3 replicas."
HOLDER = OPERATOR.identity


@pytest.fixture
def owner(migrated: None, owner_url: str) -> Any:
    with psycopg.connect(owner_url, autocommit=True) as connection:
        yield connection


def stored(owner: psycopg.Connection) -> list[tuple[Any, ...]]:
    """Every row, whole: nothing changed when it reads the same."""
    return owner.execute("SELECT * FROM gateway_grants ORDER BY id").fetchall()


def new_grant(**change: Any) -> NewGrant:
    """GRANT as the store takes it."""
    values: dict[str, Any] = {
        "id": ID,
        "run": RUN_ID,
        "capability": GRANT["capability"],
        "target": GRANT["target"],
        "justification": GRANT["justification"],
        "granted_by": GRANT["granted_by"],
        "expires_at": EXPIRES,
    }
    return NewGrant(**(values | change))


async def send(board: Board, **change: Any) -> dict[str, Any]:
    return await board.call(AS_GATEWAY, "record_grant", **(GRANT | change))


async def revoke(board: Board, grant: str = ID) -> dict[str, Any]:
    return await board.call(AS_OPERATOR, "revoke", grant=grant)


async def revokes(board: Board) -> list[str]:
    return (await board.call(AS_GATEWAY, "list_revokes"))["grants"]


async def closed_items(board: Board) -> list[str]:
    return (await board.call(AS_GATEWAY, "list_revokes"))["closed"]


async def operator_items(board: Board) -> list[dict[str, Any]]:
    return (await board.call(AS_OPERATOR, "list_items"))["items"]


async def live(board: Board) -> list[str]:
    return [entry["grant"] for entry in (await board.call(AS_OPERATOR, "list_grants"))["grants"]]


def recent(value: str) -> bool:
    return abs(datetime.now(UTC) - datetime.fromisoformat(value)) < timedelta(minutes=1)


def shown(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The entries without the times the board stamped, each of which is a recent one, and
    with the expiry spelled as it was sent."""
    out: list[dict[str, Any]] = []
    for entry in entries:
        stamped = {"recorded_at", "ended_at", "revoked_at"} & set(entry)
        assert "recorded_at" in stamped
        assert all(recent(entry[name]) for name in stamped)
        expires = datetime.fromisoformat(entry["expires"]).astimezone(UTC).isoformat()
        kept = {key: value for key, value in entry.items() if key not in stamped}
        out.append(kept | {"expires": expires})
    return out


LIVE = GRANT | {"state": "live"}


async def on_the_claims(board: Board, item_id: str, reader: Identity) -> dict[str, Any]:
    """Each run's `grants` on its claim in get_item; None for a claim that shows none."""
    item = await board.call(reader, "get_item", item_id=item_id)
    return {entry["run"]: entry.get("grants") for entry in item["claims"]}


async def in_the_pipeline(board: Board, item_id: str) -> dict[str, Any]:
    """The item in list_pipeline_items, open or closed."""
    since = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    listed = await board.call(AS_RECONCILER, "list_pipeline_items", closed_since=since)
    return next(entry for entry in listed["items"] if entry["id"] == item_id)


async def state(board: Board, item_id: str) -> str:
    """The state of the first run's one grant."""
    [entry] = (await on_the_claims(board, item_id, AS_OPERATOR))[RUN_ID]
    return entry["state"]


# ---- who sends one ----


async def test_the_gateway_records_a_grant_of_a_claimed_run(
    board: Board, owner: psycopg.Connection
) -> None:
    await running(board)
    assert await send(board) == {
        "status": "recorded",
        "grant": ID,
        "run": RUN_ID,
        "state": "live",
    }
    row = owner.execute(
        "SELECT id, run, capability, target, justification, granted_by, expires_at, ended, "
        "ended_at, revoked_at, revoked_by FROM gateway_grants"
    ).fetchall()
    facts = [value for key, value in GRANT.items() if key != "expires"]
    assert row == [(*facts, EXPIRES, None, None, None, None)]


async def test_a_grant_is_recorded_after_the_claim_ended_too(
    board: Board, owner: psycopg.Connection
) -> None:
    """The gateway may send late, and one it sends for the first time may have ended."""
    _, item_id, _ = await running(board)
    lapse(owner, item_id)
    assert (await send(board))["status"] == "recorded"
    late = await send(board, grant="late", ended="claim-ended")
    assert (late["status"], late["state"]) == ("recorded", "claim-ended")


OTHER_IDENTITIES = [AS_SESSION, AS_NIGHTLY, AS_RECONCILER, AS_DISPATCHER]
OTHERS = [SESSION, RUN, NIGHTLY, RECONCILER, DISPATCHER]


@pytest.mark.parametrize(
    "identity", [AS_OPERATOR, *OTHER_IDENTITIES], ids=lambda i: i.caller.identity
)
async def test_every_other_caller_is_refused(
    board: Board, owner: psycopg.Connection, identity: Identity
) -> None:
    """Neither a new grant, nor a longer one, nor an end."""
    await running(board)
    await send(board)
    before = stored(owner)
    longer = (EXPIRES + timedelta(hours=1)).isoformat()
    changes: list[dict[str, Any]] = [{"grant": "mine"}, {"expires": longer}, {"ended": "expired"}]
    for change in changes:
        with pytest.raises(ToolError, match="not a tool of this caller's tier"):
            await board.call(identity, "record_grant", **(GRANT | change))
    with pytest.raises(ToolError, match="not a tool of this caller's tier"):
        await board.call(identity, "list_revokes")
    assert stored(owner) == before


async def test_the_run_itself_is_refused(board: Board, owner: psycopg.Connection) -> None:
    run, _, _ = await running(board)
    with pytest.raises(ToolError, match="not a tool of this caller's tier"):
        await board.call(run, "record_grant", **GRANT)
    assert stored(owner) == []
    await send(board)
    with pytest.raises(ToolError, match="not a tool of this caller's tier"):
        await board.call(run, "revoke", grant=ID)


async def test_two_tools_take_a_grant_and_no_other(board: Board) -> None:
    """record_grant is the gateway's alone and revoke only takes away."""
    async with Client(board.server) as client:
        tools = [tool.model_dump(by_alias=True) for tool in await client.list_tools()]
    takes = {tool["name"]: set(tool["inputSchema"].get("properties", {})) for tool in tools}
    assert {name for name, fields in takes.items() if "grant" in fields} == {
        "record_grant",
        "revoke",
    }
    assert takes["revoke"] == {"grant"}


@pytest.mark.parametrize("caller", [OPERATOR, *OTHERS], ids=lambda c: c.identity)
async def test_postgres_refuses_every_other_caller_too(
    board: Board, store: Store, owner: psycopg.Connection, caller: Caller
) -> None:
    await running(board)
    with pytest.raises(NotPermitted):
        await store.record_grant(caller, new_grant(), HOLDER)
    assert stored(owner) == []


@pytest.mark.parametrize("caller", [OPERATOR, *OTHERS, GATEWAY], ids=lambda c: c.identity)
async def test_every_tier_reads_the_table_and_none_writes_it(
    board: Board, app_url: str, caller: Caller
) -> None:
    await running(board)
    await send(board)
    with as_tier(app_url, caller) as conn:
        assert conn.execute("SELECT id FROM gateway_grants").fetchall() == [(ID,)]
    writes: list[LiteralString] = [
        "INSERT INTO gateway_grants "
        "(id, run, capability, target, justification, granted_by, expires_at) "
        "SELECT 'mine', run, capability, target, justification, granted_by, expires_at "
        "FROM gateway_grants",
        "UPDATE gateway_grants SET expires_at = expires_at + interval '1 hour'",
        "UPDATE gateway_grants SET revoked_at = NULL, revoked_by = NULL",
        "DELETE FROM gateway_grants",
    ]
    for statement in writes:
        with pytest.raises(errors.InsufficientPrivilege), as_tier(app_url, caller) as conn:
            conn.execute(statement)


def test_the_table_and_its_functions_are_the_owner_s(owner: psycopg.Connection) -> None:
    assert owner.execute(
        "SELECT relrowsecurity, relforcerowsecurity, pg_get_userbyid(relowner) "
        "FROM pg_class WHERE relname = 'gateway_grants'"
    ).fetchall() == [(True, True, "board_owner")]
    rows = owner.execute(
        "SELECT proname, prosecdef, proconfig, pg_get_userbyid(proowner), proacl::text "
        "FROM pg_proc WHERE proname IN ('record_gateway_grant', 'revoke_gateway_grant') "
        "ORDER BY proname"
    ).fetchall()
    assert [row[0] for row in rows] == ["record_gateway_grant", "revoke_gateway_grant"]
    for (_, definer, config, function_owner, acl), tier in zip(
        rows, ("board_process", "board_operator"), strict=True
    ):
        assert (definer, config) == (True, ["search_path=pg_catalog, pg_temp"])
        assert function_owner == "board_owner"
        others = {"board_operator", "board_agent", "board_process"} - {tier}
        assert f"{tier}=X" in acl and not any(other in acl for other in others)
        assert "{=X" not in acl and ",=X" not in acl  # nothing for PUBLIC


# ---- what is refused ----


async def test_a_run_that_was_never_claimed_is_refused(
    board: Board, store: Store, owner: psycopg.Connection
) -> None:
    with pytest.raises(ToolError, match=f"no claim was made for run {RUN_ID}"):
        await send(board)
    with pytest.raises(UnknownRun):
        await store.record_grant(GATEWAY, new_grant(), HOLDER)
    assert stored(owner) == []


BAD: dict[str, dict[str, Any]] = {
    "an unknown field": {"note": "x"},
    "a state": {"state": "live"},
    "an ID with a space": {"grant": "press restart"},
    "an ID past its bound": {"grant": "a" * 65},
    "an empty ID": {"grant": ""},
    "a run outside its pattern": {"run": "../x"},
    "a capability in capitals": {"capability": "Delete"},
    "a capability past its bound": {"capability": "a" * 41},
    "a target past its bound": {"target": "a" * 2001},
    "an empty target": {"target": ""},
    "a target on two lines": {"target": "one\ntwo"},
    "no target": {"target": None},
    "a justification past its bound": {"justification": "a" * 301},
    "an empty justification": {"justification": ""},
    "a justification on two lines": {"justification": "one\ntwo"},
    "a granted_by past its bound": {"granted_by": "a" * 101},
    "an empty granted_by": {"granted_by": ""},
    "a granted_by on two lines": {"granted_by": "one\ntwo"},
    "an expiry that is no time": {"expires": "soon"},
    "an expiry with no offset": {"expires": EXPIRES.replace(tzinfo=None).isoformat()},
    "an expiry past a week": {"expires": (NOW + timedelta(days=8)).isoformat()},
    "an expiry long gone": {"expires": (NOW - timedelta(days=8)).isoformat()},
    "no expiry": {"expires": None},
    "an end off the list": {"ended": "done"},
    "an undo past its bound": {"undo": "a" * 301},
    "an empty undo": {"undo": ""},
    "an undo on two lines": {"undo": "one\ntwo"},
    "an outcome off the list": {"undo": UNDO, "outcome": "reverted"},
    "an outcome with no undo": {"outcome": "kept"},
}


@pytest.mark.parametrize("change", BAD.values(), ids=list(BAD))
async def test_what_is_not_typed_and_bounded_is_refused(
    board: Board, owner: psycopg.Connection, change: dict[str, Any]
) -> None:
    await running(board)
    with pytest.raises(ToolError):
        await send(board, **change)
    assert stored(owner) == []


async def test_a_text_at_its_bound_is_stored(board: Board, owner: psycopg.Connection) -> None:
    _, item_id, _ = await running(board)
    longest = {
        "grant": "a" * 64,
        "capability": "b" * 40,
        "target": "c" * 2000,
        "justification": "d" * 300,
        "granted_by": "e" * 100,
        "undo": "f" * 300,
    }
    assert (await send(board, **longest))["status"] == "recorded"
    assert owner.execute(
        "SELECT id, capability, target, justification, granted_by, undo FROM gateway_grants"
    ).fetchall() == [tuple(longest.values())]
    # And it is read back whole.
    entries = (await on_the_claims(board, item_id, AS_OPERATOR))[RUN_ID]
    assert shown(entries) == [LIVE | longest]


async def test_the_tool_s_input_check_refuses_a_target_past_its_bound(board: Board) -> None:
    """Before the database does, whose refusal names its constraint."""
    await running(board)
    with pytest.raises(ToolError, match="at most 2000 characters"):
        await send(board, target="a" * 2001)


def insert(owner: psycopg.Connection, **change: Any) -> None:
    """A row the owner writes, past the tool: only the table's own checks hold it."""
    row = {
        "id": ID,
        "run": RUN_ID,
        "capability": GRANT["capability"],
        "target": GRANT["target"],
        "justification": GRANT["justification"],
        "granted_by": GRANT["granted_by"],
        "expires_at": EXPIRES,
        "ended": None,
        "revoked_by": None,
        "undo": None,
        "outcome": None,
    }
    owner.execute(
        "INSERT INTO gateway_grants (id, run, capability, target, justification, "
        "granted_by, expires_at, ended, revoked_by, undo, outcome) "
        "VALUES (%(id)s, %(run)s, %(capability)s, %(target)s, %(justification)s, "
        "%(granted_by)s, %(expires_at)s, %(ended)s, %(revoked_by)s, %(undo)s, %(outcome)s)",
        row | change,
    )


async def test_the_table_takes_a_target_at_its_bound(
    board: Board, owner: psycopg.Connection
) -> None:
    await running(board)
    insert(owner, target="a" * 2000)
    assert owner.execute("SELECT target FROM gateway_grants").fetchall() == [("a" * 2000,)]


@pytest.mark.parametrize(
    "column, value",
    [
        ("id", "press restart"),
        ("id", "a" * 65),
        ("capability", "Delete"),
        ("capability", "a" * 41),
        ("target", ""),
        ("target", "a" * 2001),
        ("target", "one\ntwo"),
        ("justification", ""),
        ("justification", "a" * 301),
        ("justification", "one\ntwo"),
        ("granted_by", ""),
        ("granted_by", "a" * 101),
        ("granted_by", "one\ntwo"),
        ("expires_at", NOW + timedelta(days=8)),
        ("expires_at", NOW - timedelta(days=8)),
        ("expires_at", "infinity"),
        ("ended", "done"),
        # An end or a revoke with no time.
        ("ended", "expired"),
        ("revoked_by", "human:operator"),
        ("undo", ""),
        ("undo", "a" * 301),
        ("undo", "one\ntwo"),
        ("outcome", "reverted"),
        # An outcome with no undo.
        ("outcome", "kept"),
    ],
)
async def test_the_table_holds_the_same_bounds(
    board: Board, owner: psycopg.Connection, column: str, value: Any
) -> None:
    await running(board)
    with pytest.raises(errors.CheckViolation):
        insert(owner, **{column: value})


# ---- a grant's facts don't change ----


@pytest.mark.parametrize("end", ENDS)
async def test_a_second_send_marks_it_ended_once(
    board: Board, owner: psycopg.Connection, end: str
) -> None:
    await running(board)
    await send(board)
    before = stored(owner)
    again = await send(board)
    assert (again["status"], again["state"]) == ("unchanged", "live")
    assert stored(owner) == before

    ended = await send(board, ended=end)
    assert (ended["status"], ended["state"]) == ("ended", end)
    after = stored(owner)
    assert (await send(board, ended=end))["status"] == "unchanged"
    # Not live again, and not ended otherwise.
    for other in [None, *(one for one in ENDS if one != end)]:
        with pytest.raises(ToolError, match=f"grant {ID} has ended"):
            await send(board, ended=other)
    assert stored(owner) == after


OTHER_FACTS: dict[str, dict[str, Any]] = {
    "run": {"run": SECOND_RUN},
    "capability": {"capability": "delete"},
    "target": {"target": "widgets/deployment/vent"},
    "justification": {"justification": "Another reason."},
    "granted_by": {"granted_by": "human:operator"},
    "a later expiry": {"expires": (EXPIRES + timedelta(hours=1)).isoformat()},
    "an earlier expiry": {"expires": (EXPIRES - timedelta(hours=1)).isoformat()},
}


@pytest.mark.parametrize("change", OTHER_FACTS.values(), ids=list(OTHER_FACTS))
@pytest.mark.parametrize("end", [None, "expired"], ids=["live", "ended"])
async def test_a_second_send_can_t_change_a_fact(
    board: Board, owner: psycopg.Connection, change: dict[str, Any], end: str | None
) -> None:
    _, item_id, _ = await running(board)
    await board.call(AS_DISPATCHER, "release", item_id=item_id, reason="stopped")
    # The other run was claimed too: it is the change that is refused, not the run.
    await claim(board, item_id, SECOND_RUN)
    await send(board, ended=end)
    before = stored(owner)
    # Nor along with an end.
    for ended in (None, "expired"):
        with pytest.raises(ToolError, match=f"grant {ID} is recorded with other facts"):
            await send(board, **(change | {"ended": ended}))
    assert stored(owner) == before


async def test_the_store_says_which_send_is_refused(board: Board, store: Store) -> None:
    await running(board)
    assert (await store.record_grant(GATEWAY, new_grant(), HOLDER))[0] == "recorded"
    with pytest.raises(GrantConflict):
        await store.record_grant(GATEWAY, new_grant(target="widgets/deployment/vent"), HOLDER)
    assert (await store.record_grant(GATEWAY, new_grant(ended="expired"), HOLDER))[0] == "ended"
    with pytest.raises(GrantConflict):
        await store.record_grant(GATEWAY, new_grant(), HOLDER)


# ---- the undo and the outcome (homelab#4539) ----


def undo_and_outcome(owner: psycopg.Connection) -> list[tuple[Any, ...]]:
    return owner.execute("SELECT undo, outcome FROM gateway_grants ORDER BY id").fetchall()


@pytest.mark.parametrize("end", [None, *ENDS])
async def test_a_later_send_adds_the_undo_once(
    board: Board, owner: psycopg.Connection, end: str | None
) -> None:
    """While the grant is live, and after it has ended too."""
    await running(board)
    await send(board, ended=end)
    added = await send(board, ended=end, undo=UNDO)
    assert (added["status"], added["state"]) == ("updated", end or "live")
    assert undo_and_outcome(owner) == [(UNDO, None)]

    before = stored(owner)
    assert (await send(board, ended=end, undo=UNDO))["status"] == "unchanged"
    # A send that leaves it out says nothing about it.
    assert (await send(board, ended=end))["status"] == "unchanged"
    with pytest.raises(ToolError, match=f"grant {ID} is recorded with another undo"):
        await send(board, ended=end, undo="The press goes back to 2 replicas.")
    assert stored(owner) == before


async def test_the_first_send_and_an_end_may_carry_the_undo(
    board: Board, owner: psycopg.Connection
) -> None:
    await running(board)
    assert (await send(board, undo=UNDO))["status"] == "recorded"
    assert (await send(board, grant="second"))["status"] == "recorded"
    ended = await send(board, grant="second", ended="expired", undo=UNDO, outcome="undone")
    assert (ended["status"], ended["state"]) == ("ended", "expired")
    assert undo_and_outcome(owner) == [(UNDO, None), (UNDO, "undone")]
    # The end alone takes neither away.
    assert (await send(board, ended="expired"))["status"] == "ended"
    assert undo_and_outcome(owner) == [(UNDO, None), (UNDO, "undone")]


async def test_an_undo_with_another_fact_or_a_lost_end_changes_nothing(
    board: Board, owner: psycopg.Connection
) -> None:
    await running(board)
    await send(board, ended="expired")
    before = stored(owner)
    with pytest.raises(ToolError, match="has ended"):
        await send(board, undo=UNDO)
    with pytest.raises(ToolError, match="other facts"):
        await send(board, ended="expired", undo=UNDO, target="widgets/deployment/vent")
    assert stored(owner) == before


async def test_an_outcome_needs_an_undo(board: Board, owner: psycopg.Connection) -> None:
    await running(board)
    await send(board)
    before = stored(owner)
    for outcome in ("kept", "undone"):
        # Nor along with an end, which is not written either.
        for end in (None, "expired"):
            with pytest.raises(ToolError, match=f"grant {ID} has no undo"):
                await send(board, outcome=outcome, ended=end)
    assert stored(owner) == before
    assert await operator_items(board) == []
    # The undo may come with it.
    assert (await send(board, undo=UNDO, outcome="undone"))["status"] == "updated"
    assert undo_and_outcome(owner) == [(UNDO, "undone")]


async def test_kept_may_become_undone_and_undone_is_final(
    board: Board, owner: psycopg.Connection
) -> None:
    await running(board)
    await send(board, undo=UNDO)
    assert (await send(board, outcome="kept"))["status"] == "updated"
    assert (await send(board, outcome="kept"))["status"] == "unchanged"
    assert (await send(board))["status"] == "unchanged"
    assert undo_and_outcome(owner) == [(UNDO, "kept")]

    assert (await send(board, outcome="undone"))["status"] == "updated"
    before = stored(owner)
    assert (await send(board, outcome="undone"))["status"] == "unchanged"
    assert (await send(board))["status"] == "unchanged"
    with pytest.raises(ToolError, match=f"the change of grant {ID} is undone"):
        await send(board, outcome="kept")
    with pytest.raises(ToolError, match=f"the change of grant {ID} is undone"):
        await send(board, outcome="kept", ended="expired")
    with pytest.raises(ToolError, match="another undo"):
        await send(board, undo="Something else.", outcome="undone")
    assert stored(owner) == before

    # The grant's own end may still come: that is not the change's.
    assert (await send(board, ended="expired"))["status"] == "ended"
    assert undo_and_outcome(owner) == [(UNDO, "undone")]


# ---- a change that stays (homelab#4539) ----


LONGEST = {
    "grant": "a" * 64,
    "capability": "b" * 40,
    "target": "c" * 2000,
    "undo": "d" * 300,
}
SCALED = {"grant": ID, "capability": "scale", "target": GRANT["target"], "undo": UNDO}


# With each, the target as the item's summary names it: whole up to 200 characters.
@pytest.mark.parametrize(
    "facts, named",
    [
        (SCALED, SCALED["target"]),
        (LONGEST | {"target": "c" * 200}, "c" * 200),
        (LONGEST | {"target": "c" * 201}, "c" * 197 + "..."),
        (LONGEST, "c" * 197 + "..."),
    ],
    ids=["short", "the longest named whole", "the shortest cut", "at the bounds"],
)
@pytest.mark.parametrize("first", [True, False], ids=["the first send", "a later send"])
async def test_a_change_that_stays_writes_the_operator_one_item(
    board: Board, facts: dict[str, Any], named: str, first: bool
) -> None:
    await running(board)
    if not first:
        await send(board, **facts)
        assert await operator_items(board) == []
    await send(board, **facts, outcome="kept")
    [item] = await operator_items(board)
    key = f"grant-kept:{facts['grant']}"
    assert (item["kind"], item["key"], item["subject"]) == ("decision", key, f"finding {key}")
    assert (item["held_by"], item["created_by"]) == (OPERATOR.identity, "process:board")
    assert item["urgent"] is False
    # The grant, what it did on what, and the way back.
    assert f"grant {facts['grant']}, {facts['capability']} on {named}. " in item["summary"]
    assert "`revoke` on that grant ID undoes it" in item["summary"]
    # The grant itself has the target whole.
    [listed] = (await board.call(AS_OPERATOR, "list_grants"))["grants"]
    assert listed["target"] == facts["target"]
    [_, undoing] = item["fields"]["options"]
    assert f"`revoke` on grant {facts['grant']}" in undoing and facts["undo"] in undoing

    # The same send again, an end and an undone change write no second one.
    assert (await send(board, **facts, outcome="kept"))["status"] == "unchanged"
    await send(board, **facts, outcome="kept", ended="claim-ended")
    assert [entry["id"] for entry in await operator_items(board)] == [item["id"]]
    # Nor once the operator has closed it.
    await board.call(AS_OPERATOR, "answer", item_id=item["id"], option=1)
    await send(board, **facts, outcome="kept", ended="claim-ended")
    await send(board, **facts, outcome="undone", ended="claim-ended")
    assert await operator_items(board) == []


async def test_an_undone_change_writes_the_operator_nothing(board: Board) -> None:
    await running(board)
    await send(board, undo=UNDO)
    await send(board, ended="expired", outcome="undone")
    await send(board, grant="second", undo=UNDO, outcome="undone")
    assert await operator_items(board) == []


async def test_two_sends_at_once_write_one_item(board: Board, store: Store) -> None:
    await running(board)
    kept = new_grant(undo=UNDO, outcome="kept")
    sent = await asyncio.gather(*(store.record_grant(GATEWAY, kept, HOLDER) for _ in range(3)))
    assert sorted(status for status, _ in sent) == ["recorded", "unchanged", "unchanged"]
    assert len(await operator_items(board)) == 1


async def test_the_item_about_it_is_held_by_a_person(
    board: Board, store: Store, owner: psycopg.Connection
) -> None:
    await running(board)
    with pytest.raises(InvalidItem, match="held by a person"):
        await store.record_grant(GATEWAY, new_grant(undo=UNDO, outcome="kept"), "process:gateway")
    assert stored(owner) == []


# ---- the operator's revoke ----


async def test_the_operator_revokes_and_the_gateway_reads_it_until_it_ends_it(
    board: Board,
) -> None:
    _, item_id, _ = await running(board)
    await send(board)
    await send(board, grant="other")
    assert await revokes(board) == []

    revoked = await revoke(board)
    assert revoked["status"] == "revoked"
    taken = GRANT | {"state": "revoked", "revoked_by": OPERATOR.identity}
    assert shown([revoked["grant"]]) == [taken]
    assert await revokes(board) == [ID]
    assert await revokes(board) == [ID]  # Read, and still there: it has not ended.
    assert await live(board) == ["other"]

    assert (await send(board, ended="revoked"))["status"] == "ended"
    assert await revokes(board) == []
    grants = (await on_the_claims(board, item_id, AS_OPERATOR))[RUN_ID]
    assert shown(grants) == [taken | {"ended": "revoked"}, LIVE | {"grant": "other"}]


async def test_revoking_twice_changes_nothing(board: Board, owner: psycopg.Connection) -> None:
    await running(board)
    await send(board)
    await revoke(board)
    before = stored(owner)
    again = await revoke(board)
    assert (again["status"], again["grant"]["state"]) == ("already revoked", "revoked")
    await send(board, ended="revoked")
    ended = stored(owner)
    assert (await revoke(board))["status"] == "already revoked"
    assert stored(owner) == ended != before


async def test_an_unknown_grant_is_refused(board: Board, store: Store) -> None:
    await running(board)
    with pytest.raises(ToolError, match=f"no grant {ID}"):
        await revoke(board)
    with pytest.raises(UnknownGrant):
        await store.revoke_grant(OPERATOR, ID)
    with pytest.raises(ToolError):
        await revoke(board, "not an ID")


@pytest.mark.parametrize("end", ENDS)
async def test_there_is_nothing_to_revoke_once_it_ended(
    board: Board, owner: psycopg.Connection, end: str
) -> None:
    await running(board)
    await send(board, ended=end)
    before = stored(owner)
    late = await revoke(board)
    assert (late["status"], late["grant"]["state"]) == ("already ended", end)
    assert stored(owner) == before
    assert await revokes(board) == []


@pytest.mark.parametrize("outcome", [None, "kept"])
@pytest.mark.parametrize("end", [None, *ENDS])
async def test_a_change_is_revoked_until_it_is_undone(
    board: Board, end: str | None, outcome: str | None
) -> None:
    """Live, ended or kept: the gateway reads the revoke until it marks the change undone."""
    await running(board)
    await send(board, ended=end, undo=UNDO, outcome=outcome)
    assert await revokes(board) == []
    revoked = await revoke(board)
    assert revoked["status"] == "revoked"
    assert revoked["grant"]["revoked_by"] == OPERATOR.identity
    assert recent(revoked["grant"]["revoked_at"])
    assert await revokes(board) == [ID]

    # Its end alone does not take it off the list, and neither does a change that is kept.
    ended = end or "revoked"
    await send(board, ended=ended)
    assert await revokes(board) == [ID]
    await send(board, ended=ended, outcome="kept")
    assert await revokes(board) == [ID]
    assert (await revoke(board))["status"] == "already revoked"

    await send(board, ended=ended, outcome="undone")
    assert await revokes(board) == []


async def test_there_is_nothing_to_revoke_once_it_ended_and_is_undone(
    board: Board, owner: psycopg.Connection
) -> None:
    await running(board)
    await send(board, ended="expired", undo=UNDO, outcome="undone")
    before = stored(owner)
    assert (await revoke(board))["status"] == "already ended"
    assert stored(owner) == before
    assert await revokes(board) == []


async def test_a_live_grant_whose_change_is_undone_is_revoked_until_it_ends(
    board: Board,
) -> None:
    """The run could use it again: the gateway still has a grant to end."""
    await running(board)
    await send(board, undo=UNDO, outcome="undone")
    assert (await revoke(board))["status"] == "revoked"
    assert await revokes(board) == [ID]
    await send(board, ended="revoked")
    assert await revokes(board) == []


async def test_a_grant_past_its_expiry_that_did_not_end_can_be_revoked(board: Board) -> None:
    """The gateway has not said that it ended, so the revoke still reaches it."""
    await running(board)
    past = (NOW - timedelta(minutes=5)).isoformat()
    assert (await send(board, expires=past))["state"] == "expired"
    assert (await revoke(board))["status"] == "revoked"
    assert await revokes(board) == [ID]


async def test_a_revoke_stays_whatever_the_gateway_sends_later(
    board: Board, owner: psycopg.Connection
) -> None:
    _, item_id, _ = await running(board)
    await send(board)
    await revoke(board)
    before = stored(owner)
    # The first send again, by a gateway that has not read the revoke: it is told.
    again = await send(board)
    assert (again["status"], again["state"]) == ("unchanged", "revoked")
    longer = (EXPIRES + timedelta(hours=1)).isoformat()
    with pytest.raises(ToolError, match="other facts"):
        await send(board, expires=longer)
    assert stored(owner) == before
    assert await revokes(board) == [ID]

    # It ran out before the gateway read the revoke: both are kept.
    ended = await send(board, ended="expired")
    assert (ended["status"], ended["state"]) == ("ended", "revoked")
    [entry] = (await on_the_claims(board, item_id, AS_OPERATOR))[RUN_ID]
    assert (entry["ended"], entry["revoked_by"]) == ("expired", OPERATOR.identity)
    with pytest.raises(ToolError, match="has ended"):
        await send(board)
    assert await state(board, item_id) == "revoked"


@pytest.mark.parametrize(
    "identity", [*OTHER_IDENTITIES, AS_GATEWAY], ids=lambda i: i.caller.identity
)
async def test_every_other_caller_is_refused_the_revoke(
    board: Board, owner: psycopg.Connection, identity: Identity
) -> None:
    await running(board)
    await send(board)
    before = stored(owner)
    with pytest.raises(ToolError, match="not a tool of this caller's tier"):
        await board.call(identity, "revoke", grant=ID)
    with pytest.raises(ToolError, match="not a tool of this caller's tier"):
        await board.call(identity, "list_grants")
    assert stored(owner) == before


@pytest.mark.parametrize("caller", [*OTHERS, GATEWAY], ids=lambda c: c.identity)
async def test_postgres_refuses_every_other_caller_the_revoke_too(
    board: Board, store: Store, owner: psycopg.Connection, caller: Caller
) -> None:
    await running(board)
    await send(board)
    before = stored(owner)
    with pytest.raises(NotPermitted):
        await store.revoke_grant(caller, ID)
    assert stored(owner) == before


# ---- the grants of a closed item (homelab#4539) ----


@pytest.mark.parametrize("outcome", ["undone", "kept"])
async def test_a_closed_item_s_grants_are_listed_until_they_are_settled(
    board: Board, outcome: str
) -> None:
    run, _, _ = await running(board)
    await send(board)
    await send(board, grant="scaled", undo=UNDO)
    await send(board, grant="settled", undo=UNDO, ended="expired", outcome=outcome)
    await send(board, grant="over", ended="expired")
    assert await closed_items(board) == []

    await board.call(run, "close_my_item", result=RESULT)
    assert await closed_items(board) == [ID, "scaled"]
    # One with no undo is settled by its end.
    await send(board, ended="claim-ended")
    assert await closed_items(board) == ["scaled"]
    # One with an undo needs an outcome too, in either order.
    await send(board, grant="scaled", ended="claim-ended")
    assert await closed_items(board) == ["scaled"]
    await send(board, grant="scaled", ended="claim-ended", outcome=outcome)
    assert await closed_items(board) == []
    await send(board, grant="late", undo=UNDO, outcome=outcome)
    assert await closed_items(board) == ["late"]
    await send(board, grant="late", ended="claim-ended")
    assert await closed_items(board) == []
    # The operator's revokes are the other list.
    assert await revokes(board) == []


async def test_an_open_item_s_grants_are_not_listed_when_its_claim_ends(
    board: Board, owner: psycopg.Connection
) -> None:
    _, item_id, _ = await running(board)
    await send(board, undo=UNDO)
    await board.call(AS_DISPATCHER, "release", item_id=item_id, reason="stopped")
    assert await closed_items(board) == []

    await claim(board, item_id, SECOND_RUN)
    await send(board, grant="second", run=SECOND_RUN)
    lapse(owner, item_id)
    # Reading the queue counts what ran out.
    expired = (await board.call(AS_DISPATCHER, "list_claimable"))["expired"]
    assert [entry["run"] for entry in expired] == [SECOND_RUN]
    assert await closed_items(board) == []

    # Whoever closes the item, the grants of all its runs are listed then.
    await board.call(AS_OPERATOR, "reject", item_id=item_id, reason="Not needed.")
    assert await closed_items(board) == [ID, "second"]


# ---- where it shows ----


async def test_the_claim_and_the_item_show_it_before_and_after_the_close(board: Board) -> None:
    run, item_id, _ = await running(board)
    # A run the gateway granted nothing shows nothing.
    assert await on_the_claims(board, item_id, AS_OPERATOR) == {RUN_ID: None}
    assert "grants" not in await in_the_pipeline(board, item_id)

    await send(board)
    for reader in (AS_OPERATOR, AS_SESSION, AS_RECONCILER, AS_DISPATCHER):
        assert shown((await on_the_claims(board, item_id, reader))[RUN_ID]) == [LIVE]
    # The run reads its own claim, as get_item shows it.
    mine = await board.call(run, "my_item")
    assert shown(mine["claims"][0]["grants"]) == [LIVE]
    open_item = await in_the_pipeline(board, item_id)
    assert open_item["open"] is True
    assert shown(open_item["grants"]) == [LIVE]

    await board.call(run, "close_my_item", result=RESULT)
    await send(board, ended="claim-ended")
    over = [GRANT | {"state": "claim-ended", "ended": "claim-ended"}]
    assert shown((await on_the_claims(board, item_id, AS_OPERATOR))[RUN_ID]) == over
    closed = await in_the_pipeline(board, item_id)
    assert closed["open"] is False
    assert shown(closed["grants"]) == over


async def test_an_item_names_the_run_of_each_and_a_claim_has_its_own(board: Board) -> None:
    _, item_id, _ = await running(board)
    await send(board)
    await board.call(AS_DISPATCHER, "release", item_id=item_id, reason="stopped")
    await claim(board, item_id, SECOND_RUN)
    await send(board, grant="second", run=SECOND_RUN)
    # One more of the first run, late: the item lists the earlier claim's first.
    await send(board, grant="a-late-one")
    first = [LIVE, LIVE | {"grant": "a-late-one"}]
    second = [LIVE | {"grant": "second", "run": SECOND_RUN}]
    claims = await on_the_claims(board, item_id, AS_RECONCILER)
    assert (shown(claims[RUN_ID]), shown(claims[SECOND_RUN])) == (first, second)
    assert shown((await in_the_pipeline(board, item_id))["grants"]) == first + second
    mine = await board.call(as_run(SECOND_RUN, item_id, "deploy-check"), "my_item")
    assert shown(mine["claims"][1]["grants"]) == second


async def test_the_operator_lists_the_live_grants_of_every_run(board: Board) -> None:
    assert await live(board) == []
    await running(board)
    await running(board, REVIEW, REVIEW_RUN)
    sooner = {"grant": "sooner", "run": REVIEW_RUN}
    sooner["expires"] = (EXPIRES - timedelta(hours=1)).isoformat()
    await send(board)
    await send(board, **sooner)
    await send(board, grant="gone", expires=(NOW - timedelta(minutes=5)).isoformat())
    await send(board, grant="over", ended="expired")
    await send(board, grant="taken")
    await revoke(board, "taken")
    listed = (await board.call(AS_OPERATOR, "list_grants"))["grants"]
    assert shown(listed) == [LIVE | sooner, LIVE]


async def test_the_undo_and_the_outcome_show_wherever_the_grant_does(board: Board) -> None:
    run, item_id, _ = await running(board)
    await send(board, undo=UNDO)
    for outcome in (None, "kept", "undone"):
        await send(board, outcome=outcome)
        expected = LIVE | {"undo": UNDO} | ({} if outcome is None else {"outcome": outcome})
        assert shown((await on_the_claims(board, item_id, AS_OPERATOR))[RUN_ID]) == [expected]
        mine = await board.call(run, "my_item")
        assert shown(mine["claims"][0]["grants"]) == [expected]
        assert shown((await in_the_pipeline(board, item_id))["grants"]) == [expected]
        # Live all along, so it is listed when undone too.
        listed = (await board.call(AS_OPERATOR, "list_grants"))["grants"]
        assert shown(listed) == [expected]


async def test_the_operator_s_list_keeps_a_grant_until_its_change_is_undone(
    board: Board,
) -> None:
    await running(board)
    past = (NOW - timedelta(minutes=5)).isoformat()
    await send(board, undo=UNDO)
    await send(board, grant="gone", undo=UNDO, expires=past)
    await send(board, grant="no-undo")
    assert await live(board) == ["gone", "no-undo", ID]

    await send(board, ended="expired")
    await send(board, grant="no-undo", ended="expired")
    assert await live(board) == ["gone", ID]
    await send(board, ended="expired", outcome="kept")
    await revoke(board)
    assert await live(board) == ["gone", ID]
    kept = (await board.call(AS_OPERATOR, "list_grants"))["grants"][1]
    assert (kept["state"], kept["ended"], kept["outcome"]) == ("revoked", "expired", "kept")

    await send(board, ended="expired", outcome="undone")
    assert await live(board) == ["gone"]
    await send(board, grant="gone", expires=past, outcome="undone")
    assert await live(board) == []


async def test_the_state_of_a_grant_past_its_expiry_is_expired(board: Board) -> None:
    """The gateway has not marked it ended, but its own time says that it is not live."""
    _, item_id, _ = await running(board)
    await send(board, expires=(NOW - timedelta(minutes=5)).isoformat())
    assert await state(board, item_id) == "expired"
    [entry] = (await in_the_pipeline(board, item_id))["grants"]
    assert "ended" not in entry


async def test_the_log_names_the_grant_and_no_text(
    board: Board, caplog: pytest.LogCaptureFixture
) -> None:
    await running(board)
    with caplog.at_level(logging.INFO, logger="factory_board.server"):
        await send(board)
        await revoke(board)
        await send(board, ended="revoked")
        await send(board, ended="revoked", undo=UNDO)
    lines = [line for line in caplog.messages if "grant=" in line]
    assert lines == [
        f"[BOARD] verb=grant grant={ID} run={RUN_ID} actor=process:gateway",
        f"[BOARD] verb=revoke grant={ID} run={RUN_ID} actor={OPERATOR.identity}",
        f"[BOARD] verb=grant-ended grant={ID} run={RUN_ID} actor=process:gateway",
        f"[BOARD] verb=grant-updated grant={ID} run={RUN_ID} actor=process:gateway",
    ]
