"""The worker wake-up: a committed lead sets the shared event, nothing else does (D-71).

Unit tests drive ``process_message`` and ``run_worker`` on a real migrated database; the
end-to-end test runs the real worker and the real notifier loop together with a poll interval
so long that only the wake event can deliver the card within the timeout.
"""

from __future__ import annotations

import asyncio
import dataclasses

import pytest
from lead_support import NOW, build_engine, fetch_all, fixed_clock, make_item
from notify_support import LEADS_CHAT, FakeSender, make_settings, open_notify_db

from shaitan.lead import worker
from shaitan.lead.items import WORKER_STOP, AuditOnly
from shaitan.notify.outbox import run_notifier


@pytest.fixture
async def notify_db(tmp_path):
    conn, niche_id, lock = await open_notify_db(tmp_path)
    try:
        yield conn, niche_id, lock
    finally:
        await conn.close()


async def _process(conn, engine, settings, lock, state, item) -> None:
    await worker.process_message(conn, engine, item, settings, lock, state, fixed_clock(NOW))


async def test_committed_lead_sets_the_wake_event(notify_db, tmp_path):
    conn, _, lock = notify_db
    settings = make_settings(tmp_path)
    engine = await build_engine(tmp_path / "shaitan.db", settings)
    wake = asyncio.Event()
    state = worker.WorkerState(wake=wake)

    await _process(conn, engine, settings, lock, state, make_item(message_id=1))

    assert wake.is_set()
    assert await fetch_all(conn, "SELECT COUNT(*) FROM leads") == [(1,)]

    # A second message from the same sender inside the dedup window is suppressed.
    wake.clear()
    await _process(conn, engine, settings, lock, state, make_item(message_id=2))

    assert not wake.is_set()
    assert await fetch_all(conn, "SELECT COUNT(*) FROM leads") == [(1,)]
    assert await fetch_all(
        conn, "SELECT COUNT(*) FROM match_audit WHERE event_type = 'dedup_suppressed'"
    ) == [(1,)]


async def test_non_lead_outcomes_leave_the_wake_event_clear(notify_db, tmp_path, monkeypatch):
    conn, _, lock = notify_db
    settings = make_settings(tmp_path)
    engine = await build_engine(tmp_path / "shaitan.db", settings)
    wake = asyncio.Event()
    state = worker.WorkerState(wake=wake)
    item = make_item(message_id=1)

    # Seed the lead with the event detached, then replay the very same message.
    await _process(conn, engine, settings, lock, worker.WorkerState(), item)
    assert await fetch_all(conn, "SELECT COUNT(*) FROM leads") == [(1,)]
    await _process(conn, engine, settings, lock, state, item)
    assert not wake.is_set()

    # A gate that fails with an exception stores nothing and wakes nobody.
    async def failing_gate(*args, **kwargs):
        raise RuntimeError("gate down")

    monkeypatch.setattr(worker, "accept_match", failing_gate)
    await _process(conn, engine, settings, lock, state, make_item(message_id=9, sender_id=222))
    assert not wake.is_set()
    assert await fetch_all(conn, "SELECT COUNT(*) FROM leads") == [(1,)]

    # An audit-only item (hygiene reject) goes through the real loop and never touches leads.
    queue: asyncio.Queue = asyncio.Queue()
    queue.put_nowait(AuditOnly("hygiene_filtered", item.chat_id, 5, 333, "{}"))
    queue.put_nowait(WORKER_STOP)
    await worker.run_worker(conn, engine, queue, settings, lock, now=fixed_clock(NOW), wake=wake)
    assert not wake.is_set()
    assert await fetch_all(
        conn, "SELECT COUNT(*) FROM match_audit WHERE event_type = 'hygiene_filtered'"
    ) == [(1,)]


async def test_default_state_has_no_wake_and_changes_nothing(notify_db, tmp_path):
    conn, _, lock = notify_db
    settings = make_settings(tmp_path)
    engine = await build_engine(tmp_path / "shaitan.db", settings)
    state = worker.WorkerState()

    assert state.wake is None
    assert dataclasses.fields(worker.WorkerState)[-1].default is None

    await _process(conn, engine, settings, lock, state, make_item(message_id=1))

    assert await fetch_all(conn, "SELECT COUNT(*) FROM leads") == [(1,)]
    assert state.wake is None

    # run_worker without a wake keyword behaves as in Phase 3.
    queue: asyncio.Queue = asyncio.Queue()
    queue.put_nowait(make_item(message_id=2, sender_id=222))
    queue.put_nowait(WORKER_STOP)
    await worker.run_worker(conn, engine, queue, settings, lock, now=fixed_clock(NOW))
    assert await fetch_all(conn, "SELECT COUNT(*) FROM leads") == [(2,)]


async def test_worker_commit_wakes_the_notifier_end_to_end(notify_db, tmp_path):
    conn, _, lock = notify_db
    # Only the wake event can deliver within the timeout: the fallback poll is an hour away.
    settings = make_settings(tmp_path, notify_poll_interval_s=3600)
    engine = await build_engine(tmp_path / "shaitan.db", settings)
    sender = FakeSender(lock=lock)
    wake = asyncio.Event()
    queue: asyncio.Queue = asyncio.Queue()

    notifier = asyncio.create_task(run_notifier(conn, lock, sender, settings, wake))
    try:
        await asyncio.sleep(0.05)  # the first pass finds nothing and parks on the wake wait
        assert sender.calls == []

        worker_task = asyncio.create_task(
            worker.run_worker(conn, engine, queue, settings, lock, wake=wake)
        )
        queue.put_nowait(make_item(message_id=1))
        queue.put_nowait(WORKER_STOP)

        async def delivered() -> None:
            while not sender.calls:
                await asyncio.sleep(0.01)
            # The mark is committed right after the send returns; wait for it too.
            while await fetch_all(conn, "SELECT 1 FROM leads WHERE tg_notified_at IS NULL"):
                await asyncio.sleep(0.01)

        await asyncio.wait_for(delivered(), timeout=2)
        await worker_task

        assert len(sender.calls) == 1
        assert sender.calls[0].chat_id == LEADS_CHAT
        assert await fetch_all(
            conn, "SELECT tg_notified_at IS NOT NULL, tg_delivery, tg_notify_attempts FROM leads"
        ) == [(1, "card", 1)]
    finally:
        notifier.cancel()
    with pytest.raises(asyncio.CancelledError):
        await notifier
