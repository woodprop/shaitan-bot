"""Lead card rendering (NOTIFY-02, D-67).

Pure: only ``html``, ``dataclasses`` and ``datetime`` are imported. Every dynamic value, the
``href`` included, goes through ``html.escape(value, quote=True)`` so sender-controlled text
(display name, chat title, pattern, message body) is always literal text in Telegram HTML
(T-04-01). User-facing labels are Russian constants here; the code stays English.

Truncation, the late-delivery line and the duplicate marker are added by plan 04-05; the
``CardView`` fields they need are already in place.
"""

from __future__ import annotations

import html
from dataclasses import dataclass
from datetime import UTC, datetime, tzinfo

LABEL_LEAD = "Лид"
LABEL_RULE_OPEN = "«"
LABEL_RULE_CLOSE = "»"
LABEL_OPEN_MESSAGE = "Открыть сообщение"
LABEL_LINK_UNAVAILABLE = "ссылка недоступна (обычная группа)"
LABEL_TEXT_PURGED = "[текст удалён по сроку хранения]"
LABEL_NAME_UNKNOWN = "без имени"
LABEL_UTC = "UTC"
LABEL_MOSCOW = "МСК"

_MOSCOW_KEY = "Europe/Moscow"


@dataclass(frozen=True, slots=True)
class CardView:
    """Everything one card needs, already read from SQLite (no I/O in the renderer)."""

    lead_id: str
    niche_name: str
    sender_id: int
    sender_username: str | None
    sender_display_name: str
    chat_title: str
    message_ts: datetime
    rule_type: str
    rule_id: int
    pattern: str
    raw_text: str | None
    link: str | None
    late_minutes: int | None = None
    maybe_duplicate: bool = False


def _esc(value: str) -> str:
    return html.escape(value, quote=True)


def _local_label(tz: tzinfo) -> str:
    if getattr(tz, "key", None) == _MOSCOW_KEY:
        return LABEL_MOSCOW
    return ""


def _timestamp_line(moment: datetime, tz: tzinfo) -> str:
    utc = moment.astimezone(UTC)
    local = moment.astimezone(tz)
    label = _local_label(tz) or local.tzname() or LABEL_UTC
    return f"{utc:%Y-%m-%d %H:%M:%S} {LABEL_UTC} ({local:%H:%M} {_esc(label)})"


def render_card(view: CardView, tz: tzinfo = UTC) -> str:
    """Render ``view`` as one Telegram HTML message in the D-67 layout."""
    name = view.sender_display_name.strip() or LABEL_NAME_UNKNOWN
    user_href = _esc(f"tg://user?id={view.sender_id}")
    user_line = f'👤 <a href="{user_href}">{_esc(name)}</a>'
    if view.sender_username:
        user_line += f" · @{_esc(view.sender_username)}"
    user_line += f" · id <code>{view.sender_id}</code>"

    body = view.raw_text if view.raw_text is not None else LABEL_TEXT_PURGED
    if view.link is not None:
        link_line = f'🔗 <a href="{_esc(view.link)}">{LABEL_OPEN_MESSAGE}</a>'
    else:
        link_line = f"🔗 {LABEL_LINK_UNAVAILABLE}"

    lines = [
        f"🎯 <b>{LABEL_LEAD} · {_esc(view.niche_name)}</b>",
        user_line,
        f"💬 {_esc(view.chat_title)}",
        f"🕒 {_timestamp_line(view.message_ts, tz)}",
        (
            f"🔎 {_esc(view.rule_type)}#{view.rule_id}: "
            f"{LABEL_RULE_OPEN}{_esc(view.pattern)}{LABEL_RULE_CLOSE}"
        ),
        f"<blockquote>{_esc(body)}</blockquote>",
        link_line,
        f"<code>{_esc(view.lead_id)}</code>",
    ]
    return "\n".join(lines)
