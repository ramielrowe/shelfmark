"""Moving an existing SQLite install to Postgres."""

from __future__ import annotations

import os
import sqlite3
from contextlib import closing

import pytest

if not os.environ.get("SHELFMARK_TEST_POSTGRES"):
    pytest.skip("needs Postgres", allow_module_level=True)

from shelfmark.core import copy_to_postgres as command
from shelfmark.core import requests_service
from shelfmark.core.activity_view_state_service import ActivityViewStateService
from shelfmark.core.copy_to_postgres import CopyError, copy_to_postgres
from shelfmark.core.download_history_service import DownloadHistoryService
from shelfmark.core.postgres import PostgresDatabase
from shelfmark.core.user_db import UserDB
from tests.postgres import RealSqliteDatabase, fresh_database_url


@pytest.fixture(autouse=True)
def _sqlite_is_sqlite(monkeypatch):
    monkeypatch.setattr(command, "SqliteDatabase", RealSqliteDatabase)


@pytest.fixture
def target():
    database = PostgresDatabase(fresh_database_url("copy"))
    yield database
    database.close()


@pytest.fixture
def config_dir(tmp_path):
    """An install with something in every table."""
    source = RealSqliteDatabase(str(tmp_path / "users.db"))
    users = UserDB(source)
    users.initialize()
    admin = users.create_user(username="admin", role="admin", password_hash="hash")["id"]
    alice = users.create_user(username="Älice", email="a@example.com")["id"]
    users.delete_user(users.create_user(username="gone")["id"])
    users.set_user_settings(alice, {"BOOKS_OUTPUT_MODE": "folder", "n": [1, None]})
    for title in ("One", "Two"):
        request = requests_service.create_request(
            users,
            user_id=alice,
            source_hint=None,
            content_type="ebook",
            request_level="book",
            policy_mode="request_book",
            book_data={
                "title": title,
                "author": "Jane",
                "provider": "openlibrary",
                "provider_id": title,
            },
        )
    requests_service.reject_request(users, request_id=request["id"], admin_user_id=admin)
    history = DownloadHistoryService(source)
    history.record_download(
        task_id="task-1",
        user_id=alice,
        username="Älice",
        request_id=None,
        source="direct_download",
        source_display_name="Direct",
        title="One",
        author=None,
        file_format="epub",
        size="1 MB",
        preview=None,
        content_type="ebook",
        downloads=7,
        origin="direct",
    )
    ActivityViewStateService(source).dismiss(
        viewer_scope=f"user:{alice}", item_type="download", item_key="download:task-1"
    )
    _execute(tmp_path, f"INSERT INTO rejected_request_hidden VALUES ({request['id']}, 'then')")
    with closing(sqlite3.connect(tmp_path / "torrent_ledger.db")) as conn, conn:
        # As the releases before this one made it.
        conn.execute(
            "CREATE TABLE torrent_ledger "
            "(hash TEXT PRIMARY KEY, task_id TEXT NOT NULL, added_at REAL NOT NULL)"
        )
        conn.execute("INSERT INTO torrent_ledger VALUES ('abc', 'task-1', 1798437808.720847)")
    return tmp_path


def _execute(config_dir, sql, params=()):
    with closing(sqlite3.connect(config_dir / "users.db")) as conn, conn:
        conn.execute(sql, params)


def _rows(database, table):
    with database.read() as conn:
        return sorted(
            (dict(row) for row in conn.execute(f"SELECT * FROM {table}").fetchall()), key=repr
        )


def test_every_row_of_every_table_arrives(config_dir, target):
    counts = copy_to_postgres(config_dir, target)

    source = RealSqliteDatabase(str(config_dir / "users.db"))
    for table in command.USER_TABLES:
        assert _rows(target, table) == _rows(source, table)
        assert counts[table] == len(_rows(source, table)) > 0
    assert _rows(target, "torrent_ledger") == [
        {"hash": "abc", "task_id": "task-1", "added_at": 1798437808.720847}
    ]


def test_no_table_is_forgotten(config_dir, target):
    copy_to_postgres(config_dir, target)

    with target.read() as conn:
        tables = {
            row["table_name"]
            for row in conn.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = current_schema()"
            ).fetchall()
        }
    assert tables == {*command.USER_TABLES, command.LEDGER_TABLE, "schema_version"}


def test_the_app_goes_on_with_new_numbers(config_dir, target):
    copy_to_postgres(config_dir, target)

    users = UserDB(target)
    users.initialize()
    # 3 was a user who has been deleted since.
    assert users.create_user(username="new")["id"] == 4
    assert users.get_user(username="Älice")["id"] == 2


def test_the_sqlite_files_are_not_changed(config_dir, target):
    def contents():
        return {file.name: file.read_bytes() for file in config_dir.iterdir()}

    before = contents()
    copy_to_postgres(config_dir, target)

    assert contents() == before


def test_changes_that_are_still_in_the_wal_are_copied(config_dir, target):
    """As a container that was killed leaves them."""
    with closing(sqlite3.connect(config_dir / "users.db")) as left_open:
        left_open.execute("INSERT INTO users (username) VALUES ('late')")
        left_open.commit()
        assert (config_dir / "users.db-wal").stat().st_size > 0

        copy_to_postgres(config_dir, target)

    assert UserDB(target).get_user(username="late") is not None


def test_a_linked_file_is_copied_with_its_wal(config_dir, target, tmp_path_factory):
    links = tmp_path_factory.mktemp("links")
    for name in ("users.db", "torrent_ledger.db"):
        (links / name).symlink_to(config_dir / name)
    with closing(sqlite3.connect(config_dir / "users.db")) as left_open:
        left_open.execute("INSERT INTO users (username) VALUES ('late')")
        left_open.commit()

        copy_to_postgres(links, target)

    assert UserDB(target).get_user(username="late") is not None
    assert len(_rows(target, "torrent_ledger")) == 1


def test_a_change_that_was_cut_off_is_undone(config_dir, target):
    """Without WAL, the journal holds what the file must go back to."""
    with closing(sqlite3.connect(config_dir / "users.db", isolation_level=None)) as cut_off:
        cut_off.execute("PRAGMA journal_mode=DELETE")
        cut_off.execute("PRAGMA cache_size=1")
        cut_off.execute("BEGIN")
        cut_off.execute("UPDATE users SET username = 'half-' || id")
        cut_off.execute("CREATE TABLE filler (text)")
        cut_off.executemany("INSERT INTO filler VALUES (?)", [("x" * 5000,)] * 200)
        assert (config_dir / "users.db-journal").stat().st_size > 512

        copy_to_postgres(config_dir, target)

    assert [user["username"] for user in UserDB(target).list_users()] == ["admin", "Älice"]


def test_a_file_that_changes_meanwhile_is_refused(config_dir, target, monkeypatch):
    copyfile = command.shutil.copyfile

    def copy_while_the_app_writes(source, destination):
        copyfile(source, destination)
        _execute(config_dir, "INSERT INTO users (username) VALUES ('late')")

    monkeypatch.setattr(command.shutil, "copyfile", copy_while_the_app_writes)

    with pytest.raises(CopyError, match="changed while it was being copied"):
        copy_to_postgres(config_dir, target)


def test_a_file_from_an_older_release_is_copied(config_dir, target):
    """Releases up to 1.1 had two more tables with numbers of their own."""
    for table in ("activity_log", "activity_dismissals"):
        _execute(config_dir, f"CREATE TABLE {table} (id INTEGER PRIMARY KEY AUTOINCREMENT, x)")
        _execute(config_dir, f"INSERT INTO {table} (x) VALUES (1)")

    assert copy_to_postgres(config_dir, target)["users"] == 2


def test_rows_that_arrive_changed_undo_the_copy(config_dir, target):
    UserDB(target).initialize()
    with target.write() as conn:
        conn.execute(
            "CREATE FUNCTION shout() RETURNS trigger LANGUAGE plpgsql AS "
            "$$ BEGIN NEW.username = upper(NEW.username); RETURN NEW; END $$"
        )
        conn.execute(
            "CREATE TRIGGER shout BEFORE INSERT ON users FOR EACH ROW EXECUTE FUNCTION shout()"
        )

    with pytest.raises(CopyError, match="did not arrive as they were sent"):
        copy_to_postgres(config_dir, target)

    assert _rows(target, "users") == []


@pytest.mark.parametrize("value", ["'many'", "2.5", "9e999"])
def test_a_number_that_is_not_one_is_named(config_dir, target, value):
    _execute(config_dir, f"UPDATE download_history SET downloads = {value}")

    with pytest.raises(CopyError, match=r"download_history\.downloads should hold a number"):
        copy_to_postgres(config_dir, target)

    assert _rows(target, "users") == []


def test_a_database_with_data_is_refused_and_left_alone(config_dir, target):
    users = UserDB(target)
    users.initialize()
    users.create_user(username="already-here")

    with pytest.raises(CopyError, match="already has data"):
        copy_to_postgres(config_dir, target)

    assert [user["username"] for user in users.list_users()] == ["already-here"]


def test_a_failure_part_way_leaves_postgres_empty(config_dir, target, monkeypatch):
    def fail(*_args):
        raise CopyError("stop")

    monkeypatch.setattr(command, "_continue_numbering", fail)
    with pytest.raises(CopyError, match="stop"):
        copy_to_postgres(config_dir, target)

    assert _rows(target, "users") == []


def test_what_sqlite_tolerates_and_postgres_does_not(config_dir, target, capsys):
    _execute(config_dir, "UPDATE users SET email = 'nul' || char(0) || 'l' WHERE id = 1")
    _execute(config_dir, "UPDATE users SET display_name = CAST(x'ff41' AS TEXT) WHERE id = 1")
    _execute(config_dir, "UPDATE download_history SET size = x'3132', user_id = 99")
    _execute(config_dir, "UPDATE download_requests SET user_id = 99 WHERE id = 1")
    _execute(config_dir, "UPDATE download_requests SET reviewed_by = 99 WHERE id = 2")
    for scope, item_type, key in (
        ("user:99", "download", "download:task-1"),
        ("user:2", "request", "request:1"),
        ("user:2", "request", "request:2"),
    ):
        _execute(
            config_dir,
            "INSERT INTO activity_view_state (viewer_scope, item_type, item_key, dismissed_at) "
            "VALUES (?, ?, ?, 'then')",
            (scope, item_type, key),
        )

    copy_to_postgres(config_dir, target)

    admin = UserDB(target).get_user(user_id=1)
    assert admin["email"] == "null"
    assert admin["display_name"] == "\ufffdA"
    [download] = _rows(target, "download_history")
    assert (download["size"], download["user_id"]) == ("12", None)
    [request] = _rows(target, "download_requests")
    assert (request["id"], request["reviewed_by"]) == (2, None)
    assert {
        (row["viewer_scope"], row["item_key"]) for row in _rows(target, "activity_view_state")
    } == {("user:2", "download:task-1"), ("user:2", "request:2")}
    said = capsys.readouterr().out
    assert "Left out 1 row(s) of download_requests" in said
    assert "Cleared download_requests.reviewed_by in 1 row(s)" in said
    assert "Cleared download_history.user_id in 1 row(s)" in said


class TestCommand:
    def test_it_reports_what_it_copied(self, config_dir, monkeypatch, capsys):
        monkeypatch.setenv("CONFIG_DIR", str(config_dir))
        monkeypatch.setenv("DATABASE_URL", fresh_database_url("copy"))

        assert command.main() == 0

        out = capsys.readouterr().out
        assert "users: 2 row(s)" in out
        assert "torrent_ledger: 1 row(s)" in out

    def test_it_says_when_there_is_nothing_to_copy(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setenv("CONFIG_DIR", str(tmp_path))
        monkeypatch.setenv("DATABASE_URL", fresh_database_url("copy"))

        assert command.main() == 1
        assert "users.db does not exist" in capsys.readouterr().out
        assert list(tmp_path.iterdir()) == []

    def test_it_says_when_the_file_is_not_a_database(self, tmp_path, monkeypatch, capsys):
        (tmp_path / "users.db").write_bytes(b"not a database " * 1000)
        monkeypatch.setenv("CONFIG_DIR", str(tmp_path))
        monkeypatch.setenv("DATABASE_URL", fresh_database_url("copy"))

        assert command.main() == 1
        assert "file is not a database" in capsys.readouterr().out

    def test_it_needs_a_url(self, monkeypatch, capsys):
        monkeypatch.delenv("DATABASE_URL", raising=False)

        assert command.main() == 2
        assert "Set DATABASE_URL" in capsys.readouterr().out
