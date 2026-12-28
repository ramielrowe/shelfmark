"""The app's data in Postgres: the same contract as ``SqliteDatabase``, for the same SQL.

Storage code is written once. What differs between the two databases is kept here: the marks
that stand for values, the shape of a row, the names of errors, and how writers take turns.
The tables differ in one way, their column types, which ``migrations`` handles.
"""

from __future__ import annotations

import threading
from contextlib import contextmanager
from functools import lru_cache
from typing import TYPE_CHECKING, Any, ClassVar

import psycopg
from psycopg_pool import ConnectionPool

from shelfmark.core.database import (
    BUSY_TIMEOUT_SECONDS,
    ConstraintError,
    DatabaseError,
    DatabaseUnavailableError,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Sequence

    from shelfmark.core.database import Connection, Cursor

# One write at a time, and enough for the pages and pollers that read meanwhile.
_MAX_CONNECTIONS = 10
# Marks the advisory lock of a Shelfmark writer apart from those of other programs that use
# the same database. Any number will do, but it must stay the same.
_WRITE_LOCK = 0x5348_4C46
_LOCK_TIMEOUT = f"{BUSY_TIMEOUT_SECONDS}s"


class _Row(tuple[Any, ...]):
    """A row that reads like ``sqlite3.Row``: by name, by position, and as ``dict(row)``."""

    __slots__ = ()
    names: ClassVar[tuple[str, ...]] = ()

    def keys(self) -> tuple[str, ...]:
        return self.names

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, str):
            if key not in self.names:
                msg = f"No column is named {key!r}"
                raise IndexError(msg)
            key = self.names.index(key)
        return super().__getitem__(key)


@lru_cache(maxsize=256)
def _row_type(names: tuple[str, ...]) -> type[_Row]:
    return type("Row", (_Row,), {"__slots__": (), "names": names})


def _row_factory(cursor: psycopg.Cursor[Any]) -> Callable[[Sequence[Any]], _Row]:
    return _row_type(tuple(column.name for column in cursor.description or ()))


@lru_cache(maxsize=512)
def _with_postgres_marks(sql: str) -> str:
    return sql.replace("%", "%%").replace("?", "%s")


def _values(parameters: Sequence[Any]) -> list[Any]:
    """Leave out NUL characters, which Postgres text cannot hold.

    SQLite stores them. A title from a broken feed should not make its download unrecordable.
    """
    return [value.replace("\0", "") if isinstance(value, str) else value for value in parameters]


def _configure(conn: psycopg.Connection[_Row]) -> None:
    # Whatever the server's default is. At a stricter level a writer would still see the rows
    # from before it waited for its turn.
    conn.isolation_level = psycopg.IsolationLevel.READ_COMMITTED


class _Connection:
    """Passes the app's SQL on to Postgres."""

    def __init__(self, conn: psycopg.Connection[_Row]) -> None:
        self._conn = conn

    def execute(self, sql: str, parameters: Sequence[Any] = (), /) -> Cursor:
        return self._conn.execute(_with_postgres_marks(sql).encode(), _values(parameters))

    def executemany(self, sql: str, parameters: Iterable[Sequence[Any]], /) -> Cursor:
        cursor = self._conn.cursor()
        cursor.executemany(_with_postgres_marks(sql).encode(), map(_values, parameters))
        return cursor


@contextmanager
def _postgres_errors() -> Iterator[None]:
    """Raise Postgres errors as the ones storage code knows."""
    try:
        yield
    except psycopg.IntegrityError as exc:
        raise ConstraintError(str(exc)) from exc
    except (psycopg.OperationalError, psycopg.InterfaceError) as exc:
        raise DatabaseUnavailableError(str(exc)) from exc
    except psycopg.Error as exc:
        raise DatabaseError(str(exc)) from exc


class PostgresDatabase:
    """The app's data in a Postgres database, in the first schema of its search path."""

    dialect = "postgres"

    def __init__(self, conninfo: str) -> None:
        """Use the database at ``conninfo``, a URL or a string of ``key=value`` settings."""
        self._pool = ConnectionPool(
            conninfo,
            min_size=1,
            max_size=_MAX_CONNECTIONS,
            timeout=BUSY_TIMEOUT_SECONDS,
            open=False,
            configure=_configure,
            # Tried before each use, so that a restart of Postgres does not fail the first
            # requests after it.
            check=ConnectionPool.check_connection,
            name="shelfmark",
            # No prepared statements: a pooler such as PgBouncer between the app and Postgres may
            # give each transaction a different connection.
            kwargs={"row_factory": _row_factory, "prepare_threshold": None},
        )
        # Threads queue here, so that waiting writers do not use up the connections.
        self._write_lock = threading.Lock()

    @contextmanager
    def _connection(self) -> Iterator[psycopg.Connection[_Row]]:
        """Lend a connection: committed when the block ends, rolled back if it raises."""
        self._pool.open()
        with self._pool.connection() as conn:
            yield conn

    @contextmanager
    def read(self) -> Iterator[Connection]:
        """Open a connection for queries. It cannot write."""
        with _postgres_errors(), self._connection() as conn:
            conn.read_only = True
            yield _Connection(conn)

    @contextmanager
    def write(self) -> Iterator[Connection]:
        """Open a transaction: saved when the block ends, undone if it raises."""
        with _postgres_errors(), self._write_lock, self._connection() as conn:
            conn.read_only = False
            conn.execute("SELECT set_config('lock_timeout', %s, true)", (_LOCK_TIMEOUT,))
            # Held until the transaction ends. Without it another process, such as an old pod
            # that is still shutting down, could change what the block has checked.
            conn.execute(
                "SELECT pg_advisory_xact_lock(%s, hashtext(current_schema()))", (_WRITE_LOCK,)
            )
            yield _Connection(conn)

    def prepare(self) -> None:
        """Refuse a database that cannot hold every character. It needs no other set-up."""
        with _postgres_errors(), self._connection() as conn:
            encoding = conn.info.parameter_status("server_encoding")
        if encoding != "UTF8":
            msg = (
                f"The Postgres database has the encoding {encoding}, but Shelfmark needs UTF8. "
                "Create it with: CREATE DATABASE ... ENCODING 'UTF8' TEMPLATE template0"
            )
            raise DatabaseError(msg)

    def close(self) -> None:
        """Close every connection. The database cannot be used afterwards."""
        self._pool.close()
