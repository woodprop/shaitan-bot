"""The silence monitor: alert lifecycle, restart-safe reference, isolation and logging (04-09).

Real SQLite, a ``FakeSender`` and a ``FakeClock``. Chats get an explicit ``added_at`` so every
duration is exact; heartbeats are written through ``store.upsert_heartbeat``.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from lead_support import CHAT, OTHER_CHAT, fetch_all, fixed_clock, seed_extra_chat
from notify_support import FakeClock, FakeSender, make_settings, open_notify_db

from shaitan.lead import audit, store, worker
from shaitan.lead.clock import format_ts
from shaitan.lead.items import WORKER_STOP, AuditOnly
from shaitan.notify import silence
from shaitan.notify.errors import DestinationError

T0 = datetime(2026, 11, 30, 12, 0, 0, tzinfo=UTC)
THRESHOLD = 3600
LONG_AGO = T0 - timedelta(days=30)
ADMIN_CHAT = -1008880000001


class Stop(Exception):
    """Raised by the injected sleep to end ``run_silence_monitor`` after N ticks."""


@pytest.fixture
async def env(tmp_path):
    conn, niche_id, lock = await open_notify_db(tmp_path)
    try:
        yield SimpleNamespace(
            conn=conn,
            niche_id=niche_id,
            lock=lock,
            sender=FakeSender(lock=lock),
            settings=make_settings(
                tmp_path,
                heartbeat_silence_default_s=THRESHOLD,
                heartbeat_check_interval_s=60,
                notify_alert_max_attempts=1,
            ),
            tmp_path=tmp_path,
        )
    finally:
        await conn.close()


async def set_chat(env, chat_id=CHAT, *, added_at: datetime, threshold: int | None = None):
    await env.conn.execute(
        "UPDATE chats SET added_at = ?, silence_threshold_s = ? WHERE id = ?",
        (format_ts(added_at), threshold, chat_id),
    )
    await env.conn.commit()


async def message(env, chat_id: int, at: datetime, message_id: int = 1) -> None:
    await store.upsert_heartbeat(env.conn, chat_id, format_ts(at), message_id)


async def tick(env, now: datetime, *, service_start=LONG_AGO, prev_alive_at=None) -> None:
    await silence.silence_tick(
        env.conn,
        env.lock,
        env.sender,
        env.settings,
        service_start=service_start,
        prev_alive_at=prev_alive_at,
        now=now,
    )


async def alert_rows(env) -> list[tuple[Any, ...]]:
    return await fetch_all(
        env.conn,
        "SELECT chat_id, silent_since, alerted_at, last_reminded_at FROM silence_alerts "
        "ORDER BY chat_id",
    )


async def run_monitor(env, fc: FakeClock, *, service_start: datetime, ticks: int = 1) -> None:
    done = 0

    async def sleep(seconds: float) -> None:
        nonlocal done
        await fc.sleep(seconds)
        done += 1
        if done >= ticks:
            raise Stop

    with pytest.raises(Stop):
        await silence.run_silence_monitor(
            env.conn,
            env.lock,
            env.sender,
            env.settings,
            service_start=service_start,
            now=fc.now,
            sleep=sleep,
        )


def texts(env) -> list[str]:
    return [call.text for call in env.sender.calls]


# --- the alert lifecycle -----------------------------------------------------------


async def test_first_crossing_sends_one_alert_to_the_admin_chat_and_persists_the_row(env):
    await set_chat(env, added_at=T0 - timedelta(hours=2))

    await tick(env, T0)

    (call,) = env.sender.calls
    assert call.chat_id == env.settings.effective_admin_chat_id
    assert "Test Chat" in call.text
    assert "молчит" in call.text
    assert await alert_rows(env) == [
        (CHAT, format_ts(T0 - timedelta(hours=2)), format_ts(T0), format_ts(T0))
    ]


async def test_second_tick_sends_nothing_and_writes_nothing_more(env):
    await set_chat(env, added_at=T0 - timedelta(hours=2))

    await tick(env, T0)
    first = await alert_rows(env)
    await tick(env, T0 + timedelta(seconds=60))

    assert len(env.sender.calls) == 1
    assert await alert_rows(env) == first
    (count,) = (await fetch_all(env.conn, "SELECT COUNT(*) FROM silence_alerts"))[0]
    assert count == 1


async def test_boundary_exactly_at_threshold_is_quiet_and_one_second_over_alerts(env):
    await set_chat(env, added_at=T0 - timedelta(seconds=THRESHOLD))

    await tick(env, T0)
    assert env.sender.calls == []
    assert await alert_rows(env) == []

    await tick(env, T0 + timedelta(seconds=1))
    assert len(env.sender.calls) == 1


async def test_new_chat_is_quiet_for_a_full_threshold(env):
    await set_chat(env, added_at=T0)

    await tick(env, T0)
    await tick(env, T0 + timedelta(seconds=THRESHOLD))
    assert env.sender.calls == []

    await tick(env, T0 + timedelta(seconds=THRESHOLD + 1))
    assert len(env.sender.calls) == 1


async def test_reminder_only_after_24_hours(env):
    await set_chat(env, added_at=T0 - timedelta(hours=2))
    await tick(env, T0)

    await tick(env, T0 + timedelta(seconds=86_399))
    assert len(env.sender.calls) == 1

    later = T0 + timedelta(seconds=86_400)
    await tick(env, later)
    assert len(env.sender.calls) == 2
    assert "всё ещё молчит" in env.sender.calls[1].text
    (row,) = await alert_rows(env)
    assert row[3] == format_ts(later)
    assert row[2] == format_ts(T0)

    await tick(env, later + timedelta(seconds=60))
    assert len(env.sender.calls) == 2


async def test_recovery_notice_and_row_deleted_when_the_chat_speaks(env):
    await set_chat(env, added_at=T0 - timedelta(hours=2))
    await tick(env, T0)
    assert len(await alert_rows(env)) == 1

    await message(env, CHAT, T0 + timedelta(seconds=100))
    await tick(env, T0 + timedelta(seconds=200))

    assert len(env.sender.calls) == 2
    assert "снова активен" in env.sender.calls[1].text
    assert await alert_rows(env) == []

    await tick(env, T0 + timedelta(seconds=260))
    assert len(env.sender.calls) == 2


async def test_restart_with_a_stored_row_sends_no_second_alert(env):
    await set_chat(env, added_at=T0 - timedelta(hours=2))
    first = FakeClock(utc=T0)
    await run_monitor(env, first, service_start=T0 - timedelta(minutes=90))
    assert len(env.sender.calls) == 1
    row = await alert_rows(env)

    # A restart two minutes later: a short gap keeps the clock, the row suppresses the alert.
    second = FakeClock(utc=T0 + timedelta(seconds=120))
    await run_monitor(env, second, service_start=second.utc, ticks=3)

    assert len(env.sender.calls) == 1
    assert await alert_rows(env) == row


async def test_two_racing_ticks_are_serialised_by_the_write_lock(env):
    await set_chat(env, added_at=T0 - timedelta(hours=2))
    await message(env, CHAT, T0 - timedelta(hours=2), 1)
    await seed_extra_chat(env.conn, OTHER_CHAT, "Other Chat")
    await set_chat(env, OTHER_CHAT, added_at=T0 - timedelta(hours=3))

    await asyncio.gather(tick(env, T0), tick(env, T0))

    assert {row[0] for row in await alert_rows(env)} == {CHAT, OTHER_CHAT}
    assert not env.conn.in_transaction


async def test_zero_threshold_disables_a_chat_and_clears_its_row(env):
    await set_chat(env, added_at=T0 - timedelta(hours=2))
    await tick(env, T0)
    assert len(await alert_rows(env)) == 1

    await set_chat(env, added_at=T0 - timedelta(hours=2), threshold=0)
    await tick(env, T0 + timedelta(seconds=60))

    assert await alert_rows(env) == []
    assert len(env.sender.calls) == 1

    await tick(env, T0 + timedelta(days=3))
    assert len(env.sender.calls) == 1


async def test_per_chat_threshold_overrides_the_default(env):
    await seed_extra_chat(env.conn, OTHER_CHAT, "Other Chat")
    # Default 3600: CHAT (3 h threshold) stays quiet after 2 h, OTHER_CHAT (10 min) alerts.
    await set_chat(env, CHAT, added_at=T0 - timedelta(hours=2), threshold=10_800)
    await set_chat(env, OTHER_CHAT, added_at=T0 - timedelta(minutes=30), threshold=600)

    await tick(env, T0)

    (call,) = env.sender.calls
    assert "Other Chat" in call.text
    assert [row[0] for row in await alert_rows(env)] == [OTHER_CHAT]


async def test_failed_alert_send_is_not_recorded_and_is_retried_on_the_next_tick(env):
    await set_chat(env, added_at=T0 - timedelta(hours=2))
    env.sender.outcomes = [RuntimeError("telegram down")]

    await tick(env, T0)
    assert await alert_rows(env) == []
    assert len(env.sender.calls) == 1

    await tick(env, T0 + timedelta(seconds=60))
    assert len(env.sender.calls) == 2
    assert len(await alert_rows(env)) == 1


async def test_a_dead_admin_chat_is_not_recorded_and_never_raises(env):
    await set_chat(env, added_at=T0 - timedelta(hours=2))
    env.sender.outcomes = [DestinationError("chat not found")]

    await tick(env, T0)

    assert await alert_rows(env) == []


# --- the restart-safe reference ----------------------------------------------------


async def test_first_start_uses_service_start_so_a_long_idle_chat_does_not_alert_at_once(env):
    await set_chat(env, added_at=T0 - timedelta(days=30))
    fc = FakeClock(utc=T0)

    await run_monitor(env, fc, service_start=T0)
    assert env.sender.calls == []

    await tick(env, T0 + timedelta(seconds=THRESHOLD), service_start=T0)
    assert env.sender.calls == []
    await tick(env, T0 + timedelta(seconds=THRESHOLD + 1), service_start=T0)
    assert len(env.sender.calls) == 1


async def test_short_restart_keeps_the_silence_clock(env):
    await set_chat(env, added_at=T0 - timedelta(hours=2))
    # Downtime exactly equal to the threshold keeps the clock: the old silence counts.
    await tick(
        env, T0, service_start=T0, prev_alive_at=T0 - timedelta(seconds=THRESHOLD)
    )

    assert len(env.sender.calls) == 1


async def test_long_downtime_resets_the_clock_to_service_start(env):
    await set_chat(env, added_at=T0 - timedelta(hours=2))
    gone = T0 - timedelta(seconds=THRESHOLD + 1)

    await tick(env, T0, service_start=T0, prev_alive_at=gone)
    assert env.sender.calls == []

    await tick(env, T0 + timedelta(seconds=THRESHOLD), service_start=T0, prev_alive_at=gone)
    assert env.sender.calls == []
    await tick(env, T0 + timedelta(seconds=THRESHOLD + 1), service_start=T0, prev_alive_at=gone)
    assert len(env.sender.calls) == 1


async def test_silent_chat_restarted_every_two_hours_still_alerts_once_the_threshold_passes(
    tmp_path,
):
    conn, _, lock = await open_notify_db(tmp_path)
    sender = FakeSender()
    settings = make_settings(
        tmp_path,
        heartbeat_silence_default_s=10_800,
        heartbeat_check_interval_s=3600,
        notify_alert_max_attempts=1,
    )
    env = SimpleNamespace(conn=conn, lock=lock, sender=sender, settings=settings)
    try:
        last_message = T0
        await set_chat(env, added_at=T0 - timedelta(days=2))
        await message(env, CHAT, last_message)

        # Run 1: first start, two quiet ticks at +10 s and +1 h 10 s.
        run1 = FakeClock(utc=last_message + timedelta(seconds=10))
        await run_monitor(env, run1, service_start=run1.utc, ticks=2)
        assert sender.calls == []
        # Run 2: restarted two hours after the message; ticks at +2 h and +3 h (quiet).
        run2 = FakeClock(utc=last_message + timedelta(hours=2))
        await run_monitor(env, run2, service_start=run2.utc, ticks=2)
        assert sender.calls == []
        # Run 3: restarted at +4 h; the first tick sees 4 h of silence and alerts once.
        run3 = FakeClock(utc=last_message + timedelta(hours=4))
        await run_monitor(env, run3, service_start=run3.utc, ticks=3)

        assert len(sender.calls) == 1
        (count,) = (await fetch_all(conn, "SELECT COUNT(*) FROM silence_alerts"))[0]
        assert count == 1
    finally:
        await conn.close()


async def test_tick_persists_last_alive_at_every_time(env):
    await set_chat(env, added_at=T0)
    fc = FakeClock(utc=T0)
    seen: list[str | None] = []
    done = 0

    async def sleep(seconds: float) -> None:
        nonlocal done
        seen.append(await store.get_service_state(env.conn, silence.LAST_ALIVE_KEY))
        await fc.sleep(seconds)
        done += 1
        if done >= 3:
            raise Stop

    with pytest.raises(Stop):
        await silence.run_silence_monitor(
            env.conn,
            env.lock,
            env.sender,
            env.settings,
            service_start=T0,
            now=fc.now,
            sleep=sleep,
        )

    assert seen == [format_ts(T0 + timedelta(seconds=60 * i)) for i in range(3)]


async def test_previous_alive_value_is_read_once_at_start(env):
    await set_chat(env, added_at=T0 - timedelta(hours=2))
    await store.set_service_state(
        env.conn, silence.LAST_ALIVE_KEY, format_ts(T0 - timedelta(seconds=THRESHOLD + 1))
    )
    fc = FakeClock(utc=T0)

    # The first tick judges a long downtime (reference = service start). If the value were
    # re-read after the first write, the gap would look short and the chat would alert.
    await run_monitor(env, fc, service_start=T0, ticks=5)

    assert env.sender.calls == []
    assert await alert_rows(env) == []


# --- isolation, logging, wiring ----------------------------------------------------


async def test_failing_chat_does_not_stop_the_tick(env, caplog):
    await seed_extra_chat(env.conn, OTHER_CHAT, "Other Chat")
    await env.conn.execute("UPDATE chats SET added_at = 'garbage' WHERE id = ?", (CHAT,))
    await env.conn.commit()
    await set_chat(env, OTHER_CHAT, added_at=T0 - timedelta(hours=2))
    caplog.set_level(logging.INFO, logger="shaitan.notify.silence")

    await tick(env, T0)

    assert [row[0] for row in await alert_rows(env)] == [OTHER_CHAT]
    messages = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
    assert messages == [f"silence check failed chat_id={CHAT} exc_type=ValueError"]


async def test_logs_carry_ids_and_durations_not_titles(env, caplog):
    title = "Секретный клиент"
    await env.conn.execute("UPDATE chats SET title = ? WHERE id = ?", (title, CHAT))
    await env.conn.commit()
    await set_chat(env, added_at=T0 - timedelta(hours=2))
    caplog.set_level(logging.DEBUG)

    await tick(env, T0)
    await tick(env, T0 + timedelta(seconds=86_400))
    await message(env, CHAT, T0 + timedelta(seconds=86_500))
    await tick(env, T0 + timedelta(seconds=86_600))

    silence_logs = [
        r.getMessage() for r in caplog.records if r.name == "shaitan.notify.silence"
    ]
    assert len(silence_logs) == 3
    assert silence_logs[0] == f"silence alert chat_id={CHAT} silent_s=7200"
    assert all(f"chat_id={CHAT}" in m for m in silence_logs)
    everything = "\n".join(r.getMessage() for r in caplog.records)
    assert title not in everything
    assert "Секретный" not in everything
    assert title in "\n".join(texts(env))


async def test_alerts_use_the_effective_admin_chat_and_the_bounded_sender(env, monkeypatch):
    settings = make_settings(
        env.tmp_path,
        heartbeat_silence_default_s=THRESHOLD,
        notify_admin_chat_id=ADMIN_CHAT,
        notify_alert_max_attempts=7,
        notify_backoff_max_s=42,
    )
    env.settings = settings
    await set_chat(env, added_at=T0 - timedelta(hours=2))
    seen: list[dict[str, Any]] = []
    real = silence.paced.send_bounded

    async def spy(sender, chat_id, text, **kwargs):
        seen.append({"chat_id": chat_id, "lock_held": env.lock.locked(), **kwargs})
        return await real(sender, chat_id, text, **kwargs)

    monkeypatch.setattr(silence.paced, "send_bounded", spy)

    await tick(env, T0)

    assert seen == [
        {
            "chat_id": ADMIN_CHAT,
            "lock_held": False,
            "kind": "silence",
            "max_attempts": 7,
            "backoff_cap_s": 42,
        }
    ]
    assert env.sender.calls[0].chat_id == ADMIN_CHAT
    assert env.sender.lock_held_during_send == [False]


async def test_hygiene_rejected_traffic_keeps_a_chat_from_being_reported_silent(env):
    # D-109: two chats with the same old added_at; only one receives a media-only reject.
    from lead_support import build_engine

    await seed_extra_chat(env.conn, OTHER_CHAT, "Other Chat")
    old = T0 - timedelta(days=2)
    await set_chat(env, CHAT, added_at=old)
    await set_chat(env, OTHER_CHAT, added_at=old)
    queue: asyncio.Queue = asyncio.Queue()
    queue.put_nowait(
        AuditOnly(
            "hygiene_filtered",
            CHAT,
            5,
            111,
            audit.hygiene_filtered("empty_or_media_only"),
        )
    )
    queue.put_nowait(WORKER_STOP)
    engine = await build_engine(env.tmp_path / "shaitan.db", env.settings)
    await worker.run_worker(
        env.conn,
        engine,
        queue,
        env.settings,
        env.lock,
        now=fixed_clock(T0 - timedelta(seconds=1800)),
    )

    await tick(env, T0)

    (call,) = env.sender.calls
    assert "Other Chat" in call.text
    assert "Test Chat" not in call.text
    assert [row[0] for row in await alert_rows(env)] == [OTHER_CHAT]
