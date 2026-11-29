"""Skeleton for the RED step."""

from __future__ import annotations

import asyncio
from typing import Any

import aiosqlite

from shaitan.lead.store import purge_raw_text


async def purge_once(
    conn: aiosqlite.Connection, settings: Any, lock: asyncio.Lock, *, now: Any = None
) -> int:
    return 0


async def run_purge(
    conn: aiosqlite.Connection,
    settings: Any,
    lock: asyncio.Lock,
    *,
    now: Any = None,
    sleep: Any = asyncio.sleep,
) -> None:
    return None


_ = purge_raw_text
