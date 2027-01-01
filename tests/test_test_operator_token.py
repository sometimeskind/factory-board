"""The test operator's token (homelab#3107): the operator tier without a sign-in, on a test
board only. The app, the stub issuer and the calls are test_auth.py's. Every token here is
invented.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest
import test_auth
from fastmcp.exceptions import ToolError
from key_value.aio.stores.memory import MemoryStore
from test_auth import ACCEPT, INIT, PRIVATE, ROUTE_HEADER, served, sha256, told, whoami
from test_config import SERVER_ENV

from factory_board.auth import SESSION_HEADER, build_auth, identity_resolver
from factory_board.config import ConfigError, ServerSettings

TEST_OPERATOR_TOKEN = "test-operator-token-for-tests"
AS_TEST_OPERATOR = {"Authorization": f"Bearer {TEST_OPERATOR_TOKEN}"}
VARIABLE = "FACTORY_BOARD_TEST_OPERATOR_TOKEN_SHA256"
OPERATOR = {"FACTORY_BOARD_OPERATOR": "test-olive"}
# The settings of a board that takes the token.
ON_A_TEST_BOARD: dict[str, Any] = {
    "operator": "test-olive",
    "test_operator_token_sha256": sha256(TEST_OPERATOR_TOKEN),
}

# test_auth.py's fixtures, under their own names.
issuer = test_auth.issuer
settings = test_auth.settings


def test_the_token_is_off_when_unset_even_on_a_test_board() -> None:
    for env in (SERVER_ENV, SERVER_ENV | OPERATOR, SERVER_ENV | OPERATOR | {VARIABLE: " "}):
        read = ServerSettings.from_env(env)
        assert read.test_operator_token_sha256 is None
        assert read.test_operator is None


def test_the_token_stands_for_the_board_s_operator() -> None:
    read = ServerSettings.from_env(SERVER_ENV | OPERATOR | {VARIABLE: "e" * 64})
    assert read.test_operator_token_sha256 == "e" * 64
    assert read.test_operator == "test-olive"


@pytest.mark.parametrize("operator", ["olive", "test", "Test-olive", "olive-test-", "testolive"])
def test_a_board_whose_operator_is_no_test_operator_refuses_to_start(operator: str) -> None:
    env = SERVER_ENV | {"FACTORY_BOARD_OPERATOR": operator}
    assert ServerSettings.from_env(env).operator == operator
    with pytest.raises(ConfigError, match=f"{VARIABLE} is for a test board only"):
        ServerSettings.from_env(env | {VARIABLE: "e" * 64})


@pytest.mark.parametrize("value", ["abc", "E" * 64, "e" * 63, "g" * 64])
def test_a_malformed_hash_is_refused(value: str) -> None:
    with pytest.raises(ConfigError, match="TEST_OPERATOR_TOKEN_SHA256 must be"):
        ServerSettings.from_env(SERVER_ENV | OPERATOR | {VARIABLE: value})


@pytest.mark.parametrize(
    "other", ["SESSION", "NIGHTLY", "RECONCILER", "DISPATCHER", "GATEWAY", "ALERTMANAGER"]
)
def test_the_hash_must_differ_from_every_other(other: str) -> None:
    same = {VARIABLE: "e" * 64, f"FACTORY_BOARD_{other}_TOKEN_SHA256": "e" * 64}
    with pytest.raises(ConfigError, match="must differ"):
        ServerSettings.from_env(SERVER_ENV | OPERATOR | same)


async def test_the_token_is_the_operator_at_the_operator_tier(settings: ServerSettings) -> None:
    async with served(settings, **ON_A_TEST_BOARD) as (client, _, _):
        # Whatever session it says it is.
        result = await whoami(client, PRIVATE | AS_TEST_OPERATOR | {SESSION_HEADER: "0a1b2c3d"})
        assert told(result) == {
            "tier": "board_operator",
            "identity": "human:test-olive",
            "operator_typed": True,
        }
        # The other tokens are who they were.
        result = await whoami(client, PRIVATE | test_auth.AS_NIGHTLY)
        assert told(result)["identity"] == "process:nightly"


@pytest.mark.parametrize("headers", [{}, {ROUTE_HEADER: "public"}, {ROUTE_HEADER: "Private"}])
async def test_the_token_is_refused_off_the_private_route(
    settings: ServerSettings, headers: dict[str, str]
) -> None:
    before = test_auth.refused("test-operator")
    async with served(settings, **ON_A_TEST_BOARD) as (client, _, _):
        response = await client.post("/mcp", json=INIT, headers=ACCEPT | headers | AS_TEST_OPERATOR)
    assert response.status_code == 401
    assert test_auth.refused("test-operator") > before


async def test_the_token_is_unknown_to_a_board_that_has_none(settings: ServerSettings) -> None:
    async with served(settings) as (client, _, _):
        response = await client.post("/mcp", json=INIT, headers=ACCEPT | PRIVATE | AS_TEST_OPERATOR)
        assert response.status_code == 401


async def test_the_resolver_gives_no_operator_it_was_not_told_of(
    settings: ServerSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A token the verifier accepts is still nobody's when the resolver has no test operator."""
    _, static = build_auth(replace(settings, **ON_A_TEST_BOARD), MemoryStore())
    assert static is not None

    def accepts(token: str) -> str:
        return "test-operator"

    monkeypatch.setattr(static, "accepts", accepts)
    test_auth.signed_in(monkeypatch, {"sub": "test-operator"})
    with pytest.raises(ToolError, match="no test operator"):
        await identity_resolver(settings.operator_group, static)()
