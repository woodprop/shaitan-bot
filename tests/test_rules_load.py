"""SQLite loader: rows committed to the database become live through Engine.reload (RULE-06, RULE-07)."""

from __future__ import annotations

import types

import pytest

from shaitan.db import DB_FILENAME, open_db
from shaitan.rules import Engine
from shaitan.rules.load import make_sqlite_loader

TS = "2026-11-26T00:00:00.000Z"


def limits(max_regex_len: int = 200):
    return types.SimpleNamespace(rules_max_regex_len=max_regex_len)


async def _exec(conn, sql: str, params: tuple = ()) -> int:
    cur = await conn.execute(sql, params)
    await conn.commit()
    return cur.lastrowid


async def add_niche(conn, name: str, niche_id: int | None = None) -> int:
    return await _exec(
        conn,
        "INSERT INTO niches (id, name, created_at) VALUES (?, ?, ?)",
        (niche_id, name, TS),
    )


async def add_keyword(
    conn, niche_id, raw, normalized, *, prefix=0, phrase=0, row_id=None
) -> int:
    return await _exec(
        conn,
        "INSERT INTO keywords (id, niche_id, pattern_raw, pattern_normalized, is_prefix,"
        " is_phrase, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (row_id, niche_id, raw, normalized, prefix, phrase, TS),
    )


async def add_stopword(
    conn, scope, niche_id, normalized, *, prefix=0, phrase=0, row_id=None
) -> int:
    return await _exec(
        conn,
        "INSERT INTO stopwords (id, scope, niche_id, pattern_raw, pattern_normalized,"
        " is_prefix, is_phrase, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (row_id, scope, niche_id, normalized, normalized, prefix, phrase, TS),
    )


async def add_regex(conn, niche_id, pattern, row_id=None) -> int:
    return await _exec(
        conn,
        "INSERT INTO regexes (id, niche_id, pattern, created_at) VALUES (?, ?, ?, ?)",
        (row_id, niche_id, pattern, TS),
    )


async def add_chat_link(conn, chat_id, niche_id) -> None:
    await _exec(
        conn,
        "INSERT OR IGNORE INTO chats (id, title, username, added_at) VALUES (?, NULL, NULL, ?)",
        (chat_id, TS),
    )
    await _exec(
        conn,
        "INSERT INTO chat_niches (chat_id, niche_id) VALUES (?, ?)",
        (chat_id, niche_id),
    )


@pytest.fixture
async def conn(tmp_path):
    c = await open_db(tmp_path / DB_FILENAME)
    try:
        yield c
    finally:
        await c.close()


async def test_tracer_committed_rows_become_live_after_reload(conn):
    await add_niche(conn, "repair", 1)
    await add_keyword(conn, 1, "ремонт*", "ремонт", prefix=1, row_id=10)

    loader = make_sqlite_loader(conn, limits())
    engine = Engine(loader, await loader())

    first = engine.match("нужен ремонт", [1])
    assert [(m.niche_id, m.rule_id, m.rule_type) for m in first] == [(1, 10, "keyword")]

    await add_keyword(conn, 1, "сайт*", "сайт", prefix=1, row_id=11)
    assert engine.match("нужен сайт", [1]) == [], "old snapshot until reload"

    before = engine.ruleset
    assert await engine.reload() is True
    assert engine.ruleset is not before

    after = engine.match("нужен сайт", [1])
    assert [(m.niche_id, m.rule_id) for m in after] == [(1, 11)]


async def test_empty_database_loads_an_empty_ruleset(conn):
    loader = make_sqlite_loader(conn, limits())
    engine = Engine(loader, await loader())
    assert engine.match("нужен ремонт", [1]) == []
    assert engine.niches_for_chat(5) == ()
    assert engine.ruleset.skipped_regex_ids == ()
    assert not conn.in_transaction


async def test_chat_mapped_to_two_niches_is_visible_after_reload(conn):
    await add_niche(conn, "repair", 1)
    await add_niche(conn, "web", 2)
    loader = make_sqlite_loader(conn, limits())
    engine = Engine(loader, await loader())
    assert engine.niches_for_chat(-1001) == ()

    await add_chat_link(conn, -1001, 2)
    await add_chat_link(conn, -1001, 1)
    await engine.reload()

    assert engine.niches_for_chat(-1001) == (1, 2)
    assert engine.niches_for_chat(-1002) == ()


async def test_stopwords_and_regexes_round_trip(conn):
    await add_niche(conn, "repair", 1)
    await add_niche(conn, "web", 2)
    await add_keyword(conn, 1, "ремонт", "ремонт", row_id=10)
    await add_keyword(conn, 2, "сайт", "сайт", row_id=20)
    await add_stopword(conn, "global", None, "бесплатно", row_id=30)
    await add_regex(conn, 2, r"лендинг\s{1,3}под\s{1,3}ключ", row_id=40)

    loader = make_sqlite_loader(conn, limits())
    engine = Engine(loader, await loader())

    assert [m.rule_id for m in engine.match("нужен ремонт", [1])] == [10]

    veto = engine.evaluate("нужен ремонт бесплатно", [1])
    assert veto.matches == []
    assert veto.vetoed[1].stopword_id == 30
    assert veto.vetoed[1].scope == "global"

    hit = engine.match("хочу лендинг под ключ", [2])
    assert [(m.rule_id, m.rule_type) for m in hit] == [(40, "regex")]


async def test_niche_scoped_stopword_with_null_niche_roundtrip(conn):
    await add_niche(conn, "repair", 1)
    await add_keyword(conn, 1, "ремонт", "ремонт", row_id=10)
    await add_stopword(conn, "niche", 1, "дешево", row_id=31)
    loader = make_sqlite_loader(conn, limits())
    engine = Engine(loader, await loader())
    result = engine.evaluate("ремонт дешево", [1])
    assert result.vetoed[1].scope == "niche"
    assert result.vetoed[1].stopword_id == 31
