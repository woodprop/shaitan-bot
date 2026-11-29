"""The single lead worker: the only task that writes lead rows (D-31, D-48).

``run_worker`` drains the in-memory queue fed by the NewMessage handler. For each
:class:`~shaitan.lead.items.IngestedMessage` it evaluates the rule engine once and sends
every match through the atomic accept gate under the shared write lock.

Failure policy: an exception while handling one item is logged with ids only and the loop
carries on, so one malformed message never stops the pipeline. Logs never carry message
text, snippets or raw text (D-44).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

import aiosqlite

from shaitan.lead import clock
from shaitan.lead.ids import new_lead_id
from shaitan.lead.items import WORKER_STOP, IngestedMessage
from shaitan.lead.store import NewLead, accept_match

logger = logging.getLogger("shaitan.lead.worker")


async def run_worker(
    conn: aiosqlite.Connection,
    engine: Any,
    queue: asyncio.Queue,
    settings: Any,
    lock: asyncio.Lock,
    *,
    now: Callable[[], datetime] | None = None,
) -> None:
    """Consume ``queue`` until :data:`WORKER_STOP` is received."""
    while True:
        item = await queue.get()
        try:
            if item is WORKER_STOP:
                return
            if isinstance(item, IngestedMessage):
                await process_message(conn, engine, item, settings, lock, now)
            else:
                logger.warning("unknown queue item type=%s", type(item).__name__)
        except Exception:
            chat_id = getattr(item, "chat_id", None)
            message_id = getattr(item, "message_id", None)
            logger.exception(
                "worker failed to process item chat_id=%s message_id=%s", chat_id, message_id
            )
        finally:
            queue.task_done()


async def process_message(
    conn: aiosqlite.Connection,
    engine: Any,
    item: IngestedMessage,
    settings: Any,
    lock: asyncio.Lock,
    now: Callable[[], datetime] | None = None,
) -> None:
    """Evaluate one message and run every match through the accept gate."""
    clock_now = now if now is not None else clock.now_utc
    niches = engine.niches_for_chat(item.chat_id)
    evaluation = engine.evaluate(item.text, niches)
    for match in evaluation.matches:
        current = clock_now()
        lead = NewLead(
            lead_id=new_lead_id(),
            niche_id=match.niche_id,
            rule_id=match.rule_id,
            rule_type=match.rule_type,
            chat_id=item.chat_id,
            message_id=item.message_id,
            sender_id=item.sender_id,
            sender_username=item.sender_username,
            sender_display_name=item.sender_display_name,
            chat_title=item.chat_title,
            message_ts=clock.format_ts(item.message_ts),
            created_at=clock.format_ts(current),
            pattern=match.pattern,
            snippet=match.snippet,
            raw_text=item.text,
        )
        cutoff = clock.format_ts(current - timedelta(seconds=settings.dedup_window_s))
        async with lock:
            outcome = await accept_match(conn, lead, cutoff=cutoff)
        if outcome == "lead":
            logger.info(
                "lead inserted lead_id=%s niche_id=%s rule_id=%s rule_type=%s "
                "chat_id=%s message_id=%s sender_cached=%d",
                lead.lead_id,
                lead.niche_id,
                lead.rule_id,
                lead.rule_type,
                lead.chat_id,
                lead.message_id,
                int(item.sender_cached),
            )
        else:
            logger.info(
                "match not stored outcome=%s niche_id=%s rule_id=%s chat_id=%s "
                "message_id=%s sender_cached=%d",
                outcome,
                lead.niche_id,
                lead.rule_id,
                lead.chat_id,
                lead.message_id,
                int(item.sender_cached),
            )
