"""Record contract (D-07, D-08): the stdout JSON line that Phase 2 and Phase 3 consume."""

from __future__ import annotations

import io
import json
from datetime import UTC, datetime, timedelta, timezone

from shaitan.ingest import RECORD_FIELDS, build_record, emit, format_ts


class CountingStringIO(io.StringIO):
    def __init__(self) -> None:
        super().__init__()
        self.flushes = 0

    def flush(self) -> None:
        self.flushes += 1
        super().flush()


def test_record_field_order_equals_record_fields(make_event):
    record = build_record(make_event(-1001, 7, "hi"), "Chat")
    assert tuple(record) == RECORD_FIELDS
    assert RECORD_FIELDS == (
        "ts",
        "chat_id",
        "chat_title",
        "message_id",
        "sender_id",
        "sender_username",
        "sender_display_name",
        "text",
    )


def test_emitted_line_preserves_field_order(make_event):
    out = io.StringIO()
    emit(build_record(make_event(-1001, 7, "hi"), "Chat"), out)
    line = out.getvalue()
    assert line.endswith("\n") and line.count("\n") == 1
    assert tuple(json.loads(line)) == RECORD_FIELDS


def test_plus_three_date_becomes_utc_z_with_milliseconds(make_event):
    msk = timezone(timedelta(hours=3))
    event = make_event(
        -1001, 1, "x", date=datetime(2026, 11, 23, 13, 0, 0, 123456, tzinfo=msk)
    )
    assert build_record(event, "C")["ts"] == "2026-11-23T10:00:00.123Z"


def test_format_ts_truncates_microseconds_and_pads_milliseconds():
    assert format_ts(datetime(2026, 1, 2, 3, 4, 5, 999999, tzinfo=UTC)) == (
        "2026-01-02T03:04:05.999Z"  # truncated, not rounded up
    )
    assert format_ts(datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)) == "2026-01-02T03:04:05.000Z"
    assert format_ts(datetime(2026, 1, 2, 3, 4, 5, 7000, tzinfo=UTC)) == (
        "2026-01-02T03:04:05.007Z"
    )


def test_day_boundary_crossing_conversion():
    plus3 = timezone(timedelta(hours=3))
    assert format_ts(datetime(2026, 11, 24, 1, 30, tzinfo=plus3)) == "2026-11-23T22:30:00.000Z"


def test_sender_without_username_gives_null(make_event):
    record = build_record(make_event(-1001, 1, "x", username=None), "C")
    assert record["sender_username"] is None
    assert record["sender_display_name"] == "Ann Lee"


def test_missing_cached_sender_gives_empty_display_name_and_null_username(make_event):
    event = make_event(-1001, 1, "x")
    event.message.sender = None
    record = build_record(event, "C")
    assert record["sender_display_name"] == ""
    assert record["sender_username"] is None
    assert record["sender_id"] == 111  # id still comes from the event, not the entity


def test_anonymous_sender_id_is_null(make_event):
    record = build_record(make_event(-1001, 1, "x", sender_id=None), "C")
    assert record["sender_id"] is None


def test_text_none_becomes_empty_string(make_event):
    event = make_event(-1001, 1, "ignored")
    event.message.message = None
    assert build_record(event, "C")["text"] == ""


def test_text_is_verbatim(make_event):
    text = '  \n"quoted" \\ back\\slash\nПривет, мир! é \U0001f600\ttab\n\n  '
    record = build_record(make_event(-1001, 1, text), "C")
    assert record["text"] == text  # no strip, no normalization

    out = io.StringIO()
    emit(record, out)
    line = out.getvalue()
    assert "Привет, мир!" in line  # ensure_ascii=False: Cyrillic is not \u-escaped
    assert line.count("\n") == 1  # embedded newlines are JSON-escaped
    assert json.loads(line)["text"] == text


def test_chat_title_none_is_null(make_event):
    out = io.StringIO()
    emit(build_record(make_event(-1001, 1, "x"), None), out)
    assert json.loads(out.getvalue())["chat_title"] is None


def test_emit_flushes_immediately_once_per_record(make_event):
    out = CountingStringIO()
    emit(build_record(make_event(-1001, 1, "a"), "C"), out)
    assert out.flushes == 1
    emit(build_record(make_event(-1001, 2, "b"), "C"), out)
    assert out.flushes == 2
    assert len(out.getvalue().splitlines()) == 2


def test_emit_defaults_to_current_sys_stdout(make_event, monkeypatch):
    out = CountingStringIO()
    monkeypatch.setattr("sys.stdout", out)
    emit(build_record(make_event(-1001, 1, "a"), "C"))
    assert out.flushes == 1
    assert json.loads(out.getvalue())["message_id"] == 1
