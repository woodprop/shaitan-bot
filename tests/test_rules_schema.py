"""Rule-table schema contract (D-23 as amended by A3): shapes, CHECKs, UNIQUE, cascades, upgrade."""

from __future__ import annotations

import sqlite3

import aiosqlite
import pytest

import shaitan.db
from shaitan.db import (
    DB_FILENAME,
    MIGRATIONS,
    SCHEMA_VERSION,
    add_chat,
    migrate,
    open_db,
)

TS = "2026-11-26T00:00:00.000Z"
RULE_TABLES = ("niches", "chat_niches", "keywords", "stopwords", "regexes")


async def _exec(conn, sql: str, params: tuple = ()) -> int:
    """Execute one statement, commit, and return the last row id."""
    cur = await conn.execute(sql, params)
    await conn.commit()
    return cur.lastrowid


async def _rows(conn, sql: str, params: tuple = ()) -> list[tuple]:
    async with conn.execute(sql, params) as cur:
        return [tuple(r) for r in await cur.fetchall()]


async def _count(conn, table: str) -> int:
    return (await _rows(conn, f"SELECT COUNT(*) FROM {table}"))[0][0]


async def _niche(conn, name: str) -> int:
    return await _exec(conn, "INSERT INTO niches (name, created_at) VALUES (?, ?)", (name, TS))


async def _keyword(conn, niche_id, norm="ремонт", is_prefix=0, is_phrase=0) -> int:
    return await _exec(
        conn,
        "INSERT INTO keywords (niche_id, pattern_raw, pattern_normalized, is_prefix, is_phrase,"
        " created_at) VALUES (?, ?, ?, ?, ?, ?)",
        (niche_id, norm, norm, is_prefix, is_phrase, TS),
    )


async def _stop(conn, scope, niche_id, norm="бесплатно", is_prefix=0, is_phrase=0) -> int:
    return await _exec(
        conn,
        "INSERT INTO stopwords (scope, niche_id, pattern_raw, pattern_normalized, is_prefix,"
        " is_phrase, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (scope, niche_id, norm, norm, is_prefix, is_phrase, TS),
    )


async def _regex(conn, niche_id, pattern=r"\bремонт\b") -> int:
    return await _exec(
        conn,
        "INSERT INTO regexes (niche_id, pattern, created_at) VALUES (?, ?, ?)",
        (niche_id, pattern, TS),
    )


async def _link(conn, chat_id, niche_id) -> None:
    await _exec(
        conn, "INSERT INTO chat_niches (chat_id, niche_id) VALUES (?, ?)", (chat_id, niche_id)
    )


@pytest.fixture
async def conn(tmp_path):
    c = await open_db(tmp_path / DB_FILENAME)
    try:
        yield c
    finally:
        await c.close()


async def test_one_row_path_through_every_rule_table(tmp_path):
    c = await open_db(tmp_path / DB_FILENAME)
    try:
        await add_chat(c, -1001, "Chat One", "chatone")
        niche = await _niche(c, "repair")
        await _link(c, -1001, niche)
        await _exec(
            c,
            "INSERT INTO keywords (niche_id, pattern_raw, pattern_normalized, is_prefix,"
            " is_phrase, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (niche, "ремонт*", "ремонт", 1, 0, TS),
        )
        await _stop(c, "global", None, "спам")
        await _stop(c, "niche", niche, "бесплатно")
        await _regex(c, niche)

        joined = await _rows(
            c,
            "SELECT cn.chat_id, n.name, k.pattern_raw, k.pattern_normalized, k.is_prefix,"
            " k.is_phrase FROM chat_niches cn JOIN niches n ON n.id = cn.niche_id"
            " JOIN keywords k ON k.niche_id = n.id",
        )
        assert joined == [(-1001, "repair", "ремонт*", "ремонт", 1, 0)]
        assert await _rows(
            c, "SELECT scope, niche_id, pattern_normalized FROM stopwords ORDER BY id"
        ) == [("global", None, "спам"), ("niche", niche, "бесплатно")]
        assert await _rows(c, "SELECT niche_id, pattern FROM regexes") == [
            (niche, r"\bремонт\b")
        ]
        assert (await _rows(c, "PRAGMA user_version"))[0][0] == SCHEMA_VERSION
    finally:
        await c.close()


EXPECTED_COLUMNS = {
    "niches": [("id", 0), ("name", 1), ("created_at", 1)],
    "chat_niches": [("chat_id", 1), ("niche_id", 1)],
    "keywords": [
        ("id", 0),
        ("niche_id", 1),
        ("pattern_raw", 1),
        ("pattern_normalized", 1),
        ("is_prefix", 1),
        ("is_phrase", 1),
        ("created_at", 1),
    ],
    "stopwords": [
        ("id", 0),
        ("scope", 1),
        ("niche_id", 0),
        ("pattern_raw", 1),
        ("pattern_normalized", 1),
        ("is_prefix", 1),
        ("is_phrase", 1),
        ("created_at", 1),
    ],
    "regexes": [("id", 0), ("niche_id", 1), ("pattern", 1), ("created_at", 1)],
}


@pytest.mark.parametrize("table", RULE_TABLES)
async def test_table_columns_and_not_null_flags(conn, table):
    info = await _rows(conn, f"PRAGMA table_info({table})")
    assert [(r[1], r[3]) for r in info] == EXPECTED_COLUMNS[table]


async def test_keywords_constraints(conn):
    n1, n2 = await _niche(conn, "a"), await _niche(conn, "b")
    with pytest.raises(sqlite3.IntegrityError):
        await _keyword(conn, n1, "x", is_prefix=2)
    with pytest.raises(sqlite3.IntegrityError):
        await _keyword(conn, n1, "x", is_phrase=2)

    await _keyword(conn, n1, "ремонт")
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        await _keyword(conn, n1, "ремонт")
    await _keyword(conn, n1, "ремонт", is_prefix=1)  # same stem, different flag: allowed
    await _keyword(conn, n2, "ремонт")  # same pattern, other niche: allowed
    assert await _count(conn, "keywords") == 3


async def test_stopwords_check_constraints(conn):
    n1 = await _niche(conn, "a")
    with pytest.raises(sqlite3.IntegrityError):
        await _stop(conn, "other", None)
    with pytest.raises(sqlite3.IntegrityError):
        await _stop(conn, "global", n1)
    with pytest.raises(sqlite3.IntegrityError):
        await _stop(conn, "niche", None)
    with pytest.raises(sqlite3.IntegrityError):
        await _stop(conn, "global", None, is_prefix=2)
    with pytest.raises(sqlite3.IntegrityError):
        await _stop(conn, "global", None, is_phrase=2)
    assert await _count(conn, "stopwords") == 0


async def test_stopwords_partial_unique_indexes(conn):
    n1, n2 = await _niche(conn, "a"), await _niche(conn, "b")

    await _stop(conn, "global", None, "спам")
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        await _stop(conn, "global", None, "спам")  # NULL-unique defect closed (A3)
    await _stop(conn, "global", None, "спам", is_prefix=1)  # different flag: allowed

    await _stop(conn, "niche", n1, "спам")
    await _stop(conn, "niche", n2, "спам")  # same pattern, other niche: allowed
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        await _stop(conn, "niche", n1, "спам")
    # the global and the niche rows with the same pattern coexist
    assert await _count(conn, "stopwords") == 4


async def test_niche_and_regex_uniqueness(conn):
    n1, n2 = await _niche(conn, "a"), await _niche(conn, "b")
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        await _niche(conn, "a")

    await _regex(conn, n1, "x+")
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        await _regex(conn, n1, "x+")
    await _regex(conn, n2, "x+")  # same pattern, other niche: allowed
    assert await _count(conn, "regexes") == 2


async def test_foreign_keys_reject_orphans(conn):
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        await _keyword(conn, 999)
    n1 = await _niche(conn, "a")
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        await _link(conn, -777, n1)  # chat not in chats


async def test_deleting_niche_cascades_but_keeps_globals_and_chats(conn):
    await add_chat(conn, -1001, "Chat")
    n1, n2 = await _niche(conn, "a"), await _niche(conn, "b")
    for n in (n1, n2):
        await _keyword(conn, n)
        await _stop(conn, "niche", n)
        await _regex(conn, n)
        await _link(conn, -1001, n)
    await _stop(conn, "global", None, "спам")

    await _exec(conn, "DELETE FROM niches WHERE id = ?", (n1,))

    assert await _rows(conn, "SELECT niche_id FROM keywords") == [(n2,)]
    assert await _rows(conn, "SELECT niche_id FROM stopwords WHERE scope = 'niche'") == [(n2,)]
    assert await _rows(conn, "SELECT niche_id FROM regexes") == [(n2,)]
    assert await _rows(conn, "SELECT niche_id FROM chat_niches") == [(n2,)]
    assert await _rows(conn, "SELECT pattern_normalized FROM stopwords WHERE scope='global'") == [
        ("спам",)
    ]
    assert await _count(conn, "chats") == 1


async def test_deleting_chat_cascades_to_links_only(conn):
    await add_chat(conn, -1001, "Chat")
    n1 = await _niche(conn, "a")
    await _link(conn, -1001, n1)

    await _exec(conn, "DELETE FROM chats WHERE id = ?", (-1001,))

    assert await _count(conn, "chat_niches") == 0
    assert await _count(conn, "niches") == 1


def _build_v1_file(path) -> None:
    raw = sqlite3.connect(path)
    try:
        raw.executescript(MIGRATIONS[0])
        raw.execute("PRAGMA user_version = 1")
        raw.execute(
            "INSERT INTO chats (id, title, username, added_at) VALUES (?, ?, ?, ?)",
            (-1001, "Old", "old", TS),
        )
        raw.commit()
    finally:
        raw.close()


def _raw_state(path) -> tuple[int, set[str]]:
    raw = sqlite3.connect(path)
    try:
        version = raw.execute("PRAGMA user_version").fetchone()[0]
        names = {
            r[0] for r in raw.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
    finally:
        raw.close()
    return version, names


async def test_upgrade_from_version_1_keeps_chats_and_is_idempotent(tmp_path):
    path = tmp_path / DB_FILENAME
    _build_v1_file(path)

    c = await open_db(path)
    try:
        assert (await _rows(c, "PRAGMA user_version"))[0][0] == SCHEMA_VERSION
        assert await _rows(c, "SELECT id, title, username FROM chats") == [(-1001, "Old", "old")]
        tables = {r[0] for r in await _rows(c, "SELECT name FROM sqlite_master WHERE type='table'")}
        assert set(RULE_TABLES) <= tables
        assert await migrate(c) == SCHEMA_VERSION
        assert await _rows(c, "SELECT id FROM chats") == [(-1001,)]
    finally:
        await c.close()


async def test_migrate_on_bare_v1_connection_needs_no_outer_transaction(tmp_path):
    path = tmp_path / DB_FILENAME
    _build_v1_file(path)

    async with aiosqlite.connect(path) as bare:
        assert await migrate(bare) == SCHEMA_VERSION  # no "cannot start a transaction within a transaction"

    version, names = _raw_state(path)
    assert version == SCHEMA_VERSION
    assert set(RULE_TABLES) <= names


async def test_failing_v2_script_rolls_back_atomically_and_later_run_succeeds(
    tmp_path, monkeypatch
):
    path = tmp_path / DB_FILENAME
    _build_v1_file(path)

    broken = (MIGRATIONS[0], MIGRATIONS[1] + "\nTHIS IS NOT SQL;\n")
    monkeypatch.setattr(shaitan.db, "MIGRATIONS", broken)
    async with aiosqlite.connect(path) as bare:
        with pytest.raises(sqlite3.OperationalError):
            await migrate(bare)

    version, names = _raw_state(path)
    assert version == 1
    assert not (set(RULE_TABLES) & names)

    monkeypatch.undo()
    async with aiosqlite.connect(path) as bare:
        assert await migrate(bare) == SCHEMA_VERSION
    version, names = _raw_state(path)
    assert version == SCHEMA_VERSION
    assert set(RULE_TABLES) <= names
