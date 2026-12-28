"""Tests for how the app database gets its tables and later changes to them."""

from __future__ import annotations

import pytest

from shelfmark.core import migrations
from shelfmark.core.database import DatabaseError
from shelfmark.core.migrations import Migration, migrate
from shelfmark.core.user_db import UserDB
from tests.core import db_rows


@pytest.fixture
def user_db(tmp_path):
    return UserDB(str(tmp_path / "users.db"))


def _versions(user_db):
    rows = db_rows.fetch_all(
        user_db.database, "SELECT version FROM schema_version ORDER BY version"
    )
    return [row["version"] for row in rows]


def _add_column(name):
    return lambda conn: conn.execute(f"ALTER TABLE users ADD COLUMN {name} TEXT")


def test_a_new_database_is_at_version_1_however_often_it_is_opened(user_db):
    user_db.initialize()
    user_db.initialize()

    assert _versions(user_db) == [1]


def test_migrations_run_once_and_in_order(user_db, monkeypatch):
    user_db.initialize()
    alice = user_db.create_user(username="alice")
    applied = []

    def step(name):
        def apply(conn):
            applied.append(name)
            _add_column(name)(conn)

        return apply

    monkeypatch.setattr(
        migrations,
        "MIGRATIONS",
        (Migration(2, "one", step("one")), Migration(3, "two", step("two"))),
    )
    user_db.initialize()
    user_db.initialize()

    assert applied == ["one", "two"]
    assert _versions(user_db) == [1, 2, 3]
    assert user_db.get_user(user_id=alice["id"]) == {**alice, "one": None, "two": None}


def test_a_new_database_gets_every_migration(user_db, monkeypatch):
    monkeypatch.setattr(migrations, "MIGRATIONS", (Migration(2, "one", _add_column("one")),))

    user_db.initialize()

    assert _versions(user_db) == [1, 2]
    assert "one" in user_db.create_user(username="alice")


def test_a_migration_that_fails_leaves_the_database_as_it_was(user_db, monkeypatch):
    user_db.initialize()
    alice = user_db.create_user(username="alice")

    def fail(conn):
        _add_column("half_done")(conn)
        conn.execute("UPDATE users SET username = 'changed'")
        raise RuntimeError("stop")

    monkeypatch.setattr(
        migrations,
        "MIGRATIONS",
        (Migration(2, "good", _add_column("good")), Migration(3, "bad", fail)),
    )
    with pytest.raises(RuntimeError, match="stop"):
        user_db.initialize()

    assert _versions(user_db) == [1]
    assert user_db.get_user(user_id=alice["id"]) == alice


def test_a_database_from_a_newer_version_is_refused(user_db):
    user_db.initialize()
    db_rows.execute(
        user_db.database, "INSERT INTO schema_version (version, applied_at) VALUES (99, 'later')"
    )

    with pytest.raises(DatabaseError, match="version 99"):
        migrate(user_db.database)


def test_released_migrations_are_numbered_from_2_without_gaps():
    versions = [migration.version for migration in migrations.MIGRATIONS]

    assert versions == list(range(2, 2 + len(versions)))
