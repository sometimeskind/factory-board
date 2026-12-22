"""A run's token for the tool gateway (homelab#3991): minted with the claim, good at the
gateway only, and dead when the claim ends. Every repo, number and name here is invented.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import psycopg
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from helpers import DISPATCHER, NIGHTLY, OPERATOR, RECONCILER, RUN, SESSION, as_tier, pr, stage

from factory_board.auth import Identity
from factory_board.server import build_server
from factory_board.store import (
    Caller,
    GatewayToken,
    Item,
    NotPermitted,
    Resolution,
    Store,
    Tier,
    token_sha256,
)

GATEWAY = Caller(Tier.PROCESS, "process:gateway")
RUN_ID = RUN.identity.partition(":")[2]


async def review(store: Store, number: int = 202) -> Item:
    new = replace(stage("review"), subject=pr(number))
    return (await store.create_item(RECONCILER, new)).item


async def claimed(store: Store, run: str = RUN_ID, number: int = 202, seat: str = "tokyo") -> Any:
    item = await review(store, number)
    return await store.claim_item(DISPATCHER, item.id, run, 30, seat=seat, seat_type="normal")


async def test_a_claim_mints_a_second_token_for_the_gateway(store: Store) -> None:
    claim = await claimed(store)
    assert claim.token is not None and claim.gateway_token is not None
    assert len(claim.gateway_token) >= 43
    assert claim.gateway_token != claim.token
    assert await store.gateway_token_run(GATEWAY, claim.gateway_token) == GatewayToken(
        "gateway", RUN_ID, claim.item.id, "review", True
    )
    # Another claim mints another one.
    other = await claimed(store, "20260101-review-02", 203, "seoul")
    assert other.gateway_token not in (claim.gateway_token, claim.token, other.token)


async def test_the_gateway_token_is_no_board_token_and_the_board_token_no_gateway_token(
    store: Store,
) -> None:
    claim = await claimed(store)
    # The board's own sign-in knows a run by its board token only.
    assert await store.run_for_token(claim.gateway_token) is None
    assert await store.run_for_token(claim.token) is not None
    # And the gateway is told a board token is the board's, with nothing about the run.
    assert await store.gateway_token_run(GATEWAY, claim.token) == GatewayToken(
        "board", None, None, None, None
    )
    for other in ("", "not-a-token", claim.gateway_token + "x", token_sha256(claim.gateway_token)):
        assert await store.gateway_token_run(GATEWAY, other) is None


async def test_the_gateway_token_dies_when_the_item_closes(store: Store) -> None:
    claim = await claimed(store)
    await store.close_item(RUN, claim.item.id, Resolution.DONE, {"verdict": "approve"})
    assert await store.gateway_token_run(GATEWAY, claim.gateway_token) == GatewayToken(
        "gateway", RUN_ID, claim.item.id, "review", False
    )


async def test_the_gateway_token_dies_when_the_claim_is_released(store: Store) -> None:
    claim = await claimed(store)
    await store.release_claim(DISPATCHER, claim.item.id, "stopped")
    found = await store.gateway_token_run(GATEWAY, claim.gateway_token)
    assert found is not None and found.claimed is False
    # The next claim on the item has its own token, and the old one stays dead.
    again = await store.claim_item(
        DISPATCHER, claim.item.id, "20260101-review-02", 30, seat="seoul", seat_type="normal"
    )
    assert again.gateway_token is not None
    assert (await store.gateway_token_run(GATEWAY, again.gateway_token)) == GatewayToken(
        "gateway", "20260101-review-02", claim.item.id, "review", True
    )
    found = await store.gateway_token_run(GATEWAY, claim.gateway_token)
    assert found is not None and found.claimed is False


async def test_the_gateway_token_dies_when_the_claim_runs_out(
    store: Store, conn: psycopg.Connection
) -> None:
    claim = await claimed(store)
    conn.execute("UPDATE claims SET expires_at = now() - interval '1 minute'")
    found = await store.gateway_token_run(GATEWAY, claim.gateway_token)
    assert found is not None and found.claimed is False


async def test_a_stale_claim_mints_no_gateway_token(store: Store) -> None:
    work = replace(stage("work", 101), input_hash="h1")
    item = (await store.create_item(RECONCILER, work)).item
    claim = await store.claim_item(
        DISPATCHER, item.id, RUN_ID, 30, "h2", seat="tokyo", seat_type="normal"
    )
    assert claim.stale
    assert (claim.token, claim.gateway_token) == (None, None)


async def test_the_claims_table_keeps_the_hash_and_no_tier_reads_it(
    store: Store, conn: psycopg.Connection, app_url: str
) -> None:
    claim = await claimed(store)
    kept = conn.execute("SELECT gateway_token_sha256 FROM claims").fetchall()
    assert kept == [(token_sha256(claim.gateway_token),)]
    for caller in (OPERATOR, SESSION, DISPATCHER, GATEWAY):
        with as_tier(app_url, caller) as tier, pytest.raises(psycopg.errors.InsufficientPrivilege):
            tier.execute("SELECT gateway_token_sha256 FROM claims")


@pytest.mark.parametrize("caller", [OPERATOR, SESSION, RUN, DISPATCHER, RECONCILER, NIGHTLY])
async def test_only_the_gateway_asks_whose_token_it_is(store: Store, caller: Caller) -> None:
    claim = await claimed(store)
    with pytest.raises(NotPermitted):
        await store.gateway_token_run(caller, claim.gateway_token)


@pytest.mark.parametrize("caller", [OPERATOR, SESSION, RUN, GATEWAY, RECONCILER])
def test_only_the_dispatcher_sets_a_gateway_token(
    store: Store, app_url: str, caller: Caller
) -> None:
    with (
        as_tier(app_url, caller) as tier,
        pytest.raises(psycopg.errors.InsufficientPrivilege),
    ):
        tier.execute("SELECT set_gateway_token(%s, %s)", (RUN_ID, "a" * 64))


async def test_a_gateway_token_is_set_once_on_a_running_claim(store: Store, app_url: str) -> None:
    claim = await claimed(store)
    with as_tier(app_url, DISPATCHER) as tier, pytest.raises(psycopg.Error, match="no running"):
        tier.execute("SELECT set_gateway_token(%s, %s)", (RUN_ID, "a" * 64))
    with as_tier(app_url, DISPATCHER) as tier, pytest.raises(psycopg.Error, match="no running"):
        tier.execute("SELECT set_gateway_token(%s, %s)", ("20260101-review-09", "a" * 64))
    with as_tier(app_url, DISPATCHER) as tier, pytest.raises(psycopg.Error, match="64 lower-case"):
        tier.execute("SELECT set_gateway_token(%s, %s)", (RUN_ID, "A" * 64))
    found = await store.gateway_token_run(GATEWAY, claim.gateway_token)
    assert found is not None and found.claimed is True


# ---- the tools ----

AS_GATEWAY = Identity(GATEWAY, operator_typed=False)
AS_DISPATCHER = Identity(DISPATCHER, operator_typed=False)
AS_RUN = Identity(RUN, operator_typed=False)


class Board:
    """The server with a caller the test switches."""

    def __init__(self, store: Store) -> None:
        self.identity = AS_DISPATCHER
        self.server = build_server(store, self.who, "operator", gateway=True)

    async def who(self) -> Identity:
        return self.identity

    async def call(self, identity: Identity, tool: str, **arguments: Any) -> dict[str, Any]:
        self.identity = identity
        async with Client(self.server) as client:
            return (await client.call_tool(tool, arguments)).data


async def test_claim_answers_with_both_tokens_and_whose_token_names_the_run(
    store: Store,
) -> None:
    board = Board(store)
    item = await review(store)
    made = await board.call(
        AS_DISPATCHER,
        "claim",
        item_id=item.id,
        run_id=RUN_ID,
        cap_minutes=30,
        seat="tokyo",
        seat_type="normal",
    )
    assert made["status"] == "claimed"
    assert made["gateway_token"] and made["gateway_token"] != made["token"]

    asked = await board.call(AS_GATEWAY, "whose_token", token=made["gateway_token"])
    assert asked == {
        "status": "claimed",
        "audience": "gateway",
        "run": RUN_ID,
        "item": item.id,
        "stage": "review",
    }
    assert await board.call(AS_GATEWAY, "whose_token", token=made["token"]) == {
        "status": "refused",
        "audience": "board",
    }
    assert await board.call(AS_GATEWAY, "whose_token", token="x" * 43) == {"status": "unknown"}

    await store.close_item(RUN, item.id, Resolution.DONE, {"verdict": "approve"})
    ended = await board.call(AS_GATEWAY, "whose_token", token=made["gateway_token"])
    assert ended == asked | {"status": "ended"}


@pytest.mark.parametrize("identity", [AS_DISPATCHER, AS_RUN])
async def test_whose_token_is_the_gateway_s_tool_alone(store: Store, identity: Identity) -> None:
    board = Board(store)
    claim = await claimed(store)
    with pytest.raises(ToolError, match="not a tool of this caller's tier"):
        await board.call(identity, "whose_token", token=claim.gateway_token)
