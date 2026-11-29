"""The ingest output checker (D-07 purity, D-08 shape, posting order, allowlist)."""

from __future__ import annotations

import asyncio
import io
import json
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
from check_ingest_output import check_lines, main

from shaitan.db import Chat
from shaitan.ingest import RECORD_FIELDS, make_handler

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "scripts" / "check_ingest_output.py"
SRC_DIR = REPO_ROOT / "src"

CHAT = -1001234567890
FOREIGN = -1009999999999

TEXTS = [
    "plain message",
    "Нужен сайт для бизнеса, кто делает?",
    'quote " and\nnewline',
    "tab\tand backslash \\ and emoji 🚀",
    "line separator   and next-line \u0085 inside text",
]


async def _burst(make_event, count: int = 20, first_id: int = 101) -> list[str]:
    """Drive the real ingest handler and return its stdout split on newline only."""
    out = io.StringIO()
    allowlist = {CHAT: Chat(id=CHAT, title="Test Chat", username=None, added_at="x")}
    # A few seconds after the default event date: every burst message is fresh.
    now = datetime(2026, 11, 23, 10, 0, 5, tzinfo=UTC)
    handler = make_handler(
        allowlist,
        queue=asyncio.Queue(),
        max_age_s=600,
        now=lambda: now,
        trace=True,
        out=out,
    )
    for offset in range(count):
        text = TEXTS[offset % len(TEXTS)]
        await handler(make_event(CHAT, first_id + offset, text))
    return out.getvalue().split("\n")


def _record(**overrides) -> dict:
    record = {
        "ts": "2026-11-23T10:00:00.123Z",
        "chat_id": CHAT,
        "chat_title": "Test Chat",
        "message_id": 1,
        "sender_id": 111,
        "sender_username": "ann",
        "sender_display_name": "Ann Lee",
        "text": "hello",
    }
    record.update(overrides)
    return record


def _line(record: dict) -> str:
    return json.dumps(record, ensure_ascii=False)


def _fragments(violations: list[str]) -> str:
    return "\n".join(violations)


def _run(*args: str, stdin: str | None = None, env_extra=None):
    import os

    env = {**os.environ, "PYTHONPATH": str(SRC_DIR), "PYTHONUTF8": "1"}
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        input=None if stdin is None else stdin.encode("utf-8"),
        capture_output=True,
        cwd=REPO_ROOT,
        env=env,
        check=False,
    )


def _text(data: bytes) -> str:
    return data.decode("utf-8")


# --- real handler output -------------------------------------------------------------


async def test_real_handler_burst_passes(make_event):
    lines = await _burst(make_event)
    count, violations = check_lines(lines, {CHAT})
    assert (count, violations) == (20, [])


async def test_cyrillic_newlines_quotes_and_unicode_separators_round_trip(make_event):
    lines = await _burst(make_event, count=len(TEXTS), first_id=1)
    # U+2028/U+0085 stay raw in the stream: str.splitlines() would tear that record apart,
    # which is why the checker is fed newline-split lines.
    assert len(lines) == len(TEXTS) + 1
    assert len("\n".join(lines).splitlines()) > len(TEXTS)
    assert check_lines(lines, {CHAT}) == (len(TEXTS), [])


# --- violations ----------------------------------------------------------------------


async def test_swapped_lines_are_not_increasing(make_event):
    lines = await _burst(make_event)
    lines[3], lines[4] = lines[4], lines[3]
    _, violations = check_lines(lines, {CHAT})
    assert violations
    assert "line 5:" in violations[0]
    assert "not increasing" in violations[0]


def test_repeated_message_id_is_not_increasing():
    lines = [_line(_record(message_id=5)), _line(_record(message_id=5))]
    _, violations = check_lines(lines, {CHAT})
    assert "line 2:" in violations[0] and "not increasing" in violations[0]


def test_order_is_tracked_per_chat():
    other = -1002222222222
    lines = [
        _line(_record(message_id=10)),
        _line(_record(chat_id=other, message_id=3)),
        _line(_record(message_id=11)),
        _line(_record(chat_id=other, message_id=4)),
    ]
    assert check_lines(lines, {CHAT, other}) == (4, [])


def test_foreign_chat_not_allowed():
    lines = [_line(_record()), _line(_record(chat_id=FOREIGN, message_id=2))]
    _, violations = check_lines(lines, {CHAT})
    assert len(violations) == 1
    assert "line 2:" in violations[0]
    assert f"chat_id {FOREIGN} not allowed" in violations[0]


def test_log_line_mixed_in_is_not_valid_json_with_line_number():
    lines = [
        _line(_record(message_id=1)),
        "2026-11-23 10:00:01 INFO shaitan.ingest message ingested chat_id=1",
        _line(_record(message_id=2)),
    ]
    count, violations = check_lines(lines, {CHAT})
    assert count == 3
    assert len(violations) == 1
    assert violations[0].startswith("line 2:")
    assert "not valid JSON" in violations[0]


@pytest.mark.parametrize("payload", ["[1, 2]", '"just a string"', "42", "null"])
def test_non_object_json_is_rejected(payload):
    _, violations = check_lines([payload], {CHAT})
    assert "not a JSON object" in violations[0]


def test_extra_field_is_a_shape_violation():
    record = _record()
    record["extra"] = 1
    _, violations = check_lines([_line(record)], {CHAT})
    assert "field order" in violations[0]
    assert "extra=['extra']" in violations[0]


@pytest.mark.parametrize("field", RECORD_FIELDS)
def test_missing_field_is_a_shape_violation(field):
    record = _record()
    del record[field]
    _, violations = check_lines([_line(record)], {CHAT})
    assert any("field order" in v and f"missing=['{field}']" in v for v in violations)


def test_reordered_fields_are_a_shape_violation():
    record = _record()
    reordered = {"text": record.pop("text"), **record}
    _, violations = check_lines([_line(reordered)], {CHAT})
    assert len(violations) == 1
    assert "field order" in violations[0]
    assert "different order" in violations[0]


def test_duplicate_key_is_rejected():
    line = _line(_record()).replace('"text": "hello"', '"text": "a", "text": "hello"')
    _, violations = check_lines([line], {CHAT})
    assert "not valid JSON" in violations[0] and "duplicate" in violations[0]


def test_nan_constant_is_rejected():
    line = _line(_record()).replace('"message_id": 1', '"message_id": NaN')
    _, violations = check_lines([line], {CHAT})
    assert "not valid JSON" in violations[0]


@pytest.mark.parametrize(
    "ts",
    [
        "2026-11-23T10:00:00Z",  # no milliseconds
        "2026-11-23T10:00:00.123456Z",  # microseconds
        "2026-11-23T10:00:00.123+00:00",  # offset instead of Z
        "2026-11-23 10:00:00.123Z",  # space instead of T
        "2026-13-45T10:00:00.123Z",  # not a real date
        None,
        1700000000123,
    ],
)
def test_bad_ts_format(ts):
    _, violations = check_lines([_line(_record(ts=ts))], {CHAT})
    assert any("ts format" in v for v in violations)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("chat_id", "-1001234567890"),
        ("message_id", 1.5),
        ("message_id", True),
        ("sender_id", "111"),
        ("sender_display_name", None),
        ("text", None),
        ("chat_title", 5),
    ],
)
def test_field_type_violations(field, value):
    _, violations = check_lines([_line(_record(**{field: value}))], {CHAT})
    assert violations


def test_null_sender_id_username_and_title_are_allowed():
    record = _record(sender_id=None, sender_username=None, chat_title=None)
    assert check_lines([_line(record)], {CHAT}) == (1, [])


def test_empty_input_reports_no_records():
    assert check_lines([], {CHAT}) == (0, ["no records found"])
    assert check_lines(["", "  ", ""], {CHAT}) == (0, ["no records found"])


def test_blank_lines_are_skipped_but_counted_in_line_numbers():
    lines = [_line(_record()), "", "not json"]
    count, violations = check_lines(lines, {CHAT})
    assert count == 2
    assert violations[0].startswith("line 3:")


# --- command line --------------------------------------------------------------------


async def test_cli_good_file_and_stdin(make_event, tmp_path):
    captured = "\n".join(await _burst(make_event))
    path = tmp_path / "burst.jsonl"
    path.write_bytes(captured.encode("utf-8"))

    result = _run("--allow", str(CHAT), str(path))
    assert result.returncode == 0, result.stderr
    assert _text(result.stdout).startswith("OK lines=20")
    assert "chats=1" in _text(result.stdout)

    piped = _run("--allow", str(CHAT), stdin=captured)
    assert piped.returncode == 0, piped.stderr
    assert _text(piped.stdout).startswith("OK lines=20")


async def test_cli_corrupted_file_fails_with_line_number(make_event, tmp_path):
    lines = await _burst(make_event)
    lines[6] = "Traceback (most recent call last):"
    path = tmp_path / "bad.jsonl"
    path.write_bytes("\n".join(lines).encode("utf-8"))

    result = _run("--allow", str(CHAT), str(path))
    assert result.returncode == 1
    out = _text(result.stdout)
    assert "line 7: not valid JSON" in out
    assert "FAIL violations=1" in out

    piped = _run("--allow", str(CHAT), stdin="\n".join(lines))
    assert piped.returncode == 1
    assert "FAIL" in _text(piped.stdout)


def test_cli_allowlist_alias_comma_list_and_repeat(tmp_path):
    other = -1002222222222
    path = tmp_path / "two.jsonl"
    path.write_text(
        _line(_record(message_id=1)) + "\n" + _line(_record(chat_id=other)) + "\n",
        encoding="utf-8",
    )
    for args in (
        ["--allowlist", f"{CHAT},{other}"],
        [f"--allow={CHAT},{other}"],
        ["--allow", str(CHAT), "--allow", str(other)],
    ):
        result = _run(*args, str(path))
        assert result.returncode == 0, (args, result.stdout, result.stderr)
        assert "chats=2" in _text(result.stdout)


def test_cli_empty_file_is_a_failure(tmp_path):
    path = tmp_path / "empty.jsonl"
    path.write_bytes(b"")
    result = _run("--allow", str(CHAT), str(path))
    assert result.returncode == 1
    assert "no records found" in _text(result.stdout)


def test_cli_reports_at_most_ten_violations(tmp_path):
    path = tmp_path / "noisy.jsonl"
    path.write_text("\n".join(["log line"] * 25), encoding="utf-8")
    result = _run("--allow", str(CHAT), str(path))
    assert result.returncode == 1
    out = _text(result.stdout)
    assert out.count("not valid JSON") == 10
    assert "... and 15 more" in out
    assert "FAIL violations=25" in out


def test_missing_input_file_no_traceback(tmp_path):
    missing = tmp_path / "no-such-file.jsonl"
    result = _run("--allow", str(CHAT), str(missing))
    assert result.returncode == 2
    stderr = _text(result.stderr)
    assert "error: cannot read" in stderr
    assert "no-such-file.jsonl" in stderr
    assert "Traceback" not in stderr


def test_non_utf8_input_is_unreadable_not_a_traceback(tmp_path):
    path = tmp_path / "utf16.jsonl"
    path.write_bytes(_line(_record()).encode("utf-16"))
    result = _run("--allow", str(CHAT), str(path))
    assert result.returncode == 2
    assert "not valid UTF-8" in _text(result.stderr)
    assert "Traceback" not in _text(result.stderr)


def test_cli_requires_allow():
    result = _run()
    assert result.returncode == 2
    assert "--allow" in _text(result.stderr)


def test_cli_help_works():
    result = _run("--help")
    assert result.returncode == 0
    assert "--allow" in _text(result.stdout)


def test_main_in_process_returns_codes(tmp_path, capsys):
    good = tmp_path / "good.jsonl"
    good.write_text(_line(_record()) + "\n", encoding="utf-8")
    assert main(["--allow", str(CHAT), str(good)]) == 0
    assert capsys.readouterr().out.strip() == "OK lines=1 chats=1"


def test_checker_shares_the_emitter_field_order():
    import check_ingest_output

    assert check_ingest_output.RECORD_FIELDS is RECORD_FIELDS
