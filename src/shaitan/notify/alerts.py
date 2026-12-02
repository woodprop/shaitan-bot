"""Silence decisions and operator notices (OPS-03, D-66, D-77, D-78, D-88, D-106).

Pure: only ``html``, ``enum``, ``dataclasses``, ``datetime`` and ``shaitan.notify.card`` are
imported. The caller reads the clock and the database and passes plain values in, so every
decision here is testable with fixed datetimes. Titles are escaped with
``html.escape(quote=True)``; durations floor through :func:`shaitan.notify.card.format_duration`
(an alert can still arrive up to one check interval after the threshold passed).
"""

from __future__ import annotations

import html
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from shaitan.notify.card import format_duration

REMINDER_INTERVAL_S = 86400


@dataclass(frozen=True, slots=True)
class AlertState:
    """A persisted silence alert (``silence_alerts`` row), all aware datetimes."""

    silent_since: datetime
    alerted_at: datetime
    last_reminded_at: datetime


class SilenceAction(StrEnum):
    NONE = "none"
    ALERT = "alert"
    REMIND = "remind"
    RECOVER = "recover"
    CLEAR = "clear"


@dataclass(frozen=True, slots=True)
class SilenceDecision:
    """What to do for one chat; ``silent_s`` is the duration to show (0 for NONE and CLEAR)."""

    action: SilenceAction
    silent_s: float = 0.0


def silence_reference(
    last_message_at: datetime | None,
    added_at: datetime,
    prev_alive_at: datetime | None,
    service_start: datetime,
    threshold_s: float,
) -> datetime:
    """Return the instant a chat's silence is measured from (D-106, amends D-93).

    D-106: ``prev_alive_at`` (the ``last_alive_at`` read once at start, never the value the
    check loop refreshes every tick) only measures the downtime gap. A gap less than or equal
    to the chat's threshold gives ``max(last_message_at, added_at)``, so a short restart does
    not reset the silence clock; a larger gap, or no ``prev_alive_at`` (first start), gives
    ``max(last_message_at, added_at, service_start)`` because unobserved downtime cannot be
    judged. A zero or negative gap has no measurable downtime and also returns the base.

    This replaces the literal ``max(..., last_alive_at)`` formula of D-93, which would move
    the reference to the crash moment on every restart so a frequently restarted silent chat
    would never alert (user-approved amendment).
    """
    base = added_at if last_message_at is None else max(last_message_at, added_at)
    if prev_alive_at is None:
        return max(base, service_start)
    gap_s = (service_start - prev_alive_at).total_seconds()
    if gap_s <= threshold_s:
        return base
    return max(base, service_start)


def decide_silence(
    *,
    now: datetime,
    reference: datetime,
    threshold_s: float,
    last_message_at: datetime | None,
    alert: AlertState | None,
) -> SilenceDecision:
    """Decide the alert lifecycle step for one chat (D-77, D-78).

    A chat is silent only when ``now - reference`` is strictly greater than the threshold.
    A threshold of 0 disables alerts for the chat (an existing alert is cleared quietly).
    """
    if threshold_s == 0:
        return SilenceDecision(SilenceAction.CLEAR)
    elapsed_s = (now - reference).total_seconds()
    silent = elapsed_s > threshold_s
    if alert is None:
        if silent:
            return SilenceDecision(SilenceAction.ALERT, elapsed_s)
        return SilenceDecision(SilenceAction.NONE)
    if not silent:
        end = now if last_message_at is None else last_message_at
        return SilenceDecision(
            SilenceAction.RECOVER, max(0.0, (end - alert.silent_since).total_seconds())
        )
    if (now - alert.last_reminded_at).total_seconds() >= REMINDER_INTERVAL_S:
        return SilenceDecision(SilenceAction.REMIND, elapsed_s)
    return SilenceDecision(SilenceAction.NONE)


def _esc(value: str) -> str:
    return html.escape(value, quote=True)


def render_startup_notice(chats: int, pending: int) -> str:
    """The one-line start notice sent to the admin chat (D-66)."""
    return f"🟢 Shaitan запущен · чатов {chats} · неотправленных лидов {pending}"


def render_silence_alert(title: str, silent_s: float, threshold_s: float) -> str:
    """First crossing of a chat's silence threshold (D-78)."""
    return (
        f"🔕 Чат «{_esc(title)}» молчит {format_duration(silent_s)} "
        f"(порог {format_duration(threshold_s)})"
    )


def render_silence_reminder(title: str, silent_s: float) -> str:
    """The daily reminder while the chat is still silent (D-78)."""
    return f"🔕 Чат «{_esc(title)}» всё ещё молчит, уже {format_duration(silent_s)}"


def render_silence_recovery(title: str, silent_s: float) -> str:
    """The first message after an alert (D-78)."""
    return f"✅ Чат «{_esc(title)}» снова активен, тишина длилась {format_duration(silent_s)}"


def render_deaf_notice(minutes: int) -> str:
    """The deaf-client notice sent just before the service restarts (D-88)."""
    return f"🛑 Нет апдейтов от Telegram {minutes} мин — перезапуск"
