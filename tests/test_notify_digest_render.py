"""Digest rendering and schedule arithmetic (OPS-08, D-81, D-82, D-99, D-107)."""

from __future__ import annotations

import html
import re
from datetime import UTC, datetime, timedelta, timezone

from shaitan.notify.card import SAFETY_MARGIN, TELEGRAM_LIMIT, utf16_len
from shaitan.notify.digest_render import (
    ChatDigestRow,
    DigestData,
    RuleDigestRow,
    is_due,
    most_recent_due,
    next_due,
    render_digest,
)

MSK = timezone(timedelta(hours=3))
_TAG = re.compile(r"<[^>]*>")
LIMIT = TELEGRAM_LIMIT - SAFETY_MARGIN
REMAINDER = re.compile(r"^… ещё \d+ правил: \d+ лидов$", re.MULTILINE)


def visible(markup: str) -> str:
    return html.unescape(_TAG.sub("", markup))


def make_data(**overrides) -> DigestData:
    fields = {
        "window_from": datetime(2026, 11, 29, 6, 0, tzinfo=UTC),
        "window_to": datetime(2026, 11, 30, 6, 0, tzinfo=UTC),
        "total": 0,
        "cards": 0,
        "summaries": 0,
        "by_niche": (),
        "by_chat": (),
        "rules": (),
        "dedup_suppressed": 0,
        "vetoed": 0,
        "hygiene_filtered": 0,
        "pending": 0,
        "failed": 0,
    }
    fields.update(overrides)
    return DigestData(**fields)


def rules(*counts: int) -> tuple[RuleDigestRow, ...]:
    return tuple(RuleDigestRow("keyword", i + 1, f"p{i + 1}", n) for i, n in enumerate(counts))


def test_zero_lead_digest_still_lists_every_chat():
    data = make_data(
        by_chat=(
            ChatDigestRow("Alpha", 0, 12, False),
            ChatDigestRow("Beta", 0, 0, True),
        )
    )

    messages = render_digest(data, MSK)

    assert len(messages) == 1
    text = messages[0]
    assert "Сводка за 24 ч" in text
    assert "2026-11-29 09:00 — 2026-11-30 09:00 UTC+03:00" in text
    assert "Лидов: 0 (карточками 0, в сводках 0)" in text
    assert "• Alpha: 0 лидов / 12 сообщений" in text
    assert "• Beta: 0 лидов / 0 сообщений 🔕" in text
    assert "Alpha: 0 лидов / 12 сообщений 🔕" not in text
    assert "По нишам: —" in text
    assert "Топ правил: —" in text
    assert not REMAINDER.search(text)
    assert "Отсеяно: дубли 0 · стоп-слова 0 · гигиена 0" in text
    assert "Доставка: в очереди 0 · не доставлено 0" in text


def test_digest_reports_totals_niches_suppression_and_delivery():
    data = make_data(
        total=7,
        cards=5,
        summaries=2,
        by_niche=(("repair", 4), ("legal", 3)),
        dedup_suppressed=11,
        vetoed=3,
        hygiene_filtered=9,
        pending=2,
        failed=1,
    )

    text = render_digest(data, MSK)[0]

    assert "Лидов: 7 (карточками 5, в сводках 2)" in text
    assert "• repair: 4" in text
    assert "• legal: 3" in text
    assert "Отсеяно: дубли 11 · стоп-слова 3 · гигиена 9" in text
    assert "Доставка: в очереди 2 · не доставлено 1" in text


def test_digest_escapes_titles_and_patterns():
    data = make_data(
        by_niche=(("<n>", 1),),
        by_chat=(ChatDigestRow("<b>Chat</b> & co", 1, 2, False),),
        rules=(RuleDigestRow("<k>", 1, '<script>"x"</script>', 1),),
    )

    text = "\n".join(render_digest(data, MSK))

    for raw in ("<n>", "<b>Chat</b>", "<script>", "<k>"):
        assert raw not in text
    assert "&lt;b&gt;Chat&lt;/b&gt; &amp; co" in text
    assert "&lt;script&gt;&quot;x&quot;&lt;/script&gt;" in text


def test_digest_splits_on_line_boundaries_within_budget():
    chats = tuple(ChatDigestRow(f"Chat number {i} " + "я" * 100, i, i * 10, False) for i in range(200))
    data = make_data(by_chat=chats)

    messages = render_digest(data, MSK)

    assert len(messages) > 1
    for message in messages:
        assert utf16_len(visible(message)) <= LIMIT
    joined = "\n".join(messages)
    for i in range(200):
        assert f"Chat number {i} " in joined
    # never mid-line: every chat line is whole in exactly one message
    for chat in chats:
        line = f"• {chat.title}: {chat.leads} лидов / {chat.messages} сообщений"
        assert sum(line in message.split("\n") for message in messages) == 1


def test_one_overlong_line_is_hard_split_by_units():
    data = make_data(by_chat=(ChatDigestRow("😀" * 5000, 1, 1, False),))

    messages = render_digest(data, MSK)

    assert len(messages) > 1
    for message in messages:
        assert utf16_len(visible(message)) <= LIMIT
        message.encode("utf-16-le")


def test_rules_beyond_ten_fold_into_the_d107_remainder_line():
    counts = (9, 8, 7, 6, 5, 4, 3, 2, 2, 2, 2, 1, 1)
    data = make_data(rules=rules(*counts))

    text = render_digest(data, MSK)[0]

    lines = text.split("\n")
    listed = [line for line in lines if line.startswith("• keyword#")]
    assert [line.rsplit(": ", 1)[1] for line in listed] == [str(n) for n in counts[:10]]
    assert lines.count("… ещё 3 правил: 4 лидов") == 1
    assert len(REMAINDER.findall(text)) == 1
    assert "keyword#11 " not in text and "keyword#13 " not in text


def test_ten_or_fewer_rules_have_no_remainder_line():
    for count in (10, 3, 1):
        data = make_data(rules=rules(*([2] * count)))

        text = render_digest(data, MSK)[0]

        assert sum(line.startswith("• keyword#") for line in text.split("\n")) == count
        assert "…" not in text


def test_remainder_wording_is_fixed_for_one_rule_beyond():
    text = render_digest(make_data(rules=rules(*([3] * 11))), MSK)[0]

    assert "… ещё 1 правил: 3 лидов" in text.split("\n")


# --- schedule ------------------------------------------------------------------------

DIGEST_TIME = "09:00"  # in MSK (UTC+3) that is 06:00 UTC


def utc(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 11, 1, hour, minute, tzinfo=UTC) + timedelta(days=day - 1)


def test_most_recent_due_picks_today_or_yesterday():
    assert most_recent_due(utc(30, 7), DIGEST_TIME, MSK) == utc(30, 6)
    assert most_recent_due(utc(30, 6), DIGEST_TIME, MSK) == utc(30, 6)
    assert most_recent_due(utc(30, 5, 59), DIGEST_TIME, MSK) == utc(29, 6)


def test_is_due_rules():
    now = utc(30, 7)

    assert is_due(now, None, DIGEST_TIME, MSK)
    assert is_due(now, utc(29, 6), DIGEST_TIME, MSK)  # yesterday's send, today's slot passed
    assert is_due(now, utc(30, 5, 59), DIGEST_TIME, MSK)
    assert not is_due(now, utc(30, 6), DIGEST_TIME, MSK)  # sent at the scheduled instant
    assert not is_due(now, utc(30, 6, 30), DIGEST_TIME, MSK)
    assert not is_due(utc(30, 5), utc(29, 6, 1), DIGEST_TIME, MSK)  # today's slot not yet


def test_single_catch_up_after_multi_day_downtime():
    last_sent = utc(26, 6)
    back_online = utc(30, 12)

    assert is_due(back_online, last_sent, DIGEST_TIME, MSK)
    # one send clears every missed slot: a single digest, not one per missed day
    assert not is_due(back_online, back_online, DIGEST_TIME, MSK)
    assert not is_due(back_online + timedelta(hours=10), back_online, DIGEST_TIME, MSK)
    assert is_due(utc(31, 6, 1), back_online, DIGEST_TIME, MSK)


def test_next_due_is_strictly_in_the_future():
    assert next_due(utc(30, 5), DIGEST_TIME, MSK) == utc(30, 6)
    assert next_due(utc(30, 6), DIGEST_TIME, MSK) == utc(31, 6)  # strictly after
    assert next_due(utc(30, 7), DIGEST_TIME, MSK) == utc(31, 6)
    for now in (utc(30, 0), utc(30, 6), utc(30, 23, 59)):
        assert next_due(now, DIGEST_TIME, MSK) > now


def test_schedule_uses_the_display_zone():
    # 21:30 UTC on the 29th is already 00:30 on the 30th in MSK, past the 00:15 slot there
    assert most_recent_due(utc(29, 21, 30), "00:15", MSK) == utc(29, 21, 15)
    assert next_due(utc(29, 21, 30), "00:15", MSK) == utc(30, 21, 15)
    # the same moment in UTC lands on a different calendar day and slot
    assert most_recent_due(utc(29, 21, 30), "00:15", UTC) == utc(29, 0, 15)
    assert next_due(utc(29, 21, 30), "00:15", UTC) == utc(30, 0, 15)
