"""Two people, tabs or pods acting at the same moment: only what one after the other allows.

Left to chance these would pass most of the time, because a check and its write take
microseconds. So the check itself is held open until every caller has had time to finish it.
"""

from __future__ import annotations

import threading

import pytest
from flask import Flask

from shelfmark.core import admin_routes, external_user_linking, requests_service
from shelfmark.core.requests_service import RequestServiceError
from shelfmark.core.user_db import UserDB

_CALLERS = 5


@pytest.fixture
def db_path(tmp_path):
    return str(tmp_path / "users.db")


@pytest.fixture
def user_db(db_path):
    db = UserDB(db_path)
    db.initialize()
    return db


@pytest.fixture(params=["one process", "separate processes"])
def user_dbs(request, user_db, db_path):
    """What each caller uses. Objects of their own share no lock, as in two processes."""
    if request.param == "one process":
        return [user_db] * _CALLERS
    return [UserDB(db_path) for _ in range(_CALLERS)]


def _hold_open(monkeypatch, module, name):
    """Make every call of a check wait, for a moment, until all callers have made it."""
    everyone = threading.Barrier(_CALLERS)
    check = getattr(module, name)

    def held(*args, **kwargs):
        answer = check(*args, **kwargs)
        try:
            everyone.wait(timeout=0.3)
        except threading.BrokenBarrierError:
            pass
        return answer

    monkeypatch.setattr(module, name, held)


def _all_at_once(action, user_dbs):
    """Run ``action(user_db, number)`` for every caller and return what each got or raised."""
    outcomes = [None] * len(user_dbs)

    def run(number):
        try:
            outcomes[number] = action(user_dbs[number], number)
        except Exception as exc:
            outcomes[number] = exc

    threads = [threading.Thread(target=run, args=(number,)) for number in range(len(user_dbs))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return outcomes


def _values(user_id, title):
    return {
        "user_id": user_id,
        "source_hint": None,
        "content_type": "ebook",
        "request_level": "book",
        "policy_mode": "request_book",
        "book_data": {
            "title": title,
            "author": "Jane Doe",
            "provider": "openlibrary",
            "provider_id": title,
        },
    }


def _codes(outcomes):
    return sorted(o.code for o in outcomes if isinstance(o, RequestServiceError))


def test_the_same_book_is_requested_once(user_db, user_dbs, monkeypatch):
    user = user_db.create_user(username="alice")["id"]
    _hold_open(monkeypatch, requests_service, "_find_duplicate_pending_request")

    outcomes = _all_at_once(
        lambda db, _n: requests_service.create_request(db, **_values(user, "Same")), user_dbs
    )

    assert len(user_db.list_requests()) == 1
    assert _codes(outcomes) == ["duplicate_pending_request"] * (_CALLERS - 1)


def test_the_pending_limit_holds(user_db, user_dbs, monkeypatch):
    user = user_db.create_user(username="alice")["id"]
    _hold_open(monkeypatch, requests_service, "_find_duplicate_pending_request")

    outcomes = _all_at_once(
        lambda db, n: requests_service.create_request(
            db, **_values(user, f"Book {n}"), max_pending_per_user=3
        ),
        user_dbs,
    )

    assert len(user_db.list_requests()) == 3
    assert _codes(outcomes) == ["max_pending_reached"] * (_CALLERS - 3)


def test_batches_hold_the_pending_limit_too(user_db, user_dbs, monkeypatch):
    user = user_db.create_user(username="alice")["id"]
    _hold_open(monkeypatch, requests_service, "_find_duplicate_pending_request")

    _all_at_once(
        lambda db, n: requests_service.create_requests(
            db, requests=[{**_values(user, f"Book {n}"), "max_pending_per_user": 3}]
        ),
        user_dbs,
    )

    assert len(user_db.list_requests()) == 3


def test_two_rejected_requests_for_a_book_are_not_both_reopened(user_db, user_dbs, monkeypatch):
    admin = user_db.create_user(username="admin", role="admin")["id"]
    rejected = []
    for _ in range(_CALLERS):
        row = requests_service.create_request(user_db, **_values(admin, "Same"))
        requests_service.reject_request(user_db, request_id=row["id"], admin_user_id=admin)
        rejected.append(row["id"])
    _hold_open(monkeypatch, requests_service, "_find_duplicate_pending_request")

    _all_at_once(
        lambda db, n: requests_service.reopen_request(
            db, request_id=rejected[n], admin_user_id=admin
        ),
        user_dbs,
    )

    assert len(user_db.list_requests(status="pending")) == 1


def test_one_admin_claims_a_request(user_db, user_dbs):
    user = user_db.create_user(username="alice")["id"]
    request = requests_service.create_request(user_db, **_values(user, "Book"))

    outcomes = _all_at_once(
        lambda db, n: db.update_request(
            request["id"],
            expected_current_status="pending",
            status="fulfilled",
            delivery_attempt_id=f"attempt-{n}",
        ),
        user_dbs,
    )

    [winner] = [outcome for outcome in outcomes if isinstance(outcome, dict)]
    assert user_db.get_request(request["id"]) == winner


def test_a_first_sign_in_in_two_tabs_makes_one_account(user_db, user_dbs, monkeypatch):
    _hold_open(monkeypatch, external_user_linking, "find_external_user_match")

    outcomes = _all_at_once(
        lambda db, _n: external_user_linking.upsert_external_user(
            db,
            auth_source="oidc",
            username="alice",
            role="user",
            subject_field="oidc_subject",
            subject="subject-1",
            collision_strategy="suffix",
        ),
        user_dbs,
    )

    [account] = user_db.list_users()
    assert [user["id"] for user, _action in outcomes] == [account["id"]] * _CALLERS


def test_settings_saved_together_are_all_kept(user_db, user_dbs):
    user = user_db.create_user(username="alice")["id"]

    _all_at_once(lambda db, n: db.set_user_settings(user, {f"KEY_{n}": n}), user_dbs)

    assert user_db.get_user_settings(user) == {f"KEY_{n}": n for n in range(_CALLERS)}


@pytest.mark.parametrize("method", ["PUT", "DELETE"])
def test_the_last_admins_are_not_all_removed(user_db, user_dbs, monkeypatch, method):
    admins = [
        user_db.create_user(username=f"admin{n}", role="admin", password_hash="hash")["id"]
        for n in range(_CALLERS)
    ]
    monkeypatch.setattr(admin_routes, "load_active_auth_mode", lambda *_a, **_k: "builtin")
    _hold_open(monkeypatch, admin_routes, "_is_last_local_password_admin")

    def remove(db, n):
        app = Flask(__name__)
        app.secret_key = "test"
        admin_routes.register_admin_routes(app, db)
        client = app.test_client()
        with client.session_transaction() as session:
            session.update({"user_id": "someone", "is_admin": True})
        body = {"role": "user"} if method == "PUT" else None
        return client.open(f"/api/admin/users/{admins[n]}", method=method, json=body).status_code

    outcomes = _all_at_once(remove, user_dbs)

    assert sorted(outcomes) == [200] * (_CALLERS - 1) + [400]
    assert [user["role"] for user in user_db.list_users()].count("admin") == 1
