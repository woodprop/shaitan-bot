"""Outbox delivery: one pending lead becomes one card (NOTIFY-01, NOTIFY-06, D-71, D-72).

:func:`notify_pass` runs one pass: it reads the oldest pending leads, renders each as a card,
hands it to the injected :class:`~shaitan.notify.errors.Sender` and marks the lead. The
network call is made outside the write lock so ingest is never blocked by Bot API latency;
the read, every mark, every attempt record and every failure record take the lock briefly in
their own ``BEGIN IMMEDIATE`` transaction (D-53, D-71). Waits are returned in
:class:`PassResult`, never slept inside the pass, so they are exact under test.

Delivery policy (D-72, D-73, D-90, D-91, D-92). A lead leaves the outbox only on a definite
success or on an explicit second permanent refusal; nothing else ever drops it:

* success: marked ``tg_notified_at`` before the next lead is attempted;
* 429 (:class:`RetryAfter`): wait ``retry_after`` plus jitter, same lead, not a failure;
* transient or unknown exception: full-jitter backoff, unlimited attempts; the possible
  duplicate is remembered in the sticky ``tg_maybe_sent`` flag until a definite success;
* permanent 400: resent once as plain text, then marked failed and skipped, row retained;
* destination error: every send pauses, no lead is failed, ingest is untouched.

``tg_last_error`` and the logs carry an error class only, never message text (D-87). A crash
between Telegram's 200 OK and the committed mark can re-send one card (accepted R-04-01).
"""

from __future__ import annotations

import asyncio
import logging
import random
import traceback
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, tzinfo
from pathlib import Path
from typing import Any

import aiosqlite

from shaitan.lead import clock
from shaitan.lead.clock import format_ts
from shaitan.notify.card import CardView, late_minutes, render_card, render_plain
from shaitan.notify.errors import (
    DestinationError,
    PermanentSendError,
    RetryAfter,
    Sender,
    TransientSendError,
)
from shaitan.notify.links import deep_link
from shaitan.notify.pacing import backoff_delay, retry_after_wait

logger = logging.getLogger("shaitan.notify.outbox")

# Number of pending leads one pass reads (D-71).
_BATCH_LIMIT = 50
# First backoff ceiling for a transient failure, in seconds (D-72).
_BACKOFF_BASE_S = 2.0
# Attempts to commit a mark after a send that succeeded (D-73).
_MARK_ATTEMPTS = 3
# Wait before the next pass when a mark could not be committed, in seconds.
_MARK_FAILED_WAIT_S = 2.0

_SELECT_PENDING = (
    "SELECT l.lead_id, l.niche_id, n.name, l.chat_id, c.username, l.message_id, "
    "l.sender_id, l.sender_username, l.sender_display_name, l.chat_title, l.message_ts, "
    "l.created_at, l.rule_type, l.rule_id, l.pattern, l.raw_text, l.tg_notify_attempts, "
    "l.tg_maybe_sent "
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
    "UPDATE leads SET tg_notify_attempts = tg_notify_attempts + 1, tg_last_error = ?, "
    "tg_maybe_sent = CASE WHEN ? THEN 1 ELSE tg_maybe_sent END "
    "WHERE lead_id = ? AND tg_notified_at IS NULL"
)

_MARK_FAILED = (
    "UPDATE leads SET tg_failed_at = ?, tg_last_error = ?, "
    "tg_notify_attempts = tg_notify_attempts + 1 "
    "WHERE lead_id = ? AND tg_notified_at IS NULL"
)

_COUNT_PENDING = (
    "SELECT COUNT(*) FROM leads WHERE tg_notified_at IS NULL AND tg_failed_at IS NULL"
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
    maybe_sent: int


@dataclass(frozen=True, slots=True)
class PassResult:
    """Outcome of one pass: cards delivered, seconds to wait before the next pass, pause flag."""

    sent: int
    wait_s: float | None
    paused: bool


@dataclass(slots=True)
class NotifierState:
    """Mutable delivery state carried between passes (D-72, D-90)."""

    consecutive_failures: int = 0
    paused: bool = False
    critical_logged: bool = False


@dataclass(frozen=True, slots=True)
class _Sent:
    """A definite success: the Bot API message id."""

    message_id: int


@dataclass(frozen=True, slots=True)
class _Retry:
    """The pass must end and wait ``wait_s`` before the same lead is attempted again."""

    wait_s: float


@dataclass(frozen=True, slots=True)
class _Rejected:
    """Telegram refused the message itself (a permanent 400)."""

    reason: str


async def fetch_pending(
    conn: aiosqlite.Connection, lock: asyncio.Lock, limit: int
) -> list[PendingLead]:
    """Return up to ``limit`` undelivered leads, oldest first (``created_at``, ``lead_id``)."""
    async with lock, conn.execute(_SELECT_PENDING, (limit,)) as cur:
        rows = await cur.fetchall()
    return [PendingLead(*row) for row in rows]


async def count_pending(conn: aiosqlite.Connection, lock: asyncio.Lock) -> int:
    """Count leads that are neither delivered nor failed."""
    async with lock, conn.execute(_COUNT_PENDING) as cur:
        row = await cur.fetchone()
    return int(row[0]) if row is not None else 0


async def _run_update(conn: aiosqlite.Connection, sql: str, params: tuple[Any, ...]) -> bool:
    """Run one UPDATE in its own ``BEGIN IMMEDIATE`` transaction; return whether a row changed.

    The caller holds the write lock.
    """
    await conn.execute("BEGIN IMMEDIATE")
    try:
        cur = await conn.execute(sql, params)
        updated = cur.rowcount > 0
        await conn.commit()
        return updated
    except BaseException:
        if conn.in_transaction:
            await conn.rollback()
        raise


async def mark_card_sent(
    conn: aiosqlite.Connection, lead_id: str, *, sent_at: str, message_id: int
) -> bool:
    """Record a delivered card; clears the ambiguity flag and last error (D-92).

    Guarded by ``tg_notified_at IS NULL`` so a lead is marked at most once. The caller holds
    the write lock. Returns whether a row was updated.
    """
    return await _run_update(conn, _MARK_CARD_SENT, (sent_at, message_id, lead_id))


async def record_attempt(
    conn: aiosqlite.Connection, lead_id: str, *, error: str, maybe_sent: bool
) -> None:
    """Count one send call and store the error class, never message text (D-91).

    ``maybe_sent`` sets the sticky ambiguity flag; it is never cleared here, only by a
    definite success. The caller holds the write lock.
    """
    await _run_update(conn, _RECORD_ATTEMPT, (error, 1 if maybe_sent else 0, lead_id))


async def mark_failed(
    conn: aiosqlite.Connection, lead_id: str, *, error: str, failed_at: str
) -> None:
    """Mark a lead as permanently undeliverable; the row is retained (D-72).

    The caller holds the write lock.
    """
    await _run_update(conn, _MARK_FAILED, (failed_at, error, lead_id))


def _frames(exc: BaseException) -> str:
    """The ``file:line:function`` frames of ``exc``, innermost first; never its text."""
    return " <- ".join(
        f"{Path(f.filename).name}:{f.lineno}:{f.name}"
        for f in reversed(traceback.extract_tb(exc.__traceback__))
    )


def _view(lead: PendingLead, late: int | None) -> CardView:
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
        late_minutes=late,
        maybe_duplicate=bool(lead.maybe_sent),
    )


async def _record(
    conn: aiosqlite.Connection,
    lock: asyncio.Lock,
    lead: PendingLead,
    *,
    error: str,
    maybe_sent: bool,
) -> None:
    """Record a failed send; a database failure here is logged and the lead stays pending."""
    try:
        async with lock:
            await record_attempt(conn, lead.lead_id, error=error, maybe_sent=maybe_sent)
    except Exception as db_exc:  # noqa: BLE001 - the lead stays pending either way
        logger.error(
            "attempt record failed lead_id=%s exc_type=%s",
            lead.lead_id,
            type(db_exc).__name__,
        )


async def _attempt(
    conn: aiosqlite.Connection,
    lock: asyncio.Lock,
    sender: Sender,
    settings: Any,
    state: NotifierState,
    lead: PendingLead,
    text: str,
    *,
    parse_html: bool,
    rand: Callable[[], float],
) -> _Sent | _Retry | _Rejected:
    """Make one send call outside the lock and turn every outcome into a policy step.

    A refusal of the plain-text resend (``parse_html`` false) is not recorded here: the caller
    marks the lead failed, and that write counts the attempt.
    """
    try:
        message_id = await sender.send_text(
            settings.notify_leads_chat_id, text, parse_html=parse_html
        )
    except RetryAfter as exc:
        await _record(conn, lock, lead, error="retry_after", maybe_sent=False)
        wait = retry_after_wait(exc.retry_after_s, rand())
        logger.info(
            "rate limited lead_id=%s retry_after=%.1f retry_in=%.1f",
            lead.lead_id,
            exc.retry_after_s,
            wait,
        )
        return _Retry(wait)
    except PermanentSendError as exc:
        if parse_html:
            await _record(conn, lock, lead, error=exc.reason, maybe_sent=False)
        logger.warning("send rejected lead_id=%s error=%s", lead.lead_id, exc.reason)
        return _Rejected(exc.reason)
    except DestinationError as exc:
        await _record(conn, lock, lead, error=exc.reason, maybe_sent=False)
        state.paused = True
        if not state.critical_logged:
            state.critical_logged = True
            logger.critical(
                "destination unusable chat_id=%s error=%s migrate_to=%s",
                settings.notify_leads_chat_id,
                exc.reason,
                exc.migrate_to,
            )
        return _Retry(float(settings.notify_backoff_max_s))
    except TransientSendError as exc:
        return await _transient(conn, lock, settings, state, lead, exc.reason, exc.ambiguous, rand)
    except Exception as exc:  # noqa: BLE001 - an unknown failure is transient, never fatal
        return await _transient(
            conn, lock, settings, state, lead, type(exc).__name__, True, rand
        )
    return _Sent(message_id)


async def _transient(
    conn: aiosqlite.Connection,
    lock: asyncio.Lock,
    settings: Any,
    state: NotifierState,
    lead: PendingLead,
    error: str,
    ambiguous: bool,
    rand: Callable[[], float],
) -> _Retry:
    await _record(conn, lock, lead, error=error, maybe_sent=ambiguous)
    state.consecutive_failures += 1
    wait = backoff_delay(
        state.consecutive_failures,
        base_s=_BACKOFF_BASE_S,
        cap_s=float(settings.notify_backoff_max_s),
        rand=rand(),
    )
    logger.warning("send failed lead_id=%s error=%s retry_in=%.1f", lead.lead_id, error, wait)
    return _Retry(wait)


async def _commit_mark(
    conn: aiosqlite.Connection,
    lock: asyncio.Lock,
    lead: PendingLead,
    *,
    sent_at: str,
    message_id: int,
) -> bool:
    """Commit the mark of a delivered card, retrying up to three times (D-73).

    Returns false when every attempt failed; the lead then stays pending with the ambiguity
    flag set, so it is re-sent later with the duplicate line (accepted residual R-04-01).
    """
    last = ""
    for attempt in range(1, _MARK_ATTEMPTS + 1):
        try:
            async with lock:
                await mark_card_sent(conn, lead.lead_id, sent_at=sent_at, message_id=message_id)
        except Exception as exc:  # noqa: BLE001 - a failed mark is retried, never fatal
            logger.error(
                "mark failed lead_id=%s niche_id=%s attempt=%d exc_type=%s",
                lead.lead_id,
                lead.niche_id,
                attempt,
                type(exc).__name__,
            )
            last = type(exc).__name__
        else:
            return True
    await _record(conn, lock, lead, error=last, maybe_sent=True)
    return False


async def _probe_destinations(sender: Sender, settings: Any, state: NotifierState) -> bool:
    """Check the token and every destination read-only; resume delivery when they answer (D-100).

    Never sends a card. A failed probe is logged once at WARNING with the error class and keeps
    the pause; the CRITICAL record of the episode is not repeated (D-65).
    """
    chat_ids = list(
        dict.fromkeys([settings.notify_leads_chat_id, settings.effective_admin_chat_id])
    )
    try:
        await sender.probe(chat_ids)
    except Exception as exc:  # noqa: BLE001 - any probe failure keeps the pause
        error = getattr(exc, "reason", None) or type(exc).__name__
        logger.warning(
            "destination probe failed chat_id=%s error=%s", settings.notify_leads_chat_id, error
        )
        return False
    state.paused = False
    state.critical_logged = False
    logger.info("destination recovered chat_id=%s", settings.notify_leads_chat_id)
    return True


async def notify_pass(
    conn: aiosqlite.Connection,
    lock: asyncio.Lock,
    sender: Sender,
    settings: Any,
    state: NotifierState,
    *,
    now: Callable[[], datetime] | None = None,
    tz: tzinfo = UTC,
    rand: Callable[[], float] = random.random,
    stop: asyncio.Event | None = None,
) -> PassResult:
    """Deliver pending leads in strict ``(created_at, lead_id)`` order (D-71, D-72).

    Returns when the outbox is empty, on the first outcome that needs a wait (the lead stays
    at the head of the line) or when ``stop`` is set between two leads. A send already on the
    wire always completes and is marked. ``asyncio.CancelledError`` is never caught.
    """
    clock_fn = now if now is not None else clock.now_utc
    sent = 0
    if state.paused and not await _probe_destinations(sender, settings, state):
        return PassResult(0, float(settings.notify_backoff_max_s), True)
    while True:
        batch = await fetch_pending(conn, lock, _BATCH_LIMIT)
        if not batch:
            return PassResult(sent, None, state.paused)
        for lead in batch:
            if stop is not None and stop.is_set():
                return PassResult(sent, None, state.paused)
            started = clock_fn()
            delay_s = (started - datetime.fromisoformat(lead.created_at)).total_seconds()
            view = _view(lead, late_minutes(delay_s, settings.notify_late_after_s))
            step = await _attempt(
                conn,
                lock,
                sender,
                settings,
                state,
                lead,
                render_card(view, tz),
                parse_html=True,
                rand=rand,
            )
            if isinstance(step, _Rejected):
                # D-72: one immediate plain-text resend, cut to 4000 units, no parse mode.
                step = await _attempt(
                    conn,
                    lock,
                    sender,
                    settings,
                    state,
                    lead,
                    render_plain(view, tz),
                    parse_html=False,
                    rand=rand,
                )
            if isinstance(step, _Rejected):
                try:
                    async with lock:
                        await mark_failed(
                            conn, lead.lead_id, error=step.reason, failed_at=format_ts(clock_fn())
                        )
                except Exception as db_exc:  # noqa: BLE001 - the lead stays pending either way
                    logger.error(
                        "failure record failed lead_id=%s exc_type=%s",
                        lead.lead_id,
                        type(db_exc).__name__,
                    )
                    return PassResult(sent, _MARK_FAILED_WAIT_S, state.paused)
                logger.error(
                    "lead undeliverable lead_id=%s niche_id=%s error=%s",
                    lead.lead_id,
                    lead.niche_id,
                    step.reason,
                )
                continue
            if isinstance(step, _Retry):
                return PassResult(sent, step.wait_s, state.paused)
            if not await _commit_mark(
                conn,
                lock,
                lead,
                sent_at=format_ts(clock_fn()),
                message_id=step.message_id,
            ):
                return PassResult(sent, _MARK_FAILED_WAIT_S, state.paused)
            sent += 1
            state.consecutive_failures = 0
            logger.info(
                "card sent lead_id=%s niche_id=%s tg_message_id=%s attempts=%d delay_ms=%d",
                lead.lead_id,
                lead.niche_id,
                step.message_id,
                lead.attempts + 1,
                int(delay_s * 1000),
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
    """Run one pass with a throwaway state and return how many cards were delivered."""
    result = await notify_pass(conn, lock, sender, settings, NotifierState(), now=now, tz=tz)
    return result.sent


async def _race(
    first: Awaitable[object], stop: asyncio.Event | None, timeout: float | None = None
) -> None:
    """Wait for ``first``, for ``stop`` or for ``timeout`` seconds, whichever comes first."""
    tasks: list[asyncio.Future[object]] = [asyncio.ensure_future(first)]
    if stop is not None:
        tasks.append(asyncio.ensure_future(stop.wait()))
    try:
        await asyncio.wait(tasks, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def run_notifier(
    conn: aiosqlite.Connection,
    lock: asyncio.Lock,
    sender: Sender,
    settings: Any,
    wake: asyncio.Event,
    *,
    stop: asyncio.Event | None = None,
    now: Callable[[], datetime] | None = None,
    tz: tzinfo = UTC,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    rand: Callable[[], float] = random.random,
) -> None:
    """Deliver cards until ``stop`` is set (D-71, D-86).

    ``wake`` is cleared before each pass, so a set that lands during a pass triggers the next
    one immediately. When a pass returns a wait (a backoff, a 429 or a destination pause) the
    loop sleeps it out and deliberately ignores ``wake``, so a new lead never cuts a wait
    short; otherwise it waits on ``wake``, ``stop`` or ``notify_poll_interval_s``. Setting
    ``stop`` ends the loop after the pass in flight: a send on the wire completes and is
    marked. A failing pass is logged (type and frames only, never the exception text) and the
    loop waits one poll interval; cancellation is never caught.
    """
    state = NotifierState()
    poll_s = float(settings.notify_poll_interval_s)
    while stop is None or not stop.is_set():
        wake.clear()
        wait_s: float | None
        try:
            result = await notify_pass(
                conn, lock, sender, settings, state, now=now, tz=tz, rand=rand, stop=stop
            )
            wait_s = result.wait_s
        except Exception as exc:  # noqa: BLE001 - a failed pass is retried, never fatal
            logger.error(
                "notifier pass failed exc_type=%s frames=%s", type(exc).__name__, _frames(exc)
            )
            wait_s = poll_s
        if wait_s is not None:
            await _race(sleep(wait_s), stop)
        else:
            await _race(wake.wait(), stop, timeout=poll_s)
