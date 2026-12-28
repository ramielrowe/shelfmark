"""How the app reaches its own database: users, requests, download history, activity state.

Storage classes such as ``UserDB`` are written against ``Database`` and never open a connection
themselves. ``read()`` is for queries. ``write()`` is one transaction that is saved when the
block ends and undone if it raises, and only one runs at a time, so a check made inside the
block still holds when the block writes. It should do nothing slow, because every other writer
waits for it.

A ``write()`` may not be entered inside another one: it would wait for itself. Pass the
connection on instead.

Not for databases Shelfmark only reads from, such as a Calibre library.
"""

from __future__ import annotations

import os
import sqlite3
import threading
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


class SqliteDatabase:
    """The app's data in a SQLite file."""

    dialect = "sqlite"

    def __init__(self, path: str) -> None:
        """Use the file at ``path``, which is created when it is first opened."""
        self.path = path
        # Threads that share this object queue here rather than in SQLite, whose own wait polls
        # with a growing delay and holds up every greenlet of the process.
        self._write_lock = threading.Lock()

    def _connect(self) -> sqlite3.Connection:
        # isolation_level=None: transactions begin where write() says, not at the first change.
        conn = sqlite3.connect(self.path, timeout=BUSY_TIMEOUT_SECONDS, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    @contextmanager
    def read(self) -> Iterator[Connection]:
        """Open a connection for queries. It cannot write."""
        with _sqlite_errors(), closing(self._connect()) as conn:
            conn.execute("PRAGMA query_only = ON")
            yield conn

    @contextmanager
    def write(self) -> Iterator[Connection]:
        """Open a transaction: saved when the block ends, undone if it raises."""
        with _sqlite_errors(), self._write_lock, closing(self._connect()) as conn:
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
        with _sqlite_errors(), self._write_lock, closing(self._connect()) as conn:
            conn.execute("PRAGMA journal_mode=WAL")


def open_database(source: Database | str) -> Database:
    """Return ``source`` itself, or the database kept at that path."""
    return SqliteDatabase(source) if isinstance(source, str) else source


_app_databases: dict[str, Database] = {}
_app_databases_lock = threading.Lock()


def app_database() -> Database:
    """Return the database this install keeps its data in: ``users.db`` in the config folder.

    Every caller gets the same object, so all of them share its write lock.
    """
    path = str(Path(os.environ.get("CONFIG_DIR", "/config")) / "users.db")
    with _app_databases_lock:
        if path not in _app_databases:
            _app_databases[path] = open_database(path)
        return _app_databases[path]


def run_script(conn: Connection, script: str) -> None:
    """Run several statements, each ending in ``;`` at the end of a line."""
    for statement in script.split(";\n"):
        if statement.strip():
            conn.execute(statement)
