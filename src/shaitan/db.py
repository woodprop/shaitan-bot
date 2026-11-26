"""SQLite state layer: connection setup, ``PRAGMA user_version`` migrations, chat allowlist,
niches, chat-to-niche mappings and the keyword, stop-word and regex rule tables.

Raw SQL on aiosqlite, no ORM (D-04). The application owns exactly one connection,
opened through :func:`open_db`.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import aiosqlite

# Imported by StateSettings (plan 01-02, D-06): keep name and value exactly.
DB_FILENAME = "shaitan.db"

# Script i moves PRAGMA user_version from i to i + 1. Never edit a shipped script;
# append a new one instead. Scripts must not contain BEGIN/COMMIT: migrate() wraps
# each script and its version bump in a single transaction.
MIGRATIONS: tuple[str, ...] = (
    # 0 -> 1 (D-03): the chat allowlist. ``id`` is the marked Telegram chat id.
    """
    CREATE TABLE chats (
        id INTEGER PRIMARY KEY,
        title TEXT,
        username TEXT,
        added_at TEXT NOT NULL
    );
    """,
    # 1 -> 2 (D-23, amended by A3): rule tables. Stop-word uniqueness uses partial
    # unique indexes because a table-level UNIQUE treats NULL niche_id values as
    # distinct and would accept two identical global rows.
    """
    CREATE TABLE niches (
        id         INTEGER PRIMARY KEY,
        name       TEXT    NOT NULL UNIQUE,
        created_at TEXT    NOT NULL
    );

    CREATE TABLE chat_niches (
        chat_id  INTEGER NOT NULL REFERENCES chats(id)  ON DELETE CASCADE,
        niche_id INTEGER NOT NULL REFERENCES niches(id) ON DELETE CASCADE,
        PRIMARY KEY (chat_id, niche_id)
    );

    CREATE TABLE keywords (
        id                 INTEGER PRIMARY KEY,
        niche_id           INTEGER NOT NULL REFERENCES niches(id) ON DELETE CASCADE,
        pattern_raw        TEXT    NOT NULL,
        pattern_normalized TEXT    NOT NULL,
        is_prefix          INTEGER NOT NULL CHECK (is_prefix IN (0, 1)),
        is_phrase          INTEGER NOT NULL CHECK (is_phrase IN (0, 1)),
        created_at         TEXT    NOT NULL,
        UNIQUE (niche_id, pattern_normalized, is_prefix, is_phrase)
    );

    CREATE TABLE stopwords (
        id                 INTEGER PRIMARY KEY,
        scope              TEXT    NOT NULL CHECK (scope IN ('global', 'niche')),
        niche_id           INTEGER REFERENCES niches(id) ON DELETE CASCADE,
        pattern_raw        TEXT    NOT NULL,
        pattern_normalized TEXT    NOT NULL,
        is_prefix          INTEGER NOT NULL CHECK (is_prefix IN (0, 1)),
        is_phrase          INTEGER NOT NULL CHECK (is_phrase IN (0, 1)),
        created_at         TEXT    NOT NULL,
        CHECK ((scope = 'global') = (niche_id IS NULL))
    );

    CREATE UNIQUE INDEX stopwords_global_pat
        ON stopwords(pattern_normalized, is_prefix, is_phrase)
        WHERE scope = 'global';

    CREATE UNIQUE INDEX stopwords_niche_pat
        ON stopwords(niche_id, pattern_normalized, is_prefix, is_phrase)
        WHERE scope = 'niche';

    CREATE TABLE regexes (
        id         INTEGER PRIMARY KEY,
        niche_id   INTEGER NOT NULL REFERENCES niches(id) ON DELETE CASCADE,
        pattern    TEXT    NOT NULL,
        created_at TEXT    NOT NULL,
        UNIQUE (niche_id, pattern)
    );
    """,
)

SCHEMA_VERSION = len(MIGRATIONS)


class SchemaTooNewError(RuntimeError):
    """The database was written by a newer version of the application."""


@dataclass(frozen=True)
class Chat:
    id: int
    title: str | None
    username: str | None
    added_at: str


@dataclass(frozen=True)
class NicheRecord:
    id: int
    name: str
    created_at: str


@dataclass(frozen=True)
class KeywordRecord:
    id: int
    niche_id: int
    pattern_raw: str
    pattern_normalized: str
    is_prefix: bool
    is_phrase: bool
    created_at: str


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


async def open_db(path: Path) -> aiosqlite.Connection:
    """Open (creating if needed) the application database and bring it to the current schema."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = await aiosqlite.connect(path)
    try:
        await conn.execute("PRAGMA journal_mode=WAL")
        await conn.execute("PRAGMA busy_timeout=5000")
        await conn.execute("PRAGMA foreign_keys=ON")
        await migrate(conn)
    except BaseException:
        await conn.close()
        raise
    return conn


async def migrate(conn: aiosqlite.Connection) -> int:
    """Apply pending migrations and return the resulting ``user_version``.

    Each script and its version bump commit together; on error the transaction is
    rolled back and the exception re-raised. Re-running is a no-op.
    """
    async with conn.execute("PRAGMA user_version") as cur:
        row = await cur.fetchone()
    version = int(row[0]) if row else 0

    if version > SCHEMA_VERSION:
        raise SchemaTooNewError(
            f"database user_version {version} is newer than supported {SCHEMA_VERSION}"
        )

    for current in range(version, SCHEMA_VERSION):
        script = f"BEGIN;\n{MIGRATIONS[current]}\nPRAGMA user_version = {current + 1};\nCOMMIT;"
        try:
            await conn.executescript(script)
        except BaseException:
            if conn.in_transaction:
                await conn.rollback()
            raise
        version = current + 1
    return version


async def add_chat(
    conn: aiosqlite.Connection,
    chat_id: int,
    title: str | None,
    username: str | None = None,
) -> None:
    """Insert a chat or update its title and username, keeping the original ``added_at``."""
    await conn.execute(
        "INSERT INTO chats (id, title, username, added_at) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(id) DO UPDATE SET title = excluded.title, username = excluded.username",
        (chat_id, title, username, _utc_now_iso()),
    )
    await conn.commit()


async def list_chats(conn: aiosqlite.Connection) -> list[Chat]:
    async with conn.execute(
        "SELECT id, title, username, added_at FROM chats ORDER BY id"
    ) as cur:
        rows = await cur.fetchall()
    return [Chat(*row) for row in rows]


async def load_allowlist(conn: aiosqlite.Connection) -> dict[int, Chat]:
    """Return the allowlist keyed by marked chat id (the form ``event.chat_id`` yields)."""
    return {chat.id: chat for chat in await list_chats(conn)}


# Rule helpers. They take primitives, so this module never imports ``shaitan.rules``;
# callers validate through the shared grammar and lint first. Every write commits.
# A UNIQUE or FOREIGN KEY violation propagates as ``sqlite3.IntegrityError``.

# SQLite INTEGER PRIMARY KEY is a signed 64-bit value.
_MAX_ROW_ID = 2**63 - 1


async def add_niche(conn: aiosqlite.Connection, name: str) -> int:
    cur = await conn.execute(
        "INSERT INTO niches (name, created_at) VALUES (?, ?)", (name, _utc_now_iso())
    )
    row_id = cur.lastrowid
    await conn.commit()
    assert row_id is not None
    return row_id


async def list_niches(conn: aiosqlite.Connection) -> list[NicheRecord]:
    async with conn.execute(
        "SELECT id, name, created_at FROM niches ORDER BY id"
    ) as cur:
        rows = await cur.fetchall()
    return [NicheRecord(*row) for row in rows]


async def find_niche_id(conn: aiosqlite.Connection, ref: str) -> int | None:
    """Resolve a niche reference: an ASCII-digits-only ref is an id, anything else a name."""
    ref = ref.strip()
    if ref.isascii() and ref.isdigit():
        row_id = int(ref)
        if row_id > _MAX_ROW_ID:
            return None
        query, param = "SELECT id FROM niches WHERE id = ?", row_id
    else:
        query, param = "SELECT id FROM niches WHERE name = ?", ref
    async with conn.execute(query, (param,)) as cur:
        row = await cur.fetchone()
    return int(row[0]) if row else None


async def add_keyword(
    conn: aiosqlite.Connection,
    niche_id: int,
    pattern_raw: str,
    pattern_normalized: str,
    is_prefix: bool,
    is_phrase: bool,
) -> int:
    cur = await conn.execute(
        "INSERT INTO keywords (niche_id, pattern_raw, pattern_normalized, is_prefix, "
        "is_phrase, created_at) VALUES (?, ?, ?, ?, ?, ?)",
        (
            niche_id,
            pattern_raw,
            pattern_normalized,
            int(is_prefix),
            int(is_phrase),
            _utc_now_iso(),
        ),
    )
    row_id = cur.lastrowid
    await conn.commit()
    assert row_id is not None
    return row_id


async def list_keywords(
    conn: aiosqlite.Connection, niche_id: int | None = None
) -> list[KeywordRecord]:
    query = (
        "SELECT id, niche_id, pattern_raw, pattern_normalized, is_prefix, is_phrase, "
        "created_at FROM keywords"
    )
    params: tuple[int, ...] = ()
    if niche_id is not None:
        query += " WHERE niche_id = ?"
        params = (niche_id,)
    async with conn.execute(query + " ORDER BY id", params) as cur:
        rows = await cur.fetchall()
    return [
        KeywordRecord(r[0], r[1], r[2], r[3], bool(r[4]), bool(r[5]), r[6]) for r in rows
    ]
