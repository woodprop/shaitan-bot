"""Validate captured ``shaitan.main`` stdout against the D-07 / D-08 contract.

Checks, per non-blank line (line numbers are 1-based and count blank lines):

* D-07 purity: the line is a JSON object. A log line that leaked into stdout is a violation.
* D-08 shape: the keys are exactly ``shaitan.ingest.RECORD_FIELDS``, in that order, with no
  duplicate keys; ``ts`` is UTC ISO-8601 with millisecond precision and a trailing ``Z``;
  ``chat_id`` and ``message_id`` are ints; ``sender_id`` is an int or null; the string
  fields are strings (``chat_title`` and ``sender_username`` may also be null).
* Allowlist: ``chat_id`` is one of the ``--allow`` ids.
* Posting order: within one chat, ``message_id`` strictly increases.

Zero records is a violation: a capture that holds nothing proves nothing.

Usage::

    uv run python scripts/check_ingest_output.py --allow -1001234567890 var/burst.jsonl
    uv run python -m shaitan.main | uv run python scripts/check_ingest_output.py --allow=-100123,-100456

Exit codes: 0 OK, 1 violations, 2 unreadable input (and argparse usage errors).

The script needs no Telegram credentials and no database; it only reads its input and
never echoes message text.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Iterable
from datetime import datetime
from typing import Any

from shaitan.ingest import RECORD_FIELDS

EXIT_OK = 0
EXIT_VIOLATIONS = 1
EXIT_UNREADABLE = 2

MAX_REPORTED = 10

_TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")


def _is_int(value: Any) -> bool:
    # bool is a subclass of int; JSON true/false must not pass as an id.
    return isinstance(value, int) and not isinstance(value, bool)


def _is_str_or_null(value: Any) -> bool:
    return value is None or isinstance(value, str)


class _StrictJsonError(ValueError):
    """Valid for Python's json module but not for a strict JSON consumer."""


def _reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    keys = [key for key, _ in pairs]
    duplicated = sorted({key for key in keys if keys.count(key) > 1})
    if duplicated:
        raise _StrictJsonError(f"duplicate key(s) {duplicated}")
    return dict(pairs)


def _reject_constant(name: str) -> Any:
    raise _StrictJsonError(f"non-JSON constant {name}")


def _excerpt(line: str, limit: int = 40) -> str:
    return ascii(line[:limit] + ("..." if len(line) > limit else ""))


def _ts_ok(value: Any) -> bool:
    if not isinstance(value, str) or not _TS_RE.match(value):
        return False
    try:
        datetime.strptime(value[:-1], "%Y-%m-%dT%H:%M:%S.%f")
    except ValueError:
        return False
    return True


def _shape_violations(record: dict[str, Any]) -> list[str]:
    problems: list[str] = []
    keys = list(record)
    expected = list(RECORD_FIELDS)
    if keys != expected:
        missing = [k for k in expected if k not in record]
        extra = [k for k in keys if k not in expected]
        detail = f"missing={missing} extra={extra}"
        if not missing and not extra:
            detail = "same fields in a different order"
        problems.append(f"field order/shape mismatch ({detail}); expected {expected}")

    if "ts" in record and not _ts_ok(record["ts"]):
        problems.append(
            "ts format must be YYYY-MM-DDTHH:MM:SS.mmmZ (UTC, milliseconds)"
        )
    for name in ("chat_id", "message_id"):
        if name in record and not _is_int(record[name]):
            problems.append(f"{name} must be an int")
    if "sender_id" in record and not (
        record["sender_id"] is None or _is_int(record["sender_id"])
    ):
        problems.append("sender_id must be an int or null")
    for name in ("chat_title", "sender_username"):
        if name in record and not _is_str_or_null(record[name]):
            problems.append(f"{name} must be a string or null")
    for name in ("sender_display_name", "text"):
        if name in record and not isinstance(record[name], str):
            problems.append(f"{name} must be a string")
    return problems


def _check(
    lines: Iterable[str], allowed_chat_ids: Iterable[int]
) -> tuple[int, list[str], set[int]]:
    allowed = set(allowed_chat_ids)
    violations: list[str] = []
    last_id: dict[int, int] = {}
    seen_chats: set[int] = set()
    count = 0

    for number, raw in enumerate(lines, start=1):
        line = raw.rstrip("\r\n")
        if not line.strip():
            continue
        count += 1
        try:
            record = json.loads(
                line,
                object_pairs_hook=_reject_duplicates,
                parse_constant=_reject_constant,
            )
        except ValueError as exc:
            suffix = f" ({exc})" if isinstance(exc, _StrictJsonError) else ""
            violations.append(
                f"line {number}: not valid JSON{suffix}: {_excerpt(line)}"
            )
            continue
        if not isinstance(record, dict):
            violations.append(f"line {number}: not a JSON object: {_excerpt(line)}")
            continue

        violations.extend(f"line {number}: {p}" for p in _shape_violations(record))

        chat_id = record.get("chat_id")
        message_id = record.get("message_id")
        if _is_int(chat_id):
            seen_chats.add(chat_id)
            if chat_id not in allowed:
                violations.append(f"line {number}: chat_id {chat_id} not allowed")
            if _is_int(message_id):
                previous = last_id.get(chat_id)
                if previous is not None and message_id <= previous:
                    violations.append(
                        f"line {number}: message_id {message_id} not increasing "
                        f"in chat {chat_id} (previous {previous})"
                    )
                else:
                    last_id[chat_id] = message_id

    if count == 0:
        violations.append("no records found")
    return count, violations, seen_chats


def check_lines(
    lines: Iterable[str], allowed_chat_ids: Iterable[int]
) -> tuple[int, list[str]]:
    """Return ``(record_count, violations)`` for ``lines``.

    ``lines`` must already be split on newline only. Do not use ``str.splitlines()``: it also
    splits on U+2028 and similar characters, which JSON permits inside a string, and would
    tear one record into two.
    """
    count, violations, _ = _check(lines, allowed_chat_ids)
    return count, violations


def _chat_id_list(value: str) -> list[int]:
    try:
        return [int(part) for part in value.split(",") if part.strip()]
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"invalid chat id list {value!r}: expected integers such as -1001234567890"
        ) from None


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="check_ingest_output.py",
        description="Validate captured shaitan.main stdout (D-07 purity, D-08 shape, "
        "posting order, allowlist).",
    )
    parser.add_argument(
        "--allow",
        "--allowlist",
        dest="allow",
        action="append",
        type=_chat_id_list,
        required=True,
        metavar="CHAT_ID[,CHAT_ID...]",
        help="marked chat id (-100...) that may appear; repeatable and comma-separable. "
        "Use --allow=-100123,-100456 when passing a comma list",
    )
    parser.add_argument(
        "file",
        nargs="?",
        help="captured stdout (UTF-8 JSON lines); default: read standard input",
    )
    return parser


def _read_text(path: str | None) -> str:
    data = sys.stdin.buffer.read() if path is None else _read_file(path)
    return data.decode("utf-8")


def _read_file(path: str) -> bytes:
    with open(path, "rb") as handle:
        return handle.read()


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    allowed = {chat_id for group in args.allow for chat_id in group}

    try:
        text = _read_text(args.file)
    except OSError as exc:
        reason = exc.strerror or str(exc)
        print(f"error: cannot read {args.file or '<stdin>'}: {reason}", file=sys.stderr)
        return EXIT_UNREADABLE
    except UnicodeDecodeError as exc:
        print(
            f"error: cannot read {args.file or '<stdin>'}: not valid UTF-8 "
            f"({exc.reason} at byte {exc.start})",
            file=sys.stderr,
        )
        return EXIT_UNREADABLE

    count, violations, chats = _check(text.split("\n"), allowed)
    if not violations:
        print(f"OK lines={count} chats={len(chats)}")
        return EXIT_OK

    for violation in violations[:MAX_REPORTED]:
        print(violation)
    if len(violations) > MAX_REPORTED:
        print(f"... and {len(violations) - MAX_REPORTED} more")
    print(f"FAIL violations={len(violations)}")
    return EXIT_VIOLATIONS


if __name__ == "__main__":
    raise SystemExit(main())
