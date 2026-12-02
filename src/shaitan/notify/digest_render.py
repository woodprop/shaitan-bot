"""Daily digest text and schedule arithmetic (OPS-08, D-81, D-82, D-99, D-107).

Pure: only ``html``, ``dataclasses``, ``datetime`` and ``shaitan.notify.card`` are imported.
The data layer (plan 04-10) reads the numbers; this module turns them into messages and
decides when the next digest is due.

Counting caveat (D-99, C-12): per-chat message counts come from hourly buckets keyed by the
hour prefix of the timestamp, so a 24 hour window that does not start on the hour can
overcount messages by up to one hour at its edge. Lead counts use exact timestamps.

Rules (D-107): ``DigestData.rules`` holds every rule that fired, ordered by leads descending
then rule type then rule id. The renderer, not the data layer, applies the top-10 cut, and a
rule beyond the tenth is never dropped silently: it is folded into one remainder line.
"""

from __future__ import annotations

import html
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta, tzinfo

from shaitan.notify.card import (
    SAFETY_MARGIN,
    TELEGRAM_LIMIT,
    local_label,
    split_by_units,
    utf16_len,
)

TOP_RULES = 10
_LIMIT = TELEGRAM_LIMIT - SAFETY_MARGIN
_EMPTY = "—"
_SEP = " · "


@dataclass(frozen=True, slots=True)
class ChatDigestRow:
    """One monitored chat; ``silent`` is true when it currently has a silence alert."""

    title: str
    leads: int
    messages: int
    silent: bool


@dataclass(frozen=True, slots=True)
class RuleDigestRow:
    """One rule that produced leads in the window."""

    rule_type: str
    rule_id: int
    pattern: str
    leads: int


@dataclass(frozen=True, slots=True)
class DigestData:
    """Everything the digest shows, already aggregated (no I/O in the renderer)."""

    window_from: datetime
    window_to: datetime
    total: int
    cards: int
    summaries: int
    by_niche: tuple[tuple[str, int], ...]
    by_chat: tuple[ChatDigestRow, ...]
    rules: tuple[RuleDigestRow, ...]
    dedup_suppressed: int
    vetoed: int
    hygiene_filtered: int
    pending: int
    failed: int


def _esc(value: str) -> str:
    return html.escape(value, quote=True)


def _plain(text: str) -> tuple[str, str]:
    return _esc(text), text


def _digest_lines(data: DigestData, tz: tzinfo) -> list[tuple[str, str]]:
    """Lines as ``(markup, visible)``; the visible text is what Telegram shows."""
    label = local_label(tz, data.window_to)
    start = data.window_from.astimezone(tz)
    end = data.window_to.astimezone(tz)
    window = f"({start:%Y-%m-%d %H:%M} — {end:%Y-%m-%d %H:%M} {label})"
    lines: list[tuple[str, str]] = [
        (f"📊 <b>Сводка за 24 ч</b> {_esc(window)}", f"📊 Сводка за 24 ч {window}"),
        _plain(f"Лидов: {data.total} (карточками {data.cards}, в сводках {data.summaries})"),
    ]

    if data.by_niche:
        lines.append(_plain("По нишам:"))
        lines.extend(_plain(f"• {name}: {count}") for name, count in data.by_niche)
    else:
        lines.append(_plain(f"По нишам: {_EMPTY}"))

    if data.by_chat:
        lines.append(_plain("По чатам:"))
        for row in data.by_chat:
            mark = " 🔕" if row.silent else ""
            lines.append(
                _plain(f"• {row.title}: {row.leads} лидов / {row.messages} сообщений{mark}")
            )
    else:
        lines.append(_plain(f"По чатам: {_EMPTY}"))

    if data.rules:
        lines.append(_plain("Топ правил:"))
        for rule in data.rules[:TOP_RULES]:
            lines.append(
                _plain(f"• {rule.rule_type}#{rule.rule_id} «{rule.pattern}»: {rule.leads}")
            )
        rest = data.rules[TOP_RULES:]
        if rest:
            lines.append(_plain(f"… ещё {len(rest)} правил: {sum(r.leads for r in rest)} лидов"))
    else:
        lines.append(_plain(f"Топ правил: {_EMPTY}"))

    lines.append(
        _plain(
            f"Отсеяно: дубли {data.dedup_suppressed}{_SEP}стоп-слова {data.vetoed}"
            f"{_SEP}гигиена {data.hygiene_filtered}"
        )
    )
    lines.append(_plain(f"Доставка: в очереди {data.pending}{_SEP}не доставлено {data.failed}"))
    return lines


def _split(lines: Sequence[tuple[str, str]], limit: int) -> list[str]:
    """Pack lines into messages whose visible length is at most ``limit``, never mid-line."""
    messages: list[str] = []
    current: list[str] = []
    used = 0  # visible UTF-16 length of ``current`` joined by newlines

    def flush() -> None:
        nonlocal current, used
        if current:
            messages.append("\n".join(current))
        current = []
        used = 0

    for markup, visible in lines:
        size = utf16_len(visible)
        if size > limit:  # one line longer than a message: hard-split its visible text
            flush()
            messages.extend(_esc(chunk) for chunk in split_by_units(visible, limit))
            continue
        extra = size + (1 if current else 0)
        if used + extra > limit:
            flush()
            extra = size
        current.append(markup)
        used += extra
    flush()
    return messages or [""]


def render_digest(data: DigestData, tz: tzinfo) -> list[str]:
    """Render the D-82 digest as one or more Telegram HTML messages (each <= 4096 - 64)."""
    return _split(_digest_lines(data, tz), _LIMIT)


def _parse_time(digest_time: str) -> time:
    hour, minute = digest_time.split(":")
    return time(int(hour), int(minute))


def _at(day: datetime, at: time, tz: tzinfo) -> datetime:
    """The aware instant ``at`` on the local calendar date of ``day`` in ``tz``."""
    return datetime.combine(day.date(), at, tzinfo=tz).astimezone(UTC)


def most_recent_due(now_utc: datetime, digest_time: str, tz: tzinfo) -> datetime:
    """The latest scheduled instant at or before ``now_utc`` (aware UTC)."""
    at = _parse_time(digest_time)
    local_now = now_utc.astimezone(tz)
    candidate = _at(local_now, at, tz)
    if candidate > now_utc:
        candidate = _at(local_now - timedelta(days=1), at, tz)
    return candidate


def is_due(
    now_utc: datetime, last_sent_utc: datetime | None, digest_time: str, tz: tzinfo
) -> bool:
    """True when no digest was sent since the latest scheduled instant (one catch-up only)."""
    if last_sent_utc is None:
        return True
    return last_sent_utc < most_recent_due(now_utc, digest_time, tz)


def next_due(now_utc: datetime, digest_time: str, tz: tzinfo) -> datetime:
    """The first scheduled instant strictly after ``now_utc`` (aware UTC)."""
    at = _parse_time(digest_time)
    local_now = now_utc.astimezone(tz)
    candidate = _at(local_now, at, tz)
    if candidate <= now_utc:
        candidate = _at(local_now + timedelta(days=1), at, tz)
    return candidate
