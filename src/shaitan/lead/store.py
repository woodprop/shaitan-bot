"""Lead storage: the atomic accept gate (D-37, D-45, D-46, D-47, D-60).

One call to :func:`accept_match` turns one rule match into at most one durable ``leads`` row
and one dedup claim in ``seen_senders``, in a single ``BEGIN IMMEDIATE`` transaction.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

import aiosqlite

GateOutcome = Literal["lead", "dedup", "replay"]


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
