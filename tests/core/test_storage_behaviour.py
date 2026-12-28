"""What the app relies on from its storage, whichever database is behind it.

Covers what ``UserDB`` and the services on top of it promise and other tests leave open:
validation that must leave the row alone, writes that must be all or nothing, whose rows a
caller gets, and the types and order they come in.
"""

from __future__ import annotations

from datetime import datetime

import pytest

from shelfmark.core.activity_view_state_service import (
    ActivityViewStateService,
    normalize_viewer_scope,
)
from shelfmark.core.database import ConstraintError
from shelfmark.core.download_history_service import DownloadHistoryService
from shelfmark.core.requests_service import RequestServiceError, create_requests
from shelfmark.core.user_db import UserDB, sync_builtin_admin_user
from tests.core import db_rows


@pytest.fixture
def db_path(tmp_path):
    return str(tmp_path / "users.db")


@pytest.fixture
def user_db(db_path):
    db = UserDB(db_path)
    db.initialize()
    return db


@pytest.fixture
def alice(user_db):
    return user_db.create_user(username="alice")


def _values(user_id, title="Example Book", **overrides):
    return {
        "user_id": user_id,
        "content_type": "ebook",
        "request_level": "book",
        "policy_mode": "request_book",
        "book_data": {
            "title": title,
            "author": "Jane Doe",
            "provider": "openlibrary",
            "provider_id": title,
        },
        **overrides,
    }


def _record(history, task_id, **overrides):
    history.record_download(
        **{
            "task_id": task_id,
            "user_id": None,
            "username": None,
            "request_id": None,
            "source": "prowlarr",
            "source_display_name": None,
            "title": "Example Book",
            "author": None,
            "file_format": None,
            "size": None,
            "preview": None,
            "content_type": "ebook",
            "downloads": None,
            "origin": "direct",
            **overrides,
        }
    )


class TestCreateRequest:
    @pytest.mark.parametrize(
        ("overrides", "error", "message"),
        [
            ({"book_data": "a book"}, TypeError, "book_data must be an object"),
            ({"content_type": ""}, ValueError, "content_type is required"),
            ({"book_data": {"title": object()}}, ValueError, "book_data must be JSON-serializable"),
        ],
    )
    def test_invalid_values_store_nothing(self, user_db, alice, overrides, error, message):
        with pytest.raises(error, match=message):
            user_db.create_request(**_values(alice["id"], **overrides))

        assert user_db.list_requests() == []

    def test_many_are_returned_in_the_order_given(self, user_db, alice):
        titles = ["Third", "First", "Second"]

        created = user_db.create_requests([_values(alice["id"], title) for title in titles])

        assert [row["book_data"]["title"] for row in created] == titles
        assert [row["id"] for row in created] == sorted(row["id"] for row in created)

    def test_one_bad_request_among_many_stores_none_of_them(self, user_db, alice):
        bad = _values(alice["id"], "Bad", book_data={"title": object()})

        with pytest.raises(ValueError, match="JSON-serializable"):
            user_db.create_requests([_values(alice["id"], "Good"), bad])

        assert user_db.list_requests() == []

    def test_a_batch_counts_towards_the_pending_limit(self, user_db, alice):
        user_db.create_request(**_values(alice["id"], "Already pending"))
        batch = [_values(alice["id"], title, max_pending_per_user=2) for title in ("One", "Two")]

        with pytest.raises(RequestServiceError) as raised:
            create_requests(user_db, requests=batch)

        assert raised.value.code == "max_pending_reached"
        assert len(user_db.list_requests()) == 1

    def test_a_batch_is_refused_when_one_is_already_pending(self, user_db, alice):
        user_db.create_request(**_values(alice["id"], "Again"))

        with pytest.raises(RequestServiceError) as raised:
            create_requests(
                user_db, requests=[_values(alice["id"], "New"), _values(alice["id"], "Again")]
            )

        assert raised.value.code == "duplicate_pending_request"
        assert len(user_db.list_requests()) == 1


class TestUpdateRequest:
    @pytest.mark.parametrize(
        ("changes", "error", "message"),
        [
            ({"colour": "red"}, ValueError, "Invalid request column"),
            ({"content_type": ""}, ValueError, "content_type is required"),
            ({"book_data": "a book"}, TypeError, "book_data must be an object"),
            ({"delivery_updated_at": 5}, TypeError, "delivery_updated_at must be a string"),
            ({"delivery_attempt_id": 5}, TypeError, "delivery_attempt_id must be a string"),
            ({"expected_delivery_attempt_id": "other"}, ValueError, "attempt changed"),
        ],
    )
    def test_a_refused_update_changes_nothing(self, user_db, alice, changes, error, message):
        before = user_db.create_request(**_values(alice["id"]))

        with pytest.raises(error, match=message):
            user_db.update_request(before["id"], admin_note="changed", **changes)

        assert user_db.get_request(before["id"]) == before

    def test_an_update_the_database_refuses_changes_nothing(self, user_db, alice):
        """The note is written first, and must go when the unknown reviewer is refused."""
        before = user_db.create_request(**_values(alice["id"]))

        with pytest.raises(Exception, match=r"(?i)foreign key"):
            user_db.update_request(before["id"], admin_note="changed", reviewed_by=999)

        assert user_db.get_request(before["id"]) == before

    def test_an_unknown_request_is_an_error(self, user_db):
        with pytest.raises(ValueError, match="Request 99 not found"):
            user_db.update_request(99, admin_note="x")
        with pytest.raises(ValueError, match="Request 99 not found"):
            user_db.update_request(99)

    def test_without_changes_it_only_checks_what_is_expected(self, user_db, alice):
        row = user_db.create_request(**_values(alice["id"]))

        assert user_db.update_request(row["id"], expected_current_status="pending") == row
        with pytest.raises(ValueError, match="state changed"):
            user_db.update_request(row["id"], expected_current_status="fulfilled")
        with pytest.raises(ValueError, match="attempt changed"):
            user_db.update_request(row["id"], expected_delivery_attempt_id="other")

    def test_several_fields_change_together(self, user_db, alice):
        row = user_db.create_request(**_values(alice["id"]))

        updated = user_db.update_request(
            row["id"],
            policy_mode="REQUEST_BOOK",
            book_data={"title": "Émile", "pages": 3},
            delivery_attempt_id="attempt-1",
            delivery_state="QUEUED",
            delivery_updated_at="2026-01-02T03:04:05+00:00",
        )

        assert updated == {
            **row,
            "book_data": {"title": "Émile", "pages": 3},
            "delivery_attempt_id": "attempt-1",
            "delivery_state": "queued",
            "delivery_updated_at": "2026-01-02T03:04:05+00:00",
        }
        assert user_db.get_request(row["id"]) == updated


class TestRequestLifecycle:
    def test_rolling_back_a_fulfilment_restores_the_request(self, user_db, alice):
        row = user_db.create_request(**_values(alice["id"]))
        user_db.update_request(
            row["id"],
            status="fulfilled",
            release_data={"source": "prowlarr", "source_id": "1"},
            delivery_state="queued",
            delivery_attempt_id="attempt-1",
            reviewed_by=alice["id"],
            reviewed_at="2026-01-02T03:04:05+00:00",
        )

        restored = user_db.rollback_request_fulfilment(
            row["id"], release_data=None, last_failure_reason="client is down"
        )

        assert restored == {**row, "last_failure_reason": "client is down"}

    def test_rolling_back_an_unknown_request_is_an_error(self, user_db):
        with pytest.raises(ValueError, match="Request 99 not found"):
            user_db.rollback_request_fulfilment(99, release_data=None)

    def test_hiding_a_rejected_request_can_be_repeated_and_undone(self, user_db, alice):
        rejected = user_db.create_request(**_values(alice["id"], "Rejected"))["id"]
        pending = user_db.create_request(**_values(alice["id"], "Pending"))["id"]
        user_db.update_request(rejected, status="rejected")

        assert user_db.set_rejected_request_hidden(pending, hidden=True) is False
        assert user_db.set_rejected_request_hidden(rejected, hidden=True) is True
        assert user_db.set_rejected_request_hidden(rejected, hidden=True) is True
        assert user_db.list_hidden_rejected_request_ids() == [rejected]
        [row] = db_rows.fetch_all(user_db.database, "SELECT * FROM rejected_request_hidden")
        assert datetime.fromisoformat(row["hidden_at"]).tzinfo is not None

        assert user_db.set_rejected_request_hidden(rejected, hidden=False) is True
        assert user_db.list_hidden_rejected_request_ids() == []

    def test_reopening_a_hidden_rejected_request_unhides_it(self, user_db, alice, db_path):
        rejected = user_db.create_request(**_values(alice["id"]))["id"]
        user_db.update_request(rejected, status="rejected")
        user_db.set_rejected_request_hidden(rejected, hidden=True)

        assert user_db.reopen_rejected_request(rejected)["status"] == "pending"
        assert db_rows.fetch_all(db_path, "SELECT * FROM rejected_request_hidden") == []

    def test_newest_requests_come_first_and_can_be_paged(self, user_db, alice):
        ids = [user_db.create_request(**_values(alice["id"], str(n)))["id"] for n in range(5)]
        newest_first = ids[::-1]

        def page(**kwargs):
            return [row["id"] for row in user_db.list_requests(**kwargs)]

        assert page() == newest_first
        assert page(limit=2) == newest_first[:2]
        assert page(limit=2, offset=2) == newest_first[2:4]
        assert page(offset=3) == newest_first[3:]
        assert page(limit=2**70) == newest_first
        assert page(limit=2, offset=2**70) == []
        assert page(limit=0) == []
        assert page(limit=-1, offset=-1) == newest_first

    def test_the_time_decides_what_is_newest_before_the_id(self, user_db, alice, db_path):
        ids = [user_db.create_request(**_values(alice["id"], str(n)))["id"] for n in range(3)]
        db_rows.execute(
            db_path,
            "UPDATE download_requests SET created_at = '2020-01-02 03:04:05' WHERE id = ?",
            (ids[2],),
        )

        assert [row["id"] for row in user_db.list_requests()] == [ids[1], ids[0], ids[2]]


class TestUsers:
    def test_deleting_a_user_keeps_what_others_own(self, user_db, alice, db_path):
        admin = user_db.create_user(username="admin", role="admin")
        reviewed = user_db.create_request(**_values(alice["id"]))["id"]
        user_db.update_request(reviewed, status="rejected", reviewed_by=admin["id"])
        own = user_db.create_request(**_values(admin["id"]))["id"]
        user_db.update_request(own, status="rejected")
        user_db.set_rejected_request_hidden(own, hidden=True)
        history = DownloadHistoryService(db_path)
        _record(history, "task-1", user_id=admin["id"], username="admin")

        user_db.delete_user(admin["id"])

        assert user_db.get_request(own) is None
        assert user_db.get_request(reviewed)["reviewed_by"] is None
        assert db_rows.fetch_all(db_path, "SELECT * FROM rejected_request_hidden") == []
        row = history.get_by_task_id("task-1")
        assert (row["user_id"], row["username"]) == (None, "admin")

    def test_ids_of_deleted_users_are_not_given_out_again(self, user_db, alice):
        user_db.delete_user(alice["id"])

        assert user_db.create_user(username="bob")["id"] > alice["id"]

    def test_a_refused_update_changes_nothing(self, user_db, alice):
        user_db.create_user(username="bob")

        with pytest.raises(ConstraintError):
            user_db.update_user(alice["id"], display_name="Alice", username="bob")

        assert user_db.get_user(user_id=alice["id"]) == alice

    def test_admin_lookups(self, user_db, alice):
        assert (user_db.has_admin(), user_db.has_admin_with_password()) == (False, False)
        assert user_db.get_first_admin() is None

        first = user_db.create_user(username="first", role="admin", password_hash="")
        assert (user_db.has_admin(), user_db.has_admin_with_password()) == (True, False)

        user_db.create_user(username="second", role="admin", password_hash="hash")
        assert user_db.has_admin_with_password() is True
        assert user_db.get_first_admin()["id"] == first["id"]


class TestBuiltinAdminSync:
    def test_it_creates_the_admin_once(self, user_db, db_path):
        sync_builtin_admin_user(" root ", "hash", db_path)
        sync_builtin_admin_user("root", "hash", db_path)

        [admin] = user_db.list_users()
        assert (admin["username"], admin["role"], admin["password_hash"]) == (
            "root",
            "admin",
            "hash",
        )

    def test_it_updates_an_existing_local_user(self, user_db, alice, db_path):
        sync_builtin_admin_user("alice", "new-hash", db_path)

        updated = user_db.get_user(user_id=alice["id"])
        assert (updated["role"], updated["password_hash"]) == ("admin", "new-hash")

    @pytest.mark.parametrize(("username", "password_hash"), [("", "hash"), ("root", "")])
    def test_it_needs_a_name_and_a_password(self, user_db, db_path, username, password_hash):
        sync_builtin_admin_user(username, password_hash, db_path)

        assert user_db.list_users() == []


class TestDownloadHistory:
    @pytest.fixture
    def history(self, user_db, db_path):
        return DownloadHistoryService(db_path)

    def test_a_user_gets_only_their_own_downloads(self, history, user_db, alice):
        bob = user_db.create_user(username="bob")
        _record(history, "a", user_id=alice["id"], request_id=1)
        _record(history, "b", user_id=bob["id"], request_id=2)
        _record(history, "direct", user_id=alice["id"])

        assert history.list_request_task_ids(user_id=alice["id"]) == ["a"]
        mine = history.list_recent(user_id=alice["id"])
        assert {row["task_id"] for row in mine} == {"a", "direct"}

    def test_the_last_to_end_comes_first(self, history, db_path):
        for task_id, ended in (
            ("first", "2026-01-03"),
            ("second", "2026-01-01"),
            ("third", "2026-01-03"),
        ):
            _record(history, task_id)
            db_rows.execute(
                db_path,
                "UPDATE download_history SET terminal_at = ? WHERE task_id = ?",
                (f"{ended}T00:00:00+00:00", task_id),
            )

        recent = history.list_recent(user_id=None)

        assert [row["task_id"] for row in recent] == ["third", "first", "second"]

    def test_a_download_that_ended_is_not_ended_again(self, history):
        _record(history, "a")
        history.finalize_download(task_id="a", final_status="complete")

        history.finalize_download(task_id="a", final_status="error", status_message="late")

        row = history.get_by_task_id("a")
        assert (row["final_status"], row["status_message"]) == ("complete", None)

    def test_a_retry_counts_as_queued_now(self, history, db_path):
        _record(history, "a")
        db_rows.execute(db_path, "UPDATE download_history SET queued_at = '2020-01-01T00:00:00'")

        _record(history, "a")

        assert history.get_by_task_id("a")["queued_at"] > "2026"


class TestActivityViewState:
    @pytest.fixture
    def view_state(self, user_db, db_path):
        return ActivityViewStateService(db_path)

    def test_dismissing_many_counts_each_item_once(self, view_state):
        item = {"item_type": "download", "item_key": "download:a"}
        other = {"item_type": "request", "item_key": "request:1"}

        assert view_state.dismiss_many(viewer_scope="user:1", items=[]) == 0
        assert view_state.dismiss_many(viewer_scope="user:1", items=[item, item, other]) == 2

    def test_deleting_items_counts_only_rows_that_existed(self, view_state):
        for scope in ("user:1", "admin:shared"):
            view_state.dismiss(viewer_scope=scope, item_type="download", item_key="download:a")

        assert view_state.delete_items(item_type="download", item_keys=[]) == 0
        deleted = view_state.delete_items(
            item_type="download", item_keys=["download:a", "download:missing"]
        )

        assert deleted == 2
        assert view_state.list_hidden(viewer_scope="user:1") == []

    @pytest.mark.parametrize("many", [False, True])
    def test_dismissing_again_brings_a_cleared_item_back(self, view_state, many):
        item = {"item_type": "download", "item_key": "download:a"}
        view_state.dismiss(viewer_scope="user:1", **item)
        view_state.clear_history(viewer_scope="user:1")
        assert view_state.list_history(viewer_scope="user:1") == []

        if many:
            view_state.dismiss_many(viewer_scope="user:1", items=[item])
        else:
            view_state.dismiss(viewer_scope="user:1", **item)

        [row] = view_state.list_history(viewer_scope="user:1")
        assert row["item_key"] == "download:a"

    def test_what_was_hidden_last_comes_first(self, view_state, db_path):
        for key, dismissed, cleared in (
            ("download:cleared", "2026-01-01T00:00:00+00:00", "2026-01-04T00:00:00+00:00"),
            ("download:old", "2026-01-02T00:00:00+00:00", None),
            ("download:new", "2026-01-03T00:00:00+00:00", None),
        ):
            view_state.dismiss(viewer_scope="user:1", item_type="download", item_key=key)
            db_rows.execute(
                db_path,
                "UPDATE activity_view_state SET dismissed_at = ?, cleared_at = ? WHERE item_key = ?",
                (dismissed, cleared, key),
            )

        hidden = view_state.list_hidden(viewer_scope="user:1")

        assert [row["item_key"] for row in hidden] == [
            "download:cleared",
            "download:new",
            "download:old",
        ]

    @pytest.mark.parametrize("scope", [None, " ", "everyone", "user:", "user:x", "user:0"])
    def test_an_invalid_viewer_is_refused(self, scope):
        with pytest.raises(ValueError, match=r"viewer_scope|user_id"):
            normalize_viewer_scope(scope)


class TestStoredTypes:
    """Callers sort, slice and parse timestamps as text, and JSON columns arrive parsed."""

    def test_timestamps_are_text(self, user_db, alice, db_path):
        request = user_db.create_request(**_values(alice["id"]))
        _record(DownloadHistoryService(db_path), "task-1")
        [history] = db_rows.fetch_all(db_path, "SELECT * FROM download_history")

        for value in (alice["created_at"], request["created_at"]):
            assert isinstance(value, str)
            assert len(value) == len("2026-01-02 03:04:05")
        assert isinstance(history["queued_at"], str)
        assert isinstance(history["terminal_at"], str)

    def test_text_outside_ascii_survives(self, user_db, alice):
        title = "Ødegård 100% – 図書館 \U0001f4da"

        stored = user_db.create_request(**_values(alice["id"], title, note=title))

        assert (stored["book_data"]["title"], stored["note"]) == (title, title)

    def test_a_retry_keeps_the_owner_it_is_not_given(self, user_db, alice, db_path):
        history = DownloadHistoryService(db_path)
        _record(history, "task-1", user_id=alice["id"], username="alice", request_id=7)
        first = history.get_by_task_id("task-1")
        history.finalize_download(task_id="task-1", final_status="error", status_message="x")

        _record(history, "task-1", title="New title")

        row = history.get_by_task_id("task-1")
        assert (row["id"], row["user_id"], row["username"], row["request_id"]) == (
            first["id"],
            alice["id"],
            "alice",
            7,
        )
        assert (row["title"], row["final_status"], row["status_message"]) == (
            "New title",
            "active",
            None,
        )
