"""Shared helpers for the lead pipeline tests (Phase 3).

Imported as ``import lead_support`` or ``from lead_support import ...``, the same way the
rules tests import ``rules_support``. Later plans extend this module.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import aiosqlite

from shaitan.db import (
    add_chat,
    add_keyword,
    add_niche,
    add_regex,
    add_stopword,
    map_chat_niche,
)
from shaitan.lead.items import IngestedMessage
from shaitan.lead.store import NewLead
from shaitan.rules import Engine
from shaitan.rules.load import make_sqlite_loader

CHAT = -1001234567890

# A fixed canonical 36-character id, the shape ``uuid.uuid7()`` produces.
LEAD_ID = "01938e6a-0000-7000-8000-000000000001"
MESSAGE_TS = "2026-11-29T10:00:00.000Z"
CREATED_AT = "2026-11-29T10:00:01.250Z"

# A second allowlisted chat and a worker clock reading used by the worker tests.
OTHER_CHAT = -1009876543210
NOW = datetime(2026, 11, 29, 12, 0, 0, tzinfo=UTC)

# A backreference plus two unbounded repeats: the rule lint rejects it, so the engine
# reports its id in ``skipped_regex_ids`` instead of compiling it.
UNLINTABLE_REGEX = r"(a)\1.*b.*c"


async def seed_basic(conn: aiosqlite.Connection, chat_id: int = CHAT) -> int:
    """Add a chat, the ``repair`` niche, its ``ремонт*`` keyword and the mapping.

    Returns the niche id. Every write commits, so the connection is idle on return.
    """
    await add_chat(conn, chat_id, "Test Chat", "testchat")
    niche_id = await add_niche(conn, "repair")
    await add_keyword(conn, niche_id, "ремонт*", "ремонт", True, False)
    await map_chat_niche(conn, chat_id, niche_id)
    return niche_id


def new_lead(niche_id: int, **overrides: Any) -> NewLead:
    """Build a :class:`NewLead` with fixed values; keyword overrides replace any field."""
    fields: dict[str, Any] = {
        "lead_id": LEAD_ID,
        "niche_id": niche_id,
        "rule_id": 1,
        "rule_type": "keyword",
        "chat_id": CHAT,
        "message_id": 1,
        "sender_id": 111,
        "sender_username": "ann",
        "sender_display_name": "Ann Lee",
        "chat_title": "Test Chat",
        "message_ts": MESSAGE_TS,
        "created_at": CREATED_AT,
        "pattern": "ремонт*",
        "snippet": "нужен ремонт квартиры",
        "raw_text": "Нужен ремонт квартиры!",
    }
    fields.update(overrides)
    return NewLead(**fields)


async def fetch_all(
    conn: aiosqlite.Connection, sql: str, params: tuple[Any, ...] = ()
) -> list[tuple[Any, ...]]:
    """Run one query and return every row as a plain tuple."""
    async with conn.execute(sql, params) as cur:
        return [tuple(row) for row in await cur.fetchall()]


async def build_engine(db_path: Any, settings: Any) -> Engine:
    """Build a rule engine over ``db_path`` with the configured text cap, already loaded."""
    loader = make_sqlite_loader(db_path, settings)
    return Engine(loader, await loader(), max_text_len=settings.rules_max_text_len)


def make_item(**overrides: Any) -> IngestedMessage:
    """Build an :class:`IngestedMessage`; keyword overrides replace any field."""
    fields: dict[str, Any] = {
        "chat_id": CHAT,
        "chat_title": "Test Chat",
        "message_id": 1,
        "sender_id": 111,
        "sender_username": "ann",
        "sender_display_name": "Ann Lee",
        "text": "Нужен ремонт квартиры",
        "message_ts": datetime.now(UTC),
        "sender_cached": True,
    }
    fields.update(overrides)
    return IngestedMessage(**fields)


def fixed_clock(moment: datetime) -> Callable[[], datetime]:
    """Return a zero-argument clock that always reports ``moment``."""
    return lambda: moment


async def seed_second_niche(
    conn: aiosqlite.Connection,
    chat_id: int = CHAT,
    name: str = "design",
    raw: str = "нужен",
    normalized: str = "нужен",
) -> int:
    """Add a second niche with one exact keyword, mapped to ``chat_id``; return its id."""
    niche_id = await add_niche(conn, name)
    await add_keyword(conn, niche_id, raw, normalized, False, False)
    await map_chat_niche(conn, chat_id, niche_id)
    return niche_id


async def seed_extra_keyword(
    conn: aiosqlite.Connection,
    niche_id: int,
    raw: str = "квартир*",
    normalized: str = "квартир",
    is_prefix: bool = True,
) -> int:
    """Add a further keyword to an existing niche (a second rule hit on the same message)."""
    return await add_keyword(conn, niche_id, raw, normalized, is_prefix, False)


async def seed_niche_stopword(
    conn: aiosqlite.Connection, niche_id: int, word: str = "срочно"
) -> int:
    """Add an exact niche-scoped stop-word."""
    return await add_stopword(conn, "niche", niche_id, word, word, False, False)


async def seed_global_stopword(conn: aiosqlite.Connection, word: str = "срочно") -> int:
    """Add an exact global stop-word."""
    return await add_stopword(conn, "global", None, word, word, False, False)


async def seed_extra_chat(
    conn: aiosqlite.Connection, chat_id: int = OTHER_CHAT, title: str = "Other Chat"
) -> None:
    """Allowlist one more chat without mapping it to any niche."""
    await add_chat(conn, chat_id, title, None)


async def seed_unlintable_regex(
    conn: aiosqlite.Connection, niche_id: int, pattern: str = UNLINTABLE_REGEX
) -> int:
    """Insert an unlintable backreference regex straight into the regexes table."""
    return await add_regex(conn, niche_id, pattern)
