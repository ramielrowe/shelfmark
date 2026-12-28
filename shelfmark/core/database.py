"""How the app reaches its own database: users, requests, download history, activity state.

Storage classes such as ``UserDB`` are written against ``Database`` and never open a connection
themselves. ``read()`` is for queries. ``write()`` is one transaction that is saved when the
block ends and undone if it raises, and only one runs at a time, so a check made inside the
block still holds when the block writes. It should do nothing slow, because every other writer
waits for it.

Inside a ``write()``, further reads and writes of the same ``Database`` object by the same
thread join it. That is how several calls, such as a check and the change that depends on it,
become one step.

Not for databases Shelfmark only reads from, such as a Calibre library.
"""

from __future__ import annotations

import atexit
import os
import sqlite3
import threading
from abc import ABC, abstractmethod
from contextlib import closing, contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Sequence
    from contextlib import AbstractContextManager

# How long a connection waits for another writer before it raises. SQLite's own default is
# 5 s, which a start-up migration or a restart reconcile can outlast when a backup or a second
# process holds the file.
BUSY_TIMEOUT_SECONDS = 30


class DatabaseError(Exception):
    """The database refused a statement or could not be used. ``read`` and ``write`` raise it."""


class DatabaseUnavailableError(DatabaseError):
    """The database could not be opened, was busy for too long, or failed to answer.

    On SQLite also a missing table or column, which SQLite does not tell apart from these.
    """


class ConstraintError(DatabaseError):
    """A write broke a rule of the tables, such as a value that must be unique."""


class Row(Protocol):
    """One result row: its columns by name or position, and ``dict(row)``."""

    def keys(self) -> Iterable[str]:
        """Return the column names, in order."""
        ...

    def __getitem__(self, key: Any, /) -> Any:
        """Return a column by name or position."""
        ...


class Cursor(Protocol):
    """The outcome of one statement."""

    @property
    def rowcount(self) -> int:
        """How many rows the statement changed."""
        ...

    def fetchone(self) -> Any:
        """Return the next ``Row``, or None when there is none."""
        ...

    def fetchall(self) -> list[Any]:
        """Return every remaining ``Row``."""
        ...


class Connection(Protocol):
    """What storage code may do with a connection. Values are always passed as ``?``."""

    def execute(self, sql: str, parameters: Sequence[Any] = ..., /) -> Cursor:
        """Run one statement."""
        ...

    def executemany(self, sql: str, parameters: Iterable[Sequence[Any]], /) -> Cursor:
        """Run one statement once for each set of values."""
        ...


class Database(Protocol):
    """A database the app keeps its own data in."""

    @property
    def dialect(self) -> str:
        """Which database it is: ``sqlite`` or ``postgres``. Only table definitions may ask."""
        ...

    def read(self) -> AbstractContextManager[Connection]:
        """Open a connection for queries. It cannot write."""
        ...

    def write(self) -> AbstractContextManager[Connection]:
        """Open a transaction: saved when the block ends, undone if it raises."""
        ...

    def prepare(self) -> None:
        """Set the database up for use. Called once at start-up, before any tables exist."""
        ...


@contextmanager
def _sqlite_errors() -> Iterator[None]:
    """Raise SQLite's errors as this module's, so that callers need not know the database."""
    try:
        yield
    except sqlite3.IntegrityError as exc:
        raise ConstraintError(str(exc)) from exc
    except sqlite3.OperationalError as exc:
        raise DatabaseUnavailableError(str(exc)) from exc
    except sqlite3.Error as exc:
        raise DatabaseError(str(exc)) from exc


class TransactionalDatabase(ABC):
    """What both databases share: writers take turns, and nested calls join the outer one."""

    def __init__(self) -> None:
        """Start with nobody writing."""
        # Threads that share this object queue here first. SQLite's own wait polls with a
        # growing delay and holds up every greenlet of the process, and on Postgres every
        # waiting writer would hold a connection.
        self._write_lock = threading.Lock()
        self._current = threading.local()

    @abstractmethod
    def _errors(self) -> AbstractContextManager[None]:
        """Raise the driver's errors as this module's."""

    @abstractmethod
    def _open_read(self) -> AbstractContextManager[Connection]:
        """Lend a connection that cannot write."""

    @abstractmethod
    def _open_write(self) -> AbstractContextManager[Connection]:
        """Lend a connection in a transaction that no other process can write beside."""

    @contextmanager
    def _turn_to_write(self) -> Iterator[None]:
        # Bounded, so that writers do not pile up behind each other while the database is down.
        if not self._write_lock.acquire(timeout=BUSY_TIMEOUT_SECONDS):
            msg = f"Another write took longer than {BUSY_TIMEOUT_SECONDS} seconds"
            raise DatabaseUnavailableError(msg)
        try:
            yield
        finally:
            self._write_lock.release()

    @contextmanager
    def read(self) -> Iterator[Connection]:
        """Open a connection for queries. It cannot write, unless it joins a ``write()``."""
        outer: Connection | None = getattr(self._current, "conn", None)
        if outer is not None:
            with self._errors():
                yield outer
            return
        with self._errors(), self._open_read() as conn:
            yield conn

    @contextmanager
    def write(self) -> Iterator[Connection]:
        """Open a transaction: saved when the block ends, undone if it raises.

        Inside another ``write()`` only this block's changes are undone if it raises, and they
        are saved when the outer one ends.
        """
        outer: Connection | None = getattr(self._current, "conn", None)
        if outer is not None:
            with self._errors():
                outer.execute("SAVEPOINT nested_write")
                try:
                    yield outer
                except BaseException:
                    outer.execute("ROLLBACK TO SAVEPOINT nested_write")
                    raise
                finally:
                    outer.execute("RELEASE SAVEPOINT nested_write")
            return
        with self._errors(), self._turn_to_write(), self._open_write() as conn:
            self._current.conn = conn
            try:
                yield conn
            finally:
                self._current.conn = None


class SqliteDatabase(TransactionalDatabase):
    """The app's data in a SQLite file."""

    dialect = "sqlite"

    def __init__(self, path: str) -> None:
        """Use the file at ``path``, which is created when it is first opened."""
        super().__init__()
        self.path = path

    def _errors(self) -> AbstractContextManager[None]:
        return _sqlite_errors()

    def _connect(self) -> sqlite3.Connection:
        # isolation_level=None: transactions begin where write() says, not at the first change.
        conn = sqlite3.connect(self.path, timeout=BUSY_TIMEOUT_SECONDS, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    @contextmanager
    def _open_read(self) -> Iterator[Connection]:
        with closing(self._connect()) as conn:
            conn.execute("PRAGMA query_only = ON")
            yield conn

    @contextmanager
    def _open_write(self) -> Iterator[Connection]:
        with closing(self._connect()) as conn:
            # IMMEDIATE takes SQLite's write lock before the block reads anything, so that
            # another process cannot change what the block has checked.
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                conn.rollback()
                raise
            conn.commit()

    def prepare(self) -> None:
        """Switch the file to WAL, so that readers and the writer do not block each other."""
        with _sqlite_errors(), self._turn_to_write(), closing(self._connect()) as conn:
            conn.execute("PRAGMA journal_mode=WAL")


def open_database(source: Database | str) -> Database:
    """Return ``source`` itself, or the database kept at that path."""
    return SqliteDatabase(source) if isinstance(source, str) else source


_app_databases: dict[str, Database] = {}
_app_databases_lock = threading.Lock()


def postgres_url() -> str:
    """Return the ``DATABASE_URL`` of the Postgres database to use, or "" to use SQLite.

    With Postgres the database is required: the app does not start without it, and what needs
    it fails while it is down. On SQLite an unusable config folder only turns user accounts off.
    """
    return os.environ.get("DATABASE_URL", "").strip()


def app_database() -> Database:
    """Return the database this install keeps its data in.

    That is ``users.db`` in the config folder, unless ``DATABASE_URL`` names a Postgres
    database. Every caller gets the same object, so all of them share its write lock.
    """
    url = postgres_url()
    source = url or str(Path(os.environ.get("CONFIG_DIR", "/config")) / "users.db")
    with _app_databases_lock:
        if source not in _app_databases:
            if url:
                # Imported here: it imports this module, and SQLite installs do not need it.
                from shelfmark.core.postgres import PostgresDatabase

                database = _app_databases[source] = PostgresDatabase(url)
                atexit.register(database.close)
            else:
                _app_databases[source] = open_database(source)
        return _app_databases[source]


def run_script(conn: Connection, script: str) -> None:
    """Run several statements, each ending in ``;`` at the end of a line."""
    for statement in script.split(";\n"):
        if statement.strip():
            conn.execute(statement)
