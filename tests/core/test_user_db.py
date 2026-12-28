"""
Tests for the user database.

Tests CRUD operations on users and user_settings tables.
"""

import os
import tempfile

import pytest

from tests.core import db_rows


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


class TestUserCRUD:
    """Tests for user create, read, update, delete operations."""

    def test_create_user(self, user_db):
        user = user_db.create_user(
            username="john",
            email="john@example.com",
            display_name="John Doe",
        )
        assert user["id"] is not None
        assert user["username"] == "john"
        assert user["email"] == "john@example.com"
        assert user["display_name"] == "John Doe"
        assert user["auth_source"] == "builtin"
        assert user["role"] == "user"

    def test_create_user_with_password(self, user_db):
        user = user_db.create_user(
            username="admin",
            password_hash="hashed_pw",
            role="admin",
        )
        assert user["role"] == "admin"
        assert user["password_hash"] == "hashed_pw"

    def test_create_user_with_oidc_subject(self, user_db):
        user = user_db.create_user(
            username="oidcuser",
            oidc_subject="sub-12345",
            email="oidc@example.com",
            auth_source="oidc",
        )
        assert user["oidc_subject"] == "sub-12345"
        assert user["auth_source"] == "oidc"

    def test_create_user_with_invalid_auth_source_fails(self, user_db):
        with pytest.raises(ValueError, match="Invalid auth_source"):
            user_db.create_user(username="john", auth_source="not-real")

    def test_create_duplicate_username_fails(self, user_db):
        user_db.create_user(username="john")
        with pytest.raises(ValueError, match="already exists"):
            user_db.create_user(username="john")

    def test_create_duplicate_oidc_subject_fails(self, user_db):
        user_db.create_user(username="user1", oidc_subject="sub-123")
        with pytest.raises(ValueError, match="already exists"):
            user_db.create_user(username="user2", oidc_subject="sub-123")

    def test_get_user_by_id(self, user_db):
        created = user_db.create_user(username="john")
        fetched = user_db.get_user(user_id=created["id"])
        assert fetched["username"] == "john"

    def test_get_user_by_username(self, user_db):
        user_db.create_user(username="john", email="john@example.com")
        fetched = user_db.get_user(username="john")
        assert fetched["email"] == "john@example.com"

    def test_get_user_by_oidc_subject(self, user_db):
        user_db.create_user(username="john", oidc_subject="sub-123")
        fetched = user_db.get_user(oidc_subject="sub-123")
        assert fetched["username"] == "john"

    def test_get_nonexistent_user_returns_none(self, user_db):
        assert user_db.get_user(username="nobody") is None

    def test_update_user(self, user_db):
        user = user_db.create_user(username="john", role="user")
        user_db.update_user(
            user["id"],
            username="jane",
            role="admin",
            email="new@example.com",
            auth_source="proxy",
        )
        updated = user_db.get_user(user_id=user["id"])
        assert updated["username"] == "jane"
        assert updated["role"] == "admin"
        assert updated["email"] == "new@example.com"
        assert updated["auth_source"] == "proxy"

    def test_update_user_rejects_invalid_auth_source(self, user_db):
        user = user_db.create_user(username="john")
        with pytest.raises(ValueError, match="Invalid auth_source"):
            user_db.update_user(user["id"], auth_source="bad")

    def test_update_nonexistent_user_raises(self, user_db):
        with pytest.raises(ValueError, match="not found"):
            user_db.update_user(9999, role="admin")

    def test_delete_user(self, user_db):
        user = user_db.create_user(username="john")
        user_db.delete_user(user["id"])
        assert user_db.get_user(user_id=user["id"]) is None

    def test_delete_user_cascades_settings(self, user_db):
        user = user_db.create_user(username="john")
        user_db.set_user_settings(user["id"], {"booklore_library_id": 1})
        user_db.delete_user(user["id"])
        assert user_db.get_user_settings(user["id"]) == {}

    def test_list_users(self, user_db):
        user_db.create_user(username="alice")
        user_db.create_user(username="bob")
        user_db.create_user(username="charlie")
        users = user_db.list_users()
        assert len(users) == 3
        usernames = [u["username"] for u in users]
        assert "alice" in usernames
        assert "bob" in usernames
        assert "charlie" in usernames


class TestCachedUserLookup:
    """Tests for the short-lived lookup cache used by per-request auth."""

    @pytest.fixture
    def counted(self, user_db, monkeypatch):
        calls = []
        real_get_user = user_db.get_user

        def counting_get_user(**kwargs):
            calls.append(kwargs)
            return real_get_user(**kwargs)

        monkeypatch.setattr(user_db, "get_user", counting_get_user)
        return calls

    def test_repeat_lookups_are_answered_from_memory(self, user_db, counted):
        user = user_db.create_user(username="john", role="admin")

        for _ in range(3):
            assert user_db.get_user_cached(username="john")["id"] == user["id"]
            assert user_db.get_user_cached(user_id=user["id"])["username"] == "john"
        assert user_db.get_user_cached(username="nobody") is None
        assert user_db.get_user_cached(username="nobody") is None

        assert len(counted) == 3

    def test_entries_expire_after_the_ttl(self, user_db, counted, monkeypatch):
        import shelfmark.core.user_db as user_db_module

        user_db.create_user(username="john")
        now = [1000.0]
        monkeypatch.setattr(user_db_module.time, "monotonic", lambda: now[0])

        user_db.get_user_cached(username="john")
        now[0] += user_db_module.USER_CACHE_TTL_SECONDS - 0.1
        user_db.get_user_cached(username="john")
        assert len(counted) == 1

        now[0] += 0.2
        user_db.get_user_cached(username="john")
        assert len(counted) == 2

    def test_writes_through_the_db_drop_cached_entries(self, user_db):
        user = user_db.create_user(username="john", role="admin")
        assert user_db.get_user_cached(username="john")["role"] == "admin"
        assert user_db.get_user_cached(username="jane") is None

        user_db.update_user(user["id"], role="user")
        assert user_db.get_user_cached(username="john")["role"] == "user"

        user_db.create_user(username="jane")
        assert user_db.get_user_cached(username="jane") is not None

        user_db.delete_user(user["id"])
        assert user_db.get_user_cached(username="john") is None
        assert user_db.get_user_cached(user_id=user["id"]) is None

    def test_callers_cannot_change_the_cached_row(self, user_db):
        user_db.create_user(username="john", role="user")

        user_db.get_user_cached(username="john")["role"] = "admin"

        assert user_db.get_user_cached(username="john")["role"] == "user"


class TestUserSettings:
    """Tests for per-user settings."""

    def test_set_and_get_user_settings(self, user_db):
        user = user_db.create_user(username="john")
        settings = {"booklore_library_id": 5, "booklore_path_id": 2}
        user_db.set_user_settings(user["id"], settings)
        fetched = user_db.get_user_settings(user["id"])
        assert fetched["booklore_library_id"] == 5
        assert fetched["booklore_path_id"] == 2

    def test_get_settings_for_user_without_settings(self, user_db):
        user = user_db.create_user(username="john")
        assert user_db.get_user_settings(user["id"]) == {}

    def test_update_user_settings_merges(self, user_db):
        user = user_db.create_user(username="john")
        user_db.set_user_settings(user["id"], {"key1": "val1"})
        user_db.set_user_settings(user["id"], {"key2": "val2"})
        settings = user_db.get_user_settings(user["id"])
        assert settings["key1"] == "val1"
        assert settings["key2"] == "val2"

    def test_update_user_settings_overwrites_existing_key(self, user_db):
        user = user_db.create_user(username="john")
        user_db.set_user_settings(user["id"], {"key1": "old"})
        user_db.set_user_settings(user["id"], {"key1": "new"})
        settings = user_db.get_user_settings(user["id"])
        assert settings["key1"] == "new"


class TestDownloadRequests:
    """Tests for download request storage and validation."""

    @staticmethod
    def _book_data():
        return {
            "title": "Test Book",
            "author": "Test Author",
            "content_type": "ebook",
            "provider": "openlibrary",
            "provider_id": "ol-1",
        }

    @staticmethod
    def _release_data():
        return {
            "source": "direct_download",
            "source_id": "release-1",
            "title": "Release One",
        }

    def test_create_and_get_release_level_request(self, user_db):
        user = user_db.create_user(username="alice")

        created = user_db.create_request(
            user_id=user["id"],
            content_type="ebook",
            request_level="release",
            policy_mode="request_release",
            book_data=self._book_data(),
            release_data=self._release_data(),
            note="please grab this release",
        )

        assert created["id"] is not None
        assert created["status"] == "pending"
        assert created["policy_mode"] == "request_release"
        assert created["request_level"] == "release"
        assert created["book_data"]["title"] == "Test Book"
        assert created["release_data"]["source_id"] == "release-1"

        fetched = user_db.get_request(created["id"])
        assert fetched is not None
        assert fetched["id"] == created["id"]
        assert fetched["note"] == "please grab this release"

    def test_create_request_rejects_invalid_status(self, user_db):
        user = user_db.create_user(username="alice")

        with pytest.raises(ValueError, match="Invalid request status"):
            user_db.create_request(
                user_id=user["id"],
                status="queued",
                content_type="ebook",
                request_level="book",
                policy_mode="request_book",
                book_data=self._book_data(),
            )

    def test_create_request_rejects_invalid_policy_mode(self, user_db):
        user = user_db.create_user(username="alice")

        with pytest.raises(ValueError, match="Invalid policy_mode"):
            user_db.create_request(
                user_id=user["id"],
                content_type="ebook",
                request_level="book",
                policy_mode="allow",
                book_data=self._book_data(),
            )

    def test_create_request_rejects_release_level_without_release_data(self, user_db):
        user = user_db.create_user(username="alice")

        with pytest.raises(
            ValueError, match="request_level=release requires non-null release_data"
        ):
            user_db.create_request(
                user_id=user["id"],
                content_type="ebook",
                request_level="release",
                policy_mode="request_release",
                book_data=self._book_data(),
                release_data=None,
            )

    def test_create_request_rejects_book_level_with_release_data(self, user_db):
        user = user_db.create_user(username="alice")

        with pytest.raises(ValueError, match="request_level=book requires null release_data"):
            user_db.create_request(
                user_id=user["id"],
                content_type="ebook",
                request_level="book",
                policy_mode="request_book",
                book_data=self._book_data(),
                release_data=self._release_data(),
            )

    def test_create_request_rejects_non_object_release_data(self, user_db):
        user = user_db.create_user(username="alice")

        with pytest.raises(TypeError, match="release_data must be an object when provided"):
            user_db.create_request(
                user_id=user["id"],
                content_type="ebook",
                request_level="release",
                policy_mode="request_release",
                book_data=self._book_data(),
                release_data="not-an-object",
            )

    def test_list_requests_filters_by_user_and_status(self, user_db):
        alice = user_db.create_user(username="alice")
        bob = user_db.create_user(username="bob")

        alice_pending = user_db.create_request(
            user_id=alice["id"],
            content_type="ebook",
            request_level="book",
            policy_mode="request_book",
            book_data=self._book_data(),
        )
        alice_fulfilled = user_db.create_request(
            user_id=alice["id"],
            content_type="ebook",
            request_level="book",
            policy_mode="request_book",
            book_data=self._book_data(),
            status="fulfilled",
        )
        bob_pending = user_db.create_request(
            user_id=bob["id"],
            content_type="ebook",
            request_level="book",
            policy_mode="request_book",
            book_data=self._book_data(),
        )

        alice_only = user_db.list_requests(user_id=alice["id"])
        assert {row["id"] for row in alice_only} == {alice_pending["id"], alice_fulfilled["id"]}

        pending_only = user_db.list_requests(status="pending")
        assert {row["id"] for row in pending_only} == {alice_pending["id"], bob_pending["id"]}

    def test_update_request_allows_pending_to_terminal_transition(self, user_db):
        user = user_db.create_user(username="alice")
        created = user_db.create_request(
            user_id=user["id"],
            content_type="ebook",
            request_level="book",
            policy_mode="request_book",
            book_data=self._book_data(),
        )

        updated = user_db.update_request(
            created["id"],
            status="fulfilled",
            admin_note="done",
        )

        assert updated["status"] == "fulfilled"
        assert updated["admin_note"] == "done"

    def test_update_request_expected_current_status_enforces_compare_and_swap(self, user_db):
        user = user_db.create_user(username="alice")
        created = user_db.create_request(
            user_id=user["id"],
            content_type="ebook",
            request_level="book",
            policy_mode="request_book",
            book_data=self._book_data(),
        )

        first = user_db.update_request(
            created["id"],
            expected_current_status="pending",
            status="fulfilled",
        )
        assert first["status"] == "fulfilled"

        with pytest.raises(ValueError, match="Request state changed before update"):
            user_db.update_request(
                created["id"],
                expected_current_status="pending",
                status="fulfilled",
            )

    def test_update_request_rejects_terminal_status_mutation(self, user_db):
        user = user_db.create_user(username="alice")
        created = user_db.create_request(
            user_id=user["id"],
            content_type="ebook",
            request_level="book",
            policy_mode="request_book",
            book_data=self._book_data(),
            status="cancelled",
        )

        with pytest.raises(ValueError, match="Terminal request statuses are immutable"):
            user_db.update_request(created["id"], status="fulfilled")

    def test_update_request_validates_request_level_and_release_data(self, user_db):
        user = user_db.create_user(username="alice")
        created = user_db.create_request(
            user_id=user["id"],
            content_type="ebook",
            request_level="book",
            policy_mode="request_book",
            book_data=self._book_data(),
        )

        updated = user_db.update_request(
            created["id"],
            request_level="release",
            release_data=self._release_data(),
            policy_mode="request_release",
        )
        assert updated["request_level"] == "release"
        assert updated["policy_mode"] == "request_release"
        assert updated["release_data"]["source_id"] == "release-1"

    def test_update_request_allows_fulfilled_book_level_to_store_release_data(self, user_db):
        user = user_db.create_user(username="alice")
        created = user_db.create_request(
            user_id=user["id"],
            content_type="ebook",
            request_level="book",
            policy_mode="request_book",
            book_data=self._book_data(),
        )

        updated = user_db.update_request(
            created["id"],
            status="fulfilled",
            release_data=self._release_data(),
            admin_note="Approved from browse mode",
        )
        assert updated["request_level"] == "book"
        assert updated["status"] == "fulfilled"
        assert updated["release_data"]["source_id"] == "release-1"
        assert updated["admin_note"] == "Approved from browse mode"

    def test_update_request_rejects_non_object_release_data(self, user_db):
        user = user_db.create_user(username="alice")
        created = user_db.create_request(
            user_id=user["id"],
            content_type="ebook",
            request_level="release",
            policy_mode="request_release",
            book_data=self._book_data(),
            release_data=self._release_data(),
        )

        with pytest.raises(TypeError, match="release_data must be an object when provided"):
            user_db.update_request(created["id"], release_data="not-an-object")

    def test_reopen_failed_request_resets_fulfilled_request_for_reapproval(self, user_db):
        user = user_db.create_user(username="alice")
        created = user_db.create_request(
            user_id=user["id"],
            content_type="ebook",
            request_level="release",
            policy_mode="request_release",
            book_data=self._book_data(),
            release_data=self._release_data(),
            status="fulfilled",
            delivery_state="queued",
            reviewed_by=user["id"],
            reviewed_at="2026-01-01T00:00:00+00:00",
            delivery_updated_at="2026-01-01T00:00:01+00:00",
        )

        reopened = user_db.reopen_failed_request(
            created["id"],
            failure_reason=" Download timed out ",
        )

        assert reopened is not None
        assert reopened["status"] == "pending"
        assert reopened["delivery_state"] == "none"
        assert reopened["delivery_updated_at"] is None
        assert reopened["release_data"] is None
        assert reopened["last_failure_reason"] == "Download timed out"
        assert reopened["reviewed_by"] is None
        assert reopened["reviewed_at"] is None

    def test_reopen_failed_request_requires_reason_for_non_failure_states(self, user_db):
        user = user_db.create_user(username="alice")
        created = user_db.create_request(
            user_id=user["id"],
            content_type="ebook",
            request_level="release",
            policy_mode="request_release",
            book_data=self._book_data(),
            release_data=self._release_data(),
            status="fulfilled",
            delivery_state="queued",
        )

        reopened = user_db.reopen_failed_request(created["id"])
        assert reopened is None

    def test_reopen_failed_request_allows_failure_states_without_reason(self, user_db):
        user = user_db.create_user(username="alice")
        created = user_db.create_request(
            user_id=user["id"],
            content_type="ebook",
            request_level="release",
            policy_mode="request_release",
            book_data=self._book_data(),
            release_data=self._release_data(),
            status="fulfilled",
            delivery_state="error",
        )

        reopened = user_db.reopen_failed_request(created["id"])
        assert reopened is not None
        assert reopened["status"] == "pending"
        assert reopened["last_failure_reason"] is None

    def test_reopen_failed_request_writes_the_admin_note_and_keeps_it_when_not_given(self, user_db):
        user = user_db.create_user(username="alice")
        created = user_db.create_request(
            user_id=user["id"],
            content_type="ebook",
            request_level="release",
            policy_mode="request_release",
            book_data=self._book_data(),
            release_data=self._release_data(),
            status="fulfilled",
            delivery_state="error",
            admin_note="Approved from browse mode",
        )

        kept = user_db.reopen_failed_request(created["id"])
        assert kept is not None
        assert kept["admin_note"] == "Approved from browse mode"

        user_db.update_request(created["id"], status="fulfilled", delivery_state="error")
        noted = user_db.reopen_failed_request(created["id"], admin_note="  Try again  ")
        assert noted is not None
        assert noted["admin_note"] == "Try again"

    def test_count_pending_requests(self, user_db):
        alice = user_db.create_user(username="alice")
        bob = user_db.create_user(username="bob")

        user_db.create_request(
            user_id=alice["id"],
            content_type="ebook",
            request_level="book",
            policy_mode="request_book",
            book_data=self._book_data(),
            status="pending",
        )
        user_db.create_request(
            user_id=alice["id"],
            content_type="ebook",
            request_level="book",
            policy_mode="request_book",
            book_data=self._book_data(),
            status="fulfilled",
        )
        user_db.create_request(
            user_id=bob["id"],
            content_type="ebook",
            request_level="book",
            policy_mode="request_book",
            book_data=self._book_data(),
            status="pending",
        )

        assert user_db.count_pending_requests() == 2
        assert user_db.count_user_pending_requests(alice["id"]) == 1
        assert user_db.count_user_pending_requests(bob["id"]) == 1

    def test_delete_user_cascades_download_requests(self, user_db):
        user = user_db.create_user(username="alice")
        created = user_db.create_request(
            user_id=user["id"],
            content_type="ebook",
            request_level="book",
            policy_mode="request_book",
            book_data=self._book_data(),
        )

        user_db.delete_user(user["id"])

        assert user_db.get_request(created["id"]) is None

    def test_delete_user_cleans_up_activity_view_state(self, user_db, db_path):
        from shelfmark.core.activity_view_state_service import ActivityViewStateService

        activity_view_state_service = ActivityViewStateService(db_path)

        alice = user_db.create_user(username="alice")
        bob = user_db.create_user(username="bob")
        alice_request = user_db.create_request(
            user_id=alice["id"],
            content_type="ebook",
            request_level="book",
            policy_mode="request_book",
            book_data=self._book_data(),
            status="rejected",
        )
        bob_request = user_db.create_request(
            user_id=bob["id"],
            content_type="ebook",
            request_level="book",
            policy_mode="request_book",
            book_data=self._book_data(),
            status="rejected",
        )

        activity_view_state_service.dismiss(
            viewer_scope=f"user:{alice['id']}",
            item_type="request",
            item_key=f"request:{alice_request['id']}",
        )
        activity_view_state_service.dismiss(
            viewer_scope="admin:shared",
            item_type="request",
            item_key=f"request:{alice_request['id']}",
        )
        activity_view_state_service.dismiss(
            viewer_scope="admin:shared",
            item_type="request",
            item_key=f"request:{bob_request['id']}",
        )

        user_db.delete_user(alice["id"])

        rows = db_rows.fetch_all(
            db_path,
            "SELECT viewer_scope, item_key FROM activity_view_state ORDER BY viewer_scope, item_key",
        )

        assert rows == [
            {"viewer_scope": "admin:shared", "item_key": f"request:{bob_request['id']}"}
        ]
