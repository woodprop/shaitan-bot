"""Contract tests for the shared clock helpers."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import shaitan.ingest as ingest_module
from shaitan.lead import clock
from shaitan.lead.clock import format_ts, now_utc


def test_format_ts_uses_millisecond_precision_and_a_trailing_z():
    assert format_ts(datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)) == "2026-01-02T03:04:05.000Z"
    assert format_ts(datetime(2026, 1, 2, 3, 4, 5, 7000, tzinfo=UTC)) == (
        "2026-01-02T03:04:05.007Z"
    )


def test_format_ts_truncates_microseconds():
    assert format_ts(datetime(2026, 1, 2, 3, 4, 5, 999999, tzinfo=UTC)) == (
        "2026-01-02T03:04:05.999Z"
    )


def test_format_ts_converts_other_timezones_to_utc():
    plus3 = timezone(timedelta(hours=3))

    assert format_ts(datetime(2026, 11, 24, 1, 30, tzinfo=plus3)) == "2026-11-23T22:30:00.000Z"


def test_now_utc_is_aware_with_a_zero_offset():
    now = now_utc()

    assert now.tzinfo is not None
    assert now.utcoffset() == timedelta(0)


def test_ingest_format_ts_is_the_clock_function():
    assert ingest_module.format_ts is clock.format_ts
