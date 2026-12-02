"""Lead storage: the atomic accept gate and its small write transactions.

One call to :func:`accept_match` turns one rule match into at most one durable ``leads`` row
and one dedup claim in ``seen_senders``, in a single ``BEGIN IMMEDIATE`` transaction
(D-37, D-45, D-46, D-47, D-60). :func:`insert_audit` and :func:`upsert_heartbeat` are the two
other write transactions; each runs in its own ``BEGIN IMMEDIATE`` so a rolled-back gate can
never take a heartbeat or an audit row with it (D-40, D-47). :func:`open_writer` opens the
hardened connection that owns all of them (D-53).

Every statement is parameterized. Every write function requires the caller to hold the write
lock for the shared connection.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import aiosqlite

from shaitan.db import open_db

GateOutcome = Literal["lead", "dedup", "replay"]


async def open_writer(path: str | Path) -> aiosqlite.Connection:
    """Open the migrated application database as the lead writer connection (D-53).

    :func:`shaitan.db.open_db` supplies the schema, WAL, ``busy_timeout`` and foreign keys.
    This adds ``secure_delete`` so purged lead text is overwritten on disk, and an explicit
    ``synchronous=FULL`` so a committed lead survives power loss. If either pragma fails the
    connection is closed and the error re-raised.
    """
    conn = await open_db(Path(path))
    try:
        await conn.execute("PRAGMA secure_delete=ON")
        await conn.execute("PRAGMA synchronous=FULL")
    except BaseException:
        await conn.close()
        raise
    return conn


@dataclass(frozen=True, slots=True)
class NewLead:
    """The 15 caller-supplied ``leads`` columns, in insert order.

    Timestamps are UTC ISO-8601 strings with millisecond precision. ``chat_title`` must
    already be non-empty (the column is NOT NULL). Delivery columns are not part of this
    record: they start empty and are owned by Phases 4 and 5.
    """

    lead_id: str
    niche_id: int
    rule_id: int
    rule_type: str
    chat_id: int
    message_id: int
    sender_id: int
    sender_username: str | None
    sender_display_name: str
    chat_title: str
    message_ts: str
    created_at: str
    pattern: str
    snippet: str
    raw_text: str | None


_PRUNE = "DELETE FROM seen_senders WHERE first_seen_at < ?"

# D-60: a targeted conflict clause with a rowcount check, never a blanket ignore. Rowcount
# 1 claims the dedup window; rowcount 0 means the window is already claimed.
_CLAIM = (
    "INSERT INTO seen_senders (niche_id, sender_id, first_seen_at, lead_id) "
    "VALUES (?, ?, ?, ?) "
    "ON CONFLICT(niche_id, sender_id) DO NOTHING"
)

# D-46: only the replay key is ignored. Every other constraint failure (NOT NULL, CHECK,
# FOREIGN KEY) raises, so a malformed lead is loud instead of silently dropped.
_INSERT_LEAD = (
    "INSERT INTO leads (lead_id, niche_id, rule_id, rule_type, chat_id, message_id, "
    "sender_id, sender_username, sender_display_name, chat_title, message_ts, created_at, "
    "pattern, snippet, raw_text) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
    "ON CONFLICT(chat_id, message_id, niche_id) DO NOTHING"
)


async def accept_match(
    conn: aiosqlite.Connection, lead: NewLead, *, cutoff: str
) -> GateOutcome:
    """Run the accept gate for one match and return what happened.

    The caller holds the write lock for the shared connection and passes ``cutoff``, the
    UTC ISO-8601 string before which dedup claims have expired. Inside one
    ``BEGIN IMMEDIATE`` transaction the gate prunes expired claims, claims the
    ``(niche_id, sender_id)`` window, then inserts the lead:

    * ``"dedup"``: the window was already claimed; only the prune is committed and no
      lead is written.
    * ``"replay"``: the claim succeeded but the lead for this ``(chat_id, message_id,
      niche_id)`` already exists; the transaction is rolled back, undoing the claim.
    * ``"lead"``: the claim and the lead were committed together. The deferred foreign
      key on ``seen_senders.lead_id`` is checked at that commit.

    Any other failure rolls back and re-raises (D-47).
    """
    await conn.execute("BEGIN IMMEDIATE")
    try:
        await conn.execute(_PRUNE, (cutoff,))
        claim = await conn.execute(
            _CLAIM, (lead.niche_id, lead.sender_id, lead.created_at, lead.lead_id)
        )
        if claim.rowcount == 0:
            await conn.commit()
            return "dedup"
        inserted = await conn.execute(
            _INSERT_LEAD,
            (
                lead.lead_id,
                lead.niche_id,
                lead.rule_id,
                lead.rule_type,
                lead.chat_id,
                lead.message_id,
                lead.sender_id,
                lead.sender_username,
                lead.sender_display_name,
                lead.chat_title,
                lead.message_ts,
                lead.created_at,
                lead.pattern,
                lead.snippet,
                lead.raw_text,
            ),
        )
        if inserted.rowcount == 0:
            await conn.rollback()
            return "replay"
        await conn.commit()
        return "lead"
    except BaseException:
        if conn.in_transaction:
            await conn.rollback()
        raise


async def find_dedup_lead_id(
    conn: aiosqlite.Connection, niche_id: int, sender_id: int
) -> str | None:
    """Return the lead id that currently claims the ``(niche_id, sender_id)`` window, if any.

    Read-only. Used after a ``"dedup"`` outcome to point the audit row at the lead that
    caused the suppression. The caller holds the write lock so no writer interleaves.
    """
    async with conn.execute(
        "SELECT lead_id FROM seen_senders WHERE niche_id = ? AND sender_id = ?",
        (niche_id, sender_id),
    ) as cur:
        row = await cur.fetchone()
    return None if row is None else str(row[0])


async def find_lead_id_by_message(
    conn: aiosqlite.Connection, chat_id: int, message_id: int, niche_id: int
) -> str | None:
    """Return the lead id stored for ``(chat_id, message_id, niche_id)``, if any.

    Read-only. Used after a ``"replay"`` outcome to point the audit row at the existing
    lead. The caller holds the write lock so no writer interleaves.
    """
    async with conn.execute(
        "SELECT lead_id FROM leads WHERE chat_id = ? AND message_id = ? AND niche_id = ?",
        (chat_id, message_id, niche_id),
    ) as cur:
        row = await cur.fetchone()
    return None if row is None else str(row[0])


_INSERT_AUDIT = (
    "INSERT INTO match_audit (created_at, event_type, chat_id, message_id, niche_id, "
    "rule_id, rule_type, sender_id, lead_id, details) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)


async def insert_audit(
    conn: aiosqlite.Connection,
    *,
    created_at: str,
    event_type: str,
    chat_id: int | None,
    message_id: int | None,
    niche_id: int | None,
    rule_id: int | None,
    rule_type: str | None,
    sender_id: int | None,
    lead_id: str | None,
    details: str | None,
) -> None:
    """Write one ``match_audit`` row in its own ``BEGIN IMMEDIATE`` transaction.

    ``details`` must come from a :mod:`shaitan.lead.audit` builder so no call site spells a
    JSON shape or passes message text. The caller holds the write lock. A CHECK violation
    (unknown ``event_type`` or ``rule_type``) rolls back and raises ``sqlite3.IntegrityError``.
    """
    await conn.execute("BEGIN IMMEDIATE")
    try:
        await conn.execute(
            _INSERT_AUDIT,
            (
                created_at,
                event_type,
                chat_id,
                message_id,
                niche_id,
                rule_id,
                rule_type,
                sender_id,
                lead_id,
                details,
            ),
        )
        await conn.commit()
    except BaseException:
        if conn.in_transaction:
            await conn.rollback()
        raise


_UPSERT_HEARTBEAT = (
    "INSERT INTO chat_heartbeats (chat_id, last_message_at, last_message_id) "
    "VALUES (?, ?, ?) "
    "ON CONFLICT(chat_id) DO UPDATE SET "
    "last_message_at = excluded.last_message_at, "
    "last_message_id = excluded.last_message_id"
)


_UPSERT_COUNT = (
    "INSERT INTO chat_message_counts (chat_id, hour_utc, messages) VALUES (?, ?, 1) "
    "ON CONFLICT(chat_id, hour_utc) DO UPDATE SET messages = messages + 1"
)


async def upsert_heartbeat(
    conn: aiosqlite.Connection,
    chat_id: int,
    last_message_at: str,
    last_message_id: int | None,
    *,
    count_hour: str | None = None,
) -> None:
    """Record the latest message seen in ``chat_id`` in its own ``BEGIN IMMEDIATE`` transaction.

    Inserts the row or replaces ``last_message_at`` and ``last_message_id``. With
    ``count_hour`` (the first 13 characters of the UTC receipt stamp, ``YYYY-MM-DDTHH``) the
    same transaction also adds one to the ``chat_message_counts`` row of that chat and hour,
    so the heartbeat and the hourly count commit together or not at all (D-80, D-99). Separate
    from the accept gate so a replay rollback never undoes it (D-47). The caller holds the
    write lock. A chat missing from ``chats`` raises ``sqlite3.IntegrityError`` after rollback.
    """
    await conn.execute("BEGIN IMMEDIATE")
    try:
        await conn.execute(
            _UPSERT_HEARTBEAT, (chat_id, last_message_at, last_message_id)
        )
        if count_hour is not None:
            await conn.execute(_UPSERT_COUNT, (chat_id, count_hour))
        await conn.commit()
    except BaseException:
        if conn.in_transaction:
            await conn.rollback()
        raise


_PRUNE_COUNTS = "DELETE FROM chat_message_counts WHERE hour_utc < ?"


async def prune_chat_message_counts(conn: aiosqlite.Connection, *, cutoff_hour: str) -> int:
    """Delete hourly counts older than ``cutoff_hour`` and return the row count (D-80).

    The comparison is strict: a row whose ``hour_utc`` equals the cutoff is kept. The caller
    holds the write lock.
    """
    await conn.execute("BEGIN IMMEDIATE")
    try:
        cur = await conn.execute(_PRUNE_COUNTS, (cutoff_hour,))
        pruned = cur.rowcount
        await conn.commit()
        return pruned
    except BaseException:
        if conn.in_transaction:
            await conn.rollback()
        raise


_SELECT_STATE = "SELECT value FROM service_state WHERE key = ?"
_UPSERT_STATE = (
    "INSERT INTO service_state (key, value) VALUES (?, ?) "
    "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
)


async def get_service_state(conn: aiosqlite.Connection, key: str) -> str | None:
    """Return the ``service_state`` value stored under ``key``, or ``None``. Read-only."""
    async with conn.execute(_SELECT_STATE, (key,)) as cur:
        row = await cur.fetchone()
    return None if row is None else str(row[0])


async def set_service_state(conn: aiosqlite.Connection, key: str, value: str) -> None:
    """Store ``value`` under ``key`` in its own ``BEGIN IMMEDIATE`` transaction.

    Shared by the silence monitor and the digest. The caller holds the write lock.
    """
    await conn.execute("BEGIN IMMEDIATE")
    try:
        await conn.execute(_UPSERT_STATE, (key, value))
        await conn.commit()
    except BaseException:
        if conn.in_transaction:
            await conn.rollback()
        raise


_PURGE_RAW_TEXT = (
    "UPDATE leads SET raw_text = NULL, snippet = '', raw_text_purged_at = ? "
    "WHERE raw_text IS NOT NULL AND created_at < ?"
)


async def purge_raw_text(
    conn: aiosqlite.Connection, *, now_iso: str, cutoff_iso: str
) -> int:
    """Blank the message text of every lead created before ``cutoff_iso`` and return the count.

    One ``BEGIN IMMEDIATE`` transaction runs a single ``UPDATE`` that sets ``raw_text`` to
    NULL, ``snippet`` to the empty string (the column is NOT NULL, D-55) and
    ``raw_text_purged_at`` to ``now_iso``. Rows whose ``raw_text`` is already NULL are not
    matched, so a purged row keeps its first purge stamp. The cutoff is strict: a lead created
    exactly at ``cutoff_iso`` is kept. No row is deleted and no other column changes (D-39).
    The caller holds the write lock; the connection must come from :func:`open_writer` so
    ``secure_delete`` overwrites the freed bytes (D-53).
    """
    await conn.execute("BEGIN IMMEDIATE")
    try:
        cur = await conn.execute(_PURGE_RAW_TEXT, (now_iso, cutoff_iso))
        purged = cur.rowcount
        await conn.commit()
        return purged
    except BaseException:
        if conn.in_transaction:
            await conn.rollback()
        raise
