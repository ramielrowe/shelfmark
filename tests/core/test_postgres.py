"""Tests of what is particular to Postgres. ``test_database.py`` covers what both must do."""

from __future__ import annotations

import threading
import uuid
from contextlib import closing

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from shelfmark.core.database import DatabaseError
from shelfmark.core.postgres import PostgresDatabase
from tests.postgres import SERVER

pytestmark = pytest.mark.skipif(not SERVER, reason="needs SHELFMARK_TEST_POSTGRES")


@pytest.fixture
def make_url():
    """Create a database and return where it is. All of them are dropped after the test."""
    names = []

    def make(options="ENCODING 'UTF8'"):
        names.append(f"shelfmark_test_{uuid.uuid4().hex}")
        with psycopg.connect(SERVER, autocommit=True) as conn:
            conn.execute(
                sql.SQL("CREATE DATABASE {} TEMPLATE template0 " + options).format(
                    sql.Identifier(names[-1])
                )
            )
        settings = conninfo_to_dict(make_conninfo(SERVER, dbname=names[-1]))
        host = f"{settings['host']}:{settings.get('port', 5432)}"
        user = settings["user"] + (f":{settings['password']}" if "password" in settings else "")
        return f"postgresql://{user}@{host}/{names[-1]}"

    yield make
    with psycopg.connect(SERVER, autocommit=True) as conn:
        for name in names:
            conn.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


@pytest.fixture
def database(make_url):
    with closing(PostgresDatabase(make_url())) as database:
        with database.write() as conn:
            conn.execute("CREATE TABLE shelf (id BIGINT PRIMARY KEY, name TEXT)")
        yield database


def _count(conn):
    return conn.execute("SELECT COUNT(*) AS n FROM shelf").fetchone()["n"]


def test_a_check_holds_whatever_isolation_the_server_defaults_to(make_url):
    url = make_url() + "?options=-c%20default_transaction_isolation%3Dserializable"
    with closing(PostgresDatabase(url)) as one, closing(PostgresDatabase(url)) as other:
        with one.write() as conn:
            conn.execute("CREATE TABLE shelf (id BIGINT PRIMARY KEY, name TEXT)")
        seen = []

        def count_in_turn():
            with other.write() as conn:
                seen.append(_count(conn))

        waiting = threading.Thread(target=count_in_turn)
        with one.write() as conn:
            waiting.start()
            waiting.join(timeout=0.5)
            conn.execute("INSERT INTO shelf (id) VALUES (1)")
        waiting.join()

    assert seen == [1]


def test_a_lost_connection_does_not_fail_the_next_request(database):
    with database.read() as conn:
        name = conn.execute("SELECT current_database() AS name").fetchone()["name"]
    with psycopg.connect(SERVER, autocommit=True) as conn:
        conn.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s",
            (name,),
        )

    with database.read() as conn:
        assert _count(conn) == 0


def test_nul_characters_are_left_out(database):
    with database.write() as conn:
        conn.execute("INSERT INTO shelf (id, name) VALUES (?, ?)", (1, "a\0b"))
        conn.executemany("INSERT INTO shelf (id, name) VALUES (?, ?)", [(2, "\0c")])

    with database.read() as conn:
        rows = conn.execute("SELECT name FROM shelf ORDER BY id").fetchall()
        assert [row["name"] for row in rows] == ["ab", "c"]
        assert conn.execute("SELECT 1 FROM shelf WHERE name = ?", ("c\0",)).fetchone()


def test_an_unknown_column_is_named(database):
    with database.read() as conn, pytest.raises(IndexError, match="titel"):
        conn.execute("SELECT 1 AS title").fetchone()["titel"]


def test_a_database_that_cannot_hold_every_character_is_refused(make_url):
    url = make_url("ENCODING 'SQL_ASCII' LC_COLLATE 'C' LC_CTYPE 'C'")

    with closing(PostgresDatabase(url)) as database, pytest.raises(DatabaseError, match="UTF8"):
        database.prepare()
