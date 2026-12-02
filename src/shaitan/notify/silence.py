"""Silence monitor: one alert per silent episode, restart-safe (OPS-03, D-77, D-78, D-93, D-106).

:func:`silence_tick` judges every allowlisted chat once. A chat is silent when ``now`` minus
its reference is strictly greater than its threshold (``chats.silence_threshold_s``; NULL
means ``heartbeat_silence_default_s`` and 0 means never alert). The pure decision and the
reference rule live in :mod:`shaitan.notify.alerts`; this module reads the database, sends
through the shared paced sender and persists the alert lifecycle in ``silence_alerts``:

* first crossing: one alert, and only after the send succeeded the row is written, so a failed
  send is simply retried by the next tick (D-83);
* while the chat stays silent: nothing, then one reminder per 24 hours;
* first message after an alert: a recovery notice, and the row is deleted.

:func:`run_silence_monitor` repeats the tick every ``heartbeat_check_interval_s``, starting at
once. ``last_alive_at`` is stored in ``service_state`` after every tick and the previous run's
value is read exactly once at start: it only measures the downtime gap, so a short restart
keeps the silence clock and a long outage never floods alerts on start (D-93, D-106).

Every write is its own ``BEGIN IMMEDIATE`` transaction under the shared write lock; network
sends run with no lock held. One failing chat never stops the tick, and one failing tick never
stops the loop (D-86). Logs carry chat ids, durations and exception classes only, never chat
titles or message text (D-87).
"""

from __future__ import annotations

import asyncio
import logging
import traceback
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import aiosqlite

from shaitan.lead import clock
from shaitan.lead.clock import format_ts
from shaitan.lead.store import get_service_state, set_service_state
from shaitan.notify import alerts, paced
from shaitan.notify.alerts import AlertState, SilenceAction
from shaitan.notify.errors import Sender

logger = logging.getLogger("shaitan.notify.silence")

LAST_ALIVE_KEY = "last_alive_at"

_SELECT_CHATS = (
    "SELECT c.id, c.title, c.added_at, c.silence_threshold_s, h.last_message_at "
    "FROM chats AS c LEFT JOIN chat_heartbeats AS h ON h.chat_id = c.id "
    "ORDER BY c.id"
)
_SELECT_ALERTS = "SELECT chat_id, silent_since, alerted_at, last_reminded_at FROM silence_alerts"
_UPSERT_ALERT = (
    "INSERT INTO silence_alerts (chat_id, silent_since, alerted_at, last_reminded_at) "
    "VALUES (?, ?, ?, ?) "
    "ON CONFLICT(chat_id) DO UPDATE SET "
    "silent_since = excluded.silent_since, "
    "alerted_at = excluded.alerted_at, "
    "last_reminded_at = excluded.last_reminded_at"
)
_UPDATE_REMINDED = "UPDATE silence_alerts SET last_reminded_at = ? WHERE chat_id = ?"
_DELETE_ALERT = "DELETE FROM silence_alerts WHERE chat_id = ?"


def _parse(stamp: str) -> datetime:
    """Parse a stored UTC ISO-8601 stamp into an aware datetime."""
    return datetime.fromisoformat(stamp)


def _frames(exc: BaseException) -> str:
    return " <- ".join(
        f"{Path(f.filename).name}:{f.lineno}:{f.name}"
        for f in reversed(traceback.extract_tb(exc.__traceback__))
    )


async def _write(
    conn: aiosqlite.Connection, lock: asyncio.Lock, sql: str, params: tuple[Any, ...]
) -> None:
    """Run one statement in its own ``BEGIN IMMEDIATE`` transaction under ``lock``."""
    async with lock:
        await conn.execute("BEGIN IMMEDIATE")
        try:
            await conn.execute(sql, params)
            await conn.commit()
        except BaseException:
            if conn.in_transaction:
                await conn.rollback()
            raise


async def silence_tick(
    conn: aiosqlite.Connection,
    lock: asyncio.Lock,
    sender: Sender,
    settings: Any,
    *,
    service_start: datetime,
    prev_alive_at: datetime | None,
    now: datetime,
) -> None:
    """Judge every chat once and act on the alert lifecycle (D-77, D-78, D-83, D-86)."""
    async with lock:
        async with conn.execute(_SELECT_CHATS) as cur:
            chats = await cur.fetchall()
        async with conn.execute(_SELECT_ALERTS) as cur:
            alert_rows = await cur.fetchall()
    states = {
        int(row[0]): (row[1], row[2], row[3]) for row in alert_rows
    }
    for chat_id, title, added_at, threshold_raw, last_message_at in chats:
        try:
            await _check_chat(
                conn,
                lock,
                sender,
                settings,
                chat_id=chat_id,
                title=title,
                added_at=added_at,
                threshold_raw=threshold_raw,
                last_message_at=last_message_at,
                stored_alert=states.get(chat_id),
                service_start=service_start,
                prev_alive_at=prev_alive_at,
                now=now,
            )
        except Exception as exc:  # noqa: BLE001 - one bad chat must not stop the tick
            logger.error(
                "silence check failed chat_id=%s exc_type=%s", chat_id, type(exc).__name__
            )


async def _check_chat(
    conn: aiosqlite.Connection,
    lock: asyncio.Lock,
    sender: Sender,
    settings: Any,
    *,
    chat_id: int,
    title: str | None,
    added_at: str,
    threshold_raw: int | None,
    last_message_at: str | None,
    stored_alert: tuple[str, str, str] | None,
    service_start: datetime,
    prev_alive_at: datetime | None,
    now: datetime,
) -> None:
    threshold = (
        settings.heartbeat_silence_default_s if threshold_raw is None else threshold_raw
    )
    last = None if last_message_at is None else _parse(last_message_at)
    reference = alerts.silence_reference(
        last, _parse(added_at), prev_alive_at, service_start, threshold
    )
    state = (
        None
        if stored_alert is None
        else AlertState(*(_parse(stamp) for stamp in stored_alert))
    )
    decision = alerts.decide_silence(
        now=now,
        reference=reference,
        threshold_s=threshold,
        last_message_at=last,
        alert=state,
    )
    action = decision.action
    if action is SilenceAction.NONE:
        return
    if action is SilenceAction.CLEAR:
        if state is not None:
            await _write(conn, lock, _DELETE_ALERT, (chat_id,))
        return
    shown = title if title else str(chat_id)
    silent_s = decision.silent_s
    if action is SilenceAction.ALERT:
        text = alerts.render_silence_alert(shown, silent_s, threshold)
    elif action is SilenceAction.REMIND:
        text = alerts.render_silence_reminder(shown, silent_s)
    else:
        text = alerts.render_silence_recovery(shown, silent_s)
    message_id = await paced.send_bounded(
        sender,
        settings.effective_admin_chat_id,
        text,
        kind="silence",
        max_attempts=settings.notify_alert_max_attempts,
        backoff_cap_s=settings.notify_backoff_max_s,
    )
    if message_id is None:
        # Nothing is persisted: the next tick re-evaluates the same chat (D-83).
        return
    now_iso = format_ts(now)
    if action is SilenceAction.ALERT:
        await _write(
            conn, lock, _UPSERT_ALERT, (chat_id, format_ts(reference), now_iso, now_iso)
        )
        logger.info("silence alert chat_id=%s silent_s=%d", chat_id, int(silent_s))
    elif action is SilenceAction.REMIND:
        await _write(conn, lock, _UPDATE_REMINDED, (now_iso, chat_id))
        logger.info("silence reminder chat_id=%s silent_s=%d", chat_id, int(silent_s))
    else:
        await _write(conn, lock, _DELETE_ALERT, (chat_id,))
        logger.info("silence recovered chat_id=%s silent_s=%d", chat_id, int(silent_s))


async def _read_prev_alive(conn: aiosqlite.Connection, lock: asyncio.Lock) -> datetime | None:
    """Read the previous run's ``last_alive_at`` once; unreadable or absent means ``None``."""
    try:
        async with lock:
            stored = await get_service_state(conn, LAST_ALIVE_KEY)
        return None if stored is None else _parse(stored)
    except Exception as exc:  # noqa: BLE001 - treated like a first start
        logger.error("last alive read failed exc_type=%s", type(exc).__name__)
        return None


async def _stamp_alive(
    conn: aiosqlite.Connection, lock: asyncio.Lock, value: str
) -> None:
    """Store ``last_alive_at`` under the write lock (D-93)."""
    async with lock:
        await set_service_state(conn, LAST_ALIVE_KEY, value)


async def run_silence_monitor(
    conn: aiosqlite.Connection,
    lock: asyncio.Lock,
    sender: Sender,
    settings: Any,
    *,
    service_start: datetime,
    now: Callable[[], datetime] | None = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> None:
    """Tick at once and then every ``heartbeat_check_interval_s`` until cancelled (D-78, D-106).

    ``prev_alive_at`` is read once before the first tick overwrites ``last_alive_at`` and is
    never refreshed: it only measures the downtime gap before this run.
    """
    clock_now = now if now is not None else clock.now_utc
    prev_alive_at = await _read_prev_alive(conn, lock)
    while True:
        try:
            await silence_tick(
                conn,
                lock,
                sender,
                settings,
                service_start=service_start,
                prev_alive_at=prev_alive_at,
                now=clock_now(),
            )
        except Exception as exc:  # noqa: BLE001 - a failed tick is retried, never fatal
            logger.error(
                "silence monitor tick failed exc_type=%s frames=%s",
                type(exc).__name__,
                _frames(exc),
            )
        try:
            await _stamp_alive(conn, lock, format_ts(clock_now()))
        except Exception as exc:  # noqa: BLE001 - best effort
            logger.error("last alive write failed exc_type=%s", type(exc).__name__)
        await sleep(settings.heartbeat_check_interval_s)
