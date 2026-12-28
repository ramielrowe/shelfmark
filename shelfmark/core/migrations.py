"""Create the tables of the app database, and change them when the app is updated.

``schema_version`` holds the number of every migration a database has had. Version 1 is all of
the tables below. To change them, leave version 1 as it is and add a ``Migration`` to
``MIGRATIONS``: it runs once on each database, in the same transaction that records it, so one
that fails leaves the database as it was.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, NamedTuple

from shelfmark.core.database import DatabaseError, run_script
from shelfmark.core.logger import setup_logger
from shelfmark.core.request_helpers import now_utc_iso

if TYPE_CHECKING:
    from collections.abc import Callable

    from shelfmark.core.database import Connection, Database

logger = setup_logger(__name__)


class Migration(NamedTuple):
    """One change to the tables of an existing database."""

    version: int
    description: str
    apply: Callable[[Connection], None]


# In order, numbered from 2 without gaps. Never edit or remove one that has been released.
#
# Before adding the first one:
# - Add or drop columns with ALTER TABLE. Do not drop or rebuild a table that others refer to:
#   on SQLite that deletes their rows too, because foreign keys cannot be turned off inside a
#   transaction.
# - From version 2 on, version 1 no longer fills in what an older Shelfmark leaves out, such as
#   the session_nonce of a user created while going back to one.
MIGRATIONS: tuple[Migration, ...] = ()

_CREATE_TABLES_SQL = """
CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    username      TEXT UNIQUE NOT NULL,
    email         TEXT,
    display_name  TEXT,
    password_hash TEXT,
    oidc_subject  TEXT UNIQUE,
    auth_source   TEXT NOT NULL DEFAULT 'builtin',
    role          TEXT NOT NULL DEFAULT 'user',
    created_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    session_nonce TEXT,
    avatar_url    TEXT
);

CREATE TABLE IF NOT EXISTS user_settings (
    user_id       INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    settings_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS download_requests (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id        INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    status         TEXT NOT NULL DEFAULT 'pending',
    delivery_state TEXT NOT NULL DEFAULT 'none',
    delivery_attempt_id TEXT,
    source_hint    TEXT,
    content_type   TEXT NOT NULL,
    request_level  TEXT NOT NULL,
    policy_mode    TEXT NOT NULL,
    book_data      TEXT NOT NULL,
    release_data   TEXT,
    note           TEXT,
    admin_note     TEXT,
    reviewed_by    INTEGER REFERENCES users(id),
    created_at     TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    reviewed_at    TIMESTAMP,
    delivery_updated_at TIMESTAMP,
    last_failure_reason TEXT
);

CREATE INDEX IF NOT EXISTS idx_download_requests_user_status_created_at
ON download_requests (user_id, status, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_download_requests_status_created_at
ON download_requests (status, created_at DESC);

CREATE TABLE IF NOT EXISTS download_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT UNIQUE NOT NULL,
    user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    username TEXT,
    request_id INTEGER,
    source TEXT NOT NULL,
    source_display_name TEXT,
    title TEXT NOT NULL,
    author TEXT,
    format TEXT,
    size TEXT,
    preview TEXT,
    content_type TEXT,
    origin TEXT NOT NULL DEFAULT 'direct',
    final_status TEXT NOT NULL,
    status_message TEXT,
    download_path TEXT,
    download_identity TEXT,
    retry_payload TEXT,
    queued_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    terminal_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    downloads INTEGER
);

CREATE INDEX IF NOT EXISTS idx_download_history_user_status
ON download_history (user_id, final_status, terminal_at DESC);

CREATE INDEX IF NOT EXISTS idx_download_history_recent
ON download_history (user_id, terminal_at DESC, id DESC);

CREATE TABLE IF NOT EXISTS activity_view_state (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    viewer_scope TEXT NOT NULL,
    item_type TEXT NOT NULL,
    item_key TEXT NOT NULL,
    dismissed_at TIMESTAMP,
    cleared_at TIMESTAMP,
    UNIQUE(viewer_scope, item_type, item_key)
);

CREATE INDEX IF NOT EXISTS idx_activity_view_state_history
ON activity_view_state (viewer_scope, dismissed_at DESC, id DESC)
WHERE dismissed_at IS NOT NULL AND cleared_at IS NULL;

CREATE INDEX IF NOT EXISTS idx_activity_view_state_hidden
ON activity_view_state (viewer_scope, item_type, item_key)
WHERE dismissed_at IS NOT NULL;

-- Fork: rejected requests an admin hid from the Rejected view. Separate from
-- activity_view_state, which is the activity list's own clear/dismiss state.
CREATE TABLE IF NOT EXISTS rejected_request_hidden (
    request_id INTEGER PRIMARY KEY REFERENCES download_requests(id) ON DELETE CASCADE,
    hidden_at TEXT NOT NULL
);
"""

# On SQLite this is a file of its own, torrent_ledger.db, and on Postgres a table like any other.
TORRENT_LEDGER_SQL = """
CREATE TABLE IF NOT EXISTS torrent_ledger (
    hash TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    added_at DOUBLE PRECISION NOT NULL
);
"""


def migrate(database: Database) -> None:
    """Bring ``database`` to the tables this version of the app uses."""
    started: list[Migration] = []
    try:
        _migrate(database, started)
    except DatabaseError as exc:
        if not started:
            raise
        # Never DatabaseUnavailableError, for which start-up goes on without user accounts.
        msg = f"Updating the database to version {started[-1].version} failed: {exc}"
        raise DatabaseError(msg) from exc


def _migrate(database: Database, started: list[Migration]) -> None:
    latest = MIGRATIONS[-1].version if MIGRATIONS else 1
    with database.write() as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_version "
            "(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
        )
        row = conn.execute("SELECT MAX(version) AS version FROM schema_version").fetchone()
        current = int(row["version"] or 0)
        if current > latest:
            msg = (
                f"The database is at version {current} but this version of Shelfmark only knows "
                f"up to {latest}. Update Shelfmark, or restore a backup made before the update."
            )
            raise DatabaseError(msg)
        if current <= 1:
            # Repeated on every start until there is a version 2. It fills in what an older
            # Shelfmark leaves out, so going back to one for a while and returning stays safe.
            if database.dialect == "postgres":
                run_script(conn, _for_postgres(_CREATE_TABLES_SQL + TORRENT_LEDGER_SQL))
            else:
                _create_or_upgrade_tables(conn)
        if current < 1:
            _record(conn, 1)
        for migration in MIGRATIONS:
            if migration.version > current:
                started.append(migration)
                logger.info(
                    "Updating the database to version %d: %s",
                    migration.version,
                    migration.description,
                )
                migration.apply(conn)
                _record(conn, migration.version)


def _record(conn: Connection, version: int) -> None:
    conn.execute(
        "INSERT INTO schema_version (version, applied_at) VALUES (?, ?)", (version, now_utc_iso())
    )


def _for_postgres(script: str) -> str:
    """Return the version 1 tables with Postgres column types.

    Timestamps stay text, in the format SQLite gives them, because the app sorts, compares and
    parses them as text. ``COLLATE "C"`` sorts text by its bytes, as SQLite does.
    """
    for pattern, replacement in (
        (
            r"INTEGER PRIMARY KEY AUTOINCREMENT",
            "BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY",
        ),
        (r"\bINTEGER\b", "BIGINT"),
        (r"\bTIMESTAMP\b", 'TEXT COLLATE "C"'),
        (r"\bCURRENT_TIMESTAMP\b", "to_char(now() AT TIME ZONE 'utc', 'YYYY-MM-DD HH24:MI:SS')"),
    ):
        script = re.sub(pattern, replacement, script)
    return script


def _create_or_upgrade_tables(conn: Connection) -> None:
    """Version 1: create what is missing, whatever release the file was made by."""
    run_script(conn, _CREATE_TABLES_SQL)
    _migrate_auth_source_column(conn)
    _migrate_session_nonce_column(conn)
    _migrate_avatar_url_column(conn)
    _migrate_request_delivery_columns(conn)
    _migrate_download_history_queued_at(conn)
    _migrate_download_history_retry_payload(conn)
    _migrate_download_history_downloads(conn)
    _migrate_download_history_download_identity(conn)


def _migrate_auth_source_column(conn: Connection) -> None:
    """Ensure users.auth_source exists and backfill historical rows."""
    columns = conn.execute("PRAGMA table_info(users)").fetchall()
    column_names = {str(col["name"]) for col in columns}

    if "auth_source" not in column_names:
        conn.execute("ALTER TABLE users ADD COLUMN auth_source TEXT NOT NULL DEFAULT 'builtin'")

    # Backfill OIDC-origin users created before auth_source existed.
    conn.execute("UPDATE users SET auth_source = 'oidc' WHERE oidc_subject IS NOT NULL")
    # Defensive cleanup for any legacy null/blank values.
    conn.execute(
        "UPDATE users SET auth_source = 'builtin' WHERE auth_source IS NULL OR auth_source = ''"
    )


def _migrate_session_nonce_column(conn: Connection) -> None:
    """Ensure users.session_nonce exists and every user has one.

    Rows that had none get a fresh nonce, so session cookies issued before the
    column existed no longer match and their holders sign in again.
    """
    columns = conn.execute("PRAGMA table_info(users)").fetchall()
    column_names = {str(col["name"]) for col in columns}
    if "session_nonce" not in column_names:
        conn.execute("ALTER TABLE users ADD COLUMN session_nonce TEXT")
    conn.execute(
        "UPDATE users SET session_nonce = lower(hex(randomblob(16))) "
        "WHERE session_nonce IS NULL OR session_nonce = ''"
    )


def _migrate_avatar_url_column(conn: Connection) -> None:
    """Ensure users.avatar_url exists. Rows stay NULL until the user next signs in."""
    columns = conn.execute("PRAGMA table_info(users)").fetchall()
    if "avatar_url" not in {str(col["name"]) for col in columns}:
        conn.execute("ALTER TABLE users ADD COLUMN avatar_url TEXT")


def _migrate_request_delivery_columns(conn: Connection) -> None:
    """Ensure request delivery-state columns exist and backfill historical rows."""
    columns = conn.execute("PRAGMA table_info(download_requests)").fetchall()
    column_names = {str(col["name"]) for col in columns}

    if "delivery_state" not in column_names:
        conn.execute(
            "ALTER TABLE download_requests ADD COLUMN delivery_state TEXT NOT NULL DEFAULT 'none'"
        )
    if "delivery_updated_at" not in column_names:
        conn.execute("ALTER TABLE download_requests ADD COLUMN delivery_updated_at TIMESTAMP")
    if "delivery_attempt_id" not in column_names:
        conn.execute("ALTER TABLE download_requests ADD COLUMN delivery_attempt_id TEXT")
    if "last_failure_reason" not in column_names:
        conn.execute("ALTER TABLE download_requests ADD COLUMN last_failure_reason TEXT")

    conn.execute(
        """
        UPDATE download_requests
        SET delivery_state = 'none'
        WHERE delivery_state IS NULL OR TRIM(delivery_state) = '' OR delivery_state IN ('unknown', 'available', 'done')
        """
    )
    conn.execute(
        """
        UPDATE download_requests
        SET delivery_updated_at = COALESCE(delivery_updated_at, reviewed_at, created_at)
        WHERE delivery_state != 'none' AND delivery_updated_at IS NULL
        """
    )


def _migrate_download_history_queued_at(conn: Connection) -> None:
    """Ensure download_history.queued_at exists for queue-time recording."""
    columns = conn.execute("PRAGMA table_info(download_history)").fetchall()
    column_names = {str(col["name"]) for col in columns}
    if "queued_at" not in column_names:
        conn.execute("ALTER TABLE download_history ADD COLUMN queued_at TIMESTAMP")
        conn.execute(
            "UPDATE download_history SET queued_at = CURRENT_TIMESTAMP WHERE queued_at IS NULL"
        )


def _migrate_download_history_retry_payload(conn: Connection) -> None:
    """Ensure download_history.retry_payload exists for restart-safe retries."""
    columns = conn.execute("PRAGMA table_info(download_history)").fetchall()
    column_names = {str(col["name"]) for col in columns}
    if "retry_payload" not in column_names:
        conn.execute("ALTER TABLE download_history ADD COLUMN retry_payload TEXT")


def _migrate_download_history_downloads(conn: Connection) -> None:
    """Ensure download_history.downloads exists for download count persistence."""
    columns = conn.execute("PRAGMA table_info(download_history)").fetchall()
    column_names = {str(col["name"]) for col in columns}
    if "downloads" not in column_names:
        conn.execute("ALTER TABLE download_history ADD COLUMN downloads INTEGER")


def _migrate_download_history_download_identity(conn: Connection) -> None:
    """Ensure download_history.download_identity exists for checking local downloads."""
    columns = conn.execute("PRAGMA table_info(download_history)").fetchall()
    column_names = {str(col["name"]) for col in columns}
    if "download_identity" not in column_names:
        conn.execute("ALTER TABLE download_history ADD COLUMN download_identity TEXT")
