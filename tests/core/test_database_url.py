"""Choosing Postgres with ``DATABASE_URL``, and what happens while it cannot be reached."""

from __future__ import annotations

import os
import threading

import pytest

from shelfmark.core import database, postgres
from shelfmark.core.config import config
from shelfmark.core.database import (
    DatabaseUnavailableError,
    SqliteDatabase,
    app_database,
)
from shelfmark.core.postgres import PostgresDatabase
from shelfmark.core.utils import _expand_user_destination_placeholder

# Nothing listens on port 1.
_DOWN = "postgresql://app:s3cret@127.0.0.1:1/shelfmark"


@pytest.fixture
def postgres_is_down(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", _DOWN)
    monkeypatch.setattr(postgres, "_STARTUP_TIMEOUT_SECONDS", 0)
    config.refresh(force=True)
    yield
    monkeypatch.undo()
    config.refresh(force=True)


def test_the_url_selects_postgres(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", _DOWN)

    assert isinstance(app_database(), PostgresDatabase)
    assert app_database() is app_database()


@pytest.mark.sqlite_only
@pytest.mark.parametrize("value", ["", "  "])
def test_an_empty_url_means_sqlite(monkeypatch, value):
    monkeypatch.setenv("DATABASE_URL", value)

    assert isinstance(app_database(), SqliteDatabase)


@pytest.mark.parametrize(
    "url",
    [
        "postgresql://app:s3cr@et@db/shelfmark",
        "postgresql://app:s3cr/et@db/shelfmark",
        "postgresql://app:s3cret@db:port/shelfmark",
        "postgresql+psycopg://app:s3cret@db/shelfmark",
        "mysql://app:s3cret@db/shelfmark",
        "host=db password=s3cret",
    ],
)
def test_a_bad_url_is_refused_without_showing_the_password(url):
    with pytest.raises(ValueError, match="percent-encoded") as refused:
        PostgresDatabase(url)

    assert "s3cr" not in str(refused.value)
    assert "et@" not in str(refused.value)


def test_encoded_characters_and_extra_settings_are_understood():
    settings = postgres._connection_settings(
        "postgres://app:p%40ss%2Fword@db:5433/shelf?sslmode=require&connect_timeout=20"
    )

    assert settings["password"] == "p@ss/word"
    assert settings["sslmode"] == "require"
    assert settings["connect_timeout"] == "20"
    assert settings["application_name"] == "shelfmark"


def test_a_url_may_name_several_servers():
    settings = postgres._connection_settings("postgresql://app:s3cret@one,two/shelfmark")

    assert settings["host"] == "one,two"


def test_start_up_waits_for_postgres_once(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(postgres.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(
        postgres.time, "sleep", lambda seconds: now.__setitem__(0, now[0] + seconds)
    )
    shelf = PostgresDatabase(_DOWN)

    for _ in range(2):
        with pytest.raises(DatabaseUnavailableError):
            shelf.prepare()

    assert now[0] == postgres._STARTUP_TIMEOUT_SECONDS


def test_starting_without_postgres_says_why_but_not_the_password(postgres_is_down):
    with pytest.raises(DatabaseUnavailableError, match="Could not connect") as failed:
        app_database().prepare()

    assert "refused" in str(failed.value)
    assert "s3cret" not in str(failed.value)


def test_a_users_settings_are_not_replaced_by_the_global_ones(postgres_is_down):
    for _ in range(2):  # The first failure must not be remembered as "no accounts".
        with pytest.raises(DatabaseUnavailableError):
            config.get("BOOKS_OUTPUT_MODE", "folder", user_id=1)

    assert config.get("BOOKS_OUTPUT_MODE", "folder") == "folder"


def test_a_second_reader_waits_for_the_users_settings(monkeypatch, tmp_path):
    """It must not take the first reader's attempt for "this install has no accounts"."""
    from shelfmark.core import user_db

    users = user_db.open_user_db(str(tmp_path / "users.db"))
    user = users.create_user(username="reader")
    users.set_user_settings(user["id"], {"BOOKS_OUTPUT_MODE": "email"})
    opening, go_on = threading.Event(), threading.Event()

    def open_slowly():
        opening.set()
        assert go_on.wait(10)
        return users

    monkeypatch.setattr(user_db, "open_user_db", open_slowly)
    config.refresh(force=True)
    found = []

    def read():
        found.append(config._get_user_settings(user["id"]).get("BOOKS_OUTPUT_MODE"))

    try:
        first, second = threading.Thread(target=read), threading.Thread(target=read)
        first.start()
        assert opening.wait(10)
        second.start()
        second.join(0.2)
        go_on.set()
        first.join(10)
        second.join(10)
    finally:
        monkeypatch.undo()
        config.refresh(force=True)

    assert found == ["email", "email"]


def test_a_book_is_not_filed_under_a_missing_user_name(postgres_is_down):
    with pytest.raises(DatabaseUnavailableError):
        _expand_user_destination_placeholder("/books/{User}", user_id=1)


def test_a_writer_does_not_wait_for_its_turn_forever(monkeypatch, tmp_path):
    monkeypatch.setattr(database, "BUSY_TIMEOUT_SECONDS", 0.1)
    shelf = database.open_database(str(tmp_path / "users.db"))
    outcome = []

    def write():
        try:
            with shelf.write():
                pass
        except DatabaseUnavailableError as exc:
            outcome.append(str(exc))

    with shelf.write():
        other = threading.Thread(target=write)
        other.start()
        other.join()

    assert outcome == ["Another write took longer than 0.1 seconds"]


@pytest.mark.skipif(not os.environ.get("SHELFMARK_TEST_POSTGRES"), reason="needs Postgres")
def test_a_connection_that_the_server_closed_is_replaced(monkeypatch):
    from tests.postgres import database_url

    shelf = PostgresDatabase(database_url())
    try:
        with shelf.read() as conn:
            [lost] = conn.execute("SELECT pg_backend_pid()").fetchone()
        other = PostgresDatabase(database_url())
        with other.read() as conn:
            conn.execute("SELECT pg_terminate_backend(?)", (lost,))
        other.close()

        with shelf.read() as conn:
            [current] = conn.execute("SELECT pg_backend_pid()").fetchone()
        assert current != lost
    finally:
        shelf.close()
