"""Message ingest: the NewMessage, edit and delete handlers of the userbot.

stdout is the JSON-lines data channel (D-07, D-14); it carries one record per accepted
message only when ``trace`` is on (the service passes it from LOG_LEVEL=DEBUG). Logging goes
to stderr and never carries message text (D-09, D-44).

The handlers are ``async def`` only because Telethon awaits its callbacks; their bodies have
no ``await`` (D-31, D-48). Telethon runs with ``sequential_updates=True``, so handlers execute
inline in the dispatch loop and any ``await`` would stall every chat. They read attributes
Telethon already cached, do one local fsync (the crash spool) and call ``put_nowait``; they
make no SQLite and no network call and perform no Telegram write (ToS 1.4).

Queue handoff: with a ``queue``, ``on_new_message`` runs the pure hygiene filter. A reject
becomes one :class:`~shaitan.lead.items.AuditOnly` item, an accept becomes one
:class:`~shaitan.lead.items.IngestedMessage`, appended to the crash spool first. The single
worker task (``shaitan.lead.worker.run_worker``) is the only consumer and the only SQLite
writer.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import replace
from datetime import datetime
from typing import Any, TextIO

from telethon import events, utils

from shaitan.db import Chat
from shaitan.lead import audit, clock, hygiene
from shaitan.lead.clock import format_ts
from shaitan.lead.hygiene import Reason
from shaitan.lead.items import AuditOnly, IngestedMessage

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
    queue: asyncio.Queue | None = None,
    max_age_s: int | None = None,
    now: Callable[[], datetime] | None = None,
    spool: Any = None,
    trace: bool = False,
    out: TextIO | None = None,
) -> Callable[[Any], Awaitable[None]]:
    """Return the NewMessage callback bound to ``allowlist``.

    The mapping is consulted on every event and never copied, so a later reload that
    mutates it takes effect without re-registering the handler.

    With a ``queue`` the handler is the hygiene gate (D-33): a rejected message becomes one
    ``hygiene_filtered`` :class:`AuditOnly` item, an accepted one is appended to ``spool``
    (when given) and queued as an :class:`IngestedMessage`. ``max_age_s`` is then required.
    The Phase 1 stdout line is written only when ``trace`` is true and only for accepted
    messages. Without a ``queue`` the Phase 1 behavior is kept (emit every allowlisted
    message) until the composition root is rewired.
    """
    if queue is not None and max_age_s is None:
        raise ValueError("max_age_s is required when a queue is given")
    clock_now = now if now is not None else clock.now_utc

    async def on_new_message(event):
        chat = allowlist.get(event.chat_id)
        if chat is None:
            return
        if queue is None:
            record = build_record(event, chat.title)
            emit(record, out)
            logger.info(
                "message ingested chat_id=%s message_id=%s text_len=%d",
                record["chat_id"],
                record["message_id"],
                len(record["text"]),
            )
            return
        current = clock_now()
        reason = hygiene.accept(event, current, max_age_s)
        if reason is not None:
            age_s = hygiene.message_age_s(event, current) if reason is Reason.too_old else None
            queue.put_nowait(
                AuditOnly(
                    "hygiene_filtered",
                    event.chat_id,
                    event.message.id,
                    event.sender_id,
                    audit.hygiene_filtered(reason, age_s),
                )
            )
            logger.debug(
                "message filtered chat_id=%s message_id=%s reason=%s",
                event.chat_id,
                event.message.id,
                reason.value,
            )
            return
        item = build_item(event, chat.title)
        if trace:
            emit(build_record(event, chat.title), out)
        if spool is not None:
            try:
                spool.append(item)
            except Exception as exc:  # noqa: BLE001 - the handler must never raise or drop
                # Residual R-03-02: this item is protected by the in-memory queue only.
                # Ids and the exception type only: no message text and no traceback.
                logger.error(
                    "spool append failed chat_id=%s message_id=%s exc_type=%s",
                    item.chat_id,
                    item.message_id,
                    type(exc).__name__,
                )
            else:
                item = replace(item, spooled=True)
        queue.put_nowait(item)
        logger.info(
            "message ingested chat_id=%s message_id=%s text_len=%d sender_cached=%d",
            item.chat_id,
            item.message_id,
            len(item.text),
            int(item.sender_cached),
        )

    return on_new_message


def register_ingest(
    client: Any,
    allowlist: Mapping[int, Chat],
    *,
    queue: asyncio.Queue | None = None,
    max_age_s: int | None = None,
    now: Callable[[], datetime] | None = None,
    spool: Any = None,
    trace: bool = False,
    out: TextIO | None = None,
) -> Callable[[Any], Awaitable[None]]:
    """Attach the ingest handler to ``client`` and return it.

    No ``chats=`` filter is passed: the allowlist check lives in the handler so the
    allowlist can be reloaded later. No ``incoming``/``outgoing`` filter either: the
    hygiene filter classifies own and bot traffic and leaves an audit row for it.
    """
    handler = make_handler(
        allowlist,
        queue=queue,
        max_age_s=max_age_s,
        now=now,
        spool=spool,
        trace=trace,
        out=out,
    )
    client.add_event_handler(handler, events.NewMessage())
    return handler


def make_edit_handler(
    allowlist: Mapping[int, Chat], *, queue: asyncio.Queue
) -> Callable[[Any], Awaitable[None]]:
    """Return the MessageEdited callback: one ``edit_seen`` audit item, never a lead (D-34).

    Only the new text length is recorded; the handler never reads the leads table and never
    queues an :class:`IngestedMessage`, so an edit cannot create, change or remove a lead.
    """

    async def on_edit(event):
        if allowlist.get(event.chat_id) is None:
            return
        message = event.message
        queue.put_nowait(
            AuditOnly(
                "edit_seen",
                event.chat_id,
                message.id,
                event.sender_id,
                audit.edit_seen(len(message.message or "")),
            )
        )
        logger.debug("message edit seen chat_id=%s message_id=%s", event.chat_id, message.id)

    return on_edit


def make_delete_handler(
    allowlist: Mapping[int, Chat], *, queue: asyncio.Queue
) -> Callable[[Any], Awaitable[None]]:
    """Return the MessageDeleted callback: one ``delete_seen`` audit item for the batch.

    A delete event may carry no chat id (research P13). It is recorded with a NULL chat id
    because the chat cannot be ruled out; a known chat that is not allowlisted is ignored.
    A deletion never removes a lead (D-34).
    """

    async def on_delete(event):
        chat_id = event.chat_id
        if chat_id is not None and allowlist.get(chat_id) is None:
            return
        deleted_ids = list(event.deleted_ids)
        queue.put_nowait(AuditOnly("delete_seen", chat_id, None, None, audit.delete_seen(deleted_ids)))
        logger.debug("message delete seen chat_id=%s count=%d", chat_id, len(deleted_ids))

    return on_delete


def register_edit_delete(
    client: Any, allowlist: Mapping[int, Chat], *, queue: asyncio.Queue
) -> tuple[Callable[[Any], Awaitable[None]], Callable[[Any], Awaitable[None]]]:
    """Attach the edit and delete handlers to ``client`` and return ``(edit, delete)``.

    Both builders are bare: the allowlist check lives in the handlers so it can be reloaded.
    The ``allowlist`` parameter extends the D-42 shape so unmonitored chats are ignored.
    """
    edit = make_edit_handler(allowlist, queue=queue)
    delete = make_delete_handler(allowlist, queue=queue)
    client.add_event_handler(edit, events.MessageEdited())
    client.add_event_handler(delete, events.MessageDeleted())
    return edit, delete
