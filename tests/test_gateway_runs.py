"""The `run` verb and the gateway's two tools (homelab#3241): the operator asks for a
`kubectl` item to run, the gateway takes it once and records how it ended. Every name,
namespace and issue here is invented.
"""

from __future__ import annotations

from typing import Any, LiteralString

import psycopg
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from helpers import DISPATCHER, NIGHTLY, OPERATOR, RECONCILER, REPO, RUN, SESSION, as_tier

from factory_board.auth import Identity
from factory_board.server import build_server
from factory_board.store import Caller, Store, Tier

GATEWAY = Caller(Tier.PROCESS, "process:gateway")
AS_OPERATOR = Identity(OPERATOR, operator_typed=True)
AS_SESSION = Identity(SESSION, operator_typed=True)
AS_GATEWAY = Identity(GATEWAY, operator_typed=False)
AS_RECONCILER = Identity(RECONCILER, operator_typed=False)
AS_DISPATCHER = Identity(DISPATCHER, operator_typed=False)
AS_NIGHTLY = Identity(NIGHTLY, operator_typed=False)
AS_RUN = Identity(RUN, operator_typed=False)

RESTART = {
    "verb": "rollout restart",
    "namespace": "widgets",
    "resource": "deployment",
    "name": "press",
}
CREATE_JOB = {
    "verb": "create job",
    "namespace": "widgets",
    "cronjob": "polish",
    "job": "polish-now",
}
ANNOTATE = {"verb": "annotate", "namespace": "argocd", "application": "widgets"}
DELETE = {"verb": "delete", "namespace": "widgets", "resource": "pod", "name": "press-0"}

TAKE: LiteralString = "SELECT item_id FROM take_runs(10)"
REQUEST: LiteralString = "SELECT request_run(%s)"
RECORD: LiteralString = "SELECT record_run(%s, %s, %s)"


def kubectl(action: dict[str, Any], number: int = 101, **extra: Any) -> dict[str, Any]:
    return {
        "kind": "kubectl",
        "ticket": {"repo": REPO, "number": number},
        "summary": "Restart the widget press after its config moved.",
        "action": action,
    } | extra


class Board:
    """The server with a caller the test switches."""

    def __init__(self, store: Store, *, gateway: bool = True) -> None:
        self.identity = AS_SESSION
        self.server = build_server(store, self.who, "operator", gateway=gateway)

    async def who(self) -> Identity:
        return self.identity

    async def call(self, identity: Identity, tool: str, **arguments: Any) -> dict[str, Any]:
        self.identity = identity
        async with Client(self.server) as client:
            return (await client.call_tool(tool, arguments)).data

    async def item(self, action: dict[str, Any], **extra: Any) -> str:
        """A kubectl item a session wrote; the operator holds it."""
        made = await self.call(AS_SESSION, "create_item", item=kubectl(action, **extra))
        return made["item"]["id"]

    async def shown(self, item_id: str) -> dict[str, Any]:
        return await self.call(AS_OPERATOR, "get_item", item_id=item_id)


@pytest.fixture
def board(store: Store) -> Board:
    return Board(store)


@pytest.mark.parametrize("action", [RESTART, CREATE_JOB, ANNOTATE])
async def test_a_run_is_taken_once_and_a_success_closes_the_item(
    board: Board, action: dict[str, Any]
) -> None:
    item_id = await board.item(action)
    asked = await board.call(AS_OPERATOR, "run", item_id=item_id)
    assert asked["status"] == "run asked for"
    assert item_id in asked["confirmation"] or "kubectl" in asked["confirmation"]
    assert (await board.shown(item_id))["gateway_run"]["state"] == "requested"

    taken = await board.call(AS_GATEWAY, "list_runs")
    assert [run["item"] for run in taken["runs"]] == [item_id]
    assert taken["runs"][0]["fields"]["action"] == action | (
        {"hard": False} if action["verb"] == "annotate" else {}
    )
    assert taken["runs"][0]["requested_by"] == OPERATOR.identity
    # Marked running as it was handed out: never handed out again.
    assert (await board.call(AS_GATEWAY, "list_runs"))["runs"] == []
    shown = await board.shown(item_id)
    assert shown["open"] is True
    assert shown["gateway_run"]["state"] == "running"

    recorded = await board.call(
        AS_GATEWAY, "record_run", item_id=item_id, exit_status=0, output=["restarted"]
    )
    assert recorded["status"] == "closed"
    shown = await board.shown(item_id)
    assert (shown["open"], shown["resolution"]) == (False, "done")
    assert shown["result"] == {"cause": "run", "exit_status": 0}
    assert shown["gateway_run"]["state"] == "succeeded"
    assert shown["gateway_run"]["output"] == ["restarted"]


async def test_a_failure_leaves_the_item_open_and_it_never_runs_again(board: Board) -> None:
    item_id = await board.item(RESTART)
    await board.call(AS_OPERATOR, "run", item_id=item_id)
    await board.call(AS_GATEWAY, "list_runs")
    recorded = await board.call(
        AS_GATEWAY,
        "record_run",
        item_id=item_id,
        exit_status=1,
        output=['deployments.apps "press" not found'],
    )
    assert recorded["status"] == "failed"
    shown = await board.shown(item_id)
    assert shown["open"] is True
    assert shown["gateway_run"]["state"] == "failed"
    assert shown["gateway_run"]["exit_status"] == 1
    assert shown["gateway_run"]["output"] == ['deployments.apps "press" not found']
    # Not handed out again, and not asked for again.
    assert (await board.call(AS_GATEWAY, "list_runs"))["runs"] == []
    with pytest.raises(ToolError, match="has a run already"):
        await board.call(AS_OPERATOR, "run", item_id=item_id)
    # A second record is refused too.
    with pytest.raises(ToolError, match="no run that the gateway took"):
        await board.call(AS_GATEWAY, "record_run", item_id=item_id, exit_status=0, output=[])
    # The operator closes it.
    await board.call(AS_OPERATOR, "reject", item_id=item_id, reason="the press is gone")
    assert (await board.shown(item_id))["open"] is False


async def test_run_is_refused_while_no_gateway_is_set_up(store: Store) -> None:
    board = Board(store, gateway=False)
    item_id = await board.item(RESTART)
    with pytest.raises(ToolError, match="gateway is not set up"):
        await board.call(AS_OPERATOR, "run", item_id=item_id)
    assert "gateway_run" not in await board.shown(item_id)


async def test_done_runs_nothing(board: Board) -> None:
    item_id = await board.item(RESTART)
    await board.call(AS_OPERATOR, "done", item_id=item_id)
    shown = await board.shown(item_id)
    assert shown["resolution"] == "done"
    assert "gateway_run" not in shown
    assert (await board.call(AS_GATEWAY, "list_runs"))["runs"] == []


async def test_an_item_closed_before_the_gateway_takes_it_is_not_taken(board: Board) -> None:
    item_id = await board.item(RESTART)
    await board.call(AS_OPERATOR, "run", item_id=item_id)
    await board.call(AS_OPERATOR, "done", item_id=item_id)
    assert (await board.call(AS_GATEWAY, "list_runs"))["runs"] == []
    assert (await board.shown(item_id))["gateway_run"]["state"] == "requested"


async def test_a_success_after_the_operator_closed_the_item_is_recorded_only(
    board: Board,
) -> None:
    item_id = await board.item(RESTART)
    await board.call(AS_OPERATOR, "run", item_id=item_id)
    await board.call(AS_GATEWAY, "list_runs")
    await board.call(AS_OPERATOR, "reject", item_id=item_id, reason="ran it by hand")
    recorded = await board.call(AS_GATEWAY, "record_run", item_id=item_id, exit_status=0, output=[])
    assert recorded["status"] == "recorded"
    shown = await board.shown(item_id)
    assert shown["resolution"] == "rejected"
    assert shown["gateway_run"]["state"] == "succeeded"


@pytest.mark.parametrize(
    ("action", "extra", "message"),
    [
        (DELETE, {}, "does not run kubectl delete"),
        (
            RESTART,
            {"break_glass": True, "break_glass_reason": "Pocket ID is down."},
            "break-glass",
        ),
    ],
)
async def test_run_is_refused_on_what_the_gateway_does_not_run(
    board: Board, action: dict[str, Any], extra: dict[str, Any], message: str
) -> None:
    item_id = await board.item(action, **extra)
    with pytest.raises(ToolError, match=message):
        await board.call(AS_OPERATOR, "run", item_id=item_id)
    assert "gateway_run" not in await board.shown(item_id)
    assert (await board.call(AS_GATEWAY, "list_runs"))["runs"] == []


async def test_run_is_refused_on_another_kind_a_waiting_item_and_a_closed_one(
    board: Board,
) -> None:
    decision = await board.call(
        AS_SESSION,
        "create_item",
        item={
            "kind": "decision",
            "ticket": {"repo": REPO, "number": 101},
            "summary": "Which press first?",
            "options": ["the left one", "the right one"],
        },
    )
    with pytest.raises(ToolError, match="kubectl item only"):
        await board.call(AS_OPERATOR, "run", item_id=decision["item"]["id"])

    first = await board.item(RESTART)
    waiting = await board.call(AS_SESSION, "create_item", item=kubectl(CREATE_JOB), after=[first])
    with pytest.raises(ToolError, match="waits on an open item"):
        await board.call(AS_OPERATOR, "run", item_id=waiting["item"]["id"])

    await board.call(AS_OPERATOR, "done", item_id=first)
    with pytest.raises(ToolError, match="closed"):
        await board.call(AS_OPERATOR, "run", item_id=first)
    # Once what it waited on is done, it can run.
    assert (await board.call(AS_OPERATOR, "run", item_id=waiting["item"]["id"]))[
        "status"
    ] == "run asked for"


@pytest.mark.parametrize(
    "who", [AS_SESSION, AS_RUN, AS_NIGHTLY, AS_RECONCILER, AS_DISPATCHER, AS_GATEWAY]
)
async def test_only_the_operator_has_run(board: Board, who: Identity) -> None:
    item_id = await board.item(RESTART)
    with pytest.raises(ToolError, match="not a tool of this caller's tier"):
        await board.call(who, "run", item_id=item_id)


@pytest.mark.parametrize(
    "who", [AS_OPERATOR, AS_SESSION, AS_RUN, AS_NIGHTLY, AS_RECONCILER, AS_DISPATCHER]
)
async def test_only_the_gateway_has_its_tools(board: Board, who: Identity) -> None:
    with pytest.raises(ToolError, match="not a tool of this caller's tier"):
        await board.call(who, "list_runs")
    with pytest.raises(ToolError, match="not a tool of this caller's tier"):
        await board.call(who, "record_run", item_id="abcdefgh", exit_status=0, output=[])


async def test_the_gateway_has_no_other_tool(board: Board) -> None:
    item_id = await board.item(RESTART)
    for tool, arguments in (
        ("done", {"item_id": item_id}),
        ("reject", {"item_id": item_id, "reason": "no"}),
        ("get_item", {"item_id": item_id}),
        ("create_item", {"item": kubectl(RESTART, number=102)}),
    ):
        with pytest.raises(ToolError, match="not a tool of this caller's tier"):
            await board.call(AS_GATEWAY, tool, **arguments)


async def test_record_run_refuses_a_line_that_is_not_one_line(board: Board) -> None:
    item_id = await board.item(RESTART)
    await board.call(AS_OPERATOR, "run", item_id=item_id)
    await board.call(AS_GATEWAY, "list_runs")
    with pytest.raises(ToolError):
        await board.call(
            AS_GATEWAY, "record_run", item_id=item_id, exit_status=0, output=["two\nlines"]
        )
    with pytest.raises(ToolError):
        await board.call(
            AS_GATEWAY, "record_run", item_id=item_id, exit_status=0, output=["x"] * 21
        )
    assert (await board.shown(item_id))["gateway_run"]["state"] == "running"


# ---- the database's own rules, past the server ----


async def test_the_database_holds_each_function_to_its_caller(app_url: str, board: Board) -> None:
    item_id = await board.item(RESTART)
    for caller in (SESSION, RECONCILER, GATEWAY):
        with pytest.raises(psycopg.errors.InsufficientPrivilege), as_tier(app_url, caller) as conn:
            conn.execute(REQUEST, (item_id,))
    with as_tier(app_url, OPERATOR) as conn:
        conn.execute(REQUEST, (item_id,))
    # Another process at the same tier takes nothing and records nothing.
    for caller in (RECONCILER, DISPATCHER, NIGHTLY):
        with pytest.raises(psycopg.errors.InsufficientPrivilege), as_tier(app_url, caller) as conn:
            conn.execute(TAKE)
        with pytest.raises(psycopg.errors.InsufficientPrivilege), as_tier(app_url, caller) as conn:
            conn.execute(RECORD, (item_id, 0, []))
    # The operator and the agents can't call the gateway's at all.
    for caller in (OPERATOR, SESSION):
        with pytest.raises(psycopg.errors.InsufficientPrivilege), as_tier(app_url, caller) as conn:
            conn.execute(TAKE)
    # A run not taken can't be recorded, even by the gateway.
    with (
        pytest.raises(psycopg.Error, match="no run that the gateway took"),
        as_tier(app_url, GATEWAY) as conn,
    ):
        conn.execute(RECORD, (item_id, 0, []))


@pytest.mark.parametrize("caller", [OPERATOR, SESSION, RECONCILER, GATEWAY])
async def test_no_tier_writes_the_runs_table(app_url: str, board: Board, caller: Caller) -> None:
    item_id = await board.item(RESTART)
    with pytest.raises(psycopg.errors.InsufficientPrivilege), as_tier(app_url, caller) as conn:
        conn.execute(
            "INSERT INTO item_runs (item_id, requested_at, requested_by) VALUES (%s, now(), %s)",
            (item_id, OPERATOR.identity),
        )


@pytest.mark.parametrize(
    ("function", "tier"),
    [
        ("request_run", "board_operator"),
        ("take_runs", "board_process"),
        ("record_run", "board_process"),
    ],
)
def test_each_function_runs_as_the_owner_for_one_tier(
    migrated: None, owner_url: str, function: str, tier: str
) -> None:
    with psycopg.connect(owner_url) as owner:
        row = owner.execute(
            "SELECT prosecdef, proconfig, pg_get_userbyid(proowner), proacl::text "
            "FROM pg_proc WHERE proname = %s",
            (function,),
        ).fetchone()
    assert row is not None
    security_definer, config, function_owner, acl = row
    assert security_definer is True
    assert config == ["search_path=pg_catalog, pg_temp"]
    assert function_owner == "board_owner"
    granted = {
        tier_ for tier_ in ("board_operator", "board_agent", "board_process") if f"{tier_}=X" in acl
    }
    assert granted == {tier}
    assert "{=X" not in acl and ",=X" not in acl  # nothing for PUBLIC
