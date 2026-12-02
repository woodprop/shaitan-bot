"""Paced sender wrapper and the bounded-retry helper for alerts and digests (D-72, D-83, D-95).

This is an I/O module: it sleeps, reads the monotonic clock and draws random jitter, but it
holds no network code of its own. :class:`PacedSender` wraps any ``Sender`` and shares one
:class:`~shaitan.notify.pacing.TokenBucket` per destination chat across every kind of message
sent through it, so cards, summaries, alerts and digests together stay inside the Bot API's
group limit. One instance is shared by the notifier, the silence monitor, the digest and the
startup and watchdog notices.

:func:`send_bounded` is the retry policy for alerts and digests only. Cards are not sent through
it: the notifier owns their unlimited retry (plan 04-07). Logging carries ids and the error
class name only, never message text, titles or names (D-87).
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections.abc import Awaitable, Callable, Sequence

from shaitan.notify.errors import (
    DestinationError,
    PermanentSendError,
    RetryAfter,
    Sender,
)
from shaitan.notify.pacing import TokenBucket, backoff_delay, retry_after_wait

logger = logging.getLogger("shaitan.notify.paced")

_BACKOFF_BASE_S = 2.0


class PacedSender:
    """A ``Sender`` that spaces sends through one token bucket per destination chat (D-95)."""

    def __init__(
        self,
        inner: Sender,
        *,
        capacity: int,
        per_minute: float,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._inner = inner
        self._capacity = capacity
        self._per_minute = per_minute
        self._monotonic = monotonic
        self._sleep = sleep
        self._buckets: dict[int, TokenBucket] = {}

    async def send_text(
        self,
        chat_id: int,
        text: str,
        *,
        parse_html: bool = True,
        disable_preview: bool = True,
    ) -> int:
        """Wait for a bucket slot for ``chat_id`` if needed, then send through the inner sender."""
        bucket = self._buckets.get(chat_id)
        if bucket is None:
            bucket = TokenBucket(self._capacity, self._per_minute)
            self._buckets[chat_id] = bucket
        wait = bucket.reserve(self._monotonic())
        if wait > 0:
            await self._sleep(wait)
        return await self._inner.send_text(
            chat_id, text, parse_html=parse_html, disable_preview=disable_preview
        )

    async def probe(self, chat_ids: Sequence[int]) -> None:
        """Read-only reachability check; not paced."""
        await self._inner.probe(chat_ids)

    async def aclose(self) -> None:
        """Release the inner sender's session."""
        await self._inner.aclose()


async def send_bounded(
    sender: Sender,
    chat_id: int,
    text: str,
    *,
    kind: str,
    max_attempts: int,
    backoff_cap_s: float,
    plain_text: str | None = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    rand: Callable[[], float] = random.random,
) -> int | None:
    """Send an alert or digest with a hard bound on send calls (D-83, D-91).

    Returns the Bot API message id, or ``None`` when the message was dropped. Every send call
    counts toward ``max_attempts``. A ``RetryAfter`` waits the requested time plus jitter; a
    transient or untyped error waits an exponential full-jitter backoff; a permanent error
    triggers one plain-text resend when ``plain_text`` is given and a drop otherwise; a
    destination error drops at once. Cancellation always propagates.
    """
    parse_html = True
    body = text
    for attempt in range(1, max_attempts + 1):
        try:
            return await sender.send_text(chat_id, body, parse_html=parse_html)
        except DestinationError as exc:
            _log_dropped(kind, chat_id, exc, attempt)
            return None
        except PermanentSendError as exc:
            if plain_text is None or not parse_html or attempt >= max_attempts:
                _log_dropped(kind, chat_id, exc, attempt)
                return None
            _log_failed(kind, chat_id, exc, attempt, max_attempts)
            parse_html = False
            body = plain_text
        except RetryAfter as exc:
            if attempt >= max_attempts:
                _log_dropped(kind, chat_id, exc, attempt)
                return None
            _log_failed(kind, chat_id, exc, attempt, max_attempts)
            await sleep(retry_after_wait(exc.retry_after_s, rand()))
        except Exception as exc:  # noqa: BLE001 - an untyped error is treated as transient
            if attempt >= max_attempts:
                _log_dropped(kind, chat_id, exc, attempt)
                return None
            _log_failed(kind, chat_id, exc, attempt, max_attempts)
            await sleep(
                backoff_delay(
                    attempt, base_s=_BACKOFF_BASE_S, cap_s=backoff_cap_s, rand=rand()
                )
            )
    return None


def _log_failed(
    kind: str, chat_id: int, exc: BaseException, attempt: int, max_attempts: int
) -> None:
    logger.warning(
        "alert send failed kind=%s chat_id=%s error=%s attempt=%d/%d",
        kind,
        chat_id,
        type(exc).__name__,
        attempt,
        max_attempts,
    )


def _log_dropped(kind: str, chat_id: int, exc: BaseException, attempts: int) -> None:
    logger.error(
        "alert dropped kind=%s chat_id=%s error=%s attempts=%d",
        kind,
        chat_id,
        type(exc).__name__,
        attempts,
    )
