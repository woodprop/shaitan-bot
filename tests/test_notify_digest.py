"""Daily digest aggregation, schedule and durable delivery (plan 04-10, OPS-08, D-81..D-83, D-108).

Everything runs over real SQLite (schema v4) with a scripted ``FakeSender``; only the network is
faked. Time is a ``FakeClock`` (its ``sleep`` advances the wall and the monotonic clock) and the
zone is a fixed-offset ``tzinfo``, so no test sleeps and none needs a zone database.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from lead_support import CHAT, OTHER_CHAT, fetch_all, seed_extra_chat, seed_second_niche
from notify_support import (
    FakeClock,
    FakeSender,
    make_settings,
    open_notify_db,
    seed_pending_lead,
)

from shaitan.db import DB_FILENAME, add_chat
from shaitan.lead.clock import format_ts
from shaitan.lead.store import get_service_state, open_writer, set_service_state
from shaitan.notify import digest, digest_render
from shaitan.notify.digest import (
    POLL_S,
    STATE_KEY,
    DigestOutcome,
    collect_digest,
    digest_once,
    run_digest,
)
from shaitan.notify.digest_render import ChatDigestRow, DigestData, RuleDigestRow
from shaitan.notify.errors import TransientSendError
from shaitan.notify.outbox import NotifierState, notify_pass

ADMIN_CHAT = -1007770000002
TZ = timezone(timedelta(hours=3))
NOW = datetime(2026, 11, 30, 12, 0, 0, tzinfo=UTC)  # 15:00 local; the 09:00 digest was 06:00Z
WINDOW_FROM = NOW - timedelta(hours=24)
QUIET_CHAT = -1009999999999
SECRET = "SECRET-BODY-TEXT"


class _Stop(Exception):
    """Raised by a test sleep to end an otherwise endless loop."""


@pytest.fixture
async def env(tmp_path):
    """Chat "Test Chat" with niche ``repair`` (a) and a second niche ``design`` (b)."""
    conn, niche_a, lock = await open_notify_db(tmp_path)
    try:
        niche_b = await seed_second_niche(conn)
        settings = make_settings(
            tmp_path,
            notify_admin_chat_id=ADMIN_CHAT,
            notify_alert_max_attempts=2,
            notify_backoff_max_s=5,
            heartbeat_check_interval_s=300,
        )
        yield SimpleNamespace(
            conn=conn,
            a=niche_a,
            b=niche_b,
            lock=lock,
            settings=settings,
            clock=FakeClock(utc=NOW, mono=1000.0),
            sender=FakeSender(),
            tmp_path=tmp_path,
        )
    finally:
        await conn.close()


def _at(**delta) -> str:
    """A UTC stamp ``delta`` before ``NOW`` (keyword arguments of ``timedelta``)."""
    return format_ts(NOW - timedelta(**delta))


async def _exec(conn, sql: str, params: tuple = ()) -> None:
    await conn.execute(sql, params)
    await conn.commit()


async def _lead(env, n: int, niche: int | None = None, **overrides) -> str:
    overrides.setdefault("created_at", _at(hours=2, seconds=n))
    return await seed_pending_lead(env.conn, env.a if niche is None else niche, n, **overrides)


async def _deliver(conn, lead_id: str, how: str) -> None:
    await _exec(
        conn,
        "UPDATE leads SET tg_delivery = ?, tg_notified_at = ?, tg_message_id = 1 "
        "WHERE lead_id = ?",
        (how, _at(hours=1), lead_id),
    )


async def _audit(conn, event_type: str, created_at: str) -> None:
    await _exec(
        conn,
        "INSERT INTO match_audit (created_at, event_type) VALUES (?, ?)",
        (created_at, event_type),
    )


async def _counts(conn, chat_id: int, hour: str, messages: int) -> None:
    await _exec(
        conn,
        "INSERT INTO chat_message_counts (chat_id, hour_utc, messages) VALUES (?, ?, ?)",
        (chat_id, hour, messages),
    )


async def _collect(env, *, window_from=WINDOW_FROM, window_to=NOW) -> DigestData:
    return await collect_digest(
        env.conn, env.lock, window_from=window_from, window_to=window_to
    )


async def _once(env, *, now=NOW, sender=None, settings=None) -> DigestOutcome:
    return await digest_once(
        env.conn,
        env.lock,
        env.sender if sender is None else sender,
        env.settings if settings is None else settings,
        tz=TZ,
        now=now,
        sleep=env.clock.sleep,
    )


async def _state(env) -> str | None:
    return await get_service_state(env.conn, STATE_KEY)


def _joined(sender) -> str:
    return "\n".join(call.text for call in sender.calls)


# --- collect_digest: every field ----------------------------------------------------------------


async def test_collect_counts_every_field_exactly(env):
    await seed_extra_chat(env.conn)
    await add_chat(env.conn, QUIET_CHAT, "Quiet Chat", None)
    n1 = await _lead(env, 1, rule_id=1, pattern="ремонт*")
    n2 = await _lead(env, 2, rule_id=1, pattern="ремонт*")
    n3 = await _lead(env, 3, env.b, rule_id=2, pattern="нужен", chat_id=OTHER_CHAT)
    n4 = await _lead(env, 4, env.b, rule_id=2, pattern="нужен", chat_id=OTHER_CHAT)
    n5 = await _lead(env, 5, created_at=_at(days=2))  # before the window
    await _deliver(env.conn, n1, "card")
    await _deliver(env.conn, n2, "summary")
    await _deliver(env.conn, n5, "card")
    await _exec(env.conn, "UPDATE leads SET tg_failed_at = ? WHERE lead_id = ?", (_at(hours=1), n4))
    assert n3  # n3 stays pending
    for event, age in [
        ("dedup_suppressed", {"hours": 3}),
        ("dedup_suppressed", {"hours": 4}),
        ("dedup_suppressed", {"days": 3}),
        ("vetoed", {"hours": 5}),
        ("hygiene_filtered", {"hours": 6}),
        ("hygiene_filtered", {"hours": 7}),
        ("hygiene_filtered", {"hours": 8}),
        ("skipped_regex", {"hours": 2}),
    ]:
        await _audit(env.conn, event, _at(**age))
    await _counts(env.conn, CHAT, "2026-11-30T10", 5)
    await _counts(env.conn, CHAT, "2026-11-30T11", 7)
    await _counts(env.conn, CHAT, "2026-11-28T10", 100)
    await _counts(env.conn, OTHER_CHAT, "2026-11-29T12", 4)  # the window-start hour counts
    await _counts(env.conn, OTHER_CHAT, "2026-11-29T11", 50)
    await _exec(
        env.conn,
        "INSERT INTO silence_alerts (chat_id, silent_since, alerted_at, last_reminded_at) "
        "VALUES (?, ?, ?, ?)",
        (QUIET_CHAT, _at(hours=9), _at(hours=3), _at(hours=3)),
    )

    data = await _collect(env)

    assert data == DigestData(
        window_from=WINDOW_FROM,
        window_to=NOW,
        total=4,
        cards=1,
        summaries=1,
        by_niche=(("design", 2), ("repair", 2)),
        by_chat=(
            ChatDigestRow("Other Chat", 2, 4, False),
            ChatDigestRow("Test Chat", 2, 12, False),
            ChatDigestRow("Quiet Chat", 0, 0, True),
        ),
        rules=(
            RuleDigestRow("keyword", 1, "ремонт*", 2),
            RuleDigestRow("keyword", 2, "нужен", 2),
        ),
        dedup_suppressed=2,
        vetoed=1,
        hygiene_filtered=3,
        pending=1,
        failed=1,
    )


async def test_window_start_is_inclusive_and_one_millisecond_earlier_is_excluded(env):
    await _lead(env, 1, created_at=format_ts(WINDOW_FROM))
    await _lead(env, 2, created_at=format_ts(WINDOW_FROM - timedelta(milliseconds=1)))
    await _lead(env, 3, created_at=format_ts(NOW - timedelta(milliseconds=1)))
    await _lead(env, 4, created_at=format_ts(NOW))  # the window end is exclusive

    data = await _collect(env)

    assert data.total == 2
    assert data.by_chat[0].leads == 2


async def test_every_monitored_chat_is_listed_including_zero_lead_chats(env):
    await _lead(env, 1)
    await seed_extra_chat(env.conn, OTHER_CHAT, "Other Chat")
    await add_chat(env.conn, QUIET_CHAT, None, None)

    data = await _collect(env)

    rows = {row.title: row for row in data.by_chat}
    assert set(rows) == {"Test Chat", "Other Chat", str(QUIET_CHAT)}
    assert rows["Test Chat"].leads == 1
    assert rows["Other Chat"] == ChatDigestRow("Other Chat", 0, 0, False)
    assert rows[str(QUIET_CHAT)] == ChatDigestRow(str(QUIET_CHAT), 0, 0, False)
    assert data.by_chat[0].title == "Test Chat"  # most leads first


async def test_open_silence_alert_marks_the_chat_silent(env):
    await seed_extra_chat(env.conn)
    await _exec(
        env.conn,
        "INSERT INTO silence_alerts (chat_id, silent_since, alerted_at, last_reminded_at) "
        "VALUES (?, ?, ?, ?)",
        (OTHER_CHAT, _at(hours=9), _at(hours=3), _at(hours=3)),
    )

    data = await _collect(env)

    assert {row.title: row.silent for row in data.by_chat} == {
        "Test Chat": False,
        "Other Chat": True,
    }
    assert " 🔕" in "\n".join(digest_render.render_digest(data, TZ))


async def test_suppressed_counts_come_from_match_audit_within_the_window(env):
    for event, stamp in [
        ("dedup_suppressed", format_ts(WINDOW_FROM)),  # inclusive
        ("dedup_suppressed", format_ts(WINDOW_FROM - timedelta(milliseconds=1))),
        ("vetoed", format_ts(NOW - timedelta(milliseconds=1))),
        ("vetoed", format_ts(NOW)),  # exclusive
        ("hygiene_filtered", _at(hours=1)),
        ("edit_seen", _at(hours=1)),
        ("delete_seen", _at(hours=1)),
    ]:
        await _audit(env.conn, event, stamp)

    data = await _collect(env)

    assert (data.dedup_suppressed, data.vetoed, data.hygiene_filtered) == (1, 1, 1)


async def test_pending_and_failed_counts(env):
    await _lead(env, 1)  # pending, inside the window
    await _lead(env, 2, created_at=_at(days=5))  # pending, all time counts
    delivered = await _lead(env, 3)
    await _deliver(env.conn, delivered, "card")
    failed_now = await _lead(env, 4)
    failed_old = await _lead(env, 5, created_at=_at(days=5))
    await _exec(
        env.conn, "UPDATE leads SET tg_failed_at = ? WHERE lead_id = ?", (_at(hours=1), failed_now)
    )
    await _exec(
        env.conn, "UPDATE leads SET tg_failed_at = ? WHERE lead_id = ?", (_at(days=4), failed_old)
    )

    data = await _collect(env)

    assert data.pending == 2  # a failed lead is no longer pending
    assert data.failed == 1  # only a failure inside the window
    assert data.total == 3


async def test_hour_bucket_edge_overcounts_messages_by_at_most_one_hour_and_never_leads(env):
    window_from = datetime(2026, 11, 29, 12, 30, tzinfo=UTC)
    window_to = datetime(2026, 11, 30, 12, 30, tzinfo=UTC)
    chat = CHAT
    await _counts(env.conn, chat, "2026-11-29T11", 1000)  # before the start hour
    await _counts(env.conn, chat, "2026-11-29T12", 10)  # start hour: counts fully
    await _counts(env.conn, chat, "2026-11-29T13", 20)
    await _counts(env.conn, chat, "2026-11-30T12", 30)  # end hour: counts fully
    await _counts(env.conn, chat, "2026-11-30T13", 2000)  # after the end hour
    await _lead(env, 1, created_at="2026-11-29T12:10:00.000Z")  # same hour, before the start
    await _lead(env, 2, created_at="2026-11-29T12:30:00.000Z")
    await _lead(env, 3, created_at="2026-11-30T12:45:00.000Z")  # after the end

    data = await _collect(env, window_from=window_from, window_to=window_to)

    assert data.by_chat == (ChatDigestRow("Test Chat", 1, 60, False),)
    assert data.total == 1  # leads use exact timestamps: no overcount


# --- digest_once: schedule, catch-up and idempotency ------------------------------------------


async def test_due_digest_is_sent_once_and_the_state_advances(env):
    await _lead(env, 1)

    outcome = await _once(env)

    assert outcome is DigestOutcome.SENT
    assert len(env.sender.calls) == 1
    assert env.sender.calls[0].chat_id == ADMIN_CHAT
    assert "Сводка за 24 ч" in env.sender.calls[0].text
    assert "Лидов: 1" in env.sender.calls[0].text
    assert await _state(env) == format_ts(NOW)


async def test_second_check_the_same_day_sends_nothing(env):
    assert await _once(env) is DigestOutcome.SENT
    sent = len(env.sender.calls)

    assert await _once(env, now=NOW + timedelta(hours=3)) is DigestOutcome.NOT_DUE
    assert await _once(env, now=NOW + timedelta(hours=17)) is DigestOutcome.NOT_DUE  # 05:00Z+1
    assert len(env.sender.calls) == sent
    # a restart is the same call over the same database: still nothing until the next instant
    assert await _once(env, now=NOW + timedelta(hours=17, minutes=59)) is DigestOutcome.NOT_DUE
    assert len(env.sender.calls) == sent
    assert await _once(env, now=NOW + timedelta(hours=18)) is DigestOutcome.SENT  # 06:00Z+1
    assert len(env.sender.calls) == sent + 1


async def test_downtime_over_several_days_sends_exactly_one_catch_up(env):
    async with env.lock:
        await set_service_state(env.conn, STATE_KEY, format_ts(NOW - timedelta(days=3)))
    await _lead(env, 1)

    assert await _once(env) is DigestOutcome.SENT
    assert await _once(env, now=NOW + timedelta(minutes=1)) is DigestOutcome.NOT_DUE

    assert len(env.sender.calls) == 1
    assert await _state(env) == format_ts(NOW)


async def test_first_ever_start_sends_one_digest(env):
    assert await _state(env) is None

    assert await _once(env) is DigestOutcome.SENT
    assert await _once(env, now=NOW + timedelta(minutes=1)) is DigestOutcome.NOT_DUE

    assert len(env.sender.calls) == 1


async def test_zero_everything_digest_is_still_sent(tmp_path):
    conn = await open_writer(tmp_path / DB_FILENAME)  # no chat, no niche, nothing at all
    try:
        sender = FakeSender()
        clock = FakeClock(utc=NOW)
        lock = asyncio.Lock()
        settings = make_settings(tmp_path, notify_admin_chat_id=ADMIN_CHAT)

        outcome = await digest_once(
            conn, lock, sender, settings, tz=TZ, now=NOW, sleep=clock.sleep
        )

        assert outcome is DigestOutcome.SENT
        assert len(sender.calls) == 1
        text = sender.calls[0].text
        assert "Лидов: 0 (карточками 0, в сводках 0)" in text
        assert "По нишам: —" in text and "По чатам: —" in text and "Топ правил: —" in text
        assert await get_service_state(conn, STATE_KEY) == format_ts(NOW)
    finally:
        await conn.close()


# --- D-107: every rule is collected, the renderer folds the tail ------------------------------


async def test_more_than_ten_rules_are_all_collected_and_the_rendered_digest_adds_the_d107_remainder_line(
    env,
):
    counts = [3] * 10 + [2, 2, 1]  # thirteen rules; the last three give m = 5
    n = 0
    for rule_id, leads in enumerate(counts, start=1):
        for _ in range(leads):
            n += 1
            await _lead(env, n, rule_id=rule_id, pattern=f"rule{rule_id}")

    data = await _collect(env)

    assert len(data.rules) == 13
    assert [r.leads for r in data.rules] == counts
    assert [r.rule_id for r in data.rules] == list(range(1, 14))
    assert data.rules == tuple(
        sorted(data.rules, key=lambda r: (-r.leads, r.rule_type, r.rule_id))
    )
    text = "\n".join(digest_render.render_digest(data, TZ))
    assert text.count("… ещё 3 правил: 5 лидов") == 1
    assert text.count("• keyword#") == 10
    assert "rule10" in text and "rule11" not in text


async def test_digest_counts_leads_marked_by_a_real_burst_summary(env):
    base = datetime(2026, 11, 30, 11, 0, 0, tzinfo=UTC)
    for n in range(1, 8):
        await _lead(env, n, created_at=format_ts(base + timedelta(seconds=n)))
    settings = make_settings(
        env.tmp_path, notify_admin_chat_id=ADMIN_CHAT, notify_burst_max_cards=5
    )
    state = NotifierState.for_settings(settings)
    notifier_sender = FakeSender()

    async def run_pass():
        return await notify_pass(
            env.conn,
            env.lock,
            notifier_sender,
            settings,
            state,
            now=env.clock.now,
            monotonic=env.clock.monotonic,
            rand=lambda: 0.5,
        )

    first = await run_pass()
    assert first.sent == 5
    env.clock.mono += float(settings.notify_burst_window_s)
    await run_pass()
    assert len(notifier_sender.calls) == 6  # five cards and one summary

    data = await _collect(env)

    assert (data.total, data.cards, data.summaries, data.pending) == (7, 5, 2, 0)


# --- D-108: delivery -------------------------------------------------------------------------


async def test_failed_delivery_does_not_advance_the_state(env):
    sender = FakeSender([TransientSendError("down")] * 2)

    outcome = await _once(env, sender=sender)

    assert outcome is DigestOutcome.FAILED
    assert len(sender.calls) == 2  # exactly one bounded series
    assert await _state(env) is None


async def test_partial_delivery_does_not_advance_the_state(env):
    for i in range(60):  # enough long titles to need more than one message
        await add_chat(env.conn, -1002000000000 - i, f"Chat number {i:03d} " + "x" * 100, None)
    parts = digest_render.render_digest(await _collect(env), TZ)
    assert len(parts) >= 2
    sender = FakeSender([111, TransientSendError("down"), TransientSendError("down")])

    outcome = await _once(env, sender=sender)

    assert outcome is DigestOutcome.FAILED
    assert [call.text for call in sender.calls][:1] == [parts[0]]
    assert len(sender.calls) == 3  # part one delivered, part two failed its whole series
    assert await _state(env) is None


@pytest.mark.parametrize("with_admin_chat", [True, False])
async def test_digest_goes_to_the_effective_admin_chat(env, with_admin_chat):
    settings = (
        env.settings
        if with_admin_chat
        else make_settings(env.tmp_path)  # no admin chat: falls back to the leads chat (D-63)
    )

    assert await _once(env, settings=settings) is DigestOutcome.SENT

    expected = ADMIN_CHAT if with_admin_chat else settings.notify_leads_chat_id
    assert {call.chat_id for call in env.sender.calls} == {expected}
    assert expected == settings.effective_admin_chat_id


async def test_digest_never_contains_message_text(env):
    await _lead(env, 1, raw_text=SECRET, snippet=f"{SECRET} snippet", pattern="ремонт*")

    data = await _collect(env)
    assert await _once(env) is DigestOutcome.SENT

    assert SECRET not in _joined(env.sender)
    assert SECRET not in repr(data)
    assert "Лидов: 1" in _joined(env.sender)


# --- run_digest -------------------------------------------------------------------------------


async def test_run_digest_survives_a_failing_pass(env, monkeypatch, caplog):
    calls = []

    async def fake_once(conn, lock, sender, settings, *, tz, now, sleep):
        calls.append(now)
        if len(calls) == 1:
            raise RuntimeError(SECRET)
        return DigestOutcome.NOT_DUE

    monkeypatch.setattr(digest, "digest_once", fake_once)
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)
        if len(waits) == 3:
            raise _Stop

    with caplog.at_level(logging.ERROR, logger="shaitan.notify.digest"), pytest.raises(_Stop):
        await run_digest(
            env.conn, env.lock, env.sender, env.settings, tz=TZ, now=env.clock.now, sleep=sleep
        )

    assert len(calls) == 3  # the loop kept going after the exception
    assert waits == [300, POLL_S, POLL_S]
    failed = [r for r in caplog.records if "digest pass failed" in r.getMessage()]
    assert len(failed) == 1
    assert "exc_type=RuntimeError" in failed[0].getMessage()
    assert "frames=" in failed[0].getMessage()
    assert SECRET not in failed[0].getMessage()
    assert failed[0].exc_info is None


async def test_run_digest_uses_the_longer_wait_after_a_failed_delivery(env):
    sender = FakeSender([TransientSendError("down")] * 100)
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)
        await env.clock.sleep(seconds)
        if seconds == 300:
            raise _Stop

    with pytest.raises(_Stop):
        await run_digest(
            env.conn, env.lock, sender, env.settings, tz=TZ, now=env.clock.now, sleep=sleep
        )

    assert len(sender.calls) == 2
    assert waits[-1] == env.settings.heartbeat_check_interval_s
    assert all(w <= 5 for w in waits[:-1])  # the series' own backoff, bounded by the cap
    assert await _state(env) is None


async def test_undelivered_digest_is_retried_in_new_bounded_series_until_it_succeeds(env):
    sender = FakeSender([TransientSendError("down")] * 6)  # then every send succeeds
    seen: list[tuple[float, int, str | None]] = []
    polls = 0

    async def sleep(seconds: float) -> None:
        nonlocal polls
        await env.clock.sleep(seconds)
        seen.append((seconds, len(sender.calls), await _state(env)))
        if seconds == POLL_S:
            polls += 1
            if polls == 2:
                raise _Stop

    with pytest.raises(_Stop):
        await run_digest(
            env.conn, env.lock, sender, env.settings, tz=TZ, now=env.clock.now, sleep=sleep
        )

    checks = [entry for entry in seen if entry[0] == 300]
    backoffs = [entry[0] for entry in seen if entry[0] not in (300, POLL_S)]
    # three failed series of exactly two calls each, a 300 s wait after each, no state write
    assert [(calls, state) for _s, calls, state in checks] == [(2, None), (4, None), (6, None)]
    assert len(backoffs) == 3 and all(b <= 5 for b in backoffs)
    # the seventh call (first of the fourth series) succeeds, the state is written once
    polled = [entry for entry in seen if entry[0] == POLL_S]
    assert [(calls, state is not None) for _s, calls, state in polled] == [(7, True), (7, True)]
    assert len(sender.calls) == 7  # no second digest after the delivery
    stamp = await _state(env)
    assert stamp is not None
    # stamped with the clock at the successful call: six waits (three backoffs, three checks)
    assert stamp == format_ts(NOW + timedelta(seconds=sum(s for s, _c, _t in seen[:6])))

    # a second run over the same database sends nothing
    again: list[float] = []

    async def sleep_again(seconds: float) -> None:
        again.append(seconds)
        raise _Stop

    with pytest.raises(_Stop):
        await run_digest(
            env.conn, env.lock, sender, env.settings, tz=TZ, now=env.clock.now, sleep=sleep_again
        )
    assert again == [POLL_S]
    assert len(sender.calls) == 7


async def test_a_restart_while_the_digest_is_still_due_starts_a_fresh_series_at_once(env):
    failing = FakeSender([TransientSendError("down")] * 2)
    assert await _once(env, sender=failing) is DigestOutcome.FAILED

    stops = 0

    async def sleep(seconds: float) -> None:
        nonlocal stops
        stops += 1
        raise _Stop

    with pytest.raises(_Stop):
        await run_digest(
            env.conn, env.lock, env.sender, env.settings, tz=TZ, now=env.clock.now, sleep=sleep
        )

    assert len(env.sender.calls) == 1  # delivered before the first wait of the new run
    assert await _state(env) is not None


async def test_schedule_follows_the_display_zone(env):
    async with env.lock:
        await set_service_state(env.conn, STATE_KEY, "2026-11-29T15:00:00.000Z")
    now = datetime(2026, 11, 30, 6, 0, 0, tzinfo=UTC)
    east = timezone(timedelta(hours=3))  # 09:00 local is 06:00Z: due at exactly this instant
    west = timezone(timedelta(hours=-5))  # 09:00 local is 14:00Z: the 11-29 one is already sent

    not_yet = await digest_once(
        env.conn, env.lock, env.sender, env.settings, tz=west, now=now, sleep=env.clock.sleep
    )
    assert not_yet is DigestOutcome.NOT_DUE
    assert env.sender.calls == []

    due = await digest_once(
        env.conn, env.lock, env.sender, env.settings, tz=east, now=now, sleep=env.clock.sleep
    )
    assert due is DigestOutcome.SENT
    assert len(env.sender.calls) == 1
    assert await fetch_all(
        env.conn, "SELECT value FROM service_state WHERE key = ?", (STATE_KEY,)
    ) == [(format_ts(now),)]
