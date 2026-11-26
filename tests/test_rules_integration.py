"""End to end: CLI to SQLite to loader to Engine to reload, and the rules settings threading.

ROADMAP criteria 2, 3 and 5 at integration level (RULE-01, RULE-03 to RULE-07). Every Engine
here is built through :func:`build_engine`, the executable reference for the Phase 3
composition root: the loader gets the settings object, the Engine gets the text cap from the
same settings, and neither relies on a module default.
"""

from __future__ import annotations

import asyncio

import pytest

from shaitan.cli import main
from shaitan.config import StateSettings
from shaitan.db import DB_FILENAME, open_db
from shaitan.rules.engine import Engine
from shaitan.rules.load import make_sqlite_loader

CHAT = -1001234567890


async def build_engine(settings: StateSettings) -> Engine:
    """Composition-root shape that Phase 3 must copy.

    Two settings-bearing call forms (CONTEXT Integration Points): the loader receives the
    settings (regex length limit) and the Engine receives ``max_text_len`` explicitly. The
    loader gets the database path, never the writer connection (W1): it opens its own
    short-lived read connection on every reload, so the tests below keep a writer
    connection open next to it, as the live service does.
    """
    loader = make_sqlite_loader(settings.db_path, settings)
    return Engine(loader, await loader(), max_text_len=settings.rules_max_text_len)


async def cli(*argv: str, expect: int = 0) -> int:
    """Run the CLI in a worker thread (it calls ``asyncio.run``) and assert its exit code."""
    code = await asyncio.to_thread(main, list(argv))
    assert code == expect, f"{argv!r} exited {code}, expected {expect}"
    return code


@pytest.fixture
def state(tmp_path, clean_env):
    """Temp state dir with no developer ``.env`` and no leaked ``RULES_`` variables."""
    clean_env.setenv("STATE_DIR", str(tmp_path))
    clean_env.chdir(tmp_path)
    return tmp_path


async def seed_basic() -> None:
    await cli("chats", "add", str(CHAT), "--title", "Chat")
    await cli("niches", "add", "repair")
    await cli("niches", "add", "web")
    await cli("niches", "map", "repair", str(CHAT))
    await cli("niches", "map", "web", str(CHAT))
    await cli("keywords", "add", "repair", "ремонт*")
    await cli("keywords", "add", "web", "сайт*")
    await cli("stopwords", "add", "реклама", "--niche", "repair")
    await cli("stopwords", "add", "бесплатно", "--global")
    await cli("regexes", "add", "repair", "ремонт.*квартир")


def summarize(engine: Engine, niches: tuple[int, ...]) -> list:
    """The observable results for the three tracer messages, as plain comparable values."""
    out = []
    for text in ("Нужен ремонт квартиры и сайт", "Реклама ремонт", "ремонт бесплатно"):
        ev = engine.evaluate(text, niches)
        out.append(
            (
                [(m.niche_id, m.rule_id, m.rule_type, m.pattern) for m in ev.matches],
                {k: (v.stopword_id, v.scope) for k, v in ev.vetoed.items()},
                ev.skipped_regex_ids,
            )
        )
    return out


async def test_cli_seeded_database_matches_vetoes_and_reloads(state):
    await seed_basic()

    conn = await open_db(state / DB_FILENAME)
    try:
        settings = StateSettings(_env_file=None)
        engine = await build_engine(settings)

        niches = engine.niches_for_chat(CHAT)
        assert niches == (1, 2)

        ev = engine.evaluate("Нужен ремонт квартиры и сайт", niches)
        assert [(m.niche_id, m.rule_id, m.rule_type) for m in ev.matches] == [
            (1, 1, "keyword"),
            (1, 1, "regex"),
            (2, 2, "keyword"),
        ]
        assert ev.vetoed == {}
        assert ev.skipped_regex_ids == ()

        niche_veto = engine.evaluate("Реклама ремонт", niches)
        assert niche_veto.matches == []
        assert set(niche_veto.vetoed) == {1}
        assert niche_veto.vetoed[1].stopword_id == 1
        assert niche_veto.vetoed[1].scope == "niche"

        global_veto = engine.evaluate("ремонт бесплатно", niches)
        assert global_veto.matches == []
        assert set(global_veto.vetoed) == {1}
        assert global_veto.vetoed[1].stopword_id == 2
        assert global_veto.vetoed[1].scope == "global"

        before = summarize(engine, niches)

        # A rule changed through the CLI while the Engine is live is invisible until reload.
        await cli("keywords", "add", "web", "разработк*")
        assert engine.match("нужна разработка", niches) == []
        assert await engine.reload() is True
        matches = engine.match("нужна разработка", niches)
        assert [(m.niche_id, m.rule_type, m.pattern) for m in matches] == [
            (2, "keyword", "разработк")
        ]

        # A refused save never reaches the matcher: results stay as they were.
        await cli("keywords", "add", "repair", "да*", expect=2)
        assert await engine.reload() is True
        assert summarize(engine, niches) == before
        assert [m.rule_id for m in engine.match("нужна разработка", niches)] == [3]
    finally:
        await conn.close()


# --- Settings threading with non-default values (CONTEXT Integration Points) ----------


async def keyword_rows(capsys) -> list[str]:
    capsys.readouterr()
    await cli("keywords", "list")
    return capsys.readouterr().out.splitlines()


async def test_min_kw_len_reaches_the_cli_save_path(state, clean_env, capsys):
    await cli("niches", "add", "repair")

    clean_env.setenv("RULES_MIN_KW_LEN", "4")
    capsys.readouterr()
    await cli("keywords", "add", "repair", "сад*", expect=2)
    assert "too_short" in capsys.readouterr().err
    assert await keyword_rows(capsys) == []

    await cli("keywords", "add", "repair", "ремонт*")
    assert len(await keyword_rows(capsys)) == 1

    clean_env.delenv("RULES_MIN_KW_LEN")
    await cli("keywords", "add", "repair", "сад*")
    assert len(await keyword_rows(capsys)) == 2


def long_regex(letter: str) -> str:
    """A lint-clean 300-character regex, built here so no 300-character literal is written."""
    pattern = "ремонт.*" + letter * 292
    assert len(pattern) == 300
    return pattern


async def test_max_regex_len_reaches_the_cli_save_path(state, clean_env, capsys):
    await cli("niches", "add", "repair")

    clean_env.setenv("RULES_MAX_REGEX_LEN", "400")
    await cli("regexes", "add", "repair", long_regex("а"))

    clean_env.delenv("RULES_MAX_REGEX_LEN")
    capsys.readouterr()
    await cli("regexes", "add", "repair", long_regex("б"), expect=2)
    assert "too_long" in capsys.readouterr().err

    capsys.readouterr()
    await cli("regexes", "list")
    assert len(capsys.readouterr().out.splitlines()) == 1


async def test_max_regex_len_reaches_the_loader(state, clean_env, capsys):
    message = "ремонт " + "а" * 292
    await cli("niches", "add", "repair")
    await cli("keywords", "add", "repair", "ремонт*")
    clean_env.setenv("RULES_MAX_REGEX_LEN", "400")
    await cli("regexes", "add", "repair", long_regex("а"))
    wide = StateSettings(_env_file=None)
    assert wide.rules_max_regex_len == 400

    clean_env.delenv("RULES_MAX_REGEX_LEN")
    narrow = StateSettings(_env_file=None)
    assert narrow.rules_max_regex_len == 200

    capsys.readouterr()
    await cli("regexes", "list")
    regex_id = int(capsys.readouterr().out.splitlines()[0].split("	")[0])

    conn = await open_db(state / DB_FILENAME)
    try:
        wide_engine = await build_engine(wide)
        assert wide_engine.ruleset.skipped_regex_ids == ()
        wide_result = wide_engine.evaluate(message, [1])
        assert [m.rule_type for m in wide_result.matches] == ["keyword", "regex"]

        narrow_engine = await build_engine(narrow)
        assert narrow_engine.ruleset.skipped_regex_ids == (regex_id,)
        narrow_result = narrow_engine.evaluate(message, [1])
        assert [m.rule_type for m in narrow_result.matches] == ["keyword"]
        assert narrow_result.skipped_regex_ids == (regex_id,)
    finally:
        await conn.close()


async def test_max_text_len_reaches_the_engine(state, clean_env):
    await cli("niches", "add", "repair")
    await cli("keywords", "add", "repair", "сайт*")
    await cli("regexes", "add", "repair", "хвост")
    message = "а" * 60 + " хвост сайт"

    conn = await open_db(state / DB_FILENAME)
    try:
        clean_env.setenv("RULES_MAX_TEXT_LEN", "50")
        capped = await build_engine(StateSettings(_env_file=None))
        capped_types = [m.rule_type for m in capped.evaluate(message, [1]).matches]
        assert capped_types == ["keyword"]

        clean_env.delenv("RULES_MAX_TEXT_LEN")
        default = await build_engine(StateSettings(_env_file=None))
        default_types = [m.rule_type for m in default.evaluate(message, [1]).matches]
        assert default_types == ["keyword", "regex"]
    finally:
        await conn.close()
