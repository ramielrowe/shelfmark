"""Run the tests' app databases on Postgres instead of SQLite.

Set ``SHELFMARK_TEST_POSTGRES`` to a server where the user may create databases:

    SHELFMARK_TEST_POSTGRES="postgresql://postgres:secret@localhost:5432/postgres" make python-test

Each test worker makes a database of its own there, replacing the one from its last run. Tests
still open a database by file path, and every path gets its own schema in that database, so
nothing is shared between tests that would not be shared in SQLite.
"""

from __future__ import annotations

import os
import threading
from contextlib import contextmanager
from functools import cache
from urllib.parse import quote, urlencode

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict

from shelfmark.core import database
from shelfmark.core.database import TransactionalDatabase
from shelfmark.core.postgres import PostgresDatabase

SERVER = os.environ.get("SHELFMARK_TEST_POSTGRES", "")
# For the tests that need both databases at once.
RealSqliteDatabase = database.SqliteDatabase


def fresh_database_url(purpose: str) -> str:
    """Make an empty database for one test, and return its URL."""
    name = f"shelfmark_test_{os.environ.get('PYTEST_XDIST_WORKER', 'main')}_{purpose}"
    with psycopg.connect(SERVER, autocommit=True) as conn:
        conn.execute(
            sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name))
        )
        conn.execute(
            sql.SQL("CREATE DATABASE {} TEMPLATE template0 ENCODING 'UTF8'").format(
                sql.Identifier(name)
            )
        )
    return database_url(dbname=name)


@cache
def _worker_database() -> PostgresDatabase:
    return PostgresDatabase(fresh_database_url("shared"))


def database_url(**changes: str) -> str:
    """Return the URL of the test server, with some of its settings changed."""
    settings = {**conninfo_to_dict(SERVER), **changes}
    return f"postgresql:///?{urlencode(settings, quote_via=quote)}"


class _SchemaDatabase(PostgresDatabase):
    """One schema of the worker's database, over the connections they all share."""

    def __init__(self, schema: str) -> None:
        self._whole = _worker_database()
        self._schema = sql.Identifier(schema)
        self._ready = True
        TransactionalDatabase.__init__(self)
        with self._whole._connection() as conn:
            conn.read_only = False
            conn.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(self._schema))

    @contextmanager
    def _connection(self):
        with self._whole._connection() as conn:
            conn.execute(sql.SQL("SET search_path = {}").format(self._schema))
            conn.commit()
            yield conn


_schemas: dict[str, str] = {}
_schemas_lock = threading.Lock()


def _open(path: str) -> PostgresDatabase:
    with _schemas_lock:
        return _SchemaDatabase(_schemas.setdefault(path, f"path_{len(_schemas)}"))


def use_postgres() -> None:
    """Make every path that is opened as an app database a Postgres one."""
    database.SqliteDatabase = _open
