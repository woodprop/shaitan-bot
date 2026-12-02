"""End-to-end ``python -m shaitan.main --check`` through real subprocesses."""

from __future__ import annotations

import sqlite3
import subprocess
import sys

import pytest
from conftest import TEST_BOT_TOKEN, TEST_LEADS_CHAT_ID

from shaitan.db import SCHEMA_VERSION


@pytest.fixture
def run_check(tmp_path, child_env):
    def _run(**env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "shaitan.main", "--check"],
            cwd=tmp_path,  # no .env here, so a developer .env cannot leak in
            env=child_env(**env),
            capture_output=True,
            check=False,
            text=True,
            timeout=60,
        )

    return _run


def test_no_variables_exits_2_naming_every_required_value(run_check):
    result = run_check()
    assert result.returncode == 2
    assert result.stderr.startswith("Missing required environment value(s):")
    assert "TG_API_ID" in result.stderr
    assert "TG_API_HASH" in result.stderr
    assert "ADMIN_BOT_TOKEN" in result.stderr
    assert "NOTIFY_LEADS_CHAT_ID" in result.stderr
    assert "Traceback" not in result.stderr
    assert result.stdout == ""


def test_only_api_id_names_only_the_hash(run_check):
    result = run_check(TG_API_ID="12345")
    assert result.returncode == 2
    assert "TG_API_HASH" in result.stderr
    assert "TG_API_ID" not in result.stderr
    assert "Traceback" not in result.stderr


def test_valid_environment_creates_db_and_exits_0(run_check, tmp_path):
    state_dir = tmp_path / "state"
    result = run_check(
        TG_API_ID="12345",
        TG_API_HASH="0123456789abcdef",
        ADMIN_BOT_TOKEN=TEST_BOT_TOKEN,
        NOTIFY_LEADS_CHAT_ID=str(TEST_LEADS_CHAT_ID),
        STATE_DIR=str(state_dir),
    )
    assert result.returncode == 0, result.stderr
    assert "preflight ok" in result.stderr
    assert result.stdout == ""  # stdout is reserved for JSON records (D-14)
    assert "0123456789abcdef" not in result.stderr

    db_file = state_dir / "shaitan.db"
    assert db_file.exists()
    conn = sqlite3.connect(db_file)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    finally:
        conn.close()


def test_held_lock_exits_3_and_holder_survives(run_check, tmp_path, lock_holder):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    lock_path = state_dir / "shaitan.lock"
    holder = lock_holder(lock_path)

    result = run_check(
        TG_API_ID="12345",
        TG_API_HASH="0123456789abcdef",
        ADMIN_BOT_TOKEN=TEST_BOT_TOKEN,
        NOTIFY_LEADS_CHAT_ID=str(TEST_LEADS_CHAT_ID),
        STATE_DIR=str(state_dir),
    )

    assert result.returncode == 3
    assert "Another instance is holding the lock at" in result.stderr
    assert str(lock_path) in result.stderr
    assert "refusing to start." in result.stderr
    assert holder.proc.poll() is None
    assert not (
        state_dir / "shaitan.db"
    ).exists()  # refused before touching the database


def test_no_flag_runs_live_mode_and_validates_config_first(tmp_path, child_env):
    """Without --check the live service starts; a bad configuration still stops it at exit 2."""
    result = subprocess.run(
        [sys.executable, "-m", "shaitan.main"],
        cwd=tmp_path,
        env=child_env(),
        capture_output=True,
        check=False,
        text=True,
        timeout=60,
    )
    assert result.returncode == 2
    assert "TG_API_ID" in result.stderr
    assert "Traceback" not in result.stderr
    assert result.stdout == ""
