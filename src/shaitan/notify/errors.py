"""Typed send errors and the ``Sender`` protocol (D-64).

Pure: only ``typing`` and ``collections.abc`` are imported. The Bot API adapter (a later plan)
maps the Bot API client's exceptions onto these classes, and every other notify module is tested against a
fake ``Sender``. Each exception's ``str()`` is its ``reason`` only, never any message text, so
logging an exception can never leak lead content (D-87).
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol


class NotifyError(Exception):
    """Base class for every error a ``Sender`` raises."""


class RetryAfter(NotifyError):
    """Telegram asked the sender to wait ``retry_after_s`` seconds (HTTP 429)."""

    def __init__(self, retry_after_s: float) -> None:
        super().__init__(f"retry after {retry_after_s}s")
        self.retry_after_s = float(retry_after_s)


class TransientSendError(NotifyError):
    """A network, timeout or server error; the send may be retried.

    ``ambiguous`` is true when the request may have reached Telegram, so a retry can
    produce a duplicate card (D-73, D-92).
    """

    def __init__(self, reason: str, ambiguous: bool = False) -> None:
        super().__init__(reason)
        self.reason = reason
        self.ambiguous = ambiguous


class PermanentSendError(NotifyError):
    """Telegram refused the message itself (a parse error, message too long)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class DestinationError(NotifyError):
    """The destination or the token is unusable (401, 403, chat not found).

    ``migrate_to`` carries the new chat id when a group was upgraded to a supergroup, else
    ``None``.
    """

    def __init__(self, reason: str, migrate_to: int | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.migrate_to = migrate_to


class Sender(Protocol):
    """The only object that crosses the network boundary to Telegram."""

    async def send_text(
        self,
        chat_id: int,
        text: str,
        *,
        parse_html: bool = True,
        disable_preview: bool = True,
    ) -> int:
        """Send ``text`` to ``chat_id`` and return the Bot API message id.

        ``parse_html`` is false for the plain-text resend of D-72.
        """
        ...

    async def probe(self, chat_ids: Sequence[int]) -> None:
        """Read-only reachability check of the token and each destination (D-100)."""
        ...

    async def aclose(self) -> None:
        """Release the underlying session."""
        ...
