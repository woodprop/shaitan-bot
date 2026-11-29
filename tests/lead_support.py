"""Shared helpers for the lead pipeline tests (Phase 3).

Imported as ``import lead_support`` or ``from lead_support import ...``, the same way the
rules tests import ``rules_support``. Later plans extend this module.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import aiosqlite

from shaitan.db import add_chat, add_keyword, add_niche, map_chat_niche
from shaitan.lead.items import IngestedMessage
from shaitan.lead.store import NewLead
from shaitan.rules import Engine
from shaitan.rules.load import make_sqlite_loader

CHAT = -1001234567890

# A fixed canonical 36-character id, the shape ``uuid.uuid7()`` produces.
LEAD_ID = "01938e6a-0000-7000-8000-000000000001"
MESSAGE_TS = "2026-11-29T10:00:00.000Z"
CREATED_AT = "2026-11-29T10:00:01.250Z"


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
