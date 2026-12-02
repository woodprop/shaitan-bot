"""Outbox delivery: one pending lead becomes one card (NOTIFY-01, NOTIFY-05, NOTIFY-06, D-71..D-96).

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

Burst control (D-75, D-89, D-96). Each niche gets at most ``notify_burst_max_cards`` cards per
window. Selection walks a ``(created_at, lead_id)`` keyset cursor and removes capped and
collapsing niches in SQL, so a flood in one niche never delays or starves another. The waiting
leads of a capped niche stay pending (never failed); once the window frees, one summary covers
them. The summary snapshot and its mark share one predicate (niche, still pending, ``created_at``
and ``rowid`` at or before the snapshot maximum), so a lead committed during the summary's
network call is never marked as summarized. Burst state is in memory and restarts empty.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import time
import traceback
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, tzinfo
from pathlib import Path
from typing import Any, NamedTuple

import aiosqlite

from shaitan.lead import clock
from shaitan.lead.clock import format_ts
from shaitan.notify.burst import BurstTracker
from shaitan.notify.card import (
    CardView,
    SummaryLine,
    SummaryView,
    late_minutes,
    render_card,
    render_plain,
    render_summary,
    render_summary_plain,
)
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
    "AND l.niche_id NOT IN (SELECT value FROM json_each(?)) "
    "AND (l.created_at, l.lead_id) > (?, ?) "
    "ORDER BY l.created_at, l.lead_id LIMIT ?"
)

_HAS_PENDING = (
    "SELECT EXISTS(SELECT 1 FROM leads WHERE niche_id = ? "
    "AND tg_notified_at IS NULL AND tg_failed_at IS NULL)"
)

# The summary snapshot: one aggregate and one line query on the same predicate (D-96).
_SNAPSHOT_TOTALS = (
    "SELECT COUNT(*), MIN(created_at), MAX(created_at), MAX(rowid), "
    "(SELECT name FROM niches WHERE id = ?) "
    "FROM leads WHERE niche_id = ? AND tg_notified_at IS NULL AND tg_failed_at IS NULL"
)

_SNAPSHOT_LINES = (
    "SELECT l.sender_display_name, l.sender_id, l.chat_title, l.chat_id, c.username, "
    "l.message_id "
    "FROM leads AS l "
    "JOIN chats AS c ON c.id = l.chat_id "
    "JOIN niches AS n ON n.id = l.niche_id "
    "WHERE l.niche_id = ? AND l.tg_notified_at IS NULL AND l.tg_failed_at IS NULL "
    "ORDER BY l.created_at, l.lead_id LIMIT ?"
)

# Marking uses the snapshot predicate plus the two maxima. ``rowid`` closes the hole of a lead
# committed in the same millisecond as the snapshot maximum: leads are never deleted, so rowids
# only grow (VACUUM, which can renumber them, is never run while a summary is in flight).
_MARK_SUMMARY_SENT = (
    "UPDATE leads SET tg_notified_at = ?, tg_message_id = ?, tg_delivery = 'summary', "
    "tg_notify_attempts = tg_notify_attempts + 1, tg_maybe_sent = 0, tg_last_error = NULL "
    "WHERE niche_id = ? AND tg_notified_at IS NULL AND tg_failed_at IS NULL "
    "AND created_at <= ? AND rowid <= ?"
)

_MARK_SUMMARY_FAILED = (
    "UPDATE leads SET tg_failed_at = ?, tg_last_error = ?, "
    "tg_notify_attempts = tg_notify_attempts + 1 "
    "WHERE niche_id = ? AND tg_notified_at IS NULL AND tg_failed_at IS NULL "
    "AND created_at <= ? AND rowid <= ?"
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
    """Outcome of one pass: cards delivered, seconds to wait before the next pass, pause flag.

    ``wake_in_s`` is the idle hint: when the pass ends without a wait, the seconds until a
    collapsing niche's summary is ready (``None`` when no niche is collapsing, D-71, D-75).
    """

    sent: int
    wait_s: float | None
    paused: bool
    wake_in_s: float | None = None


@dataclass(slots=True)
class NotifierState:
    """Mutable delivery state carried between passes (D-72, D-86, D-90).

    ``burst`` is the in-memory per-niche window; ``None`` disables burst control (``notify_once``
    and the plain tests). ``summary_maybe_sent`` remembers per niche that a summary request may
    have reached Telegram, so its retry carries the duplicate line.
    """

    consecutive_failures: int = 0
    paused: bool = False
    critical_logged: bool = False
    burst: BurstTracker | None = None
    summary_maybe_sent: dict[int, bool] = field(default_factory=dict)

    @classmethod
    def for_settings(cls, settings: Any) -> NotifierState:
        """A fresh state whose burst tracker follows the configured cap and window (D-75)."""
        return cls(
            burst=BurstTracker(
                int(settings.notify_burst_max_cards), float(settings.notify_burst_window_s)
            )
        )


class SummaryRow(NamedTuple):
    """One line of a summary snapshot; carries no message body (D-76)."""

    display_name: str
    chat_title: str
    chat_id: int
    chat_username: str | None
    message_id: int


@dataclass(frozen=True, slots=True)
class SummarySnapshot:
    """What one niche's summary describes and exactly which rows its mark may touch (D-96)."""

    niche_name: str
    total: int
    oldest_created_at: str
    cutoff_created_at: str
    cutoff_rowid: int
    lines: tuple[SummaryRow, ...]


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
    conn: aiosqlite.Connection,
    lock: asyncio.Lock,
    limit: int,
    *,
    after: tuple[str, str] = ("", ""),
    exclude: frozenset[int] = frozenset(),
) -> list[PendingLead]:
    """Return up to ``limit`` undelivered leads after the ``after`` cursor, oldest first.

    Ordered by ``(created_at, lead_id)``; ``after`` is the ``(created_at, lead_id)`` of the last
    lead already seen, so a pass never reads a row twice. Leads of the niches in ``exclude`` are
    removed in SQL (D-89); the set travels as one JSON array parameter, never as built SQL.
    """
    params = (json.dumps(sorted(exclude)), after[0], after[1], limit)
    async with lock, conn.execute(_SELECT_PENDING, params) as cur:
        rows = await cur.fetchall()
    return [PendingLead(*row) for row in rows]


async def has_pending(conn: aiosqlite.Connection, lock: asyncio.Lock, niche_id: int) -> bool:
    """Whether the niche has at least one lead that is neither delivered nor failed."""
    async with lock, conn.execute(_HAS_PENDING, (niche_id,)) as cur:
        row = await cur.fetchone()
    return bool(row[0]) if row is not None else False


async def snapshot_pending(
    conn: aiosqlite.Connection, niche_id: int, line_limit: int
) -> SummarySnapshot:
    """Read what a summary of the niche's waiting leads will describe (D-96, D-76).

    The caller holds the write lock, so the aggregate and the line query see one state. The
    cutoffs returned are the only bound :func:`mark_summary_sent` may mark up to. Message
    bodies are never read.
    """
    async with conn.execute(_SNAPSHOT_TOTALS, (niche_id, niche_id)) as cur:
        row = await cur.fetchone()
    total = int(row[0]) if row is not None else 0
    if row is None or total == 0:
        return SummarySnapshot("", 0, "", "", 0, ())
    async with conn.execute(_SNAPSHOT_LINES, (niche_id, max(0, line_limit))) as cur:
        line_rows = await cur.fetchall()
    lines = tuple(
        SummaryRow(str(name).strip() or str(sender_id), title, chat_id, username, message_id)
        for name, sender_id, title, chat_id, username, message_id in line_rows
    )
    return SummarySnapshot(str(row[4]), total, str(row[1]), str(row[2]), int(row[3]), lines)


async def count_pending(conn: aiosqlite.Connection, lock: asyncio.Lock) -> int:
    """Count leads that are neither delivered nor failed."""
    async with lock, conn.execute(_COUNT_PENDING) as cur:
        row = await cur.fetchone()
    return int(row[0]) if row is not None else 0


async def _run_count(conn: aiosqlite.Connection, sql: str, params: tuple[Any, ...]) -> int:
    """Run one UPDATE in its own ``BEGIN IMMEDIATE`` transaction; return the rows it changed.

    The caller holds the write lock.
    """
    await conn.execute("BEGIN IMMEDIATE")
    try:
        cur = await conn.execute(sql, params)
        changed = max(cur.rowcount, 0)
        await conn.commit()
        return changed
    except BaseException:
        if conn.in_transaction:
            await conn.rollback()
        raise


async def _run_update(conn: aiosqlite.Connection, sql: str, params: tuple[Any, ...]) -> bool:
    """Run one UPDATE in its own transaction; return whether a row changed."""
    return await _run_count(conn, sql, params) > 0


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


async def mark_summary_sent(
    conn: aiosqlite.Connection,
    niche_id: int,
    cutoff_created_at: str,
    cutoff_rowid: int,
    *,
    sent_at: str,
    message_id: int,
) -> int:
    """Mark every lead the summary described as delivered, in one transaction (D-76, D-96).

    The predicate is the snapshot's (niche, still pending, ``created_at`` and ``rowid`` at or
    before the snapshot maxima), so a lead committed during the send is untouched. The caller
    holds the write lock. Returns the number of leads marked.
    """
    return await _run_count(
        conn,
        _MARK_SUMMARY_SENT,
        (sent_at, message_id, niche_id, cutoff_created_at, cutoff_rowid),
    )


async def mark_summary_failed(
    conn: aiosqlite.Connection,
    niche_id: int,
    cutoff_created_at: str,
    cutoff_rowid: int,
    *,
    failed_at: str,
    error: str,
) -> int:
    """Mark the leads a refused summary described as undeliverable; rows are retained (D-72).

    Same predicate as :func:`mark_summary_sent`. The caller holds the write lock. Returns the
    number of leads marked.
    """
    return await _run_count(
        conn,
        _MARK_SUMMARY_FAILED,
        (failed_at, error, niche_id, cutoff_created_at, cutoff_rowid),
    )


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


# Records one failed send: the error class and whether the request may have reached Telegram.
_Recorder = Callable[[str, bool], Awaitable[None]]


async def _send(
    sender: Sender,
    settings: Any,
    state: NotifierState,
    text: str,
    *,
    parse_html: bool,
    rand: Callable[[], float],
    label: str,
    record: _Recorder,
) -> _Sent | _Retry | _Rejected:
    """Make one send call outside the lock and turn every outcome into a policy step.

    ``label`` is the ``key=value`` subject of the log lines and ``record`` stores a failed
    attempt: per lead for a card, in memory for a summary. A refusal of the plain-text resend
    (``parse_html`` false) is not recorded here: the caller marks the failure itself.
    """
    try:
        message_id = await sender.send_text(
            settings.notify_leads_chat_id, text, parse_html=parse_html
        )
    except RetryAfter as exc:
        await record("retry_after", False)
        wait = retry_after_wait(exc.retry_after_s, rand())
        logger.info(
            "rate limited %s retry_after=%.1f retry_in=%.1f", label, exc.retry_after_s, wait
        )
        return _Retry(wait)
    except PermanentSendError as exc:
        if parse_html:
            await record(exc.reason, False)
        logger.warning("send rejected %s error=%s", label, exc.reason)
        return _Rejected(exc.reason)
    except DestinationError as exc:
        await record(exc.reason, False)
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
        return await _transient(settings, state, label, record, exc.reason, exc.ambiguous, rand)
    except Exception as exc:  # noqa: BLE001 - an unknown failure is transient, never fatal
        return await _transient(settings, state, label, record, type(exc).__name__, True, rand)
    return _Sent(message_id)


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
    """Send one card; every failure is recorded on the lead row (D-72, D-91)."""

    async def record(error: str, maybe_sent: bool) -> None:
        await _record(conn, lock, lead, error=error, maybe_sent=maybe_sent)

    return await _send(
        sender,
        settings,
        state,
        text,
        parse_html=parse_html,
        rand=rand,
        label=f"lead_id={lead.lead_id}",
        record=record,
    )


async def _transient(
    settings: Any,
    state: NotifierState,
    label: str,
    record: _Recorder,
    error: str,
    ambiguous: bool,
    rand: Callable[[], float],
) -> _Retry:
    await record(error, ambiguous)
    state.consecutive_failures += 1
    wait = backoff_delay(
        state.consecutive_failures,
        base_s=_BACKOFF_BASE_S,
        cap_s=float(settings.notify_backoff_max_s),
        rand=rand(),
    )
    logger.warning("send failed %s error=%s retry_in=%.1f", label, error, wait)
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


async def _commit_summary_mark(
    conn: aiosqlite.Connection,
    lock: asyncio.Lock,
    niche_id: int,
    snap: SummarySnapshot,
    *,
    sent_at: str,
    message_id: int,
) -> int | None:
    """Commit the mark of a delivered summary, retrying up to three times (D-73, D-76).

    Returns the number of leads marked, or ``None`` when every attempt failed; the leads then
    stay pending and the summary is re-sent later with the duplicate line.
    """
    for attempt in range(1, _MARK_ATTEMPTS + 1):
        try:
            async with lock:
                return await mark_summary_sent(
                    conn,
                    niche_id,
                    snap.cutoff_created_at,
                    snap.cutoff_rowid,
                    sent_at=sent_at,
                    message_id=message_id,
                )
        except Exception as exc:  # noqa: BLE001 - a failed mark is retried, never fatal
            logger.error(
                "summary mark failed niche_id=%s attempt=%d exc_type=%s",
                niche_id,
                attempt,
                type(exc).__name__,
            )
    return None


def _summary_view(snap: SummarySnapshot, maybe_duplicate: bool) -> SummaryView:
    span_s = (
        datetime.fromisoformat(snap.cutoff_created_at)
        - datetime.fromisoformat(snap.oldest_created_at)
    ).total_seconds()
    return SummaryView(
        niche_name=snap.niche_name,
        total=snap.total,
        span_s=span_s,
        lines=[
            SummaryLine(
                row.display_name,
                row.chat_title,
                deep_link(row.chat_id, row.chat_username, row.message_id),
            )
            for row in snap.lines
        ],
        maybe_duplicate=maybe_duplicate,
    )


async def _send_summary(
    conn: aiosqlite.Connection,
    lock: asyncio.Lock,
    sender: Sender,
    settings: Any,
    state: NotifierState,
    burst: BurstTracker,
    niche_id: int,
    *,
    clock_fn: Callable[[], datetime],
    rand: Callable[[], float],
    monotonic: Callable[[], float],
) -> float | None:
    """Snapshot, send and mark one niche's summary (D-96, D-76); return a wait or ``None``.

    The snapshot is read under the lock, the request is made outside it and the mark is a
    second, short locked transaction on the same predicate, so a lead the worker commits during
    the network call is never marked. Nothing is marked on a failure except the explicit second
    permanent refusal, which fails the covered leads and keeps every row.
    """
    async with lock:
        snap = await snapshot_pending(conn, niche_id, settings.notify_burst_summary_lines)
    if snap.total == 0:
        burst.record_summary(niche_id, monotonic())
        return None
    view = _summary_view(snap, state.summary_maybe_sent.get(niche_id, False))
    lines = settings.notify_burst_summary_lines
    label = f"summary_niche_id={niche_id}"

    async def record(error: str, maybe_sent: bool) -> None:
        if maybe_sent:
            state.summary_maybe_sent[niche_id] = True

    step = await _send(
        sender,
        settings,
        state,
        render_summary(view, lines),
        parse_html=True,
        rand=rand,
        label=label,
        record=record,
    )
    if isinstance(step, _Rejected):
        step = await _send(
            sender,
            settings,
            state,
            render_summary_plain(view, lines),
            parse_html=False,
            rand=rand,
            label=label,
            record=record,
        )
    if isinstance(step, _Retry):
        return step.wait_s
    if isinstance(step, _Rejected):
        try:
            async with lock:
                failed = await mark_summary_failed(
                    conn,
                    niche_id,
                    snap.cutoff_created_at,
                    snap.cutoff_rowid,
                    failed_at=format_ts(clock_fn()),
                    error=step.reason,
                )
        except Exception as db_exc:  # noqa: BLE001 - the leads stay pending either way
            logger.error(
                "summary failure record failed niche_id=%s exc_type=%s",
                niche_id,
                type(db_exc).__name__,
            )
            return _MARK_FAILED_WAIT_S
        burst.record_summary(niche_id, monotonic())
        state.summary_maybe_sent.pop(niche_id, None)
        logger.error(
            "summary undeliverable niche_id=%s leads=%d error=%s", niche_id, failed, step.reason
        )
        return None
    marked = await _commit_summary_mark(
        conn, lock, niche_id, snap, sent_at=format_ts(clock_fn()), message_id=step.message_id
    )
    if marked is None:
        state.summary_maybe_sent[niche_id] = True
        return _MARK_FAILED_WAIT_S
    burst.record_summary(niche_id, monotonic())
    state.summary_maybe_sent.pop(niche_id, None)
    state.consecutive_failures = 0
    logger.info(
        "summary sent niche_id=%s leads=%d tg_message_id=%s", niche_id, marked, step.message_id
    )
    return None


async def _flag_capped_niches(
    conn: aiosqlite.Connection, lock: asyncio.Lock, burst: BurstTracker, now_m: float
) -> None:
    """Flag every capped niche that still has waiting leads as collapsing (D-75)."""
    for niche_id in sorted(burst.capped(now_m) - burst.collapsing()):
        if await has_pending(conn, lock, niche_id):
            burst.flag_collapsing(niche_id)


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
    monotonic: Callable[[], float] = time.monotonic,
) -> PassResult:
    """Deliver pending leads in ``(created_at, lead_id)`` order, N cards per niche (D-71, D-75).

    Summaries of collapsing niches that are ready are sent first, then cards are selected in
    batches with a keyset cursor and capped and collapsing niches excluded in SQL (D-89). A
    lead of a niche without capacity stays pending and flags the niche as collapsing. Returns
    when the outbox is drained, on the first outcome that needs a wait (the lead or summary
    stays pending) or when ``stop`` is set between two sends. A send already on the wire
    always completes and is marked. ``asyncio.CancelledError`` is never caught.
    """
    clock_fn = now if now is not None else clock.now_utc
    burst = state.burst
    sent = 0

    def idle() -> PassResult:
        hint = burst.next_ready_in(monotonic()) if burst is not None else None
        return PassResult(sent, None, state.paused, hint)

    if state.paused and not await _probe_destinations(sender, settings, state):
        return PassResult(0, float(settings.notify_backoff_max_s), True)
    if burst is not None:
        await _flag_capped_niches(conn, lock, burst, monotonic())
        for niche_id in burst.summary_ready(monotonic()):
            if stop is not None and stop.is_set():
                return idle()
            wait = await _send_summary(
                conn,
                lock,
                sender,
                settings,
                state,
                burst,
                niche_id,
                clock_fn=clock_fn,
                rand=rand,
                monotonic=monotonic,
            )
            if wait is not None:
                return PassResult(sent, wait, state.paused)
    cursor = ("", "")
    while True:
        exclude = burst.excluded(monotonic()) if burst is not None else frozenset()
        batch = await fetch_pending(conn, lock, _BATCH_LIMIT, after=cursor, exclude=exclude)
        if not batch:
            return idle()
        for lead in batch:
            if stop is not None and stop.is_set():
                return idle()
            cursor = (lead.created_at, lead.lead_id)
            if burst is not None and not burst.has_capacity(lead.niche_id, monotonic()):
                burst.flag_collapsing(lead.niche_id)
                continue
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
            if burst is not None:
                burst.record_card(lead.niche_id, monotonic())
                if not burst.has_capacity(lead.niche_id, monotonic()) and await has_pending(
                    conn, lock, lead.niche_id
                ):
                    burst.flag_collapsing(lead.niche_id)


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
    monotonic: Callable[[], float] = time.monotonic,
) -> None:
    """Deliver cards until ``stop`` is set (D-71, D-86).

    ``wake`` is cleared before each pass, so a set that lands during a pass triggers the next
    one immediately. When a pass returns a wait (a backoff, a 429 or a destination pause) the
    loop sleeps it out and deliberately ignores ``wake``, so a new lead never cuts a wait
    short; otherwise it waits on ``wake``, ``stop`` or ``notify_poll_interval_s``. Setting
    ``stop`` ends the loop after the pass in flight: a send on the wire completes and is
    marked. A failing pass is logged (type and frames only, never the exception text) and the
    loop waits one poll interval; cancellation is never caught. The idle wait is the smaller of
    the poll interval and the time until a collapsing niche's summary is ready (D-75), so a
    summary is not delayed by a whole poll interval.
    """
    state = NotifierState.for_settings(settings)
    poll_s = float(settings.notify_poll_interval_s)
    while stop is None or not stop.is_set():
        wake.clear()
        wait_s: float | None
        idle_s = poll_s
        try:
            result = await notify_pass(
                conn,
                lock,
                sender,
                settings,
                state,
                now=now,
                tz=tz,
                rand=rand,
                stop=stop,
                monotonic=monotonic,
            )
            wait_s = result.wait_s
            if result.wake_in_s is not None:
                idle_s = min(poll_s, max(0.0, result.wake_in_s))
        except Exception as exc:  # noqa: BLE001 - a failed pass is retried, never fatal
            logger.error(
                "notifier pass failed exc_type=%s frames=%s", type(exc).__name__, _frames(exc)
            )
            wait_s = poll_s
        if wait_s is not None:
            await _race(sleep(wait_s), stop)
        else:
            await _race(wake.wait(), stop, timeout=idle_s)
