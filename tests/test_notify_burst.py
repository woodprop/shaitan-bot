"""Per-niche burst window and summary readiness (NOTIFY-05, D-75, D-89, D-96).

Every call injects the monotonic seconds, so the boundaries are asserted exactly and no test
reads a clock.
"""

from __future__ import annotations

import pytest

from shaitan.notify.burst import BurstTracker

WINDOW = 60.0


def tracker(max_cards: int = 3) -> BurstTracker:
    return BurstTracker(max_cards, WINDOW)


def fill(t: BurstTracker, niche_id: int, now: float, count: int) -> None:
    for _ in range(count):
        t.record_card(niche_id, now)


def test_exactly_n_cards_caps_the_niche() -> None:
    t = tracker(3)
    fill(t, 1, 0.0, 2)
    assert t.has_capacity(1, 0.0)
    assert t.capped(0.0) == frozenset()
    t.record_card(1, 0.0)
    assert not t.has_capacity(1, 0.0)
    assert t.capped(0.0) == frozenset({1})
    assert t.capped(59.999) == frozenset({1})


def test_slot_frees_exactly_one_window_after_the_oldest_card() -> None:
    t = tracker(3)
    t.record_card(1, 0.0)
    t.record_card(1, 10.0)
    t.record_card(1, 20.0)
    assert t.capped(59.999) == frozenset({1})
    # The oldest card is exactly one window old: it has expired and frees one slot.
    assert t.capped(60.0) == frozenset()
    assert t.has_capacity(1, 60.0)
    t.record_card(1, 60.0)
    # Cards from 10.0, 20.0 and 60.0 are live: capped again until 70.0.
    assert t.capped(69.999) == frozenset({1})
    assert t.capped(70.0) == frozenset()


def test_one_tick_before_the_window_still_capped() -> None:
    t = tracker(3)
    fill(t, 1, 0.0, 3)
    assert not t.has_capacity(1, 59.999999)
    assert t.has_capacity(1, 60.0)


def test_niches_are_independent() -> None:
    t = tracker(3)
    fill(t, 1, 0.0, 3)
    assert t.capped(1.0) == frozenset({1})
    assert t.has_capacity(2, 1.0)
    fill(t, 2, 1.0, 2)
    assert t.capped(1.0) == frozenset({1})
    assert t.has_capacity(2, 1.0)


def test_summary_waits_for_capacity_and_is_recorded_once() -> None:
    t = tracker(3)
    fill(t, 1, 0.0, 3)
    t.flag_collapsing(1)
    t.flag_collapsing(1)  # idempotent
    assert t.collapsing() == frozenset({1})
    assert t.summary_ready(30.0) == []
    assert t.summary_ready(59.999) == []
    assert t.summary_ready(60.0) == [1]
    t.record_summary(1, 60.0)
    assert t.collapsing() == frozenset()
    assert t.summary_ready(60.0) == []
    assert t.summary_ready(200.0) == []


def test_summary_does_not_consume_the_card_budget() -> None:
    t = tracker(3)
    fill(t, 1, 0.0, 3)
    t.flag_collapsing(1)
    t.record_summary(1, 60.0)
    # Three fresh cards fit after the summary: it added no card time.
    assert t.has_capacity(1, 60.0)
    fill(t, 1, 60.0, 2)
    assert t.has_capacity(1, 60.0)
    t.record_card(1, 60.0)
    assert not t.has_capacity(1, 60.0)


def test_second_summary_waits_a_full_window() -> None:
    t = tracker(1)
    t.record_card(1, 0.0)
    t.flag_collapsing(1)
    assert t.summary_ready(60.0) == [1]
    t.record_summary(1, 60.0)
    t.record_card(1, 60.0)
    t.flag_collapsing(1)
    # Capacity returns at 120.0, exactly one window after the summary: ready then, not before.
    assert t.summary_ready(119.999) == []
    assert t.summary_ready(120.0) == [1]


def test_second_summary_waits_even_with_capacity() -> None:
    t = tracker(3)
    t.record_summary(1, 100.0)
    t.flag_collapsing(1)
    assert t.has_capacity(1, 100.0)
    assert t.summary_ready(100.0) == []
    assert t.summary_ready(159.999) == []
    assert t.summary_ready(160.0) == [1]


def test_excluded_is_capped_plus_collapsing() -> None:
    t = tracker(3)
    fill(t, 1, 0.0, 3)  # capped only
    t.flag_collapsing(2)  # collapsing, never capped
    t.record_card(3, 0.0)  # neither
    assert t.excluded(1.0) == frozenset({1, 2})
    assert t.excluded(60.0) == frozenset({2})


def test_idle_tracker_has_empty_sets() -> None:
    t = tracker(3)
    assert t.capped(0.0) == frozenset()
    assert t.collapsing() == frozenset()
    assert t.excluded(0.0) == frozenset()
    assert t.summary_ready(0.0) == []
    assert t.next_ready_in(0.0) is None
    assert t.has_capacity(1, 0.0)


def test_single_collapsed_lead_is_enough_for_a_summary() -> None:
    t = tracker(2)
    fill(t, 7, 0.0, 2)
    t.flag_collapsing(7)
    assert t.summary_ready(10.0) == []
    assert t.summary_ready(60.0) == [7]


def test_unflagged_niche_is_never_ready() -> None:
    t = tracker(2)
    fill(t, 1, 0.0, 2)
    assert t.summary_ready(1000.0) == []


def test_summary_ready_is_sorted() -> None:
    t = tracker(3)
    for niche_id in (5, 2, 9):
        t.flag_collapsing(niche_id)
    assert t.summary_ready(0.0) == [2, 5, 9]


def test_max_cards_one() -> None:
    t = tracker(1)
    t.record_card(1, 5.0)
    assert not t.has_capacity(1, 5.0)
    assert not t.has_capacity(1, 64.999)
    assert t.has_capacity(1, 65.0)


def test_next_ready_in_hint() -> None:
    t = tracker(3)
    assert t.next_ready_in(0.0) is None
    fill(t, 1, 0.0, 3)
    # Capped but not flagged: no summary is pending, so there is nothing to wake for.
    assert t.next_ready_in(0.0) is None
    t.flag_collapsing(1)
    assert t.next_ready_in(0.0) == 60.0
    assert t.next_ready_in(35.0) == 25.0
    assert t.next_ready_in(60.0) == 0.0

    # Capacity is back but the previous summary is younger than one window.
    t2 = tracker(3)
    t2.record_summary(2, 100.0)
    t2.flag_collapsing(2)
    assert t2.next_ready_in(110.0) == 50.0
    assert t2.next_ready_in(160.0) == 0.0

    # The minimum across niches wins.
    t3 = tracker(3)
    fill(t3, 1, 0.0, 3)
    t3.flag_collapsing(1)
    t3.record_summary(2, 20.0)
    t3.flag_collapsing(2)
    assert t3.next_ready_in(30.0) == 30.0  # niche 1: 60 - 30; niche 2: 80 - 30
    t3.record_card(4, 0.0)
    t3.flag_collapsing(3)
    assert t3.next_ready_in(30.0) == 0.0  # niche 3 is ready now


def test_next_ready_in_waits_for_the_slot_that_gives_capacity() -> None:
    t = tracker(2)
    t.record_card(1, 0.0)
    t.record_card(1, 10.0)
    t.record_card(
        1, 20.0
    )  # three live cards, cap 2: capacity returns when two have expired
    t.flag_collapsing(1)
    assert t.next_ready_in(20.0) == 50.0  # the card from 10.0 expires at 70.0
    assert t.summary_ready(69.999) == []
    assert t.summary_ready(70.0) == [1]


def test_invalid_arguments_raise() -> None:
    with pytest.raises(ValueError):
        BurstTracker(0, 60.0)
    with pytest.raises(ValueError):
        BurstTracker(3, 0.0)
