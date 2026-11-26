"""SQLite state layer: connection setup, ``PRAGMA user_version`` migrations, chat allowlist.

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
