"""Storage tracer: one NewLead becomes one leads row and one dedup claim on the v3 schema."""

from __future__ import annotations

from lead_support import CHAT, CREATED_AT, LEAD_ID, fetch_all, new_lead, seed_basic

from shaitan.db import DB_FILENAME, open_db
from shaitan.lead.store import accept_match

# Earlier than every timestamp the helpers produce, so nothing expires in these tests.
CUTOFF = "2026-11-28T10:00:00.000Z"


async def test_one_lead_and_one_claim_through_the_v3_schema(tmp_path):
    conn = await open_db(tmp_path / DB_FILENAME)
    try:
        assert (await fetch_all(conn, "PRAGMA foreign_keys")) == [(1,)]
        niche_id = await seed_basic(conn)

        outcome = await accept_match(conn, new_lead(niche_id), cutoff=CUTOFF)

        assert outcome == "lead"
        leads = await fetch_all(
            conn,
            "SELECT lead_id, niche_id, rule_id, rule_type, chat_id, message_id, sender_id "
            "FROM leads",
        )
        assert leads == [(LEAD_ID, niche_id, 1, "keyword", CHAT, 1, 111)]
        assert len(leads[0][0]) == 36
        claims = await fetch_all(
            conn,
            "SELECT niche_id, sender_id, first_seen_at, lead_id FROM seen_senders",
        )
        assert claims == [(niche_id, 111, CREATED_AT, LEAD_ID)]
    finally:
        await conn.close()


async def test_delivery_columns_start_empty(tmp_path):
    conn = await open_db(tmp_path / DB_FILENAME)
    try:
        niche_id = await seed_basic(conn)
        await accept_match(conn, new_lead(niche_id), cutoff=CUTOFF)

        rows = await fetch_all(
            conn,
            "SELECT tg_notified_at, sheets_appended_at, raw_text_purged_at, "
            "tg_notify_attempts, sheets_attempts FROM leads",
        )
        assert rows == [(None, None, None, 0, 0)]
    finally:
        await conn.close()


async def test_second_claim_for_same_sender_and_niche_returns_dedup(tmp_path):
    conn = await open_db(tmp_path / DB_FILENAME)
    try:
        niche_id = await seed_basic(conn)
        assert await accept_match(conn, new_lead(niche_id), cutoff=CUTOFF) == "lead"

        second = new_lead(
            niche_id, lead_id="01938e6a-0000-7000-8000-000000000002", message_id=2
        )
        assert await accept_match(conn, second, cutoff=CUTOFF) == "dedup"

        assert await fetch_all(conn, "SELECT lead_id, message_id FROM leads") == [
            (LEAD_ID, 1)
        ]
        assert await fetch_all(conn, "SELECT lead_id FROM seen_senders") == [(LEAD_ID,)]
    finally:
        await conn.close()


async def test_hostile_text_is_stored_as_data(tmp_path):
    hostile = "x'); DROP TABLE leads; -- \" OR 1=1; /* c */"
    conn = await open_db(tmp_path / DB_FILENAME)
    try:
        niche_id = await seed_basic(conn)
        lead = new_lead(
            niche_id,
            raw_text=hostile,
            snippet=hostile,
            sender_display_name=hostile,
        )
        assert await accept_match(conn, lead, cutoff=CUTOFF) == "lead"

        rows = await fetch_all(
            conn, "SELECT raw_text, snippet, sender_display_name FROM leads"
        )
        assert rows == [(hostile, hostile, hostile)]
        tables = {
            name
            for (name,) in await fetch_all(
                conn, "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        assert {"leads", "seen_senders", "match_audit", "chat_heartbeats"} <= tables
    finally:
        await conn.close()
