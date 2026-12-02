"""Burst control of the notifier outbox (Phase 4, plan 04-08; NOTIFY-05, D-75, D-89, D-96).

The tests run the real ``notify_pass`` over real SQLite (schema v4) with a scripted
``FakeSender``; only the network is faked. The burst window is driven by ``FakeClock.monotonic``,
so every boundary is exact and no test sleeps (``test_run_notifier_wakes_when_the_window_frees``
is the one deliberate exception and uses a one-second window with real events).
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from lead_support import fetch_all, seed_second_niche
from notify_support import (
    LEADS_CHAT,
    FakeClock,
    FakeSender,
    make_settings,
    open_notify_db,
    seed_pending_lead,
)

from shaitan.lead.clock import format_ts
from shaitan.notify import outbox
from shaitan.notify.card import (
    LABEL_BURST,
    LABEL_DUPLICATE,
    LABEL_SUMMARY_MORE,
    utf16_len,
)
from shaitan.notify.errors import (
    DestinationError,
    PermanentSendError,
    RetryAfter,
    TransientSendError,
)
from shaitan.notify.outbox import (
    NotifierState,
    PassResult,
    fetch_pending,
    mark_summary_failed,
    mark_summary_sent,
    notify_once,
    notify_pass,
    run_notifier,
    snapshot_pending,
)
from shaitan.notify.pacing import backoff_delay

_WINDOW_S = 60.0
_BASE = datetime(2026, 11, 30, 11, 0, 0, tzinfo=UTC)
_PENDING = (
    "SELECT COUNT(*) FROM leads WHERE niche_id = ? "
    "AND tg_notified_at IS NULL AND tg_failed_at IS NULL"
)
_FAILED = "SELECT COUNT(*) FROM leads WHERE tg_failed_at IS NOT NULL"
_TOTAL = "SELECT COUNT(*) FROM leads"
_SUMMARIZED = "SELECT tg_delivery, tg_message_id, COUNT(*) FROM leads WHERE tg_delivery = 'summary'"


def _half() -> float:
    return 0.5


@pytest.fixture
async def env(tmp_path):
    """Two niches (repair, design) over one chat, a lock, fake clock and sender."""
    conn, niche_a, lock = await open_notify_db(tmp_path)
    try:
        niche_b = await seed_second_niche(conn)
        settings = make_settings(tmp_path)
        yield SimpleNamespace(
            conn=conn,
            a=niche_a,
            b=niche_b,
            lock=lock,
            settings=settings,
            clock=FakeClock(),
            sender=FakeSender(),
            tmp_path=tmp_path,
        )
    finally:
        await conn.close()


async def _seed(conn, niche_id: int, n: int, **overrides) -> str:
    """Seed one pending lead whose ``created_at`` grows with ``n`` (so ``n`` is the order)."""
    overrides.setdefault("created_at", format_ts(_BASE + timedelta(seconds=n)))
    return await seed_pending_lead(conn, niche_id, n, **overrides)


async def _seed_many(conn, niche_id: int, numbers) -> None:
    for n in numbers:
        await _seed(conn, niche_id, n)


async def _pass(env, state, **kwargs) -> PassResult:
    kwargs.setdefault("rand", _half)
    return await notify_pass(
        env.conn,
        env.lock,
        env.sender,
        env.settings,
        state,
        now=env.clock.now,
        monotonic=env.clock.monotonic,
        **kwargs,
    )


def _state(env) -> NotifierState:
    return NotifierState.for_settings(env.settings)


async def _count(conn, sql: str, *params) -> int:
    rows = await fetch_all(conn, sql, params)
    return int(rows[0][0])


def _summaries(sender) -> list:
    return [call for call in sender.calls if LABEL_BURST in call.text]


def _cards(sender) -> list:
    return [call for call in sender.calls if LABEL_BURST not in call.text]


# --- Task 1: keyset selection, exclusion and the burst gate -------------------------------


async def test_fetch_pending_excludes_niches_and_honors_the_cursor(env):
    ids_a = [await _seed(env.conn, env.a, n) for n in (1, 2, 3)]
    id_b = await _seed(env.conn, env.b, 4)

    everything = await fetch_pending(env.conn, env.lock, 50)
    only_b = await fetch_pending(env.conn, env.lock, 50, exclude=frozenset({env.a}))
    only_a = await fetch_pending(env.conn, env.lock, 50, exclude=frozenset({env.b}))
    first = everything[0]
    later = await fetch_pending(
        env.conn, env.lock, 50, after=(first.created_at, first.lead_id)
    )
    limited = await fetch_pending(env.conn, env.lock, 2)

    assert [lead.lead_id for lead in everything] == [*ids_a, id_b]
    assert [lead.lead_id for lead in only_b] == [id_b]
    assert [lead.lead_id for lead in only_a] == ids_a
    assert [lead.lead_id for lead in later] == [*ids_a[1:], id_b]
    assert [lead.lead_id for lead in limited] == ids_a[:2]
    assert await fetch_pending(env.conn, env.lock, 50, exclude=frozenset({env.a, env.b})) == []


async def test_fetch_pending_orders_by_created_at_then_lead_id(env):
    same = format_ts(_BASE)
    second = await _seed(env.conn, env.a, 2, created_at=same)
    first = await _seed(env.conn, env.a, 1, created_at=same)
    earlier = await _seed(env.conn, env.a, 3, created_at=format_ts(_BASE - timedelta(seconds=5)))

    rows = await fetch_pending(env.conn, env.lock, 50)

    assert [lead.lead_id for lead in rows] == [earlier, first, second]


async def test_sqlite_row_value_comparison_and_json_each_are_available(env):
    rows = await fetch_all(
        env.conn,
        "SELECT (1, 2) > (1, 1), (1, 2) > (2, 0), "
        "(SELECT COUNT(*) FROM json_each(?)), 3 NOT IN (SELECT value FROM json_each(?))",
        ("[1, 2, 3]", "[1, 2]"),
    )

    assert rows == [(1, 0, 3, 1)]


async def test_forty_leads_give_five_cards_and_leave_thirty_five_pending(env):
    await _seed_many(env.conn, env.a, range(1, 41))
    state = _state(env)

    result = await _pass(env, state)

    assert result.sent == 5
    assert result.wait_s is None
    assert len(env.sender.calls) == 5
    assert await _count(env.conn, _PENDING, env.a) == 35
    assert state.burst.collapsing() == frozenset({env.a})


async def test_other_niche_is_served_in_the_same_pass(env):
    await _seed_many(env.conn, env.a, range(1, 41))
    id_b = await _seed(env.conn, env.b, 100)
    state = _state(env)

    result = await _pass(env, state)

    assert result.sent == 6
    assert len(env.sender.calls) == 6
    assert id_b in env.sender.calls[-1].text
    assert await _count(env.conn, _PENDING, env.a) == 35
    assert await _count(env.conn, _PENDING, env.b) == 0


async def test_other_niche_is_not_starved_behind_more_than_two_batches(env):
    await _seed_many(env.conn, env.a, range(1, 121))
    id_b = await _seed(env.conn, env.b, 500)
    state = _state(env)

    result = await _pass(env, state)

    assert result.sent == 6
    assert id_b in env.sender.calls[-1].text
    assert await _count(env.conn, _PENDING, env.a) == 115
    assert await _count(env.conn, _PENDING, env.b) == 0


async def test_exactly_n_leads_give_n_cards_and_no_flag(env):
    await _seed_many(env.conn, env.a, range(1, 6))
    state = _state(env)

    result = await _pass(env, state)

    assert result == PassResult(5, None, False)
    assert state.burst.collapsing() == frozenset()
    assert await _count(env.conn, _PENDING, env.a) == 0


async def test_n_plus_one_flags_the_niche(env):
    await _seed_many(env.conn, env.a, range(1, 7))
    state = _state(env)

    result = await _pass(env, state)

    assert result.sent == 5
    assert state.burst.collapsing() == frozenset({env.a})
    assert await _count(env.conn, _PENDING, env.a) == 1


async def test_capped_niche_leads_are_not_reread_within_a_pass(env, monkeypatch):
    reads: list[tuple[frozenset[int], list[str]]] = []
    real = outbox.fetch_pending

    async def recording(conn, lock, limit, *, after=("", ""), exclude=frozenset()):
        rows = await real(conn, lock, limit, after=after, exclude=exclude)
        reads.append((exclude, [lead.lead_id for lead in rows]))
        return rows

    monkeypatch.setattr(outbox, "fetch_pending", recording)
    await _seed_many(env.conn, env.a, range(1, 121))
    await _seed(env.conn, env.b, 500)

    await _pass(env, _state(env))

    read_ids = [lead_id for _, ids in reads for lead_id in ids]
    assert len(read_ids) == len(set(read_ids)) == 51  # one batch of A, then the B lead
    assert all(env.a in exclude for exclude, _ in reads[1:])
    assert reads[-1][1] == []


async def test_notify_once_runs_without_burst_control(env):
    await _seed_many(env.conn, env.a, range(1, 8))

    sent = await notify_once(env.conn, env.lock, env.sender, env.settings, now=env.clock.now)

    assert sent == 7
    assert NotifierState().burst is None
    assert await _count(env.conn, _PENDING, env.a) == 0
    assert _summaries(env.sender) == []


def test_for_settings_builds_the_tracker_from_the_burst_settings(tmp_path):
    settings = make_settings(tmp_path, notify_burst_max_cards=3, notify_burst_window_s=30)
    burst = NotifierState.for_settings(settings).burst

    for n in range(3):
        assert burst.has_capacity(1, 100.0)
        burst.record_card(1, 100.0 + n)
    assert not burst.has_capacity(1, 129.0)
    assert burst.has_capacity(1, 130.0)


async def test_collapsed_leads_are_never_failed(env):
    await _seed_many(env.conn, env.a, range(1, 41))

    await _pass(env, _state(env))

    assert await _count(env.conn, _FAILED) == 0
    rows = await fetch_all(
        env.conn,
        "SELECT tg_notify_attempts, tg_last_error, tg_maybe_sent FROM leads "
        "WHERE tg_notified_at IS NULL",
    )
    assert rows == [(0, None, 0)] * 35


# --- Task 2: the summary --------------------------------------------------------------------


async def _flood(env, count: int = 40, *, with_b: bool = True) -> NotifierState:
    """Seed ``count`` niche A leads (and one niche B lead) and run the capping pass."""
    await _seed_many(env.conn, env.a, range(1, count + 1))
    if with_b:
        await _seed(env.conn, env.b, 1000)
    state = _state(env)
    await _pass(env, state)
    return state


async def test_one_summary_covers_the_remaining_thirty_five_and_every_row_survives(env):
    state = await _flood(env)
    first_pass_calls = len(env.sender.calls)
    assert first_pass_calls == 6  # five A cards and the B card
    env.clock.mono += _WINDOW_S

    result = await _pass(env, state)

    assert result == PassResult(0, None, False)
    assert len(env.sender.calls) == 7
    summary = env.sender.calls[-1]
    assert LABEL_BURST in summary.text
    assert "ещё 35 лидов" in summary.text
    assert len(_summaries(env.sender)) == 1
    assert len(_cards(env.sender)) == 6
    assert await _count(env.conn, _TOTAL) == 41
    assert await _count(env.conn, _PENDING, env.a) == 0
    assert await fetch_all(env.conn, _SUMMARIZED) == [("summary", 1006, 35)]
    assert state.burst.collapsing() == frozenset()


async def test_backlog_after_an_outage_collapses_to_five_cards_and_one_summary(env):
    for n in range(1, 13):
        await _seed(env.conn, env.a, n)
    for n in range(13, 22):
        await _seed(env.conn, env.b, n)
    env.sender.outcomes.append(TransientSendError("network", ambiguous=False))
    state = _state(env)

    outage = await _pass(env, state)

    assert outage.sent == 0
    assert outage.wait_s is not None
    assert len(env.sender.calls) == 1

    recovered = await _pass(env, state)

    assert recovered.sent == 10
    assert len(_cards(env.sender)) == 11  # the refused attempt plus ten delivered cards
    assert await _count(env.conn, _PENDING, env.a) == 7
    assert await _count(env.conn, _PENDING, env.b) == 4

    env.clock.mono += _WINDOW_S
    await _pass(env, state)

    summaries = _summaries(env.sender)
    assert len(summaries) == 2
    assert "repair" in summaries[0].text and "ещё 7 лидов" in summaries[0].text
    assert "design" in summaries[1].text and "ещё 4 лида" in summaries[1].text
    assert await _count(env.conn, _TOTAL) == 21
    assert await _count(env.conn, _PENDING, env.a) == 0
    assert await _count(env.conn, _PENDING, env.b) == 0


async def test_summary_lines_are_capped_with_a_remainder_and_escaped(env):
    env.settings = make_settings(env.tmp_path, notify_burst_summary_lines=3)
    await _seed_many(env.conn, env.a, range(1, 6))
    for n in range(6, 11):
        await _seed(
            env.conn, env.a, n, sender_display_name="<i>Mal & Co</i>", chat_title="T<1>"
        )
    state = _state(env)
    await _pass(env, state)
    env.clock.mono += _WINDOW_S

    await _pass(env, state)

    text = _summaries(env.sender)[0].text
    assert text.count("•") == 3
    assert "&lt;i&gt;Mal &amp; Co&lt;/i&gt;" in text
    assert "<i>Mal" not in text
    assert "T&lt;1&gt;" in text
    assert LABEL_SUMMARY_MORE.format(n=2) in text
    assert "ещё 5 лидов" in text
    assert utf16_len(text) <= 4096


async def test_summary_marks_all_covered_leads_in_one_commit(env):
    state = await _flood(env, 40, with_b=False)
    env.clock.mono += _WINDOW_S
    statements: list[str] = []
    await env.conn.set_trace_callback(statements.append)

    await _pass(env, state)

    await env.conn.set_trace_callback(None)
    marks = [s for s in statements if "tg_delivery = 'summary'" in s]
    assert len(marks) == 1
    between = statements[statements.index(marks[0]) :]
    assert between[1] == "COMMIT"
    rows = await fetch_all(
        env.conn,
        "SELECT DISTINCT tg_notified_at, tg_message_id, tg_delivery, tg_maybe_sent, "
        "tg_last_error FROM leads WHERE tg_delivery = 'summary'",
    )
    assert len(rows) == 1
    assert rows[0][1:] == (1005, "summary", 0, None)


class _InjectingSender(FakeSender):
    """Commits one lead through the real store while the summary request is in flight."""

    def __init__(self, env, niche_id: int, n: int, **overrides) -> None:
        super().__init__()
        self._env = env
        self._niche_id = niche_id
        self._n = n
        self._overrides = overrides
        self.late_id: str | None = None
        self.stop_after = asyncio.Event()

    async def send_text(self, chat_id, text, **kwargs):
        if LABEL_BURST in text and self.late_id is None:
            self.late_id = await _seed(
                self._env.conn, self._niche_id, self._n, **self._overrides
            )
            self.stop_after.set()
        return await super().send_text(chat_id, text, **kwargs)


async def test_lead_committed_during_the_summary_send_is_not_marked(env):
    state = await _flood(env, 40, with_b=False)
    env.sender = _InjectingSender(env, env.a, 500)
    env.clock.mono += _WINDOW_S

    await _pass(env, state, stop=env.sender.stop_after)

    late = env.sender.late_id
    assert late is not None
    rows = await fetch_all(
        env.conn, "SELECT tg_notified_at, tg_delivery FROM leads WHERE lead_id = ?", (late,)
    )
    assert rows == [(None, None)]
    assert await fetch_all(env.conn, _SUMMARIZED) == [("summary", 1000, 35)]

    env.sender.stop_after = asyncio.Event()
    await _pass(env, state)

    rows = await fetch_all(env.conn, "SELECT tg_delivery FROM leads WHERE lead_id = ?", (late,))
    assert rows == [("card",)]
    assert late in env.sender.calls[-1].text


async def test_lead_with_the_same_created_at_as_the_snapshot_maximum_is_not_marked(env):
    state = await _flood(env, 40, with_b=False)
    newest = format_ts(_BASE + timedelta(seconds=40))  # created_at of the newest waiting lead
    env.sender = _InjectingSender(env, env.a, 500, created_at=newest)
    env.clock.mono += _WINDOW_S

    await _pass(env, state, stop=env.sender.stop_after)

    late = env.sender.late_id
    rows = await fetch_all(
        env.conn, "SELECT created_at, tg_notified_at FROM leads WHERE lead_id = ?", (late,)
    )
    assert rows == [(newest, None)]
    assert await _count(env.conn, _PENDING, env.a) == 1
    assert await fetch_all(env.conn, _SUMMARIZED) == [("summary", 1000, 35)]


async def test_summary_does_not_consume_the_card_budget(env):
    state = await _flood(env, 8, with_b=False)
    env.clock.mono += _WINDOW_S
    await _pass(env, state)
    assert len(_summaries(env.sender)) == 1
    await _seed_many(env.conn, env.a, range(20, 25))

    result = await _pass(env, state)

    assert result.sent == 5
    assert len(_summaries(env.sender)) == 1
    assert await _count(env.conn, _PENDING, env.a) == 0


async def test_at_most_one_summary_per_niche_per_window(env):
    state = await _flood(env, 8, with_b=False)
    env.clock.mono += _WINDOW_S  # 1060
    await _pass(env, state)
    await _seed_many(env.conn, env.a, range(20, 28))
    await _pass(env, state)  # five cards, three waiting again
    assert len(_summaries(env.sender)) == 1
    assert await _count(env.conn, _PENDING, env.a) == 3

    env.clock.mono += 1.0  # 1061: the window is not free yet
    early = await _pass(env, state)

    assert len(_summaries(env.sender)) == 1
    assert early.wake_in_s == pytest.approx(_WINDOW_S - 1.0)

    env.clock.mono += _WINDOW_S - 1.0  # 1120: capacity back and the last summary a window old
    await _pass(env, state)

    assert len(_summaries(env.sender)) == 2
    assert await _count(env.conn, _PENDING, env.a) == 0


async def test_transient_summary_failure_marks_nothing_and_retries_with_the_duplicate_line(env):
    state = await _flood(env, 8, with_b=False)
    env.clock.mono += _WINDOW_S
    env.sender.outcomes.append(TransientSendError("network", ambiguous=True))

    failed = await _pass(env, state)

    assert failed == PassResult(0, backoff_delay(1, base_s=2.0, cap_s=300.0, rand=0.5), False)
    assert await _count(env.conn, _PENDING, env.a) == 3
    assert await _count(env.conn, _SUMMARIZED.replace("tg_delivery, tg_message_id, ", "")) == 0
    assert LABEL_DUPLICATE not in env.sender.calls[-1].text
    assert state.burst.collapsing() == frozenset({env.a})

    retried = await _pass(env, state)

    assert retried.wait_s is None
    assert LABEL_DUPLICATE in env.sender.calls[-1].text
    assert await _count(env.conn, _PENDING, env.a) == 0
    assert state.summary_maybe_sent == {}
    assert state.consecutive_failures == 0


async def test_summary_429_waits_retry_after_plus_jitter(env):
    state = await _flood(env, 8, with_b=False)
    env.clock.mono += _WINDOW_S
    env.sender.outcomes.append(RetryAfter(7))

    limited = await _pass(env, state)

    assert limited == PassResult(0, 7.5, False)
    assert await _count(env.conn, _PENDING, env.a) == 3
    assert state.consecutive_failures == 0
    assert state.summary_maybe_sent == {}

    done = await _pass(env, state)

    assert done == PassResult(0, None, False)
    assert LABEL_DUPLICATE not in env.sender.calls[-1].text
    assert await _count(env.conn, _PENDING, env.a) == 0


async def test_summary_permanent_failure_falls_back_to_plain_then_marks_failed_keeping_rows(
    env,
):
    state = await _flood(env, 8, with_b=False)
    env.clock.mono += _WINDOW_S
    env.sender.outcomes.extend(
        [PermanentSendError("bad_request"), PermanentSendError("bad_request")]
    )

    result = await _pass(env, state)

    assert result == PassResult(0, None, False)
    html_try, plain_try = env.sender.calls[-2], env.sender.calls[-1]
    assert html_try.parse_html and not plain_try.parse_html
    assert "<b>" in html_try.text and "<b>" not in plain_try.text
    assert LABEL_BURST in plain_try.text
    assert await _count(env.conn, _TOTAL) == 8
    assert await _count(env.conn, _FAILED) == 3
    assert await _count(env.conn, _PENDING, env.a) == 0
    assert await fetch_all(
        env.conn, "SELECT DISTINCT tg_last_error FROM leads WHERE tg_failed_at IS NOT NULL"
    ) == [("bad_request",)]
    assert state.burst.collapsing() == frozenset()


async def test_summary_plain_text_fallback_delivers_and_marks_summarized(env):
    state = await _flood(env, 8, with_b=False)
    env.clock.mono += _WINDOW_S
    env.sender.outcomes.append(PermanentSendError("bad_request"))

    result = await _pass(env, state)

    assert result == PassResult(0, None, False)
    assert not env.sender.calls[-1].parse_html
    assert await _count(env.conn, _FAILED) == 0
    assert await fetch_all(env.conn, _SUMMARIZED) == [("summary", 1005, 3)]


async def test_single_waiting_lead_gets_a_one_lead_summary(env):
    state = await _flood(env, 6, with_b=False)
    assert state.burst.collapsing() == frozenset({env.a})
    env.clock.mono += _WINDOW_S

    await _pass(env, state)

    summary = _summaries(env.sender)[0].text
    assert "ещё 1 лид за" in summary
    assert await fetch_all(env.conn, _SUMMARIZED) == [("summary", 1005, 1)]


async def test_no_waiting_lead_means_no_summary_and_no_flag(env):
    state = await _flood(env, 5, with_b=False)
    assert state.burst.collapsing() == frozenset()
    env.clock.mono += _WINDOW_S

    result = await _pass(env, state)

    assert result == PassResult(0, None, False)
    assert _summaries(env.sender) == []

    # A stale flag with nothing waiting is cleared without sending anything.
    state.burst.flag_collapsing(env.a)
    await _pass(env, state)

    assert _summaries(env.sender) == []
    assert state.burst.collapsing() == frozenset()


async def test_idle_hint_is_the_time_until_the_summary_is_ready(env):
    await _seed_many(env.conn, env.a, range(1, 9))
    state = _state(env)

    capped = await _pass(env, state)

    assert capped.wake_in_s == pytest.approx(_WINDOW_S)

    env.clock.mono += 25.0
    waiting = await _pass(env, state)

    assert waiting == PassResult(0, None, False, pytest.approx(35.0))

    env.clock.mono += 35.0
    done = await _pass(env, state)

    assert done == PassResult(0, None, False, None)
    assert len(_summaries(env.sender)) == 1


async def test_pass_without_burst_has_no_idle_hint(env):
    await _seed_many(env.conn, env.a, range(1, 9))

    result = await _pass(env, NotifierState())

    assert result == PassResult(8, None, False, None)


async def test_run_notifier_wakes_when_the_window_frees(env):
    settings = make_settings(
        env.tmp_path,
        notify_burst_max_cards=2,
        notify_burst_window_s=1,
        notify_poll_interval_s=3600,
    )
    sender = FakeSender()
    wake = asyncio.Event()
    stop = asyncio.Event()
    await _seed_many(env.conn, env.a, range(1, 4))
    task = asyncio.create_task(run_notifier(env.conn, env.lock, sender, settings, wake, stop=stop))
    try:
        async with asyncio.timeout(5):
            while await _count(env.conn, _PENDING, env.a) != 0:
                await asyncio.sleep(0.02)
        stop.set()
        await asyncio.wait_for(task, 5)
    finally:
        if not task.done():
            task.cancel()

    assert len(sender.calls) == 3
    assert len(_cards(sender)) == 2
    assert LABEL_BURST in sender.calls[-1].text
    assert "ещё 1 лид за" in sender.calls[-1].text


async def test_restart_forgets_the_window(env):
    await _seed_many(env.conn, env.a, range(1, 11))
    first = _state(env)
    await _pass(env, first)
    assert len(env.sender.calls) == 5

    restarted = _state(env)
    result = await _pass(env, restarted)

    assert result.sent == 5
    assert len(env.sender.calls) == 10
    assert _summaries(env.sender) == []
    assert await _count(env.conn, _PENDING, env.a) == 0


async def test_summary_destination_error_pauses_without_failing_leads(env):
    state = await _flood(env, 8, with_b=False)
    env.clock.mono += _WINDOW_S
    env.sender.outcomes.append(DestinationError("chat_not_found"))

    result = await _pass(env, state)

    assert result == PassResult(0, 300.0, True)
    assert state.paused
    assert await _count(env.conn, _FAILED) == 0
    assert await _count(env.conn, _PENDING, env.a) == 3
    assert state.burst.collapsing() == frozenset({env.a})


async def test_summary_is_sent_to_the_leads_chat_as_html(env):
    state = await _flood(env, 8, with_b=False)
    env.clock.mono += _WINDOW_S

    await _pass(env, state)

    call = _summaries(env.sender)[0]
    assert call.chat_id == LEADS_CHAT
    assert call.parse_html
    assert call.disable_preview
    assert "<b>" in call.text
    assert 'href="https://t.me/testchat/' in call.text


async def test_summary_mark_functions_use_the_snapshot_predicate(env):
    await _seed_many(env.conn, env.a, range(1, 4))
    async with env.lock:
        snap = await snapshot_pending(env.conn, env.a, 2)
    late = await _seed(env.conn, env.a, 9)

    assert snap.total == 3
    assert len(snap.lines) == 2
    assert snap.niche_name == "repair"
    assert snap.cutoff_created_at == format_ts(_BASE + timedelta(seconds=3))

    async with env.lock:
        marked = await mark_summary_sent(
            env.conn,
            env.a,
            snap.cutoff_created_at,
            snap.cutoff_rowid,
            sent_at="2026-11-30T12:00:00.000Z",
            message_id=77,
        )
    assert marked == 3
    assert await fetch_all(
        env.conn, "SELECT tg_notified_at FROM leads WHERE lead_id = ?", (late,)
    ) == [(None,)]

    async with env.lock:
        failed = await mark_summary_failed(
            env.conn,
            env.a,
            snap.cutoff_created_at,
            snap.cutoff_rowid,
            failed_at="2026-11-30T12:00:00.000Z",
            error="bad_request",
        )
    assert failed == 0  # already delivered rows are never failed


async def test_empty_snapshot_reports_no_waiting_lead(env):
    async with env.lock:
        snap = await snapshot_pending(env.conn, env.a, 5)

    assert snap.total == 0
    assert snap.lines == ()
