"""Shared fakes and helpers for the notifier tests (Phase 4).

Imported as ``from notify_support import ...``, the same way the lead tests import
``lead_support``. :func:`make_settings` builds a real ``Settings`` (plan 04-04).
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import aiosqlite
from lead_support import new_lead, seed_basic

from shaitan.config import Settings
from shaitan.db import DB_FILENAME
from shaitan.lead.store import accept_match, open_writer

# These two mirror tests/conftest.py (TEST_BOT_TOKEN, TEST_LEADS_CHAT_ID).
TEST_BOT_TOKEN = "123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"
TEST_LEADS_CHAT_ID = -1007770000001
LEADS_CHAT = TEST_LEADS_CHAT_ID

# Before every lead the helpers create, so the accept gate's prune deletes nothing.
_NO_PRUNE_CUTOFF = "2000-01-01T00:00:00.000Z"


@dataclass(frozen=True, slots=True)
class SentCall:
    """One ``send_text`` call as the fake sender received it."""

    chat_id: int
    text: str
    parse_html: bool
    disable_preview: bool


class FakeSender:
    """A ``Sender`` that records calls and replays scripted outcomes.

    ``outcomes`` is consumed one entry per ``send_text`` call: an ``int`` is returned as the
    message id, an ``Exception`` instance is raised. Once the list is empty ids count up from
    ``first_id``. When ``lock`` is given, every call records whether it was held.
    """

    def __init__(
        self,
        outcomes: Sequence[int | Exception] | None = None,
        *,
        lock: asyncio.Lock | None = None,
        first_id: int = 1000,
    ) -> None:
        self.outcomes: list[int | Exception] = list(outcomes or [])
        self.calls: list[SentCall] = []
        self.lock = lock
        self.lock_held_during_send: list[bool] = []
        self.probe_calls: list[tuple[int, ...]] = []
        self.probe_outcomes: list[Exception | None] = []
        self.closed = False
        self._next_id = first_id

    async def send_text(
        self,
        chat_id: int,
        text: str,
        *,
        parse_html: bool = True,
        disable_preview: bool = True,
    ) -> int:
        self.calls.append(SentCall(chat_id, text, parse_html, disable_preview))
        if self.lock is not None:
            self.lock_held_during_send.append(self.lock.locked())
        await asyncio.sleep(0)
        if self.outcomes:
            outcome = self.outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome
        message_id = self._next_id
        self._next_id += 1
        return message_id

    async def probe(self, chat_ids: Sequence[int]) -> None:
        self.probe_calls.append(tuple(chat_ids))
        if self.probe_outcomes:
            outcome = self.probe_outcomes.pop(0)
            if outcome is not None:
                raise outcome

    async def aclose(self) -> None:
        self.closed = True


@dataclass
class FakeClock:
    """A controllable wall clock and monotonic clock; ``sleep`` advances both."""

    utc: datetime = field(default_factory=lambda: datetime(2026, 11, 30, 12, 0, 0, tzinfo=UTC))
    mono: float = 1000.0
    sleeps: list[float] = field(default_factory=list)

    def now(self) -> datetime:
        return self.utc

    def monotonic(self) -> float:
        return self.mono

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.utc += timedelta(seconds=seconds)
        self.mono += seconds


def make_settings(tmp_path: Path, **overrides: Any) -> Settings:
    """Build a real ``Settings`` for notifier tests; keyword overrides are applied last."""
    values: dict[str, Any] = {
        "tg_api_id": 12345,
        "tg_api_hash": "0123456789abcdef",
        "admin_bot_token": TEST_BOT_TOKEN,
        "notify_leads_chat_id": TEST_LEADS_CHAT_ID,
        "state_dir": tmp_path,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


async def seed_pending_lead(
    conn: aiosqlite.Connection, niche_id: int, n: int = 1, **overrides: Any
) -> str:
    """Insert one pending lead through ``accept_match`` and return its lead id.

    ``n`` derives a unique ``lead_id``, ``sender_id`` and ``message_id``; keyword overrides
    replace any ``NewLead`` field.
    """
    fields: dict[str, Any] = {
        "lead_id": f"01938e6a-0000-7000-8000-{n:012d}",
        "sender_id": 1000 + n,
        "message_id": n,
    }
    fields.update(overrides)
    lead = new_lead(niche_id, **fields)
    outcome = await accept_match(conn, lead, cutoff=_NO_PRUNE_CUTOFF)
    assert outcome == "lead", outcome
    return lead.lead_id


async def open_notify_db(
    tmp_path: Path,
) -> tuple[aiosqlite.Connection, int, asyncio.Lock]:
    """Open a writer connection seeded with one chat and niche; return ``(conn, niche_id, lock)``."""
    conn = await open_writer(tmp_path / DB_FILENAME)
    try:
        niche_id = await seed_basic(conn)
    except BaseException:
        await conn.close()
        raise
    return conn, niche_id, asyncio.Lock()
