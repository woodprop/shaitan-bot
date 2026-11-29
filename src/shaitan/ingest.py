"""Message ingest: allowlisted NewMessage events become one JSON line each on stdout.

stdout is the JSON-lines data channel (D-07, D-14); logging goes to stderr and never
carries message text (D-09).

The handler is ``async def`` only because Telethon awaits its callbacks; its body has no
``await`` (D-31, D-48). Telethon runs with ``sequential_updates=True``, so handlers execute
inline in the dispatch loop and any ``await`` would stall every chat.

Queue handoff: when a ``queue`` is supplied, the handler also builds an
:class:`~shaitan.lead.items.IngestedMessage` from cached event data only and calls
``queue.put_nowait``. The single worker task (``shaitan.lead.worker.run_worker``) is the
only consumer and the only SQLite writer; the handler makes no database or network call.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, TextIO

from telethon import events, utils

from shaitan.db import Chat
from shaitan.lead.clock import format_ts
from shaitan.lead.items import IngestedMessage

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


def build_item(event: Any, chat_title: str | None) -> IngestedMessage:
    """Build the queue item from cached event data only (no network access).

    ``chat_title`` falls back to ``str(chat_id)`` because the ``leads`` column is NOT NULL.
    ``sender_cached`` is true only when the sender entity was already on the message (D-61).
    The caller guarantees ``event.sender_id`` is not None.
    """
    message = event.message
    sender = message.sender
    return IngestedMessage(
        chat_id=event.chat_id,
        chat_title=chat_title or str(event.chat_id),
        message_id=message.id,
        sender_id=event.sender_id,
        sender_username=(getattr(sender, "username", None) or None),
        sender_display_name=utils.get_display_name(sender),
        text=message.message or "",
        message_ts=message.date,
        sender_cached=sender is not None,
    )


def make_handler(
    allowlist: Mapping[int, Chat],
    *,
    out: TextIO | None = None,
    queue: asyncio.Queue | None = None,
) -> Callable[[Any], Awaitable[None]]:
    """Return the NewMessage callback bound to ``allowlist``.

    The mapping is consulted on every event and never copied, so a later reload that
    mutates it takes effect without re-registering the handler. With a ``queue``, each
    allowlisted message that has a sender id is also handed to the lead worker.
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
        if queue is not None and event.sender_id is not None:
            queue.put_nowait(build_item(event, chat.title))

    return on_new_message


def register_ingest(
    client: Any,
    allowlist: Mapping[int, Chat],
    *,
    out: TextIO | None = None,
    queue: asyncio.Queue | None = None,
) -> Callable[[Any], Awaitable[None]]:
    """Attach the ingest handler to ``client`` and return it.

    No ``chats=`` filter is passed: the allowlist check lives in the handler so the
    allowlist can be reloaded later. No ``incoming``/``outgoing`` filter either; hygiene
    filtering is a later phase.
    """
    handler = make_handler(allowlist, out=out, queue=queue)
    client.add_event_handler(handler, events.NewMessage())
    return handler
