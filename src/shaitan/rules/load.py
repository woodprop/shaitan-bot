"""SQLite loader for the rule engine: the only module in ``shaitan.rules`` that touches a database.

``make_sqlite_loader(source, settings)`` returns the async callable that ``Engine`` awaits in
``reload()``. One call reads the five rule tables inside a single ``BEGIN`` snapshot, so a
concurrent writer can never split rows across tables, then builds the immutable ``Ruleset``
outside the transaction (D-25, D-26 as amended by A5).

Concurrency model (phase 02 verification, warning W1). The snapshot ends with a
``ROLLBACK``. On a connection that other coroutines write on, that rollback would discard
their pending ``INSERT`` and turn their later ``commit()`` into a silent no-op. So the
loader never touches the application's writer connection:

* ``source`` is a database file path (the normal form, ``StateSettings.db_path``). Every
  call opens its own short-lived read-only connection, reads the snapshot and closes it.
  The database runs in WAL mode, so the read never blocks a writer, never sees uncommitted
  rows and never disturbs a transaction open on any other connection.
* ``source`` is an ``aiosqlite.Connection`` the caller dedicates to reads (injection form,
  kept for tests and for callers that pool read connections). The caller owns it and must
  not write on it. It is refused while it has an open transaction.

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
    """The injected read connection is not in a state where a consistent snapshot can be read."""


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


_READ_BUSY_TIMEOUT_MS = 5000


class _PathLike(Protocol):
    """Structural ``os.PathLike``: this module may not import ``os`` or ``pathlib``."""

    def __fspath__(self) -> str: ...


def _read_only_uri(path: str) -> str:
    """SQLite URI opening ``path`` read-only; a missing file stays an error, never created."""
    escaped = (
        path.replace("\\", "/").replace("%", "%25").replace("?", "%3f").replace("#", "%23")
    )
    return f"file:{escaped}?mode=ro"


async def _open_read_connection(path: str) -> aiosqlite.Connection:
    """Open a short-lived read-only connection to the database file."""
    conn = await aiosqlite.connect(_read_only_uri(path), uri=True)
    try:
        await conn.execute(f"PRAGMA busy_timeout={_READ_BUSY_TIMEOUT_MS}")
    except BaseException:
        await conn.close()
        raise
    return conn


def make_sqlite_loader(
    source: str | _PathLike | aiosqlite.Connection, settings: RulesLimits
) -> Callable[[], Awaitable[Ruleset]]:
    """Return an async loader reading a consistent snapshot of the rule tables.

    ``source`` is the database file path (each call opens and closes its own read-only
    connection) or a connection dedicated to reads. Never pass the connection that
    ingest or the admin bot writes on: see the module docstring.
    """

    async def read() -> tuple[list, list, list, list, list]:
        if isinstance(source, str) or hasattr(source, "__fspath__"):
            path = source if isinstance(source, str) else source.__fspath__()
            conn = await _open_read_connection(path)
            try:
                return await _read_snapshot(conn)
            finally:
                await conn.close()
        if source.in_transaction:
            raise LoaderStateError(
                "cannot reload rules on a read connection that has an open "
                "transaction: the snapshot would end it"
            )
        return await _read_snapshot(source)

    async def loader() -> Ruleset:
        niches, chat_niches, keywords, stopwords, regexes = await read()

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
