"""The app's data in Postgres: the same contract as ``SqliteDatabase``, for the same SQL.

Storage code is written once. What differs between the two databases is kept here: the marks
that stand for values, the shape of a row, the names of errors, and how writers take turns.
The tables differ in one way, their column types, which ``migrations`` handles.
"""

from __future__ import annotations

import time
from contextlib import contextmanager
from functools import lru_cache
from typing import TYPE_CHECKING, Any, ClassVar

import psycopg
from psycopg.conninfo import conninfo_to_dict
from psycopg_pool import ConnectionPool

from shelfmark.core.database import (
    BUSY_TIMEOUT_SECONDS,
    ConstraintError,
    DatabaseError,
    DatabaseUnavailableError,
    TransactionalDatabase,
)
from shelfmark.core.logger import setup_logger

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Sequence
    from contextlib import AbstractContextManager

    from shelfmark.core.database import Connection, Cursor

logger = setup_logger(__name__)

# One write at a time, and enough for the pages and pollers that read meanwhile.
_MAX_CONNECTIONS = 10
# Marks the advisory lock of a Shelfmark writer apart from those of other programs that use
# the same database. Any number will do, but it must stay the same.
_WRITE_LOCK = 0x5348_4C46
# How long a request waits for a connection. Short, because while Postgres is down every request
# that needs it waits this long before it fails.
_CONNECTION_TIMEOUT_SECONDS = 10
# How long the app waits for Postgres when it starts, for when both start together. Well under
# gunicorn's limit for a worker to start (300 s, in entrypoint.sh).
_STARTUP_TIMEOUT_SECONDS = 60
_STARTUP_RETRY_SECONDS = 2
# How long the pool goes on trying by itself, waiting longer each time. After this the next
# request makes it try at once, so the app recovers as soon as Postgres does.
_RECONNECT_SECONDS = 5
_CONNECTION_DEFAULTS = {
    "application_name": "shelfmark",
    # Without these a server that vanished, such as a pod whose node died, is noticed only
    # after many minutes.
    "connect_timeout": "5",
    "tcp_user_timeout": "30000",
    "keepalives_idle": "30",
}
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


def _connection_settings(url: str) -> dict[str, Any]:
    """Split a database URL into settings, or raise ``ValueError`` without repeating its password."""
    try:
        settings = conninfo_to_dict(url)
    except psycopg.Error:
        settings = {}
    # A password with "@" or "/" in it splits in the wrong place, and the error that follows
    # would show the rest of it as the host.
    parts = f"{settings.get('host', '')}{settings.get('dbname', '')}"
    # One for each host, and empty for those that name none.
    ports = str(settings.get("port", "")).replace(",", "")
    if (
        not url.startswith(("postgres://", "postgresql://"))
        or not settings
        or "@" in parts
        or not (ports.isdigit() or not ports)
    ):
        msg = (
            "DATABASE_URL is not a valid Postgres URL. It must look like "
            "postgresql://user:password@host:5432/database, with any special characters in the "
            "password percent-encoded, such as %40 for @ and %2F for /"
        )
        raise ValueError(msg) from None
    return {**_CONNECTION_DEFAULTS, **settings}


class PostgresDatabase(TransactionalDatabase):
    """The app's data in a Postgres database, in the first schema of its search path."""

    dialect = "postgres"

    def __init__(self, url: str) -> None:
        """Use the database at ``url``. Nothing connects to it yet."""
        super().__init__()
        self._settings = _connection_settings(url)
        self._ready = False
        self._give_up_at: float | None = None
        self._pool = ConnectionPool(
            min_size=1,
            max_size=_MAX_CONNECTIONS,
            timeout=_CONNECTION_TIMEOUT_SECONDS,
            reconnect_timeout=_RECONNECT_SECONDS,
            open=False,
            configure=_configure,
            # Tried before each use, so that a restart of Postgres does not fail the first
            # requests after it.
            check=ConnectionPool.check_connection,
            name="shelfmark",
            # No prepared statements: a pooler such as PgBouncer between the app and Postgres may
            # give each transaction a different connection.
            kwargs={**self._settings, "row_factory": _row_factory, "prepare_threshold": None},
        )

    def _wait_until_ready(self) -> None:
        # Counted from the first call: more than one thing at start-up needs the database.
        if self._give_up_at is None:
            self._give_up_at = time.monotonic() + _STARTUP_TIMEOUT_SECONDS
        while True:
            try:
                # Not through the pool, whose own error does not say what went wrong.
                psycopg.connect(**self._settings).close()
            except psycopg.OperationalError as exc:
                if time.monotonic() >= self._give_up_at:
                    msg = f"Could not connect to Postgres (DATABASE_URL): {exc}"
                    raise DatabaseUnavailableError(msg) from None
                logger.warning("Waiting for Postgres: %s", exc)
                time.sleep(_STARTUP_RETRY_SECONDS)
            else:
                return

    @contextmanager
    def _connection(self) -> Iterator[psycopg.Connection[_Row]]:
        """Lend a connection: committed when the block ends, rolled back if it raises."""
        self._pool.open()
        with self._pool.connection() as conn:
            yield conn

    def _errors(self) -> AbstractContextManager[None]:
        return _postgres_errors()

    @contextmanager
    def _open_read(self) -> Iterator[Connection]:
        with self._connection() as conn:
            conn.read_only = True
            yield _Connection(conn)

    @contextmanager
    def _open_write(self) -> Iterator[Connection]:
        with self._connection() as conn:
            conn.read_only = False
            conn.execute("SELECT set_config('lock_timeout', %s, true)", (_LOCK_TIMEOUT,))
            # Held until the transaction ends. Without it another process, such as an old pod
            # that is still shutting down, could change what the block has checked.
            conn.execute(
                "SELECT pg_advisory_xact_lock(%s, hashtext(current_schema()))", (_WRITE_LOCK,)
            )
            yield _Connection(conn)

    def prepare(self) -> None:
        """Wait for Postgres to accept connections, the first time. It has to hold UTF-8."""
        if not self._ready:
            self._wait_until_ready()
            self._refuse_other_encodings()
            self._ready = True

    def _refuse_other_encodings(self) -> None:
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
