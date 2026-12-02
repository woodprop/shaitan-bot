"""Pure token bucket and retry timing (D-72, D-95).

Nothing here reads a clock or a random source: the caller injects ``now`` and ``rand``, so
every wait is deterministic under test. The bucket never refuses a request; a reservation
returns the seconds the caller must wait first, so waiting delays a send and never drops it.
"""

from __future__ import annotations

# Largest exponent applied to the backoff base; keeps ``2 ** n`` small for any attempt number.
_MAX_BACKOFF_EXPONENT = 30


class TokenBucket:
    """Per-destination token bucket with reservation semantics (D-95).

    ``capacity`` tokens are available at once and ``per_minute`` tokens refill every minute,
    never above ``capacity``. :meth:`reserve` takes one token and returns the wait in seconds.
    A negative balance stands for reservations already promised to earlier callers, so
    concurrent callers queue behind each other instead of being refused.
    """

    def __init__(self, capacity: int, per_minute: float) -> None:
        if capacity < 1:
            raise ValueError("capacity must be at least 1")
        if per_minute <= 0:
            raise ValueError("per_minute must be positive")
        self._capacity = capacity
        self._per_minute = float(per_minute)
        self._tokens = float(capacity)
        self._last: float | None = None

    def reserve(self, now: float) -> float:
        """Reserve one send slot at monotonic time ``now``; return the seconds to wait first."""
        if self._last is not None:
            elapsed = max(0.0, now - self._last)
            self._tokens = min(
                float(self._capacity), self._tokens + elapsed * self._per_minute / 60.0
            )
            self._last = max(self._last, now)
        else:
            self._last = now
        self._tokens -= 1.0
        if self._tokens >= 0.0:
            return 0.0
        return -self._tokens * 60.0 / self._per_minute


def backoff_delay(attempt: int, *, base_s: float, cap_s: float, rand: float) -> float:
    """Exponential full-jitter backoff for the ``attempt``-th retry (1-based).

    The ceiling is ``base_s * 2 ** (attempt - 1)`` capped at ``cap_s``; the result is ``rand``
    (supplied by the caller in ``[0, 1]``) times that ceiling. The exponent is clamped, so a
    huge attempt number cannot overflow.
    """
    exponent = min(max(attempt, 1) - 1, _MAX_BACKOFF_EXPONENT)
    return rand * min(cap_s, base_s * 2**exponent)


def retry_after_wait(retry_after_s: float, rand: float) -> float:
    """Wait for a Telegram ``retry_after`` plus a jitter of ``rand`` seconds, ``rand`` in ``[0, 1)``."""
    return retry_after_s + rand
