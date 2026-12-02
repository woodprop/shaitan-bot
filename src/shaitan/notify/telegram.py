"""The Bot API adapter: the only module that imports aiogram and the only one allowed to send.

``BotSender`` implements the ``Sender`` protocol on an aiogram ``Bot`` (D-64). ``classify`` turns
every failure into exactly one typed error from ``shaitan.notify.errors``; the typed errors carry a
fixed reason vocabulary only, never aiogram's description text and never the token (D-87, T-04-06).

The Telethon userbot stays read-only. This module is a different identity (the BotFather bot) and
is the single site the policy test allows to name ``send_message`` (D-101); it never imports
telethon. The module logs nothing and never formats the token.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from typing import TYPE_CHECKING

from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramEntityTooLarge,
    TelegramForbiddenError,
    TelegramMigrateToChat,
    TelegramNetworkError,
    TelegramNotFound,
    TelegramRetryAfter,
    TelegramServerError,
    TelegramUnauthorizedError,
)
from aiogram.types import LinkPreviewOptions

from shaitan.notify.errors import (
    DestinationError,
    NotifyError,
    PermanentSendError,
    RetryAfter,
    Sender,
    TransientSendError,
)

if TYPE_CHECKING:
    from shaitan.config import Settings

__all__ = [
    "DESTINATION_400_FRAGMENTS",
    "BotSender",
    "DestinationError",
    "NotifyError",
    "PermanentSendError",
    "RetryAfter",
    "Sender",
    "TransientSendError",
    "classify",
    "make_bot",
    "make_sender",
]

DEFAULT_TIMEOUT_S = 10.0

# Lowercase substrings of a 400 description that mean the destination, not the message, is the
# problem (D-90). A misconfigured chat must never mark leads failed. ASSUMED strings (RESEARCH A2,
# A3): confirm with the manual "bogus chat id" check in 04-VALIDATION.md and extend freely; the
# classifier structure does not change when this list grows.
DESTINATION_400_FRAGMENTS: tuple[str, ...] = (
    "chat not found",
    "peer_id_invalid",
    "chat_write_forbidden",
    "bot is not a member",
    "not enough rights",
    "have no rights to send",
    "need administrator rights",
    "group chat was upgraded",
    "bot was kicked",
    "bot was blocked",
    "user is deactivated",
)


def classify(exc: BaseException) -> NotifyError:
    """Map one exception to exactly one typed error, most specific class first (D-90, D-92).

    Unknown classes are transient and ambiguous: a lead must never be dropped on a failure nobody
    anticipated (D-72). Only fixed reason strings are copied, never ``exc.message``.
    """
    if isinstance(exc, TelegramRetryAfter):
        return RetryAfter(float(exc.retry_after))
    if isinstance(exc, TelegramMigrateToChat):
        return DestinationError("migrated", migrate_to=exc.migrate_to_chat_id)
    if isinstance(exc, TelegramUnauthorizedError):
        return DestinationError("unauthorized")
    if isinstance(exc, TelegramForbiddenError):
        return DestinationError("forbidden")
    if isinstance(exc, TelegramNotFound):
        return DestinationError("not_found")
    if isinstance(exc, TelegramBadRequest):
        description = exc.message.lower()
        if any(fragment in description for fragment in DESTINATION_400_FRAGMENTS):
            return DestinationError("destination")
        return PermanentSendError("bad_request")
    # TelegramEntityTooLarge subclasses TelegramNetworkError, so it must be tested first.
    if isinstance(exc, TelegramEntityTooLarge):
        return PermanentSendError("entity_too_large")
    if isinstance(exc, TelegramNetworkError):
        return TransientSendError("network", ambiguous=True)
    if isinstance(exc, TelegramServerError):
        return TransientSendError("server", ambiguous=True)
    if isinstance(exc, TelegramAPIError):
        return TransientSendError("api", ambiguous=True)
    return TransientSendError("unknown", ambiguous=True)


async def _classified[T](call: Callable[[], Awaitable[T]]) -> T:
    """Await ``call`` and re-raise any failure as its typed error with no chained cause.

    The raise sits outside the ``except`` block so the original exception is neither the
    ``__cause__`` nor the ``__context__``: aiogram's text cannot ride along in a traceback.
    ``asyncio.CancelledError`` is a ``BaseException`` and propagates untouched.
    """
    error: NotifyError
    try:
        return await call()
    except Exception as exc:  # noqa: BLE001 - every failure becomes exactly one typed error
        error = classify(exc)
    raise error from None


class BotSender:
    """``Sender`` on an aiogram ``Bot``; ``bot`` is public so Phase 6 can share it (D-64)."""

    def __init__(self, bot: Bot) -> None:
        self.bot = bot

    async def send_text(
        self,
        chat_id: int,
        text: str,
        *,
        parse_html: bool = True,
        disable_preview: bool = True,
    ) -> int:
        """Send ``text`` and return the Bot API ``message_id`` (D-67, D-72)."""
        message = await _classified(
            lambda: self.bot.send_message(
                chat_id=chat_id,
                text=text,
                parse_mode="HTML" if parse_html else None,
                link_preview_options=(
                    LinkPreviewOptions(is_disabled=True) if disable_preview else None
                ),
            )
        )
        return message.message_id

    async def probe(self, chat_ids: Sequence[int]) -> None:
        """Read-only check: one ``getMe`` for the token, one ``getChat`` per destination (D-100)."""
        await _classified(self.bot.get_me)
        for chat_id in chat_ids:
            await _classified(lambda chat_id=chat_id: self.bot.get_chat(chat_id))

    async def aclose(self) -> None:
        """Close the HTTP session."""
        await self.bot.session.close()


def make_bot(token: str, *, timeout_s: float = DEFAULT_TIMEOUT_S) -> Bot:
    """Build a ``Bot`` against the default api.telegram.org server; no network I/O here (T-04-08)."""
    return Bot(token=token, session=AiohttpSession(timeout=timeout_s))


def make_sender(settings: Settings) -> BotSender:
    """Build the sender from ``settings.admin_bot_token`` (D-63, D-64)."""
    return BotSender(make_bot(settings.admin_bot_token.get_secret_value()))
