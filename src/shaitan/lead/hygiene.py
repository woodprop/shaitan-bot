"""Pure hygiene filter: the first gate of the ingest-to-lead pipeline (D-33, D-52, INGEST-03).

``accept`` decides from attributes Telethon already put on the event, in a fixed order, and
returns the first matching :class:`Reason` or ``None`` for a clean message. The module is
pure (D-41): no ``await``, no I/O import, no clock call of its own. ``now`` and
``max_age_s`` are parameters and ``max_age_s`` has no default; the caller passes
``settings.ingest_max_message_age_s``.

Bot detection is cache-only (D-61): a sender that is not already attached to the message is
never fetched, so a bot message from an uncached sender passes. That residual is the
accepted, measured risk R-03-01, observed through the ``sender_cached`` flag on queued items.

The age rule lives in :func:`is_too_old` and :func:`age_seconds`, which take a plain date so
the crash-spool recovery path can apply the very same rule (INGEST-06).
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any


class Reason(StrEnum):
    """Why a message is not a lead candidate; definition order is evaluation order."""

    own = "own"
    bot = "bot"
    service = "service"
    no_sender = "no_sender"
    empty_or_media_only = "empty_or_media_only"
    forwarded = "forwarded"
    too_old = "too_old"


def is_too_old(message_date: datetime, now: datetime, max_age_s: int) -> bool:
    """Strict greater-than on the age in seconds; a future-dated message is not old (D-56)."""
    return (now - message_date).total_seconds() > max_age_s


def age_seconds(message_date: datetime, now: datetime) -> int:
    """Whole-second age of a message date; negative for a future-dated message."""
    return int((now - message_date).total_seconds())


def message_age_s(event: Any, now: datetime) -> int:
    """Whole-second age of the event's message, for the audit trail."""
    return age_seconds(event.message.date, now)


def accept(event: Any, now: datetime, max_age_s: int) -> Reason | None:
    """Return the first matching rejection reason, or ``None`` for a clean message."""
    message = event.message
    if message.out:
        return Reason.own
    sender = message.sender  # cached entity only; get_sender() would hit the network
    if sender is not None and getattr(sender, "bot", False):
        return Reason.bot
    # Telethon never delivers MessageService to NewMessage, but a service message that
    # does arrive is recognised by its action (D-52, research P12).
    if message.action is not None:
        return Reason.service
    if event.sender_id is None:
        return Reason.no_sender
    if not message.message:
        return Reason.empty_or_media_only
    if message.fwd_from is not None:
        return Reason.forwarded
    if is_too_old(message.date, now, max_age_s):
        return Reason.too_old
    return None
