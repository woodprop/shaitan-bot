"""``chats silence``: the per-chat silence threshold command and ``db.set_chat_silence`` (D-98)."""

from __future__ import annotations

import sqlite3
import subprocess
import sys

import pytest

from shaitan.cli import main
from shaitan.db import DB_FILENAME, open_db, set_chat_silence

TG_ENV_VARS = ("TG_API_ID", "TG_API_HASH", "TG_ACCOUNT_PHONE")
RULE_ENV_VARS = ("RULES_MIN_KW_LEN", "RULES_MAX_REGEX_LEN", "RULES_MAX_TEXT_LEN")
CHAT = "-1001234567890"
CHAT_ID = int(CHAT)


@pytest.fixture
def state(tmp_path, monkeypatch):
    """Temp state dir; cwd is moved so a developer .env is never read; no TG creds."""
    for name in (*TG_ENV_VARS, *RULE_ENV_VARS):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("STATE_DIR", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    return tmp_path


def stored(state, chat_id: int = CHAT_ID):
    """Read the stored threshold straight from SQLite."""
    with sqlite3.connect(state / DB_FILENAME) as conn:
        rows = conn.execute(
            "SELECT silence_threshold_s FROM chats WHERE id = ?", (chat_id,)
        ).fetchall()
    assert len(rows) == 1
    return rows[0][0]


def add_chat(state, capsys):
    assert main(["chats", "add", CHAT, "--title", "X"]) == 0
    capsys.readouterr()


def test_set_seconds(state, capsys):
    add_chat(state, capsys)

    assert main(["chats", "silence", CHAT, "7200"]) == 0

    out = capsys.readouterr().out
    assert f"id={CHAT}" in out
    assert "threshold=7200" in out
    assert stored(state) == 7200


def test_off_and_default(state, capsys):
    add_chat(state, capsys)

    assert main(["chats", "silence", CHAT, "off"]) == 0
    assert "threshold=off" in capsys.readouterr().out
    assert stored(state) == 0

    assert main(["chats", "silence", CHAT, "OFF"]) == 0
    capsys.readouterr()
    assert stored(state) == 0

    assert main(["chats", "silence", CHAT, "7200"]) == 0
    assert main(["chats", "silence", CHAT, "default"]) == 0
    assert "threshold=default" in capsys.readouterr().out
    assert stored(state) is None


def test_boundary_values_60_accepted_and_59_rejected(state, capsys):
    add_chat(state, capsys)

    assert main(["chats", "silence", CHAT, "60"]) == 0
    assert stored(state) == 60
    assert main(["chats", "silence", CHAT, "31536000"]) == 0
    assert stored(state) == 31_536_000
    capsys.readouterr()

    assert main(["chats", "silence", CHAT, "59"]) == 2
    assert main(["chats", "silence", CHAT, "31536001"]) == 2
    assert stored(state) == 31_536_000


@pytest.mark.parametrize("value", ["59", "0", "-5", "abc", "1.5", "31536001", "", "１２３４"])
def test_malformed_values_exit_2(state, capsys, value):
    add_chat(state, capsys)

    assert main(["chats", "silence", CHAT, value]) == 2

    captured = capsys.readouterr()
    assert captured.err.startswith("error:") or "usage:" in captured.err
    assert "Traceback" not in captured.err
    assert stored(state) is None


def test_zero_points_to_off(state, capsys):
    add_chat(state, capsys)

    assert main(["chats", "silence", CHAT, "0"]) == 2

    assert "off" in capsys.readouterr().err


def test_unknown_chat_exit_2(state, capsys):
    assert main(["chats", "silence", "-1001", "off"]) == 2

    err = capsys.readouterr().err
    assert "chats add" in err
    assert err.startswith("error:")


def test_bad_chat_reference_exit_2(state, capsys):
    assert main(["chats", "silence", "abc", "off"]) == 2

    assert capsys.readouterr().err.startswith("error:")


def test_readd_keeps_the_threshold(state, capsys):
    add_chat(state, capsys)
    assert main(["chats", "silence", CHAT, "7200"]) == 0

    assert main(["chats", "add", CHAT, "--title", "Renamed"]) == 0

    assert stored(state) == 7200


def test_chats_list_keeps_four_columns(state, capsys):
    add_chat(state, capsys)
    assert main(["chats", "silence", CHAT, "7200"]) == 0
    capsys.readouterr()

    assert main(["chats", "list"]) == 0

    (row,) = capsys.readouterr().out.splitlines()
    assert len(row.split("\t")) == 4


def test_invalid_setting_is_named_without_traceback(state, capsys, monkeypatch):
    add_chat(state, capsys)
    monkeypatch.setenv("RULES_MIN_KW_LEN", "0")

    assert main(["chats", "silence", CHAT, "7200"]) == 2

    err = capsys.readouterr().err
    assert "RULES_MIN_KW_LEN" in err
    assert "Traceback" not in err
    assert "'0'" not in err
    assert stored(state) is None


def test_runs_as_a_module_without_credentials(tmp_path, child_env):
    env = child_env(STATE_DIR=str(tmp_path))
    assert not any(name in env for name in TG_ENV_VARS)

    def run(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "shaitan.cli", *args],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            encoding="utf-8",
            timeout=60,
            check=False,
        )

    missing = run("chats", "silence", CHAT, "off")
    assert (missing.returncode, missing.stdout) == (2, "")
    assert "chats add" in missing.stderr

    assert run("chats", "add", CHAT, "--title", "X").returncode == 0
    done = run("chats", "silence", CHAT, "off")
    assert done.returncode == 0
    assert "threshold=off" in done.stdout


async def test_db_set_chat_silence_reports_a_missing_chat(tmp_path):
    conn = await open_db(tmp_path / DB_FILENAME)
    try:
        assert await set_chat_silence(conn, CHAT_ID, 600) is False

        await conn.execute(
            "INSERT INTO chats (id, title, username, added_at) VALUES (?, 'X', NULL, 'a')",
            (CHAT_ID,),
        )
        await conn.commit()
        assert await set_chat_silence(conn, CHAT_ID, 600) is True
        assert not conn.in_transaction
        async with conn.execute(
            "SELECT silence_threshold_s FROM chats WHERE id = ?", (CHAT_ID,)
        ) as cur:
            assert await cur.fetchone() == (600,)
    finally:
        await conn.close()
