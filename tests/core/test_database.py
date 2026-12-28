"""Tests for the layer the app reaches its own database through."""

from __future__ import annotations

import sqlite3
import threading

import pytest

from shelfmark.core import notifications, utils
from shelfmark.core.database import (
    ConstraintError,
    DatabaseError,
    DatabaseUnavailableError,
    SqliteDatabase,
    app_database,
    open_database,
    run_script,
)
from shelfmark.core.user_db import open_user_db

# SQLite's own default is 5000 ms. A start-up migration or a restart reconcile that meets a
# writer for a few seconds should wait, not raise.
_MIN_BUSY_TIMEOUT_MS = 15_000


@pytest.fixture
def db_path(tmp_path):
    return str(tmp_path / "app.db")


@pytest.fixture
def database(db_path):
    database = open_database(db_path)
    database.prepare()
    with database.write() as conn:
        run_script(
            conn,
            """
            CREATE TABLE shelf (id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL);
            CREATE TABLE book (
                title TEXT NOT NULL,
                shelf_id INTEGER REFERENCES shelf(id) ON DELETE CASCADE
            );
            INSERT INTO shelf (id, name) VALUES (1, 'first');
            """,
        )
    return database


def _names(database):
    with database.read() as conn:
        return [
            row["name"] for row in conn.execute("SELECT name FROM shelf ORDER BY id").fetchall()
        ]


def test_a_row_reads_by_name_by_position_and_as_a_dict(database):
    with database.read() as conn:
        row = conn.execute("SELECT id, name FROM shelf").fetchone()

    assert (row["name"], row[0], dict(row)) == ("first", 1, {"id": 1, "name": "first"})


def test_a_write_is_saved_when_the_block_ends(database):
    with database.write() as conn:
        conn.execute("INSERT INTO shelf (id, name) VALUES (?, ?)", (2, "second"))

    assert _names(database) == ["first", "second"]


def test_a_write_is_saved_when_the_block_returns_early(database):
    def add():
        with database.write() as conn:
            conn.execute("INSERT INTO shelf (id, name) VALUES (2, 'second')")
            return "done"

    assert add() == "done"
    assert _names(database) == ["first", "second"]


def test_a_write_that_raises_is_undone_and_does_not_block_the_next(database):
    def add_then_fail():
        with database.write() as conn:
            conn.execute("INSERT INTO shelf (id, name) VALUES (2, 'second')")
            raise RuntimeError("stop")

    with pytest.raises(RuntimeError, match="stop"):
        add_then_fail()
    assert _names(database) == ["first"]

    with database.write() as conn:
        conn.execute("INSERT INTO shelf (id, name) VALUES (3, 'third')")
    assert _names(database) == ["first", "third"]


def test_a_script_that_fails_half_way_leaves_nothing_behind(database):
    def upgrade():
        with database.write() as conn:
            run_script(conn, "CREATE TABLE extra (id INTEGER);\nINSERT INTO missing VALUES (1);\n")

    with pytest.raises(DatabaseError, match="missing"):
        upgrade()
    with database.write() as conn:
        conn.execute("CREATE TABLE extra (id INTEGER)")


def test_deleting_a_row_deletes_what_belongs_to_it(database):
    with database.write() as conn:
        conn.execute("INSERT INTO book (title, shelf_id) VALUES ('a book', 1)")
        conn.execute("DELETE FROM shelf WHERE id = 1")

    with database.read() as conn:
        assert conn.execute("SELECT * FROM book").fetchall() == []


def test_a_read_cannot_write(database):
    def write_while_reading():
        with database.read() as conn:
            conn.execute("DELETE FROM shelf")

    with pytest.raises(DatabaseError, match=r"(?i)read.?only"):
        write_while_reading()
    assert _names(database) == ["first"]


def test_another_thread_does_not_see_an_unfinished_write(database):
    seen = []
    with database.write() as conn:
        conn.execute("INSERT INTO shelf (id, name) VALUES (2, 'second')")
        reader = threading.Thread(target=lambda: seen.append(_names(database)))
        reader.start()
        reader.join()

    assert seen == [["first"]]


def test_reads_and_writes_inside_a_write_join_it(database):
    def outer():
        with database.write():
            with database.write() as conn:
                conn.execute("INSERT INTO shelf (id, name) VALUES (2, 'second')")
            assert _names(database) == ["first", "second"]
            raise RuntimeError("stop")

    with pytest.raises(RuntimeError, match="stop"):
        outer()

    assert _names(database) == ["first"]


def test_an_inner_write_that_fails_is_undone_on_its_own(database):
    with database.write() as conn:
        conn.execute("INSERT INTO shelf (id, name) VALUES (2, 'second')")
        with pytest.raises(ConstraintError), database.write():
            conn.execute("INSERT INTO shelf (id, name) VALUES (3, 'third')")
            conn.execute("INSERT INTO shelf (id, name) VALUES (4, 'first')")
        conn.execute("INSERT INTO shelf (id, name) VALUES (5, 'fifth')")

    assert _names(database) == ["first", "second", "fifth"]


def test_a_value_that_must_be_unique_raises_a_constraint_error(database):
    def add_twice():
        with database.write() as conn:
            conn.execute("INSERT INTO shelf (id, name) VALUES (2, 'first')")

    with pytest.raises(ConstraintError):
        add_twice()


@pytest.mark.parametrize("shared", [True, False], ids=["one object", "one object each"])
def test_what_a_write_has_checked_still_holds_when_it_writes(database, db_path, shared):
    """Every thread reads the count and stores one more. An overlap would lose some."""
    with database.write() as conn:
        conn.execute("UPDATE shelf SET name = '0'")
    workers = 8
    start = threading.Barrier(workers)

    def add_one():
        own = database if shared else open_database(db_path)
        start.wait()
        for _ in range(5):
            with own.write() as conn:
                count = int(conn.execute("SELECT name FROM shelf").fetchone()["name"])
                conn.execute("UPDATE shelf SET name = ?", (str(count + 1),))

    threads = [threading.Thread(target=add_one) for _ in range(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert _names(database) == [str(workers * 5)]


@pytest.mark.sqlite_only
def test_a_thread_waits_its_turn_before_it_opens_the_file(database, monkeypatch):
    """SQLite's own wait would stop the other greenlets too, also the one it waits for."""
    opened = []
    connect = database._connect
    monkeypatch.setattr(database, "_connect", lambda: opened.append(1) or connect())

    def add():
        with database.write() as conn:
            conn.execute("INSERT INTO shelf (id, name) VALUES (2, 'second')")

    second = threading.Thread(target=add)
    with database.write():
        second.start()
        second.join(timeout=0.2)
        assert (second.is_alive(), len(opened)) == (True, 1)
    second.join()

    assert _names(database) == ["first", "second"]


@pytest.mark.sqlite_only
def test_sqlite_connections_wait_for_a_busy_writer(db_path):
    database = SqliteDatabase(db_path)
    for open_connection in (database.read, database.write):
        with open_connection() as conn:
            assert conn.execute("PRAGMA busy_timeout").fetchone()[0] >= _MIN_BUSY_TIMEOUT_MS


@pytest.mark.sqlite_only
def test_a_file_that_cannot_be_opened_is_unavailable(tmp_path):
    database = SqliteDatabase(str(tmp_path / "no such folder" / "app.db"))
    for use in (database.read, database.write):
        with pytest.raises(DatabaseUnavailableError), use():
            pass
    with pytest.raises(DatabaseUnavailableError):
        database.prepare()


@pytest.mark.sqlite_only
def test_a_file_that_is_not_a_database_is_an_error_but_not_unavailable(tmp_path):
    path = tmp_path / "app.db"
    path.write_text("not a database" * 100)

    with pytest.raises(DatabaseError) as raised, SqliteDatabase(str(path)).read() as conn:
        conn.execute("SELECT * FROM shelf")

    assert not isinstance(raised.value, DatabaseUnavailableError)


@pytest.mark.sqlite_only
def test_a_sqlite_file_is_in_wal_mode_once_prepared(database, db_path):
    conn = sqlite3.connect(db_path)
    try:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    finally:
        conn.close()


class TestAppDatabase:
    def test_every_caller_shares_one_object(self, monkeypatch, tmp_path):
        monkeypatch.setenv("CONFIG_DIR", str(tmp_path))

        assert app_database() is app_database()
        assert open_user_db().database is app_database()

    @pytest.mark.parametrize(
        "look_up",
        [
            lambda user_id: notifications._get_route_user(user_id)["username"],
            lambda user_id: utils._resolve_destination_username(user_id=user_id),
        ],
        ids=["notification route", "destination folder"],
    )
    def test_looking_a_user_up_does_not_wait_for_a_writer(self, monkeypatch, tmp_path, look_up):
        monkeypatch.setenv("CONFIG_DIR", str(tmp_path))
        user = open_user_db().create_user(username="alice")
        found = []
        lookup = threading.Thread(target=lambda: found.append(look_up(user["id"])))

        with app_database().write():
            lookup.start()
            lookup.join(timeout=5)
            finished_first = not lookup.is_alive()
        lookup.join()

        assert (finished_first, found) == (True, ["alice"])

    def test_it_follows_the_config_folder(self, monkeypatch, tmp_path):
        folders = [tmp_path / "one", tmp_path / "two"]
        for folder in folders:
            folder.mkdir()
            monkeypatch.setenv("CONFIG_DIR", str(folder))
            open_user_db().create_user(username=folder.name)

        for folder in folders:
            monkeypatch.setenv("CONFIG_DIR", str(folder))
            assert [user["username"] for user in open_user_db().list_users()] == [folder.name]
