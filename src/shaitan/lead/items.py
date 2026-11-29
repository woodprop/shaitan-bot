"""Items that cross the in-process queue from the NewMessage handler to the lead worker.

Plain frozen data, no I/O imports. The handler builds them from cached event data only
(D-31, D-48); the worker is the only consumer.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from shaitan.lead import clock

AuditEvent = Literal[
    "hygiene_filtered",
    "dedup_suppressed",
    "vetoed",
    "skipped_regex",
    "edit_seen",
    "delete_seen",
]


@dataclass(frozen=True, slots=True)
class IngestedMessage:
    """One allowlisted message ready for rule evaluation.

    ``chat_title`` is already non-empty (the ``leads`` column is NOT NULL).
    ``sender_cached`` is true only when the sender entity was already on the message; it
    is the D-61 flag that lets the uncached-sender gap be counted from the journal.
    ``spooled`` is true when the handler wrote the item to the crash spool before enqueuing
    it, so the worker must release that spool slot; ``recovered`` is true for an item rebuilt
    from the spool at start, which the worker age-checks again (INGEST-06). Neither flag is
    ever serialized.
    """

    chat_id: int
    chat_title: str
    message_id: int
    sender_id: int
    sender_username: str | None
    sender_display_name: str
    text: str
    message_ts: datetime
    sender_cached: bool
    spooled: bool = False
    recovered: bool = False


# Keys of a spool record, in the order they are written. ``spooled`` and ``recovered`` are
# runtime flags and are never serialized.
RECORD_FIELDS = (
    "chat_id",
    "chat_title",
    "message_id",
    "sender_id",
    "sender_username",
    "sender_display_name",
    "text",
    "message_ts",
    "sender_cached",
)


def to_record(item: IngestedMessage) -> dict[str, Any]:
    """Return the plain, JSON-ready form of ``item`` that the crash spool stores."""
    return {
        "chat_id": item.chat_id,
        "chat_title": item.chat_title,
        "message_id": item.message_id,
        "sender_id": item.sender_id,
        "sender_username": item.sender_username,
        "sender_display_name": item.sender_display_name,
        "text": item.text,
        "message_ts": clock.format_ts(item.message_ts),
        "sender_cached": item.sender_cached,
    }


def _expect(record: Mapping[str, Any], key: str, kind: type, *, nullable: bool = False) -> Any:
    """Return ``record[key]`` after a strict type check; errors name the key, never the value."""
    if key not in record:
        raise ValueError(f"spool record is missing {key}")
    value = record[key]
    if value is None and nullable:
        return None
    # bool is a subclass of int: a boolean must never pass for a numeric id.
    if not isinstance(value, kind) or (kind is int and isinstance(value, bool)):
        raise ValueError(f"spool record field {key} has the wrong type")
    return value


def from_record(record: Mapping[str, Any]) -> IngestedMessage:
    """Rebuild an item from :func:`to_record` output, marked spooled and recovered.

    Raises :class:`ValueError` on anything that is not a complete, correctly typed record.
    The error text carries field names only, so it is safe to log.
    """
    if not isinstance(record, Mapping):
        # One error type for every malformed record keeps the spool's skip path simple.
        raise ValueError("spool record is not a mapping")  # noqa: TRY004
    stamp = _expect(record, "message_ts", str)
    try:
        message_ts = datetime.fromisoformat(stamp)
    except ValueError:
        raise ValueError("spool record field message_ts is not a date") from None
    if message_ts.tzinfo is None:
        raise ValueError("spool record field message_ts has no timezone")
    return IngestedMessage(
        chat_id=_expect(record, "chat_id", int),
        chat_title=_expect(record, "chat_title", str),
        message_id=_expect(record, "message_id", int),
        sender_id=_expect(record, "sender_id", int),
        sender_username=_expect(record, "sender_username", str, nullable=True),
        sender_display_name=_expect(record, "sender_display_name", str),
        text=_expect(record, "text", str),
        message_ts=message_ts,
        sender_cached=_expect(record, "sender_cached", bool),
        spooled=True,
        recovered=True,
    )


@dataclass(frozen=True, slots=True)
class AuditOnly:
    """A ``match_audit`` row the handler wants written without any rule evaluation.

    ``details`` must come from a :mod:`shaitan.lead.audit` builder.
    """

    event_type: AuditEvent
    chat_id: int | None
    message_id: int | None
    sender_id: int | None
    details: str


# Sentinel that tells the worker to return. Compared by identity only.
WORKER_STOP = object()
