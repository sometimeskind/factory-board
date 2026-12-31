"""Fixtures: a real Postgres, named by FACTORY_BOARD_TEST_DATABASE_URL.

There is no fake and no skip: a test that needs the database fails without one.
Locally `just test` starts a throwaway Postgres in podman; CI runs a postgres service.

The variable names a superuser on a database that holds nothing else. The fixtures use it
to create the board's roles (dev/roles.sql) and to empty the `public` schema before every
test. The code under test never connects with it: migrations run as board_owner and the
store as board_app, the way they do in a deployment.
"""

from __future__ import annotations

import cProfile
import io
import os
import pstats
import time
from collections import defaultdict
from collections.abc import AsyncIterator, Generator, Iterator
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from factory_board.config import DEFAULT_MIGRATIONS_DIR
from factory_board.migrate import apply_migrations
from factory_board.store import Pool, Store, make_pool

ENV_VAR = "FACTORY_BOARD_TEST_DATABASE_URL"
ROLES_SQL = Path(__file__).resolve().parent.parent / "dev" / "roles.sql"

# A profile of the suite, for one CI run (homelab#4826). The next commit takes it out.
_fixtures: dict[str, list[float]] = defaultdict(list)
_phases: dict[str, list[float]] = defaultdict(list)
_files: dict[str, list[float]] = defaultdict(list)
_profile = cProfile.Profile()


@pytest.hookimpl(wrapper=True)
def pytest_fixture_setup(fixturedef: Any) -> Generator[None, Any, Any]:
    start = time.perf_counter()
    try:
        return (yield)
    finally:
        _fixtures[fixturedef.argname].append(time.perf_counter() - start)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_call(item: pytest.Item) -> Generator[None, Any, Any]:
    profiled = item.path.name == "test_closes_on.py"
    if profiled:
        _profile.enable()
    try:
        return (yield)
    finally:
        if profiled:
            _profile.disable()


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    _phases[report.when].append(report.duration)
    _files[f"{report.location[0]} {report.when}"].append(report.duration)


def _table(out: Any, title: str, rows: dict[str, list[float]], least: float) -> None:
    out.section(title)
    for name, took in sorted(rows.items(), key=lambda row: -sum(row[1])):
        if sum(took) >= least:
            each = 1000 * sum(took) / len(took)
            out.write_line(f"{sum(took):8.1f} s {len(took):6d} x {each:8.1f} ms  {name}")


def _bench(out: Any, url: str) -> None:
    """What a copy of a migrated template would cost here, by strategy."""
    out.section("bench: a database per test")
    took: dict[str, list[float]] = defaultdict(list)
    with psycopg.connect(url, autocommit=True) as conn:
        for name in ("fsync", "synchronous_commit", "shared_buffers", "max_connections"):
            row = conn.execute(f"SHOW {name}").fetchone()
            out.write_line(f"{name} = {row and row[0]}")
        conn.execute("CREATE DATABASE bench_template OWNER board_owner")
        owner = make_conninfo(
            url, dbname="bench_template", user="board_owner", password="board_owner"
        )
        apply_migrations(owner, DEFAULT_MIGRATIONS_DIR)
        size = conn.execute("SELECT pg_database_size('bench_template')").fetchone()
        out.write_line(f"template size = {size and size[0]}")

        def timed(label: str, statement: str) -> None:
            start = time.perf_counter()
            conn.execute(statement)
            took[label].append(time.perf_counter() - start)

        for strategy in ("wal_log", "file_copy"):
            for number in range(20):
                name = f"bench_{strategy}_{number}"
                timed(
                    f"create {strategy}",
                    f"CREATE DATABASE {name} TEMPLATE bench_template STRATEGY {strategy}",
                )
                with psycopg.connect(make_conninfo(url, dbname=name)) as other:
                    other.execute("CREATE TABLE used (id integer)")
                timed(f"drop at once, {strategy}", f"DROP DATABASE {name} WITH (FORCE)")
            for number in range(20):
                name = f"bench_{strategy}_{number}"
                conn.execute(f"CREATE DATABASE {name} TEMPLATE bench_template STRATEGY {strategy}")
            for number in range(20):
                name = f"bench_{strategy}_{number}"
                timed(f"drop later, {strategy}", f"DROP DATABASE {name} WITH (FORCE)")
        conn.execute("DROP DATABASE bench_template WITH (FORCE)")
    _table(out, "bench: times", took, 0)


def pytest_terminal_summary(terminalreporter: Any) -> None:
    out = terminalreporter
    out.section("profile")
    out.write_line(f"cpus = {os.cpu_count()}")
    _table(out, "profile: phases", _phases, 0)
    _table(out, "profile: fixtures, each without the ones it asks for", _fixtures, 1)
    _table(out, "profile: files", _files, 5)
    text = io.StringIO()
    stats = pstats.Stats(_profile, stream=text)
    stats.sort_stats("cumulative").print_stats(70)
    stats.sort_stats("tottime").print_stats(30)
    out.section("profile: calls of test_closes_on.py")
    out.write_line(text.getvalue())
    _bench(out, os.environ[ENV_VAR])


def apply_roles(superuser_url: str) -> None:
    """Create the five roles and give the database to board_owner. Safe to repeat."""
    with psycopg.connect(superuser_url, autocommit=True) as conn:
        conn.execute(ROLES_SQL.read_bytes())


@pytest.fixture(scope="session")
def _test_database_url() -> str:  # pyright: ignore[reportUnusedFunction]
    url = os.environ.get(ENV_VAR, "")
    if not url:
        pytest.fail(
            f"{ENV_VAR} is not set. These tests need a real Postgres: run `just test`, "
            "or start one and export its URL.",
            pytrace=False,
        )
    try:
        psycopg.connect(url, connect_timeout=5).close()
    except psycopg.OperationalError as exc:
        pytest.fail(f"cannot reach the Postgres at {ENV_VAR}: {exc}", pytrace=False)
    apply_roles(url)
    return url


@pytest.fixture
def database_url(_test_database_url: str) -> str:
    """The superuser's URL, with the public schema as a new database has it."""
    with psycopg.connect(_test_database_url, autocommit=True) as conn:
        conn.execute("DROP SCHEMA public CASCADE")
        conn.execute("CREATE SCHEMA public AUTHORIZATION pg_database_owner")
        conn.execute("GRANT USAGE ON SCHEMA public TO PUBLIC")
    return _test_database_url


@pytest.fixture
def conn(database_url: str) -> Iterator[psycopg.Connection]:
    """An autocommit superuser connection to the emptied test database."""
    with psycopg.connect(database_url, autocommit=True) as connection:
        yield connection


@pytest.fixture
def owner_url(database_url: str) -> str:
    """The URL the migrations run with: board_owner, which owns the tables."""
    return make_conninfo(database_url, user="board_owner", password="board_owner")


@pytest.fixture
def app_url(database_url: str) -> str:
    """The URL the store connects with: board_app, which holds no rights of its own."""
    return make_conninfo(database_url, user="board_app", password="board_app")


@pytest.fixture
def migrated(owner_url: str) -> None:
    """The shipped migrations, applied as board_owner."""
    apply_migrations(owner_url, DEFAULT_MIGRATIONS_DIR)


@pytest.fixture
async def pool(migrated: None, app_url: str) -> AsyncIterator[Pool]:
    """A pool of one connection, so two calls in a row share it."""
    async with make_pool(app_url, min_size=1, max_size=1) as opened:
        yield opened


@pytest.fixture
def store(pool: Pool) -> Store:
    return Store(pool, operator="human:operator")
