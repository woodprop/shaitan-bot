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
    # 2 -> 3 (D-35, amended by D-45): lead storage. ``leads`` is created before
    # ``seen_senders`` because the latter references it. ``seen_senders.lead_id`` is a
    # deferred foreign key (checked at COMMIT) so the accept gate can claim the dedup window
    # before it inserts the lead and still commit under foreign_keys=ON. The leads
    # foreign keys use ON DELETE RESTRICT: removing a chat or niche that leads still
    # reference is a loud error, never silent data loss. ``match_audit`` columns carry
    # no foreign keys on purpose, so audit rows survive a chat or niche removal.
    """
    CREATE TABLE leads (
        lead_id             TEXT    PRIMARY KEY,
        niche_id            INTEGER NOT NULL REFERENCES niches(id) ON DELETE RESTRICT,
        rule_id             INTEGER NOT NULL,
        rule_type           TEXT    NOT NULL CHECK (rule_type IN ('keyword','phrase','regex')),
        chat_id             INTEGER NOT NULL REFERENCES chats(id)  ON DELETE RESTRICT,
        message_id          INTEGER NOT NULL,
        sender_id           INTEGER NOT NULL,
        sender_username     TEXT,
        sender_display_name TEXT    NOT NULL,
        chat_title          TEXT    NOT NULL,
        message_ts          TEXT    NOT NULL,
        created_at          TEXT    NOT NULL,
        pattern             TEXT    NOT NULL,
        snippet             TEXT    NOT NULL,
        raw_text            TEXT,
        raw_text_purged_at  TEXT,
        tg_notified_at      TEXT,
        tg_notify_attempts  INTEGER NOT NULL DEFAULT 0,
        sheets_appended_at  TEXT,
        sheets_attempts     INTEGER NOT NULL DEFAULT 0,
        UNIQUE (chat_id, message_id, niche_id)
    );
    CREATE INDEX idx_leads_outbox_tg     ON leads(created_at) WHERE tg_notified_at     IS NULL;
    CREATE INDEX idx_leads_outbox_sheets ON leads(created_at) WHERE sheets_appended_at IS NULL;
    CREATE INDEX idx_leads_raw_purge     ON leads(created_at) WHERE raw_text           IS NOT NULL;

    CREATE TABLE seen_senders (
        niche_id      INTEGER NOT NULL REFERENCES niches(id) ON DELETE CASCADE,
        sender_id     INTEGER NOT NULL,
        first_seen_at TEXT    NOT NULL,
        lead_id       TEXT    NOT NULL REFERENCES leads(lead_id) DEFERRABLE INITIALLY DEFERRED,
        PRIMARY KEY (niche_id, sender_id)
    );
    CREATE INDEX idx_seen_senders_first_seen ON seen_senders(first_seen_at);

    CREATE TABLE match_audit (
        id         INTEGER PRIMARY KEY,
        created_at TEXT NOT NULL,
        event_type TEXT NOT NULL CHECK (event_type IN (
            'hygiene_filtered','dedup_suppressed','vetoed','skipped_regex',
            'edit_seen','delete_seen'
        )),
        chat_id    INTEGER,
        message_id INTEGER,
        niche_id   INTEGER,
        rule_id    INTEGER,
        rule_type  TEXT CHECK (rule_type IS NULL OR rule_type IN ('keyword','phrase','regex')),
        sender_id  INTEGER,
        lead_id    TEXT,
        details    TEXT
    );
    CREATE INDEX idx_match_audit_created ON match_audit(created_at);

    CREATE TABLE chat_heartbeats (
        chat_id         INTEGER PRIMARY KEY REFERENCES chats(id) ON DELETE CASCADE,
        last_message_at TEXT    NOT NULL,
        last_message_id INTEGER
    );
    """,
    # 3 -> 4 (D-84, D-92, D-104): notifier delivery state. The five ``leads`` columns record
    # how and where a card went out (``tg_maybe_sent`` marks an ambiguous send, D-92);
    # ``chats.silence_threshold_s`` is the per-chat silence override. The three new tables
    # carry no foreign keys on purpose, like ``match_audit``: their rows survive a chat
    # removal and Phase 6 cleans them up.
    """
    ALTER TABLE leads ADD COLUMN tg_message_id INTEGER;
    ALTER TABLE leads ADD COLUMN tg_delivery TEXT
        CHECK (tg_delivery IS NULL OR tg_delivery IN ('card','summary'));
    ALTER TABLE leads ADD COLUMN tg_last_error TEXT;
    ALTER TABLE leads ADD COLUMN tg_failed_at TEXT;
    ALTER TABLE leads ADD COLUMN tg_maybe_sent INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE chats ADD COLUMN silence_threshold_s INTEGER;

    CREATE TABLE chat_message_counts (
        chat_id  INTEGER NOT NULL,
        hour_utc TEXT    NOT NULL,
        messages INTEGER NOT NULL,
        PRIMARY KEY (chat_id, hour_utc)
    );

    CREATE TABLE silence_alerts (
        chat_id          INTEGER PRIMARY KEY,
        silent_since     TEXT NOT NULL,
        alerted_at       TEXT NOT NULL,
        last_reminded_at TEXT NOT NULL
    );

    CREATE TABLE service_state (
        key   TEXT PRIMARY KEY,
        value TEXT NOT NULL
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
    silence_threshold_s: int | None = None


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


@dataclass(frozen=True)
class StopwordRecord:
    id: int
    scope: str
    niche_id: int | None
    pattern_raw: str
    pattern_normalized: str
    is_prefix: bool
    is_phrase: bool
    created_at: str


@dataclass(frozen=True)
class RegexRecord:
    id: int
    niche_id: int
    pattern: str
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


async def set_chat_silence(
    conn: aiosqlite.Connection, chat_id: int, threshold_s: int | None
) -> bool:
    """Set a chat's silence threshold in seconds (0 = never alert, ``None`` = default).

    Returns whether a chat matched. Re-adding the chat later keeps the value, because
    :func:`add_chat` only rewrites the title and username (D-98, D-104).
    """
    cur = await conn.execute(
        "UPDATE chats SET silence_threshold_s = ? WHERE id = ?", (threshold_s, chat_id)
    )
    matched = cur.rowcount > 0
    await conn.commit()
    return matched


async def list_chats(conn: aiosqlite.Connection) -> list[Chat]:
    async with conn.execute(
        "SELECT id, title, username, added_at, silence_threshold_s FROM chats ORDER BY id"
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


_DELETE_BY_ID = {
    "keywords": "DELETE FROM keywords WHERE id = ?",
    "stopwords": "DELETE FROM stopwords WHERE id = ?",
    "regexes": "DELETE FROM regexes WHERE id = ?",
}


async def _delete_by_id(conn: aiosqlite.Connection, table: str, row_id: int) -> bool:
    if not 0 <= row_id <= _MAX_ROW_ID:
        return False
    cur = await conn.execute(_DELETE_BY_ID[table], (row_id,))
    removed = cur.rowcount > 0
    await conn.commit()
    return removed


async def remove_keyword(conn: aiosqlite.Connection, keyword_id: int) -> bool:
    """Delete a keyword; return whether a row was deleted."""
    return await _delete_by_id(conn, "keywords", keyword_id)


async def add_stopword(
    conn: aiosqlite.Connection,
    scope: str,
    niche_id: int | None,
    pattern_raw: str,
    pattern_normalized: str,
    is_prefix: bool,
    is_phrase: bool,
) -> int:
    """Insert a stop-word; ``scope`` is ``global`` (``niche_id`` None) or ``niche``."""
    cur = await conn.execute(
        "INSERT INTO stopwords (scope, niche_id, pattern_raw, pattern_normalized, "
        "is_prefix, is_phrase, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            scope,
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


async def list_stopwords(
    conn: aiosqlite.Connection, niche_id: int | None = None
) -> list[StopwordRecord]:
    """List stop-words; with a niche id, that niche's rows plus the global rows."""
    query = (
        "SELECT id, scope, niche_id, pattern_raw, pattern_normalized, is_prefix, "
        "is_phrase, created_at FROM stopwords"
    )
    params: tuple[int, ...] = ()
    if niche_id is not None:
        query += " WHERE niche_id = ? OR scope = 'global'"
        params = (niche_id,)
    async with conn.execute(query + " ORDER BY id", params) as cur:
        rows = await cur.fetchall()
    return [
        StopwordRecord(r[0], r[1], r[2], r[3], r[4], bool(r[5]), bool(r[6]), r[7])
        for r in rows
    ]


async def remove_stopword(conn: aiosqlite.Connection, stopword_id: int) -> bool:
    return await _delete_by_id(conn, "stopwords", stopword_id)


async def add_regex(conn: aiosqlite.Connection, niche_id: int, pattern: str) -> int:
    cur = await conn.execute(
        "INSERT INTO regexes (niche_id, pattern, created_at) VALUES (?, ?, ?)",
        (niche_id, pattern, _utc_now_iso()),
    )
    row_id = cur.lastrowid
    await conn.commit()
    assert row_id is not None
    return row_id


async def list_regexes(
    conn: aiosqlite.Connection, niche_id: int | None = None
) -> list[RegexRecord]:
    query = "SELECT id, niche_id, pattern, created_at FROM regexes"
    params: tuple[int, ...] = ()
    if niche_id is not None:
        query += " WHERE niche_id = ?"
        params = (niche_id,)
    async with conn.execute(query + " ORDER BY id", params) as cur:
        rows = await cur.fetchall()
    return [RegexRecord(*row) for row in rows]


async def remove_regex(conn: aiosqlite.Connection, regex_id: int) -> bool:
    return await _delete_by_id(conn, "regexes", regex_id)


async def chat_exists(conn: aiosqlite.Connection, chat_id: int) -> bool:
    async with conn.execute("SELECT 1 FROM chats WHERE id = ?", (chat_id,)) as cur:
        return await cur.fetchone() is not None


async def map_chat_niche(
    conn: aiosqlite.Connection, chat_id: int, niche_id: int
) -> bool:
    """Map a chat to a niche; return False when the pair already existed."""
    cur = await conn.execute(
        "INSERT OR IGNORE INTO chat_niches (chat_id, niche_id) VALUES (?, ?)",
        (chat_id, niche_id),
    )
    added = cur.rowcount > 0
    await conn.commit()
    return added


async def unmap_chat_niche(
    conn: aiosqlite.Connection, chat_id: int, niche_id: int
) -> bool:
    """Remove a mapping; return whether it existed."""
    cur = await conn.execute(
        "DELETE FROM chat_niches WHERE chat_id = ? AND niche_id = ?",
        (chat_id, niche_id),
    )
    removed = cur.rowcount > 0
    await conn.commit()
    return removed


async def list_chat_niches(conn: aiosqlite.Connection) -> list[tuple[int, int]]:
    """Return ``(chat_id, niche_id)`` pairs ordered by chat, then niche."""
    async with conn.execute(
        "SELECT chat_id, niche_id FROM chat_niches ORDER BY chat_id, niche_id"
    ) as cur:
        rows = await cur.fetchall()
    return [(int(r[0]), int(r[1])) for r in rows]
