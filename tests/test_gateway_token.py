"""The tool gateway's token (homelab#3241): its setting, and who the server takes its bearer
for. The app, the stub issuer and the calls are test_auth.py's. Every token here is invented.
"""

from __future__ import annotations

import pytest
import test_auth
from test_auth import ACCEPT, INIT, PRIVATE, ROUTE_HEADER, served, sha256, told, whoami
from test_config import SERVER_ENV

from factory_board.auth import SESSION_HEADER
from factory_board.config import ConfigError, ServerSettings

GATEWAY_TOKEN = "gateway-token-for-tests"
AS_GATEWAY = {"Authorization": f"Bearer {GATEWAY_TOKEN}"}
VARIABLE = "FACTORY_BOARD_GATEWAY_TOKEN_SHA256"

# test_auth.py's fixtures, under their own names.
issuer = test_auth.issuer
settings = test_auth.settings


def test_the_gateway_s_hash_is_read_and_is_off_when_unset() -> None:
    assert ServerSettings.from_env(SERVER_ENV).gateway_token_sha256 is None
    read = ServerSettings.from_env(SERVER_ENV | {VARIABLE: "f" * 64})
    assert read.gateway_token_sha256 == "f" * 64
    assert read.dispatcher_token_sha256 is None


@pytest.mark.parametrize("value", ["abc", "F" * 64, "f" * 63, "g" * 64])
def test_a_malformed_gateway_hash_is_refused(value: str) -> None:
    with pytest.raises(ConfigError, match="GATEWAY_TOKEN_SHA256 must be"):
        ServerSettings.from_env(SERVER_ENV | {VARIABLE: value})


@pytest.mark.parametrize(
    "other", ["SESSION", "NIGHTLY", "RECONCILER", "DISPATCHER", "ALERTMANAGER"]
)
def test_the_gateway_s_hash_must_differ_from_every_other(other: str) -> None:
    same = {VARIABLE: "f" * 64, f"FACTORY_BOARD_{other}_TOKEN_SHA256": "f" * 64}
    with pytest.raises(ConfigError, match="must differ"):
        ServerSettings.from_env(SERVER_ENV | same)


async def test_the_gateway_token_is_the_gateway_at_the_process_tier(
    settings: ServerSettings,
) -> None:
    configured = {"gateway_token_sha256": sha256(GATEWAY_TOKEN)}
    async with served(settings, **configured) as (client, _, _):
        # Whatever session it says it is.
        result = await whoami(client, PRIVATE | AS_GATEWAY | {SESSION_HEADER: "0a1b2c3d"})
        assert told(result) == {
            "tier": "board_process",
            "identity": "process:gateway",
            "operator_typed": False,
        }


@pytest.mark.parametrize("headers", [{}, {ROUTE_HEADER: "public"}])
async def test_the_gateway_token_is_refused_off_the_private_route(
    settings: ServerSettings, headers: dict[str, str]
) -> None:
    before = test_auth.refused("gateway")
    configured = {"gateway_token_sha256": sha256(GATEWAY_TOKEN)}
    async with served(settings, **configured) as (client, _, _):
        response = await client.post("/mcp", json=INIT, headers=ACCEPT | headers | AS_GATEWAY)
    assert response.status_code == 401
    assert test_auth.refused("gateway") > before
