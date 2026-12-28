"""The app's own data in Postgres (``DATABASE_URL``), with the real server stopped under it."""

from __future__ import annotations

import subprocess

import pytest

pytestmark = pytest.mark.profiles("postgres")

SERVER = "e2e-postgres"


def _docker(*args: str) -> str:
    result = subprocess.run(
        ["docker", *args], capture_output=True, text=True, timeout=60, check=True
    )
    return result.stdout.strip()


def _count(rows: str) -> int:
    sql = f"SELECT count(*) FROM {rows}"
    return int(_docker("exec", SERVER, "psql", "-U", "shelfmark", "-tAc", sql))


def test_a_finished_download_is_recorded_in_postgres(client) -> None:
    """The torrent download of ``test_cluster_clients``, which runs first."""
    assert _count("download_history WHERE final_status = 'complete'") >= 1
    assert _count("torrent_ledger") >= 1


def test_the_app_outlives_a_restart_of_postgres(client) -> None:
    _docker("stop", SERVER)
    try:
        # Healthy, so that an orchestrator does not restart the app and lose its downloads.
        assert client.get("/api/health").status_code == 200
        assert client.get("/api/stats", timeout=60).status_code >= 500
    finally:
        _docker("start", SERVER)

    assert client.get("/api/stats", timeout=60).status_code == 200


def test_the_password_is_not_logged(client) -> None:
    logs = _docker("logs", "e2e-shelfmark")
    assert "e2e/p@ss" not in logs
    assert "e2e%2Fp%40ss" not in logs
