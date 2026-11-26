"""SQLite loader for the rule engine: the only module in ``shaitan.rules`` that touches a database.

``make_sqlite_loader(conn, settings)`` returns the async callable that ``Engine`` awaits in
``reload()``. One call reads the five rule tables inside a single ``BEGIN`` snapshot, so a
concurrent writer can never split rows across tables, then builds the immutable ``Ruleset``
outside the transaction (D-25, D-26 as amended by A5).

The shared connection serves ingest, the admin bot and this loader. Uncommitted rows are
visible on it, so a reload requested while a write transaction is open is refused instead of
publishing rows that may still be rolled back.

This module imports nothing from ``shaitan.config``: the regex length limit arrives through
the ``RulesLimits`` protocol, which the real ``StateSettings`` satisfies structurally.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Literal, Protocol, cast

import aiosqlite

from .compile import build_ruleset
from .models import ChatNiche, Keyword, Niche, RegexRule, Ruleset, Stopword

_NICHES_SQL = "SELECT id, name FROM niches ORDER BY id"
_CHAT_NICHES_SQL = (
    "SELECT chat_id, niche_id FROM chat_niches ORDER BY chat_id, niche_id"
)
_KEYWORDS_SQL = (
    "SELECT id, niche_id, pattern_normalized, is_prefix, is_phrase "
    "FROM keywords ORDER BY id"
)
_STOPWORDS_SQL = (
    "SELECT id, scope, niche_id, pattern_normalized, is_prefix, is_phrase "
    "FROM stopwords ORDER BY id"
)
_REGEXES_SQL = "SELECT id, niche_id, pattern FROM regexes ORDER BY id"


class LoaderStateError(RuntimeError):
    """The connection is not in a state where a consistent snapshot can be read."""


class RulesLimits(Protocol):
    """The settings the loader needs; ``StateSettings`` satisfies it structurally."""

    rules_max_regex_len: int


async def _read_snapshot(conn: aiosqlite.Connection) -> tuple[list, list, list, list, list]:
    """Read the five rule tables inside one read transaction and always close it."""
    await conn.execute("BEGIN")
    try:
        results = []
        for sql in (
            _NICHES_SQL,
            _CHAT_NICHES_SQL,
            _KEYWORDS_SQL,
            _STOPWORDS_SQL,
            _REGEXES_SQL,
        ):
            async with conn.execute(sql) as cur:
                results.append(list(await cur.fetchall()))
    finally:
        if conn.in_transaction:
            await conn.rollback()
    niches, chat_niches, keywords, stopwords, regexes = results
    return niches, chat_niches, keywords, stopwords, regexes


def make_sqlite_loader(
    conn: aiosqlite.Connection, settings: RulesLimits
) -> Callable[[], Awaitable[Ruleset]]:
    """Return an async loader reading a consistent snapshot through ``conn``."""

    async def loader() -> Ruleset:
        if conn.in_transaction:
            raise LoaderStateError(
                "cannot reload rules while the shared connection has an open "
                "transaction: commit the rule change first, otherwise uncommitted "
                "rows would become live"
            )

        niches, chat_niches, keywords, stopwords, regexes = await _read_snapshot(conn)

        return build_ruleset(
            niches=[Niche(int(r[0]), str(r[1])) for r in niches],
            chat_niches=[ChatNiche(int(r[0]), int(r[1])) for r in chat_niches],
            keywords=[
                Keyword(int(r[0]), int(r[1]), str(r[2]), bool(r[3]), bool(r[4]))
                for r in keywords
            ],
            stopwords=[
                Stopword(
                    int(r[0]),
                    cast("Literal['global', 'niche']", r[1]),
                    None if r[2] is None else int(r[2]),
                    str(r[3]),
                    bool(r[4]),
                    bool(r[5]),
                )
                for r in stopwords
            ],
            regexes=[RegexRule(int(r[0]), int(r[1]), str(r[2])) for r in regexes],
            max_regex_len=settings.rules_max_regex_len,
        )

    return loader
