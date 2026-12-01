"""Outbox delivery: one pending lead becomes one card (NOTIFY-01, NOTIFY-06, D-71).

:func:`notify_once` runs one pass: it reads the oldest pending leads, renders each as a card,
hands it to the injected :class:`~shaitan.notify.errors.Sender` and marks the lead. The
network call is made outside the write lock so ingest is never blocked by Bot API latency;
the read and each mark take the lock briefly (D-53, D-71). :func:`run_notifier` repeats the
pass on a wake event with a poll fallback.

A failing send never drops a lead: it stays pending, its attempt is counted and only the
exception class name is stored and logged (D-87). Tracer scope: no keyset cursor, no capped
niche exclusion, no retry classes and no backoff. Those arrive in plans 04-07 and 04-08.
A crash between Telegram's 200 OK and the committed mark can re-send one card (R-04-01).
"""

from __future__ import annotations

import asyncio
import logging
import traceback
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, tzinfo
from pathlib import Path
from typing import Any

import aiosqlite

from shaitan.lead import clock
from shaitan.lead.clock import format_ts
from shaitan.notify.card import CardView, render_card
from shaitan.notify.errors import Sender
from shaitan.notify.links import deep_link

logger = logging.getLogger("shaitan.notify.outbox")

# Number of pending leads one pass reads (D-71).
_BATCH_LIMIT = 50

_SELECT_PENDING = (
    "SELECT l.lead_id, l.niche_id, n.name, l.chat_id, c.username, l.message_id, "
    "l.sender_id, l.sender_username, l.sender_display_name, l.chat_title, l.message_ts, "
    "l.created_at, l.rule_type, l.rule_id, l.pattern, l.raw_text, l.tg_notify_attempts "
    "FROM leads AS l "
    "JOIN chats AS c ON c.id = l.chat_id "
    "JOIN niches AS n ON n.id = l.niche_id "
    "WHERE l.tg_notified_at IS NULL AND l.tg_failed_at IS NULL "
    "ORDER BY l.created_at, l.lead_id LIMIT ?"
)

_MARK_CARD_SENT = (
    "UPDATE leads SET tg_notified_at = ?, tg_message_id = ?, tg_delivery = 'card', "
    "tg_notify_attempts = tg_notify_attempts + 1, tg_maybe_sent = 0, tg_last_error = NULL "
    "WHERE lead_id = ? AND tg_notified_at IS NULL"
)

_RECORD_ATTEMPT = (
    "UPDATE leads SET tg_notify_attempts = tg_notify_attempts + 1, tg_last_error = ? "
    "WHERE lead_id = ? AND tg_notified_at IS NULL"
)


@dataclass(frozen=True, slots=True)
class PendingLead:
    """One undelivered lead joined with its niche name and chat username."""

    lead_id: str
    niche_id: int
    niche_name: str
    chat_id: int
    chat_username: str | None
    message_id: int
    sender_id: int
    sender_username: str | None
    sender_display_name: str
    chat_title: str
    message_ts: str
    created_at: str
    rule_type: str
    rule_id: int
    pattern: str
    raw_text: str | None
    attempts: int


async def fetch_pending(
    conn: aiosqlite.Connection, lock: asyncio.Lock, limit: int
) -> list[PendingLead]:
    """Return up to ``limit`` undelivered leads, oldest first (``created_at``, ``lead_id``)."""
    async with lock, conn.execute(_SELECT_PENDING, (limit,)) as cur:
        rows = await cur.fetchall()
    return [PendingLead(*row) for row in rows]


async def mark_card_sent(
    conn: aiosqlite.Connection, lead_id: str, *, sent_at: str, message_id: int
) -> bool:
    """Record a delivered card in one ``BEGIN IMMEDIATE`` transaction.

    Guarded by ``tg_notified_at IS NULL`` so a lead is marked at most once. The caller holds
    the write lock. Returns whether a row was updated.
    """
    await conn.execute("BEGIN IMMEDIATE")
    try:
        cur = await conn.execute(_MARK_CARD_SENT, (sent_at, message_id, lead_id))
        updated = cur.rowcount > 0
        await conn.commit()
        return updated
    except BaseException:
        if conn.in_transaction:
            await conn.rollback()
        raise


async def record_attempt(conn: aiosqlite.Connection, lead_id: str, *, error: str) -> None:
    """Count one failed send and store the exception class name, never message text.

    Own ``BEGIN IMMEDIATE`` transaction; the caller holds the write lock.
    """
    await conn.execute("BEGIN IMMEDIATE")
    try:
        await conn.execute(_RECORD_ATTEMPT, (error, lead_id))
        await conn.commit()
    except BaseException:
        if conn.in_transaction:
            await conn.rollback()
        raise


def _view(lead: PendingLead) -> CardView:
    return CardView(
        lead_id=lead.lead_id,
        niche_name=lead.niche_name,
        sender_id=lead.sender_id,
        sender_username=lead.sender_username,
        sender_display_name=lead.sender_display_name,
        chat_title=lead.chat_title,
        message_ts=datetime.fromisoformat(lead.message_ts),
        rule_type=lead.rule_type,
        rule_id=lead.rule_id,
        pattern=lead.pattern,
        raw_text=lead.raw_text,
        link=deep_link(lead.chat_id, lead.chat_username, lead.message_id),
    )


async def notify_once(
    conn: aiosqlite.Connection,
    lock: asyncio.Lock,
    sender: Sender,
    settings: Any,
    *,
    now: Callable[[], datetime] | None = None,
    tz: tzinfo = UTC,
) -> int:
    """Deliver pending leads in order and return how many cards were delivered.

    A send failure is logged (class name only), counted on the lead and ends the pass; it
    is never raised. ``asyncio.CancelledError`` is never caught.
    """
    clock_fn = now if now is not None else clock.now_utc
    delivered = 0
    for lead in await fetch_pending(conn, lock, _BATCH_LIMIT):
        text = render_card(_view(lead), tz)
        try:
            message_id = await sender.send_text(
                settings.notify_leads_chat_id, text, parse_html=True
            )
        except Exception as exc:  # noqa: BLE001 - a failed send is retried, never fatal
            error = type(exc).__name__
            logger.warning("send failed lead_id=%s error=%s", lead.lead_id, error)
            try:
                async with lock:
                    await record_attempt(conn, lead.lead_id, error=error)
            except Exception as db_exc:  # noqa: BLE001 - the lead stays pending either way
                logger.error(
                    "attempt record failed lead_id=%s exc_type=%s",
                    lead.lead_id,
                    type(db_exc).__name__,
                )
            return delivered
        async with lock:
            await mark_card_sent(
                conn, lead.lead_id, sent_at=format_ts(clock_fn()), message_id=message_id
            )
        delivered += 1
        logger.info(
            "card sent lead_id=%s niche_id=%s tg_message_id=%s attempts=%d",
            lead.lead_id,
            lead.niche_id,
            message_id,
            lead.attempts + 1,
        )
    return delivered


async def run_notifier(
    conn: aiosqlite.Connection,
    lock: asyncio.Lock,
    sender: Sender,
    settings: Any,
    wake: asyncio.Event,
    *,
    now: Callable[[], datetime] | None = None,
    tz: tzinfo = UTC,
) -> None:
    """Run :func:`notify_once` on every wake and at least every ``notify_poll_interval_s``.

    ``wake`` is cleared before each pass, so a set that lands during a pass triggers the
    next one immediately. A failing pass is logged (type and frames only) and the loop
    continues; cancellation is never caught.
    """
    while True:
        wake.clear()
        try:
            await notify_once(conn, lock, sender, settings, now=now, tz=tz)
        except Exception as exc:  # noqa: BLE001 - a failed pass is retried, never fatal
            frames = " <- ".join(
                f"{Path(f.filename).name}:{f.lineno}:{f.name}"
                for f in reversed(traceback.extract_tb(exc.__traceback__))
            )
            logger.error(
                "notifier pass failed exc_type=%s frames=%s", type(exc).__name__, frames
            )
        try:
            await asyncio.wait_for(wake.wait(), timeout=settings.notify_poll_interval_s)
        except TimeoutError:
            pass
