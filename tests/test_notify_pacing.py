"""Token bucket and retry timing arithmetic (D-72, D-95).

Time and randomness are injected, so every wait is asserted with exact arithmetic.
"""

from __future__ import annotations

import pytest

from shaitan.notify.pacing import TokenBucket, backoff_delay, retry_after_wait


def test_first_capacity_reservations_are_immediate() -> None:
    bucket = TokenBucket(5, 20)
    assert [bucket.reserve(0.0) for _ in range(5)] == [0.0] * 5


def test_overflow_reservations_are_spaced_exactly() -> None:
    bucket = TokenBucket(5, 20)
    waits = [bucket.reserve(0.0) for _ in range(7)]
    assert waits == [0.0, 0.0, 0.0, 0.0, 0.0, 3.0, 6.0]


def test_bucket_refills_over_time() -> None:
    bucket = TokenBucket(5, 20)
    for _ in range(5):
        assert bucket.reserve(0.0) == 0.0
    assert bucket.reserve(0.0) == 3.0  # balance is now minus one
    # One token has refilled, but it pays the debt owed to the sixth caller: still a 3 s wait.
    assert bucket.reserve(3.0) == 3.0
    # Two further tokens refill by 9.0 and cover the new debt.
    assert bucket.reserve(9.0) == 0.0


def test_idle_bucket_never_exceeds_capacity() -> None:
    bucket = TokenBucket(5, 20)
    waits = [bucket.reserve(10_000.0) for _ in range(10)]
    assert waits == [0.0, 0.0, 0.0, 0.0, 0.0, 3.0, 6.0, 9.0, 12.0, 15.0]


def test_concurrent_reservations_queue_without_refusal() -> None:
    bucket = TokenBucket(1, 60)
    waits = [bucket.reserve(5.0) for _ in range(4)]
    # One token per second: each simultaneous caller queues one second behind the previous one.
    assert waits == [0.0, 1.0, 2.0, 3.0]
    assert all(wait >= 0.0 for wait in waits)


def test_clock_going_backwards_does_not_refill() -> None:
    bucket = TokenBucket(2, 60)
    assert bucket.reserve(100.0) == 0.0
    assert bucket.reserve(50.0) == 0.0
    assert bucket.reserve(50.0) == 1.0


def test_backoff_is_capped_and_overflow_safe() -> None:
    kwargs = {"base_s": 2.0, "cap_s": 300.0, "rand": 1.0}
    assert backoff_delay(1, **kwargs) == 2.0
    assert backoff_delay(2, **kwargs) == 4.0
    assert backoff_delay(8, **kwargs) == 256.0
    assert backoff_delay(9, **kwargs) == 300.0
    assert backoff_delay(1000, **kwargs) == 300.0
    assert backoff_delay(10**9, **kwargs) == 300.0
    assert backoff_delay(0, **kwargs) == 2.0
    assert backoff_delay(-5, **kwargs) == 2.0


def test_backoff_full_jitter_bounds() -> None:
    assert backoff_delay(1, base_s=2.0, cap_s=300.0, rand=0.0) == 0.0
    assert backoff_delay(3, base_s=2.0, cap_s=300.0, rand=0.5) == 4.0
    assert backoff_delay(20, base_s=2.0, cap_s=300.0, rand=0.5) == 150.0


def test_retry_after_wait_adds_jitter() -> None:
    assert retry_after_wait(7, 0.25) == 7.25
    assert retry_after_wait(7, 0.0) == 7.0
    assert retry_after_wait(0, 0.999) == 0.999


def test_invalid_bucket_arguments_raise() -> None:
    with pytest.raises(ValueError):
        TokenBucket(0, 20)
    with pytest.raises(ValueError):
        TokenBucket(5, 0)
    with pytest.raises(ValueError):
        TokenBucket(5, -1)
