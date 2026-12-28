"""The ledger of torrents this instance added."""

from __future__ import annotations

import os
import time

import pytest

from shelfmark.core import postgres
from shelfmark.core.database import DatabaseUnavailableError, app_database
from shelfmark.core.user_db import open_user_db
from shelfmark.download import torrent_ledger


@pytest.fixture(autouse=True)
def _ledger_file(tmp_path, monkeypatch):
    monkeypatch.setattr(torrent_ledger, "_path", lambda: tmp_path / "torrent_ledger.db")
    monkeypatch.setattr(torrent_ledger, "_unsaved_owners", {})


def test_a_recorded_hash_is_kept_lower_case_with_its_task():
    torrent_ledger.record("ABCDEF", "task-1")

    assert torrent_ledger.entries() == {"abcdef": "task-1"}


def test_recording_a_hash_again_moves_it_to_the_new_task():
    torrent_ledger.record("abc", "task-1")
    torrent_ledger.record("ABC", "task-2")

    assert torrent_ledger.entries() == {"abc": "task-2"}


def test_claiming_moves_a_known_hash_and_never_adds_an_unknown_one():
    torrent_ledger.record("abc", "task-1")

    torrent_ledger.claim("abc", "task-2")
    torrent_ledger.claim("unknown", "task-2")

    assert torrent_ledger.entries() == {"abc": "task-2"}


def test_forget_drops_only_the_named_hashes():
    torrent_ledger.record("a", "t1")
    torrent_ledger.record("b", "t2")

    torrent_ledger.forget("A")
    torrent_ledger.forget()
    torrent_ledger.forget("")

    assert torrent_ledger.entries() == {"b": "t2"}


@pytest.mark.sqlite_only
def test_an_unusable_ledger_never_raises(monkeypatch, tmp_path):
    monkeypatch.setattr(torrent_ledger, "_path", lambda: tmp_path / "missing" / "ledger.db")

    torrent_ledger.record("a", "t1")
    torrent_ledger.claim("a", "t2")
    torrent_ledger.forget("a")

    assert torrent_ledger.entries() == {}


def test_an_unreachable_postgres_never_raises(monkeypatch):
    """The download goes on. Its torrent is only never swept."""
    monkeypatch.setenv("DATABASE_URL", "postgresql://app@127.0.0.1:1/shelfmark")
    monkeypatch.setattr(postgres, "_CONNECTION_TIMEOUT_SECONDS", 0.2)

    try:
        torrent_ledger.record("a", "t1")
        torrent_ledger.claim("a", "t2")
        assert torrent_ledger.entries() == {}
        torrent_ledger.forget("a")
    finally:
        app_database().close()


@pytest.mark.parametrize("take", [torrent_ledger.claim, torrent_ledger.record])
def test_a_torrent_taken_over_in_an_outage_belongs_to_its_new_task(monkeypatch, take):
    """Otherwise the sweep would see the task before it, and delete what this one is using."""
    torrent_ledger.record("abc", "old")

    def fail():
        raise DatabaseUnavailableError("down")

    with monkeypatch.context() as outage:
        outage.setattr(torrent_ledger, "_database", fail)
        take("ABC", "new")
        take("other", "new")

    assert torrent_ledger.entries() == {"abc": "new"}

    torrent_ledger.claim("abc", "newer")
    assert torrent_ledger.entries() == {"abc": "newer"}


@pytest.mark.sqlite_only
def test_a_deleted_ledger_file_is_made_again(tmp_path):
    torrent_ledger.record("a", "t1")
    (tmp_path / "torrent_ledger.db").unlink()

    torrent_ledger.record("b", "t2")

    assert torrent_ledger.entries() == {"b": "t2"}


@pytest.mark.skipif(not os.environ.get("SHELFMARK_TEST_POSTGRES"), reason="needs Postgres")
def test_with_a_database_url_it_is_kept_with_the_rest_of_the_data(monkeypatch, tmp_path):
    from tests.postgres import fresh_database_url

    monkeypatch.setenv("DATABASE_URL", fresh_database_url("ledger"))
    open_user_db()

    torrent_ledger.record("ABC", "task-1")

    assert torrent_ledger.entries() == {"abc": "task-1"}
    with app_database().read() as conn:
        [row] = conn.execute("SELECT hash, added_at FROM torrent_ledger").fetchall()
    assert row["added_at"] == pytest.approx(time.time(), abs=60)
    assert not (tmp_path / "torrent_ledger.db").exists()
