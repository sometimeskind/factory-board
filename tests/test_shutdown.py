"""How the server stops: the real `serve` process, with a request still open when it is told to.

The stub issuer is test_auth.py's. Every token, name and URL here is invented.
"""

from __future__ import annotations

import asyncio
import os
import re
import signal
import socket
import subprocess
import sys
import time
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import psycopg
import pytest
import test_auth
from cryptography.fernet import Fernet
from psycopg.conninfo import conninfo_to_dict
from test_auth import ACCEPT, AS_SESSION, BASE, PRIVATE, SESSION_TOKEN, rpc_result, sha256, told
from test_config import SERVER_ENV

from factory_board.auth import SESSION_HEADER

issuer = test_auth.issuer

PROTOCOL = "2026-07-28"
WAITING = "Waiting for connections to close"


def modern(method: str, **params: Any) -> dict[str, Any]:
    """A request on the MCP's sessionless path: each one says its protocol and its client."""
    meta = {
        "io.modelcontextprotocol/protocolVersion": PROTOCOL,
        "io.modelcontextprotocol/clientInfo": {"name": "test", "version": "0"},
        "io.modelcontextprotocol/clientCapabilities": {},
    }
    headers = {"MCP-Protocol-Version": PROTOCOL, "Mcp-Method": method}
    if "name" in params:
        headers["Mcp-Name"] = params["name"]
    return {
        "headers": headers,
        "json": {"jsonrpc": "2.0", "id": 1, "method": method, "params": params | {"_meta": meta}},
    }


LISTEN = modern("subscriptions/listen", notifications={"toolsListChanged": True})
LIST_ITEMS = modern("tools/call", name="list_items", arguments={})


async def until(true: Callable[[], bool], what: str) -> None:
    deadline = time.monotonic() + 30
    while not true():
        assert time.monotonic() < deadline, f"not within 30 seconds: {what}"
        await asyncio.sleep(0.05)


class Served:
    """The server's process, what it logged, and a client that comes as the route sends it."""

    def __init__(self, process: subprocess.Popen[bytes], log: Path, client: httpx.AsyncClient):
        self.process = process
        self.client = client
        self._log = log

    def log(self) -> str:
        return self._log.read_text(encoding="utf-8")

    def stop(self) -> None:
        """What the kubelet sends."""
        self.process.send_signal(signal.SIGTERM)

    async def stopped(self) -> str:
        """Everything it logged, once it has ended."""
        await until(lambda: self.process.poll() is not None, "the server stops")
        return self.log()


def free_ports(count: int) -> list[int]:
    sockets = [socket.create_server(("", 0)) for _ in range(count)]
    ports = [held.getsockname()[1] for held in sockets]
    for held in sockets:
        held.close()
    return ports


@asynccontextmanager
async def serving(app_url: str, issuer: str, log: Path) -> AsyncGenerator[Served]:
    info = conninfo_to_dict(app_url)
    port, metrics_port, hook_port = free_ports(3)
    env = (
        dict(os.environ)
        | SERVER_ENV
        | {
            "FACTORY_BOARD_DATABASE_URL": (
                f"postgresql://{info['user']}:{info['password']}"
                f"@{info['host']}:{info['port']}/{info['dbname']}"
            ),
            "FACTORY_BOARD_OIDC_CONFIG_URL": f"{issuer}/.well-known/openid-configuration",
            "FACTORY_BOARD_STORAGE_KEY": Fernet.generate_key().decode(),
            "FACTORY_BOARD_SESSION_TOKEN_SHA256": sha256(SESSION_TOKEN),
            "FACTORY_BOARD_PORT": str(port),
            "FACTORY_BOARD_METRICS_PORT": str(metrics_port),
            "FACTORY_BOARD_HOOK_PORT": str(hook_port),
        }
    )
    with log.open("wb") as output:
        process = subprocess.Popen(
            [sys.executable, "-m", "factory_board", "serve"],
            env=env,
            stdout=output,
            stderr=subprocess.STDOUT,
        )
    # The route passes the public name on, and the server must take it.
    headers = ACCEPT | PRIVATE | AS_SESSION | {SESSION_HEADER: "0a1b2c3d", "Host": BASE[8:]}
    try:
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}", headers=headers, timeout=30
        ) as client:
            served = Served(process, log, client)

            def listening() -> bool:
                assert process.poll() is None, served.log()
                return served.log().count("Uvicorn running on") == 2

            await until(listening, "both listeners are up")
            yield served
    finally:
        process.kill()
        process.wait()


def assert_quiet(log: str) -> None:
    assert WAITING in log, log
    assert not re.search(r"\b(ERROR|CRITICAL)\b|Traceback", log), log


@asynccontextmanager
async def held_call(served: Served, conn: psycopg.Connection) -> AsyncGenerator[Any]:
    """A tool call that waits in the database for as long as the block lasts."""
    # One that nothing holds up, first: the call itself is good.
    assert told(rpc_result(await served.client.post("/mcp", **LIST_ITEMS))["result"]) == {
        "items": []
    }

    def blocked() -> bool:
        # In this test's database: pg_locks shows the whole server's, other tests' included.
        row = conn.execute(
            "SELECT count(*) FROM pg_locks WHERE NOT granted AND database = "
            "(SELECT oid FROM pg_database WHERE datname = current_database())"
        ).fetchone()
        return row is not None and row[0] > 0

    with conn.transaction():
        conn.execute("LOCK TABLE items IN ACCESS EXCLUSIVE MODE")
        call = asyncio.create_task(served.client.post("/mcp", **LIST_ITEMS))
        await until(blocked, "the call waits on the lock")
        yield call


async def test_an_open_stream_ends_cleanly_when_the_server_stops(
    migrated: None, app_url: str, issuer: str, tmp_path: Path
) -> None:
    async with serving(app_url, issuer, tmp_path / "log") as served:
        async with served.client.stream("POST", "/mcp", **LISTEN) as response:
            if response.status_code != 200:
                pytest.fail(f"{response.status_code}: {(await response.aread()).decode()}")
            lines = response.aiter_lines()
            async for line in lines:
                if line.startswith("data:"):
                    break
            served.stop()
            # To its end: a stream that is cut off raises here.
            async for _ in lines:
                pass
        assert_quiet(await served.stopped())


async def test_a_call_in_flight_when_the_server_stops_gets_its_answer(
    migrated: None, conn: psycopg.Connection, app_url: str, issuer: str, tmp_path: Path
) -> None:
    async with serving(app_url, issuer, tmp_path / "log") as served:
        async with held_call(served, conn) as call:
            served.stop()
            await until(lambda: WAITING in served.log(), "the server waits for the call")
            assert not call.done()
        response = await call
        assert response.status_code == 200, response.text
        assert told(rpc_result(response)["result"]) == {"items": []}
        assert_quiet(await served.stopped())


async def test_a_call_longer_than_the_limit_is_ended_without_an_error(
    migrated: None, conn: psycopg.Connection, app_url: str, issuer: str, tmp_path: Path
) -> None:
    async with serving(app_url, issuer, tmp_path / "log") as served:
        async with held_call(served, conn) as call:
            served.stop()
            # A whole response, whatever it says: a connection that is cut off raises here.
            await call
            log = await served.stopped()
        assert_quiet(log)
