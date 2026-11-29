"""Raw-text retention (DEDUP-05): the purge statement, the sweep and the periodic loop.

The statement tests drive ``shaitan.lead.store.purge_raw_text`` directly; the sweep and loop
tests drive ``shaitan.lead.purge`` with an injected clock and an injected ``sleep``.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from lead_support import NOW, fetch_all, fixed_clock, new_lead, seed_basic

from shaitan.db import DB_FILENAME
from shaitan.lead import purge, store
from shaitan.lead.clock import format_ts

# Earlier than every claim these tests create, so the gate never prunes or dedups anything.
EARLY_CUTOFF = "2000-01-01T00:00:00.000Z"
RETENTION_DAYS = 30
PURGED_COLUMNS = ("raw_text", "snippet", "raw_text_purged_at")


def lead_id(n: int) -> str:
    return f"01938e6a-0000-7000-8000-{n:012d}"


def days_ago(days: float) -> str:
    return format_ts(NOW - timedelta(days=days))


async def open_seeded(tmp_path: Path):
    conn = await store.open_writer(tmp_path / DB_FILENAME)
    niche_id = await seed_basic(conn)
    return conn, niche_id


async def add_lead(
    conn, niche_id: int, n: int, created_at: str, **overrides: Any
) -> str:
    """Insert lead number ``n`` through the accept gate with its own sender and message."""
    fields: dict[str, Any] = {
        "lead_id": lead_id(n),
        "message_id": n,
        "sender_id": 1000 + n,
        "created_at": created_at,
        "message_ts": created_at,
    }
    fields.update(overrides)
    outcome = await store.accept_match(
        conn, new_lead(niche_id, **fields), cutoff=EARLY_CUTOFF
    )
    assert outcome == "lead"
    return fields["lead_id"]


async def lead_rows(conn) -> list[tuple[Any, ...]]:
    return await fetch_all(conn, "SELECT * FROM leads ORDER BY lead_id")


async def column_names(conn) -> list[str]:
    return [row[1] for row in await fetch_all(conn, "PRAGMA table_info(leads)")]


def without_purged(columns: list[str], row: tuple[Any, ...]) -> dict[str, Any]:
    return {
        name: value
        for name, value in zip(columns, row, strict=True)
        if name not in PURGED_COLUMNS
    }


async def raw_state(conn, n: int) -> tuple[Any, ...]:
    rows = await fetch_all(
        conn,
        "SELECT raw_text, snippet, raw_text_purged_at FROM leads WHERE lead_id = ?",
        (lead_id(n),),
    )
    return rows[0]


def stamp(dt: datetime) -> str:
    return format_ts(dt)


async def test_purge_blanks_exactly_three_columns(tmp_path):
    conn, niche_id = await open_seeded(tmp_path)
    try:
        await add_lead(conn, niche_id, 1, days_ago(40))
        columns = await column_names(conn)
        before = (await lead_rows(conn))[0]

        purged = await store.purge_raw_text(
            conn, now_iso=stamp(NOW), cutoff_iso=days_ago(RETENTION_DAYS)
        )

        after = (await lead_rows(conn))[0]
        assert purged == 1
        assert not conn.in_transaction
        assert await raw_state(conn, 1) == (None, "", stamp(NOW))
        assert without_purged(columns, after) == without_purged(columns, before)
    finally:
        await conn.close()


async def test_retention_boundary_is_strict(tmp_path):
    conn, niche_id = await open_seeded(tmp_path)
    try:
        await add_lead(conn, niche_id, 1, days_ago(31))
        await add_lead(conn, niche_id, 2, days_ago(30))
        await add_lead(conn, niche_id, 3, days_ago(29))
        older_by_a_millisecond = format_ts(
            NOW - timedelta(days=RETENTION_DAYS) - timedelta(milliseconds=1)
        )
        await add_lead(conn, niche_id, 4, older_by_a_millisecond)

        purged = await purge.purge_once(
            conn, _settings(), asyncio.Lock(), now=fixed_clock(NOW)
        )

        assert purged == 2
        assert (await raw_state(conn, 1))[0] is None
        assert (await raw_state(conn, 4))[0] is None
        # Exactly at the cutoff and younger rows keep their text and their snippet.
        for kept in (2, 3):
            raw_text, snippet, purged_at = await raw_state(conn, kept)
            assert raw_text == "Нужен ремонт квартиры!"
            assert snippet == "нужен ремонт квартиры"
            assert purged_at is None
    finally:
        await conn.close()


async def test_second_sweep_returns_zero_and_keeps_first_stamp(tmp_path):
    conn, niche_id = await open_seeded(tmp_path)
    try:
        await add_lead(conn, niche_id, 1, days_ago(40))
        lock = asyncio.Lock()
        assert (
            await purge.purge_once(conn, _settings(), lock, now=fixed_clock(NOW)) == 1
        )
        first_stamp = (await raw_state(conn, 1))[2]

        later = NOW + timedelta(hours=6)
        assert (
            await purge.purge_once(conn, _settings(), lock, now=fixed_clock(later)) == 0
        )
        assert (await raw_state(conn, 1))[2] == first_stamp == stamp(NOW)
    finally:
        await conn.close()


async def test_sweep_over_empty_table_returns_zero(tmp_path):
    conn, _ = await open_seeded(tmp_path)
    try:
        assert (
            await purge.purge_once(
                conn, _settings(), asyncio.Lock(), now=fixed_clock(NOW)
            )
            == 0
        )
        assert not conn.in_transaction
    finally:
        await conn.close()


async def test_rows_with_null_raw_text_are_not_touched(tmp_path):
    conn, niche_id = await open_seeded(tmp_path)
    try:
        await add_lead(conn, niche_id, 1, days_ago(40), raw_text=None)
        before = await lead_rows(conn)

        purged = await store.purge_raw_text(
            conn, now_iso=stamp(NOW), cutoff_iso=days_ago(RETENTION_DAYS)
        )

        assert purged == 0
        assert await lead_rows(conn) == before
        # The snippet of a row whose raw text was never stored is left alone too.
        assert (await raw_state(conn, 1))[1] == "нужен ремонт квартиры"
        assert (await raw_state(conn, 1))[2] is None
    finally:
        await conn.close()


async def test_purge_keeps_every_row_and_the_dedup_claims(tmp_path):
    conn, niche_id = await open_seeded(tmp_path)
    try:
        for n in (1, 2, 3):
            await add_lead(conn, niche_id, n, days_ago(40 + n))
        claims_before = await fetch_all(
            conn, "SELECT * FROM seen_senders ORDER BY sender_id"
        )
        ids_before = await fetch_all(conn, "SELECT lead_id FROM leads ORDER BY lead_id")

        assert (
            await purge.purge_once(
                conn, _settings(), asyncio.Lock(), now=fixed_clock(NOW)
            )
            == 3
        )

        assert (
            await fetch_all(conn, "SELECT lead_id FROM leads ORDER BY lead_id")
            == ids_before
        )
        assert (
            await fetch_all(conn, "SELECT * FROM seen_senders ORDER BY sender_id")
            == claims_before
        )
        assert len(claims_before) == 3
    finally:
        await conn.close()


async def test_purge_failure_rolls_back_and_reraises(tmp_path):
    conn, niche_id = await open_seeded(tmp_path)
    try:
        await add_lead(conn, niche_id, 1, days_ago(40))
        # A trigger makes the UPDATE fail after it has started a transaction.
        await conn.execute(
            "CREATE TRIGGER block_purge BEFORE UPDATE ON leads "
            "BEGIN SELECT RAISE(ABORT, 'blocked'); END"
        )
        await conn.commit()
        before = await lead_rows(conn)

        with pytest.raises(Exception, match="blocked"):
            await store.purge_raw_text(
                conn, now_iso=stamp(NOW), cutoff_iso=days_ago(RETENTION_DAYS)
            )

        assert not conn.in_transaction
        assert await lead_rows(conn) == before
    finally:
        await conn.close()


async def test_purge_once_waits_for_the_write_lock(tmp_path):
    conn, niche_id = await open_seeded(tmp_path)
    try:
        await add_lead(conn, niche_id, 1, days_ago(40))
        lock = asyncio.Lock()
        await lock.acquire()
        task = asyncio.create_task(
            purge.purge_once(conn, _settings(), lock, now=fixed_clock(NOW))
        )
        await asyncio.sleep(0.05)

        assert not task.done()
        assert (await raw_state(conn, 1))[0] == "Нужен ремонт квартиры!"

        lock.release()
        assert await asyncio.wait_for(task, timeout=5) == 1
        assert (await raw_state(conn, 1))[0] is None
    finally:
        await conn.close()


async def test_purge_once_logs_one_count_and_no_text(tmp_path, caplog):
    conn, niche_id = await open_seeded(tmp_path)
    try:
        await add_lead(conn, niche_id, 1, days_ago(40))
        with caplog.at_level(logging.DEBUG):
            await purge.purge_once(
                conn, _settings(), asyncio.Lock(), now=fixed_clock(NOW)
            )

        records = [r for r in caplog.records if r.name == "shaitan.lead.purge"]
        assert len(records) == 1
        assert records[0].levelno == logging.INFO
        assert records[0].getMessage() == "raw text purged rows=1"
        everything = "\n".join(r.getMessage() for r in caplog.records)
        assert "ремонт" not in everything.lower()
    finally:
        await conn.close()


async def test_run_purge_sweeps_before_each_sleep_and_ends_on_cancel(tmp_path, caplog):
    conn, niche_id = await open_seeded(tmp_path)
    settings = _settings(raw_text_purge_interval_s=120)
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        if len(sleeps) == 3:
            raise asyncio.CancelledError

    try:
        await add_lead(conn, niche_id, 1, days_ago(40))
        with caplog.at_level(logging.INFO), pytest.raises(asyncio.CancelledError):
            await purge.run_purge(
                conn, settings, asyncio.Lock(), now=fixed_clock(NOW), sleep=fake_sleep
            )

        sweeps = [
            r for r in caplog.records if r.getMessage().startswith("raw text purged")
        ]
        assert len(sweeps) == 3
        assert sweeps[0].getMessage() == "raw text purged rows=1"
        assert sweeps[1].getMessage() == "raw text purged rows=0"
        assert sleeps == [120, 120, 120]
        assert not conn.in_transaction
    finally:
        await conn.close()


async def test_run_purge_survives_a_failing_sweep(tmp_path, monkeypatch, caplog):
    conn, niche_id = await open_seeded(tmp_path)
    real = store.purge_raw_text
    calls = {"n": 0}

    async def flaky(conn_, *, now_iso, cutoff_iso):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("boom Нужен ремонт квартиры")
        return await real(conn_, now_iso=now_iso, cutoff_iso=cutoff_iso)

    monkeypatch.setattr(purge, "purge_raw_text", flaky)
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        if len(sleeps) == 2:
            raise asyncio.CancelledError

    try:
        await add_lead(conn, niche_id, 1, days_ago(40))
        with caplog.at_level(logging.INFO), pytest.raises(asyncio.CancelledError):
            await purge.run_purge(
                conn,
                _settings(),
                asyncio.Lock(),
                now=fixed_clock(NOW),
                sleep=fake_sleep,
            )

        errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
        assert len(errors) == 1
        assert "RuntimeError" in errors[0].getMessage()
        rendered = errors[0].getMessage() + (errors[0].exc_text or "")
        assert "ремонт" not in rendered.lower()
        assert calls["n"] == 2
        assert (await raw_state(conn, 1))[0] is None
        assert len(sleeps) == 2
    finally:
        await conn.close()


async def test_run_purge_task_cancels_cleanly_while_sleeping(tmp_path):
    conn, niche_id = await open_seeded(tmp_path)
    try:
        await add_lead(conn, niche_id, 1, days_ago(40))
        task = asyncio.create_task(
            purge.run_purge(conn, _settings(), asyncio.Lock(), now=fixed_clock(NOW))
        )
        for _ in range(100):
            if (await raw_state(conn, 1))[0] is None:
                break
            await asyncio.sleep(0.02)
        assert (await raw_state(conn, 1))[0] is None

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert task.cancelled()
        assert not conn.in_transaction
    finally:
        await conn.close()


OLD_MARKER = "зубрилка"
YOUNG_MARKER = "лошадка"


async def checkpoint(conn) -> None:
    await conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")


def disk_bytes(db_path: Path) -> bytes:
    """The database file plus its write-ahead log when one exists."""
    data = db_path.read_bytes()
    wal = db_path.with_name(db_path.name + "-wal")
    if wal.exists():
        data += wal.read_bytes()
    return data


async def test_secure_delete_is_on_for_the_writer_connection(tmp_path):
    conn, _ = await open_seeded(tmp_path)
    try:
        assert (await fetch_all(conn, "PRAGMA secure_delete"))[0][0] == 1
    finally:
        await conn.close()


async def test_residue_purged_text_is_absent_from_database_and_wal(tmp_path):
    db_path = tmp_path / DB_FILENAME
    conn, niche_id = await open_seeded(tmp_path)
    old_marker = OLD_MARKER.encode("utf-8")
    young_marker = YOUNG_MARKER.encode("utf-8")
    try:
        assert (await fetch_all(conn, "PRAGMA secure_delete"))[0][0] == 1
        await add_lead(
            conn,
            niche_id,
            1,
            days_ago(40),
            raw_text=f"Нужен ремонт {OLD_MARKER} квартиры!",
            snippet=f"нужен ремонт {OLD_MARKER} квартиры",
        )
        await add_lead(
            conn,
            niche_id,
            2,
            days_ago(2),
            raw_text=f"Нужен ремонт {YOUNG_MARKER} квартиры!",
            snippet=f"нужен ремонт {YOUNG_MARKER} квартиры",
        )
        busy = (await fetch_all(conn, "PRAGMA wal_checkpoint(TRUNCATE)"))[0][0]
        assert busy == 0
        # Control: the scan can see text before the purge, in the raw text and the snippet.
        before = disk_bytes(db_path)
        assert before.count(old_marker) >= 2
        assert young_marker in before

        assert (
            await purge.purge_once(
                conn, _settings(), asyncio.Lock(), now=fixed_clock(NOW)
            )
            == 1
        )
        await checkpoint(conn)
    finally:
        await conn.close()

    after = disk_bytes(db_path)
    assert old_marker not in after
    assert young_marker in after


async def test_residue_purged_row_keeps_every_metadata_column(tmp_path):
    conn, niche_id = await open_seeded(tmp_path)
    try:
        await add_lead(conn, niche_id, 1, days_ago(40))
        before = (
            await fetch_all(
                conn,
                "SELECT lead_id, niche_id, rule_id, sender_id, chat_id, message_id, created_at, "
                "message_ts FROM leads",
            )
        )[0]

        await purge.purge_once(conn, _settings(), asyncio.Lock(), now=fixed_clock(NOW))

        rows = await fetch_all(
            conn,
            "SELECT lead_id, niche_id, rule_id, sender_id, chat_id, message_id, created_at, "
            "message_ts, raw_text, snippet, raw_text_purged_at FROM leads",
        )
        assert rows[0][:8] == before
        assert rows[0][8:] == (None, "", stamp(NOW))
    finally:
        await conn.close()


def _settings(**overrides: Any):
    from types import SimpleNamespace

    fields = {
        "raw_text_retention_days": RETENTION_DAYS,
        "raw_text_purge_interval_s": 21_600,
    }
    fields.update(overrides)
    return SimpleNamespace(**fields)
