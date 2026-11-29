"""RED skeleton: signatures only, behavior arrives in the GREEN commit."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum


class Reason(StrEnum):
    own = "own"
    bot = "bot"
    service = "service"
    no_sender = "no_sender"
    empty_or_media_only = "empty_or_media_only"
    forwarded = "forwarded"
    too_old = "too_old"


def is_too_old(message_date: datetime, now: datetime, max_age_s: int) -> bool:
    return False


def age_seconds(message_date: datetime, now: datetime) -> int:
    return 0


def message_age_s(event, now: datetime) -> int:
    return 0


def accept(event, now: datetime, max_age_s: int) -> Reason | None:
    return None
