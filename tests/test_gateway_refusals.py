"""What the tool gateway refused a run (homelab#4451): the gateway alone records it, against a
run that was claimed, typed and bounded and at most 20 for a run; the run's claim, its item
and the factory's history show it as `wanted` from the gateway, apart from what the run's
own result wanted. The board and its helpers are test_server.py's. Every repo, number, run
and name here is invented.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any, LiteralString

import psycopg
import pytest
import test_server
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
    ASSESS,
    RESULT,
    Board,
    claim,
    lapse,
)

from factory_board.auth import Identity
from factory_board.store import Caller, NotPermitted, Store, UnknownRun

board = test_server.board

GATEWAY = AS_GATEWAY.caller
ASKER = "20260101-assess-01"
SECOND_RUN = "20260101-deploy-check-02"
REFUSED: dict[str, Any] = {
    "run": RUN_ID,
    "capability": "rollout-restart",
    "target": "widgets/deployment/press",
    "reason": "The press did not take its new config.",
}
WANT: dict[str, Any] = {"capability": "metrics", "effect": "slower", "why": "the press's heat"}
RECORD: dict[str, Any] = {"run": RUN_ID, "outcome": "healthy", "minutes": 12, "wanted": [WANT]}


@pytest.fixture
def owner(migrated: None, owner_url: str) -> Any:
    with psycopg.connect(owner_url, autocommit=True) as connection:
        yield connection


def stored(owner: psycopg.Connection) -> list[tuple[Any, ...]]:
    return owner.execute(
        "SELECT run, n, capability, target, reason FROM gateway_refusals ORDER BY run, n"
    ).fetchall()


async def refuse(board: Board, **change: Any) -> dict[str, Any]:
    return await board.call(AS_GATEWAY, "record_refusal", **(REFUSED | change))


def shown(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The entries of a `wanted` without their times, each of which is a recent one."""
    for entry in entries:
        age = datetime.now(UTC) - datetime.fromisoformat(entry["at"])
        assert timedelta(minutes=-1) < age < timedelta(minutes=1)
    return [{key: value for key, value in entry.items() if key != "at"} for entry in entries]


FROM_GATEWAY: dict[str, Any] = {"from": "gateway"} | REFUSED


async def on_the_claims(board: Board, item_id: str, reader: Identity) -> dict[str, Any]:
    """Each run's `wanted` on its claim in get_item; None for a claim that shows none."""
    item = await board.call(reader, "get_item", item_id=item_id)
    return {entry["run"]: entry.get("wanted") for entry in item["claims"]}


async def in_the_pipeline(board: Board, item_id: str) -> dict[str, Any]:
    """The item in list_pipeline_items, open or closed."""
    since = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    listed = await board.call(AS_RECONCILER, "list_pipeline_items", closed_since=since)
    return next(entry for entry in listed["items"] if entry["id"] == item_id)


async def in_the_history(board: Board, run: str) -> dict[str, Any]:
    """The run's claim in factory_history, read for the run that ASKER is."""
    since = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    history = await board.call(AS_GATEWAY, "factory_history", run=ASKER, since=since)
    return next(entry for entry in history["claims"] if entry["run"] == run)


async def asking(board: Board) -> None:
    """An assess item claimed for ASKER, the run the history is read for."""
    written = await board.call(AS_RECONCILER, "write_stage_item", item=ASSESS)
    await claim(board, written["item"]["id"], ASKER, input_hash="hash-1")


# ---- who records one ----


async def test_the_gateway_records_a_refused_request_of_a_claimed_run(
    board: Board, owner: psycopg.Connection
) -> None:
    await running(board)
    assert await refuse(board) == {"status": "recorded", "run": RUN_ID}
    # The target is optional; the capability is the gateway's own name, off no list.
    bare = {"run": RUN_ID, "capability": "delete", "reason": "A stuck job."}
    answer = await board.call(AS_GATEWAY, "record_refusal", **bare)
    assert answer == {"status": "recorded", "run": RUN_ID}
    assert stored(owner) == [
        (RUN_ID, 1, "rollout-restart", REFUSED["target"], REFUSED["reason"]),
        (RUN_ID, 2, "delete", None, "A stuck job."),
    ]


async def test_a_refusal_is_recorded_after_the_claim_ended_too(
    board: Board, owner: psycopg.Connection
) -> None:
    _, item_id, _ = await running(board)
    lapse(owner, item_id)
    assert (await refuse(board))["status"] == "recorded"
    await board.call(AS_OPERATOR, "reject", item_id=item_id, reason="stop")
    assert (await refuse(board))["status"] == "recorded"


@pytest.mark.parametrize(
    "identity",
    [AS_OPERATOR, AS_SESSION, AS_NIGHTLY, AS_RECONCILER, AS_DISPATCHER],
    ids=lambda i: i.caller.identity,
)
async def test_every_other_caller_is_refused(
    board: Board, owner: psycopg.Connection, identity: Identity
) -> None:
    await running(board)
    with pytest.raises(ToolError, match="not a tool of this caller's tier"):
        await board.call(identity, "record_refusal", **REFUSED)
    assert stored(owner) == []


async def test_the_run_itself_is_refused(board: Board, owner: psycopg.Connection) -> None:
    run, _, _ = await running(board)
    with pytest.raises(ToolError, match="not a tool of this caller's tier"):
        await board.call(run, "record_refusal", **REFUSED)
    assert stored(owner) == []


OTHERS = [OPERATOR, SESSION, RUN, NIGHTLY, RECONCILER, DISPATCHER]


@pytest.mark.parametrize("caller", OTHERS, ids=lambda c: c.identity)
async def test_postgres_refuses_every_other_caller_too(
    board: Board, store: Store, owner: psycopg.Connection, caller: Caller
) -> None:
    await running(board)
    with pytest.raises(NotPermitted):
        await store.record_refusal(caller, RUN_ID, "delete", None, "A stuck job.")
    assert stored(owner) == []


@pytest.mark.parametrize("caller", [*OTHERS, GATEWAY], ids=lambda c: c.identity)
async def test_every_tier_reads_the_table_and_none_writes_it(
    board: Board, app_url: str, caller: Caller
) -> None:
    await running(board)
    await refuse(board)
    with as_tier(app_url, caller) as conn:
        assert conn.execute("SELECT run FROM gateway_refusals").fetchall() == [(RUN_ID,)]
    writes: list[LiteralString] = [
        "INSERT INTO gateway_refusals (run, n, capability, reason) "
        "SELECT run, 2, 'delete', 'x' FROM gateway_refusals",
        "UPDATE gateway_refusals SET reason = 'x'",
        "DELETE FROM gateway_refusals",
    ]
    for statement in writes:
        with pytest.raises(errors.InsufficientPrivilege), as_tier(app_url, caller) as conn:
            conn.execute(statement)


def test_the_table_and_its_function_are_the_owner_s(owner: psycopg.Connection) -> None:
    assert owner.execute(
        "SELECT relrowsecurity, relforcerowsecurity, pg_get_userbyid(relowner) "
        "FROM pg_class WHERE relname = 'gateway_refusals'"
    ).fetchall() == [(True, True, "board_owner")]
    row = owner.execute(
        "SELECT prosecdef, proconfig, pg_get_userbyid(proowner), proacl::text "
        "FROM pg_proc WHERE proname = 'record_gateway_refusal'"
    ).fetchone()
    assert row is not None
    security_definer, config, function_owner, acl = row
    assert security_definer is True
    assert config == ["search_path=pg_catalog, pg_temp"]
    assert function_owner == "board_owner"
    assert "board_process=X" in acl
    assert "board_operator" not in acl and "board_agent" not in acl
    assert "{=X" not in acl and ",=X" not in acl  # nothing for PUBLIC


# ---- what is refused, and the bound ----


async def test_a_run_that_was_never_claimed_is_refused(
    board: Board, store: Store, owner: psycopg.Connection
) -> None:
    with pytest.raises(ToolError, match=f"no claim was made for run {RUN_ID}"):
        await refuse(board)
    with pytest.raises(UnknownRun):
        await store.record_refusal(GATEWAY, RUN_ID, "delete", None, "A stuck job.")
    assert stored(owner) == []


BAD: dict[str, dict[str, Any]] = {
    "an unknown field": {"note": "x"},
    "a run outside its pattern": {"run": "../x"},
    "a capability in capitals": {"capability": "Delete"},
    "a capability with a space": {"capability": "rollout restart"},
    "a capability past its bound": {"capability": "a" * 41},
    "an empty capability": {"capability": ""},
    "a target past its bound": {"target": "a" * 2001},
    "an empty target": {"target": ""},
    "a target on two lines": {"target": "one\ntwo"},
    "a reason past its bound": {"reason": "a" * 301},
    "an empty reason": {"reason": ""},
    "a reason on two lines": {"reason": "one\ntwo"},
    "no reason": {"reason": None},
}


@pytest.mark.parametrize("change", BAD.values(), ids=list(BAD))
async def test_what_is_not_typed_and_bounded_is_refused(
    board: Board, owner: psycopg.Connection, change: dict[str, Any]
) -> None:
    await running(board)
    with pytest.raises(ToolError):
        await refuse(board, **change)
    assert stored(owner) == []


async def test_a_text_at_its_bound_is_stored(board: Board, owner: psycopg.Connection) -> None:
    _, item_id, _ = await running(board)
    longest = {"capability": "a" * 40, "target": "b" * 2000, "reason": "c" * 300}
    assert (await refuse(board, **longest))["status"] == "recorded"
    assert stored(owner) == [(RUN_ID, 1, *longest.values())]
    # And it is read back whole.
    entries = (await on_the_claims(board, item_id, AS_OPERATOR))[RUN_ID]
    assert shown(entries) == [FROM_GATEWAY | longest]


async def test_the_tool_s_input_check_refuses_a_target_past_its_bound(board: Board) -> None:
    """Before the database does, whose refusal names its constraint."""
    await running(board)
    with pytest.raises(ToolError, match="at most 2000 characters"):
        await refuse(board, target="a" * 2001)


async def test_at_most_twenty_are_kept_for_one_run(
    board: Board, store: Store, owner: psycopg.Connection
) -> None:
    _, item_id, _ = await running(board)
    for n in range(1, 21):
        assert (await refuse(board, reason=f"Try {n}."))["status"] == "recorded"
    twenty = stored(owner)
    assert [(row[1], row[4]) for row in twenty] == [(n, f"Try {n}.") for n in range(1, 21)]
    assert await refuse(board, reason="Try 21.") == {"status": "full", "run": RUN_ID}
    assert await store.record_refusal(GATEWAY, RUN_ID, "delete", None, "Try 22.") is False
    assert stored(owner) == twenty
    # The bound is each run's own: the item's next run has its twenty.
    await board.call(AS_DISPATCHER, "release", item_id=item_id, reason="stopped")
    await claim(board, item_id, SECOND_RUN)
    assert (await refuse(board, run=SECOND_RUN))["status"] == "recorded"
    assert len(stored(owner)) == 21


def insert(owner: psycopg.Connection, **change: Any) -> None:
    """A row the owner writes, past the tool: only the table's own checks hold it."""
    owner.execute(
        "INSERT INTO gateway_refusals (run, n, capability, target, reason) "
        "VALUES (%(run)s, %(n)s, %(capability)s, %(target)s, %(reason)s)",
        {"n": 1} | REFUSED | change,
    )


async def test_the_table_takes_a_target_at_its_bound(
    board: Board, owner: psycopg.Connection
) -> None:
    await running(board)
    insert(owner, target="a" * 2000)
    assert [row[3] for row in stored(owner)] == ["a" * 2000]


@pytest.mark.parametrize(
    "column, value",
    [
        ("n", 0),
        ("n", 21),
        ("capability", "Delete"),
        ("capability", "a" * 41),
        ("target", ""),
        ("target", "a" * 2001),
        ("target", "one\ntwo"),
        ("reason", ""),
        ("reason", "a" * 301),
        ("reason", "one\ntwo"),
    ],
)
async def test_the_table_holds_the_same_bounds(
    board: Board, owner: psycopg.Connection, column: str, value: Any
) -> None:
    await running(board)
    with pytest.raises(errors.CheckViolation):
        insert(owner, **{column: value})


# ---- where it shows ----


async def test_the_claim_and_the_item_show_it_before_and_after_the_close(board: Board) -> None:
    run, item_id, _ = await running(board)
    # A run the gateway refused nothing shows nothing.
    assert await on_the_claims(board, item_id, AS_OPERATOR) == {RUN_ID: None}
    assert "wanted" not in await in_the_pipeline(board, item_id)

    await refuse(board)
    await refuse(board, capability="delete", target=None)
    both = [FROM_GATEWAY, FROM_GATEWAY | {"capability": "delete", "target": None}]
    for reader in (AS_OPERATOR, AS_SESSION, AS_RECONCILER, AS_DISPATCHER):
        assert shown((await on_the_claims(board, item_id, reader))[RUN_ID]) == both
    open_item = await in_the_pipeline(board, item_id)
    assert open_item["open"] is True
    assert shown(open_item["wanted"]) == both

    await board.call(run, "close_my_item", result=RESULT | {"wanted": [WANT]})
    assert shown((await on_the_claims(board, item_id, AS_OPERATOR))[RUN_ID]) == both
    closed = await in_the_pipeline(board, item_id)
    assert closed["open"] is False
    assert shown(closed["wanted"]) == both
    # What the run itself wanted stays in its result, with nothing of the gateway's.
    assert closed["result"]["wanted"] == [WANT]


async def test_an_item_names_the_run_of_each_and_a_claim_has_its_own(board: Board) -> None:
    _, item_id, _ = await running(board)
    await refuse(board)
    await board.call(AS_DISPATCHER, "release", item_id=item_id, reason="stopped")
    await claim(board, item_id, SECOND_RUN)
    await refuse(board, run=SECOND_RUN, capability="delete")
    # One more of the first run, late: the item lists the earlier claim's first.
    await refuse(board, capability="scale")
    first = [FROM_GATEWAY, FROM_GATEWAY | {"capability": "scale"}]
    second = [FROM_GATEWAY | {"run": SECOND_RUN, "capability": "delete"}]
    claims = await on_the_claims(board, item_id, AS_RECONCILER)
    assert (shown(claims[RUN_ID]), shown(claims[SECOND_RUN])) == (first, second)
    assert shown((await in_the_pipeline(board, item_id))["wanted"]) == first + second
    # The run that holds the item reads its claims too, as get_item shows them.
    mine = await board.call(as_run(SECOND_RUN, item_id, "deploy-check"), "my_item")
    assert shown(mine["claims"][1]["wanted"]) == second


async def test_the_history_shows_it_before_and_after_the_run_is_reported(
    board: Board, owner: psycopg.Connection
) -> None:
    await asking(board)
    await running(board)
    await refuse(board)
    before = await in_the_history(board, RUN_ID)
    assert before["record"] is None
    assert shown(before["wanted"]) == [FROM_GATEWAY]

    await board.call(AS_DISPATCHER, "report_run", record=RECORD)
    after = await in_the_history(board, RUN_ID)
    assert shown(after["wanted"]) == [FROM_GATEWAY]
    # The record is as the tick sent it: its `wanted` is the run's own word.
    assert after["record"]["wanted"] == [WANT]
    # And a refusal that comes later leaves the record as it is.
    row = owner.execute("SELECT * FROM run_records").fetchall()
    await refuse(board, capability="delete")
    assert owner.execute("SELECT * FROM run_records").fetchall() == row
    assert len((await in_the_history(board, RUN_ID))["wanted"]) == 2
    # The asker's own claim, which was refused nothing, shows nothing.
    assert "wanted" not in await in_the_history(board, ASKER)
