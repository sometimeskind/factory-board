"""The history gate's token (homelab#3677): its setting, and who the server takes its bearer
for. The app, the stub issuer and the calls are test_auth.py's. Every token here is invented.
"""

from __future__ import annotations

import pytest
import test_auth
from test_auth import ACCEPT, INIT, PRIVATE, ROUTE_HEADER, served, sha256, told, whoami
from test_config import SERVER_ENV

from factory_board.auth import SESSION_HEADER
from factory_board.config import ConfigError, ServerSettings

HISTORY_GATE_TOKEN = "history-gate-token-for-tests"
AS_HISTORY_GATE = {"Authorization": f"Bearer {HISTORY_GATE_TOKEN}"}
VARIABLE = "FACTORY_BOARD_HISTORY_GATE_TOKEN_SHA256"

# test_auth.py's fixtures, under their own names.
issuer = test_auth.issuer
settings = test_auth.settings


def test_the_history_gate_s_hash_is_read_and_is_off_when_unset() -> None:
    assert ServerSettings.from_env(SERVER_ENV).history_gate_token_sha256 is None
    read = ServerSettings.from_env(SERVER_ENV | {VARIABLE: "e" * 64})
    assert read.history_gate_token_sha256 == "e" * 64
    assert (read.dispatcher_token_sha256, read.gateway_token_sha256) == (None, None)


@pytest.mark.parametrize("value", ["abc", "E" * 64, "e" * 63, "g" * 64])
def test_a_malformed_history_gate_hash_is_refused(value: str) -> None:
    with pytest.raises(ConfigError, match="HISTORY_GATE_TOKEN_SHA256 must be"):
        ServerSettings.from_env(SERVER_ENV | {VARIABLE: value})


def test_the_hash_of_an_empty_history_gate_token_is_refused() -> None:
    with pytest.raises(ConfigError, match=f"^{VARIABLE} is the hash of an empty token$"):
        ServerSettings.from_env(SERVER_ENV | {VARIABLE: sha256("")})


@pytest.mark.parametrize(
    "other", ["SESSION", "NIGHTLY", "RECONCILER", "DISPATCHER", "GATEWAY", "ALERTMANAGER"]
)
def test_the_history_gate_s_hash_must_differ_from_every_other(other: str) -> None:
    same = {VARIABLE: "e" * 64, f"FACTORY_BOARD_{other}_TOKEN_SHA256": "e" * 64}
    with pytest.raises(ConfigError, match="must differ"):
        ServerSettings.from_env(SERVER_ENV | same)


async def test_the_history_gate_token_is_the_history_gate_at_the_process_tier(
    settings: ServerSettings,
) -> None:
    configured = {"history_gate_token_sha256": sha256(HISTORY_GATE_TOKEN)}
    async with served(settings, **configured) as (client, _, _):
        # Whatever session it says it is.
        result = await whoami(client, PRIVATE | AS_HISTORY_GATE | {SESSION_HEADER: "0a1b2c3d"})
        assert told(result) == {
            "tier": "board_process",
            "identity": "process:history-gate",
            "operator_typed": False,
        }
        # The other tokens are who they were.
        result = await whoami(client, PRIVATE | test_auth.AS_NIGHTLY)
        assert told(result)["identity"] == "process:nightly"


@pytest.mark.parametrize("headers", [{}, {ROUTE_HEADER: "public"}])
async def test_the_history_gate_token_is_refused_off_the_private_route(
    settings: ServerSettings, headers: dict[str, str]
) -> None:
    before = test_auth.refused("history-gate")
    configured = {"history_gate_token_sha256": sha256(HISTORY_GATE_TOKEN)}
    async with served(settings, **configured) as (client, _, _):
        response = await client.post("/mcp", json=INIT, headers=ACCEPT | headers | AS_HISTORY_GATE)
    assert response.status_code == 401
    assert test_auth.refused("history-gate") > before


async def test_the_history_gate_token_is_off_when_unset(settings: ServerSettings) -> None:
    assert settings.history_gate_token_sha256 is None
    async with served(settings) as (client, _, _):
        response = await client.post("/mcp", json=INIT, headers=ACCEPT | PRIVATE | AS_HISTORY_GATE)
    assert response.status_code == 401
