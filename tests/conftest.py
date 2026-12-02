"""Shared test fixtures."""

from __future__ import annotations

import os
import queue
import subprocess
import sys
import threading
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from telethon.tl import types

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"

# Exact variables the application reads; removed so a developer shell never leaks in.
_APP_ENV_VARS = ("STATE_DIR", "LOG_LEVEL", "DISPLAY_TZ", "ADMIN_BOT_TOKEN")

# Valid defaults for the Phase 4 required values (D-102). The chat id is one no seeded test
# chat uses; tests/notify_support.py mirrors both.
TEST_BOT_TOKEN = "123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"
TEST_LEADS_CHAT_ID = -1007770000001


def _is_app_env_var(name: str) -> bool:
    return name.startswith(
        (
            "TG_",
            "RULES_",
            "INGEST_",
            "DEDUP_",
            "RAW_TEXT_",
            "NOTIFY_",
            "HEARTBEAT_",
            "DIGEST_",
        )
    ) or (name in _APP_ENV_VARS)


@pytest.fixture
def clean_env(monkeypatch):
    """Delete every application environment variable.

    Covers TG_*, RULES_*, INGEST_*, DEDUP_*, RAW_TEXT_*, NOTIFY_*, HEARTBEAT_*, DIGEST_*,
    STATE_DIR, LOG_LEVEL, DISPLAY_TZ and ADMIN_BOT_TOKEN.
    """
    for name in list(os.environ):
        if _is_app_env_var(name):
            monkeypatch.delenv(name, raising=False)
    return monkeypatch


@pytest.fixture
def service_env(clean_env):
    """A clean environment holding every required service value (credentials and chat ids)."""
    clean_env.setenv("TG_API_ID", "12345")
    clean_env.setenv("TG_API_HASH", "0123456789abcdef")
    clean_env.setenv("ADMIN_BOT_TOKEN", TEST_BOT_TOKEN)
    clean_env.setenv("NOTIFY_LEADS_CHAT_ID", str(TEST_LEADS_CHAT_ID))
    return clean_env


@pytest.fixture
def settings_factory(tmp_path):
    """Build a valid ``Settings`` without reading ``.env`` or the environment."""
    from shaitan.config import Settings

    def _factory(**overrides):
        params = {
            "tg_api_id": 12345,
            "tg_api_hash": "0123456789abcdef",
            "admin_bot_token": TEST_BOT_TOKEN,
            "notify_leads_chat_id": TEST_LEADS_CHAT_ID,
            "state_dir": tmp_path / "state",
        }
        params.update(overrides)
        return Settings(_env_file=None, **params)

    return _factory


@pytest.fixture
def child_env():
    """Factory for a subprocess environment: no app variables, ``src`` on PYTHONPATH."""

    def _child_env(**extra: str) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if not _is_app_env_var(k)}
        env["PYTHONPATH"] = str(SRC_DIR)
        env["PYTHONUTF8"] = "1"
        env.update(extra)
        return env

    return _child_env


_HOLDER_SCRIPT = """
import sys
from pathlib import Path
from shaitan.session import acquire_lock

lock = acquire_lock(Path(sys.argv[1]))
print("READY", flush=True)
for line in sys.stdin:
    command = line.strip()
    if command == "release":
        lock.release()
        print("RELEASED", flush=True)
    elif command == "exit":
        break
"""


class LockHolder:
    """A real child process holding the instance lock until told to let go."""

    def __init__(self, lock_path: Path, env: dict[str, str]) -> None:
        self.proc = subprocess.Popen(
            [sys.executable, "-c", _HOLDER_SCRIPT, str(lock_path)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        self._lines: queue.Queue[str] = queue.Queue()
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self) -> None:
        assert self.proc.stdout is not None
        try:
            for line in self.proc.stdout:
                self._lines.put(line.strip())
        except (OSError, ValueError):
            pass  # stream closed during teardown
        self._lines.put("")  # EOF marker

    def readline(self, timeout: float = 20.0) -> str:
        return self._lines.get(timeout=timeout)

    def wait_ready(self) -> None:
        got = self.readline()
        if got != "READY":
            stderr = self.proc.stderr.read() if self.proc.poll() is not None else ""
            raise AssertionError(f"lock holder did not become ready: {got!r} {stderr}")

    def send(self, command: str) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(command + "\n")
        self.proc.stdin.flush()

    def kill(self) -> None:
        self.proc.kill()
        self.proc.wait(timeout=20)

    def close(self) -> None:
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait(timeout=20)
        for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            if stream is not None:
                stream.close()


@pytest.fixture
def lock_holder(child_env):
    """Factory: ``lock_holder(path)`` returns a ready :class:`LockHolder`; cleaned up on teardown."""
    holders: list[LockHolder] = []

    def _start(lock_path: Path) -> LockHolder:
        holder = LockHolder(lock_path, child_env())
        holders.append(holder)
        holder.wait_ready()
        return holder

    yield _start
    for holder in holders:
        holder.close()


@pytest.fixture
def make_event():
    """Factory for objects shaped like a Telethon ``NewMessage`` event.

    Only the Telegram network boundary is faked: ``message.sender`` is a real
    ``telethon.tl.types.User``.
    """

    def _make_event(
        chat_id: int,
        message_id: int,
        text: str,
        *,
        sender_id: int | None = 111,
        first_name: str | None = "Ann",
        last_name: str | None = "Lee",
        username: str | None = "ann",
        date: datetime | None = None,
        out: bool = False,
        fwd_from: object | None = None,
        action: object | None = None,
        bot: bool = False,
    ) -> SimpleNamespace:
        if date is None:
            date = datetime(2026, 11, 23, 10, 0, 0, 123456, tzinfo=UTC)
        sender = types.User(
            id=sender_id if sender_id is not None else 0,
            first_name=first_name,
            last_name=last_name,
            username=username,
            bot=bot,
        )
        message = SimpleNamespace(
            id=message_id,
            date=date,
            message=text,
            sender=sender,
            out=out,
            fwd_from=fwd_from,
            action=action,
        )
        return SimpleNamespace(chat_id=chat_id, sender_id=sender_id, message=message)

    return _make_event
