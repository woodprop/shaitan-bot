"""Shared test fixtures."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from telethon.tl import types


@pytest.fixture
def make_event():
    """Factory for objects shaped like a Telethon ``NewMessage`` event.

    Only the Telegram network boundary is faked: ``message.sender`` is a real
    ``telethon.tl.types.User``.
    """

    def _make_event(
        chat_id: int,
        message_id: int,
        text: str,
        *,
        sender_id: int | None = 111,
        first_name: str | None = "Ann",
        last_name: str | None = "Lee",
        username: str | None = "ann",
        date: datetime | None = None,
    ) -> SimpleNamespace:
        if date is None:
            date = datetime(2026, 11, 23, 10, 0, 0, 123456, tzinfo=UTC)
        sender = types.User(
            id=sender_id if sender_id is not None else 0,
            first_name=first_name,
            last_name=last_name,
            username=username,
        )
        message = SimpleNamespace(id=message_id, date=date, message=text, sender=sender)
        return SimpleNamespace(chat_id=chat_id, sender_id=sender_id, message=message)

    return _make_event
