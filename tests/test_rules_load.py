"""SQLite loader: rows committed to the database become live through Engine.reload (RULE-06, RULE-07)."""

from __future__ import annotations

import types

import aiosqlite
import pytest

from shaitan.db import DB_FILENAME, open_db
from shaitan.rules import Engine
from shaitan.rules.compile import RulesetBuildError
from shaitan.rules.load import LoaderStateError, make_sqlite_loader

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


# --- refusal inside an open write transaction (RESEARCH Pitfall 8) -------------------


async def test_loader_refuses_while_a_write_transaction_is_open(conn):
    await add_niche(conn, "repair", 1)
    loader = make_sqlite_loader(conn, limits())
    engine = Engine(loader, await loader())
    before = engine.ruleset

    await conn.execute(
        "INSERT INTO keywords (id, niche_id, pattern_raw, pattern_normalized, is_prefix,"
        " is_phrase, created_at) VALUES (10, 1, 'ремонт', 'ремонт', 0, 0, ?)",
        (TS,),
    )
    assert conn.in_transaction

    with pytest.raises(LoaderStateError, match="commit"):
        await loader()
    with pytest.raises(LoaderStateError):
        await engine.reload()
    assert engine.ruleset is before
    assert engine.match("ремонт", [1]) == []
    assert conn.in_transaction, "the refusal must not roll back someone else's work"

    await conn.commit()
    assert await engine.reload() is True
    assert [m.rule_id for m in engine.match("ремонт", [1])] == [10]


# --- snapshot across the five tables ------------------------------------------------


class _SpyCall:
    """Awaitable and async context manager, like the object aiosqlite's execute returns."""

    def __init__(self, spy, sql, args):
        self._spy, self._sql, self._args = spy, sql, args
        self._ctx = None

    def __await__(self):
        return self._run().__await__()

    async def _run(self):
        await self._spy.before(self._sql)
        return await self._spy.real.execute(self._sql, *self._args)

    async def __aenter__(self):
        await self._spy.before(self._sql)
        self._ctx = self._spy.real.execute(self._sql, *self._args)
        return await self._ctx.__aenter__()

    async def __aexit__(self, *exc):
        return await self._ctx.__aexit__(*exc)


class SpyConn:
    """Exactly the surface the loader uses: in_transaction, execute, rollback."""

    def __init__(self, real, hook):
        self.real = real
        self._hook = hook
        self.selects = 0
        self.statements: list[str] = []

    @property
    def in_transaction(self):
        return self.real.in_transaction

    def execute(self, sql, *args):
        return _SpyCall(self, sql, args)

    async def rollback(self):
        await self.real.rollback()

    async def before(self, sql):
        self.statements.append(sql)
        if sql.lstrip().upper().startswith("SELECT"):
            self.selects += 1
            await self._hook(self.selects)


async def test_one_load_reads_a_single_snapshot_across_tables(tmp_path, conn):
    await add_niche(conn, "repair", 1)
    await add_keyword(conn, 1, "ремонт", "ремонт", row_id=10)

    other = await aiosqlite.connect(tmp_path / DB_FILENAME)
    await other.execute("PRAGMA busy_timeout=5000")
    fired: list[int] = []

    async def hook(select_number: int) -> None:
        # Between the niches read (1st) and the chat_niches read (2nd) a second
        # connection commits a new keyword; keywords are read later (3rd).
        if select_number == 2 and not fired:
            fired.append(select_number)
            await other.execute(
                "INSERT INTO keywords (id, niche_id, pattern_raw, pattern_normalized,"
                " is_prefix, is_phrase, created_at) VALUES (11, 1, 'сайт', 'сайт', 0, 0, ?)",
                (TS,),
            )
            await other.commit()

    try:
        spy = SpyConn(conn, hook)
        loader = make_sqlite_loader(spy, limits())
        first = Engine(None, await loader())
        assert fired == [2]
        assert [m.rule_id for m in first.match("ремонт сайт", [1])] == [10], (
            "a row committed mid-load must not be part of that load"
        )
        assert spy.statements[0].upper().startswith("BEGIN")
        assert not conn.in_transaction, "the snapshot must be closed after the load"

        second = Engine(None, await loader())
        assert [m.rule_id for m in second.match("ремонт сайт", [1])] == [10, 11]
    finally:
        await other.close()


async def test_snapshot_is_closed_even_when_a_read_fails(conn):
    class Boom(RuntimeError):
        pass

    async def hook(select_number: int) -> None:
        if select_number == 3:
            raise Boom

    loader = make_sqlite_loader(SpyConn(conn, hook), limits())
    with pytest.raises(Boom):
        await loader()
    assert not conn.in_transaction


# --- failure keeps the old Ruleset --------------------------------------------------


async def test_corrupt_keyword_row_raises_and_keeps_the_old_ruleset(conn):
    await add_niche(conn, "repair", 1)
    await add_keyword(conn, 1, "ремонт", "ремонт", row_id=10)
    loader = make_sqlite_loader(conn, limits())
    engine = Engine(loader, await loader())
    before = engine.ruleset

    await add_keyword(conn, 1, "один", "один", phrase=1, row_id=11)  # one-token phrase
    with pytest.raises(RulesetBuildError):
        await engine.reload()

    assert engine.ruleset is before
    assert [m.rule_id for m in engine.match("ремонт", [1])] == [10]
    assert not conn.in_transaction


# --- row-level regex skip and the configured limit ----------------------------------


async def test_unsafe_regex_row_is_skipped_not_fatal(conn):
    await add_niche(conn, "repair", 1)
    await add_regex(conn, 1, "(.*)+", row_id=40)
    await add_regex(conn, 1, r"ремонт\s{1,3}кухни", row_id=41)

    loader = make_sqlite_loader(conn, limits())
    engine = Engine(loader, await loader())

    assert engine.ruleset.skipped_regex_ids == (40,)
    assert [(m.rule_id, m.rule_type) for m in engine.match("ремонт кухни", [1])] == [
        (41, "regex")
    ]
    assert engine.evaluate("ремонт кухни", [1]).skipped_regex_ids == (40,)


async def test_loader_honours_a_small_configured_regex_limit(conn):
    await add_niche(conn, "repair", 1)
    await add_regex(conn, 1, r"ремонт\s{1,3}кухни", row_id=41)  # 17 characters

    skipped = Engine(None, await make_sqlite_loader(conn, limits(10))())
    assert skipped.ruleset.skipped_regex_ids == (41,)
    assert skipped.match("ремонт кухни", [1]) == []

    live = Engine(None, await make_sqlite_loader(conn, limits(40))())
    assert live.ruleset.skipped_regex_ids == ()
    assert [m.rule_id for m in live.match("ремонт кухни", [1])] == [41]


LONG_REGEX = "ремонт.*" + "а" * 292
LONG_TEXT = "ремонт " + "а" * 292


async def test_limit_comes_from_settings_not_a_module_default(conn):
    assert len(LONG_REGEX) == 300
    await add_niche(conn, "repair", 1)
    await add_regex(conn, 1, LONG_REGEX, row_id=50)

    roomy = Engine(None, await make_sqlite_loader(conn, limits(400))())
    assert 50 not in roomy.ruleset.skipped_regex_ids
    assert [m.rule_id for m in roomy.match(LONG_TEXT, [1])] == [50]

    tight = Engine(None, await make_sqlite_loader(conn, limits(200))())
    assert 50 in tight.ruleset.skipped_regex_ids
    assert tight.match(LONG_TEXT, [1]) == []


async def test_settings_argument_is_required(conn):
    with pytest.raises(TypeError):
        make_sqlite_loader(conn)  # type: ignore[call-arg]
