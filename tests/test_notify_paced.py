"""PacedSender and the bounded-retry helper for alerts and digests (D-72, D-83, D-91, D-95).

A recording sleep (``FakeClock.sleep``) stands in for ``asyncio.sleep``, so no test waits in
real time.
"""

from __future__ import annotations

import asyncio
import logging

import pytest
from notify_support import FakeClock, FakeSender

from shaitan.notify.errors import (
    DestinationError,
    PermanentSendError,
    RetryAfter,
    TransientSendError,
)
from shaitan.notify.paced import PacedSender, send_bounded

CHAT = -1001
OTHER_CHAT = -1002
SECRET = "SECRET-LEAD-TEXT-DO-NOT-LOG"
PLAIN_SECRET = "PLAIN-SECRET-TEXT-DO-NOT-LOG"


def paced(inner: FakeSender, clock: FakeClock) -> PacedSender:
    return PacedSender(
        inner,
        capacity=5,
        per_minute=20,
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )


async def bounded(
    sender: FakeSender,
    clock: FakeClock,
    *,
    max_attempts: int = 3,
    plain_text: str | None = None,
    rand: float = 1.0,
) -> int | None:
    return await send_bounded(
        sender,
        CHAT,
        SECRET,
        kind="silence",
        max_attempts=max_attempts,
        backoff_cap_s=300.0,
        plain_text=plain_text,
        sleep=clock.sleep,
        rand=lambda: rand,
    )


class CancellingSender(FakeSender):
    async def send_text(self, chat_id, text, *, parse_html=True, disable_preview=True):
        raise asyncio.CancelledError


async def test_first_five_sends_do_not_sleep() -> None:
    clock = FakeClock()
    inner = FakeSender()
    sender = paced(inner, clock)
    ids = [await sender.send_text(CHAT, f"m{i}") for i in range(5)]
    assert ids == [1000, 1001, 1002, 1003, 1004]
    assert clock.sleeps == []
    assert len(inner.calls) == 5


async def test_sixth_send_waits_three_seconds() -> None:
    clock = FakeClock()
    inner = FakeSender()
    sender = paced(inner, clock)
    for i in range(5):
        await sender.send_text(CHAT, f"m{i}")
    assert clock.sleeps == []
    await sender.send_text(CHAT, "m5")
    assert clock.sleeps == [3.0]
    assert len(inner.calls) == 6


async def test_paced_send_passes_arguments_through() -> None:
    clock = FakeClock()
    inner = FakeSender()
    sender = paced(inner, clock)
    await sender.send_text(CHAT, "hello", parse_html=False, disable_preview=False)
    call = inner.calls[0]
    assert (call.chat_id, call.text, call.parse_html, call.disable_preview) == (
        CHAT,
        "hello",
        False,
        False,
    )


async def test_other_chat_has_its_own_bucket() -> None:
    clock = FakeClock()
    inner = FakeSender()
    sender = paced(inner, clock)
    for i in range(5):
        await sender.send_text(CHAT, f"m{i}")
    await sender.send_text(OTHER_CHAT, "other")
    assert clock.sleeps == []


async def test_probe_and_aclose_are_not_paced() -> None:
    clock = FakeClock()
    inner = FakeSender()
    sender = paced(inner, clock)
    for i in range(5):
        await sender.send_text(CHAT, f"m{i}")
    await sender.probe([CHAT, OTHER_CHAT])
    await sender.probe([CHAT])
    await sender.aclose()
    assert inner.probe_calls == [(CHAT, OTHER_CHAT), (CHAT,)]
    assert inner.closed
    assert clock.sleeps == []
    # The bucket was untouched by the probes: the next send is the sixth and waits 3 s.
    await sender.send_text(CHAT, "m5")
    assert clock.sleeps == [3.0]


async def test_one_bucket_is_shared_by_every_kind_of_message() -> None:
    clock = FakeClock()
    inner = FakeSender()
    sender = paced(inner, clock)
    await sender.send_text(CHAT, "card 1")
    await sender.send_text(CHAT, "card 2")
    await sender.send_text(CHAT, "summary", parse_html=True)
    assert await send_bounded(
        sender,
        CHAT,
        "alert",
        kind="silence",
        max_attempts=3,
        backoff_cap_s=300.0,
        sleep=clock.sleep,
        rand=lambda: 0.0,
    )
    assert await send_bounded(
        sender,
        CHAT,
        "digest",
        kind="digest",
        max_attempts=3,
        backoff_cap_s=300.0,
        sleep=clock.sleep,
        rand=lambda: 0.0,
    )
    assert clock.sleeps == []
    # Five messages of mixed kinds drained the bucket; the sixth, of any kind, waits.
    await send_bounded(
        sender,
        CHAT,
        "watchdog",
        kind="watchdog",
        max_attempts=3,
        backoff_cap_s=300.0,
        sleep=clock.sleep,
        rand=lambda: 0.0,
    )
    assert clock.sleeps == [3.0]


async def test_send_bounded_success() -> None:
    clock = FakeClock()
    sender = FakeSender([42])
    assert await bounded(sender, clock) == 42
    assert len(sender.calls) == 1
    assert sender.calls[0].parse_html is True
    assert clock.sleeps == []


async def test_send_bounded_retry_after_then_success() -> None:
    clock = FakeClock()
    sender = FakeSender([RetryAfter(7), 99])
    assert await bounded(sender, clock, rand=0.5) == 99
    assert len(sender.calls) == 2
    assert clock.sleeps == [7.5]


async def test_send_bounded_gives_up_after_max_attempts(caplog) -> None:
    clock = FakeClock()
    sender = FakeSender([TransientSendError("network")] * 5)
    with caplog.at_level(logging.DEBUG):
        assert await bounded(sender, clock, max_attempts=3) is None
    assert len(sender.calls) == 3
    # No sleep after the final failed attempt: only the two gaps between three calls.
    assert clock.sleeps == [2.0, 4.0]
    records = [r for r in caplog.records if r.name == "shaitan.notify.paced"]
    errors = [r for r in records if r.levelno == logging.ERROR]
    assert len(errors) == 1
    message = errors[0].getMessage()
    assert "kind=silence" in message
    assert f"chat_id={CHAT}" in message
    assert "TransientSendError" in message
    assert "attempts=3" in message
    warnings = [r for r in records if r.levelno == logging.WARNING]
    assert len(warnings) == 2
    assert "attempt=1/3" in warnings[0].getMessage()


async def test_send_bounded_plain_fallback_after_permanent_error() -> None:
    clock = FakeClock()
    sender = FakeSender([PermanentSendError("can't parse entities"), 7])
    assert await bounded(sender, clock, plain_text=PLAIN_SECRET) == 7
    assert [c.parse_html for c in sender.calls] == [True, False]
    assert sender.calls[1].text == PLAIN_SECRET
    assert clock.sleeps == []


async def test_send_bounded_plain_fallback_is_tried_once() -> None:
    clock = FakeClock()
    sender = FakeSender([PermanentSendError("a"), PermanentSendError("b"), 7])
    assert await bounded(sender, clock, plain_text=PLAIN_SECRET) is None
    assert len(sender.calls) == 2


async def test_send_bounded_permanent_without_plain_text() -> None:
    clock = FakeClock()
    sender = FakeSender([PermanentSendError("message too long"), 7])
    assert await bounded(sender, clock) is None
    assert len(sender.calls) == 1
    assert clock.sleeps == []


async def test_send_bounded_destination_error_gives_up_at_once() -> None:
    clock = FakeClock()
    sender = FakeSender([DestinationError("chat not found"), 7])
    assert await bounded(sender, clock) is None
    assert len(sender.calls) == 1
    assert clock.sleeps == []


async def test_send_bounded_treats_an_untyped_exception_as_transient() -> None:
    clock = FakeClock()
    sender = FakeSender([RuntimeError("boom"), 5])
    assert await bounded(sender, clock) == 5
    assert len(sender.calls) == 2
    assert clock.sleeps == [2.0]


async def test_send_bounded_every_call_counts_toward_the_bound() -> None:
    clock = FakeClock()
    sender = FakeSender([RetryAfter(1), RetryAfter(1), RetryAfter(1), 5])
    assert await bounded(sender, clock, max_attempts=3) is None
    assert len(sender.calls) == 3


async def test_send_bounded_logs_ids_and_class_only(caplog) -> None:
    clock = FakeClock()
    sender = FakeSender(
        [
            TransientSendError(f"reason {SECRET}"),
            PermanentSendError(f"reason {SECRET}"),
            DestinationError(f"reason {SECRET}"),
        ]
    )
    with caplog.at_level(logging.DEBUG):
        await bounded(sender, clock, plain_text=PLAIN_SECRET, max_attempts=5)
    everything = "\n".join(
        r.getMessage() + str(r.exc_text) + str(r.args) for r in caplog.records
    )
    assert SECRET not in everything
    assert PLAIN_SECRET not in everything
    assert "DestinationError" in everything


async def test_cancellation_propagates() -> None:
    clock = FakeClock()
    with pytest.raises(asyncio.CancelledError):
        await bounded(CancellingSender(), clock)
