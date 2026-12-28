"""Tests for the SQLite file behind ``UserDB``: its schema and the upgrade of older files."""

import os
import sqlite3
import tempfile
from contextlib import closing

import pytest

pytestmark = pytest.mark.sqlite_only


@pytest.fixture
def db_path():
    """Create a temporary database path."""
    with tempfile.TemporaryDirectory() as tmpdir:
        yield os.path.join(tmpdir, "shelfmark.db")


@pytest.fixture
def user_db(db_path):
    """Create a UserDB instance with a temporary database."""
    from shelfmark.core.user_db import UserDB

    db = UserDB(db_path)
    db.initialize()
    return db


class TestUserDBInitialization:
    """Tests for database creation and schema setup."""

    def test_initialize_creates_database_file(self, db_path):
        from shelfmark.core.user_db import UserDB

        db = UserDB(db_path)
        db.initialize()
        assert os.path.exists(db_path)

    def test_initialize_creates_users_table(self, user_db, db_path):
        conn = sqlite3.connect(db_path)
        cursor = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='users'")
        assert cursor.fetchone() is not None
        conn.close()

    def test_initialize_creates_user_settings_table(self, user_db, db_path):
        conn = sqlite3.connect(db_path)
        cursor = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='user_settings'"
        )
        assert cursor.fetchone() is not None
        conn.close()

    def test_initialize_creates_download_requests_table(self, user_db, db_path):
        conn = sqlite3.connect(db_path)
        cursor = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='download_requests'"
        )
        assert cursor.fetchone() is not None
        conn.close()

    def test_initialize_creates_download_history_table(self, user_db, db_path):
        conn = sqlite3.connect(db_path)
        cursor = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='download_history'"
        )
        assert cursor.fetchone() is not None
        conn.close()

    def test_initialize_creates_activity_view_state_table(self, user_db, db_path):
        conn = sqlite3.connect(db_path)
        cursor = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='activity_view_state'"
        )
        assert cursor.fetchone() is not None
        conn.close()

    def test_initialize_does_not_create_legacy_activity_tables(self, user_db, db_path):
        conn = sqlite3.connect(db_path)
        activity_log = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='activity_log'"
        ).fetchone()
        dismissals = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='activity_dismissals'"
        ).fetchone()
        assert activity_log is None
        assert dismissals is None
        conn.close()

    def test_initialize_creates_download_requests_indexes(self, user_db, db_path):
        conn = sqlite3.connect(db_path)
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='download_requests'"
        ).fetchall()
        index_names = {row[0] for row in rows}
        assert "idx_download_requests_user_status_created_at" in index_names
        assert "idx_download_requests_status_created_at" in index_names
        conn.close()

    def test_initialize_does_not_create_legacy_activity_indexes(self, user_db, db_path):
        conn = sqlite3.connect(db_path)
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='activity_log'"
        ).fetchall()
        log_index_names = {row[0] for row in rows}
        assert "idx_activity_log_user_terminal" not in log_index_names
        assert "idx_activity_log_lookup" not in log_index_names

        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='activity_dismissals'"
        ).fetchall()
        dismissal_index_names = {row[0] for row in rows}
        assert "idx_activity_dismissals_user_dismissed_at" not in dismissal_index_names
        conn.close()

    def test_initialize_creates_download_history_indexes(self, user_db, db_path):
        conn = sqlite3.connect(db_path)
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='download_history'"
        ).fetchall()
        index_names = {row[0] for row in rows}
        assert "idx_download_history_user_status" in index_names
        assert "idx_download_history_recent" in index_names
        conn.close()

    def test_initialize_creates_activity_view_state_indexes(self, user_db, db_path):
        conn = sqlite3.connect(db_path)
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='activity_view_state'"
        ).fetchall()
        index_names = {row[0] for row in rows}
        assert "idx_activity_view_state_history" in index_names
        assert "idx_activity_view_state_hidden" in index_names
        conn.close()

    def test_initialize_enables_wal_mode(self, user_db, db_path):
        conn = sqlite3.connect(db_path)
        cursor = conn.execute("PRAGMA journal_mode")
        mode = cursor.fetchone()[0]
        assert mode == "wal"
        conn.close()

    def test_initialize_is_idempotent(self, db_path):
        from shelfmark.core.user_db import UserDB

        db = UserDB(db_path)
        db.initialize()
        db.initialize()  # Should not raise
        assert os.path.exists(db_path)

    def test_initialize_adds_avatar_url_and_keeps_existing_users(self, db_path):
        from shelfmark.core.user_db import UserDB

        db = UserDB(db_path)
        db.initialize()
        db.create_user(username="old", display_name="Old User")
        conn = sqlite3.connect(db_path)
        conn.execute("ALTER TABLE users DROP COLUMN avatar_url")
        conn.commit()
        conn.close()

        db = UserDB(db_path)
        db.initialize()
        db.initialize()

        user = db.get_user(username="old")
        assert user["display_name"] == "Old User"
        assert user["avatar_url"] is None

    def test_initialize_migrates_auth_source_column_and_backfills(self, db_path):
        """Existing DBs without auth_source should be migrated in place."""
        conn = sqlite3.connect(db_path)
        conn.executescript(
            """
            CREATE TABLE users (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                username      TEXT UNIQUE NOT NULL,
                email         TEXT,
                display_name  TEXT,
                password_hash TEXT,
                oidc_subject  TEXT UNIQUE,
                role          TEXT NOT NULL DEFAULT 'user',
                created_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE user_settings (
                user_id       INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
                settings_json TEXT NOT NULL DEFAULT '{}'
            );
            """
        )
        conn.execute(
            "INSERT INTO users (username, password_hash, oidc_subject, role) VALUES (?, ?, ?, ?)",
            ("local_admin", "hash", None, "admin"),
        )
        conn.execute(
            "INSERT INTO users (username, oidc_subject, role) VALUES (?, ?, ?)",
            ("oidc_user", "sub-123", "user"),
        )
        conn.commit()
        conn.close()

        from shelfmark.core.user_db import UserDB

        db = UserDB(db_path)
        db.initialize()

        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        columns = conn.execute("PRAGMA table_info(users)").fetchall()
        assert "auth_source" in {str(c["name"]) for c in columns}

        rows = conn.execute("SELECT username, auth_source FROM users ORDER BY username").fetchall()
        by_username = {r["username"]: r["auth_source"] for r in rows}
        assert by_username["local_admin"] == "builtin"
        assert by_username["oidc_user"] == "oidc"
        conn.close()

    def test_initialize_preserves_existing_users_and_user_settings_rows(self, db_path):
        conn = sqlite3.connect(db_path)
        conn.executescript(
            """
            CREATE TABLE users (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                username      TEXT UNIQUE NOT NULL,
                email         TEXT,
                display_name  TEXT,
                password_hash TEXT,
                oidc_subject  TEXT UNIQUE,
                role          TEXT NOT NULL DEFAULT 'user',
                created_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE user_settings (
                user_id       INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
                settings_json TEXT NOT NULL DEFAULT '{}'
            );
            """
        )
        conn.execute(
            "INSERT INTO users (id, username, email, role) VALUES (?, ?, ?, ?)",
            (1, "legacy-user", "legacy@example.com", "user"),
        )
        conn.execute(
            "INSERT INTO user_settings (user_id, settings_json) VALUES (?, ?)",
            (1, '{"DESTINATION":"/books/legacy"}'),
        )
        conn.commit()
        conn.close()

        from shelfmark.core.user_db import UserDB

        db = UserDB(db_path)
        db.initialize()
        db.initialize()

        conn = sqlite3.connect(db_path)
        user_row = conn.execute("SELECT username, email FROM users WHERE id = 1").fetchone()
        settings_row = conn.execute(
            "SELECT settings_json FROM user_settings WHERE user_id = 1"
        ).fetchone()
        assert user_row == ("legacy-user", "legacy@example.com")
        assert settings_row == ('{"DESTINATION":"/books/legacy"}',)
        conn.close()

    def test_initialize_does_not_add_policy_columns_to_users_table(self, user_db, db_path):
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        columns = conn.execute("PRAGMA table_info(users)").fetchall()
        column_names = {str(col["name"]) for col in columns}
        assert "REQUESTS_ENABLED" not in column_names
        assert "REQUEST_POLICY_DEFAULT_EBOOK" not in column_names
        assert "REQUEST_POLICY_DEFAULT_AUDIOBOOK" not in column_names
        assert "REQUEST_POLICY_RULES" not in column_names
        assert "MAX_PENDING_REQUESTS_PER_USER" not in column_names
        assert "REQUESTS_ALLOW_NOTES" not in column_names
        conn.close()

    def test_initialize_does_not_add_dismissed_at_to_download_requests(self, db_path):
        conn = sqlite3.connect(db_path)
        conn.executescript(
            """
            CREATE TABLE users (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                username      TEXT UNIQUE NOT NULL,
                email         TEXT,
                display_name  TEXT,
                password_hash TEXT,
                oidc_subject  TEXT UNIQUE,
                auth_source   TEXT NOT NULL DEFAULT 'builtin',
                role          TEXT NOT NULL DEFAULT 'user',
                created_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE user_settings (
                user_id       INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
                settings_json TEXT NOT NULL DEFAULT '{}'
            );

            CREATE TABLE download_requests (
                id             INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id        INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                status         TEXT NOT NULL DEFAULT 'pending',
                delivery_state TEXT NOT NULL DEFAULT 'none',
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
                delivery_updated_at TIMESTAMP
            );
            """
        )
        conn.commit()
        conn.close()

        from shelfmark.core.user_db import UserDB

        db = UserDB(db_path)
        db.initialize()

        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        columns = conn.execute("PRAGMA table_info(download_requests)").fetchall()
        column_names = {str(col["name"]) for col in columns}
        assert "dismissed_at" not in column_names
        conn.close()

    def test_initialize_migrates_existing_install_without_backfill(self, db_path):
        """Upgrade path: preserve existing rows and add new schema without retroactive history backfill."""
        conn = sqlite3.connect(db_path)
        conn.executescript(
            """
            CREATE TABLE users (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                username      TEXT UNIQUE NOT NULL,
                email         TEXT,
                display_name  TEXT,
                password_hash TEXT,
                oidc_subject  TEXT UNIQUE,
                auth_source   TEXT NOT NULL DEFAULT 'builtin',
                role          TEXT NOT NULL DEFAULT 'user',
                created_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE user_settings (
                user_id       INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
                settings_json TEXT NOT NULL DEFAULT '{}'
            );

            CREATE TABLE download_requests (
                id             INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id        INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                status         TEXT NOT NULL DEFAULT 'pending',
                delivery_state TEXT NOT NULL DEFAULT 'none',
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
                delivery_updated_at TIMESTAMP
            );

            CREATE TABLE activity_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
                item_type TEXT NOT NULL,
                item_key TEXT NOT NULL,
                request_id INTEGER,
                source_id TEXT,
                origin TEXT NOT NULL,
                final_status TEXT NOT NULL,
                snapshot_json TEXT NOT NULL,
                terminal_at TIMESTAMP NOT NULL,
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE activity_dismissals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                item_type TEXT NOT NULL,
                item_key TEXT NOT NULL,
                activity_log_id INTEGER REFERENCES activity_log(id) ON DELETE SET NULL,
                dismissed_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(user_id, item_type, item_key)
            );
            """
        )
        conn.execute(
            "INSERT INTO users (id, username, role) VALUES (?, ?, ?)", (1, "legacy-user", "user")
        )
        conn.execute(
            """
            INSERT INTO download_requests (
                id,
                user_id,
                status,
                delivery_state,
                content_type,
                request_level,
                policy_mode,
                book_data
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                11,
                1,
                "fulfilled",
                "complete",
                "ebook",
                "book",
                "request_book",
                '{"title":"Legacy Book"}',
            ),
        )
        conn.execute(
            """
            INSERT INTO activity_log (
                id,
                user_id,
                item_type,
                item_key,
                request_id,
                source_id,
                origin,
                final_status,
                snapshot_json,
                terminal_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                21,
                1,
                "download",
                "download:legacy-task",
                11,
                "legacy-task",
                "request",
                "complete",
                '{"kind":"download","download":{"id":"legacy-task","title":"Legacy Book"}}',
                "2026-01-01T00:00:00+00:00",
            ),
        )
        conn.execute(
            """
            INSERT INTO activity_dismissals (
                user_id,
                item_type,
                item_key,
                activity_log_id,
                dismissed_at
            )
            VALUES (?, ?, ?, ?, ?)
            """,
            (1, "download", "download:legacy-task", 21, "2026-01-02T00:00:00+00:00"),
        )
        conn.commit()
        conn.close()

        from shelfmark.core.user_db import UserDB

        db = UserDB(db_path)
        db.initialize()

        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row

        request_row = conn.execute(
            "SELECT id, user_id, status FROM download_requests WHERE id = 11"
        ).fetchone()
        assert request_row is not None
        assert request_row["user_id"] == 1
        assert request_row["status"] == "fulfilled"

        request_columns = conn.execute("PRAGMA table_info(download_requests)").fetchall()
        request_column_names = {str(col["name"]) for col in request_columns}
        assert "dismissed_at" not in request_column_names

        history_table = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='download_history'"
        ).fetchone()
        assert history_table is not None

        view_state_table = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='activity_view_state'"
        ).fetchone()
        assert view_state_table is not None

        # No retroactive copy from legacy activity tables in the no-backfill plan.
        history_count = conn.execute("SELECT COUNT(*) AS count FROM download_history").fetchone()[
            "count"
        ]
        assert history_count == 0

        legacy_activity_rows = conn.execute(
            "SELECT COUNT(*) AS count FROM activity_log"
        ).fetchone()["count"]
        legacy_dismissal_rows = conn.execute(
            "SELECT COUNT(*) AS count FROM activity_dismissals"
        ).fetchone()["count"]
        assert legacy_activity_rows == 1
        assert legacy_dismissal_rows == 1
        conn.close()


# The first tables that had users, requests and history, before any column was added to them.
_OLDEST_SCHEMA = """
CREATE TABLE users (
    id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT UNIQUE NOT NULL, email TEXT,
    display_name TEXT, password_hash TEXT, oidc_subject TEXT UNIQUE,
    role TEXT NOT NULL DEFAULT 'user', created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE download_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    status TEXT NOT NULL DEFAULT 'pending', source_hint TEXT, content_type TEXT NOT NULL,
    request_level TEXT NOT NULL, policy_mode TEXT NOT NULL, book_data TEXT NOT NULL,
    release_data TEXT, note TEXT, admin_note TEXT, reviewed_by INTEGER REFERENCES users(id),
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, reviewed_at TIMESTAMP
);
CREATE TABLE download_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT UNIQUE NOT NULL,
    user_id INTEGER REFERENCES users(id) ON DELETE SET NULL, username TEXT, request_id INTEGER,
    source TEXT NOT NULL, source_display_name TEXT, title TEXT NOT NULL, author TEXT,
    format TEXT, size TEXT, preview TEXT, content_type TEXT,
    origin TEXT NOT NULL DEFAULT 'direct', final_status TEXT NOT NULL, status_message TEXT,
    download_path TEXT, terminal_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);
INSERT INTO users (id, username, oidc_subject) VALUES (1, 'local', NULL), (2, 'external', 'sub');
INSERT INTO download_requests
    (id, user_id, content_type, request_level, policy_mode, book_data)
    VALUES (5, 1, 'ebook', 'book', 'request_book', '{"title": "Old"}');
INSERT INTO download_history (id, task_id, source, title, final_status)
    VALUES (9, 'old-task', 'prowlarr', 'Old', 'complete');
"""


def _columns(path):
    conn = sqlite3.connect(path)
    try:
        tables = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
        return {
            # Name, type, NOT NULL, default and primary key; upgraded files differ in the order.
            name: {tuple(row[1:]) for row in conn.execute(f"PRAGMA table_info({name})")}
            for (name,) in tables
        }
    finally:
        conn.close()


class TestUpgradeFromTheOldestFile:
    @pytest.fixture
    def upgraded(self, db_path):
        from shelfmark.core.user_db import UserDB

        conn = sqlite3.connect(db_path)
        conn.executescript(_OLDEST_SCHEMA)
        conn.close()
        db = UserDB(db_path)
        db.initialize()
        return db

    def test_it_ends_with_the_columns_of_a_new_file(self, upgraded, db_path, tmp_path):
        from shelfmark.core.user_db import UserDB

        new_path = str(tmp_path / "new.db")
        UserDB(new_path).initialize()

        old, new = _columns(db_path), _columns(new_path)
        # SQLite cannot add a column that defaults to the time. Every insert gives this one.
        old["download_history"].remove(("queued_at", "TIMESTAMP", 0, None, 0))
        new["download_history"].remove(("queued_at", "TIMESTAMP", 0, "CURRENT_TIMESTAMP", 0))
        assert old == new

    def test_its_rows_are_kept_and_filled_in(self, upgraded, db_path):
        from shelfmark.core.download_history_service import DownloadHistoryService

        local, external = upgraded.list_users()
        assert (local["id"], local["auth_source"]) == (1, "builtin")
        assert (external["id"], external["auth_source"]) == (2, "oidc")
        assert local["session_nonce"]
        assert local["session_nonce"] != external["session_nonce"]
        request = upgraded.get_request(5)
        assert (request["book_data"], request["delivery_state"]) == ({"title": "Old"}, "none")
        history = DownloadHistoryService(db_path).get_by_task_id("old-task")
        assert history["queued_at"]

    def test_starting_again_changes_nothing(self, upgraded):
        before = (upgraded.list_users(), upgraded.list_requests())

        upgraded.initialize()

        assert (upgraded.list_users(), upgraded.list_requests()) == before


def test_delivery_states_of_earlier_releases_are_brought_up_to_date(db_path):
    """Files from between the first tables and now have the columns, with older values."""
    from shelfmark.core.user_db import UserDB

    conn = sqlite3.connect(db_path)
    conn.executescript(_OLDEST_SCHEMA)
    conn.executescript("""
        ALTER TABLE download_requests ADD COLUMN delivery_state TEXT NOT NULL DEFAULT 'none';
        ALTER TABLE download_requests ADD COLUMN delivery_updated_at TIMESTAMP;
        UPDATE download_requests SET delivery_state = 'done', reviewed_at = '2026-01-01 00:00:00';
        INSERT INTO download_requests (id, user_id, content_type, request_level, policy_mode,
                                       book_data, delivery_state, created_at)
            VALUES (6, 1, 'ebook', 'book', 'request_book', '{}', 'queued', '2026-01-02 00:00:00');
    """)
    conn.close()

    db = UserDB(db_path)
    db.initialize()

    old, queued = db.get_request(5), db.get_request(6)
    assert old["delivery_state"] == "none"
    assert (queued["delivery_state"], queued["delivery_updated_at"]) == (
        "queued",
        "2026-01-02 00:00:00",
    )


def test_an_upgrade_that_fails_half_way_leaves_the_file_as_it_was(db_path):
    from shelfmark.core.user_db import UserDB

    def content():
        with closing(sqlite3.connect(db_path)) as conn:
            return list(conn.iterdump())

    with closing(sqlite3.connect(db_path)) as conn:
        conn.executescript(_OLDEST_SCHEMA)
        # Columns are added to users before this repair of the requests, and to history after it.
        conn.executescript("""
            ALTER TABLE download_requests ADD COLUMN delivery_state TEXT NOT NULL DEFAULT 'done';
            CREATE TRIGGER refuse BEFORE UPDATE ON download_requests
                BEGIN SELECT RAISE(ABORT, 'refused'); END;
        """)
    before = content()

    with pytest.raises(Exception, match="refused"):
        UserDB(db_path).initialize()
    assert content() == before

    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute("DROP TRIGGER refuse")
    db = UserDB(db_path)
    db.initialize()
    assert db.get_request(5)["delivery_state"] == "none"
