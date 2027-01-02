"""Entry point: `python -m factory_board migrate`, and `python -m factory_board serve`."""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from collections.abc import Sequence
from functools import partial

from factory_board.config import ConfigError, ServerSettings, Settings
from factory_board.migrate import MigrationError, apply_migrations

log = logging.getLogger(__name__)


def migrate() -> int:
    try:
        settings = Settings.from_env()
        applied = apply_migrations(settings.migrate_url(), settings.migrations_dir)
    except (ConfigError, MigrationError) as exc:
        print(f"factory-board: {exc}", file=sys.stderr)
        return 1
    for label in applied:
        print(f"applied {label}")
    if not applied:
        print("nothing to apply")
    return 0


async def serve(database_url: str, settings: ServerSettings) -> None:
    """The MCP on the port, the metrics on a port of their own, and the Alertmanager hook on
    a third."""
    import asyncpg  # pyright: ignore[reportMissingTypeStubs]
    import httpx
    import uvicorn
    from prometheus_client import start_http_server

    from factory_board import metrics, overview
    from factory_board.answers import reader_for
    from factory_board.auth import build_auth, identity_resolver, postgres_store
    from factory_board.hook import build_app
    from factory_board.listener import Listener
    from factory_board.matrix import client_for
    from factory_board.rooms import RoomSender
    from factory_board.server import Verbs, build_server
    from factory_board.store import Caller, Store, Tier, make_pool
    from factory_board.web import add_pages

    # Reads counts only; it holds no item and writes nothing.
    reader = Caller(Tier.PROCESS, "process:metrics")

    async def refresh(store: Store) -> None:
        while True:
            try:
                metrics.show(await store.stats(reader))
                if settings.matrix is not None:
                    metrics.show_outbox(await store.outbox_stats(reader))
            except Exception:
                log.exception("could not read the item counts")
            await asyncio.sleep(metrics.REFRESH_SECONDS)

    untyped: object = asyncpg
    proxy_pool = await untyped.create_pool(database_url, min_size=1, max_size=2)  # type: ignore[attr-defined]
    try:
        # The HTTP client is Matrix's; without the Matrix settings nothing uses it.
        async with httpx.AsyncClient() as http, make_pool(database_url) as pool:
            store = Store(
                pool,
                matrix=settings.matrix is not None,
                operations=settings.matrix is not None and settings.matrix.operations is not None,
                operator=f"human:{settings.operator}",
            )
            auth, static = build_auth(settings, postgres_store(proxy_pool), store.run_for_token)
            gateway = settings.gateway_token_sha256 is not None
            mcp = build_server(
                store,
                identity_resolver(settings.operator_group, static, settings.test_operator),
                settings.operator,
                auth=auth,
                gateway=gateway,
                revision=settings.revision,
            )
            # The overview page, beside the MCP: 404 until FACTORY_BOARD_SESSION_KEY is set.
            verbs = Verbs(store, gateway)
            add_pages(mcp, settings, partial(overview.read, store), verbs)
            # A plain socket on "::" also accepts IPv4.
            start_http_server(settings.metrics_port, addr="::")
            background = [asyncio.create_task(refresh(store))]
            # What the hook queued goes out here, apart from it: the hook never waits on Matrix.
            matrix = client_for(settings, http)
            if matrix is not None and settings.matrix is not None:
                sender = RoomSender(store, matrix, settings.matrix.operations)
                background.append(asyncio.create_task(sender.run()))
                # The operator's answers in the Operations room, apart from what is sent there.
                answers = reader_for(settings, store, matrix, verbs)
                if answers is not None:
                    background.append(asyncio.create_task(answers.run()))
            # Its own listener, so nothing the gateway routes to the MCP's port reaches it.
            hook = uvicorn.Server(
                uvicorn.Config(
                    build_app(store, settings.alertmanager_token_sha256, settings.alert_stage),
                    host=settings.host,
                    port=settings.hook_port,
                )
            )
            hooking = asyncio.create_task(hook.serve())
            try:
                # The hook takes the signals first and the MCP after it, so a SIGTERM reaches the
                # MCP: once that has stopped, the hook does.
                await asyncio.sleep(0)
                # Not mcp.run_async: its server cancels what is open at shutdown as an error.
                await Listener(mcp.http_app(), settings.host, settings.port).serve()
            finally:
                hook.should_exit = True
                await hooking
                for task in background:
                    task.cancel()
                # Before the pool and the client they use are closed.
                await asyncio.gather(*background, return_exceptions=True)
    finally:
        await proxy_pool.close()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="factory-board")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("migrate", help="apply the pending migrations and exit")
    commands.add_parser("serve", help="serve the MCP and the metrics")
    args = parser.parse_args(argv)

    if args.command == "migrate":
        return migrate()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    try:
        database_url = Settings.from_env().serve_url()
        settings = ServerSettings.from_env()
    except ConfigError as exc:
        print(f"factory-board: {exc}", file=sys.stderr)
        return 1
    asyncio.run(serve(database_url, settings))
    return 0


if __name__ == "__main__":
    sys.exit(main())
