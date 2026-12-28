"""Read and change rows of the app database straight from a test.

For states the app's own classes cannot produce, such as a download that ended last week. Tests
use these instead of opening the database file, so that they say nothing about which database
is behind ``UserDB`` and can run on any that Shelfmark supports. A test of SQLite itself opens
the file and is marked ``sqlite_only``.
"""

from __future__ import annotations

from typing import Any

from shelfmark.core.database import open_database


def execute(db_path: str, sql: str, params: tuple[Any, ...] = ()) -> None:
    """Run one statement and commit it."""
    with open_database(db_path).write() as conn:
        conn.execute(sql, params)


def fetch_all(db_path: str, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    """Every row a query returns, as dicts."""
    with open_database(db_path).read() as conn:
        return [dict(row) for row in conn.execute(sql, params).fetchall()]
