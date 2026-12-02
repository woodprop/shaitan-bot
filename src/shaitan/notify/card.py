"""Lead card, plain-text and burst-summary rendering (NOTIFY-02, NOTIFY-04, NOTIFY-05, D-67).

Pure: only ``html``, ``dataclasses``, ``datetime`` and ``collections.abc`` are imported. Every
dynamic value, the ``href`` included, goes through ``html.escape(value, quote=True)`` *after*
any truncation, so sender-controlled text (display name, chat title, pattern, message body) is
always literal text in Telegram HTML and a cut can never split an entity (T-04-01, D-67).
User-facing labels are Russian constants here; the code stays English.

Length budget (D-69). Telegram limits a message to 4096 characters measured on the *visible*
text after entity parsing. The unit the server counts in (UTF-16 code units or code points) is
not documented precisely; counting in UTF-16 units satisfies both readings, so every limit
here is a UTF-16 limit. Each line is built as an ``(html, visible)`` pair so the visible
length is known exactly; the body is cut from the raw text to
``TELEGRAM_LIMIT - SAFETY_MARGIN - (visible length of everything else)``.
"""

from __future__ import annotations

import html
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, tzinfo
from typing import NamedTuple

TELEGRAM_LIMIT = 4096
SAFETY_MARGIN = 64
PLAIN_LIMIT = 4000

LABEL_LEAD = "Лид"
LABEL_RULE_OPEN = "«"
LABEL_RULE_CLOSE = "»"
LABEL_OPEN_MESSAGE = "Открыть сообщение"
LABEL_LINK_UNAVAILABLE = "ссылка недоступна (обычная группа)"
LABEL_TEXT_PURGED = "[текст удалён по сроку хранения]"
LABEL_UTC = "UTC"
LABEL_MOSCOW = "МСК"
LABEL_LOCAL_FALLBACK = "local"
LABEL_LATE = "⏳ доставлено с задержкой {minutes} мин"
LABEL_DUPLICATE = "🔁 повторная отправка — возможен дубль"
LABEL_TRUNCATED = "… [обрезано, всего {n} симв.]"
LABEL_BURST = "Всплеск в нише"
LABEL_SUMMARY_MESSAGE = "сообщение"
LABEL_SUMMARY_NO_CARDS = "без отдельных карточек"
LABEL_SUMMARY_MORE = "+ ещё {n} — полный список в таблице"
LABEL_SECONDS = "с"
LABEL_MINUTES = "мин"
LABEL_HOURS = "ч"
LABEL_DAYS = "д"

_MOSCOW_KEY = "Europe/Moscow"
_BULLET = "•"
_SEP = " · "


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


@dataclass(frozen=True, slots=True)
class SummaryLine:
    """One summarized lead: who, where, and a link to the message when one exists."""

    display_name: str
    chat_title: str
    link: str | None


@dataclass(frozen=True, slots=True)
class SummaryView:
    """A burst summary for one niche (D-76)."""

    niche_name: str
    total: int
    span_s: float
    lines: Sequence[SummaryLine]
    maybe_duplicate: bool = False


class _Line(NamedTuple):
    """One output line: Telegram HTML plus the text Telegram shows once entities are parsed."""

    markup: str
    visible: str


def _esc(value: str) -> str:
    return html.escape(value, quote=True)


def utf16_len(text: str) -> int:
    """Length of ``text`` in UTF-16 code units (an astral character counts as 2)."""
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def _unit_width(char: str) -> int:
    return 2 if ord(char) > 0xFFFF else 1


def _prefix_within(text: str, units: int) -> str:
    """Longest prefix of ``text`` of at most ``units`` UTF-16 units, cut on a code point."""
    if units <= 0:
        return ""
    prefix = text[:units]  # code points <= units, so this is the only candidate to trim
    used = utf16_len(prefix)
    while used > units:
        used -= _unit_width(prefix[-1])
        prefix = prefix[:-1]
    return prefix


def split_by_units(text: str, units: int) -> list[str]:
    """Split ``text`` into chunks of at most ``units`` UTF-16 units, never inside a pair."""
    if units < 2:
        msg = "units must be at least 2 so one astral character always fits"
        raise ValueError(msg)
    chunks: list[str] = []
    rest = text
    while rest:
        chunk = _prefix_within(rest, units)
        chunks.append(chunk)
        rest = rest[len(chunk) :]
    return chunks


def _total_visible(lines: Sequence[_Line]) -> int:
    """UTF-16 length of the visible text of ``lines`` joined by newlines."""
    if not lines:
        return 0
    return sum(utf16_len(line.visible) for line in lines) + (len(lines) - 1)


def format_duration(seconds: float) -> str:
    """Floor ``seconds`` to a readable unit: ``N с``, ``N мин``, ``H ч M мин``, ``D д H ч``."""
    total = max(0, int(seconds))
    if total < 60:
        return f"{total} {LABEL_SECONDS}"
    if total < 3600:
        return f"{total // 60} {LABEL_MINUTES}"
    if total < 86400:
        hours, rest = divmod(total, 3600)
        minutes = rest // 60
        if minutes:
            return f"{hours} {LABEL_HOURS} {minutes} {LABEL_MINUTES}"
        return f"{hours} {LABEL_HOURS}"
    days, rest = divmod(total, 86400)
    hours = rest // 3600
    if hours:
        return f"{days} {LABEL_DAYS} {hours} {LABEL_HOURS}"
    return f"{days} {LABEL_DAYS}"


def late_minutes(delay_s: float, late_after_s: float) -> int | None:
    """Whole minutes of delay to show on a card, or ``None`` when it is not late (D-70)."""
    if delay_s <= late_after_s:
        return None
    return max(1, int(delay_s // 60))


def local_label(tz: tzinfo, moment: datetime) -> str:
    """Short label of the display zone: the Russian one for Moscow, else the zone's own name."""
    if getattr(tz, "key", None) == _MOSCOW_KEY:
        return LABEL_MOSCOW
    return moment.astimezone(tz).tzname() or LABEL_LOCAL_FALLBACK


def _plural(n: int, one: str, few: str, many: str) -> str:
    """Russian plural form for ``n`` (1, 21 -> one; 2-4, 22-24 -> few; the rest -> many)."""
    if 11 <= n % 100 <= 14:
        return many
    last = n % 10
    if last == 1:
        return one
    if 2 <= last <= 4:
        return few
    return many


def _timestamp_text(moment: datetime, tz: tzinfo) -> str:
    utc = moment.astimezone(UTC)
    local = moment.astimezone(tz)
    return f"{utc:%Y-%m-%d %H:%M:%S} {LABEL_UTC} ({local:%H:%M} {local_label(tz, moment)})"


def _cut_body(text: str, budget: int) -> str:
    """Return ``text`` whole when it fits ``budget`` UTF-16 units, else a cut with the marker.

    The marker's own length counts inside the budget; ``n`` in it is the code point count of
    the full text. The cut lands on a code point boundary, so a surrogate pair is never split.
    """
    if utf16_len(text) <= budget:
        return text
    marker = LABEL_TRUNCATED.format(n=len(text))
    keep = budget - utf16_len(marker)
    return _prefix_within(text, keep) + marker


def _body_text(raw_text: str | None) -> str:
    if raw_text is None or not raw_text.strip():
        return LABEL_TEXT_PURGED
    return raw_text


def _display_name(view: CardView) -> str:
    return view.sender_display_name.strip() or str(view.sender_id)


def render_card(view: CardView, tz: tzinfo = UTC) -> str:
    """Render ``view`` as one Telegram HTML message in the D-67 layout (visible <= 4096)."""
    name = _display_name(view)
    stamp = _timestamp_text(view.message_ts, tz)
    rule = f"{view.rule_type}#{view.rule_id}: {LABEL_RULE_OPEN}{view.pattern}{LABEL_RULE_CLOSE}"
    username = f"@{view.sender_username}" if view.sender_username else None

    user_markup = f'👤 <a href="{_esc(f"tg://user?id={view.sender_id}")}">{_esc(name)}</a>'
    user_visible = f"👤 {name}"
    if username:
        user_markup += f"{_SEP}{_esc(username)}"
        user_visible += f"{_SEP}{username}"
    user_markup += f"{_SEP}id <code>{view.sender_id}</code>"
    user_visible += f"{_SEP}id {view.sender_id}"

    head: list[_Line] = []
    header = f"🎯 {LABEL_LEAD}{_SEP}{view.niche_name}"
    head.append(_Line(f"🎯 <b>{LABEL_LEAD}{_SEP}{_esc(view.niche_name)}</b>", header))
    if view.maybe_duplicate:
        head.append(_Line(LABEL_DUPLICATE, LABEL_DUPLICATE))
    head.append(_Line(user_markup, user_visible))
    head.append(_Line(f"💬 {_esc(view.chat_title)}", f"💬 {view.chat_title}"))
    head.append(_Line(f"🕒 {_esc(stamp)}", f"🕒 {stamp}"))
    if view.late_minutes is not None:
        late = LABEL_LATE.format(minutes=view.late_minutes)
        head.append(_Line(late, late))
    head.append(_Line(f"🔎 {_esc(rule)}", f"🔎 {rule}"))

    if view.link is not None:
        link_line = _Line(
            f'🔗 <a href="{_esc(view.link)}">{LABEL_OPEN_MESSAGE}</a>',
            f"🔗 {LABEL_OPEN_MESSAGE}",
        )
    else:
        link_line = _Line(f"🔗 {LABEL_LINK_UNAVAILABLE}", f"🔗 {LABEL_LINK_UNAVAILABLE}")
    tail = [link_line, _Line(f"<code>{_esc(view.lead_id)}</code>", view.lead_id)]

    # The body line is counted as an empty line; its own text is what the budget is for.
    fixed = _total_visible([*head, _Line("", ""), *tail])
    body = _cut_body(_body_text(view.raw_text), TELEGRAM_LIMIT - SAFETY_MARGIN - fixed)
    body_line = _Line(f"<blockquote>{_esc(body)}</blockquote>", body)
    return "\n".join(line.markup for line in [*head, body_line, *tail])


def render_plain(view: CardView, tz: tzinfo = UTC) -> str:
    """Render the same fields as plain text (no tags, no entities), at most 4000 UTF-16 units.

    Used for the D-72 fallback when Telegram rejects the HTML card as unparseable.
    """
    name = _display_name(view)
    username = f"@{view.sender_username}" if view.sender_username else None
    who = [name]
    if username:
        who.append(username)
    who.append(f"id {view.sender_id}")

    head = [f"{LABEL_LEAD}{_SEP}{view.niche_name}"]
    if view.maybe_duplicate:
        head.append(LABEL_DUPLICATE)
    head.append(_SEP.join(who))
    head.append(view.chat_title)
    head.append(_timestamp_text(view.message_ts, tz))
    if view.late_minutes is not None:
        head.append(LABEL_LATE.format(minutes=view.late_minutes))
    head.append(
        f"{view.rule_type}#{view.rule_id}: {LABEL_RULE_OPEN}{view.pattern}{LABEL_RULE_CLOSE}"
    )
    head.append(view.link if view.link is not None else LABEL_LINK_UNAVAILABLE)

    fixed = utf16_len("\n".join([*head, "", "", view.lead_id]))
    body = _cut_body(_body_text(view.raw_text), PLAIN_LIMIT - fixed)
    return "\n".join([*head, "", body, view.lead_id])


def _summary_header(view: SummaryView) -> tuple[str, str]:
    noun = _plural(view.total, "лид", "лида", "лидов")
    tail = f"ещё {view.total} {noun} за {format_duration(view.span_s)} — {LABEL_SUMMARY_NO_CARDS}"
    markup = f"⚡ <b>{LABEL_BURST} {_esc(view.niche_name)}</b>: {tail}"
    visible = f"⚡ {LABEL_BURST} {view.niche_name}: {tail}"
    return markup, visible


def _summary_line(line: SummaryLine) -> _Line:
    base = f"{_BULLET} {line.display_name}{_SEP}{line.chat_title}"
    markup = f"{_BULLET} {_esc(line.display_name)}{_SEP}{_esc(line.chat_title)}"
    if line.link is None:
        return _Line(markup, base)
    markup += f'{_SEP}<a href="{_esc(line.link)}">{LABEL_SUMMARY_MESSAGE}</a>'
    return _Line(markup, f"{base}{_SEP}{LABEL_SUMMARY_MESSAGE}")


def render_summary(view: SummaryView, max_lines: int) -> str:
    """Render the D-76 burst summary as Telegram HTML (visible <= 4096 - 64).

    At most ``max_lines`` lead lines are shown; leads that are not shown (past ``max_lines``,
    or dropped to fit the budget) are counted in the remainder line.
    """
    markup, visible = _summary_header(view)
    head = [_Line(markup, visible)]
    if view.maybe_duplicate:
        head.append(_Line(LABEL_DUPLICATE, LABEL_DUPLICATE))
    candidates = [_summary_line(line) for line in view.lines[: max(0, max_lines)]]
    limit = TELEGRAM_LIMIT - SAFETY_MARGIN
    shown = len(candidates)
    while True:
        rest = view.total - shown
        more = LABEL_SUMMARY_MORE.format(n=rest)
        tail = [_Line(more, more)] if rest > 0 else []
        lines = [*head, *candidates[:shown], *tail]
        if shown == 0 or _total_visible(lines) <= limit:
            return "\n".join(line.markup for line in lines)
        shown -= 1


def render_summary_plain(view: SummaryView, max_lines: int) -> str:
    """Plain-text twin of :func:`render_summary`, at most 4000 UTF-16 units."""
    noun = _plural(view.total, "лид", "лида", "лидов")
    header = (
        f"⚡ {LABEL_BURST} {view.niche_name}: ещё {view.total} {noun} "
        f"за {format_duration(view.span_s)} — {LABEL_SUMMARY_NO_CARDS}"
    )
    head = [header]
    if view.maybe_duplicate:
        head.append(LABEL_DUPLICATE)
    candidates = []
    for line in view.lines[: max(0, max_lines)]:
        text = f"{_BULLET} {line.display_name}{_SEP}{line.chat_title}"
        if line.link is not None:
            text += f"{_SEP}{line.link}"
        candidates.append(text)
    shown = len(candidates)
    while True:
        rest = view.total - shown
        tail = [LABEL_SUMMARY_MORE.format(n=rest)] if rest > 0 else []
        text = "\n".join([*head, *candidates[:shown], *tail])
        if shown == 0 or utf16_len(text) <= PLAIN_LIMIT:
            return text
        shown -= 1
