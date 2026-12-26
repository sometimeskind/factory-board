"""The approver stage's kind (homelab#4538): the tool gateway alone opens an item for a pending
request and withdraws it; the item carries the request's ID and never a verdict; a run is
started on it from a seat of its own, once, and a failed one is not tried again. The board and
its helpers are test_server.py's. Every repo, number, run and name here is invented.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest
import test_server
from fastmcp.exceptions import ToolError
from helpers import (
    DISPATCHER,
    NIGHTLY,
    OPERATOR,
    RECONCILER,
    RUN,
    SESSION,
    as_tier,
    insert_row,
    row_of,
    seat_of,
)
from psycopg import errors
from psycopg.types.json import Jsonb
from pydantic import ValidationError
from test_hook import INCIDENT_RUN, LABELS, alert_items, notify
from test_hook import claim as claim_page
from test_run_tools import RUN_ID, as_run, running
from test_server import (
    AS_DISPATCHER,
    AS_GATEWAY,
    AS_NIGHTLY,
    AS_OPERATOR,
    AS_RECONCILER,
    AS_SESSION,
    DECISION,
    KEYED,
    MANUAL,
    REVIEW,
    Board,
    claim,
    lapse,
    queue,
    staged,
)

from factory_board.auth import Identity
from factory_board.kinds import (
    STAGE_RESULTS,
    Approver,
    ApproverResult,
    ReleaseReason,
    StageResult,
)
from factory_board.store import (
    Caller,
    NotClosable,
    NotPermitted,
    Store,
    UnknownRun,
)

board = test_server.board

GATEWAY = AS_GATEWAY.caller
REQUEST = "press-restart-1"
KEY = f"approver:{REQUEST}"
FIELDS: dict[str, Any] = {"kind": "approver", "request": REQUEST}
FINISHED: dict[str, Any] = {"kind": "approver", "outcome": "finished"}
APPROVER_RUN = "20260101-approver-01"
ITEM = "abcdefgh"
# The row open_approver writes, for plain SQL.
ROW: dict[str, Any] = {
    "id": ITEM,
    "assignee": "approver",
    "kind": "approver",
    "subject_repo": None,
    "subject_type": None,
    "subject_ref": None,
    "claimed_by": None,
    "key": KEY,
    "fields": Jsonb(FIELDS),
    "urgent": True,
    "created_by": "process:gateway",
}
OTHER_IDENTITIES = [AS_OPERATOR, AS_SESSION, AS_NIGHTLY, AS_RECONCILER, AS_DISPATCHER]
OTHERS = [OPERATOR, SESSION, RUN, NIGHTLY, RECONCILER, DISPATCHER]


@pytest.fixture
def owner(migrated: None, owner_url: str) -> Any:
    with psycopg.connect(owner_url, autocommit=True) as connection:
        yield connection


async def ask(board: Board, request: str = REQUEST, run: str = RUN_ID) -> dict[str, Any]:
    return await board.call(AS_GATEWAY, "open_approver", request=request, run=run)


async def opened(board: Board) -> str:
    """An open approver item for a request of RUN_ID, which holds a deploy-check; its ID."""
    await running(board)
    answer = await ask(board)
    assert answer["status"] == "opened", answer
    return answer["item"]["id"]


async def withdraw(board: Board, item_id: str) -> dict[str, Any]:
    return await board.call(AS_GATEWAY, "withdraw_approver", item_id=item_id)


async def start(board: Board, item_id: str, **arguments: Any) -> dict[str, Any]:
    """Claim the item for an approver run, from an approver seat unless told otherwise."""
    return await claim(board, item_id, APPROVER_RUN, **({"seat_type": "approver"} | arguments))


async def shown(board: Board, item_id: str) -> dict[str, Any]:
    return await board.call(AS_OPERATOR, "get_item", item_id=item_id)


def decisions(owner: psycopg.Connection) -> int:
    row = owner.execute("SELECT count(*) FROM items WHERE kind = 'decision'").fetchone()
    assert row is not None
    return row[0]


async def closed_for_good(board: Board, owner: psycopg.Connection, item_id: str) -> None:
    """The item is in no queue, can't be claimed or opened again, and wrote no decision."""
    assert (await queue(board))["items"] == []
    with pytest.raises(ToolError, match="is closed"):
        await claim(board, item_id, "20260101-approver-02", seat_type="approver")
    again = await ask(board)
    assert (again["status"], again["item"]["id"]) == ("closed", item_id)
    assert decisions(owner) == 0


# ---- who opens and withdraws one, and what it holds ----


async def test_the_gateway_opens_an_item_that_holds_the_request_s_id_alone(
    board: Board, owner: psycopg.Connection
) -> None:
    await running(board)
    answer = await ask(board)
    assert (answer["status"], answer["labels"]) == ("opened", {})
    item = answer["item"]
    assert item["fields"] == FIELDS == Approver(request=REQUEST).model_dump(mode="json")
    assert (item["assignee"], item["kind"], item["subject"]) == ("approver", "approver", None)
    assert (item["key"], item["urgent"], item["held_by"]) == (KEY, True, None)
    assert (item["created_by"], item["open"]) == ("process:gateway", True)
    # The asking run is nowhere on the row.
    row = owner.execute(
        "SELECT to_jsonb(i)::text FROM items AS i WHERE id = %s", (item["id"],)
    ).fetchone()
    assert row is not None and RUN_ID not in row[0]


@pytest.mark.parametrize("identity", OTHER_IDENTITIES, ids=lambda i: i.caller.identity)
async def test_every_other_caller_is_refused_both_tools(
    board: Board, owner: psycopg.Connection, identity: Identity
) -> None:
    item_id = await opened(board)
    before = row_of(owner, item_id)
    with pytest.raises(ToolError, match="not a tool of this caller's tier"):
        await board.call(identity, "open_approver", request="mine", run=RUN_ID)
    with pytest.raises(ToolError, match="not a tool of this caller's tier"):
        await board.call(identity, "withdraw_approver", item_id=item_id)
    assert row_of(owner, item_id) == before


async def test_a_run_is_refused_both_tools_the_asking_one_and_the_approver(board: Board) -> None:
    asking, _, _ = await running(board)
    item_id = (await ask(board))["item"]["id"]
    await start(board, item_id)
    for run in (asking, as_run(APPROVER_RUN, item_id, "approver")):
        with pytest.raises(ToolError, match="not a tool of this caller's tier"):
            await board.call(run, "open_approver", request="mine", run=RUN_ID)
        with pytest.raises(ToolError, match="not a tool of this caller's tier"):
            await board.call(run, "withdraw_approver", item_id=item_id)
    assert (await shown(board, item_id))["open"] is True


@pytest.mark.parametrize("caller", OTHERS, ids=lambda c: c.identity)
async def test_postgres_refuses_every_other_caller_too(
    board: Board, store: Store, owner: psycopg.Connection, caller: Caller
) -> None:
    item_id = await opened(board)
    before = row_of(owner, item_id)
    with pytest.raises(NotPermitted):
        await store.open_approver(caller, "mine", RUN_ID)
    with pytest.raises(NotPermitted):
        await store.withdraw_approver(caller, item_id)
    assert row_of(owner, item_id) == before


@pytest.mark.parametrize("caller", [*OTHERS, GATEWAY], ids=lambda c: c.identity)
def test_no_tier_inserts_one_by_itself(
    app_url: str, owner: psycopg.Connection, caller: Caller
) -> None:
    kind, _, name = caller.identity.partition(":")
    own = {
        "created_by": caller.identity,
        "created_run": name if kind in ("run", "session") else None,
    }
    with pytest.raises(errors.InsufficientPrivilege), as_tier(app_url, caller) as conn:
        insert_row(conn, **(ROW | own))
    assert owner.execute("SELECT count(*) FROM items").fetchone() == (0,)


async def test_no_other_item_takes_a_request_s_key(board: Board) -> None:
    """It would stand in the way of the gateway's own."""
    with pytest.raises(ToolError, match="items_insert_no_approver"):
        await board.call(AS_SESSION, "create_item", item=KEYED, key=KEY)
    with pytest.raises(ToolError, match="items_insert_no_approver"):
        await board.call(AS_NIGHTLY, "create_keyed_item", item=KEYED, key=KEY)
    await opened(board)


@pytest.mark.parametrize("held", [False, True], ids=["open", "held"])
async def test_the_operator_and_the_reconciler_change_none(
    board: Board, owner: psycopg.Connection, held: bool
) -> None:
    item_id = await opened(board)
    if held:
        await start(board, item_id)
    before = row_of(owner, item_id)
    later = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    calls: list[tuple[Identity, str, dict[str, Any]]] = [
        (AS_OPERATOR, "reject", {"reason": "no"}),
        (AS_OPERATOR, "bump", {}),
        (AS_OPERATOR, "wake", {}),
        (AS_OPERATOR, "defer", {"until": later}),
        (AS_OPERATOR, "reply", {"text": "Approve it."}),
        (AS_RECONCILER, "close_for_fact", {"cause": "merged"}),
    ]
    for identity, tool, arguments in calls:
        with pytest.raises(ToolError):
            await board.call(identity, tool, item_id=item_id, **arguments)
    assert row_of(owner, item_id) == before
    assert (await shown(board, item_id))["replies"] == []


@pytest.mark.parametrize("request_id", ["", "-a", "has space", "a" * 65, "a\n", "a:b", "é"])
async def test_a_request_s_id_has_a_pattern(
    board: Board, owner: psycopg.Connection, request_id: str
) -> None:
    await running(board)
    with pytest.raises(ToolError):
        await ask(board, request_id)
    with pytest.raises(errors.CheckViolation), owner.transaction():
        owner.execute("SELECT set_config('board.actor', 'process:gateway', true)")
        owner.execute("SELECT open_approver(%s, %s)", (request_id, RUN_ID))
    assert owner.execute("SELECT id FROM items WHERE kind = 'approver'").fetchall() == []


async def test_the_tool_takes_no_word_on_the_request(board: Board) -> None:
    await running(board)
    for extra in ("capability", "target", "justification", "alert", "verdict"):
        with pytest.raises(ToolError):
            await board.call(
                AS_GATEWAY, "open_approver", request=REQUEST, run=RUN_ID, **{extra: "x"}
            )
    assert (await queue(board))["items"] == []


@pytest.mark.parametrize(
    "change",
    [
        {"fields": Jsonb(FIELDS | {"capability": "rollout-restart"})},
        {"fields": Jsonb(FIELDS | {"verdict": "approve"})},
        {"fields": Jsonb({"kind": "approver"})},
        {"fields": Jsonb({"request": REQUEST})},
        {"fields": Jsonb(FIELDS | {"request": None})},
        {"fields": Jsonb(FIELDS | {"request": "has space"}), "key": "approver:has space"},
        {"fields": Jsonb(FIELDS | {"request": 7}), "key": "approver:7"},
        {"key": "approver:another"},
        {"key": None, "subject_type": "finding", "subject_ref": "press"},
        {"subject_type": "finding", "subject_ref": "press"},
        {"urgent": False},
    ],
    ids=repr,
)
def test_the_table_holds_an_item_to_the_request_s_id(
    owner: psycopg.Connection, change: dict[str, Any]
) -> None:
    with pytest.raises(errors.CheckViolation, match="items_approver_request_only"):
        insert_row(owner, **(ROW | change))
    insert_row(owner, **ROW)


@pytest.mark.parametrize(
    ("resolution", "result"),
    [
        ("done", FINISHED | {"verdict": "approve"}),
        ("done", FINISHED | {"summary": "approved"}),
        ("done", {"kind": "approver", "outcome": "approved"}),
        ("done", {"cause": "withdrawn"}),
        ("superseded", FINISHED),
        ("superseded", {"cause": "approved"}),
        ("superseded", {"cause": "released", "reason": "approved"}),
        ("rejected", {"cause": "withdrawn"}),
        ("done", None),
    ],
    ids=repr,
)
def test_the_table_holds_no_verdict(
    owner: psycopg.Connection, resolution: str, result: dict[str, Any] | None
) -> None:
    insert_row(owner, **ROW)
    with pytest.raises(errors.CheckViolation, match="items_approver_result_fixed"):
        owner.execute(
            "UPDATE items SET closed_at = now(), resolution = %s, result = %s",
            (resolution, None if result is None else Jsonb(result)),
        )


async def test_a_request_has_one_item_ever(board: Board, owner: psycopg.Connection) -> None:
    item_id = await opened(board)
    again = await ask(board)
    assert (again["status"], again["item"]["id"]) == ("already open", item_id)
    other = await ask(board, "press-restart-2")
    assert other["status"] == "opened" and other["item"]["id"] != item_id

    await withdraw(board, item_id)
    late = await ask(board)
    assert (late["status"], late["item"]["id"]) == ("closed", item_id)
    assert late["item"]["open"] is False
    assert owner.execute("SELECT count(*) FROM items WHERE key = %s", (KEY,)).fetchone() == (1,)


async def test_a_run_that_was_never_claimed_asks_for_nothing(
    board: Board, store: Store, owner: psycopg.Connection
) -> None:
    with pytest.raises(ToolError, match=f"no claim was made for run {RUN_ID}"):
        await ask(board)
    with pytest.raises(UnknownRun):
        await store.open_approver(GATEWAY, REQUEST, RUN_ID)
    assert owner.execute("SELECT count(*) FROM items").fetchone() == (0,)


def test_the_functions_are_the_owner_s_and_the_process_tier_calls_them(
    owner: psycopg.Connection,
) -> None:
    rows = owner.execute(
        "SELECT proname, prosecdef, proconfig, pg_get_userbyid(proowner), proacl::text "
        "FROM pg_proc WHERE proname IN ('open_approver', 'withdraw_approver') ORDER BY proname"
    ).fetchall()
    assert [row[0] for row in rows] == ["open_approver", "withdraw_approver"]
    for _, definer, config, function_owner, acl in rows:
        assert (definer, config) == (True, ["search_path=pg_catalog, pg_temp"])
        assert function_owner == "board_owner"
        assert "board_process=X" in acl
        assert "board_operator" not in acl and "board_agent" not in acl
        assert "{=X" not in acl and ",=X" not in acl  # nothing for PUBLIC


# ---- the withdrawal ----


async def test_the_gateway_withdraws_an_open_item(board: Board, owner: psycopg.Connection) -> None:
    item_id = await opened(board)
    answer = await withdraw(board, item_id)
    assert answer["status"] == "withdrawn"
    item = answer["item"]
    assert (item["open"], item["resolution"]) == (False, "superseded")
    assert item["result"] == {"cause": "withdrawn"}
    before = row_of(owner, item_id)
    assert (await withdraw(board, item_id))["status"] == "already closed"
    assert row_of(owner, item_id) == before
    await closed_for_good(board, owner, item_id)


async def test_the_gateway_withdraws_a_claimed_item_and_the_run_s_tokens_die(
    board: Board, store: Store, owner: psycopg.Connection
) -> None:
    item_id = await opened(board)
    made = await start(board, item_id)
    assert (await withdraw(board, item_id))["status"] == "withdrawn"
    item = await shown(board, item_id)
    assert (item["open"], item["result"]) == (False, {"cause": "withdrawn"})
    assert [(c["run"], c["ending"]) for c in item["claims"]] == [(APPROVER_RUN, "closed")]
    asked = await board.call(AS_GATEWAY, "whose_token", token=made["gateway_token"])
    assert asked["status"] == "ended"
    assert await store.run_for_token(made["token"]) is None
    await closed_for_good(board, owner, item_id)


async def test_the_gateway_withdraws_no_item_of_another_kind(
    board: Board, store: Store, owner: psycopg.Connection
) -> None:
    _, held, _ = await running(board)
    assert await notify(store, stage="incident") == "written"
    [page] = await alert_items(store, "incident")
    others = [held, page.id, await staged(board, REVIEW), await board.create(MANUAL)]
    before = [row_of(owner, item_id) for item_id in others]
    for item_id in others:
        with pytest.raises(ToolError, match="only an approver item is withdrawn"):
            await withdraw(board, item_id)
        with pytest.raises(NotClosable):
            await store.withdraw_approver(GATEWAY, item_id)
    assert [row_of(owner, item_id) for item_id in others] == before
    with pytest.raises(ToolError, match="no item abcdefgh"):
        await withdraw(board, "abcdefgh")


# ---- the claim ----


async def test_the_dispatcher_starts_one_while_the_other_seats_are_taken(board: Board) -> None:
    await running(board)
    urgent = await staged(board, REVIEW, urgent=True)
    await claim(board, urgent, "20260101-review-01", seat="lisbon", seat_type="urgent")
    item_id = (await ask(board))["item"]["id"]
    [first] = (await queue(board))["items"]
    assert (first["id"], first["rank"]) == (item_id, 1)

    made = await start(board, item_id)
    assert (made["status"], made["item"]["held_by"]) == ("claimed", f"run:{APPROVER_RUN}")
    taken = {(entry["seat"], entry["seat_type"]) for entry in (await queue(board))["running"]}
    assert taken == {
        (seat_of(RUN_ID), "normal"),
        ("lisbon", "urgent"),
        (seat_of(APPROVER_RUN), "approver"),
    }
    assert await board.call(AS_GATEWAY, "whose_token", token=made["gateway_token"]) == {
        "status": "claimed",
        "audience": "gateway",
        "run": APPROVER_RUN,
        "item": item_id,
        "stage": "approver",
    }


async def test_an_approver_seat_takes_an_approver_item_and_no_other_seat_does(
    board: Board,
) -> None:
    item_id = await opened(board)
    for seat_type in ("normal", "urgent"):
        with pytest.raises(ToolError, match="an approver seat takes an approver item"):
            await start(board, item_id, seat_type=seat_type)
    review = await staged(board, REVIEW, urgent=True)
    with pytest.raises(ToolError, match="an approver seat takes an approver item"):
        await claim(board, review, "20260101-review-01", seat_type="approver")
    assert (await start(board, item_id))["status"] == "claimed"


async def test_a_paused_factory_starts_no_approver(board: Board) -> None:
    item_id = await opened(board)
    await board.call(AS_OPERATOR, "pause", reason="the widget press is being moved")
    with pytest.raises(ToolError, match="the factory is paused"):
        await start(board, item_id)
    await board.call(AS_OPERATOR, "resume")
    assert (await start(board, item_id))["status"] == "claimed"


# ---- the asking run's page ----


async def held_page(store: Store, owner: psycopg.Connection) -> str:
    """An incident item the hook wrote, claimed by INCIDENT_RUN; its ID."""
    assert await notify(store, stage="incident") == "written"
    [page] = await alert_items(store, "incident")
    await claim_page(store, owner, page.id, INCIDENT_RUN)
    return page.id


async def test_opening_answers_with_the_labels_of_the_page_the_asking_run_holds(
    board: Board, store: Store, owner: psycopg.Connection
) -> None:
    await held_page(store, owner)
    answer = await ask(board, run=INCIDENT_RUN)
    assert (answer["status"], answer["labels"]) == ("opened", LABELS)
    # They are in the answer and not on the item.
    assert answer["item"]["fields"] == FIELDS
    assert (await ask(board, run=INCIDENT_RUN))["labels"] == LABELS
    # Another run, on an item of another kind, gets none while the page is held.
    await running(board)
    assert (await ask(board, "press-restart-2"))["labels"] == {}


async def test_a_run_whose_claim_on_the_page_ended_gets_no_labels(
    board: Board, store: Store, owner: psycopg.Connection
) -> None:
    page = await held_page(store, owner)
    lapse(owner, page)
    assert (await ask(board, run=INCIDENT_RUN))["labels"] == {}
    await queue(board)
    assert (await ask(board, run=INCIDENT_RUN))["labels"] == {}


# ---- a failed approver ----


async def test_an_expired_claim_closes_the_item_with_no_decision(
    board: Board, owner: psycopg.Connection
) -> None:
    item_id = await opened(board)
    await start(board, item_id)
    lapse(owner, item_id)
    listed = await queue(board)
    assert listed["expired"] == [{"item": item_id, "run": APPROVER_RUN, "decision": None}]
    item = await shown(board, item_id)
    assert (item["open"], item["resolution"]) == (False, "superseded")
    assert item["result"] == {"cause": "expired"}
    assert [(c["run"], c["ending"]) for c in item["claims"]] == [(APPROVER_RUN, "expired")]
    await closed_for_good(board, owner, item_id)


@pytest.mark.parametrize("reason", list(ReleaseReason), ids=lambda r: r.value)
async def test_a_released_claim_closes_the_item_with_no_decision(
    board: Board, owner: psycopg.Connection, reason: ReleaseReason
) -> None:
    item_id = await opened(board)
    await start(board, item_id)
    released = await board.call(AS_DISPATCHER, "release", item_id=item_id, reason=reason.value)
    item = released["item"]
    assert (released["status"], item["open"], item["resolution"]) == (
        "released",
        False,
        "superseded",
    )
    assert item["result"] == {"cause": "released"}
    [entry] = (await shown(board, item_id))["claims"]
    assert (entry["ending"], entry["reason"]) == ("released", reason.value)
    await closed_for_good(board, owner, item_id)


# ---- the run ----


async def test_an_approver_run_writes_no_item_and_releases_none(
    board: Board, store: Store, owner: psycopg.Connection
) -> None:
    item_id = await opened(board)
    await start(board, item_id)
    run = as_run(APPROVER_RUN, item_id, "approver")
    assert (await board.call(run, "my_item"))["fields"] == FIELDS
    before = owner.execute("SELECT count(*) FROM items").fetchone()
    with pytest.raises(ToolError, match="an approver run writes no items"):
        await board.call(run, "create_item", item=DECISION)
    with pytest.raises(ToolError):
        await board.call(run, "write_work_item", repo="example/repo", files=["press/config.yaml"])
    with pytest.raises(ToolError, match="an approver run does not release its item"):
        await board.call(run, "release_my_item", reason="stopped")
    with pytest.raises(NotPermitted, match="an approver run does not release its item"):
        await store.release_claim(run.caller, item_id, "stopped")
    assert owner.execute("SELECT count(*) FROM items").fetchone() == before
    assert (await shown(board, item_id))["held_by"] == run.caller.identity


async def test_an_approver_run_closes_as_finished_and_hands_the_board_no_verdict(
    board: Board, owner: psycopg.Connection
) -> None:
    item_id = await opened(board)
    await start(board, item_id)
    run = as_run(APPROVER_RUN, item_id, "approver")
    nothing: list[str] = []
    refused: list[dict[str, Any]] = [
        FINISHED | {"verdict": "approve"},
        FINISHED | {"summary": "approved"},
        FINISHED | {"wanted": nothing},
        FINISHED | {"friction": nothing},
        {"kind": "approver", "outcome": "approved"},
        {"kind": "approver"},
        # Another stage's result.
        {"kind": "plan", "outcome": "planned", "summary": "approved"},
    ]
    for result in refused:
        with pytest.raises(ToolError):
            await board.call(run, "close_my_item", result=result)
    closed = await board.call(run, "close_my_item", result=FINISHED)
    item = closed["item"]
    assert (item["open"], item["resolution"], item["result"]) == (False, "done", FINISHED)
    [entry] = (await shown(board, item_id))["claims"]
    assert (entry["run"], entry["ending"]) == (APPROVER_RUN, "closed")
    await closed_for_good(board, owner, item_id)


async def test_another_stage_s_run_does_not_close_as_finished(board: Board) -> None:
    run, _, _ = await running(board)
    with pytest.raises(ToolError, match="a deploy-check run closes with a deploy-check result"):
        await board.call(run, "close_my_item", result=FINISHED)


def fits(model: type[StageResult], data: dict[str, Any]) -> bool:
    try:
        model.model_validate(data)
    except ValidationError:
        return False
    return True


def test_the_close_fits_the_approver_s_result_and_no_other() -> None:
    assert STAGE_RESULTS["approver"] is ApproverResult
    assert set(ApproverResult.model_fields) == {"kind", "outcome"}
    # `kind` may be left out, as for every stage.
    bare = {"outcome": "finished"}
    assert [stage for stage, model in STAGE_RESULTS.items() if fits(model, bare)] == ["approver"]
