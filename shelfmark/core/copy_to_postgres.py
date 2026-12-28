"""Copy the data of a SQLite install into an empty Postgres database, once.

    python -m shelfmark.core.copy_to_postgres

Run it with Shelfmark stopped, the same ``CONFIG_DIR`` and the new ``DATABASE_URL``. It copies
everything or nothing, checks what arrived, and never changes the SQLite files. It works on a
copy of them, which also lets it bring the tables of an older release up to date first.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import sys
import tempfile
from contextlib import closing
from pathlib import Path
from typing import TYPE_CHECKING, Any

from shelfmark.core.database import (
    DatabaseError,
    SqliteDatabase,
    postgres_url,
    run_script,
)
from shelfmark.core.migrations import TORRENT_LEDGER_SQL, migrate

if TYPE_CHECKING:
    from shelfmark.core.database import Connection, Database

# In an order that puts every row after the rows it refers to.
USER_TABLES = (
    "users",
    "user_settings",
    "download_requests",
    "rejected_request_hidden",
    "download_history",
    "activity_view_state",
)
LEDGER_TABLE = "torrent_ledger"


class CopyError(Exception):
    """The copy was refused or failed. Postgres was left as it was."""


def copy_to_postgres(config_dir: Path, target: Database) -> dict[str, int]:
    """Copy the SQLite data in ``config_dir`` to ``target``; return the rows in each table."""
    users_file = config_dir / "users.db"
    if not users_file.is_file():
        msg = f"There is no SQLite data to copy: {users_file} does not exist."
        raise CopyError(msg)

    with tempfile.TemporaryDirectory(prefix="shelfmark-copy-") as folder:
        users_copy = _copy_file(users_file, Path(folder))
        migrate(SqliteDatabase(str(users_copy)))
        ledger_copy = Path(folder) / "torrent_ledger.db"
        if (config_dir / ledger_copy.name).is_file():
            _copy_file(config_dir / ledger_copy.name, Path(folder))
        with SqliteDatabase(str(ledger_copy)).write() as conn:
            run_script(conn, TORRENT_LEDGER_SQL)

        with closing(_open(users_copy)) as users, closing(_open(ledger_copy)) as ledger:
            _repair_references(users)
            target.prepare()
            migrate(target)
            sources = [(table, users) for table in USER_TABLES] + [(LEDGER_TABLE, ledger)]
            with target.write() as conn:
                _require_empty(conn)
                counts = {table: _copy_table(source, conn, table) for table, source in sources}
                _continue_numbering(users, conn)
            return counts


def _copy_file(source: Path, folder: Path) -> Path:
    """Copy a SQLite file and its journal, which can hold changes not yet in the file itself."""
    files = [source, *(source.with_name(source.name + end) for end in ("-wal", "-journal"))]

    def state() -> list[tuple[int, int] | None]:
        return [(s.st_size, s.st_mtime_ns) if (s := _stat(file)) else None for file in files]

    before = state()
    for file, found in zip(files, before, strict=True):
        if found:
            shutil.copyfile(file, folder / file.name)
    if state() != before:
        msg = f"{source} changed while it was being copied. Stop Shelfmark first, then try again."
        raise CopyError(msg)
    return folder / source.name


def _stat(file: Path) -> os.stat_result | None:
    try:
        return file.stat()
    except FileNotFoundError:
        return None


def _open(file: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(file)
    conn.text_factory = lambda raw: raw.decode("utf-8", "replace")
    return conn


def _repair_references(conn: sqlite3.Connection) -> None:
    """Do for rows whose user or request is gone what deleting that user or request does now.

    SQLite only enforces references when asked to, which old releases and other tools did not do.
    Postgres always does.
    """
    while broken := conn.execute("PRAGMA foreign_key_check").fetchall():
        for table, rowid, _parent, reference in broken:
            [(column, on_delete)] = [
                (row[3], row[6])
                for row in conn.execute(f"PRAGMA foreign_key_list({table})")
                if row[0] == reference
            ]
            if on_delete == "CASCADE":
                conn.execute(f"DELETE FROM {table} WHERE rowid = ?", (rowid,))  # noqa: S608
            else:
                conn.execute(
                    f"UPDATE {table} SET {column} = NULL WHERE rowid = ?",  # noqa: S608
                    (rowid,),
                )
        _say(f"Repaired {len(broken)} reference(s) to users or requests that no longer exist.")


def _require_empty(conn: Connection) -> None:
    for table in (*USER_TABLES, LEDGER_TABLE):
        if conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():  # noqa: S608
            msg = (
                f"The Postgres database already has data (in {table}). Nothing was copied. "
                "Use an empty database, or drop and create this one if its data is not needed."
            )
            raise CopyError(msg)


def _copy_table(source: sqlite3.Connection, target: Connection, table: str) -> int:
    types = {
        row["column_name"]: row["data_type"]
        for row in target.execute(
            "SELECT column_name, data_type FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = ?",
            (table,),
        ).fetchall()
    }
    columns = [row[1] for row in source.execute(f"PRAGMA table_info({table})")]
    if unknown := [column for column in columns if column not in types]:
        msg = f"The SQLite table {table} has columns Shelfmark does not know: {', '.join(unknown)}"
        raise CopyError(msg)

    names = ", ".join(columns)
    query = f"SELECT {names} FROM {table}"  # noqa: S608
    rows = [
        tuple(_convert(value, types[column]) for column, value in zip(columns, row, strict=True))
        for row in source.execute(query)
    ]
    marks = ", ".join("?" for _ in columns)
    if rows:
        target.executemany(
            f"INSERT INTO {table} ({names}) VALUES ({marks})",  # noqa: S608
            rows,
        )
    arrived = {tuple(row) for row in target.execute(query).fetchall()}
    if arrived != set(rows):
        msg = f"The rows of {table} did not arrive as they were sent. Nothing was copied."
        raise CopyError(msg)
    return len(rows)


def _convert(value: Any, data_type: str) -> Any:
    """Return a value as the type of its column, which SQLite does not insist on."""
    if value is None:
        return None
    if data_type == "text":
        text = value.decode("utf-8", "replace") if isinstance(value, bytes) else str(value)
        # The one character that Postgres text cannot hold.
        return text.replace("\x00", "")
    return float(value) if data_type == "double precision" else int(value)


def _continue_numbering(source: sqlite3.Connection, target: Connection) -> None:
    """Go on from the last number SQLite gave out, so that a deleted row's is not used again."""
    for table, last in source.execute("SELECT name, seq FROM sqlite_sequence WHERE seq > 0"):
        target.execute("SELECT setval(pg_get_serial_sequence(?, 'id'), ?)", (table, last))


def _say(text: str) -> None:
    sys.stdout.write(f"{text}\n")


def main() -> int:
    """Copy this install's data and report what was copied."""
    if not postgres_url():
        _say("Set DATABASE_URL to the Postgres database to copy to.")
        return 2
    # Imported here so that the module can be imported without the driver, as the app can.
    from shelfmark.core.postgres import PostgresDatabase

    try:
        target = PostgresDatabase(postgres_url())
        with closing(target):
            counts = copy_to_postgres(Path(os.environ.get("CONFIG_DIR", "/config")), target)
    except (CopyError, DatabaseError, OSError, ValueError) as exc:
        _say(f"Error: {exc}")
        return 1
    for table, count in counts.items():
        _say(f"{table}: {count} row(s)")
    _say("Done. The SQLite files were not changed. Start Shelfmark with DATABASE_URL set.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
