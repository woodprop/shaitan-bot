"""Items that cross the in-process queue from the NewMessage handler to the lead worker.

Plain frozen data, no I/O imports. The handler builds them from cached event data only
(D-31, D-48); the worker is the only consumer.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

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


def to_record(item: IngestedMessage) -> dict[str, Any]:
    raise NotImplementedError


def from_record(record: Mapping[str, Any]) -> IngestedMessage:
    raise ValueError("skeleton")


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
