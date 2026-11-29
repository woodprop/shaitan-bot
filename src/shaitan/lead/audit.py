"""Typed builders for ``match_audit.details`` JSON (D-50, D-51).

Every ``details`` value passed to :func:`shaitan.lead.store.insert_audit` comes from one of
these functions, so no call site spells a JSON shape and none can carry message text: the
parameters are ids, lengths and reasons only. Output is compact JSON (no spaces after
separators) with keys in the documented order.

Pure formatting: no logging, no I/O.
"""

from __future__ import annotations

import json
from typing import Literal

# Mirrors the match_audit.event_type CHECK list in migration v3 (shaitan.db).
EVENT_TYPES = (
    "hygiene_filtered",
    "dedup_suppressed",
    "vetoed",
    "skipped_regex",
    "edit_seen",
    "delete_seen",
)


def _dump(value: dict[str, object]) -> str:
    return json.dumps(value, separators=(",", ":"))


def hygiene_filtered(reason: str, age_s: int | None = None) -> str:
    """Details for a message dropped by hygiene: ``{"reason": ..., "age_s": ...}``.

    ``age_s`` is emitted whenever it is given; the worker passes it for ``too_old``.
    """
    value: dict[str, object] = {"reason": str(reason)}
    if age_s is not None:
        value["age_s"] = age_s
    return _dump(value)


def dedup_suppressed_details() -> str:
    """Details for a suppressed repeat: the empty object.

    A claim collision and a replay share this shape; the colliding lead is recorded in the
    ``lead_id`` column, not here.
    """
    return _dump({})


def vetoed(stopword_id: int, scope: Literal["global", "niche"]) -> str:
    """Details for a match vetoed by a stop-word: ``{"stopword_id": ..., "scope": ...}``."""
    if scope not in ("global", "niche"):
        raise ValueError(f"scope must be 'global' or 'niche', got {scope!r}")
    return _dump({"stopword_id": stopword_id, "scope": scope})


def skipped_regex(rule_id: int) -> str:
    """Details for a regex rule skipped at evaluation: ``{"rule_id": ...}``."""
    return _dump({"rule_id": rule_id})


def edit_seen(new_len: int) -> str:
    """Details for an observed message edit: ``{"new_len": ...}`` only (D-50).

    The old length is not available from ``MessageEdited`` and is deliberately absent.
    """
    if new_len < 0:
        raise ValueError(f"new_len must not be negative, got {new_len}")
    return _dump({"new_len": new_len})


def delete_seen(message_ids: list[int]) -> str:
    """Details for an observed deletion: ``{"message_ids": [...]}`` in the given order."""
    for message_id in message_ids:
        if not isinstance(message_id, int) or isinstance(message_id, bool):
            raise TypeError(f"message_ids must contain ints, got {message_id!r}")
    return _dump({"message_ids": list(message_ids)})
