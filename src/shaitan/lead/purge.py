"""Raw-text retention: blank old message text, keep every lead row (DEDUP-05, D-39).

:func:`purge_once` runs one sweep under the shared write lock. :func:`run_purge` repeats it
forever: once at start, then after every ``raw_text_purge_interval_s``. The first sweep runs
immediately so a service that was down longer than one interval catches up at once.

A failing sweep is logged (exception type and traceback frames, never a value) and retried at
the next interval, because a dead purge loop would silently stop the retention promise.
Cancellation is never caught. Logs carry a row count only, never text (D-44, D-53).

The same sweep deletes hourly ``chat_message_counts`` rows older than
:data:`CHAT_MESSAGE_COUNTS_RETENTION_DAYS`; a failing prune is logged by exception class and
never hides the raw-text result (D-80).
"""

from __future__ import annotations

import asyncio
import logging
import traceback
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import aiosqlite

from shaitan.lead import clock
from shaitan.lead.clock import format_ts
from shaitan.lead.store import prune_chat_message_counts, purge_raw_text

logger = logging.getLogger("shaitan.lead.purge")

# Hourly per-chat message counts are kept this long, then pruned by the same sweep (D-80).
CHAT_MESSAGE_COUNTS_RETENTION_DAYS = 35


async def purge_once(
    conn: aiosqlite.Connection,
    settings: Any,
    lock: asyncio.Lock,
    *,
    now: Callable[[], datetime] | None = None,
) -> int:
    """Run one retention sweep under ``lock`` and return how many leads were purged."""
    now_dt = (now if now is not None else clock.now_utc)()
    cutoff = now_dt - timedelta(days=settings.raw_text_retention_days)
    async with lock:
        purged = await purge_raw_text(
            conn, now_iso=format_ts(now_dt), cutoff_iso=format_ts(cutoff)
        )
        counts_cutoff = now_dt - timedelta(days=CHAT_MESSAGE_COUNTS_RETENTION_DAYS)
        try:
            await prune_chat_message_counts(conn, cutoff_hour=format_ts(counts_cutoff)[:13])
        except Exception as exc:  # noqa: BLE001 - a prune fault must not hide the purge result
            logger.error("chat message counts prune failed exc_type=%s", type(exc).__name__)
    logger.info("raw text purged rows=%d", purged)
    return purged


async def run_purge(
    conn: aiosqlite.Connection,
    settings: Any,
    lock: asyncio.Lock,
    *,
    now: Callable[[], datetime] | None = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> None:
    """Sweep, sleep ``raw_text_purge_interval_s``, repeat until cancelled."""
    while True:
        try:
            await purge_once(conn, settings, lock, now=now)
        except Exception as exc:  # noqa: BLE001 - a failed sweep is retried, never fatal
            frames = " <- ".join(
                f"{Path(f.filename).name}:{f.lineno}:{f.name}"
                for f in reversed(traceback.extract_tb(exc.__traceback__))
            )
            logger.error(
                "raw text purge failed exc_type=%s frames=%s",
                type(exc).__name__,
                frames,
            )
        await sleep(settings.raw_text_purge_interval_s)
