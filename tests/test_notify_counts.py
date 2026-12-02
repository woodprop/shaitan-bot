"""Hourly message counts, the D-109 liveness stamp, the 35-day pruning and service_state (04-09).

Real SQLite through ``store.open_writer``; the accepted-message path is driven through
``worker.process_message`` and the reject path through ``worker.run_worker`` with a queue ended
by ``WORKER_STOP``, both with fixed clocks.
"""

from __future__ import annotations

import asyncio
import io
import logging
import sqlite3
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from lead_support import (
    CHAT,
    NOW,
    OTHER_CHAT,
    build_engine,
    fetch_all,
    fixed_clock,
    make_item,
    seed_basic,
    seed_extra_chat,
)

from shaitan.config import StateSettings
from shaitan.db import DB_FILENAME, Chat
from shaitan.ingest import make_handler
from shaitan.lead import audit, clock, purge, store, worker
from shaitan.lead.hygiene import Reason
from shaitan.lead.items import WORKER_STOP, AuditOnly
from shaitan.lead.store import open_writer

HOUR = "2026-11-29T12"


@pytest.fixture
async def db(tmp_path):
    settings = StateSettings(_env_file=None, state_dir=tmp_path)
    path = tmp_path / DB_FILENAME
    conn = await open_writer(path)
    try:
        niche_id = await seed_basic(conn)
        await seed_extra_chat(conn)
        yield SimpleNamespace(
            conn=conn, path=path, settings=settings, niche_id=niche_id, lock=asyncio.Lock()
        )
    finally:
        await conn.close()


async def _counts(conn) -> list[tuple[Any, ...]]:
    return await fetch_all(
        conn,
        "SELECT chat_id, hour_utc, messages FROM chat_message_counts "
        "ORDER BY chat_id, hour_utc",
    )


async def _heartbeats(conn) -> list[tuple[Any, ...]]:
    return await fetch_all(
        conn,
        "SELECT chat_id, last_message_at, last_message_id FROM chat_heartbeats ORDER BY chat_id",
    )


async def _audits(conn) -> list[tuple[Any, ...]]:
    return await fetch_all(
        conn, "SELECT event_type, chat_id, message_id, details FROM match_audit ORDER BY id"
    )


async def _run(db, *items, now=NOW) -> None:
    queue: asyncio.Queue = asyncio.Queue()
    engine = await build_engine(db.path, db.settings)
    for item in items:
        queue.put_nowait(item)
    queue.put_nowait(WORKER_STOP)
    await asyncio.wait_for(
        worker.run_worker(
            db.conn, engine, queue, db.settings, db.lock, now=fixed_clock(now)
        ),
        timeout=10,
    )


def _reject(reason: str, message_id: int = 1, chat_id: int = CHAT) -> AuditOnly:
    return AuditOnly(
        "hygiene_filtered", chat_id, message_id, 111, audit.hygiene_filtered(reason)
    )


# --- store: count_hour -------------------------------------------------------------


async def test_count_hour_increments_in_the_heartbeat_transaction(db):
    await store.upsert_heartbeat(db.conn, CHAT, "2026-11-29T12:00:00.000Z", 1, count_hour=HOUR)
    assert await _counts(db.conn) == [(CHAT, HOUR, 1)]

    await store.upsert_heartbeat(db.conn, CHAT, "2026-11-29T12:30:00.000Z", 2, count_hour=HOUR)
    assert await _counts(db.conn) == [(CHAT, HOUR, 2)]
    assert await _heartbeats(db.conn) == [(CHAT, "2026-11-29T12:30:00.000Z", 2)]

    await store.upsert_heartbeat(
        db.conn, CHAT, "2026-11-29T13:00:00.000Z", 3, count_hour="2026-11-29T13"
    )
    assert await _counts(db.conn) == [(CHAT, HOUR, 2), (CHAT, "2026-11-29T13", 1)]
    assert not db.conn.in_transaction


async def test_without_count_hour_no_counts_row_is_written(db):
    await store.upsert_heartbeat(db.conn, CHAT, "2026-11-29T12:00:00.000Z", 1)

    assert await _heartbeats(db.conn) == [(CHAT, "2026-11-29T12:00:00.000Z", 1)]
    assert await _counts(db.conn) == []


async def test_unknown_chat_rolls_back_heartbeat_and_counts(db):
    with pytest.raises(sqlite3.IntegrityError):
        await store.upsert_heartbeat(
            db.conn, -999, "2026-11-29T12:00:00.000Z", 1, count_hour=HOUR
        )

    assert await _heartbeats(db.conn) == []
    assert await _counts(db.conn) == []
    assert not db.conn.in_transaction


# --- worker: accepted messages -----------------------------------------------------


async def test_worker_counts_accepted_messages_by_receipt_hour(db):
    engine = await build_engine(db.path, db.settings)
    state = worker.WorkerState()
    for message_id in (1, 2):
        await worker.process_message(
            db.conn,
            engine,
            make_item(message_id=message_id, text="просто привет"),
            db.settings,
            db.lock,
            state,
            fixed_clock(NOW),
        )

    assert await _counts(db.conn) == [(CHAT, clock.format_ts(NOW)[:13], 2)]
    assert clock.format_ts(NOW)[:13] == HOUR


# --- pruning -----------------------------------------------------------------------


async def test_prune_is_strictly_older_than_the_cutoff_hour(db):
    for hour in ("2026-10-25T09", "2026-10-25T10", "2026-10-25T11"):
        await store.upsert_heartbeat(db.conn, CHAT, f"{hour}:00:00.000Z", 1, count_hour=hour)

    async with db.lock:
        deleted = await store.prune_chat_message_counts(db.conn, cutoff_hour="2026-10-25T10")

    assert deleted == 1
    assert [row[1] for row in await _counts(db.conn)] == ["2026-10-25T10", "2026-10-25T11"]


def _purge_settings():
    return SimpleNamespace(raw_text_retention_days=30, raw_text_purge_interval_s=21_600)


async def test_purge_once_prunes_after_35_days_and_keeps_recent_rows(db):
    assert purge.CHAT_MESSAGE_COUNTS_RETENTION_DAYS == 35
    old = clock.format_ts(NOW - timedelta(days=36))[:13]
    edge = clock.format_ts(NOW - timedelta(days=35))[:13]
    recent = clock.format_ts(NOW - timedelta(days=34))[:13]
    for hour in (old, edge, recent):
        await store.upsert_heartbeat(db.conn, CHAT, f"{hour}:00:00.000Z", 1, count_hour=hour)

    purged = await purge.purge_once(db.conn, _purge_settings(), db.lock, now=fixed_clock(NOW))

    assert purged == 0
    assert [row[1] for row in await _counts(db.conn)] == [edge, recent]


async def test_purge_log_stays_a_single_record(db, caplog):
    await store.upsert_heartbeat(
        db.conn, CHAT, "2020-01-01T00:00:00.000Z", 1, count_hour="2020-01-01T00"
    )
    caplog.set_level(logging.DEBUG, logger="shaitan.lead.purge")

    await purge.purge_once(db.conn, _purge_settings(), db.lock, now=fixed_clock(NOW))

    records = [r for r in caplog.records if r.name == "shaitan.lead.purge"]
    assert [r.getMessage() for r in records] == ["raw text purged rows=0"]
    assert await _counts(db.conn) == []


async def test_prune_failure_is_logged_and_does_not_hide_the_purge(db, monkeypatch, caplog):
    niche = db.niche_id
    from lead_support import new_lead

    await store.accept_match(
        db.conn,
        new_lead(niche, created_at=clock.format_ts(NOW - timedelta(days=60))),
        cutoff="2000-01-01T00:00:00.000Z",
    )

    async def boom(conn, *, cutoff_hour):
        raise RuntimeError("secret detail")

    monkeypatch.setattr(purge, "prune_chat_message_counts", boom)
    caplog.set_level(logging.INFO, logger="shaitan.lead.purge")

    purged = await purge.purge_once(db.conn, _purge_settings(), db.lock, now=fixed_clock(NOW))

    assert purged == 1
    messages = [r.getMessage() for r in caplog.records if r.name == "shaitan.lead.purge"]
    assert "chat message counts prune failed exc_type=RuntimeError" in messages
    assert "raw text purged rows=1" in messages
    assert all("secret detail" not in m for m in messages)


# --- service_state -----------------------------------------------------------------


async def test_service_state_round_trip(db):
    assert await store.get_service_state(db.conn, "k") is None

    await store.set_service_state(db.conn, "k", "one")
    assert await store.get_service_state(db.conn, "k") == "one"

    await store.set_service_state(db.conn, "k", "two")
    assert await store.get_service_state(db.conn, "k") == "two"
    assert await store.get_service_state(db.conn, "other") is None
    assert not db.conn.in_transaction


# --- D-109: hygiene rejects advance the liveness signal ----------------------------


@pytest.mark.parametrize(
    "reason",
    [
        Reason.bot,
        Reason.service,
        Reason.no_sender,
        Reason.empty_or_media_only,
        Reason.forwarded,
        Reason.too_old,
    ],
)
async def test_hygiene_rejected_non_own_messages_advance_the_heartbeat_and_the_hourly_count(
    db, reason
):
    await _run(db, _reject(reason.value, 5))

    assert await _heartbeats(db.conn) == [(CHAT, clock.format_ts(NOW), 5)]
    assert await _counts(db.conn) == [(CHAT, HOUR, 1)]
    (row,) = await _audits(db.conn)
    assert row[:3] == ("hygiene_filtered", CHAT, 5)

    await _run(db, _reject(reason.value, 6))

    assert await _counts(db.conn) == [(CHAT, HOUR, 2)]
    assert len(await _audits(db.conn)) == 2


async def test_own_rejects_stamp_nothing_but_still_leave_their_audit_row(db):
    await _run(db, _reject("own", 3))

    assert await _heartbeats(db.conn) == []
    assert await _counts(db.conn) == []
    (row,) = await _audits(db.conn)
    assert row[:3] == ("hygiene_filtered", CHAT, 3)


async def test_edit_and_delete_items_stamp_nothing(db):
    await _run(
        db,
        AuditOnly("edit_seen", CHAT, 4, 111, audit.edit_seen(3)),
        AuditOnly("delete_seen", CHAT, None, None, audit.delete_seen([2])),
    )

    assert await _heartbeats(db.conn) == []
    assert await _counts(db.conn) == []
    assert len(await _audits(db.conn)) == 2


@pytest.mark.parametrize("details", ["not json", "[1, 2]", "{}", '{"reason": 5}', "null"])
async def test_unreadable_details_stamp_nothing_and_raise_nothing(db, details):
    item = AuditOnly("hygiene_filtered", CHAT, 8, 111, details)

    await worker.liveness_stamp(db.conn, item, db.lock, fixed_clock(NOW))
    await worker.liveness_stamp(
        db.conn,
        AuditOnly("hygiene_filtered", None, None, None, audit.hygiene_filtered("bot")),
        db.lock,
        fixed_clock(NOW),
    )

    assert await _heartbeats(db.conn) == []
    assert await _counts(db.conn) == []


async def test_media_only_and_forwarded_events_move_the_clock_end_to_end(
    db, make_event, tmp_path
):
    queue: asyncio.Queue = asyncio.Queue()
    now = datetime(2026, 11, 23, 10, 0, 5, tzinfo=UTC)
    allowlist = {
        CHAT: Chat(id=CHAT, title="Test Chat", username="testchat", added_at="x"),
        OTHER_CHAT: Chat(id=OTHER_CHAT, title="Other", username=None, added_at="x"),
    }
    handler = make_handler(allowlist, out=io.StringIO(), queue=queue, max_age_s=600, now=lambda: now)

    await handler(make_event(CHAT, 1, ""))
    await handler(make_event(OTHER_CHAT, 2, "forwarded text", fwd_from=object()))
    await handler(make_event(CHAT, 3, "my own words", out=True))
    # The handler only enqueues: it did no I/O of its own.
    assert await _heartbeats(db.conn) == []
    assert queue.qsize() == 3

    queue.put_nowait(WORKER_STOP)
    engine = await build_engine(db.path, db.settings)
    await worker.run_worker(db.conn, engine, queue, db.settings, db.lock, now=fixed_clock(NOW))

    assert sorted(await _heartbeats(db.conn)) == sorted(
        [(CHAT, clock.format_ts(NOW), 1), (OTHER_CHAT, clock.format_ts(NOW), 2)]
    )
    assert sorted(await _counts(db.conn)) == sorted(
        [(CHAT, HOUR, 1), (OTHER_CHAT, HOUR, 1)]
    )
    assert await fetch_all(db.conn, "SELECT 1 FROM leads") == []
    assert len(await _audits(db.conn)) == 3


async def test_audit_failure_does_not_lose_the_liveness_stamp(db, monkeypatch, caplog):
    async def boom(*args, **kwargs):
        raise RuntimeError("audit down")

    monkeypatch.setattr(worker, "insert_audit", boom)
    caplog.set_level(logging.ERROR, logger="shaitan.lead.worker")

    await _run(db, _reject("bot", 7))

    assert await _heartbeats(db.conn) == [(CHAT, clock.format_ts(NOW), 7)]
    assert await _counts(db.conn) == [(CHAT, HOUR, 1)]
    assert await _audits(db.conn) == []
    messages = [r.getMessage() for r in caplog.records]
    assert any(
        "worker failed to process item" in m and "message_id=7" in m for m in messages
    )


async def test_heartbeat_failure_does_not_block_the_audit_row_of_a_rejected_message(
    db, monkeypatch, caplog
):
    async def boom(*args, **kwargs):
        raise RuntimeError("heartbeat down")

    monkeypatch.setattr(worker, "upsert_heartbeat", boom)
    caplog.set_level(logging.ERROR, logger="shaitan.lead.worker")

    await _run(db, _reject("forwarded", 9))

    (row,) = await _audits(db.conn)
    assert row[:3] == ("hygiene_filtered", CHAT, 9)
    assert await _heartbeats(db.conn) == []
    messages = [r.getMessage() for r in caplog.records]
    assert any(
        m.startswith("heartbeat write failed") and "chat_id=%s" not in m and "message_id=9" in m
        for m in messages
    )


async def test_stale_spool_recovered_skip_stamps_nothing(db):
    engine = await build_engine(db.path, db.settings)
    limit = db.settings.ingest_max_message_age_s
    item = make_item(
        message_id=11,
        message_ts=NOW - timedelta(seconds=limit + 5),
        spooled=True,
        recovered=True,
    )

    await worker.process_message(
        db.conn, engine, item, db.settings, db.lock, worker.WorkerState(), fixed_clock(NOW)
    )

    assert await _heartbeats(db.conn) == []
    assert await _counts(db.conn) == []
    (row,) = await _audits(db.conn)
    assert row[0] == "hygiene_filtered"
