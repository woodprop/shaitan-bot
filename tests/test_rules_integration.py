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


async def build_engine(conn, settings: StateSettings) -> Engine:
    """Composition-root shape that Phase 3 must copy.

    Two settings-bearing call forms (CONTEXT Integration Points): the loader receives the
    settings (regex length limit) and the Engine receives ``max_text_len`` explicitly.
    """
    loader = make_sqlite_loader(conn, settings)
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
        engine = await build_engine(conn, settings)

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
