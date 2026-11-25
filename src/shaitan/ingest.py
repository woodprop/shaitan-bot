"""Message ingest: allowlisted NewMessage events become one JSON line each on stdout.

stdout is the JSON-lines data channel (D-07, D-14); logging goes to stderr and never
carries message text (D-09).

The handler is deliberately synchronous in body. Telethon runs with
``sequential_updates=True``, so handlers execute inline in the dispatch loop and any
``await`` would stall every chat.
"""

from __future__ import annotations

import json
import logging
import sys
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from typing import Any, TextIO

from telethon import events, utils

from shaitan.db import Chat

logger = logging.getLogger("shaitan.ingest")

RECORD_FIELDS: tuple[str, ...] = (
    "ts",
    "chat_id",
    "chat_title",
    "message_id",
    "sender_id",
    "sender_username",
    "sender_display_name",
    "text",
)


def format_ts(dt: datetime) -> str:
    """Render an aware datetime as UTC ISO-8601 with millisecond precision and a trailing Z."""
    return dt.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def build_record(event: Any, chat_title: str | None) -> dict[str, Any]:
    """Build the D-08 record from cached event data only (no network access).

    ``sender_id`` is None for anonymous-admin and channel posts; it is emitted as null.
    """
    message = event.message
    # Cached entity only: the awaitable get_sender() may hit the network.
    sender = message.sender
    return {
        "ts": format_ts(message.date),
        "chat_id": event.chat_id,
        "chat_title": chat_title,
        "message_id": message.id,
        "sender_id": event.sender_id,
        "sender_username": (getattr(sender, "username", None) or None),
        "sender_display_name": utils.get_display_name(sender),
        "text": message.message or "",
    }


def emit(record: Mapping[str, Any], out: TextIO | None = None) -> None:
    """Write one JSON line and flush so a piped consumer sees it immediately."""
    stream = out if out is not None else sys.stdout
    stream.write(json.dumps(record, ensure_ascii=False) + "\n")
    stream.flush()


def make_handler(
    allowlist: Mapping[int, Chat], *, out: TextIO | None = None
) -> Callable[[Any], Awaitable[None]]:
    """Return the NewMessage callback bound to ``allowlist``.

    The mapping is consulted on every event and never copied, so a later reload that
    mutates it takes effect without re-registering the handler.
    """

    async def on_new_message(event):
        chat = allowlist.get(event.chat_id)
        if chat is None:
            return
        record = build_record(event, chat.title)
        emit(record, out)
        logger.info(
            "message ingested chat_id=%s message_id=%s text_len=%d",
            record["chat_id"],
            record["message_id"],
            len(record["text"]),
        )

    return on_new_message


def register_ingest(
    client: Any, allowlist: Mapping[int, Chat], *, out: TextIO | None = None
) -> Callable[[Any], Awaitable[None]]:
    """Attach the ingest handler to ``client`` and return it.

    No ``chats=`` filter is passed: the allowlist check lives in the handler so the
    allowlist can be reloaded later. No ``incoming``/``outgoing`` filter either; hygiene
    filtering is a later phase.
    """
    handler = make_handler(allowlist, out=out)
    client.add_event_handler(handler, events.NewMessage())
    return handler
