"""The NewMessage, edit and delete handlers: hygiene, spool, queue handoff and audit-only items."""

from __future__ import annotations

import asyncio
import inspect
import io
import json
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from lead_support import CHAT, OTHER_CHAT, fixed_clock
from telethon.tl import types

from shaitan.db import Chat
from shaitan.ingest import RECORD_FIELDS, make_handler
from shaitan.lead import audit
from shaitan.lead.hygiene import Reason
from shaitan.lead.items import AuditOnly, IngestedMessage
from shaitan.lead.spool import Spool

EVENT_DATE = datetime(2026, 11, 23, 10, 0, 0, 123456, tzinfo=UTC)
NOW = EVENT_DATE + timedelta(seconds=5)
MAX_AGE_S = 600
SECRET = "секретный текст ремонт"


def _allowlist(title: str | None = "Test Chat") -> dict[int, Chat]:
    return {CHAT: Chat(id=CHAT, title=title, username=None, added_at="x")}


def _handler(queue, *, allowlist=None, **overrides):
    kwargs = {"queue": queue, "max_age_s": MAX_AGE_S, "now": fixed_clock(NOW), "out": io.StringIO()}
    kwargs.update(overrides)
    return make_handler(allowlist if allowlist is not None else _allowlist(), **kwargs)


def _drain(queue: asyncio.Queue) -> list:
    items = []
    while not queue.empty():
        items.append(queue.get_nowait())
    return items


def _real_service_event(message_id: int = 7) -> SimpleNamespace:
    message = types.MessageService(
        id=message_id,
        peer_id=types.PeerChannel(1234567890),
        date=EVENT_DATE,
        action=types.MessageActionChatJoinedByLink(inviter_id=5),
    )
    return SimpleNamespace(chat_id=CHAT, sender_id=222, message=message)


# --- accepted messages -----------------------------------------------------------------


async def test_clean_event_queues_one_ingested_message(make_event):
    queue: asyncio.Queue = asyncio.Queue()
    await _handler(queue)(make_event(CHAT, 11, SECRET))

    (item,) = _drain(queue)
    assert item == IngestedMessage(
        chat_id=CHAT,
        chat_title="Test Chat",
        message_id=11,
        sender_id=111,
        sender_username="ann",
        sender_display_name="Ann Lee",
        text=SECRET,
        message_ts=EVENT_DATE,
        sender_cached=True,
        spooled=False,
        recovered=False,
    )
    assert item.message_ts.tzinfo is not None


async def test_chat_without_title_falls_back_to_chat_id(make_event):
    queue: asyncio.Queue = asyncio.Queue()
    await _handler(queue, allowlist=_allowlist(title=None))(make_event(CHAT, 1, SECRET))
    (item,) = _drain(queue)
    assert item.chat_title == str(CHAT)


async def test_user_without_username_gets_none(make_event):
    queue: asyncio.Queue = asyncio.Queue()
    await _handler(queue)(make_event(CHAT, 1, SECRET, username=None))
    (item,) = _drain(queue)
    assert item.sender_username is None


async def test_accepted_item_is_spooled_and_marked(make_event, tmp_path):
    spool = Spool(tmp_path / "spool.jsonl")
    spool.recover()
    queue: asyncio.Queue = asyncio.Queue()
    try:
        await _handler(queue, spool=spool)(make_event(CHAT, 1, SECRET))
        (item,) = _drain(queue)
        assert item.spooled is True
        assert item.recovered is False
        assert spool.pending == 1
        assert len((tmp_path / "spool.jsonl").read_bytes().splitlines()) == 1
    finally:
        spool.close()


async def test_spool_line_is_on_disk_before_the_item_is_queued(make_event, tmp_path):
    path = tmp_path / "spool.jsonl"
    spool = Spool(path)
    spool.recover()
    seen: list[int] = []

    class CheckingQueue(asyncio.Queue):
        def put_nowait(self, item):
            seen.append(path.stat().st_size)
            super().put_nowait(item)

    queue = CheckingQueue()
    try:
        await _handler(queue, spool=spool)(make_event(CHAT, 1, SECRET))
    finally:
        spool.close()
    assert len(seen) == 1
    assert seen[0] > 0


async def test_spool_failure_still_enqueues_and_logs_ids_only(make_event, caplog):
    class BrokenSpool:
        def append(self, item):
            raise OSError(f"disk full while writing {item.text}")

    queue: asyncio.Queue = asyncio.Queue()
    caplog.set_level(logging.DEBUG, logger="shaitan.ingest")
    await _handler(queue, spool=BrokenSpool())(make_event(CHAT, 21, SECRET))

    (item,) = _drain(queue)
    assert isinstance(item, IngestedMessage)
    assert item.spooled is False
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errors) == 1
    message = errors[0].getMessage()
    assert message.startswith("spool append failed")
    assert f"chat_id={CHAT}" in message
    assert "message_id=21" in message
    assert "OSError" in message
    assert errors[0].exc_info is None
    assert SECRET not in caplog.text
    assert "disk full" not in caplog.text


# --- rejected messages -----------------------------------------------------------------


def _reject_cases(make_event):
    def own():
        return make_event(CHAT, 31, SECRET, out=True)

    def bot():
        return make_event(CHAT, 31, SECRET, bot=True)

    def no_sender():
        return make_event(CHAT, 31, SECRET, sender_id=None)

    def empty_none():
        return make_event(CHAT, 31, None)

    def empty_blank():
        return make_event(CHAT, 31, "")

    def forwarded():
        message = types.Message(
            id=31,
            peer_id=types.PeerChannel(1234567890),
            date=EVENT_DATE,
            message=SECRET,
            fwd_from=types.MessageFwdHeader(date=EVENT_DATE),
        )
        return SimpleNamespace(chat_id=CHAT, sender_id=111, message=message)

    def too_old():
        return make_event(CHAT, 31, SECRET, date=NOW - timedelta(seconds=MAX_AGE_S + 41))

    return {
        "own": (own, Reason.own, None),
        "bot": (bot, Reason.bot, None),
        "service": (lambda: _real_service_event(31), Reason.service, None),
        "no_sender": (no_sender, Reason.no_sender, None),
        "empty_none": (empty_none, Reason.empty_or_media_only, None),
        "empty_blank": (empty_blank, Reason.empty_or_media_only, None),
        "forwarded": (forwarded, Reason.forwarded, None),
        "too_old": (too_old, Reason.too_old, MAX_AGE_S + 41),
    }


@pytest.mark.parametrize(
    "case",
    ["own", "bot", "service", "no_sender", "empty_none", "empty_blank", "forwarded", "too_old"],
)
async def test_rejected_event_becomes_one_hygiene_audit_item(case, make_event, tmp_path):
    build, reason, age_s = _reject_cases(make_event)[case]
    event = build()
    spool = Spool(tmp_path / "spool.jsonl")
    spool.recover()
    queue: asyncio.Queue = asyncio.Queue()
    out = io.StringIO()
    try:
        await _handler(queue, spool=spool, out=out, trace=True)(event)
        assert spool.pending == 0
    finally:
        spool.close()

    (item,) = _drain(queue)
    assert item == AuditOnly(
        "hygiene_filtered",
        CHAT,
        event.message.id,
        event.sender_id,
        audit.hygiene_filtered(reason, age_s),
    )
    assert out.getvalue() == ""


async def test_too_old_details_carry_whole_second_age(make_event):
    queue: asyncio.Queue = asyncio.Queue()
    event = make_event(CHAT, 1, SECRET, date=NOW - timedelta(seconds=700, milliseconds=900))
    await _handler(queue)(event)
    (item,) = _drain(queue)
    assert json.loads(item.details) == {"reason": "too_old", "age_s": 700}


async def test_non_allowlisted_chat_produces_nothing(make_event, caplog, monkeypatch):
    import shaitan.ingest as ingest_module

    def boom(*args, **kwargs):
        raise AssertionError("hygiene must not run for a foreign chat")

    monkeypatch.setattr(ingest_module.hygiene, "accept", boom)
    caplog.set_level(logging.DEBUG, logger="shaitan.ingest")
    queue: asyncio.Queue = asyncio.Queue()
    out = io.StringIO()
    await _handler(queue, out=out, trace=True)(make_event(OTHER_CHAT, 1, SECRET))

    assert queue.empty()
    assert out.getvalue() == ""
    assert [r for r in caplog.records if r.name == "shaitan.ingest"] == []


async def test_allowlist_is_read_live_not_copied(make_event):
    allowlist: dict[int, Chat] = {}
    queue: asyncio.Queue = asyncio.Queue()
    handler = _handler(queue, allowlist=allowlist)
    await handler(make_event(CHAT, 1, SECRET))
    assert queue.empty()

    allowlist[CHAT] = Chat(id=CHAT, title="Late", username=None, added_at="x")
    await handler(make_event(CHAT, 2, SECRET))
    (item,) = _drain(queue)
    assert item.chat_title == "Late"


# --- stdout trace and logging ----------------------------------------------------------


async def test_trace_off_keeps_stdout_empty(make_event):
    out = io.StringIO()
    queue: asyncio.Queue = asyncio.Queue()
    await _handler(queue, out=out, trace=False)(make_event(CHAT, 1, SECRET))
    assert out.getvalue() == ""
    assert queue.qsize() == 1


async def test_trace_on_emits_one_json_line_per_accepted_event_only(make_event):
    out = io.StringIO()
    queue: asyncio.Queue = asyncio.Queue()
    handler = _handler(queue, out=out, trace=True)
    await handler(make_event(CHAT, 1, SECRET))
    await handler(make_event(CHAT, 2, SECRET, out=True))
    await handler(make_event(CHAT, 3, SECRET))

    lines = out.getvalue().split("\n")
    assert lines.pop() == ""
    records = [json.loads(line) for line in lines]
    assert [r["message_id"] for r in records] == [1, 3]
    for record in records:
        assert tuple(record) == RECORD_FIELDS
    assert records[0]["text"] == SECRET


async def test_info_line_carries_ids_and_flag_never_text(make_event, caplog):
    caplog.set_level(logging.INFO, logger="shaitan.ingest")
    queue: asyncio.Queue = asyncio.Queue()
    handler = _handler(queue)
    await handler(make_event(CHAT, 5, SECRET))
    uncached = make_event(CHAT, 6, SECRET)
    uncached.message.sender = None
    await handler(uncached)
    await handler(make_event(CHAT, 7, SECRET, out=True))

    messages = [r.getMessage() for r in caplog.records if r.levelno >= logging.INFO]
    assert messages == [
        f"message ingested chat_id={CHAT} message_id=5 text_len={len(SECRET)} sender_cached=1",
        f"message ingested chat_id={CHAT} message_id=6 text_len={len(SECRET)} sender_cached=0",
    ]
    assert SECRET not in caplog.text


async def test_reject_path_logs_at_debug_only(make_event, caplog):
    caplog.set_level(logging.DEBUG, logger="shaitan.ingest")
    queue: asyncio.Queue = asyncio.Queue()
    await _handler(queue)(make_event(CHAT, 9, SECRET, out=True))

    records = [r for r in caplog.records if r.name == "shaitan.ingest"]
    assert records
    assert all(r.levelno == logging.DEBUG for r in records)
    assert SECRET not in caplog.text


# --- ordering and edges ----------------------------------------------------------------


async def test_events_with_identical_dates_keep_dispatch_order(make_event):
    queue: asyncio.Queue = asyncio.Queue()
    handler = _handler(queue)
    for message_id in (41, 42, 43):
        await handler(make_event(CHAT, message_id, SECRET, date=EVENT_DATE))
    assert [item.message_id for item in _drain(queue)] == [41, 42, 43]


async def test_uncached_sender_with_sender_id_is_accepted_and_flagged(make_event):
    queue: asyncio.Queue = asyncio.Queue()
    event = make_event(CHAT, 1, SECRET)
    event.message.sender = None
    await _handler(queue)(event)
    (item,) = _drain(queue)
    assert isinstance(item, IngestedMessage)
    assert item.sender_cached is False
    assert item.sender_display_name == ""
    assert item.sender_username is None


async def test_none_text_never_raises_and_yields_hygiene_item(make_event):
    queue: asyncio.Queue = asyncio.Queue()
    await _handler(queue)(make_event(CHAT, 1, None))
    (item,) = _drain(queue)
    assert isinstance(item, AuditOnly)
    assert item.event_type == "hygiene_filtered"


# --- construction ----------------------------------------------------------------------


def test_queue_without_max_age_raises_at_construction():
    with pytest.raises(ValueError, match="max_age_s"):
        make_handler(_allowlist(), queue=asyncio.Queue())


async def test_queue_less_handler_keeps_phase_1_behavior(make_event):
    out = io.StringIO()
    handler = make_handler(_allowlist(), out=out)
    await handler(make_event(CHAT, 1, SECRET))
    await handler(make_event(CHAT, 2, SECRET, out=True))
    assert len(out.getvalue().splitlines()) == 2


def test_handler_is_a_coroutine_function():
    handler = make_handler(_allowlist(), queue=asyncio.Queue(), max_age_s=MAX_AGE_S)
    assert inspect.iscoroutinefunction(handler)
