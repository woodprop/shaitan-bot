"""Pure card, plain-text and summary renderers (NOTIFY-02, NOTIFY-04, NOTIFY-05, D-67..D-70)."""

from __future__ import annotations

import html
import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone

import pytest

from shaitan.notify.card import (
    LABEL_DUPLICATE,
    LABEL_LINK_UNAVAILABLE,
    LABEL_TEXT_PURGED,
    PLAIN_LIMIT,
    SAFETY_MARGIN,
    TELEGRAM_LIMIT,
    CardView,
    SummaryLine,
    SummaryView,
    format_duration,
    late_minutes,
    local_label,
    render_card,
    render_plain,
    render_summary,
    render_summary_plain,
    split_by_units,
    utf16_len,
)

_TAG = re.compile(r"<[^>]*>")


def visible_text(markup: str) -> str:
    """What Telegram shows after entity parsing: tags removed, escapes decoded."""
    return html.unescape(_TAG.sub("", markup))


def make_view(**overrides) -> CardView:
    fields = {
        "lead_id": "01938e6a-0000-7000-8000-000000000001",
        "niche_name": "repair",
        "sender_id": 1001,
        "sender_username": "ann",
        "sender_display_name": "Ann Lee",
        "chat_title": "Test Chat",
        "message_ts": datetime(2026, 11, 29, 10, 0, 0, tzinfo=UTC),
        "rule_type": "keyword",
        "rule_id": 1,
        "pattern": "ремонт",
        "raw_text": "Нужен ремонт квартиры!",
        "link": "https://t.me/testchat/1",
    }
    fields.update(overrides)
    return CardView(**fields)


def body_budget() -> int:
    """The body budget for the default view (everything but the body line)."""
    one = visible_text(render_card(make_view(raw_text="x")))
    return TELEGRAM_LIMIT - SAFETY_MARGIN - (utf16_len(one) - 1)


def test_all_notify_02_fields_are_present():
    card = render_card(make_view(), timezone(timedelta(hours=3)))

    text = visible_text(card)
    for expected in (
        "repair",
        "Ann Lee",
        "@ann",
        "id 1001",
        "Test Chat",
        "2026-11-29 10:00:00 UTC (13:00",
        "keyword#1: «ремонт»",
        "Нужен ремонт квартиры!",
        "Открыть сообщение",
        "01938e6a-0000-7000-8000-000000000001",
    ):
        assert expected in text
    assert 'href="https://t.me/testchat/1"' in card
    assert 'href="tg://user?id=1001"' in card
    assert "<blockquote>" in card


def test_card_visible_length_never_exceeds_4096_for_sizes_around_the_budget():
    budget = body_budget()
    sizes = [*range(budget - 3, budget + 4), 4096, 5000, 50_000, 1_000_000]
    for size in sizes:
        card = render_card(make_view(raw_text="a" * size))
        assert utf16_len(visible_text(card)) <= TELEGRAM_LIMIT, size


def test_body_exactly_at_the_budget_is_not_truncated_and_one_over_is():
    budget = body_budget()

    at_budget = visible_text(render_card(make_view(raw_text="a" * budget)))
    over = visible_text(render_card(make_view(raw_text="a" * (budget + 1))))

    assert "обрезано" not in at_budget
    assert "a" * budget in at_budget
    assert utf16_len(at_budget) == TELEGRAM_LIMIT - SAFETY_MARGIN
    assert "обрезано" in over
    assert "a" * (budget + 1) not in over


def test_marker_reports_the_code_point_count():
    text = "😀" * 3000  # 3000 code points, 6000 UTF-16 units

    shown = visible_text(render_card(make_view(raw_text=text)))

    assert "… [обрезано, всего 3000 симв.]" in shown


def test_astral_text_is_cut_on_a_code_point_boundary_within_the_limit():
    shown = visible_text(render_card(make_view(raw_text="😀" * 3000)))

    assert utf16_len(shown) <= TELEGRAM_LIMIT
    shown.encode("utf-16-le")  # raises on a lone surrogate
    body = shown.split("\n")[5]
    assert set(body.split("… [")[0]) == {"😀"}


def test_an_odd_unit_budget_never_splits_a_surrogate_pair():
    budget = body_budget()
    for size in range(budget - 2, budget + 6):
        card = render_card(make_view(raw_text="😀" * size))
        text = visible_text(card)
        text.encode("utf-16-le")
        assert utf16_len(text) <= TELEGRAM_LIMIT


def test_escape_happens_after_the_cut():
    card = render_card(make_view(raw_text="&" * 5000))

    assert not re.search(r"&(?!amp;)", card)
    assert utf16_len(visible_text(card)) <= TELEGRAM_LIMIT
    assert "&amp;" in card


def test_angle_brackets_and_quotes_in_the_body_stay_literal():
    card = render_card(make_view(raw_text='<b>x</b> & "q" <a href="e">'))

    assert "<b>x" not in card
    assert "&lt;b&gt;x&lt;/b&gt; &amp; &quot;q&quot;" in card
    assert '<b>x</b> & "q" <a href="e">' in visible_text(card)


def test_markup_in_every_dynamic_field_renders_literally():
    view = make_view(
        niche_name="<n>",
        sender_display_name="<b>N</b>",
        sender_username="u<s>",
        chat_title="<i>T</i>",
        pattern="<p>&",
        link='https://t.me/x/1"><script>',
        raw_text="<r>",
    )

    card = render_card(view)

    for raw in ("<n>", "<b>N</b>", "<s>", "<i>T</i>", "<p>", "<script>", "<r>"):
        assert raw not in card
    shown = visible_text(card)
    for literal in ("<n>", "<b>N</b>", "u<s>", "<i>T</i>", "<p>&", "<r>"):
        assert literal in shown


def test_blank_display_name_falls_back_to_the_id():
    card = render_card(make_view(sender_display_name="   "))

    assert '<a href="tg://user?id=1001">1001</a>' in card


def test_missing_username_omits_the_at_segment():
    card = render_card(make_view(sender_username=None))

    assert " · @" not in card


@pytest.mark.parametrize("raw", [None, "", "   \n\t"])
def test_blank_or_missing_text_uses_the_placeholder(raw):
    card = render_card(make_view(raw_text=raw))

    assert f"<blockquote>{LABEL_TEXT_PURGED}</blockquote>" in card
    assert "<blockquote></blockquote>" not in card


def test_unavailable_link_shows_the_unavailable_line():
    card = render_card(make_view(link=None))

    assert LABEL_LINK_UNAVAILABLE in card
    assert "Открыть сообщение" not in card


def test_card_shows_the_late_line_only_when_late():
    on_time = render_card(make_view())
    late = render_card(make_view(late_minutes=7))

    assert "задержкой" not in on_time
    assert "⏳ доставлено с задержкой 7 мин" in late
    lines = late.split("\n")
    stamp = next(i for i, line in enumerate(lines) if line.startswith("🕒"))
    assert lines[stamp + 1].startswith("⏳")


def test_card_shows_the_duplicate_line_only_when_flagged():
    plain = render_card(make_view())
    flagged = render_card(make_view(maybe_duplicate=True))

    assert LABEL_DUPLICATE not in plain
    lines = flagged.split("\n")
    assert lines[1] == LABEL_DUPLICATE
    assert utf16_len(visible_text(flagged)) <= TELEGRAM_LIMIT


def test_late_and_duplicate_lines_do_not_break_the_budget():
    view = make_view(raw_text="a" * 10_000, late_minutes=120, maybe_duplicate=True)

    assert utf16_len(visible_text(render_card(view))) <= TELEGRAM_LIMIT


def test_late_minutes_boundaries():
    assert late_minutes(299, 300) is None
    assert late_minutes(300, 300) is None
    assert late_minutes(301, 300) == 5
    assert late_minutes(7200, 300) == 120
    assert late_minutes(10, 5) == 1  # at least one minute is shown


def test_local_label_moscow_and_others():
    from zoneinfo import ZoneInfo

    moment = datetime(2026, 11, 29, 10, 0, tzinfo=UTC)
    assert local_label(ZoneInfo("Europe/Moscow"), moment) == "МСК"
    assert local_label(UTC, moment) == "UTC"
    assert local_label(timezone(timedelta(hours=3)), moment) == "UTC+03:00"


def test_format_duration_floors():
    assert format_duration(-5) == "0 с"
    assert format_duration(59.9) == "59 с"
    assert format_duration(60) == "1 мин"
    assert format_duration(3599) == "59 мин"
    assert format_duration(3600) == "1 ч"
    assert format_duration(3600 + 60 * 5 + 59) == "1 ч 5 мин"
    assert format_duration(86399) == "23 ч 59 мин"
    assert format_duration(86400) == "1 д"
    assert format_duration(86400 + 3600 * 5 + 3599) == "1 д 5 ч"
    assert format_duration(3 * 86400 + 59) == "3 д"


# --- plain text ----------------------------------------------------------------------


def test_plain_has_no_tags_or_entities_for_markup_input():
    view = make_view(
        sender_display_name="<b>N</b> & co",
        chat_title="<i>T</i>",
        pattern="<p>",
        raw_text='<a href="x">hi</a> & "q"',
    )

    plain = render_plain(view)

    assert "<b>N</b> & co" in plain
    assert '<a href="x">hi</a> & "q"' in plain
    assert "&amp;" not in plain
    assert "&lt;" not in plain
    assert "<blockquote>" not in plain
    assert "https://t.me/testchat/1" in plain
    assert view.lead_id in plain


@pytest.mark.parametrize("size", [3500, 3990, 4000, 4001, 100_000])
def test_plain_is_at_most_4000_units(size):
    plain = render_plain(make_view(raw_text="😀" * size))

    assert utf16_len(plain) <= PLAIN_LIMIT
    plain.encode("utf-16-le")


def test_plain_body_boundary_and_marker():
    fixed = utf16_len(render_plain(make_view(raw_text="x"))) - 1
    budget = PLAIN_LIMIT - fixed

    at = render_plain(make_view(raw_text="a" * budget))
    over = render_plain(make_view(raw_text="a" * (budget + 1)))

    assert utf16_len(at) == PLAIN_LIMIT
    assert "обрезано" not in at
    assert "обрезано" in over
    assert f"всего {budget + 1} симв." in over


def test_plain_carries_late_duplicate_unavailable_and_missing_username():
    plain = render_plain(
        make_view(late_minutes=9, maybe_duplicate=True, link=None, sender_username=None)
    )

    assert "доставлено с задержкой 9 мин" in plain
    assert LABEL_DUPLICATE in plain
    assert LABEL_LINK_UNAVAILABLE in plain
    assert "@" not in plain


def test_split_by_units_never_splits_a_pair():
    chunks = split_by_units("a😀" * 10, 4)

    assert "".join(chunks) == "a😀" * 10
    assert all(utf16_len(chunk) <= 4 for chunk in chunks)
    with pytest.raises(ValueError, match="at least 2"):
        split_by_units("x", 1)


# --- burst summary -------------------------------------------------------------------


def make_summary(total: int, count: int | None = None, **overrides) -> SummaryView:
    lines = tuple(
        SummaryLine(f"User {i}", f"Chat {i}", f"https://t.me/c/1/{i}")
        for i in range(total if count is None else count)
    )
    fields = {"niche_name": "repair", "total": total, "span_s": 125.0, "lines": lines}
    fields.update(overrides)
    return SummaryView(**fields)


@pytest.mark.parametrize(
    ("n", "word"),
    [
        (1, "лид"),
        (2, "лида"),
        (4, "лида"),
        (5, "лидов"),
        (11, "лидов"),
        (12, "лидов"),
        (14, "лидов"),
        (21, "лид"),
        (22, "лида"),
        (25, "лидов"),
        (31, "лид"),
        (111, "лидов"),
    ],
)
def test_summary_plural_forms(n, word):
    text = visible_text(render_summary(make_summary(n, 0), 20))

    assert f"ещё {n} {word} за 2 мин" in text


def test_summary_header_and_lines():
    text = render_summary(make_summary(3), 20)

    assert text.startswith("⚡ <b>Всплеск в нише repair</b>: ещё 3 лида за 2 мин — ")
    assert "• User 0 · Chat 0 · " in text
    assert '<a href="https://t.me/c/1/0">сообщение</a>' in text
    assert "ещё " not in text.split("\n")[-1]  # no remainder when all lines fit


def test_summary_caps_the_lines_and_adds_a_remainder():
    text = render_summary(make_summary(25), 20)

    lines = text.split("\n")
    assert sum(1 for line in lines if line.startswith("•")) == 20
    assert lines[-1] == "+ ещё 5 — полный список в таблице"


def test_summary_line_without_a_link_has_no_anchor():
    view = make_summary(1, 0, lines=(SummaryLine("A", "B", None),))

    text = render_summary(view, 20)

    assert "• A · B" in text
    assert "<a " not in text


def test_summary_escapes_every_dynamic_value():
    view = SummaryView(
        niche_name="<n>",
        total=1,
        span_s=1,
        lines=(SummaryLine("<b>x</b>", "<i>y</i>", 'https://t.me/a"><s>'),),
    )

    text = render_summary(view, 20)

    for raw in ("<n>", "<b>x</b>", "<i>y</i>", "<s>"):
        assert raw not in text
    assert "&lt;b&gt;x&lt;/b&gt;" in text


def test_summary_duplicate_line_goes_under_the_header():
    text = render_summary(make_summary(2, maybe_duplicate=True), 20)

    assert text.split("\n")[1] == LABEL_DUPLICATE


def test_summary_fits_the_budget_by_dropping_lines():
    long = "ы" * 400
    lines = tuple(SummaryLine(long, long, f"https://t.me/c/1/{i}") for i in range(20))
    view = SummaryView("repair", 20, 60, lines)

    text = render_summary(view, 20)

    assert utf16_len(visible_text(text)) <= TELEGRAM_LIMIT - SAFETY_MARGIN
    shown = sum(1 for line in text.split("\n") if line.startswith("•"))
    assert 0 < shown < 20
    assert text.split("\n")[-1] == f"+ ещё {20 - shown} — полный список в таблице"


def test_summary_plain_is_plain_and_bounded():
    long = "😀" * 900
    lines = tuple(SummaryLine(f"<{long}>", long, f"https://t.me/c/1/{i}") for i in range(20))
    view = SummaryView("<repair>", 20, 3600, lines, maybe_duplicate=True)

    plain = render_summary_plain(view, 20)

    assert utf16_len(plain) <= PLAIN_LIMIT
    assert "<repair>" in plain
    assert "&lt;" not in plain
    assert LABEL_DUPLICATE in plain
    assert "+ ещё" in plain
    plain.encode("utf-16-le")


def test_summary_plain_lists_links_as_urls():
    plain = render_summary_plain(make_summary(2), 1)

    assert "• User 0 · Chat 0 · https://t.me/c/1/0" in plain
    assert "User 1" not in plain
    assert plain.endswith("+ ещё 1 — полный список в таблице")


def test_replace_keeps_the_view_frozen():
    view = make_view()
    assert replace(view, rule_id=2).rule_id == 2
    with pytest.raises(AttributeError):
        view.rule_id = 3  # type: ignore[misc]
