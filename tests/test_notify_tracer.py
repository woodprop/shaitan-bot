"""Tracer slice for the notifier (Phase 4, plan 04-01): one lead becomes one delivered card.

Real SQLite schema v4, the real pure renderer and the real notifier loop; only the network is
faked (:class:`notify_support.FakeSender`).
"""

from __future__ import annotations

import asyncio

import pytest
from lead_support import fetch_all
from notify_support import (
    LEADS_CHAT,
    FakeClock,
    FakeSender,
    make_settings,
    open_notify_db,
    seed_pending_lead,
)

from shaitan.db import add_chat
from shaitan.notify.links import deep_link
from shaitan.notify.outbox import notify_once, run_notifier

_DELIVERY_ROW = (
    "SELECT tg_notified_at IS NOT NULL, tg_message_id, tg_delivery, tg_notify_attempts "
    "FROM leads"
)


@pytest.fixture
async def notify_db(tmp_path):
    conn, niche_id, lock = await open_notify_db(tmp_path)
    try:
        yield conn, niche_id, lock
    finally:
        await conn.close()


async def test_one_lead_becomes_one_card_and_is_marked(notify_db, tmp_path):
    conn, niche_id, lock = notify_db
    settings = make_settings(tmp_path)
    clock = FakeClock()
    sender = FakeSender(lock=lock)
    await seed_pending_lead(conn, niche_id, 1)

    delivered = await notify_once(conn, lock, sender, settings, now=clock.now)

    assert delivered == 1
    assert len(sender.calls) == 1
    call = sender.calls[0]
    assert call.chat_id == settings.notify_leads_chat_id == LEADS_CHAT
    assert call.parse_html is True
    assert sender.lock_held_during_send == [False]  # the network call is outside the lock
    assert "Ann Lee" in call.text
    assert "@ann" in call.text
    assert "id <code>1001</code>" in call.text
    assert "Test Chat" in call.text
    assert "2026-11-29 10:00:00 UTC" in call.text
    assert "keyword#1" in call.text
    assert "repair" in call.text
    assert "Нужен ремонт квартиры!" in call.text
    assert "https://t.me/testchat/1" in call.text
    assert "01938e6a-0000-7000-8000-000000000001" in call.text
    assert await fetch_all(conn, _DELIVERY_ROW) == [(1, 1000, "card", 1)]
    sent_at = await fetch_all(conn, "SELECT tg_notified_at FROM leads")
    assert sent_at == [("2026-11-30T12:00:00.000Z",)]


async def test_second_pass_sends_nothing(notify_db, tmp_path):
    conn, niche_id, lock = notify_db
    settings = make_settings(tmp_path)
    sender = FakeSender()
    await seed_pending_lead(conn, niche_id, 1)

    assert await notify_once(conn, lock, sender, settings) == 1
    assert await notify_once(conn, lock, sender, settings) == 0

    assert len(sender.calls) == 1
    assert await fetch_all(conn, _DELIVERY_ROW) == [(1, 1000, "card", 1)]


async def test_failing_send_leaves_the_lead_pending_then_delivers_once(
    notify_db, tmp_path, caplog
):
    conn, niche_id, lock = notify_db
    settings = make_settings(tmp_path)
    await seed_pending_lead(conn, niche_id, 1)

    caplog.set_level("INFO", logger="shaitan.notify.outbox")
    failing = FakeSender([RuntimeError("secret message text must not be stored")])
    assert await notify_once(conn, lock, failing, settings) == 0  # never raises

    assert await fetch_all(
        conn, "SELECT tg_notified_at, tg_notify_attempts, tg_last_error FROM leads"
    ) == [(None, 1, "RuntimeError")]
    assert "secret message text" not in caplog.text
    assert "RuntimeError" in caplog.text

    working = FakeSender()
    assert await notify_once(conn, lock, working, settings) == 1
    assert await notify_once(conn, lock, working, settings) == 0

    assert len(working.calls) == 1
    assert await fetch_all(conn, _DELIVERY_ROW) == [(1, 1000, "card", 2)]
    assert await fetch_all(conn, "SELECT tg_last_error, tg_maybe_sent FROM leads") == [(None, 0)]


async def test_card_escapes_markup_and_omits_missing_username(notify_db, tmp_path):
    conn, niche_id, lock = notify_db
    settings = make_settings(tmp_path)
    sender = FakeSender()
    await seed_pending_lead(
        conn,
        niche_id,
        1,
        sender_username=None,
        sender_display_name='<b>Evil</b> & "Co"',
        chat_title="<i>Title</i>",
        pattern="<script>x</script>",
        raw_text='<a href="http://evil">click</a> & more',
    )

    await notify_once(conn, lock, sender, settings)

    text = sender.calls[0].text
    assert "&lt;b&gt;Evil&lt;/b&gt; &amp; &quot;Co&quot;" in text
    assert "&lt;i&gt;Title&lt;/i&gt;" in text
    assert "&lt;script&gt;x&lt;/script&gt;" in text
    assert "&lt;a href=&quot;http://evil&quot;&gt;click&lt;/a&gt; &amp; more" in text
    for raw in ("<b>Evil", "<i>Title", "<script>", '<a href="http://evil">'):
        assert raw not in text
    assert " · @" not in text  # no @username segment when the sender has none


async def test_card_uses_the_retention_placeholder_when_raw_text_is_null(notify_db, tmp_path):
    conn, niche_id, lock = notify_db
    sender = FakeSender()
    await seed_pending_lead(conn, niche_id, 1, raw_text=None)

    assert await notify_once(conn, lock, sender, make_settings(tmp_path)) == 1

    assert "[текст удалён по сроку хранения]" in sender.calls[0].text


async def test_basic_group_card_shows_the_unavailable_link_line(notify_db, tmp_path):
    conn, niche_id, lock = notify_db
    sender = FakeSender()
    await add_chat(conn, -555, "Basic Group", None)
    await seed_pending_lead(conn, niche_id, 1, chat_id=-555, chat_title="Basic Group")

    assert await notify_once(conn, lock, sender, make_settings(tmp_path)) == 1

    text = sender.calls[0].text
    assert "ссылка недоступна (обычная группа)" in text
    assert "t.me" not in text


async def test_equal_created_at_leads_are_two_cards_in_lead_id_order(notify_db, tmp_path):
    conn, niche_id, lock = notify_db
    sender = FakeSender()
    # Inserted in reverse order; both carry the default identical created_at.
    await seed_pending_lead(conn, niche_id, 2)
    await seed_pending_lead(conn, niche_id, 1)

    assert await notify_once(conn, lock, sender, make_settings(tmp_path)) == 2

    assert len(sender.calls) == 2
    assert "000000000001" in sender.calls[0].text
    assert "000000000002" in sender.calls[1].text
    assert await fetch_all(
        conn, "SELECT lead_id, tg_message_id FROM leads ORDER BY lead_id"
    ) == [
        ("01938e6a-0000-7000-8000-000000000001", 1000),
        ("01938e6a-0000-7000-8000-000000000002", 1001),
    ]


async def test_empty_outbox_sends_nothing(notify_db, tmp_path):
    conn, _, lock = notify_db
    sender = FakeSender()

    assert await notify_once(conn, lock, sender, make_settings(tmp_path)) == 0

    assert sender.calls == []


async def test_run_notifier_reacts_to_wake_without_waiting_for_the_poll(notify_db, tmp_path):
    conn, niche_id, lock = notify_db
    settings = make_settings(tmp_path, notify_poll_interval_s=3600)
    sender = FakeSender()
    wake = asyncio.Event()
    task = asyncio.create_task(run_notifier(conn, lock, sender, settings, wake))
    try:
        await asyncio.sleep(0.05)  # the first pass finds nothing and parks on the wake wait
        assert sender.calls == []

        async with lock:
            await seed_pending_lead(conn, niche_id, 1)
        wake.set()

        async with asyncio.timeout(5):
            while not sender.calls:
                await asyncio.sleep(0.01)
        assert len(sender.calls) == 1
    finally:
        task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.parametrize(
    ("chat_id", "username", "message_id", "expected"),
    [
        (-1001234567890, "testchat", 7, "https://t.me/testchat/7"),
        (-1001234567890, None, 7, "https://t.me/c/1234567890/7"),
        (-1001234567890, 'bad"><x', 7, "https://t.me/c/1234567890/7"),
        (-1001234567890, "abcd", 7, "https://t.me/c/1234567890/7"),  # too short for a username
        (-555, None, 7, None),
        (-100, None, 7, None),
        (-1001234567890, "testchat", 0, None),
    ],
)
def test_deep_link_forms(chat_id, username, message_id, expected):
    assert deep_link(chat_id, username, message_id) == expected
