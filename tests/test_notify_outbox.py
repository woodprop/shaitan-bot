"""Delivery policy of the notifier outbox (Phase 4, plan 04-07).

Every send outcome has a defined, loss-free consequence. The tests run the real
``notify_pass`` over real SQLite (schema v4) with scripted ``FakeSender`` outcomes; only the
network is faked. Waits are returned by ``notify_pass`` and never slept inside it, so they are
asserted exactly with an injected ``rand``.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
from lead_support import fetch_all
from notify_support import (
    TEST_BOT_TOKEN,
    FakeClock,
    FakeSender,
    make_settings,
    open_notify_db,
    seed_pending_lead,
)

from shaitan.lead.clock import format_ts
from shaitan.notify import outbox
from shaitan.notify.card import LABEL_DUPLICATE, LABEL_LATE, utf16_len
from shaitan.notify.errors import (
    PermanentSendError,
    RetryAfter,
    TransientSendError,
)
from shaitan.notify.outbox import NotifierState, PassResult, notify_pass
from shaitan.notify.pacing import backoff_delay

_STATE_ROW = (
    "SELECT tg_notified_at IS NOT NULL, tg_notify_attempts, tg_last_error, "
    "tg_failed_at IS NOT NULL, tg_maybe_sent FROM leads ORDER BY lead_id"
)
_LATE_WORDS = LABEL_LATE.split("{")[0].strip()


def _half() -> float:
    return 0.5


@pytest.fixture
async def notify_db(tmp_path):
    conn, niche_id, lock = await open_notify_db(tmp_path)
    try:
        yield conn, niche_id, lock
    finally:
        await conn.close()


async def _pass(conn, lock, sender, settings, state, clock, **kwargs) -> PassResult:
    kwargs.setdefault("rand", _half)
    return await notify_pass(conn, lock, sender, settings, state, now=clock.now, **kwargs)


async def test_429_waits_retry_after_plus_jitter_and_is_not_a_failure(notify_db, tmp_path):
    conn, niche_id, lock = notify_db
    settings = make_settings(tmp_path)
    clock = FakeClock()
    sender = FakeSender([RetryAfter(7), 555])
    state = NotifierState()
    await seed_pending_lead(conn, niche_id, 1)

    first = await _pass(conn, lock, sender, settings, state, clock)

    assert first == PassResult(0, 7.5, False)
    assert await fetch_all(conn, _STATE_ROW) == [(0, 1, "retry_after", 0, 0)]
    assert state.consecutive_failures == 0
    assert not state.paused

    second = await _pass(conn, lock, sender, settings, state, clock)

    assert second == PassResult(1, None, False)
    assert await fetch_all(conn, _STATE_ROW) == [(1, 2, None, 0, 0)]
    assert await fetch_all(conn, "SELECT tg_message_id, tg_delivery FROM leads") == [(555, "card")]


async def test_transient_backoff_follows_full_jitter_to_the_cap_and_never_drops(
    notify_db, tmp_path
):
    conn, niche_id, lock = notify_db
    settings = make_settings(tmp_path, notify_backoff_max_s=20)
    clock = FakeClock()
    sender = FakeSender([TransientSendError("network", ambiguous=True)] * 8)
    state = NotifierState()
    await seed_pending_lead(conn, niche_id, 1)

    waits = []
    for _ in range(8):
        result = await _pass(conn, lock, sender, settings, state, clock)
        assert result.sent == 0
        assert not result.paused
        waits.append(result.wait_s)
        assert await fetch_all(conn, "SELECT tg_failed_at FROM leads") == [(None,)]

    expected = [backoff_delay(n, base_s=2.0, cap_s=20.0, rand=0.5) for n in range(1, 9)]
    assert waits == expected
    assert waits[5] == backoff_delay(6, base_s=2.0, cap_s=20.0, rand=0.5)
    assert waits[-1] == 10.0  # capped: 0.5 * 20
    assert state.consecutive_failures == 8

    final = await _pass(conn, lock, sender, settings, state, clock)

    assert final == PassResult(1, None, False)
    assert len(sender.calls) == 9
    assert state.consecutive_failures == 0
    assert await fetch_all(conn, _STATE_ROW) == [(1, 9, None, 0, 0)]


async def test_ambiguity_flag_is_set_then_cleared_by_a_definite_success(notify_db, tmp_path):
    conn, niche_id, lock = notify_db
    settings = make_settings(tmp_path)
    clock = FakeClock()
    sender = FakeSender([TransientSendError("network", ambiguous=True)])
    state = NotifierState()
    await seed_pending_lead(conn, niche_id, 1)

    await _pass(conn, lock, sender, settings, state, clock)

    assert await fetch_all(conn, _STATE_ROW) == [(0, 1, "network", 0, 1)]
    assert LABEL_DUPLICATE not in sender.calls[0].text

    await _pass(conn, lock, sender, settings, state, clock)

    assert LABEL_DUPLICATE in sender.calls[1].text
    assert await fetch_all(conn, _STATE_ROW) == [(1, 2, None, 0, 0)]


async def test_ambiguity_flag_is_sticky_through_a_429(notify_db, tmp_path):
    conn, niche_id, lock = notify_db
    settings = make_settings(tmp_path)
    clock = FakeClock()
    sender = FakeSender([TransientSendError("timeout", ambiguous=True), RetryAfter(1)])
    state = NotifierState()
    await seed_pending_lead(conn, niche_id, 1)

    await _pass(conn, lock, sender, settings, state, clock)
    await _pass(conn, lock, sender, settings, state, clock)

    assert await fetch_all(conn, _STATE_ROW) == [(0, 2, "retry_after", 0, 1)]
    assert LABEL_DUPLICATE in sender.calls[1].text

    await _pass(conn, lock, sender, settings, state, clock)

    assert LABEL_DUPLICATE in sender.calls[2].text
    assert await fetch_all(conn, _STATE_ROW) == [(1, 3, None, 0, 0)]


async def test_non_ambiguous_transient_does_not_set_the_flag(notify_db, tmp_path):
    conn, niche_id, lock = notify_db
    settings = make_settings(tmp_path)
    clock = FakeClock()
    sender = FakeSender([TransientSendError("connect_failed", ambiguous=False)])
    state = NotifierState()
    await seed_pending_lead(conn, niche_id, 1)

    await _pass(conn, lock, sender, settings, state, clock)

    assert await fetch_all(conn, _STATE_ROW) == [(0, 1, "connect_failed", 0, 0)]

    await _pass(conn, lock, sender, settings, state, clock)

    assert LABEL_DUPLICATE not in sender.calls[1].text


async def test_permanent_400_retries_once_as_plain_text(notify_db, tmp_path):
    conn, niche_id, lock = notify_db
    settings = make_settings(tmp_path)
    clock = FakeClock()
    sender = FakeSender([PermanentSendError("bad_request"), 42])
    await seed_pending_lead(conn, niche_id, 1)

    result = await _pass(conn, lock, sender, settings, NotifierState(), clock)

    assert result == PassResult(1, None, False)
    assert [c.parse_html for c in sender.calls] == [True, False]
    assert "<" not in sender.calls[1].text
    assert await fetch_all(conn, _STATE_ROW) == [(1, 2, None, 0, 0)]
    assert await fetch_all(conn, "SELECT tg_message_id, tg_delivery FROM leads") == [(42, "card")]


async def test_second_permanent_400_marks_failed_and_does_not_block_later_leads(
    notify_db, tmp_path
):
    conn, niche_id, lock = notify_db
    settings = make_settings(tmp_path)
    clock = FakeClock()
    sender = FakeSender([PermanentSendError("bad_request"), PermanentSendError("bad_request"), 9])
    await seed_pending_lead(conn, niche_id, 1)
    await seed_pending_lead(conn, niche_id, 2)

    result = await _pass(conn, lock, sender, settings, NotifierState(), clock)

    assert result == PassResult(1, None, False)
    assert len(sender.calls) == 3
    assert await fetch_all(conn, _STATE_ROW) == [
        (0, 2, "bad_request", 1, 0),
        (1, 1, None, 0, 0),
    ]
    assert await fetch_all(conn, "SELECT tg_message_id FROM leads ORDER BY lead_id") == [
        (None,),
        (9,),
    ]

    again = await _pass(conn, lock, sender, settings, NotifierState(), clock)

    assert again == PassResult(0, None, False)
    assert len(sender.calls) == 3


async def test_failed_lead_is_retained_and_never_retried(notify_db, tmp_path):
    conn, niche_id, lock = notify_db
    settings = make_settings(tmp_path)
    clock = FakeClock()
    sender = FakeSender([PermanentSendError("message_too_long"), PermanentSendError("x")])
    await seed_pending_lead(conn, niche_id, 1)

    await _pass(conn, lock, sender, settings, NotifierState(), clock)
    for _ in range(3):
        await _pass(conn, lock, sender, settings, NotifierState(), clock)

    assert len(sender.calls) == 2
    assert await fetch_all(conn, "SELECT COUNT(*) FROM leads") == [(1,)]
    assert await fetch_all(conn, _STATE_ROW) == [(0, 2, "x", 1, 0)]
    assert await fetch_all(conn, "SELECT tg_last_error FROM leads") == [("x",)]


async def test_plain_fallback_is_markup_free_and_at_most_4000_units(notify_db, tmp_path):
    conn, niche_id, lock = notify_db
    settings = make_settings(tmp_path)
    clock = FakeClock()
    sender = FakeSender([PermanentSendError("message_too_long"), 3])
    await seed_pending_lead(conn, niche_id, 1, raw_text="а & б " * 1500)

    await _pass(conn, lock, sender, settings, NotifierState(), clock)

    plain = sender.calls[1]
    assert plain.parse_html is False
    assert "<" not in plain.text
    assert "&lt;" not in plain.text
    assert "&amp;" not in plain.text
    assert utf16_len(plain.text) <= 4000


async def test_untyped_exception_is_transient_and_ambiguous(notify_db, tmp_path):
    conn, niche_id, lock = notify_db
    settings = make_settings(tmp_path)
    clock = FakeClock()
    sender = FakeSender([RuntimeError("secret body text")])
    await seed_pending_lead(conn, niche_id, 1)

    result = await _pass(conn, lock, sender, settings, NotifierState(), clock)

    assert result == PassResult(0, backoff_delay(1, base_s=2.0, cap_s=300.0, rand=0.5), False)
    assert await fetch_all(conn, _STATE_ROW) == [(0, 1, "RuntimeError", 0, 1)]


async def test_attempts_count_every_send_call(notify_db, tmp_path):
    conn, niche_id, lock = notify_db
    settings = make_settings(tmp_path)
    clock = FakeClock()
    sender = FakeSender([RetryAfter(1), TransientSendError("network"), 5])
    state = NotifierState()
    await seed_pending_lead(conn, niche_id, 1)

    for _ in range(3):
        await _pass(conn, lock, sender, settings, state, clock)

    assert len(sender.calls) == 3
    assert await fetch_all(conn, "SELECT tg_notify_attempts FROM leads") == [(3,)]


async def test_late_line_only_when_delayed(notify_db, tmp_path):
    conn, niche_id, lock = notify_db
    settings = make_settings(tmp_path, notify_late_after_s=300)
    clock = FakeClock()
    sender = FakeSender()
    await seed_pending_lead(
        conn, niche_id, 1, created_at=format_ts(clock.now() - timedelta(seconds=400))
    )
    await seed_pending_lead(
        conn, niche_id, 2, created_at=format_ts(clock.now() - timedelta(seconds=10))
    )

    await _pass(conn, lock, sender, settings, NotifierState(), clock)

    assert _LATE_WORDS in sender.calls[0].text
    assert "6 мин" in sender.calls[0].text
    assert _LATE_WORDS not in sender.calls[1].text


async def test_mark_failure_after_a_successful_send_is_retried(notify_db, tmp_path, monkeypatch):
    conn, niche_id, lock = notify_db
    settings = make_settings(tmp_path)
    clock = FakeClock()
    sender = FakeSender()
    await seed_pending_lead(conn, niche_id, 1)
    real = outbox.mark_card_sent
    calls = {"n": 0}

    async def flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("database is busy")
        return await real(*args, **kwargs)

    monkeypatch.setattr(outbox, "mark_card_sent", flaky)

    result = await _pass(conn, lock, sender, settings, NotifierState(), clock)

    assert result == PassResult(1, None, False)
    assert calls["n"] == 2
    assert len(sender.calls) == 1  # never sent twice
    assert await fetch_all(conn, _STATE_ROW) == [(1, 1, None, 0, 0)]


async def test_a_mark_that_keeps_failing_leaves_the_lead_for_a_marked_resend(
    notify_db, tmp_path, monkeypatch
):
    conn, niche_id, lock = notify_db
    settings = make_settings(tmp_path)
    clock = FakeClock()
    sender = FakeSender()
    await seed_pending_lead(conn, niche_id, 1)
    real = outbox.mark_card_sent
    calls = {"n": 0}

    async def broken(*args, **kwargs):
        calls["n"] += 1
        raise RuntimeError("database is gone")

    monkeypatch.setattr(outbox, "mark_card_sent", broken)

    result = await _pass(conn, lock, sender, settings, NotifierState(), clock)

    assert calls["n"] == 3
    assert result.sent == 0
    assert result.wait_s is not None
    assert result.wait_s > 0
    assert await fetch_all(conn, _STATE_ROW) == [(0, 1, "RuntimeError", 0, 1)]

    monkeypatch.setattr(outbox, "mark_card_sent", real)
    await _pass(conn, lock, sender, settings, NotifierState(), clock)

    assert len(sender.calls) == 2
    assert LABEL_DUPLICATE in sender.calls[1].text
    assert await fetch_all(conn, _STATE_ROW) == [(1, 2, None, 0, 0)]


async def test_send_happens_without_the_write_lock_and_a_commit_is_not_blocked(
    notify_db, tmp_path
):
    conn, niche_id, lock = notify_db
    settings = make_settings(tmp_path)
    clock = FakeClock()
    await seed_pending_lead(conn, niche_id, 1)

    class CommitDuringSend(FakeSender):
        async def send_text(self, *args, **kwargs):
            if not self.calls:
                # A worker commit while the card is on the wire must not wait for the send.
                async with asyncio.timeout(1), lock:
                    await seed_pending_lead(conn, niche_id, 99)
            return await super().send_text(*args, **kwargs)

    sender = CommitDuringSend(lock=lock)

    result = await _pass(conn, lock, sender, settings, NotifierState(), clock)

    assert sender.lock_held_during_send == [False, False]
    assert result.sent == 2
    assert await fetch_all(conn, "SELECT COUNT(*) FROM leads WHERE tg_notified_at IS NULL") == [
        (0,)
    ]


async def test_strict_fifo_by_created_at_then_lead_id(notify_db, tmp_path):
    conn, niche_id, lock = notify_db
    settings = make_settings(tmp_path)
    clock = FakeClock()
    sender = FakeSender()
    await seed_pending_lead(conn, niche_id, 1, created_at="2026-11-30T11:00:03.000Z")
    await seed_pending_lead(conn, niche_id, 3, created_at="2026-11-30T11:00:01.000Z")
    await seed_pending_lead(conn, niche_id, 2, created_at="2026-11-30T11:00:01.000Z")

    await _pass(conn, lock, sender, settings, NotifierState(), clock)

    order = [c.text.rstrip().rsplit("
", 1)[-1][-12:] for c in sender.calls]
    assert order == ["000000000002", "000000000003", "000000000001"]


async def test_transient_error_blocks_the_head_of_the_line(notify_db, tmp_path):
    conn, niche_id, lock = notify_db
    settings = make_settings(tmp_path)
    clock = FakeClock()
    sender = FakeSender([TransientSendError("network")])
    await seed_pending_lead(conn, niche_id, 1)
    await seed_pending_lead(conn, niche_id, 2)

    result = await _pass(conn, lock, sender, settings, NotifierState(), clock)

    assert result.sent == 0
    assert len(sender.calls) == 1  # the second lead was not attempted
    assert await fetch_all(conn, "SELECT tg_notify_attempts FROM leads ORDER BY lead_id") == [
        (1,),
        (0,),
    ]


async def test_logs_carry_ids_and_classes_never_text_or_token(notify_db, tmp_path, caplog):
    conn, niche_id, lock = notify_db
    settings = make_settings(tmp_path)
    clock = FakeClock()
    sender = FakeSender(
        [
            RetryAfter(3),
            RuntimeError("SECRET-EXC-TEXT"),
            PermanentSendError("bad_request"),
            PermanentSendError("bad_request"),
        ]
    )
    state = NotifierState()
    for n in (1, 2):
        await seed_pending_lead(
            conn,
            niche_id,
            n,
            raw_text="SECRET-BODY-TEXT",
            sender_display_name="Secret Person",
            chat_title="Secret Chat Title",
        )
    caplog.set_level("INFO", logger="shaitan.notify.outbox")

    for _ in range(4):
        await _pass(conn, lock, sender, settings, state, clock)

    assert caplog.records
    for needle in (
        "SECRET-BODY-TEXT",
        "SECRET-EXC-TEXT",
        "Secret Person",
        "Secret Chat Title",
        TEST_BOT_TOKEN,
    ):
        assert needle not in caplog.text
    assert "RuntimeError" in caplog.text
    assert "01938e6a-0000-7000-8000-000000000001" in caplog.text


async def test_second_pass_after_delivery_sends_nothing(notify_db, tmp_path):
    conn, niche_id, lock = notify_db
    settings = make_settings(tmp_path)
    clock = FakeClock()
    sender = FakeSender()
    await seed_pending_lead(conn, niche_id, 1)
    state = NotifierState()

    first = await _pass(conn, lock, sender, settings, state, clock)
    second = await _pass(conn, lock, sender, settings, state, clock)

    assert first.sent == 1
    assert second == PassResult(0, None, False)
    assert len(sender.calls) == 1


async def test_stop_set_during_a_send_lets_it_finish_and_skips_the_next_lead(
    notify_db, tmp_path
):
    conn, niche_id, lock = notify_db
    settings = make_settings(tmp_path)
    clock = FakeClock()
    stop = asyncio.Event()

    class StopOnSend(FakeSender):
        async def send_text(self, *args, **kwargs):
            stop.set()
            return await super().send_text(*args, **kwargs)

    sender = StopOnSend()
    await seed_pending_lead(conn, niche_id, 1)
    await seed_pending_lead(conn, niche_id, 2)

    result = await _pass(conn, lock, sender, settings, NotifierState(), clock, stop=stop)

    assert result.sent == 1
    assert len(sender.calls) == 1
    assert await fetch_all(conn, _STATE_ROW) == [(1, 1, None, 0, 0), (0, 0, None, 0, 0)]
