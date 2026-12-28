"""The info hashes of the torrents this instance added, and which task added them.

The stale-torrent sweep may only remove a torrent Shelfmark itself put in the client: a category
says nothing about who else shares it. Every torrent an add returns a hash for is recorded here,
with the task that added it, and the sweep touches nothing that is not in the ledger. A torrent
added before the ledger existed is never in it, so it is never swept.

It is kept in ``torrent_ledger.db`` in the config folder, or with the rest of the app's data when
that is in Postgres.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

from shelfmark.config.env import CONFIG_DIR
from shelfmark.core.database import (
    DatabaseError,
    app_database,
    open_database,
    postgres_url,
    run_script,
)
from shelfmark.core.logger import setup_logger
from shelfmark.core.migrations import TORRENT_LEDGER_SQL

if TYPE_CHECKING:
    from pathlib import Path

    from shelfmark.core.database import Database

logger = setup_logger(__name__)

_ledgers: dict[str, Database] = {}
# Who owns a torrent whose row could not be updated. The row still names an earlier task, and
# the sweep would take a torrent that a running task is using for one nobody needs.
_unsaved_owners: dict[str, str] = {}


def _path() -> Path:
    return CONFIG_DIR / "torrent_ledger.db"


def _database() -> Database:
    if postgres_url():
        return app_database()
    path = _path()
    database = _ledgers.get(str(path))
    if database is None or not path.exists():
        database = open_database(str(path))
        with database.write() as conn:
            run_script(conn, TORRENT_LEDGER_SQL)
        _ledgers[str(path)] = database
    return database


def record(torrent_hash: str, task_id: str) -> None:
    """Note that ``task_id`` added the torrent. A ledger failure never fails the download."""
    if not torrent_hash:
        return
    try:
        with _database().write() as conn:
            conn.execute(
                "INSERT INTO torrent_ledger (hash, task_id, added_at) VALUES (?, ?, ?) "
                "ON CONFLICT(hash) DO UPDATE SET task_id = excluded.task_id",
                (torrent_hash.lower(), task_id, time.time()),
            )
    except DatabaseError as exc:
        _unsaved_owners[torrent_hash.lower()] = task_id
        logger.warning("Could not record torrent %s in the ledger: %s", torrent_hash, exc)
    else:
        _unsaved_owners.pop(torrent_hash.lower(), None)


def claim(torrent_hash: str, task_id: str) -> None:
    """A task joined a torrent that is already in the ledger: it owns it now.

    A torrent the ledger does not hold stays out of it, so joining something Shelfmark did
    not add never makes it sweepable.
    """
    if not torrent_hash:
        return
    try:
        with _database().write() as conn:
            conn.execute(
                "UPDATE torrent_ledger SET task_id = ? WHERE hash = ?",
                (task_id, torrent_hash.lower()),
            )
    except DatabaseError as exc:
        _unsaved_owners[torrent_hash.lower()] = task_id
        logger.warning("Could not update torrent %s in the ledger: %s", torrent_hash, exc)
    else:
        _unsaved_owners.pop(torrent_hash.lower(), None)


def entries() -> dict[str, str]:
    """Every recorded hash with the id of the task that last owned it."""
    try:
        with _database().read() as conn:
            return {
                str(row[0]): _unsaved_owners.get(str(row[0]), str(row[1]))
                for row in conn.execute("SELECT hash, task_id FROM torrent_ledger").fetchall()
            }
    except DatabaseError as exc:
        logger.warning("Could not read the torrent ledger: %s", exc)
        return {}


def forget(*torrent_hashes: str) -> None:
    """Drop rows, once their torrent has been removed or is gone from the client."""
    hashes = [(h.lower(),) for h in torrent_hashes if h]
    if not hashes:
        return
    try:
        with _database().write() as conn:
            conn.executemany("DELETE FROM torrent_ledger WHERE hash = ?", hashes)
    except DatabaseError as exc:
        logger.warning("Could not update the torrent ledger: %s", exc)
    else:
        for (known,) in hashes:
            _unsaved_owners.pop(known, None)
