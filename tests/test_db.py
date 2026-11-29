"""Database contract (D-03, D-04): migrations, WAL, allowlist row semantics."""

from __future__ import annotations

import asyncio
import sqlite3

import pytest

from shaitan.db import (
    DB_FILENAME,
    MIGRATIONS,
    SCHEMA_VERSION,
    SchemaTooNewError,
    add_chat,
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

    assert list(cols) == ["id", "title", "username", "added_at"]
    # row = (cid, name, type, notnull, dflt_value, pk)
    assert cols["id"][2] == "INTEGER" and cols["id"][5] == 1
    assert cols["title"][3] == 0
    assert cols["username"][3] == 0
    assert cols["added_at"][2] == "TEXT" and cols["added_at"][3] == 1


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
