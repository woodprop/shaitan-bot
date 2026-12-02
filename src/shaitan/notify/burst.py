"""Pure per-niche burst window and summary readiness (NOTIFY-05, D-75, D-89, D-96).

Lifecycle of one niche: cards fill a sliding window of ``window_s`` seconds; once ``max_cards``
cards sit in the window the niche is *capped* and any lead that would have been a card waits.
The notifier flags such a niche as *collapsing*. When the window frees a slot and the previous
summary is at least one window old, :meth:`BurstTracker.summary_ready` lists the niche, the
notifier sends one summary card for the waiting leads and calls :meth:`record_summary`, and cards
resume. A summary never consumes the card budget and a niche gets at most one summary per window.

The module is pure: it imports no clock, no I/O and no random source. Every method takes the
current monotonic seconds from the caller, so tests assert the boundaries exactly. State lives
in plain dicts, is in memory only and starts empty on every restart (D-75, accepted).
"""

from __future__ import annotations


class BurstTracker:
    """Per-niche sliding window of card times plus the summary bookkeeping."""

    def __init__(self, max_cards: int, window_s: float) -> None:
        if max_cards < 1:
            raise ValueError("max_cards must be at least 1")
        if window_s <= 0:
            raise ValueError("window_s must be positive")
        self._max_cards = max_cards
        self._window_s = float(window_s)
        self._cards: dict[int, list[float]] = {}
        self._flagged: set[int] = set()
        self._last_summary: dict[int, float] = {}

    def _live(self, niche_id: int, now: float) -> list[float]:
        """Return the card times still counting at ``now``, pruning expired ones.

        A time counts while ``now - time < window_s``; a time exactly ``window_s`` old has expired.
        """
        times = self._cards.get(niche_id)
        if not times:
            return []
        live = [t for t in times if now - t < self._window_s]
        if len(live) != len(times):
            if live:
                self._cards[niche_id] = live
            else:
                del self._cards[niche_id]
        return live

    def capped(self, now: float) -> frozenset[int]:
        """Niche ids that already hold ``max_cards`` live cards."""
        return frozenset(
            niche_id
            for niche_id in list(self._cards)
            if len(self._live(niche_id, now)) >= self._max_cards
        )

    def has_capacity(self, niche_id: int, now: float) -> bool:
        """True when the niche can take one more card."""
        return len(self._live(niche_id, now)) < self._max_cards

    def record_card(self, niche_id: int, now: float) -> None:
        """Count one card sent for the niche at ``now``."""
        self._cards.setdefault(niche_id, []).append(now)

    def flag_collapsing(self, niche_id: int) -> None:
        """Mark that unsent leads wait behind the cap; idempotent."""
        self._flagged.add(niche_id)

    def collapsing(self) -> frozenset[int]:
        """Niche ids with leads waiting behind the cap."""
        return frozenset(self._flagged)

    def excluded(self, now: float) -> frozenset[int]:
        """Niches the notifier removes from candidate selection: capped plus collapsing (D-89)."""
        return self.capped(now) | self.collapsing()

    def _ready_in(self, niche_id: int, now: float) -> float:
        """Seconds until the flagged niche would be listed by :meth:`summary_ready`."""
        live = self._live(niche_id, now)
        capacity_wait = 0.0
        if len(live) >= self._max_cards:
            # Capacity returns when enough cards expire to leave max_cards - 1 live ones.
            pivot = sorted(live)[len(live) - self._max_cards]
            capacity_wait = pivot + self._window_s - now
        summary_wait = 0.0
        last = self._last_summary.get(niche_id)
        if last is not None:
            summary_wait = last + self._window_s - now
        return max(capacity_wait, summary_wait, 0.0)

    def summary_ready(self, now: float) -> list[int]:
        """Sorted flagged niche ids that have capacity and no summary in the last window (D-96)."""
        return sorted(
            niche_id
            for niche_id in self._flagged
            if self._ready_in(niche_id, now) == 0.0
        )

    def next_ready_in(self, now: float) -> float | None:
        """Smallest seconds until a flagged niche is summary-ready; ``None`` when none is flagged.

        The notifier uses it as the idle wake hint so a summary is not delayed by a whole poll
        interval. ``0.0`` means a summary is ready now.
        """
        if not self._flagged:
            return None
        return min(self._ready_in(niche_id, now) for niche_id in self._flagged)

    def record_summary(self, niche_id: int, now: float) -> None:
        """Clear the flag and remember the summary time; adds no card time (D-96)."""
        self._flagged.discard(niche_id)
        self._last_summary[niche_id] = now
