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
from lead_support import (
    CHAT,
    OTHER_CHAT,
    build_engine,
    fetch_all,
    fixed_clock,
    seed_basic,
)
from telethon import events
from telethon.tl import types

from shaitan.config import StateSettings
from shaitan.db import DB_FILENAME, Chat
from shaitan.ingest import (
    RECORD_FIELDS,
    make_delete_handler,
    make_edit_handler,
    make_handler,
    register_edit_delete,
    register_ingest,
)
from shaitan.lead import audit, store
from shaitan.lead.hygiene import Reason
from shaitan.lead.items import WORKER_STOP, AuditOnly, IngestedMessage
from shaitan.lead.spool import Spool
from shaitan.lead.worker import run_worker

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


# --- edit and delete handlers ----------------------------------------------------------


def _edit_event(chat_id: int, message_id: int, text: str | None, sender_id: int | None = 111):
    message = SimpleNamespace(id=message_id, message=text)
    return SimpleNamespace(chat_id=chat_id, sender_id=sender_id, message=message)


def _delete_event(chat_id: int | None, deleted_ids: list[int]):
    return SimpleNamespace(chat_id=chat_id, deleted_ids=deleted_ids)


async def test_edit_in_allowlisted_chat_enqueues_one_edit_seen():
    queue: asyncio.Queue = asyncio.Queue()
    await make_edit_handler(_allowlist(), queue=queue)(_edit_event(CHAT, 5, "abcdef"))

    (item,) = _drain(queue)
    assert item == AuditOnly("edit_seen", CHAT, 5, 111, audit.edit_seen(6))
    assert json.loads(item.details) == {"new_len": 6}


async def test_edit_without_text_records_length_zero():
    queue: asyncio.Queue = asyncio.Queue()
    handler = make_edit_handler(_allowlist(), queue=queue)
    await handler(_edit_event(CHAT, 5, None))
    await handler(_edit_event(CHAT, 6, ""))
    assert [json.loads(i.details) for i in _drain(queue)] == [{"new_len": 0}, {"new_len": 0}]


async def test_edit_in_foreign_chat_enqueues_nothing():
    queue: asyncio.Queue = asyncio.Queue()
    await make_edit_handler(_allowlist(), queue=queue)(_edit_event(OTHER_CHAT, 5, "abc"))
    assert queue.empty()


async def test_edit_handler_never_queues_an_ingested_message():
    queue: asyncio.Queue = asyncio.Queue()
    handler = make_edit_handler(_allowlist(), queue=queue)
    await handler(_edit_event(CHAT, 5, SECRET))
    items = _drain(queue)
    assert items
    assert all(isinstance(item, AuditOnly) for item in items)


async def test_delete_in_allowlisted_chat_enqueues_one_delete_seen():
    queue: asyncio.Queue = asyncio.Queue()
    await make_delete_handler(_allowlist(), queue=queue)(_delete_event(CHAT, [9, 3, 7]))

    (item,) = _drain(queue)
    assert item == AuditOnly("delete_seen", CHAT, None, None, audit.delete_seen([9, 3, 7]))
    assert json.loads(item.details) == {"message_ids": [9, 3, 7]}


async def test_delete_without_chat_id_is_recorded():
    queue: asyncio.Queue = asyncio.Queue()
    await make_delete_handler(_allowlist(), queue=queue)(_delete_event(None, [4]))
    (item,) = _drain(queue)
    assert item == AuditOnly("delete_seen", None, None, None, audit.delete_seen([4]))


async def test_delete_in_known_foreign_chat_enqueues_nothing():
    queue: asyncio.Queue = asyncio.Queue()
    await make_delete_handler(_allowlist(), queue=queue)(_delete_event(OTHER_CHAT, [4]))
    assert queue.empty()


async def test_edit_and_delete_handlers_log_ids_only(caplog):
    caplog.set_level(logging.DEBUG, logger="shaitan.ingest")
    queue: asyncio.Queue = asyncio.Queue()
    await make_edit_handler(_allowlist(), queue=queue)(_edit_event(CHAT, 5, SECRET))
    await make_delete_handler(_allowlist(), queue=queue)(_delete_event(CHAT, [5]))
    records = [r for r in caplog.records if r.name == "shaitan.ingest"]
    assert records
    assert all(r.levelno == logging.DEBUG for r in records)
    assert SECRET not in caplog.text


def test_edit_and_delete_handlers_are_coroutine_functions():
    edit = make_edit_handler(_allowlist(), queue=asyncio.Queue())
    delete = make_delete_handler(_allowlist(), queue=asyncio.Queue())
    assert inspect.iscoroutinefunction(edit)
    assert inspect.iscoroutinefunction(delete)


class _RecordingClient:
    def __init__(self):
        self.calls: list[tuple[object, object, dict]] = []

    def add_event_handler(self, callback, event=None, **kwargs):
        self.calls.append((callback, event, kwargs))


def test_register_edit_delete_attaches_two_bare_builders():
    client = _RecordingClient()
    edit, delete = register_edit_delete(client, _allowlist(), queue=asyncio.Queue())

    assert len(client.calls) == 2
    (edit_cb, edit_builder, edit_kw), (delete_cb, delete_builder, delete_kw) = client.calls
    assert edit_cb is edit
    assert delete_cb is delete
    assert type(edit_builder) is events.MessageEdited
    assert type(delete_builder) is events.MessageDeleted
    assert edit_kw == {} and delete_kw == {}
    # Bare builders: no chats filter.
    assert edit_builder.chats is None and delete_builder.chats is None


def test_register_ingest_still_attaches_one_bare_new_message():
    client = _RecordingClient()
    handler = register_ingest(client, _allowlist(), queue=asyncio.Queue(), max_age_s=MAX_AGE_S)
    assert len(client.calls) == 1
    callback, builder, kwargs = client.calls[0]
    assert callback is handler
    assert type(builder) is events.NewMessage
    assert kwargs == {}


# --- end to end: INGEST-03 and INGEST-04 -----------------------------------------------


async def test_noise_creates_no_lead_and_edits_and_deletes_leave_the_lead_alone(
    tmp_path, make_event
):
    settings = StateSettings(_env_file=None, state_dir=tmp_path)
    conn = await store.open_writer(tmp_path / DB_FILENAME)
    try:
        await seed_basic(conn)
        engine = await build_engine(tmp_path / DB_FILENAME, settings)
        lock = asyncio.Lock()
        queue: asyncio.Queue = asyncio.Queue()
        clock_now = fixed_clock(NOW)
        allowlist = _allowlist()
        handler = make_handler(
            allowlist, queue=queue, max_age_s=MAX_AGE_S, now=clock_now, out=io.StringIO()
        )
        edit_handler = make_edit_handler(allowlist, queue=queue)
        delete_handler = make_delete_handler(allowlist, queue=queue)

        text = "Нужен ремонт квартиры"
        forwarded = SimpleNamespace(
            chat_id=CHAT,
            sender_id=111,
            message=types.Message(
                id=105,
                peer_id=types.PeerChannel(1234567890),
                date=EVENT_DATE,
                message=text,
                fwd_from=types.MessageFwdHeader(date=EVENT_DATE),
            ),
        )
        noise = [
            make_event(CHAT, 101, text, out=True),
            make_event(CHAT, 102, text, bot=True),
            _real_service_event(103),
            make_event(CHAT, 104, ""),
            forwarded,
            make_event(CHAT, 106, text, date=NOW - timedelta(seconds=MAX_AGE_S + 60)),
        ]
        for event in noise:
            await handler(event)
        await handler(make_event(CHAT, 200, text))
        queue.put_nowait(WORKER_STOP)
        await run_worker(conn, engine, queue, settings, lock, now=clock_now)

        lead_sql = "SELECT * FROM leads ORDER BY lead_id"
        leads = await fetch_all(conn, lead_sql)
        assert len(leads) == 1
        assert leads[0][5] == 200
        hygiene_rows = await fetch_all(
            conn,
            "SELECT chat_id, message_id, details FROM match_audit "
            "WHERE event_type = 'hygiene_filtered' ORDER BY id",
        )
        assert [(row[0], row[1]) for row in hygiene_rows] == [
            (CHAT, message_id) for message_id in (101, 102, 103, 104, 105, 106)
        ]
        assert [json.loads(row[2])["reason"] for row in hygiene_rows] == [
            "own",
            "bot",
            "service",
            "empty_or_media_only",
            "forwarded",
            "too_old",
        ]

        edited = "Нужен ремонт квартиры срочно"
        await edit_handler(_edit_event(CHAT, 200, edited))
        await delete_handler(_delete_event(CHAT, [200]))
        queue.put_nowait(WORKER_STOP)
        await run_worker(conn, engine, queue, settings, lock, now=clock_now)

        assert await fetch_all(conn, lead_sql) == leads
        extra = await fetch_all(
            conn,
            "SELECT event_type, chat_id, message_id, details FROM match_audit "
            "WHERE event_type IN ('edit_seen', 'delete_seen') ORDER BY id",
        )
        assert extra == [
            ("edit_seen", CHAT, 200, audit.edit_seen(len(edited))),
            ("delete_seen", CHAT, None, audit.delete_seen([200])),
        ]
    finally:
        await conn.close()
