"""The crash spool: durable append, recovery, release, compaction and record round trip.

The spool is local file I/O only. Fault injection replaces the ``os`` name seen from the
spool module with a proxy, so a fake write, fsync, ftruncate or replace affects nothing else
in the process.
"""

from __future__ import annotations

import errno
import json
import logging
import os
import stat
import sys
from datetime import UTC, datetime

import pytest
from lead_support import make_item

from shaitan.lead import clock, spool
from shaitan.lead.items import IngestedMessage, from_record, to_record
from shaitan.lead.spool import Spool

posix_only = pytest.mark.skipif(
    sys.platform == "win32", reason="POSIX file modes and umask do not apply on Windows"
)

RECORD_KEYS = {
    "chat_id",
    "chat_title",
    "message_id",
    "sender_id",
    "sender_username",
    "sender_display_name",
    "text",
    "message_ts",
    "sender_cached",
}


def item(n: int, **overrides) -> IngestedMessage:
    fields = {
        "message_id": n,
        "sender_id": 1000 + n,
        "text": f"Нужен ремонт номер {n}",
        "message_ts": datetime(2026, 11, 29, 11, 59, 30, tzinfo=UTC),
    }
    fields.update(overrides)
    return make_item(**fields)


def line_of(value: IngestedMessage) -> bytes:
    return (
        json.dumps(to_record(value), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        + b"\n"
    )


def same(left: IngestedMessage, right: IngestedMessage) -> bool:
    return to_record(left) == to_record(right)


def same_all(left: list[IngestedMessage], right: list[IngestedMessage]) -> bool:
    return len(left) == len(right) and all(same(a, b) for a, b in zip(left, right, strict=True))


@pytest.fixture
def path(tmp_path):
    return tmp_path / "ingest.spool"


@pytest.fixture
def spool_log(caplog):
    caplog.set_level(logging.DEBUG, logger="shaitan.lead.spool")

    def records(level: int | None = None) -> list[logging.LogRecord]:
        return [
            r
            for r in caplog.records
            if r.name == "shaitan.lead.spool" and (level is None or r.levelno == level)
        ]

    return records


class OsProxy:
    """Stands in for the ``os`` module as seen from the spool module."""

    def __init__(self) -> None:
        self.hooks: dict = {}
        self.calls: list[tuple[str, tuple]] = []

    def __getattr__(self, name):
        real = getattr(os, name)
        if not callable(real):
            return real
        hook = self.hooks.get(name)

        def call(*args, **kwargs):
            self.calls.append((name, args))
            if hook is not None:
                return hook(real, *args, **kwargs)
            return real(*args, **kwargs)

        return call

    def count(self, name: str) -> int:
        return sum(1 for called, _ in self.calls if called == name)


@pytest.fixture
def fake_os(monkeypatch):
    proxy = OsProxy()
    monkeypatch.setattr(spool, "os", proxy)
    return proxy


def once(fail):
    """Run ``fail`` for the first call only; later calls reach the real function."""
    state = {"armed": True}

    def hook(real, *args, **kwargs):
        if state["armed"]:
            state["armed"] = False
            return fail(real, *args, **kwargs)
        return real(*args, **kwargs)

    return hook


def partial_write(real, fd, data):
    raw = bytes(data)
    real(fd, raw[: len(raw) // 2])
    raise OSError(errno.ENOSPC, "No space left on device")


def fail_fsync(real, fd):
    raise OSError(errno.EIO, "Input/output error")


def fail_ftruncate(real, fd, length):
    raise OSError(errno.EIO, "Input/output error")


def fail_replace(real, src, dst):
    raise OSError(errno.EACCES, "Permission denied")


def opened(path, **kwargs) -> Spool:
    sp = Spool(path, **kwargs)
    assert sp.recover() == []
    return sp


# --- record round trip ---------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "line one\nline two\r\nline three",
        "tab\tseparated\tvalues",
        'quotes "double" and \'single\' and back\\slash',
        "separators and here",
        "emoji \U0001f600 and \U0001f468‍\U0001f469‍\U0001f467",
        "Нужен ремонт квартиры, срочно!",
    ],
)
def test_record_round_trip_keeps_every_field(text):
    original = item(7, text=text, sender_username=None, message_ts=datetime(
        2026, 11, 29, 11, 59, 30, 123456, tzinfo=UTC))

    record = to_record(original)
    assert set(record) == RECORD_KEYS
    assert record["message_ts"] == clock.format_ts(original.message_ts)
    assert "spooled" not in record and "recovered" not in record

    restored = from_record(json.loads(json.dumps(record, ensure_ascii=False)))
    assert restored.spooled is True and restored.recovered is True
    assert clock.format_ts(restored.message_ts) == clock.format_ts(original.message_ts)
    for name in RECORD_KEYS - {"message_ts"}:
        assert getattr(restored, name) == getattr(original, name), name


def test_from_record_rejects_a_missing_key_and_a_wrong_type():
    good = to_record(item(1))
    for key in RECORD_KEYS:
        broken = dict(good)
        del broken[key]
        with pytest.raises(ValueError):
            from_record(broken)
    for key, bad in (
        ("chat_id", "5"),
        ("message_id", True),
        ("sender_id", 1.5),
        ("text", 5),
        ("sender_cached", 1),
        ("message_ts", "not a date"),
        ("message_ts", 12),
        ("sender_username", 3),
    ):
        broken = dict(good)
        broken[key] = bad
        with pytest.raises(ValueError):
            from_record(broken)
    with pytest.raises(ValueError):
        from_record(["not", "a", "mapping"])


# --- recover and append --------------------------------------------------------------


def test_recover_on_a_missing_file_creates_it_empty(path):
    sp = Spool(path)
    assert sp.recover() == []
    assert path.exists() and path.stat().st_size == 0
    assert sp.pending == 0
    sp.close()


def test_append_before_recover_raises(path):
    sp = Spool(path)
    with pytest.raises(RuntimeError):
        sp.append(item(1))
    assert not path.exists()


def test_append_writes_one_utf8_line_and_fsyncs_once(path, fake_os):
    sp = opened(path)
    before = fake_os.count("fsync")
    value = item(1, text="строка\nвторая третья")

    sp.append(value)

    assert fake_os.count("fsync") - before == 1
    data = path.read_bytes()
    assert data == line_of(value)
    assert data.count(b"\n") == 1
    assert "строка".encode() in data
    assert sp.pending == 1
    sp.close()


def test_recover_returns_appended_items_in_order(path):
    first, second = item(1), item(2)
    sp = opened(path)
    sp.append(first)
    sp.append(second)
    sp.close()

    again = Spool(path)
    recovered = again.recover()

    assert same_all(recovered, [first, second])
    assert all(r.spooled and r.recovered for r in recovered)
    assert again.pending == 2
    again.close()


def test_done_releases_slots_and_truncates_at_zero(path):
    sp = opened(path)
    sp.append(item(1))
    sp.append(item(2))

    sp.done()
    assert sp.pending == 1
    assert path.stat().st_size > 0
    sp.done()
    assert sp.pending == 0
    assert path.stat().st_size == 0
    sp.done()
    assert sp.pending == 0
    sp.close()

    assert Spool(path).recover() == []


# --- torn and corrupt lines ----------------------------------------------------------


def test_torn_tail_is_discarded_and_the_file_cut_back(path, spool_log):
    first, second = item(1), item(2)
    fragment = line_of(item(3))[:25]
    path.write_bytes(line_of(first) + line_of(second) + fragment)

    sp = Spool(path)
    recovered = sp.recover()

    assert same_all(recovered, [first, second])
    assert path.read_bytes() == line_of(first) + line_of(second)
    (warning,) = spool_log(logging.WARNING)
    assert str(len(fragment)) in warning.getMessage()
    assert "Нужен" not in warning.getMessage()

    third = item(4)
    sp.append(third)
    sp.close()
    again = Spool(path)
    assert same_all(again.recover(), [first, second, third])
    assert path.read_bytes() == line_of(first) + line_of(second) + line_of(third)
    again.close()


def test_corrupt_complete_line_is_skipped_with_only_its_number(path, spool_log):
    first, last = item(1), item(2)
    corrupt = '{"chat_id": "Секретный текст", broken\n'.encode()
    wrong_shape = json.dumps({"text": "Секретный текст"}, ensure_ascii=False).encode() + b"\n"
    path.write_bytes(line_of(first) + corrupt + wrong_shape + line_of(last))

    sp = Spool(path)
    recovered = sp.recover()

    assert same_all(recovered, [first, last])
    warnings = spool_log(logging.WARNING)
    assert len(warnings) == 2
    assert "line 2" in warnings[0].getMessage()
    assert "line 3" in warnings[1].getMessage()
    for record in warnings:
        assert "Секретный" not in record.getMessage()
        assert not record.exc_info
    sp.close()


def test_a_file_without_a_valid_line_is_truncated_to_zero(path, spool_log):
    path.write_bytes(b"garbage\n{}\n")

    sp = Spool(path)

    assert sp.recover() == []
    assert path.stat().st_size == 0
    assert len(spool_log(logging.WARNING)) == 2
    sp.close()


# --- append rollback -----------------------------------------------------------------


def test_append_rollback_after_a_partial_write(path, fake_os, spool_log, caplog):
    a, b, c = item(1), item(2), item(3)
    sp = opened(path)
    sp.append(a)
    before = path.read_bytes()
    fake_os.hooks["write"] = once(partial_write)

    with pytest.raises(OSError) as info:
        sp.append(b)

    assert info.value.errno == errno.ENOSPC
    assert path.read_bytes() == before
    assert sp.pending == 1

    sp.append(c)
    assert path.read_bytes() == before + line_of(c)
    sp.close()

    caplog.clear()
    fake_os.hooks.clear()
    again = Spool(path)
    assert same_all(again.recover(), [a, c])
    assert spool_log(logging.WARNING) == []
    assert path.read_bytes() == line_of(a) + line_of(c)
    again.close()


def test_append_rollback_after_an_fsync_failure(path, fake_os):
    a, b, c = item(1), item(2), item(3)
    sp = opened(path)
    sp.append(a)
    size_before = path.stat().st_size
    fake_os.hooks["fsync"] = once(fail_fsync)

    with pytest.raises(OSError) as info:
        sp.append(b)

    assert info.value.errno == errno.EIO
    assert path.stat().st_size == size_before
    assert sp.pending == 1

    sp.append(c)
    sp.close()
    fake_os.hooks.clear()
    again = Spool(path)
    assert same_all(again.recover(), [a, c])
    again.close()


def test_append_rollback_when_the_truncation_also_fails(path, fake_os, spool_log, caplog):
    a, b, c, d = item(1), item(2), item(3), item(4)
    sp = opened(path)
    sp.append(a)
    fake_os.hooks["write"] = once(partial_write)
    fake_os.hooks["ftruncate"] = once(fail_ftruncate)

    with pytest.raises(OSError) as info:
        sp.append(b)

    assert info.value.errno == errno.ENOSPC
    (error,) = spool_log(logging.ERROR)
    message = error.getMessage()
    assert message.startswith("spool rollback failed")
    assert "OSError" in message
    assert "Input/output" not in message and "Нужен" not in message
    assert not error.exc_info
    assert path.stat().st_size > len(line_of(a))
    assert sp.pending == 1

    sp.append(c)
    sp.append(d)
    sp.close()

    caplog.clear()
    fake_os.hooks.clear()
    again = Spool(path)
    recovered = again.recover()
    assert same_all(recovered, [a, d])
    (warning,) = spool_log(logging.WARNING)
    assert "line 2" in warning.getMessage()
    for _ in recovered:
        again.done()
    assert path.stat().st_size == 0
    again.close()


# --- permissions and close -----------------------------------------------------------


@posix_only
def test_spool_file_is_private_whatever_the_umask(path):
    previous = os.umask(0)
    try:
        sp = opened(path)
        sp.append(item(1))
        mode = stat.S_IMODE(os.stat(path).st_mode)
        sp.close()
    finally:
        os.umask(previous)
    assert mode == 0o600


def test_close_is_idempotent_and_a_closed_spool_rejects_append(path):
    sp = opened(path)
    sp.append(item(1))
    sp.close()
    sp.close()
    with pytest.raises(RuntimeError):
        sp.append(item(2))


def test_close_is_a_quiet_no_op_without_recover(path):
    sp = Spool(path)
    sp.close()
    sp.close()
    assert not path.exists()


# --- compaction ----------------------------------------------------------------------


def test_compaction_drops_committed_lines_once_the_bound_is_reached(path):
    items = [item(n) for n in range(1, 8)]
    sp = opened(path, compact_after=3)
    for value in items:
        sp.append(value)

    sp.done()
    sp.done()
    assert path.read_bytes().count(b"\n") == 7
    sp.done()

    assert path.read_bytes() == b"".join(line_of(v) for v in items[3:])
    assert sp.pending == 4
    sp.close()
    again = Spool(path)
    assert same_all(again.recover(), items[3:])
    again.close()


def test_committed_lines_never_pile_up_past_the_bound(path):
    sp = opened(path, compact_after=3)
    for n in range(1, 13):
        sp.append(item(n))
    for _ in range(11):
        sp.done()
        lines = path.read_bytes().count(b"\n")
        assert lines - sp.pending < 3
        assert sp.pending > 0
    sp.close()


def test_compaction_goes_through_a_private_sibling_and_os_replace(path, fake_os):
    items = [item(n) for n in range(1, 5)]
    sp = opened(path, compact_after=2)
    for value in items:
        sp.append(value)

    sp.done()
    sp.done()

    temp = str(path) + ".compact"
    opens = [args for name, args in fake_os.calls if name == "open" and str(args[0]) == temp]
    assert len(opens) == 1
    assert opens[0][2] == 0o600
    replaces = [args for name, args in fake_os.calls if name == "replace"]
    assert [(str(src), str(dst)) for src, dst in replaces] == [(temp, str(path))]
    assert not os.path.exists(temp)

    extra = item(9)
    sp.append(extra)
    sp.close()
    fake_os.hooks.clear()
    again = Spool(path)
    assert same_all(again.recover(), [items[2], items[3], extra])
    again.close()


def test_a_stale_compact_file_is_deleted_and_never_read(path):
    stale = path.with_name(path.name + ".compact")
    stale.write_bytes(line_of(item(99)))
    path.write_bytes(line_of(item(1)))

    sp = Spool(path)
    recovered = sp.recover()

    assert same_all(recovered, [item(1)])
    assert not stale.exists()
    sp.close()


def test_a_failed_compaction_is_logged_retried_and_loses_nothing(path, fake_os, spool_log):
    items = [item(n) for n in range(1, 5)]
    sp = opened(path, compact_after=2)
    for value in items:
        sp.append(value)
    fake_os.hooks["replace"] = once(fail_replace)

    sp.done()
    sp.done()

    (warning,) = spool_log(logging.WARNING)
    assert "OSError" in warning.getMessage()
    assert "Permission denied" not in warning.getMessage()
    assert "Нужен" not in warning.getMessage()
    assert not os.path.exists(str(path) + ".compact")
    data = path.read_bytes()
    assert data.endswith(line_of(items[2]) + line_of(items[3]))
    assert sp.pending == 2

    sp.done()
    assert path.read_bytes() == line_of(items[3])
    assert len(spool_log(logging.WARNING)) == 1

    extra = item(9)
    sp.append(extra)
    sp.close()
    fake_os.hooks.clear()
    again = Spool(path)
    assert same_all(again.recover(), [items[3], extra])
    again.close()


def test_the_committed_counter_restarts_after_the_file_empties(path):
    sp = opened(path, compact_after=3)
    sp.append(item(1))
    sp.append(item(2))
    sp.done()
    sp.done()
    assert path.stat().st_size == 0

    for n in range(3, 8):
        sp.append(item(n))
    sp.done()
    sp.done()
    assert path.read_bytes().count(b"\n") == 5
    sp.done()
    assert path.read_bytes().count(b"\n") == 2
    sp.close()


# --- no content in logs --------------------------------------------------------------


def test_nothing_the_spool_logs_carries_message_text(path, spool_log):
    marker = "СЕКРЕТНАЯ-ФРАЗА"
    path.write_bytes(line_of(item(1, text=marker)) + b"junk\n" + line_of(item(2))[:20])

    sp = Spool(path)
    sp.recover()
    sp.close()

    assert spool_log()
    for record in spool_log():
        assert marker not in record.getMessage()
