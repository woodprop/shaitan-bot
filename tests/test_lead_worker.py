"""The lead worker: fan-out, suppression audits, vetoes, heartbeat, lock, replay and loop semantics.

The worker is driven with a real migrated database opened through ``open_writer``, a real
``Engine`` built over it and a fixed clock, so every assertion reads rows back from SQLite.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import sqlite3
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from lead_support import (
    CHAT,
    NOW,
    OTHER_CHAT,
    build_engine,
    fetch_all,
    fixed_clock,
    make_item,
    seed_basic,
    seed_extra_chat,
    seed_extra_keyword,
    seed_niche_stopword,
    seed_second_niche,
    seed_unlintable_regex,
)

from shaitan.config import StateSettings
from shaitan.db import DB_FILENAME
from shaitan.lead import audit, clock, worker
from shaitan.lead.items import WORKER_STOP, AuditOnly
from shaitan.lead.spool import Spool
from shaitan.lead.store import open_writer
from shaitan.rules.models import Match

TEXT = "Нужен ремонт квартиры"
VETO_TEXT = "Нужен ремонт квартиры срочно"
TEXT_FRAGMENTS = ("ремонт", "квартир", "нужен", "срочно")


@dataclass
class Env:
    conn: Any
    path: Path
    settings: StateSettings
    niche_a: int
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    state: Any = field(default_factory=lambda: worker.WorkerState())

    async def engine(self):
        return await build_engine(self.path, self.settings)

    async def process(self, engine, item, moment=NOW):
        await worker.process_message(
            self.conn, engine, item, self.settings, self.lock, self.state, fixed_clock(moment)
        )

    async def leads(self) -> list[tuple[Any, ...]]:
        return await fetch_all(
            self.conn,
            "SELECT niche_id, rule_id, rule_type, pattern, message_id, lead_id "
            "FROM leads ORDER BY niche_id, message_id",
        )

    async def audits(self, event_type: str | None = None) -> list[tuple[Any, ...]]:
        sql = (
            "SELECT event_type, niche_id, rule_id, rule_type, chat_id, message_id, sender_id, "
            "lead_id, details FROM match_audit"
        )
        params: tuple[Any, ...] = ()
        if event_type is not None:
            sql += " WHERE event_type = ?"
            params = (event_type,)
        return await fetch_all(self.conn, sql + " ORDER BY id", params)

    async def heartbeats(self) -> list[tuple[Any, ...]]:
        return await fetch_all(
            self.conn,
            "SELECT chat_id, last_message_at, last_message_id FROM chat_heartbeats "
            "ORDER BY chat_id",
        )


@pytest.fixture
async def env(tmp_path):
    settings = StateSettings(_env_file=None, state_dir=tmp_path)
    path = tmp_path / DB_FILENAME
    conn = await open_writer(path)
    try:
        niche_a = await seed_basic(conn)
        yield Env(conn=conn, path=path, settings=settings, niche_a=niche_a)
    finally:
        await conn.close()


def _match(niche_id: int, rule_id: int, rule_type: str = "keyword") -> Match:
    return Match(
        niche_id=niche_id,
        rule_id=rule_id,
        rule_type=rule_type,  # type: ignore[arg-type]
        pattern=f"p{rule_id}",
        snippet="s",
    )


def _assert_no_text(caplog) -> None:
    """Fail when a record at INFO or above carries message text, even in its traceback."""
    formatter = logging.Formatter()
    for record in caplog.records:
        if record.levelno < logging.INFO:
            continue
        rendered = record.getMessage().lower()
        if record.exc_info:
            rendered += formatter.formatException(record.exc_info).lower()
        for fragment in TEXT_FRAGMENTS:
            assert fragment not in rendered, f"text fragment {fragment!r} in log: {rendered}"


# --- fan-out -----------------------------------------------------------------------


async def test_two_niches_both_match_create_two_leads(env, monkeypatch):
    niche_b = await seed_second_niche(env.conn)
    engine = await env.engine()
    calls = []
    real_evaluate = engine.evaluate

    def counting_evaluate(text, niche_ids):
        calls.append(tuple(niche_ids))
        return real_evaluate(text, niche_ids)

    monkeypatch.setattr(engine, "evaluate", counting_evaluate)

    await env.process(engine, make_item(text=TEXT))

    assert len(calls) == 1
    leads = await env.leads()
    assert [row[0] for row in leads] == [env.niche_a, niche_b]
    assert len({row[5] for row in leads}) == 2
    assert await env.audits() == []


async def test_veto_in_one_niche_still_creates_lead_for_the_other(env):
    niche_b = await seed_second_niche(env.conn)
    stop_id = await seed_niche_stopword(env.conn, niche_b)
    engine = await env.engine()

    await env.process(engine, make_item(text=VETO_TEXT))

    assert [row[0] for row in await env.leads()] == [env.niche_a]
    (row,) = await env.audits("vetoed")
    assert row[1] == niche_b
    assert (row[2], row[3], row[7]) == (None, None, None)
    assert json.loads(row[8]) == {"stopword_id": stop_id, "scope": "niche"}


# --- same-niche collapse (DEDUP-04, D-38) ------------------------------------------


async def test_same_niche_collapse_one_lead_no_suppression(env):
    await seed_extra_keyword(env.conn, env.niche_a)
    engine = await env.engine()
    evaluation = engine.evaluate(TEXT, engine.niches_for_chat(CHAT))
    in_niche = [m for m in evaluation.matches if m.niche_id == env.niche_a]
    assert len(in_niche) == 2, "the seeded message must hit two rules of one niche"

    await env.process(engine, make_item(text=TEXT))

    (lead,) = await env.leads()
    assert lead[0] == env.niche_a
    assert (lead[1], lead[2], lead[3]) == (
        in_niche[0].rule_id,
        in_niche[0].rule_type,
        in_niche[0].pattern,
    )
    assert await env.audits("dedup_suppressed") == []
    assert len(await fetch_all(env.conn, "SELECT 1 FROM seen_senders")) == 1
    assert [row[2] for row in await env.heartbeats()] == [1]


async def test_same_niche_collapse_genuine_repeat_counts_once_per_niche(env, tmp_path):
    niche_b = await seed_second_niche(env.conn)
    await seed_extra_keyword(env.conn, env.niche_a)
    engine = await env.engine()
    evaluation = engine.evaluate(TEXT, engine.niches_for_chat(CHAT))
    assert len([m for m in evaluation.matches if m.niche_id == env.niche_a]) == 2
    assert len([m for m in evaluation.matches if m.niche_id == niche_b]) == 1

    await env.process(engine, make_item(text=TEXT, message_id=1))
    leads = await env.leads()
    assert [row[0] for row in leads] == [env.niche_a, niche_b]
    assert await env.audits("dedup_suppressed") == []
    lead_by_niche = {row[0]: row[5] for row in leads}

    await env.process(engine, make_item(text=TEXT, message_id=2))
    assert len(await env.leads()) == 2
    rows = await env.audits("dedup_suppressed")
    assert sorted((row[1], row[7]) for row in rows) == sorted(lead_by_niche.items())

    # A restart replay of the first message: fresh writer connection and fresh worker state.
    fresh = await open_writer(env.path)
    try:
        fresh_env = Env(conn=fresh, path=env.path, settings=env.settings, niche_a=env.niche_a)
        await fresh_env.process(engine, make_item(text=TEXT, message_id=1))
        assert len(await fresh_env.leads()) == 2
        rows = await fresh_env.audits("dedup_suppressed")
    finally:
        await fresh.close()
    assert len(rows) == 4
    assert sorted(row[1] for row in rows) == sorted([env.niche_a, niche_b] * 2)


def test_same_niche_collapse_first_match_per_niche_helper():
    assert worker.first_match_per_niche([]) == []

    only = _match(7, 3)
    assert worker.first_match_per_niche([only]) == [only]

    a1, a2 = _match(1, 5, "phrase"), _match(1, 2, "keyword")
    b1, b2 = _match(2, 9), _match(2, 1, "regex")
    # The two niche-1 matches are not adjacent: tracking is by seen niche id.
    assert worker.first_match_per_niche([a1, b1, a2, b2]) == [a1, b1]


# --- suppression audits ------------------------------------------------------------


async def test_in_window_repeat_writes_dedup_suppressed_row(env):
    engine = await env.engine()
    await env.process(engine, make_item(text=TEXT, message_id=1))
    (lead,) = await env.leads()

    await env.process(engine, make_item(text="Ещё ремонт нужен", message_id=2))

    assert len(await env.leads()) == 1
    (row,) = await env.audits("dedup_suppressed")
    assert row[1] == env.niche_a
    assert row[2] == lead[1]
    assert row[3] == "keyword"
    assert row[4:7] == (CHAT, 2, 111)
    assert row[7] == lead[5]
    assert row[8] == "{}"


async def test_restart_replay_creates_no_second_lead(env):
    engine = await env.engine()
    item = make_item(text=TEXT, message_id=1)
    await env.process(engine, item)
    (lead,) = await env.leads()

    fresh = await open_writer(env.path)
    try:
        fresh_env = Env(conn=fresh, path=env.path, settings=env.settings, niche_a=env.niche_a)
        await fresh_env.process(engine, item)
        assert await fresh_env.leads() == [lead]
        (row,) = await fresh_env.audits("dedup_suppressed")
    finally:
        await fresh.close()
    assert row[7] == lead[5]
    assert row[5] == 1


async def test_replay_after_the_window_expired_points_at_the_original_lead(env):
    engine = await env.engine()
    item = make_item(text=TEXT, message_id=1)
    await env.process(engine, item)
    (lead,) = await env.leads()

    later = NOW + timedelta(days=2)
    await env.process(engine, item, later)

    assert await env.leads() == [lead]
    (row,) = await env.audits("dedup_suppressed")
    assert row[7] == lead[5]


# --- races -------------------------------------------------------------------------


async def test_concurrent_process_message_yields_one_lead(env):
    engine = await env.engine()

    await asyncio.gather(
        env.process(engine, make_item(text=TEXT, message_id=1)),
        env.process(engine, make_item(text=TEXT, message_id=2)),
    )

    assert len(await env.leads()) == 1
    assert len(await env.audits("dedup_suppressed")) == 1
    assert env.conn.in_transaction is False


async def test_queued_messages_consumed_in_order_first_one_wins(env):
    engine = await env.engine()
    queue: asyncio.Queue = asyncio.Queue()
    queue.put_nowait(make_item(text=TEXT, message_id=1))
    queue.put_nowait(make_item(text=TEXT, message_id=2))
    queue.put_nowait(WORKER_STOP)

    await worker.run_worker(env.conn, engine, queue, env.settings, env.lock, now=fixed_clock(NOW))

    (lead,) = await env.leads()
    assert lead[4] == 1
    (row,) = await env.audits("dedup_suppressed")
    assert row[5] == 2
    assert row[7] == lead[5]


# --- heartbeat ---------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["matching", "non_matching", "vetoed", "suppressed", "unmapped"])
async def test_heartbeat_advances_for_every_accepted_message(env, kind):
    await seed_extra_chat(env.conn)
    await seed_niche_stopword(env.conn, env.niche_a)
    engine = await env.engine()
    if kind == "suppressed":
        await env.process(engine, make_item(text=TEXT, message_id=1))
    texts = {
        "matching": TEXT,
        "non_matching": "Привет всем",
        "vetoed": VETO_TEXT,
        "suppressed": TEXT,
        "unmapped": TEXT,
    }
    chat_id = OTHER_CHAT if kind == "unmapped" else CHAT
    # The item's own date is far from the worker clock: the heartbeat uses the clock.
    item = make_item(
        chat_id=chat_id,
        text=texts[kind],
        message_id=9,
        message_ts=NOW.replace(year=2020),
    )

    await env.process(engine, item)

    assert (chat_id, clock.format_ts(NOW), 9) in await env.heartbeats()
    assert len([row for row in await env.heartbeats() if row[0] == chat_id]) == 1


# --- failure isolation -------------------------------------------------------------


async def test_chat_missing_from_chats_is_logged_and_leaves_no_open_transaction(
    env, monkeypatch, caplog
):
    caplog.set_level(logging.INFO, logger="shaitan")
    engine = await env.engine()
    # A message from a chat the database does not know: the leads FK must reject it.
    monkeypatch.setattr(engine, "niches_for_chat", lambda chat_id: (env.niche_a,))

    await env.process(engine, make_item(chat_id=-555, text=TEXT, message_id=4))

    assert await env.leads() == []
    assert env.conn.in_transaction is False
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert errors
    assert any("chat_id=-555" in r.getMessage() and "message_id=4" in r.getMessage() for r in errors)
    _assert_no_text(caplog)


async def test_gate_failure_for_one_niche_does_not_stop_the_others(env, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="shaitan")
    niche_b = await seed_second_niche(env.conn)
    engine = await env.engine()
    real_accept = worker.accept_match

    async def flaky_accept(conn, lead, *, cutoff):
        if lead.niche_id == env.niche_a:
            raise sqlite3.OperationalError("database is locked")
        return await real_accept(conn, lead, cutoff=cutoff)

    monkeypatch.setattr(worker, "accept_match", flaky_accept)

    await env.process(engine, make_item(text=TEXT, message_id=3))

    assert [row[0] for row in await env.leads()] == [niche_b]
    assert [(row[0], row[2]) for row in await env.heartbeats()] == [(CHAT, 3)]
    failures = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
    assert any(f"niche_id={env.niche_a}" in message for message in failures)
    assert env.conn.in_transaction is False


async def test_audit_failure_never_undoes_the_lead_or_the_heartbeat(env, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="shaitan")
    engine = await env.engine()
    await env.process(engine, make_item(text=TEXT, message_id=1))

    async def broken_audit(*args, **kwargs):
        raise RuntimeError("audit store down")

    monkeypatch.setattr(worker, "insert_audit", broken_audit)
    niche_b = await seed_second_niche(env.conn)
    engine = await env.engine()

    # Message 2: niche A is a repeat (audit fails); niche B is a fresh lead.
    await env.process(engine, make_item(text=TEXT, message_id=2))

    assert sorted(row[0] for row in await env.leads()) == [env.niche_a, niche_b]
    assert [row[2] for row in await env.heartbeats()] == [2]
    assert await env.audits() == []
    messages = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
    assert any("audit" in m and "message_id=2" in m for m in messages)
    _assert_no_text(caplog)


# --- the single write lock ---------------------------------------------------------


async def test_nothing_is_written_while_the_lock_is_held_elsewhere(env):
    engine = await env.engine()
    await env.lock.acquire()
    try:
        task = asyncio.create_task(env.process(engine, make_item(text=TEXT)))
        await asyncio.sleep(0.05)
        assert not task.done()
        assert await env.leads() == []
        assert await env.heartbeats() == []
    finally:
        env.lock.release()
    await asyncio.wait_for(task, timeout=5)

    assert len(await env.leads()) == 1
    assert len(await env.heartbeats()) == 1


async def test_every_store_call_happens_while_the_lock_is_held(env, monkeypatch):
    await seed_second_niche(env.conn)
    await seed_niche_stopword(env.conn, env.niche_a, "ну")
    engine = await env.engine()
    seen: list[tuple[str, bool]] = []

    def spy(name):
        real = getattr(worker, name)

        async def wrapper(*args, **kwargs):
            seen.append((name, env.lock.locked()))
            return await real(*args, **kwargs)

        monkeypatch.setattr(worker, name, wrapper)

    for name in (
        "accept_match",
        "find_dedup_lead_id",
        "find_lead_id_by_message",
        "insert_audit",
        "upsert_heartbeat",
    ):
        spy(name)

    await env.process(engine, make_item(text=TEXT, message_id=1))
    await env.process(engine, make_item(text=TEXT, message_id=2))
    await env.process(engine, make_item(text=TEXT + " ну", message_id=3))

    names = {name for name, _ in seen}
    assert {"accept_match", "find_dedup_lead_id", "insert_audit", "upsert_heartbeat"} <= names
    assert seen
    assert all(locked for _, locked in seen)


# --- logging -----------------------------------------------------------------------


async def test_info_logs_carry_ids_and_never_message_text(env, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="shaitan")
    niche_b = await seed_second_niche(env.conn)
    await seed_niche_stopword(env.conn, niche_b, "срочно")
    engine = await env.engine()

    await env.process(engine, make_item(text=TEXT, message_id=1, sender_cached=False))
    await env.process(engine, make_item(text=TEXT, message_id=2))
    await env.process(engine, make_item(text=VETO_TEXT, message_id=3, sender_id=222))

    async def broken_audit(*args, **kwargs):
        raise RuntimeError("audit store down")

    monkeypatch.setattr(worker, "insert_audit", broken_audit)
    await env.process(engine, make_item(text=TEXT, message_id=4))

    messages = [r.getMessage() for r in caplog.records if r.levelno >= logging.INFO]
    inserted = [m for m in messages if m.startswith("lead inserted")]
    assert inserted
    for field_name in (
        "lead_id=",
        "niche_id=",
        "rule_id=",
        "rule_type=",
        "chat_id=",
        "message_id=",
        "sender_cached=",
    ):
        assert all(field_name in m for m in inserted), field_name
    assert "sender_cached=0" in inserted[0]
    suppressed = [m for m in messages if m.startswith("dedup suppressed")]
    assert suppressed
    assert all("niche_id=" in m and "sender_id=" in m and "lead_id=" in m for m in suppressed)
    assert any(m.startswith("audit logged") for m in messages)
    assert any(r.levelno >= logging.ERROR for r in caplog.records)
    _assert_no_text(caplog)


# --- audit-only items (INGEST-04, D-34, D-50) --------------------------------------


class _ForbiddenEngine:
    """An engine that fails the test if the worker evaluates an audit-only item."""

    def niches_for_chat(self, chat_id):
        raise AssertionError("audit-only items must not look up niches")

    def evaluate(self, text, niche_ids):
        raise AssertionError("audit-only items must not be evaluated")


async def _drain(env, engine, *items, now=NOW) -> None:
    queue: asyncio.Queue = asyncio.Queue()
    for item in items:
        queue.put_nowait(item)
    queue.put_nowait(WORKER_STOP)
    await worker.run_worker(env.conn, engine, queue, env.settings, env.lock, now=fixed_clock(now))


async def test_edit_seen_becomes_one_audit_row_and_no_lead(env):
    item = AuditOnly(
        event_type="edit_seen",
        chat_id=CHAT,
        message_id=5,
        sender_id=111,
        details=audit.edit_seen(42),
    )

    await _drain(env, _ForbiddenEngine(), item)

    assert await env.leads() == []
    (row,) = await env.audits()
    assert row[0] == "edit_seen"
    assert row[4:7] == (CHAT, 5, 111)
    assert (row[1], row[2], row[3], row[7]) == (None, None, None, None)
    assert row[8] == '{"new_len":42}'
    assert await fetch_all(env.conn, "SELECT 1 FROM seen_senders") == []


async def test_delete_seen_without_chat_id_keeps_a_null_chat(env):
    item = AuditOnly(
        event_type="delete_seen",
        chat_id=None,
        message_id=None,
        sender_id=None,
        details=audit.delete_seen([7, 8]),
    )

    await _drain(env, _ForbiddenEngine(), item)

    (row,) = await env.audits()
    assert row[0] == "delete_seen"
    assert row[4:7] == (None, None, None)
    assert json.loads(row[8]) == {"message_ids": [7, 8]}


async def test_hygiene_filtered_row_carries_the_reason_and_age(env):
    items = [
        AuditOnly("hygiene_filtered", CHAT, 3, 111, audit.hygiene_filtered("too_old", 700)),
        AuditOnly("hygiene_filtered", CHAT, 4, 111, audit.hygiene_filtered("bot_sender")),
    ]

    await _drain(env, _ForbiddenEngine(), *items)

    rows = await env.audits("hygiene_filtered")
    assert [json.loads(row[8]) for row in rows] == [
        {"reason": "too_old", "age_s": 700},
        {"reason": "bot_sender"},
    ]
    assert await env.leads() == []


async def test_audit_only_row_uses_the_worker_clock(env):
    item = AuditOnly("edit_seen", CHAT, 5, 111, audit.edit_seen(1))

    await _drain(env, _ForbiddenEngine(), item)

    assert await fetch_all(env.conn, "SELECT created_at FROM match_audit") == [
        (clock.format_ts(NOW),)
    ]


# --- skipped regexes, once per ruleset load (D-51) ---------------------------------


async def _skipped_rows(env) -> list[tuple[Any, ...]]:
    return await env.audits("skipped_regex")


async def test_skipped_regex_is_audited_once_for_five_messages(env):
    regex_id = await seed_unlintable_regex(env.conn, env.niche_a)
    engine = await env.engine()
    assert regex_id in engine.ruleset.skipped_regex_ids

    for message_id in range(1, 6):
        await env.process(engine, make_item(text=TEXT, message_id=message_id))

    (row,) = await _skipped_rows(env)
    assert row[3] == "regex"
    assert row[4:6] == (None, None)
    assert row[2] == regex_id
    assert json.loads(row[8]) == {"rule_id": regex_id}


async def test_reload_audits_only_the_newly_skipped_ids(env):
    first = await seed_unlintable_regex(env.conn, env.niche_a)
    engine = await env.engine()
    await env.process(engine, make_item(text=TEXT, message_id=1))
    assert [row[2] for row in await _skipped_rows(env)] == [first]

    second = await seed_unlintable_regex(env.conn, env.niche_a, r"(b)\1.*c.*d")
    assert await engine.reload() is True
    assert set(engine.ruleset.skipped_regex_ids) == {first, second}
    await env.process(engine, make_item(text=TEXT, message_id=2))
    await env.process(engine, make_item(text=TEXT, message_id=3))

    assert [row[2] for row in await _skipped_rows(env)] == [first, second]


async def test_failed_skipped_regex_audit_is_retried_on_the_next_message(env, monkeypatch):
    regex_id = await seed_unlintable_regex(env.conn, env.niche_a)
    engine = await env.engine()
    real_insert = worker.insert_audit
    failures = []

    async def flaky_insert(conn, **kwargs):
        if kwargs["event_type"] == "skipped_regex" and not failures:
            failures.append(kwargs["rule_id"])
            raise sqlite3.OperationalError("database is locked")
        return await real_insert(conn, **kwargs)

    monkeypatch.setattr(worker, "insert_audit", flaky_insert)

    await env.process(engine, make_item(text=TEXT, message_id=1))
    assert await _skipped_rows(env) == []
    await env.process(engine, make_item(text=TEXT, message_id=2))
    await env.process(engine, make_item(text=TEXT, message_id=3))

    assert failures == [regex_id]
    assert [row[2] for row in await _skipped_rows(env)] == [regex_id]


# --- per-item failure policy (D-49) ------------------------------------------------


async def test_poisoned_message_does_not_stop_the_worker(env, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="shaitan")
    engine = await env.engine()
    real_niches = engine.niches_for_chat
    monkeypatch.setattr(
        engine,
        "niches_for_chat",
        lambda chat_id: (env.niche_a,) if chat_id == -555 else real_niches(chat_id),
    )
    poisoned = make_item(chat_id=-555, text=TEXT, message_id=10)
    valid = make_item(text=TEXT, message_id=11)

    await _drain(env, engine, poisoned, valid)

    (lead,) = await env.leads()
    assert lead[4] == 11
    assert env.conn.in_transaction is False
    claims = await fetch_all(env.conn, "SELECT niche_id, sender_id, lead_id FROM seen_senders")
    assert claims == [(env.niche_a, 111, lead[5])]
    errors = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
    assert errors
    assert any("chat_id=-555" in m and "message_id=10" in m for m in errors)
    _assert_no_text(caplog)


async def test_unknown_item_type_logs_one_warning_and_the_loop_continues(env, caplog):
    caplog.set_level(logging.INFO, logger="shaitan")
    engine = await env.engine()

    await _drain(env, engine, object(), 42, make_item(text=TEXT, message_id=1))

    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 2
    assert "type=object" in warnings[0]
    assert "type=int" in warnings[1]
    assert len(await env.leads()) == 1


async def test_run_worker_survives_an_exception_inside_process_message(env, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="shaitan")
    engine = await env.engine()
    real_process = worker.process_message

    async def exploding(conn, engine, item, settings, lock, state, now):
        if item.message_id == 1:
            raise RuntimeError("boom")
        await real_process(conn, engine, item, settings, lock, state, now)

    monkeypatch.setattr(worker, "process_message", exploding)

    await _drain(
        env, engine, make_item(text=TEXT, message_id=1), make_item(text=TEXT, message_id=2)
    )

    (lead,) = await env.leads()
    assert lead[4] == 2
    errors = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
    assert any(f"chat_id={CHAT}" in m and "message_id=1" in m for m in errors)
    _assert_no_text(caplog)


# --- queue depth warning (D-41) ----------------------------------------------------


def _depth_settings(tmp_path, depth: int) -> StateSettings:
    return StateSettings(_env_file=None, state_dir=tmp_path, ingest_queue_warn_depth=depth)


def _depth_warnings(caplog) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.WARNING and "queue depth" in r.getMessage()
    ]


async def test_depth_warning_fires_once_per_upward_crossing(env, tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="shaitan")
    settings = _depth_settings(tmp_path, 2)
    engine = await env.engine()
    queue: asyncio.Queue = asyncio.Queue()
    for message_id in range(1, 6):
        queue.put_nowait(make_item(text="Привет всем", message_id=message_id))
    queue.put_nowait(WORKER_STOP)

    await worker.run_worker(env.conn, engine, queue, settings, env.lock, now=fixed_clock(NOW))

    warnings = _depth_warnings(caplog)
    assert len(warnings) == 1
    assert "depth=6" in warnings[0]
    assert "threshold=2" in warnings[0]


async def test_depth_warning_repeats_only_after_the_depth_dropped_and_rose_again(
    env, tmp_path, caplog
):
    caplog.set_level(logging.INFO, logger="shaitan")
    settings = _depth_settings(tmp_path, 2)
    engine = await env.engine()
    queue: asyncio.Queue = asyncio.Queue()
    task = asyncio.create_task(
        worker.run_worker(env.conn, engine, queue, settings, env.lock, now=fixed_clock(NOW))
    )
    await asyncio.sleep(0)

    for batch in range(2):
        for index in range(5):
            queue.put_nowait(make_item(text="Привет всем", message_id=batch * 10 + index + 1))
        await asyncio.wait_for(queue.join(), timeout=10)
        assert len(_depth_warnings(caplog)) == batch + 1

    queue.put_nowait(WORKER_STOP)
    await asyncio.wait_for(task, timeout=10)


# --- drain on WORKER_STOP ----------------------------------------------------------


async def test_worker_stop_drains_earlier_items_and_leaves_later_ones(env):
    engine = await env.engine()
    queue: asyncio.Queue = asyncio.Queue()
    queue.put_nowait(make_item(text=TEXT, message_id=1))
    queue.put_nowait(make_item(text="Привет всем", message_id=2))
    queue.put_nowait(WORKER_STOP)
    queue.put_nowait(make_item(text=TEXT, message_id=3))

    await asyncio.wait_for(
        worker.run_worker(env.conn, engine, queue, env.settings, env.lock, now=fixed_clock(NOW)),
        timeout=10,
    )

    assert [row[4] for row in await env.leads()] == [1]
    assert [row[2] for row in await env.heartbeats()] == [2]
    assert queue.qsize() == 1
    # Everything dequeued, STOP included, was acknowledged: only the leftover is unfinished.
    queue.get_nowait()
    queue.task_done()
    await asyncio.wait_for(queue.join(), timeout=1)


# --- watch_worker (D-49) -----------------------------------------------------------


async def _settle(task) -> None:
    await asyncio.gather(task, return_exceptions=True)
    await asyncio.sleep(0)
    await asyncio.sleep(0)


async def test_watch_worker_reports_a_task_that_raised(caplog):
    caplog.set_level(logging.INFO, logger="shaitan")
    failures: list[BaseException] = []

    async def dying():
        raise RuntimeError("worker exploded")

    task = asyncio.create_task(dying())
    worker.watch_worker(task, failures.append)
    await _settle(task)

    assert len(failures) == 1
    assert isinstance(failures[0], RuntimeError)
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errors) == 1
    assert "RuntimeError" in errors[0].getMessage()


async def test_watch_worker_stays_silent_after_a_normal_stop(env, caplog):
    caplog.set_level(logging.INFO, logger="shaitan")
    failures: list[BaseException] = []
    engine = await env.engine()
    queue: asyncio.Queue = asyncio.Queue()
    queue.put_nowait(WORKER_STOP)
    task = asyncio.create_task(worker.run_worker(env.conn, engine, queue, env.settings, env.lock))
    worker.watch_worker(task, failures.append)
    await _settle(task)

    assert failures == []
    assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []


async def test_watch_worker_stays_silent_for_a_cancelled_task(caplog):
    caplog.set_level(logging.INFO, logger="shaitan")
    failures: list[BaseException] = []

    async def forever():
        await asyncio.sleep(3600)

    task = asyncio.create_task(forever())
    worker.watch_worker(task, failures.append)
    await asyncio.sleep(0)
    task.cancel()
    await _settle(task)

    assert task.cancelled()
    assert failures == []
    assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []


# --- crash spool: slot release, recovered-age re-check, crash and replay (D-54, D-56) -----


def _spooled(item):
    return dataclasses.replace(item, spooled=True)


def _recovered(item):
    return dataclasses.replace(item, spooled=True, recovered=True)


async def _run_spooled(env, engine, spool, *items, now=NOW, conn=None) -> None:
    queue: asyncio.Queue = asyncio.Queue()
    for item in items:
        queue.put_nowait(item)
    queue.put_nowait(WORKER_STOP)
    await asyncio.wait_for(
        worker.run_worker(
            conn if conn is not None else env.conn,
            engine,
            queue,
            env.settings,
            env.lock,
            now=fixed_clock(now),
            spool=spool,
        ),
        timeout=10,
    )


def _spool_size(spool_path) -> int:
    return spool_path.stat().st_size


def _fresh_item(n: int, age_s: int = 30, **overrides):
    return make_item(
        text=TEXT,
        message_id=n,
        sender_id=1000 + n,
        message_ts=NOW - timedelta(seconds=age_s),
        **overrides,
    )


def _open_spool(env) -> Spool:
    spool = Spool(env.settings.spool_path)
    assert spool.recover() == []
    return spool


async def test_spool_slot_is_released_once_per_spooled_item_only(env, monkeypatch):
    engine = await env.engine()
    spool = _open_spool(env)
    spooled = _fresh_item(1)
    spool.append(spooled)
    calls = []
    real_done = spool.done
    monkeypatch.setattr(spool, "done", lambda: (calls.append(1), real_done())[1])
    audit_item = AuditOnly("edit_seen", CHAT, 5, 111, audit.edit_seen(3))

    await _run_spooled(env, engine, spool, audit_item, _fresh_item(2), _spooled(spooled))

    assert len(calls) == 1
    assert spool.pending == 0
    assert _spool_size(env.settings.spool_path) == 0
    assert len(await env.leads()) == 2
    spool.close()


async def test_spool_handler_simulation_empties_the_file_after_a_drain(env):
    engine = await env.engine()
    spool = _open_spool(env)
    queue_items = []
    for n in (1, 2, 3):
        item = _fresh_item(n)
        spool.append(item)
        queue_items.append(_spooled(item))
    assert spool.pending == 3

    await _run_spooled(env, engine, spool, *queue_items)

    assert spool.pending == 0
    assert _spool_size(env.settings.spool_path) == 0
    assert len(await env.leads()) == 3
    spool.close()


async def test_spool_done_failure_is_logged_with_ids_and_the_loop_continues(
    env, monkeypatch, caplog
):
    caplog.set_level(logging.INFO, logger="shaitan")
    engine = await env.engine()
    spool = _open_spool(env)
    first, second = _fresh_item(1), _fresh_item(2)
    spool.append(first)
    spool.append(second)

    def exploding():
        raise RuntimeError("boom")

    monkeypatch.setattr(spool, "done", exploding)

    await _run_spooled(env, engine, spool, _spooled(first), _spooled(second))

    assert len(await env.leads()) == 2
    errors = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
    assert any(f"chat_id={CHAT}" in m and "message_id=1" in m for m in errors)
    assert any(f"chat_id={CHAT}" in m and "message_id=2" in m for m in errors)
    _assert_no_text(caplog)
    spool.close()


async def test_crash_recovery_makes_one_lead_per_recovered_item_and_empties_the_spool(env):
    engine = await env.engine()
    crashed = _open_spool(env)
    crashed.append(_fresh_item(1))
    crashed.append(_fresh_item(2))
    crashed.close()  # the process died before any worker ran

    spool = Spool(env.settings.spool_path)
    recovered = spool.recover()
    assert [r.message_id for r in recovered] == [1, 2]
    assert all(r.spooled and r.recovered for r in recovered)
    live = _fresh_item(3)
    fresh = await open_writer(env.path)
    try:
        fresh_env = Env(conn=fresh, path=env.path, settings=env.settings, niche_a=env.niche_a)
        await _run_spooled(fresh_env, engine, spool, *recovered, live)
        leads = await fresh_env.leads()
    finally:
        await fresh.close()

    assert [row[4] for row in leads] == [1, 2, 3]
    assert spool.pending == 0
    spool.close()
    assert _spool_size(env.settings.spool_path) == 0
    assert Spool(env.settings.spool_path).recover() == []


async def test_replay_after_a_crash_before_release_creates_no_second_lead(env):
    engine = await env.engine()
    crashed = _open_spool(env)
    crashed.append(_fresh_item(1))
    crashed.append(_fresh_item(2))
    crashed.close()

    first = Spool(env.settings.spool_path)
    await _run_spooled(env, engine, None, *first.recover())
    original = await env.leads()
    assert len(original) == 2
    first.close()  # the commits happened, the release never did

    replay = Spool(env.settings.spool_path)
    recovered = replay.recover()
    assert len(recovered) == 2
    fresh = await open_writer(env.path)
    try:
        fresh_env = Env(conn=fresh, path=env.path, settings=env.settings, niche_a=env.niche_a)
        await _run_spooled(fresh_env, engine, replay, *recovered)
        assert await fresh_env.leads() == original
        rows = await fresh_env.audits("dedup_suppressed")
    finally:
        await fresh.close()

    assert sorted(row[7] for row in rows) == sorted(row[5] for row in original)
    assert replay.pending == 0
    assert _spool_size(env.settings.spool_path) == 0
    replay.close()


async def test_crash_stale_recovered_item_is_skipped_with_one_audit_row(env):
    engine = await env.engine()
    crashed = _open_spool(env)
    crashed.append(_fresh_item(7, age_s=86_400))
    crashed.close()
    spool = Spool(env.settings.spool_path)
    (stale,) = spool.recover()

    await _run_spooled(env, engine, spool, stale)

    assert await env.leads() == []
    assert await fetch_all(env.conn, "SELECT 1 FROM seen_senders") == []
    (row,) = await env.audits()
    assert row[0] == "hygiene_filtered"
    assert row[4:7] == (CHAT, 7, 1007)
    assert row[8] == audit.hygiene_filtered("too_old", 86_400)
    assert await env.heartbeats() == []
    assert spool.pending == 0
    assert _spool_size(env.settings.spool_path) == 0
    spool.close()


async def test_crash_recovered_age_limit_is_strictly_greater_than(env):
    engine = await env.engine()
    limit = env.settings.ingest_max_message_age_s
    on_the_limit = _recovered(_fresh_item(1, age_s=limit))
    over_the_limit = _recovered(_fresh_item(2, age_s=limit + 1))

    await _run_spooled(env, engine, None, on_the_limit, over_the_limit)

    assert [row[4] for row in await env.leads()] == [1]
    (row,) = await env.audits("hygiene_filtered")
    assert row[4:7] == (CHAT, 2, 1002)
    assert json.loads(row[8]) == {"reason": "too_old", "age_s": limit + 1}


async def test_spool_live_item_is_never_age_checked(env):
    engine = await env.engine()
    spool = _open_spool(env)
    stalled = _fresh_item(1, age_s=7200)
    spool.append(stalled)

    await _run_spooled(env, engine, spool, _spooled(stalled))

    assert [row[4] for row in await env.leads()] == [1]
    assert await env.audits("hygiene_filtered") == []
    assert spool.pending == 0
    assert _spool_size(env.settings.spool_path) == 0
    spool.close()


async def test_spool_failed_item_releases_its_slot(env, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="shaitan")
    engine = await env.engine()
    real_niches = engine.niches_for_chat
    monkeypatch.setattr(
        engine,
        "niches_for_chat",
        lambda chat_id: (env.niche_a,) if chat_id == -555 else real_niches(chat_id),
    )
    spool = _open_spool(env)
    poisoned = _fresh_item(10, chat_id=-555)
    valid = _fresh_item(11)
    spool.append(poisoned)
    spool.append(valid)

    await _run_spooled(env, engine, spool, _spooled(poisoned), _spooled(valid))

    (lead,) = await env.leads()
    assert lead[4] == 11
    errors = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
    assert any("chat_id=-555" in m and "message_id=10" in m for m in errors)
    assert spool.pending == 0
    assert _spool_size(env.settings.spool_path) == 0
    _assert_no_text(caplog)
    spool.close()


async def test_spool_unspooled_item_does_not_release_another_slot(env):
    engine = await env.engine()
    spool = _open_spool(env)
    waiting = _fresh_item(2)
    spool.append(waiting)

    queue: asyncio.Queue = asyncio.Queue()
    queue.put_nowait(_fresh_item(1))
    queue.put_nowait(WORKER_STOP)
    queue.put_nowait(_spooled(waiting))
    await asyncio.wait_for(
        worker.run_worker(
            env.conn, engine, queue, env.settings, env.lock, now=fixed_clock(NOW), spool=spool
        ),
        timeout=10,
    )

    assert spool.pending == 1
    assert _spool_size(env.settings.spool_path) > 0

    queue.put_nowait(WORKER_STOP)
    await asyncio.wait_for(
        worker.run_worker(
            env.conn, engine, queue, env.settings, env.lock, now=fixed_clock(NOW), spool=spool
        ),
        timeout=10,
    )

    assert spool.pending == 0
    assert _spool_size(env.settings.spool_path) == 0
    spool.close()
