"""Database contract (D-03, D-04): migrations, WAL, allowlist row semantics."""

from __future__ import annotations

import asyncio
import dataclasses
import re
import sqlite3

import aiosqlite
import pytest

import shaitan.db
from shaitan.db import (
    DB_FILENAME,
    MIGRATIONS,
    SCHEMA_VERSION,
    Chat,
    SchemaTooNewError,
    add_chat,
    add_niche,
    list_chats,
    load_allowlist,
    migrate,
    open_db,
)


async def _scalar(conn, sql: str):
    async with conn.execute(sql) as cur:
        row = await cur.fetchone()
    return row[0]


def test_contract_constants():
    assert DB_FILENAME == "shaitan.db"
    assert SCHEMA_VERSION == len(MIGRATIONS) >= 3


async def test_fresh_db_is_stamped_with_schema_version(tmp_path):
    conn = await open_db(tmp_path / "state" / DB_FILENAME)  # parent dir is created
    try:
        assert await _scalar(conn, "PRAGMA user_version") == SCHEMA_VERSION
    finally:
        await conn.close()


async def test_reopen_keeps_version_and_rows(tmp_path):
    path = tmp_path / DB_FILENAME
    conn = await open_db(path)
    await add_chat(conn, -1001, "One")
    await conn.close()

    conn = await open_db(path)
    try:
        assert await _scalar(conn, "PRAGMA user_version") == SCHEMA_VERSION
        assert [c.id for c in await list_chats(conn)] == [-1001]
        assert await migrate(conn) == SCHEMA_VERSION  # re-running is a no-op
    finally:
        await conn.close()


async def test_journal_mode_is_wal(tmp_path):
    conn = await open_db(tmp_path / DB_FILENAME)
    try:
        assert (await _scalar(conn, "PRAGMA journal_mode")).lower() == "wal"
    finally:
        await conn.close()


async def test_foreign_keys_on_and_busy_timeout_set(tmp_path):
    conn = await open_db(tmp_path / DB_FILENAME)
    try:
        assert await _scalar(conn, "PRAGMA foreign_keys") == 1
        assert await _scalar(conn, "PRAGMA busy_timeout") == 5000
    finally:
        await conn.close()


async def test_database_stamped_above_known_version_raises(tmp_path):
    path = tmp_path / DB_FILENAME
    conn = await open_db(path)
    await conn.close()

    raw = sqlite3.connect(path)
    raw.execute("PRAGMA user_version = 99")
    raw.commit()
    raw.close()

    with pytest.raises(SchemaTooNewError, match="99"):
        await open_db(path)

    # The refused database is left untouched and the connection did not leak a lock.
    raw = sqlite3.connect(path)
    try:
        assert raw.execute("PRAGMA user_version").fetchone()[0] == 99
    finally:
        raw.close()


async def test_chats_table_shape(tmp_path):
    conn = await open_db(tmp_path / DB_FILENAME)
    try:
        async with conn.execute("PRAGMA table_info(chats)") as cur:
            cols = {row[1]: row for row in await cur.fetchall()}
    finally:
        await conn.close()

    assert list(cols) == ["id", "title", "username", "added_at", "silence_threshold_s"]
    # row = (cid, name, type, notnull, dflt_value, pk)
    assert cols["id"][2] == "INTEGER" and cols["id"][5] == 1
    assert cols["title"][3] == 0
    assert cols["username"][3] == 0
    assert cols["added_at"][2] == "TEXT" and cols["added_at"][3] == 1
    assert cols["silence_threshold_s"][2] == "INTEGER" and cols["silence_threshold_s"][3] == 0


async def test_add_chat_twice_keeps_original_added_at(tmp_path):
    conn = await open_db(tmp_path / DB_FILENAME)
    try:
        await add_chat(conn, -1001234567890, "Old", "oldname")
        first = (await list_chats(conn))[0]

        await asyncio.sleep(0.01)  # millisecond timestamps must differ if re-stamped
        await add_chat(conn, -1001234567890, "New", None)
        chats = await list_chats(conn)
    finally:
        await conn.close()

    assert len(chats) == 1
    again = chats[0]
    assert again.added_at == first.added_at
    assert again.title == "New"
    assert again.username is None  # add_chat itself overwrites; the CLI preserves omissions
    assert first.added_at.endswith("Z")


async def test_load_allowlist_is_keyed_by_marked_id(tmp_path):
    conn = await open_db(tmp_path / DB_FILENAME)
    try:
        await add_chat(conn, -1002, "B")
        await add_chat(conn, -1001, "A")
        allowlist = await load_allowlist(conn)
    finally:
        await conn.close()

    assert set(allowlist) == {-1001, -1002}
    assert allowlist[-1001].title == "A"
    assert -5 not in allowlist


# --- migration v3: lead storage (D-35, D-45) -------------------------------------------

V3_COLUMNS = {
    "leads": [
        "lead_id", "niche_id", "rule_id", "rule_type", "chat_id", "message_id",
        "sender_id", "sender_username", "sender_display_name", "chat_title",
        "message_ts", "created_at", "pattern", "snippet", "raw_text",
        "raw_text_purged_at", "tg_notified_at", "tg_notify_attempts",
        "sheets_appended_at", "sheets_attempts",
    ],
    "seen_senders": ["niche_id", "sender_id", "first_seen_at", "lead_id"],
    "match_audit": [
        "id", "created_at", "event_type", "chat_id", "message_id", "niche_id",
        "rule_id", "rule_type", "sender_id", "lead_id", "details",
    ],
    "chat_heartbeats": ["chat_id", "last_message_at", "last_message_id"],
}  # fmt: skip
V4_LEAD_COLUMNS = [
    "tg_message_id", "tg_delivery", "tg_last_error", "tg_failed_at", "tg_maybe_sent",
]  # fmt: skip
V3_INDEXES = {
    "idx_leads_outbox_tg": "leads",
    "idx_leads_outbox_sheets": "leads",
    "idx_leads_raw_purge": "leads",
    "idx_seen_senders_first_seen": "seen_senders",
    "idx_match_audit_created": "match_audit",
}
AUDIT_EVENT_TYPES = (
    "hygiene_filtered",
    "dedup_suppressed",
    "vetoed",
    "skipped_regex",
    "edit_seen",
    "delete_seen",
)
TS = "2026-11-29T10:00:00.000Z"
LEAD_A = "01938e6a-0000-7000-8000-00000000000a"
LEAD_B = "01938e6a-0000-7000-8000-00000000000b"


async def _rows(conn, sql: str, params: tuple = ()) -> list[tuple]:
    async with conn.execute(sql, params) as cur:
        return [tuple(r) for r in await cur.fetchall()]


async def _insert_lead(conn, niche_id: int, **overrides) -> None:
    values = {
        "lead_id": LEAD_A,
        "niche_id": niche_id,
        "rule_id": 1,
        "rule_type": "keyword",
        "chat_id": -1001,
        "message_id": 1,
        "sender_id": 111,
        "sender_username": None,
        "sender_display_name": "Ann",
        "chat_title": "Chat",
        "message_ts": TS,
        "created_at": TS,
        "pattern": "ремонт",
        "snippet": "ремонт",
        "raw_text": "Ремонт",
    }
    values.update(overrides)
    columns = ", ".join(values)
    marks = ", ".join("?" for _ in values)
    await conn.execute(
        f"INSERT INTO leads ({columns}) VALUES ({marks})", tuple(values.values())
    )


async def _insert_audit(conn, event_type: str, rule_type: str | None = None) -> None:
    await conn.execute(
        "INSERT INTO match_audit (created_at, event_type, rule_type) VALUES (?, ?, ?)",
        (TS, event_type, rule_type),
    )


@pytest.fixture
async def v3conn(tmp_path):
    """A migrated database holding one chat (-1001) and one niche; yields (conn, niche_id)."""
    conn = await open_db(tmp_path / DB_FILENAME)
    try:
        await add_chat(conn, -1001, "Chat")
        yield conn, await add_niche(conn, "repair")
    finally:
        await conn.close()


async def test_v3_tables_have_the_d35_columns_in_order(v3conn):
    conn, _ = v3conn
    for table, expected in V3_COLUMNS.items():
        if table == "leads":  # the v4 migration appends its columns after the v3 ones
            expected = [*expected, *V4_LEAD_COLUMNS]
        info = await _rows(conn, f"PRAGMA table_info({table})")
        assert [row[1] for row in info] == expected, table


async def test_v3_named_indexes_exist_and_the_leads_ones_are_partial(v3conn):
    conn, _ = v3conn
    rows = await _rows(
        conn, "SELECT name, tbl_name, sql FROM sqlite_master WHERE type = 'index'"
    )
    found = {name: (table, sql) for name, table, sql in rows}
    for name, table in V3_INDEXES.items():
        assert found[name][0] == table
    for name in ("idx_leads_outbox_tg", "idx_leads_outbox_sheets", "idx_leads_raw_purge"):
        assert " WHERE " in found[name][1]
    for name in ("idx_seen_senders_first_seen", "idx_match_audit_created"):
        assert " WHERE " not in found[name][1]


async def test_v3_seen_senders_lead_id_foreign_key_is_deferred_in_the_stored_sql(v3conn):
    conn, _ = v3conn
    rows = await _rows(conn, "SELECT sql FROM sqlite_master WHERE name = 'seen_senders'")
    assert "DEFERRABLE INITIALLY DEFERRED" in rows[0][0]
    # Only that one foreign key is deferred; the leads keys stay immediate.
    leads_sql = (await _rows(conn, "SELECT sql FROM sqlite_master WHERE name = 'leads'"))[0][0]
    assert "DEFERRABLE" not in leads_sql


async def test_v3_claim_may_precede_its_lead_inside_one_transaction(v3conn):
    conn, niche_id = v3conn
    await conn.execute("BEGIN")
    await conn.execute(
        "INSERT INTO seen_senders (niche_id, sender_id, first_seen_at, lead_id) "
        "VALUES (?, ?, ?, ?)",
        (niche_id, 111, TS, LEAD_A),
    )
    await _insert_lead(conn, niche_id)
    await conn.commit()

    assert await _rows(conn, "SELECT lead_id FROM seen_senders") == [(LEAD_A,)]
    assert await _rows(conn, "SELECT lead_id FROM leads") == [(LEAD_A,)]


async def test_v3_commit_without_the_referenced_lead_fails(v3conn):
    conn, niche_id = v3conn
    await conn.execute("BEGIN")
    await conn.execute(
        "INSERT INTO seen_senders (niche_id, sender_id, first_seen_at, lead_id) "
        "VALUES (?, ?, ?, ?)",
        (niche_id, 111, TS, LEAD_A),
    )
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        await conn.commit()
    await conn.rollback()

    assert await _rows(conn, "SELECT COUNT(*) FROM seen_senders") == [(0,)]


async def test_v3_leads_unique_chat_message_niche(v3conn):
    conn, niche_id = v3conn
    await _insert_lead(conn, niche_id)
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        await _insert_lead(conn, niche_id, lead_id=LEAD_B)
    await conn.rollback()


async def test_v3_leads_same_message_in_another_niche_is_allowed(v3conn):
    conn, niche_id = v3conn
    other = await add_niche(conn, "other")
    await _insert_lead(conn, niche_id)
    await _insert_lead(conn, other, lead_id=LEAD_B)
    await conn.commit()

    assert await _rows(conn, "SELECT COUNT(*) FROM leads") == [(2,)]


async def test_v3_leads_chat_title_is_not_null(v3conn):
    conn, niche_id = v3conn
    with pytest.raises(sqlite3.IntegrityError, match="NOT NULL"):
        await _insert_lead(conn, niche_id, chat_title=None)
    await conn.rollback()


@pytest.mark.parametrize("rule_type", ["keyword", "phrase", "regex"])
async def test_v3_leads_accept_the_three_rule_types(v3conn, rule_type):
    conn, niche_id = v3conn
    await _insert_lead(conn, niche_id, rule_type=rule_type)
    await conn.commit()

    assert await _rows(conn, "SELECT rule_type FROM leads") == [(rule_type,)]


async def test_v3_leads_rule_type_outside_the_list_is_refused(v3conn):
    conn, niche_id = v3conn
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        await _insert_lead(conn, niche_id, rule_type="stopword")
    await conn.rollback()


@pytest.mark.parametrize("event_type", AUDIT_EVENT_TYPES)
async def test_v3_match_audit_accepts_every_event_type_with_null_rule_type(
    v3conn, event_type
):
    conn, _ = v3conn
    await _insert_audit(conn, event_type)
    await conn.commit()

    assert await _rows(conn, "SELECT event_type, rule_type FROM match_audit") == [
        (event_type, None)
    ]


async def test_v3_match_audit_event_type_outside_the_list_is_refused(v3conn):
    conn, _ = v3conn
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        await _insert_audit(conn, "lead_created")
    await conn.rollback()


async def test_v3_match_audit_rule_type_outside_the_list_is_refused(v3conn):
    conn, _ = v3conn
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        await _insert_audit(conn, "vetoed", rule_type="stopword")
    await conn.rollback()


async def test_v3_match_audit_stored_check_lists_exactly_the_six_event_types(v3conn):
    conn, _ = v3conn
    sql = (await _rows(conn, "SELECT sql FROM sqlite_master WHERE name = 'match_audit'"))[0][0]
    listed = re.search(r"event_type IN \(([^)]*)\)", sql)
    assert listed is not None
    assert tuple(re.findall(r"'([a-z_]+)'", listed.group(1))) == AUDIT_EVENT_TYPES


async def test_v3_deleting_a_chat_that_a_lead_references_is_restricted(v3conn):
    conn, niche_id = v3conn
    await _insert_lead(conn, niche_id)
    await conn.commit()

    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        await conn.execute("DELETE FROM chats WHERE id = ?", (-1001,))
    await conn.rollback()

    assert await _rows(conn, "SELECT COUNT(*) FROM chats") == [(1,)]


async def test_v3_deleting_a_niche_that_a_lead_references_is_restricted(v3conn):
    conn, niche_id = v3conn
    await _insert_lead(conn, niche_id)
    await conn.commit()

    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        await conn.execute("DELETE FROM niches WHERE id = ?", (niche_id,))
    await conn.rollback()

    assert await _rows(conn, "SELECT COUNT(*) FROM niches") == [(1,)]


async def test_v3_deleting_a_chat_cascades_its_heartbeat_away(v3conn):
    conn, _ = v3conn
    await conn.execute(
        "INSERT INTO chat_heartbeats (chat_id, last_message_at, last_message_id) "
        "VALUES (?, ?, ?)",
        (-1001, TS, 7),
    )
    await conn.commit()

    await conn.execute("DELETE FROM chats WHERE id = ?", (-1001,))
    await conn.commit()

    assert await _rows(conn, "SELECT COUNT(*) FROM chat_heartbeats") == [(0,)]


async def test_v3_match_audit_survives_chat_and_niche_removal(v3conn):
    conn, niche_id = v3conn
    await conn.execute(
        "INSERT INTO match_audit (created_at, event_type, chat_id, niche_id) "
        "VALUES (?, ?, ?, ?)",
        (TS, "vetoed", -1001, niche_id),
    )
    await conn.commit()

    await conn.execute("DELETE FROM chats WHERE id = ?", (-1001,))
    await conn.execute("DELETE FROM niches WHERE id = ?", (niche_id,))
    await conn.commit()

    assert await _rows(conn, "SELECT chat_id, niche_id FROM match_audit") == [
        (-1001, niche_id)
    ]


def _build_v2_file(path) -> None:
    raw = sqlite3.connect(path)
    try:
        raw.executescript(MIGRATIONS[0])
        raw.executescript(MIGRATIONS[1])
        raw.execute("PRAGMA user_version = 2")
        raw.execute(
            "INSERT INTO chats (id, title, username, added_at) VALUES (?, ?, ?, ?)",
            (-1001, "Old", "old", TS),
        )
        raw.execute("INSERT INTO niches (name, created_at) VALUES (?, ?)", ("repair", TS))
        raw.commit()
    finally:
        raw.close()


async def test_v3_upgrade_from_version_2_keeps_rows_and_adds_the_lead_tables(tmp_path):
    path = tmp_path / DB_FILENAME
    _build_v2_file(path)

    conn = await open_db(path)
    try:
        assert await _scalar(conn, "PRAGMA user_version") == SCHEMA_VERSION
        assert await _rows(conn, "SELECT id, title FROM chats") == [(-1001, "Old")]
        assert await _rows(conn, "SELECT name FROM niches") == [("repair",)]
        table_rows = await _rows(conn, "SELECT name FROM sqlite_master WHERE type = 'table'")
        assert set(V3_COLUMNS) <= {name for (name,) in table_rows}
        assert await migrate(conn) == SCHEMA_VERSION  # re-running is a no-op
        assert await _rows(conn, "SELECT COUNT(*) FROM chats") == [(1,)]
    finally:
        await conn.close()


async def test_v3_failing_script_rolls_back_and_leaves_version_2(tmp_path, monkeypatch):
    path = tmp_path / DB_FILENAME
    _build_v2_file(path)
    broken = (*MIGRATIONS[:2], MIGRATIONS[2] + "\nTHIS IS NOT SQL;\n")
    monkeypatch.setattr(shaitan.db, "MIGRATIONS", broken)

    async with aiosqlite.connect(path) as bare:
        with pytest.raises(sqlite3.OperationalError):
            await migrate(bare)

    raw = sqlite3.connect(path)
    try:
        assert raw.execute("PRAGMA user_version").fetchone()[0] == 2
        names = {r[0] for r in raw.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    finally:
        raw.close()
    assert not (set(V3_COLUMNS) & names)


# --- migration v4: notifier delivery state (D-84, D-92, D-104) -------------------------

V4_TABLE_COLUMNS = {
    "chat_message_counts": ["chat_id", "hour_utc", "messages"],
    "silence_alerts": ["chat_id", "silent_since", "alerted_at", "last_reminded_at"],
    "service_state": ["key", "value"],
}
LEAD_C = "01938e6a-0000-7000-8000-00000000000c"


def test_v4_schema_version_matches_the_migration_count():
    assert SCHEMA_VERSION == len(MIGRATIONS) == 4


async def test_v4_user_version_is_4_after_migration(v3conn):
    conn, _ = v3conn
    assert await _scalar(conn, "PRAGMA user_version") == 4


async def test_v4_new_tables_have_the_d84_columns_and_no_foreign_keys(v3conn):
    conn, _ = v3conn
    for table, expected in V4_TABLE_COLUMNS.items():
        info = await _rows(conn, f"PRAGMA table_info({table})")
        assert [row[1] for row in info] == expected, table
        assert await _rows(conn, f"PRAGMA foreign_key_list({table})") == [], table


async def test_v4_tg_delivery_accepts_card_summary_and_null_and_refuses_other_values(v3conn):
    conn, niche_id = v3conn
    for index, value in enumerate(("card", "summary", None)):
        lead_id = f"01938e6a-0000-7000-8000-0000000001{index:02d}"
        await _insert_lead(
            conn, niche_id, lead_id=lead_id, message_id=10 + index, tg_delivery=value
        )
    await conn.commit()
    assert await _rows(conn, "SELECT tg_delivery FROM leads ORDER BY message_id") == [
        ("card",),
        ("summary",),
        (None,),
    ]

    with pytest.raises(sqlite3.IntegrityError):
        await _insert_lead(conn, niche_id, lead_id=LEAD_C, message_id=99, tg_delivery="bogus")
    await conn.rollback()


async def test_v4_tg_maybe_sent_is_not_null_and_defaults_to_zero(v3conn):
    conn, niche_id = v3conn
    info = await _rows(conn, "PRAGMA table_info(leads)")
    column = next(row for row in info if row[1] == "tg_maybe_sent")
    assert column[2] == "INTEGER" and column[3] == 1 and column[4] == "0"

    await _insert_lead(conn, niche_id)
    await conn.commit()
    assert await _rows(conn, "SELECT tg_maybe_sent, tg_message_id FROM leads") == [(0, None)]


def _build_v3_file(path) -> None:
    raw = sqlite3.connect(path)
    try:
        for script in MIGRATIONS[:3]:
            raw.executescript(script)
        raw.execute("PRAGMA user_version = 3")
        raw.execute(
            "INSERT INTO chats (id, title, username, added_at) VALUES (?, ?, ?, ?)",
            (-1001, "Old", "old", TS),
        )
        raw.execute("INSERT INTO niches (name, created_at) VALUES (?, ?)", ("repair", TS))
        raw.execute(
            "INSERT INTO leads (lead_id, niche_id, rule_id, rule_type, chat_id, message_id, "
            "sender_id, sender_display_name, chat_title, message_ts, created_at, pattern, "
            "snippet, raw_text) VALUES (?, 1, 1, 'keyword', -1001, 1, 111, 'Ann', 'Old', ?, ?, "
            "'ремонт', 'ремонт', 'Ремонт')",
            (LEAD_A, TS, TS),
        )
        raw.commit()
    finally:
        raw.close()


async def test_v4_upgrade_from_version_3_keeps_the_lead_row_and_gains_the_columns(tmp_path):
    path = tmp_path / DB_FILENAME
    _build_v3_file(path)

    conn = await open_db(path)
    try:
        assert await _scalar(conn, "PRAGMA user_version") == SCHEMA_VERSION
        assert await _rows(
            conn,
            "SELECT lead_id, tg_message_id, tg_delivery, tg_last_error, tg_failed_at, "
            "tg_maybe_sent FROM leads",
        ) == [(LEAD_A, None, None, None, None, 0)]
        assert await _rows(conn, "SELECT id, silence_threshold_s FROM chats") == [(-1001, None)]
        table_rows = await _rows(conn, "SELECT name FROM sqlite_master WHERE type = 'table'")
        assert set(V4_TABLE_COLUMNS) <= {name for (name,) in table_rows}
        assert await migrate(conn) == SCHEMA_VERSION  # re-running is a no-op
    finally:
        await conn.close()


async def test_v4_failing_script_rolls_back_and_leaves_version_3(tmp_path, monkeypatch):
    path = tmp_path / DB_FILENAME
    _build_v3_file(path)
    broken = (*MIGRATIONS[:3], MIGRATIONS[3] + "\nTHIS IS NOT SQL;\n")
    monkeypatch.setattr(shaitan.db, "MIGRATIONS", broken)

    async with aiosqlite.connect(path) as bare:
        with pytest.raises(sqlite3.OperationalError):
            await migrate(bare)

    raw = sqlite3.connect(path)
    try:
        assert raw.execute("PRAGMA user_version").fetchone()[0] == 3
        names = {r[0] for r in raw.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        lead_columns = [r[1] for r in raw.execute("PRAGMA table_info(leads)")]
        chat_columns = [r[1] for r in raw.execute("PRAGMA table_info(chats)")]
    finally:
        raw.close()
    assert not (set(V4_TABLE_COLUMNS) & names)
    assert lead_columns == V3_COLUMNS["leads"]
    assert "silence_threshold_s" not in chat_columns


def test_v4_chat_carries_silence_threshold_s_as_its_last_field_defaulting_to_none():
    names = [f.name for f in dataclasses.fields(Chat)]
    assert names[-1] == "silence_threshold_s"
    assert Chat(id=1, title=None, username=None, added_at="x").silence_threshold_s is None


async def test_v4_add_chat_re_add_keeps_a_previously_set_silence_threshold(tmp_path):
    conn = await open_db(tmp_path / DB_FILENAME)
    try:
        await add_chat(conn, -1001, "Old", "old")
        assert (await list_chats(conn))[0].silence_threshold_s is None
        await conn.execute("UPDATE chats SET silence_threshold_s = 900 WHERE id = -1001")
        await conn.commit()

        await add_chat(conn, -1001, "New", None)
        chats = await list_chats(conn)
    finally:
        await conn.close()

    assert [(c.title, c.silence_threshold_s) for c in chats] == [("New", 900)]
