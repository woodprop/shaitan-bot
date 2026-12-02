"""Daily digest: aggregation, schedule, single catch-up and durable delivery (OPS-08, D-81..D-83).

:func:`collect_digest` aggregates the 24 hours ending at the send time into a
:class:`~shaitan.notify.digest_render.DigestData` (D-82): total leads, cards versus summaries,
leads per niche, every monitored chat (zero-lead chats included) with its lead count, message
count and silent mark, every rule that fired with its lead count, the suppressed counts from
``match_audit`` and the pending and failed delivery counts. Every query is read-only and
parameterized and none selects ``raw_text`` or ``snippet``, so the digest holds counts, chat
titles, niche names and rule patterns but never message text (D-82). The renderer
(:mod:`shaitan.notify.digest_render`) applies the top-10 rule cut and the remainder line (D-107),
so the data layer never drops a rule.

Counting caveat (D-99, C-12, D-109): per-chat message counts sum hourly buckets keyed by the first
13 characters of the receipt timestamp, so the hour containing the window start counts fully and
the figure may overcount by up to one hour at the window start. Lead, audit and delivery counts
use exact timestamps (window start inclusive, window end exclusive). The message figure counts
every non-own message that reached ingest, hygiene rejects included. The first digest after a
first start has a short history.

Schedule (D-81): :func:`digest_once` sends when :func:`~shaitan.notify.digest_render.is_due`
says no digest went out since the latest scheduled instant of ``digest_time`` in ``display_tz``.
``service_state['digest_last_sent_at']`` is the only memory: a downtime spanning several
scheduled instants gives exactly one catch-up digest at start, and the first ever start sends
one. Zero leads still produce a digest, because the digest also proves the service is alive.

Delivery (D-83 amended by D-108, user-approved, for the digest only): each send is one bounded
series of ``notify_alert_max_attempts`` calls through :func:`shaitan.notify.paced.send_bounded`.
A failed series does not drop the digest and does not touch the state. While the digest is still
due, :func:`run_digest` waits ``heartbeat_check_interval_s`` and starts a NEW bounded series,
indefinitely, until one succeeds; ``digest_last_sent_at`` advances only after every part was
delivered, so a delivered digest is never repeated. A restart while the digest is still due
starts a fresh series at once. The retry never blocks another task: every send shares the paced
destination bucket and the loop is its own task. Residual, accepted: a failure after part 1 of a
multi-part digest (more than 4096 characters and a destination that fails mid-digest) makes the
retry re-collect and re-send the whole digest, so part 1 can appear twice. Silence alerts and the
stop and startup notices keep D-83 unchanged: a bounded series, then dropped.

Logs carry counts, ids and exception classes with frames only, never message text (D-87).
``asyncio.CancelledError`` is never caught.
"""

from __future__ import annotations

import asyncio
import logging
import traceback
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, tzinfo
from enum import StrEnum
from pathlib import Path
from typing import Any

import aiosqlite

from shaitan.lead import clock
from shaitan.lead.clock import format_ts
from shaitan.lead.store import get_service_state, set_service_state
from shaitan.notify import digest_render, paced
from shaitan.notify.digest_render import ChatDigestRow, DigestData, RuleDigestRow
from shaitan.notify.errors import Sender

logger = logging.getLogger("shaitan.notify.digest")

STATE_KEY = "digest_last_sent_at"
POLL_S = 60
WINDOW = timedelta(hours=24)

_SELECT_TOTALS = (
    "SELECT COUNT(*), "
    "COALESCE(SUM(tg_delivery = 'card'), 0), "
    "COALESCE(SUM(tg_delivery = 'summary'), 0) "
    "FROM leads WHERE created_at >= ? AND created_at < ?"
)
_SELECT_BY_NICHE = (
    "SELECT n.name, COUNT(*) AS lead_count "
    "FROM leads AS l JOIN niches AS n ON n.id = l.niche_id "
    "WHERE l.created_at >= ? AND l.created_at < ? "
    "GROUP BY n.id ORDER BY lead_count DESC, n.name"
)
_SELECT_BY_CHAT = (
    "SELECT c.id, c.title, "
    "(SELECT COUNT(*) FROM leads AS l "
    " WHERE l.chat_id = c.id AND l.created_at >= ? AND l.created_at < ?) AS lead_count, "
    "(SELECT COALESCE(SUM(m.messages), 0) FROM chat_message_counts AS m "
    " WHERE m.chat_id = c.id AND m.hour_utc >= ? AND m.hour_utc <= ?), "
    "EXISTS (SELECT 1 FROM silence_alerts AS s WHERE s.chat_id = c.id) "
    "FROM chats AS c ORDER BY lead_count DESC, c.id"
)
_SELECT_RULES = (
    "SELECT rule_type, rule_id, MIN(pattern), COUNT(*) AS lead_count "
    "FROM leads WHERE created_at >= ? AND created_at < ? "
    "GROUP BY rule_type, rule_id ORDER BY lead_count DESC, rule_type, rule_id"
)
_SELECT_AUDIT = (
    "SELECT event_type, COUNT(*) FROM match_audit "
    "WHERE created_at >= ? AND created_at < ? "
    "AND event_type IN ('dedup_suppressed', 'vetoed', 'hygiene_filtered') "
    "GROUP BY event_type"
)
_SELECT_PENDING = (
    "SELECT COUNT(*) FROM leads WHERE tg_notified_at IS NULL AND tg_failed_at IS NULL"
)
_SELECT_FAILED = (
    "SELECT COUNT(*) FROM leads WHERE tg_failed_at >= ? AND tg_failed_at < ?"
)


class DigestOutcome(StrEnum):
    """What one :func:`digest_once` call did; lets the loop tell idle from undeliverable."""

    NOT_DUE = "not_due"
    SENT = "sent"
    FAILED = "failed"


def _frames(exc: BaseException) -> str:
    return " <- ".join(
        f"{Path(f.filename).name}:{f.lineno}:{f.name}"
        for f in reversed(traceback.extract_tb(exc.__traceback__))
    )


async def _one_int(conn: aiosqlite.Connection, sql: str, params: tuple[Any, ...] = ()) -> int:
    async with conn.execute(sql, params) as cur:
        row = await cur.fetchone()
    return 0 if row is None else int(row[0])


async def collect_digest(
    conn: aiosqlite.Connection,
    lock: asyncio.Lock,
    *,
    window_from: datetime,
    window_to: datetime,
) -> DigestData:
    """Aggregate ``[window_from, window_to)`` into the digest data, in one lock hold (D-82)."""
    start = format_ts(window_from)
    end = format_ts(window_to)
    window = (start, end)
    async with lock:
        async with conn.execute(_SELECT_TOTALS, window) as cur:
            totals = await cur.fetchone()
        async with conn.execute(_SELECT_BY_NICHE, window) as cur:
            niche_rows = await cur.fetchall()
        # Hour buckets are keyed by the first 13 characters of a timestamp (D-99).
        async with conn.execute(_SELECT_BY_CHAT, (*window, start[:13], end[:13])) as cur:
            chat_rows = await cur.fetchall()
        async with conn.execute(_SELECT_RULES, window) as cur:
            rule_rows = await cur.fetchall()
        async with conn.execute(_SELECT_AUDIT, window) as cur:
            audit = {str(row[0]): int(row[1]) for row in await cur.fetchall()}
        pending = await _one_int(conn, _SELECT_PENDING)
        failed = await _one_int(conn, _SELECT_FAILED, window)
    total, cards, summaries = (int(value) for value in (totals or (0, 0, 0)))
    return DigestData(
        window_from=window_from,
        window_to=window_to,
        total=total,
        cards=cards,
        summaries=summaries,
        by_niche=tuple((str(name), int(count)) for name, count in niche_rows),
        by_chat=tuple(
            ChatDigestRow(
                title=str(chat_id) if title is None or title == "" else str(title),
                leads=int(leads),
                messages=int(messages),
                silent=bool(silent),
            )
            for chat_id, title, leads, messages, silent in chat_rows
        ),
        rules=tuple(
            RuleDigestRow(str(rule_type), int(rule_id), str(pattern), int(count))
            for rule_type, rule_id, pattern, count in rule_rows
        ),
        dedup_suppressed=audit.get("dedup_suppressed", 0),
        vetoed=audit.get("vetoed", 0),
        hygiene_filtered=audit.get("hygiene_filtered", 0),
        pending=pending,
        failed=failed,
    )


async def _read_last_sent(conn: aiosqlite.Connection, lock: asyncio.Lock) -> datetime | None:
    async with lock:
        stored = await get_service_state(conn, STATE_KEY)
    if stored is None:
        return None
    try:
        return datetime.fromisoformat(stored)
    except ValueError:
        # An unreadable stamp is treated like a first start: one digest, then a clean stamp.
        logger.error("digest state unreadable, treating as first start")
        return None


async def digest_once(
    conn: aiosqlite.Connection,
    lock: asyncio.Lock,
    sender: Sender,
    settings: Any,
    *,
    tz: tzinfo,
    now: datetime,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> DigestOutcome:
    """Send the digest when it is due; advance the state only after every part was delivered.

    Returns :attr:`DigestOutcome.NOT_DUE` when nothing is due, :attr:`DigestOutcome.SENT` after
    a full delivery and :attr:`DigestOutcome.FAILED` when a bounded series for any part failed
    (D-108): the state is then untouched and the digest is still due.
    """
    last_sent = await _read_last_sent(conn, lock)
    if not digest_render.is_due(now, last_sent, settings.digest_time, tz):
        return DigestOutcome.NOT_DUE
    data = await collect_digest(conn, lock, window_from=now - WINDOW, window_to=now)
    parts = digest_render.render_digest(data, tz)
    sent = 0
    for part in parts:
        message_id = await paced.send_bounded(
            sender,
            settings.effective_admin_chat_id,
            part,
            kind="digest",
            max_attempts=settings.notify_alert_max_attempts,
            backoff_cap_s=settings.notify_backoff_max_s,
            sleep=sleep,
        )
        if message_id is None:
            logger.error("digest delivery failed parts_sent=%d", sent)
            return DigestOutcome.FAILED
        sent += 1
    async with lock:
        await set_service_state(conn, STATE_KEY, format_ts(now))
    logger.info("digest sent parts=%d leads=%d", sent, data.total)
    return DigestOutcome.SENT


async def run_digest(
    conn: aiosqlite.Connection,
    lock: asyncio.Lock,
    sender: Sender,
    settings: Any,
    *,
    tz: tzinfo,
    now: Callable[[], datetime] | None = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> None:
    """Check the schedule at once and then forever until cancelled (D-81, D-108).

    After a failed delivery (or a raising pass) the loop waits ``heartbeat_check_interval_s``;
    because the state was not advanced the next pass finds the digest still due and starts a new
    bounded series. After ``SENT`` or ``NOT_DUE`` it waits :data:`POLL_S`.
    """
    clock_now = now if now is not None else clock.now_utc
    while True:
        outcome: DigestOutcome | None = None
        try:
            outcome = await digest_once(
                conn, lock, sender, settings, tz=tz, now=clock_now(), sleep=sleep
            )
        except Exception as exc:  # noqa: BLE001 - a failed pass is retried, never fatal
            logger.error(
                "digest pass failed exc_type=%s frames=%s", type(exc).__name__, _frames(exc)
            )
        if outcome is None or outcome is DigestOutcome.FAILED:
            await sleep(settings.heartbeat_check_interval_s)
        else:
            await sleep(POLL_S)
