"""Fixtures: a real Postgres, named by FACTORY_BOARD_TEST_DATABASE_URL.

There is no fake and no skip: a test that needs the database fails without one.
Locally `just test` starts a throwaway Postgres in podman; CI runs a postgres service.

The variable names a superuser on a server that holds nothing else. The fixtures use it to
create the board's roles (dev/roles.sql) and the databases of the tests: a template, with the
shipped migrations applied once, and for every test a database of its own, dropped after it.
The database is a copy of the template for a test that asks for `migrated`, itself or through
another fixture, and an empty one for any other. The code under test never connects as the
superuser: migrations run as board_owner and the store as board_app, the way they do in a
deployment.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from pathlib import Path

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from factory_board.config import DEFAULT_MIGRATIONS_DIR
from factory_board.migrate import apply_migrations
from factory_board.store import Pool, Store, make_pool

ENV_VAR = "FACTORY_BOARD_TEST_DATABASE_URL"
ROLES_SQL = Path(__file__).resolve().parent.parent / "dev" / "roles.sql"

# What Postgres itself makes an empty database from. Nothing can connect to it or change it.
EMPTY = "template0"


def apply_roles(superuser_url: str) -> None:
    """Create the five roles and give the database to board_owner. Safe to repeat."""
    with psycopg.connect(superuser_url, autocommit=True) as conn:
        conn.execute(ROLES_SQL.read_bytes())


def as_owner(superuser_url: str) -> str:
    return make_conninfo(superuser_url, user="board_owner", password="board_owner")


@dataclass(frozen=True)
class Databases:
    """Makes and drops the tests' databases, over one connection held for the session."""

    superuser: psycopg.Connection
    url: str
    prefix: str

    @property
    def template(self) -> str:
        """The name of the migrated database."""
        return f"{self.prefix}_template"

    def create(self, name: str, template: str) -> str:
        """A copy of the template, which board_owner owns as in the cluster. Returns the
        superuser's URL for it. One that an earlier session left behind is replaced."""
        self.drop(name)
        self.superuser.execute(
            sql.SQL("CREATE DATABASE {} TEMPLATE {} OWNER board_owner").format(
                sql.Identifier(name), sql.Identifier(template)
            )
        )
        return make_conninfo(self.url, dbname=name)

    def drop(self, name: str) -> None:
        """Drop it if it is there, with any connection a test left open."""
        self.superuser.execute(
            sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name))
        )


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


@pytest.fixture(scope="session")
def _databases(  # pyright: ignore[reportUnusedFunction]
    _test_database_url: str,
) -> Iterator[Databases]:
    """The session's databases, with the template migrated as board_owner."""
    with psycopg.connect(_test_database_url, autocommit=True) as superuser:
        databases = Databases(superuser, _test_database_url, superuser.info.dbname)
        template_url = databases.create(databases.template, EMPTY)
        apply_migrations(as_owner(template_url), DEFAULT_MIGRATIONS_DIR)
        yield databases
        databases.drop(databases.template)


@pytest.fixture
def database_url(request: pytest.FixtureRequest, _databases: Databases) -> Iterator[str]:
    """The superuser's URL for this test's own database: a copy of the migrated template when
    the test asks for `migrated`, and otherwise as a new database is."""
    template = _databases.template if "migrated" in request.fixturenames else EMPTY
    name = f"{_databases.prefix}_one"
    yield _databases.create(name, template)
    _databases.drop(name)


@pytest.fixture
def conn(database_url: str) -> Iterator[psycopg.Connection]:
    """An autocommit superuser connection to the test's database."""
    with psycopg.connect(database_url, autocommit=True) as connection:
        yield connection


@pytest.fixture
def owner_url(database_url: str) -> str:
    """The URL the migrations run with: board_owner, which owns the tables."""
    return as_owner(database_url)


@pytest.fixture
def app_url(database_url: str) -> str:
    """The URL the store connects with: board_app, which holds no rights of its own."""
    return make_conninfo(database_url, user="board_app", password="board_app")


@pytest.fixture
def migrated(database_url: str) -> None:
    """The shipped migrations are applied: `database_url` sees this name and copies the
    template. Ask for it as an argument, never with `request.getfixturevalue`."""


@pytest.fixture
async def pool(migrated: None, app_url: str) -> AsyncIterator[Pool]:
    """A pool of one connection, so two calls in a row share it."""
    async with make_pool(app_url, min_size=1, max_size=1) as opened:
        yield opened


@pytest.fixture
def store(pool: Pool) -> Store:
    return Store(pool, operator="human:operator")
