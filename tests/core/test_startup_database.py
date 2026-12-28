"""What starting the app does when it cannot use its database, in a process of its own."""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

_START = """
import os
exec(os.environ.get("BEFORE", ""))
from unittest.mock import patch
with patch("shelfmark.download.orchestrator.start"):
    import shelfmark.main as main
print("ACCOUNTS", main.user_db is not None)
"""


def _start(config_dir, **env):
    return subprocess.run(
        [sys.executable, "-c", _START],
        env={**os.environ, "CONFIG_DIR": str(config_dir), "LOG_ROOT": str(config_dir), **env},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def test_a_file_that_cannot_be_opened_turns_accounts_off(tmp_path):
    (tmp_path / "users.db").mkdir()

    started = _start(tmp_path)

    assert "ACCOUNTS False" in started.stdout, started.stderr


def test_a_damaged_file_stops_the_app(tmp_path):
    """Going on without accounts would open the app to everyone."""
    (tmp_path / "users.db").write_bytes(b"not a database " * 1000)

    started = _start(tmp_path)

    assert started.returncode != 0
    assert "ACCOUNTS" not in started.stdout
    assert "file is not a database" in started.stderr


def test_a_usable_folder_has_accounts(tmp_path):
    started = _start(tmp_path)

    assert "ACCOUNTS True" in started.stdout, started.stderr


def test_postgres_that_cannot_be_reached_stops_the_app(tmp_path):
    """Going on without accounts would open the app to everyone."""
    started = _start(
        tmp_path,
        DATABASE_URL="postgresql://app:s3cret@127.0.0.1:1/shelfmark",
        BEFORE="import shelfmark.core.postgres as p; p._STARTUP_TIMEOUT_SECONDS = 0",
    )

    assert started.returncode != 0
    assert "ACCOUNTS" not in started.stdout
    assert "Shelfmark cannot start without its database" in started.stderr
    assert "s3cret" not in started.stdout + started.stderr


@pytest.mark.skipif(not os.environ.get("SHELFMARK_TEST_POSTGRES"), reason="needs Postgres")
def test_an_empty_postgres_next_to_sqlite_data_names_the_copy_command(tmp_path):
    from tests.postgres import fresh_database_url

    url = fresh_database_url("startup")
    assert "copy_to_postgres" not in _start(tmp_path, DATABASE_URL=url).stdout

    (tmp_path / "users.db").touch()
    assert "copy_to_postgres" in _start(tmp_path, DATABASE_URL=url).stdout
