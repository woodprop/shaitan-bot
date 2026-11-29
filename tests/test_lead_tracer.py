"""Tracer: one matching message goes handler -> queue -> worker -> accept gate -> one leads row."""

from __future__ import annotations

import asyncio
import io
import logging
import uuid
from datetime import UTC, datetime

from lead_support import CHAT, build_engine, fetch_all, seed_basic

from shaitan.config import StateSettings
from shaitan.db import DB_FILENAME, Chat, open_db
from shaitan.ingest import make_handler
from shaitan.lead.items import WORKER_STOP, AuditOnly, IngestedMessage
from shaitan.lead.worker import run_worker

TEXT = "Нужен ремонт квартиры"
# A few seconds after the default make_event date, so every test message is fresh.
_NOW = datetime(2026, 11, 23, 10, 0, 5, tzinfo=UTC)


def _now() -> datetime:
    return _NOW


def _settings(tmp_path) -> StateSettings:
    return StateSettings(_env_file=None, state_dir=tmp_path)


async def _run_pipeline(tmp_path, events):
    """Seed a database, push ``events`` through the real handler and worker, return leads."""
    settings = _settings(tmp_path)
    conn = await open_db(tmp_path / DB_FILENAME)
    try:
        await seed_basic(conn)
        engine = await build_engine(tmp_path / DB_FILENAME, settings)
        queue: asyncio.Queue = asyncio.Queue()
        lock = asyncio.Lock()
        allowlist = {CHAT: Chat(id=CHAT, title="Test Chat", username="testchat", added_at="x")}
        handler = make_handler(allowlist, out=io.StringIO(), queue=queue, max_age_s=600, now=_now)
        for event in events:
            await handler(event)
        queue.put_nowait(WORKER_STOP)
        await run_worker(conn, engine, queue, settings, lock)
        leads = await fetch_all(
            conn,
            "SELECT lead_id, niche_id, rule_id, rule_type, chat_id, message_id, sender_id, "
            "tg_notified_at, sheets_appended_at, raw_text_purged_at, tg_notify_attempts, "
            "sheets_attempts FROM leads",
        )
        claims = await fetch_all(conn, "SELECT niche_id, sender_id, lead_id FROM seen_senders")
        return leads, claims
    finally:
        await conn.close()


async def test_one_message_becomes_one_lead_end_to_end(tmp_path, make_event):
    leads, claims = await _run_pipeline(tmp_path, [make_event(CHAT, 1, TEXT)])

    assert len(leads) == 1
    (lead_id, niche_id, rule_id, rule_type, chat_id, message_id, sender_id, *delivery) = leads[0]
    assert len(lead_id) == 36
    assert uuid.UUID(lead_id).version == 7
    assert niche_id >= 1
    assert rule_id >= 1
    assert rule_type == "keyword"
    assert (chat_id, message_id, sender_id) == (CHAT, 1, 111)
    assert delivery == [None, None, None, 0, 0]
    assert claims == [(niche_id, 111, lead_id)]


async def test_second_message_from_same_sender_creates_no_second_lead(tmp_path, make_event):
    leads, claims = await _run_pipeline(
        tmp_path,
        [make_event(CHAT, 1, TEXT), make_event(CHAT, 2, "Срочно нужен ремонт офиса")],
    )

    assert len(leads) == 1
    assert leads[0][5] == 1
    assert len(claims) == 1


async def test_worker_logs_carry_ids_not_text(tmp_path, make_event, caplog):
    caplog.set_level(logging.INFO)
    leads, _ = await _run_pipeline(tmp_path, [make_event(CHAT, 7, TEXT)])

    worker_text = "\n".join(
        r.getMessage() for r in caplog.records if r.name == "shaitan.lead.worker"
    )
    assert leads[0][0] in worker_text
    assert "message_id=7" in worker_text
    assert "ремонт" not in worker_text.lower()
    assert "квартир" not in worker_text.lower()


async def test_lead_inserted_log_carries_sender_cached(tmp_path, make_event, caplog):
    caplog.set_level(logging.INFO)
    await _run_pipeline(tmp_path, [make_event(CHAT, 1, TEXT)])
    cached = [r.getMessage() for r in caplog.records if "lead inserted" in r.getMessage()]
    assert len(cached) == 1
    assert "sender_cached=1" in cached[0]

    caplog.clear()
    uncached_event = make_event(CHAT, 1, TEXT)
    uncached_event.message.sender = None
    (tmp_path / DB_FILENAME).unlink()
    for suffix in ("-wal", "-shm"):
        (tmp_path / (DB_FILENAME + suffix)).unlink(missing_ok=True)
    await _run_pipeline(tmp_path, [uncached_event])
    uncached = [r.getMessage() for r in caplog.records if "lead inserted" in r.getMessage()]
    assert len(uncached) == 1
    assert "sender_cached=0" in uncached[0]


async def test_handler_enqueues_without_touching_sqlite(tmp_path, make_event):
    conn = await open_db(tmp_path / DB_FILENAME)
    await seed_basic(conn)
    await conn.close()  # the writer connection is gone; the handler must not care

    queue: asyncio.Queue = asyncio.Queue()
    allowlist = {CHAT: Chat(id=CHAT, title=None, username=None, added_at="x")}
    handler = make_handler(allowlist, out=io.StringIO(), queue=queue, max_age_s=600, now=_now)

    await handler(make_event(CHAT, 5, TEXT))

    assert queue.qsize() == 1
    item = queue.get_nowait()
    assert isinstance(item, IngestedMessage)
    assert item.chat_title == str(CHAT)
    assert item.message_id == 5
    assert item.sender_id == 111
    assert item.sender_cached is True


async def test_handler_turns_missing_sender_id_into_a_hygiene_item(make_event):
    queue: asyncio.Queue = asyncio.Queue()
    allowlist = {CHAT: Chat(id=CHAT, title="Test Chat", username=None, added_at="x")}
    handler = make_handler(allowlist, out=io.StringIO(), queue=queue, max_age_s=600, now=_now)

    await handler(make_event(CHAT, 1, TEXT, sender_id=None))

    (item,) = [queue.get_nowait()]
    assert isinstance(item, AuditOnly)
    assert (item.event_type, item.chat_id, item.message_id) == ("hygiene_filtered", CHAT, 1)
    assert queue.empty()
