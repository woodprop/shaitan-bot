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
from lead_support import build_engine, fetch_all, make_item
from notify_support import (
    LEADS_CHAT,
    TEST_BOT_TOKEN,
    FakeClock,
    FakeSender,
    make_settings,
    open_notify_db,
    seed_pending_lead,
)

from shaitan.lead import worker
from shaitan.lead.clock import format_ts
from shaitan.lead.items import WORKER_STOP
from shaitan.notify import outbox
from shaitan.notify.card import LABEL_DUPLICATE, LABEL_LATE, utf16_len
from shaitan.notify.errors import (
    DestinationError,
    PermanentSendError,
    RetryAfter,
    TransientSendError,
)
from shaitan.notify.outbox import (
    NotifierState,
    PassResult,
    count_pending,
    mark_card_sent,
    mark_failed,
    notify_pass,
    run_notifier,
)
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

    order = [c.text.rstrip().splitlines()[-1][-19:-7] for c in sender.calls]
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


# --- destination pause, probing, restart, ingest independence, the loop (Task 2) -------------

_ADMIN_CHAT = -1005550000001
_PENDING_COUNT = "SELECT COUNT(*) FROM leads WHERE tg_notified_at IS NULL AND tg_failed_at IS NULL"


def _criticals(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelname == "CRITICAL"]


async def _wait_until(predicate, timeout: float = 5.0) -> None:
    async with asyncio.timeout(timeout):
        while not await predicate():
            await asyncio.sleep(0.01)


async def test_destination_error_pauses_logs_critical_once_and_fails_no_lead(
    notify_db, tmp_path, caplog
):
    conn, niche_id, lock = notify_db
    settings = make_settings(tmp_path)
    clock = FakeClock()
    sender = FakeSender([DestinationError("chat_not_found")])
    state = NotifierState()
    await seed_pending_lead(conn, niche_id, 1)
    caplog.set_level("INFO", logger="shaitan.notify.outbox")

    result = await _pass(conn, lock, sender, settings, state, clock)

    assert result == PassResult(0, float(settings.notify_backoff_max_s), True)
    assert state.paused
    assert len(_criticals(caplog)) == 1
    assert "chat_not_found" in _criticals(caplog)[0]
    assert await fetch_all(conn, _STATE_ROW) == [(0, 1, "chat_not_found", 0, 0)]


async def test_destination_migration_target_is_logged_for_the_operator(
    notify_db, tmp_path, caplog
):
    conn, niche_id, lock = notify_db
    settings = make_settings(tmp_path)
    clock = FakeClock()
    sender = FakeSender([DestinationError("migrated", migrate_to=-1009990000001)])
    await seed_pending_lead(conn, niche_id, 1)
    caplog.set_level("INFO", logger="shaitan.notify.outbox")

    await _pass(conn, lock, sender, settings, NotifierState(), clock)

    assert "migrate_to=-1009990000001" in _criticals(caplog)[0]
    assert await fetch_all(conn, "SELECT tg_failed_at FROM leads") == [(None,)]


async def test_paused_notifier_probes_read_only_and_sends_no_card(notify_db, tmp_path):
    conn, niche_id, lock = notify_db
    clock = FakeClock()
    sender = FakeSender()
    sender.probe_outcomes = [DestinationError("chat_not_found"), DestinationError("chat_not_found")]
    await seed_pending_lead(conn, niche_id, 1)

    with_admin = make_settings(tmp_path, notify_admin_chat_id=_ADMIN_CHAT)
    first = await _pass(conn, lock, sender, with_admin, NotifierState(paused=True), clock)
    same_chat = make_settings(tmp_path)
    second = await _pass(conn, lock, sender, same_chat, NotifierState(paused=True), clock)

    expected = PassResult(0, float(with_admin.notify_backoff_max_s), True)
    assert first == second == expected
    assert sender.probe_calls == [(LEADS_CHAT, _ADMIN_CHAT), (LEADS_CHAT,)]
    assert sender.calls == []


async def test_failed_probe_keeps_the_pause_without_a_second_critical(
    notify_db, tmp_path, caplog
):
    conn, niche_id, lock = notify_db
    settings = make_settings(tmp_path)
    clock = FakeClock()
    sender = FakeSender([DestinationError("chat_not_found")])
    sender.probe_outcomes = [DestinationError("chat_not_found")] * 2
    state = NotifierState()
    await seed_pending_lead(conn, niche_id, 1)
    caplog.set_level("INFO", logger="shaitan.notify.outbox")

    results = [await _pass(conn, lock, sender, settings, state, clock) for _ in range(3)]

    assert all(r == PassResult(0, float(settings.notify_backoff_max_s), True) for r in results)
    assert len(sender.probe_calls) == 2
    assert len(sender.calls) == 1
    assert len(_criticals(caplog)) == 1
    assert state.paused
    assert state.critical_logged
    assert await fetch_all(conn, _STATE_ROW) == [(0, 1, "chat_not_found", 0, 0)]


async def test_successful_probe_resumes_and_delivers_in_order(notify_db, tmp_path, caplog):
    conn, niche_id, lock = notify_db
    settings = make_settings(tmp_path)
    clock = FakeClock()
    sender = FakeSender()
    state = NotifierState(paused=True, critical_logged=True)
    await seed_pending_lead(conn, niche_id, 2)
    await seed_pending_lead(conn, niche_id, 1)
    caplog.set_level("INFO", logger="shaitan.notify.outbox")

    result = await _pass(conn, lock, sender, settings, state, clock)

    assert result == PassResult(2, None, False)
    assert not state.paused
    assert not state.critical_logged
    assert sender.probe_calls == [(LEADS_CHAT,)]
    assert "000000000001" in sender.calls[0].text
    assert "000000000002" in sender.calls[1].text
    recovered = [r for r in caplog.records if "destination recovered" in r.getMessage()]
    assert len(recovered) == 1
    assert recovered[0].levelname == "INFO"


async def test_transient_probe_failure_keeps_the_pause(notify_db, tmp_path):
    conn, niche_id, lock = notify_db
    settings = make_settings(tmp_path)
    clock = FakeClock()
    sender = FakeSender()
    sender.probe_outcomes = [TransientSendError("network")]
    state = NotifierState(paused=True)
    await seed_pending_lead(conn, niche_id, 1)

    result = await _pass(conn, lock, sender, settings, state, clock)

    assert result == PassResult(0, float(settings.notify_backoff_max_s), True)
    assert state.paused
    assert sender.calls == []
    assert await fetch_all(conn, _PENDING_COUNT) == [(1,)]


async def test_ingest_keeps_committing_while_the_notifier_is_paused(notify_db, tmp_path):
    conn, _, lock = notify_db
    settings = make_settings(tmp_path)
    engine = await build_engine(tmp_path / "shaitan.db", settings)
    sender = FakeSender([DestinationError("chat_not_found")])
    sender.probe_outcomes = [DestinationError("chat_not_found")] * 50
    wake = asyncio.Event()
    queue: asyncio.Queue = asyncio.Queue()

    notifier = asyncio.create_task(run_notifier(conn, lock, sender, settings, wake))
    try:
        worker_task = asyncio.create_task(
            worker.run_worker(conn, engine, queue, settings, lock, wake=wake)
        )
        for n in range(1, 6):
            queue.put_nowait(make_item(message_id=n, sender_id=100 + n))
        queue.put_nowait(WORKER_STOP)
        await asyncio.wait_for(worker_task, 5)

        async def attempted() -> bool:
            return bool(sender.calls)

        await _wait_until(attempted)

        assert await fetch_all(conn, "SELECT COUNT(*) FROM leads") == [(5,)]
        assert await fetch_all(conn, _PENDING_COUNT) == [(5,)]
        assert await fetch_all(
            conn, "SELECT COUNT(*) FROM leads WHERE tg_failed_at IS NOT NULL"
        ) == [(0,)]
    finally:
        notifier.cancel()
    with pytest.raises(asyncio.CancelledError):
        await notifier


async def test_every_accumulated_lead_is_delivered_exactly_once_after_recovery(
    notify_db, tmp_path
):
    conn, niche_id, lock = notify_db
    settings = make_settings(tmp_path)
    clock = FakeClock()
    sender = FakeSender([DestinationError("chat_not_found")])
    state = NotifierState()
    for n in range(1, 6):
        await seed_pending_lead(conn, niche_id, n)

    down = await _pass(conn, lock, sender, settings, state, clock)
    recovered = await _pass(conn, lock, sender, settings, state, clock)

    assert down.paused
    assert recovered == PassResult(5, None, False)
    # One refused call for lead 1, then five cards, in order, each lead exactly once.
    delivered = sender.calls[1:]
    assert [f"{n:012d}" in c.text for n, c in enumerate(delivered, start=1)] == [True] * 5
    assert len(sender.calls) == 6
    assert await fetch_all(conn, _PENDING_COUNT) == [(0,)]
    assert await fetch_all(conn, "SELECT tg_notify_attempts FROM leads ORDER BY lead_id") == [
        (2,),
        (1,),
        (1,),
        (1,),
        (1,),
    ]

    again = await _pass(conn, lock, sender, settings, NotifierState(), clock)

    assert again == PassResult(0, None, False)
    assert len(sender.calls) == 6


async def test_restart_does_not_resend_delivered_leads(notify_db, tmp_path):
    conn, niche_id, lock = notify_db
    settings = make_settings(tmp_path)
    clock = FakeClock()
    first_run = FakeSender()
    await seed_pending_lead(conn, niche_id, 1)
    await seed_pending_lead(conn, niche_id, 2)

    await _pass(conn, lock, first_run, settings, NotifierState(), clock)
    after_restart = FakeSender()
    result = await _pass(conn, lock, after_restart, settings, NotifierState(), clock)

    assert len(first_run.calls) == 2
    assert result == PassResult(0, None, False)
    assert after_restart.calls == []


async def test_restart_resends_an_ambiguous_lead_once_with_the_duplicate_line(
    notify_db, tmp_path
):
    conn, niche_id, lock = notify_db
    settings = make_settings(tmp_path)
    clock = FakeClock()
    before = FakeSender([TransientSendError("timeout", ambiguous=True)])
    await seed_pending_lead(conn, niche_id, 1)

    await _pass(conn, lock, before, settings, NotifierState(), clock)
    after = FakeSender()
    await _pass(conn, lock, after, settings, NotifierState(), clock)
    again = FakeSender()
    await _pass(conn, lock, again, settings, NotifierState(), clock)

    assert LABEL_DUPLICATE not in before.calls[0].text
    assert len(after.calls) == 1
    assert LABEL_DUPLICATE in after.calls[0].text
    assert again.calls == []


async def test_run_notifier_backoff_is_not_cut_short_by_wake(notify_db, tmp_path):
    conn, niche_id, lock = notify_db
    settings = make_settings(tmp_path, notify_poll_interval_s=3600)
    sender = FakeSender([TransientSendError("network", ambiguous=True)])
    wake = asyncio.Event()
    stop = asyncio.Event()
    release = asyncio.Event()
    slept: list[float] = []

    async def gated_sleep(seconds: float) -> None:
        slept.append(seconds)
        await release.wait()

    await seed_pending_lead(conn, niche_id, 1)
    task = asyncio.create_task(
        run_notifier(conn, lock, sender, settings, wake, stop=stop, sleep=gated_sleep, rand=_half)
    )
    try:
        async with asyncio.timeout(5):
            while not slept:
                await asyncio.sleep(0.01)
        for _ in range(5):
            wake.set()
            await asyncio.sleep(0.01)

        assert slept == [backoff_delay(1, base_s=2.0, cap_s=300.0, rand=0.5)]
        assert len(sender.calls) == 1  # the wake did not start another pass

        release.set()

        async def delivered() -> bool:
            return await fetch_all(conn, _PENDING_COUNT) == [(0,)]

        await _wait_until(delivered)
        stop.set()
        await asyncio.wait_for(task, 5)
    finally:
        if not task.done():
            task.cancel()

    assert len(sender.calls) == 2
    assert slept == [backoff_delay(1, base_s=2.0, cap_s=300.0, rand=0.5)]


async def test_run_notifier_stops_after_the_in_flight_pass(notify_db, tmp_path):
    conn, niche_id, lock = notify_db
    settings = make_settings(tmp_path, notify_poll_interval_s=3600)
    wake = asyncio.Event()
    stop = asyncio.Event()

    class StopOnSend(FakeSender):
        async def send_text(self, *args, **kwargs):
            stop.set()
            return await super().send_text(*args, **kwargs)

    sender = StopOnSend()
    await seed_pending_lead(conn, niche_id, 1)
    await seed_pending_lead(conn, niche_id, 2)

    await asyncio.wait_for(run_notifier(conn, lock, sender, settings, wake, stop=stop), timeout=5)

    assert len(sender.calls) == 1
    assert await fetch_all(conn, _STATE_ROW) == [(1, 1, None, 0, 0), (0, 0, None, 0, 0)]


async def test_run_notifier_survives_an_unexpected_pass_exception_and_logs_frames_only(
    notify_db, tmp_path, monkeypatch, caplog
):
    conn, niche_id, lock = notify_db
    settings = make_settings(tmp_path, notify_poll_interval_s=3600)
    clock = FakeClock()
    sender = FakeSender()
    wake = asyncio.Event()
    stop = asyncio.Event()
    real = outbox.notify_pass
    calls = {"n": 0}

    async def flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("SECRET-PASS-TEXT")
        return await real(*args, **kwargs)

    monkeypatch.setattr(outbox, "notify_pass", flaky)
    await seed_pending_lead(conn, niche_id, 1)
    caplog.set_level("INFO", logger="shaitan.notify.outbox")
    task = asyncio.create_task(
        run_notifier(conn, lock, sender, settings, wake, stop=stop, sleep=clock.sleep)
    )
    try:

        async def delivered() -> bool:
            return await fetch_all(conn, _PENDING_COUNT) == [(0,)]

        await _wait_until(delivered)
        stop.set()
        await asyncio.wait_for(task, 5)
    finally:
        if not task.done():
            task.cancel()

    assert clock.sleeps == [3600]  # one poll interval after the failed pass
    assert "exc_type=RuntimeError" in caplog.text
    assert "frames=" in caplog.text
    assert "SECRET-PASS-TEXT" not in caplog.text
    assert len(sender.calls) == 1


async def test_count_pending(notify_db, tmp_path):
    conn, niche_id, lock = notify_db
    for n in (1, 2, 3):
        await seed_pending_lead(conn, niche_id, n)

    assert await count_pending(conn, lock) == 3

    async with lock:
        await mark_card_sent(
            conn,
            "01938e6a-0000-7000-8000-000000000001",
            sent_at="2026-11-30T12:00:00.000Z",
            message_id=1,
        )
        await mark_failed(
            conn,
            "01938e6a-0000-7000-8000-000000000002",
            error="bad_request",
            failed_at="2026-11-30T12:00:00.000Z",
        )

    assert await count_pending(conn, lock) == 1
