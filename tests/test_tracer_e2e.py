"""Tracer: one allowlisted message from the SQLite allowlist to one stdout JSON line."""

from __future__ import annotations

import ast
import asyncio
import json
import logging
from datetime import UTC, datetime
from pathlib import Path

from telethon import events

import shaitan.ingest as ingest_module
from shaitan.db import SCHEMA_VERSION, add_chat, load_allowlist, migrate, open_db
from shaitan.ingest import RECORD_FIELDS, register_ingest
from shaitan.lead.items import AuditOnly

ALLOWED_CHAT = -1001234567890
FOREIGN_CHAT = -1009999999999
# A few seconds after the default make_event date, so every test message is fresh.
NOW = datetime(2026, 11, 23, 10, 0, 5, tzinfo=UTC)


def _register(client, allowlist, queue):
    return register_ingest(
        client, allowlist, queue=queue, max_age_s=600, now=lambda: NOW, trace=True
    )


class RecordingClient:
    """Stands in for TelegramClient: stores the registered callback and builder."""

    def __init__(self):
        self.callback = None
        self.builder = None

    def add_event_handler(self, callback, event=None):
        self.callback = callback
        self.builder = event


async def test_allowlisted_messages_become_json_lines(
    tmp_path, capsys, caplog, make_event
):
    conn = await open_db(tmp_path / "var" / "shaitan.db")
    try:
        # Migration contract: current schema version, exact columns, idempotent re-run.
        async with conn.execute("PRAGMA user_version") as cur:
            assert (await cur.fetchone())[0] == SCHEMA_VERSION
        async with conn.execute("PRAGMA table_info(chats)") as cur:
            columns = [row[1] for row in await cur.fetchall()]
        assert columns == ["id", "title", "username", "added_at", "silence_threshold_s"]
        assert await migrate(conn) == SCHEMA_VERSION
        async with conn.execute("PRAGMA user_version") as cur:
            assert (await cur.fetchone())[0] == SCHEMA_VERSION

        await add_chat(conn, ALLOWED_CHAT, "Test Chat", "testchat")
        allowlist = await load_allowlist(conn)
    finally:
        await conn.close()

    client = RecordingClient()
    _register(client, allowlist, asyncio.Queue())
    assert isinstance(client.builder, events.NewMessage)

    texts = {
        1: "plain message",
        2: "Нужен сайт для бизнеса, кто делает?",
        3: 'quote " and\nnewline',
    }
    caplog.set_level(logging.INFO, logger="shaitan.ingest")
    for message_id, text in texts.items():
        await client.callback(make_event(ALLOWED_CHAT, message_id, text))
    await client.callback(make_event(FOREIGN_CHAT, 99, "should be ignored"))

    captured = capsys.readouterr()
    lines = captured.out.splitlines()
    assert len(lines) == 3
    records = [json.loads(line) for line in lines]

    for record in records:
        assert tuple(record) == RECORD_FIELDS
    assert [r["message_id"] for r in records] == [1, 2, 3]
    assert [r["text"] for r in records] == list(texts.values())
    assert all(r["ts"] == "2026-11-23T10:00:00.123Z" for r in records)
    assert records[0]["chat_id"] == ALLOWED_CHAT
    assert records[0]["chat_title"] == "Test Chat"
    assert records[0]["sender_id"] == 111
    assert records[0]["sender_username"] == "ann"
    assert records[0]["sender_display_name"] == "Ann Lee"
    # ensure_ascii is off: Cyrillic is emitted unescaped.
    assert "Нужен сайт" in lines[1]
    assert "99" not in captured.out

    info = [r for r in caplog.records if r.name == "shaitan.ingest"]
    assert len(info) == 3
    for record, message_id in zip(info, texts, strict=True):
        message = record.getMessage()
        assert str(ALLOWED_CHAT) in message
        assert f"message_id={message_id}" in message
    for text in texts.values():
        assert text not in caplog.text


async def test_foreign_chat_and_null_sender_edges(tmp_path, capsys, make_event):
    conn = await open_db(tmp_path / "shaitan.db")
    try:
        await add_chat(conn, ALLOWED_CHAT, "Test Chat")
        allowlist = await load_allowlist(conn)
    finally:
        await conn.close()

    queue: asyncio.Queue = asyncio.Queue()
    client = RecordingClient()
    _register(client, allowlist, queue)

    await client.callback(make_event(FOREIGN_CHAT, 1, "nope"))
    assert capsys.readouterr().out == ""
    assert queue.empty()

    # Anonymous-admin / channel post: no sender id, so hygiene drops it with an audit item
    # and nothing is traced on stdout.
    event = make_event(ALLOWED_CHAT, 2, "channel post", sender_id=None, username=None)
    event.message.sender = None
    await client.callback(event)
    assert capsys.readouterr().out == ""
    item = queue.get_nowait()
    assert isinstance(item, AuditOnly)
    assert item.event_type == "hygiene_filtered"
    assert json.loads(item.details) == {"reason": "no_sender"}
    assert queue.empty()


def test_handler_body_has_no_await():
    source = Path(ingest_module.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    handlers = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "on_new_message"
    ]
    assert len(handlers) == 1
    forbidden = (ast.Await, ast.AsyncFor, ast.AsyncWith)
    assert not [n for n in ast.walk(handlers[0]) if isinstance(n, forbidden)]
