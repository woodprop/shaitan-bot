"""UTC clock helpers shared by the ingest handler and the lead worker.

Pure: only ``datetime`` is imported, so the handler can use it without pulling in any I/O.
"""

from __future__ import annotations

from datetime import UTC, datetime


def now_utc() -> datetime:
    """Return the current time as an aware UTC datetime."""
    return datetime.now(UTC)


def format_ts(dt: datetime) -> str:
    """Render an aware datetime as UTC ISO-8601 with millisecond precision and a trailing Z."""
    return dt.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
