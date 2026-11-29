"""Accept gate contract: atomicity, replay, race, window boundary, loud failures.

These tests drive ``shaitan.lead.store`` directly (no worker), including two real
connections to one database file for the concurrency case.
"""

from __future__ import annotations

import ast
import asyncio
import re
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from lead_support import CHAT, CREATED_AT, LEAD_ID, fetch_all, new_lead, seed_basic

from shaitan.db import DB_FILENAME, SCHEMA_VERSION, add_niche, open_db
from shaitan.lead import store
from shaitan.lead.store import NewLead

SECOND_ID = "01938e6a-0000-7000-8000-000000000002"
THIRD_ID = "01938e6a-0000-7000-8000-000000000003"

# Earlier than every timestamp the helpers produce, so nothing expires unless a test says so.
CUTOFF = "2026-11-28T10:00:00.000Z"
# One millisecond after CREATED_AT: a claim made at CREATED_AT is expired against it.
CUTOFF_AFTER_CLAIM = "2026-11-29T10:00:01.251Z"

LEAD_COLUMNS = (
    "lead_id, niche_id, rule_id, rule_type, chat_id, message_id, sender_id, "
    "sender_username, sender_display_name, chat_title, message_ts, created_at, "
    "pattern, snippet, raw_text"
)


def make_lead(niche_id: int, **overrides: Any) -> NewLead:
    return new_lead(niche_id, **overrides)


async def open_seeded(tmp_path: Path):
    conn = await store.open_writer(tmp_path / DB_FILENAME)
    niche_id = await seed_basic(conn)
    return conn, niche_id


async def pragma(conn, name: str) -> Any:
    return (await fetch_all(conn, f"PRAGMA {name}"))[0][0]


async def test_open_writer_applies_the_hardened_pragmas(tmp_path):
    path = tmp_path / DB_FILENAME
    conn = await store.open_writer(path)
    try:
        assert await pragma(conn, "user_version") == SCHEMA_VERSION
        assert await pragma(conn, "foreign_keys") == 1
        assert await pragma(conn, "journal_mode") == "wal"
        assert await pragma(conn, "busy_timeout") == 5000
        assert await pragma(conn, "synchronous") == 2
        assert await pragma(conn, "secure_delete") == 1
    finally:
        await conn.close()

    plain = await open_db(tmp_path / "plain" / DB_FILENAME)
    try:
        assert await pragma(plain, "secure_delete") == 0
    finally:
        await plain.close()


async def test_first_message_creates_one_lead_and_one_claim(tmp_path):
    conn, niche_id = await open_seeded(tmp_path)
    try:
        assert (
            await store.accept_match(conn, make_lead(niche_id), cutoff=CUTOFF) == "lead"
        )

        assert await fetch_all(
            conn, "SELECT lead_id, tg_notified_at, sheets_appended_at FROM leads"
        ) == [(LEAD_ID, None, None)]
        assert await fetch_all(
            conn, "SELECT niche_id, sender_id, lead_id FROM seen_senders"
        ) == [(niche_id, 111, LEAD_ID)]
    finally:
        await conn.close()


async def test_second_message_inside_window_is_dedup_and_points_at_first_lead(tmp_path):
    conn, niche_id = await open_seeded(tmp_path)
    try:
        await store.accept_match(conn, make_lead(niche_id), cutoff=CUTOFF)
        second = make_lead(niche_id, lead_id=SECOND_ID, message_id=2)

        assert await store.accept_match(conn, second, cutoff=CUTOFF) == "dedup"

        assert await fetch_all(conn, "SELECT lead_id FROM leads") == [(LEAD_ID,)]
        assert await store.find_dedup_lead_id(conn, niche_id, 111) == LEAD_ID
        assert await store.find_dedup_lead_id(conn, niche_id, 999) is None
        assert conn.in_transaction is False
    finally:
        await conn.close()


async def test_same_message_inside_window_collides_on_the_claim_and_changes_nothing(
    tmp_path,
):
    # D-37 claims the window before it inserts the lead, so a redelivery of the same message
    # from the same sender inside the window is a claim collision ("dedup"), never a second
    # lead. Both lookups then point at the one existing lead.
    conn, niche_id = await open_seeded(tmp_path)
    try:
        await store.accept_match(conn, make_lead(niche_id), cutoff=CUTOFF)
        claims_before = await fetch_all(conn, "SELECT * FROM seen_senders")

        again = make_lead(niche_id, lead_id=SECOND_ID)
        assert await store.accept_match(conn, again, cutoff=CUTOFF) == "dedup"

        assert await fetch_all(conn, "SELECT lead_id FROM leads") == [(LEAD_ID,)]
        assert await fetch_all(conn, "SELECT * FROM seen_senders") == claims_before
        assert await store.find_dedup_lead_id(conn, niche_id, 111) == LEAD_ID
        assert await store.find_lead_id_by_message(conn, CHAT, 1, niche_id) == LEAD_ID
        assert await store.find_lead_id_by_message(conn, CHAT, 99, niche_id) is None
        assert conn.in_transaction is False
    finally:
        await conn.close()


async def test_replay_after_the_first_claim_expired_restores_the_pruned_claim(tmp_path):
    conn, niche_id = await open_seeded(tmp_path)
    try:
        await store.accept_match(conn, make_lead(niche_id), cutoff=CUTOFF)
        claims_before = await fetch_all(conn, "SELECT * FROM seen_senders")

        again = make_lead(
            niche_id, lead_id=SECOND_ID, created_at="2026-11-30T10:00:00.000Z"
        )
        outcome = await store.accept_match(conn, again, cutoff=CUTOFF_AFTER_CLAIM)

        assert outcome == "replay"
        assert await fetch_all(conn, "SELECT lead_id FROM leads") == [(LEAD_ID,)]
        # The prune ran inside the transaction that the replay rolled back.
        assert await fetch_all(conn, "SELECT * FROM seen_senders") == claims_before
        assert await store.find_lead_id_by_message(conn, CHAT, 1, niche_id) == LEAD_ID
        assert conn.in_transaction is False
    finally:
        await conn.close()


async def test_dedup_key_is_the_numeric_sender_id_not_the_username(tmp_path):
    conn, niche_id = await open_seeded(tmp_path)
    try:
        await store.accept_match(conn, make_lead(niche_id), cutoff=CUTOFF)
        renamed = make_lead(
            niche_id, lead_id=SECOND_ID, message_id=2, sender_username="ann_new"
        )

        assert await store.accept_match(conn, renamed, cutoff=CUTOFF) == "dedup"
        assert await fetch_all(conn, "SELECT COUNT(*) FROM leads") == [(1,)]
    finally:
        await conn.close()


async def test_same_sender_in_another_niche_gets_its_own_lead(tmp_path):
    conn, niche_id = await open_seeded(tmp_path)
    try:
        other_niche = await add_niche(conn, "legal")
        await store.accept_match(conn, make_lead(niche_id), cutoff=CUTOFF)
        other = make_lead(other_niche, lead_id=SECOND_ID)

        assert await store.accept_match(conn, other, cutoff=CUTOFF) == "lead"
        assert await fetch_all(conn, "SELECT COUNT(*) FROM seen_senders") == [(2,)]
    finally:
        await conn.close()


async def test_claim_exactly_at_the_cutoff_still_suppresses(tmp_path):
    conn, niche_id = await open_seeded(tmp_path)
    try:
        await store.accept_match(conn, make_lead(niche_id), cutoff=CUTOFF)
        second = make_lead(niche_id, lead_id=SECOND_ID, message_id=2)

        assert await store.accept_match(conn, second, cutoff=CREATED_AT) == "dedup"
    finally:
        await conn.close()


async def test_claim_one_millisecond_older_than_the_cutoff_is_pruned(tmp_path):
    conn, niche_id = await open_seeded(tmp_path)
    try:
        await store.accept_match(conn, make_lead(niche_id), cutoff=CUTOFF)
        second = make_lead(
            niche_id,
            lead_id=SECOND_ID,
            message_id=2,
            created_at="2026-11-30T10:00:00.000Z",
        )

        assert (
            await store.accept_match(conn, second, cutoff=CUTOFF_AFTER_CLAIM) == "lead"
        )
        assert await fetch_all(conn, "SELECT COUNT(*) FROM leads") == [(2,)]
        assert await fetch_all(conn, "SELECT lead_id FROM seen_senders") == [
            (SECOND_ID,)
        ]
    finally:
        await conn.close()


async def test_not_null_violation_raises_and_rolls_back_the_claim(tmp_path):
    conn, niche_id = await open_seeded(tmp_path)
    try:
        broken = make_lead(niche_id, chat_title=None)

        with pytest.raises(sqlite3.IntegrityError, match="chat_title"):
            await store.accept_match(conn, broken, cutoff=CUTOFF)

        assert await fetch_all(conn, "SELECT COUNT(*) FROM seen_senders") == [(0,)]
        assert await fetch_all(conn, "SELECT COUNT(*) FROM leads") == [(0,)]
        assert conn.in_transaction is False

        valid = make_lead(niche_id, lead_id=SECOND_ID)
        assert await store.accept_match(conn, valid, cutoff=CUTOFF) == "lead"
    finally:
        await conn.close()


async def test_missing_niche_raises_and_leaves_no_claim_or_open_transaction(tmp_path):
    conn, niche_id = await open_seeded(tmp_path)
    try:
        orphan = make_lead(niche_id + 1000)

        with pytest.raises(sqlite3.IntegrityError):
            await store.accept_match(conn, orphan, cutoff=CUTOFF)

        assert await fetch_all(conn, "SELECT COUNT(*) FROM seen_senders") == [(0,)]
        assert await fetch_all(conn, "SELECT COUNT(*) FROM leads") == [(0,)]
        assert conn.in_transaction is False
    finally:
        await conn.close()


async def test_two_connections_racing_one_sender_produce_one_lead_and_one_dedup(
    tmp_path,
):
    path = tmp_path / DB_FILENAME
    first = await store.open_writer(path)
    second = None
    try:
        niche_id = await seed_basic(first)
        second = await store.open_writer(path)

        outcomes = await asyncio.gather(
            store.accept_match(first, make_lead(niche_id, message_id=1), cutoff=CUTOFF),
            store.accept_match(
                second,
                make_lead(niche_id, lead_id=SECOND_ID, message_id=2),
                cutoff=CUTOFF,
            ),
        )

        assert sorted(outcomes) == ["dedup", "lead"]
        assert await fetch_all(first, "SELECT COUNT(*) FROM leads") == [(1,)]
        assert await fetch_all(first, "SELECT COUNT(*) FROM seen_senders") == [(1,)]
    finally:
        await first.close()
        if second is not None:
            await second.close()


async def test_insert_audit_writes_every_column_in_its_own_transaction(tmp_path):
    conn, niche_id = await open_seeded(tmp_path)
    try:
        await store.insert_audit(
            conn,
            created_at=CREATED_AT,
            event_type="dedup_suppressed",
            chat_id=CHAT,
            message_id=7,
            niche_id=niche_id,
            rule_id=3,
            rule_type="keyword",
            sender_id=111,
            lead_id=LEAD_ID,
            details="{}",
        )
        await store.insert_audit(
            conn,
            created_at=CREATED_AT,
            event_type="hygiene_filtered",
            chat_id=CHAT,
            message_id=8,
            niche_id=None,
            rule_id=None,
            rule_type=None,
            sender_id=None,
            lead_id=None,
            details='{"reason":"own"}',
        )

        rows = await fetch_all(
            conn,
            "SELECT created_at, event_type, chat_id, message_id, niche_id, rule_id, "
            "rule_type, sender_id, lead_id, details FROM match_audit ORDER BY id",
        )
        assert rows == [
            (
                CREATED_AT,
                "dedup_suppressed",
                CHAT,
                7,
                niche_id,
                3,
                "keyword",
                111,
                LEAD_ID,
                "{}",
            ),
            (
                CREATED_AT,
                "hygiene_filtered",
                CHAT,
                8,
                None,
                None,
                None,
                None,
                None,
                '{"reason":"own"}',
            ),
        ]
        assert conn.in_transaction is False
    finally:
        await conn.close()


async def test_insert_audit_with_an_invalid_event_type_raises_and_closes_the_transaction(
    tmp_path,
):
    conn, _ = await open_seeded(tmp_path)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            await store.insert_audit(
                conn,
                created_at=CREATED_AT,
                event_type="not_an_event",
                chat_id=CHAT,
                message_id=1,
                niche_id=None,
                rule_id=None,
                rule_type=None,
                sender_id=None,
                lead_id=None,
                details=None,
            )

        assert conn.in_transaction is False
        assert await fetch_all(conn, "SELECT COUNT(*) FROM match_audit") == [(0,)]
    finally:
        await conn.close()


async def test_upsert_heartbeat_inserts_then_replaces_the_row(tmp_path):
    conn, _ = await open_seeded(tmp_path)
    try:
        await store.upsert_heartbeat(conn, CHAT, "2026-11-29T10:00:00.000Z", 10)
        await store.upsert_heartbeat(conn, CHAT, "2026-11-29T10:05:00.000Z", 11)

        assert await fetch_all(
            conn,
            "SELECT chat_id, last_message_at, last_message_id FROM chat_heartbeats",
        ) == [(CHAT, "2026-11-29T10:05:00.000Z", 11)]
        assert conn.in_transaction is False
    finally:
        await conn.close()


async def test_heartbeat_written_after_a_replay_is_kept(tmp_path):
    conn, niche_id = await open_seeded(tmp_path)
    try:
        await store.accept_match(conn, make_lead(niche_id), cutoff=CUTOFF)
        replay = make_lead(
            niche_id, lead_id=SECOND_ID, created_at="2026-11-30T10:00:00.000Z"
        )
        assert (
            await store.accept_match(conn, replay, cutoff=CUTOFF_AFTER_CLAIM)
            == "replay"
        )

        await store.upsert_heartbeat(conn, CHAT, "2026-11-29T10:06:00.000Z", 1)

        assert await fetch_all(conn, "SELECT last_message_id FROM chat_heartbeats") == [
            (1,)
        ]
    finally:
        await conn.close()


async def test_heartbeat_for_an_unknown_chat_raises_and_leaves_no_transaction(tmp_path):
    conn, _ = await open_seeded(tmp_path)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            await store.upsert_heartbeat(conn, -999, "2026-11-29T10:00:00.000Z", 1)

        assert conn.in_transaction is False
        assert await fetch_all(conn, "SELECT COUNT(*) FROM chat_heartbeats") == [(0,)]
    finally:
        await conn.close()


def _store_tree() -> ast.Module:
    source = Path(store.__file__).read_text(encoding="utf-8")
    return ast.parse(source)


def test_store_has_no_blanket_conflict_statement():
    sql_strings = [
        node.value
        for node in ast.walk(_store_tree())
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and re.match(
            r"\s*(INSERT|UPDATE|DELETE|SELECT|PRAGMA|BEGIN)\b",
            node.value,
            re.IGNORECASE,
        )
    ]
    assert sql_strings, "expected to find SQL string constants in store.py"
    for sql in sql_strings:
        assert not re.search(r"\bOR\s+(IGNORE|REPLACE)\b", sql, re.IGNORECASE), sql
        assert not re.search(r"ON\s+CONFLICT\s+DO\b", sql, re.IGNORECASE), sql


def test_store_never_builds_sql_from_strings():
    calls = [
        node
        for node in ast.walk(_store_tree())
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "execute"
    ]
    assert calls, "expected execute calls in store.py"
    for call in calls:
        statement = call.args[0]
        assert not isinstance(statement, ast.JoinedStr), ast.dump(statement)
        assert not isinstance(statement, ast.BinOp), ast.dump(statement)
        assert not (
            isinstance(statement, ast.Call)
            and isinstance(statement.func, ast.Attribute)
            and statement.func.attr == "format"
        ), ast.dump(statement)
