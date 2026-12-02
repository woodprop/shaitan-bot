"""The single lead worker: the only task that writes lead rows (D-31, D-48).

``run_worker`` drains the in-memory queue fed by the NewMessage handler. For each
:class:`~shaitan.lead.items.IngestedMessage` it evaluates the rule engine once, sends the
first match of every niche through the atomic accept gate, then writes the audit rows and
the chat heartbeat, all under the one shared write lock (D-53).

``AuditOnly`` items (hygiene rejects, edits, deletes) become ``match_audit`` rows and never
touch ``leads`` or the rule engine (INGEST-04). A hygiene reject other than ``own`` also
advances the chat heartbeat and the hourly count first, because a chat that only posts photos
or forwards is alive (:func:`liveness_stamp`, D-109). Broken regexes are audited once per ruleset
load (D-51). :func:`watch_worker` gives the composition root a done-callback for a dead task.

Crash spool (D-54): the worker releases the slot of every spooled item once it is processed
or has failed, and age-checks items rebuilt from the spool again before anything else
(INGEST-06). Live items are never age-checked here, so queue lag cannot discard a lead.

Failure policy: a failure in one gate run, one audit row or the heartbeat is logged with ids
only and never blocks, delays or rolls back a lead (D-40, D-47). An exception while handling
one item is logged with ids only and the loop carries on. Logs never carry message text,
snippets or raw text (D-44).
"""

from __future__ import annotations

import asyncio
import json
import logging
import traceback
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import aiosqlite

from shaitan.lead import audit, clock, hygiene
from shaitan.lead.hygiene import Reason
from shaitan.lead.ids import new_lead_id
from shaitan.lead.items import WORKER_STOP, AuditOnly, IngestedMessage
from shaitan.lead.store import (
    GateOutcome,
    NewLead,
    accept_match,
    find_dedup_lead_id,
    find_lead_id_by_message,
    insert_audit,
    upsert_heartbeat,
)
from shaitan.rules.models import Match

logger = logging.getLogger("shaitan.lead.worker")


@dataclass
class WorkerState:
    """Mutable bookkeeping the worker carries between items."""

    audited_skipped: frozenset[int] = frozenset()
    depth_warned: bool = False
    # Set after every committed lead so the notifier reacts at once (D-71). Created by the
    # composition root; ``None`` leaves the Phase 3 behaviour untouched.
    wake: asyncio.Event | None = None


def first_match_per_niche(matches: list[Match]) -> list[Match]:
    """Keep the first :class:`Match` of every niche id, in input order.

    The engine emits one match per (niche, rule) firing, but the dedup key is
    ``(niche_id, sender_id)`` and the lead key is ``(chat_id, message_id, niche_id)``: a
    second match of the same niche in one message can never create a lead, and gating it
    would only audit a false ``dedup_suppressed`` row (DEDUP-04, D-38). The niche ids are
    tracked, so matches of one niche need not be adjacent.
    """
    seen: set[int] = set()
    kept: list[Match] = []
    for match in matches:
        if match.niche_id in seen:
            continue
        seen.add(match.niche_id)
        kept.append(match)
    return kept


async def run_worker(
    conn: aiosqlite.Connection,
    engine: Any,
    queue: asyncio.Queue,
    settings: Any,
    lock: asyncio.Lock,
    *,
    now: Callable[[], datetime] | None = None,
    spool: Any = None,
    wake: asyncio.Event | None = None,
) -> None:
    """Consume ``queue`` until :data:`WORKER_STOP` is received.

    With a ``spool``, the slot of every spooled :class:`IngestedMessage` is released once the
    item has been processed or has failed (D-49, D-54). A cancellation or the stop sentinel
    releases nothing: an item that was not handled must stay on disk for the next start.

    With a ``wake`` event, it is set after every committed lead so the notifier delivers the
    card without waiting for its poll (D-71).
    """
    clock_now = now if now is not None else clock.now_utc
    state = WorkerState(wake=wake)
    while True:
        item = await queue.get()
        handled = False
        try:
            _check_depth(queue, settings, state)
            if item is WORKER_STOP:
                return
            if isinstance(item, IngestedMessage):
                await process_message(conn, engine, item, settings, lock, state, clock_now)
            elif isinstance(item, AuditOnly):
                await liveness_stamp(conn, item, lock, clock_now)
                await process_audit(conn, item, lock, clock_now)
            else:
                logger.warning("unknown queue item type=%s", type(item).__name__)
            handled = True
        except Exception:
            handled = True
            chat_id = getattr(item, "chat_id", None)
            message_id = getattr(item, "message_id", None)
            logger.exception(
                "worker failed to process item chat_id=%s message_id=%s", chat_id, message_id
            )
        finally:
            if handled and spool is not None and isinstance(item, IngestedMessage) and item.spooled:
                _release_slot(spool, item)
            queue.task_done()


def _release_slot(spool: Any, item: IngestedMessage) -> None:
    """Tell the spool one spooled item is finished; a failure is logged with ids only."""
    try:
        spool.done()
    except Exception as exc:  # noqa: BLE001 - a spool fault must never stop the worker
        # Type name only: the exception value of a file fault is not worth the leak risk.
        logger.error(
            "spool release failed chat_id=%s message_id=%s exc_type=%s",
            item.chat_id,
            item.message_id,
            type(exc).__name__,
        )


def _check_depth(queue: asyncio.Queue, settings: Any, state: WorkerState) -> None:
    """Warn once per upward crossing of ``ingest_queue_warn_depth`` (D-41).

    Called right after an item was dequeued, so the depth counts that item too. The flag is
    cleared as soon as the depth is below the threshold, which re-arms the warning.
    """
    depth = queue.qsize() + 1
    threshold = settings.ingest_queue_warn_depth
    if depth < threshold:
        state.depth_warned = False
    elif not state.depth_warned:
        state.depth_warned = True
        logger.warning("ingest queue depth=%d threshold=%d", depth, threshold)


def watch_worker(task: asyncio.Task, on_failure: Callable[[BaseException], None]) -> None:
    """Attach a done-callback that reports a worker task that ended with an exception (D-49).

    A normal return (after ``WORKER_STOP``) and a cancellation are silent. Otherwise one
    ERROR line names the exception type and the traceback frames, never the exception
    value, and ``on_failure`` is called once with the exception.
    """

    def _done(finished: asyncio.Task) -> None:
        if finished.cancelled():
            return
        exc = finished.exception()
        if exc is None:
            return
        logger.error(
            "worker task failed exc_type=%s frames=%s",
            type(exc).__name__,
            "".join(traceback.format_tb(exc.__traceback__)).strip(),
        )
        on_failure(exc)

    task.add_done_callback(_done)


async def process_audit(
    conn: aiosqlite.Connection,
    item: AuditOnly,
    lock: asyncio.Lock,
    now: Callable[[], datetime],
) -> None:
    """Write one audit-only item as a ``match_audit`` row; never touches ``leads``."""
    async with lock:
        await insert_audit(
            conn,
            created_at=clock.format_ts(now()),
            event_type=item.event_type,
            chat_id=item.chat_id,
            message_id=item.message_id,
            niche_id=None,
            rule_id=None,
            rule_type=None,
            sender_id=item.sender_id,
            lead_id=None,
            details=item.details,
        )
    logger.info(
        "audit logged event_type=%s chat_id=%s message_id=%s",
        item.event_type,
        item.chat_id,
        item.message_id,
    )


async def process_message(
    conn: aiosqlite.Connection,
    engine: Any,
    item: IngestedMessage,
    settings: Any,
    lock: asyncio.Lock,
    state: WorkerState,
    now: Callable[[], datetime],
) -> None:
    """Evaluate one message: gates first, then audits, then the heartbeat.

    ``now`` is read once; its value is the receipt time used for the dedup cutoff, the lead
    ``created_at`` and the heartbeat (research P20). Every store call runs under ``lock``.
    """
    started = now()
    created_at = clock.format_ts(started)
    if item.recovered and hygiene.is_too_old(
        item.message_ts, started, settings.ingest_max_message_age_s
    ):
        await _skip_stale_recovered(conn, item, lock, started)
        return
    try:
        cutoff = clock.format_ts(started - timedelta(seconds=settings.dedup_window_s))
        niche_ids = engine.niches_for_chat(item.chat_id)
        evaluation = engine.evaluate(item.text, niche_ids) if niche_ids else None
        suppressed: list[tuple[GateOutcome, Match]] = []
        if evaluation is not None:
            suppressed = await _run_gates(
                conn, evaluation.matches, item, lock, created_at, cutoff, wake=state.wake
            )
            await _audit_suppressed(conn, suppressed, item, lock, created_at)
            await _audit_vetoed(conn, evaluation.vetoed, item, lock, created_at)
        await _audit_skipped_regexes(conn, engine, state, lock, created_at)
    except Exception:
        logger.exception(
            "message processing failed chat_id=%s message_id=%s", item.chat_id, item.message_id
        )
    await _heartbeat(conn, item.chat_id, item.message_id, lock, created_at)


async def _skip_stale_recovered(
    conn: aiosqlite.Connection, item: IngestedMessage, lock: asyncio.Lock, started: datetime
) -> None:
    """Audit a recovered message that outlived the age limit while the service was down.

    Only items rebuilt from the crash spool get this second look (INGEST-06, D-56): live items
    were age-filtered by the handler and queue lag must never discard an acknowledged lead.
    The skip creates no lead and no heartbeat: a spool replay is pre-downtime traffic, not a
    live arrival, so unlike a live hygiene reject (D-109) it stays out of the silence signal.
    """
    age_s = hygiene.age_seconds(item.message_ts, started)
    skipped = AuditOnly(
        "hygiene_filtered",
        item.chat_id,
        item.message_id,
        item.sender_id,
        audit.hygiene_filtered(Reason.too_old, age_s),
    )
    await process_audit(conn, skipped, lock, lambda: started)
    logger.info(
        "recovered message skipped reason=too_old chat_id=%s message_id=%s age_s=%d",
        item.chat_id,
        item.message_id,
        age_s,
    )


async def _run_gates(
    conn: aiosqlite.Connection,
    matches: list[Match],
    item: IngestedMessage,
    lock: asyncio.Lock,
    created_at: str,
    cutoff: str,
    *,
    wake: asyncio.Event | None = None,
) -> list[tuple[GateOutcome, Match]]:
    """Run the accept gate once per niche; return the matches the gate did not store.

    A stored lead sets ``wake`` after its commit (one non-blocking call, D-71); a dedup or
    replay outcome and a failed gate never do.
    """
    not_stored: list[tuple[GateOutcome, Match]] = []
    for match in first_match_per_niche(matches):
        lead = NewLead(
            lead_id=new_lead_id(),
            niche_id=match.niche_id,
            rule_id=match.rule_id,
            rule_type=match.rule_type,
            chat_id=item.chat_id,
            message_id=item.message_id,
            sender_id=item.sender_id,
            sender_username=item.sender_username,
            sender_display_name=item.sender_display_name,
            chat_title=item.chat_title,
            message_ts=clock.format_ts(item.message_ts),
            created_at=created_at,
            pattern=match.pattern,
            snippet=match.snippet,
            raw_text=item.text,
        )
        try:
            async with lock:
                outcome = await accept_match(conn, lead, cutoff=cutoff)
        except Exception:
            logger.exception(
                "lead write failed chat_id=%s message_id=%s niche_id=%s",
                item.chat_id,
                item.message_id,
                match.niche_id,
            )
            continue
        if outcome == "lead":
            logger.info(
                "lead inserted lead_id=%s niche_id=%s rule_id=%s rule_type=%s "
                "chat_id=%s message_id=%s sender_cached=%d",
                lead.lead_id,
                lead.niche_id,
                lead.rule_id,
                lead.rule_type,
                lead.chat_id,
                lead.message_id,
                int(item.sender_cached),
            )
            if wake is not None:
                wake.set()
        else:
            not_stored.append((outcome, match))
    return not_stored


async def _audit_suppressed(
    conn: aiosqlite.Connection,
    suppressed: list[tuple[GateOutcome, Match]],
    item: IngestedMessage,
    lock: asyncio.Lock,
    created_at: str,
) -> None:
    """Write one ``dedup_suppressed`` row per genuinely suppressed niche, best effort."""
    for outcome, match in suppressed:
        try:
            async with lock:
                if outcome == "dedup":
                    lead_id = await find_dedup_lead_id(conn, match.niche_id, item.sender_id)
                else:
                    lead_id = await find_lead_id_by_message(
                        conn, item.chat_id, item.message_id, match.niche_id
                    )
                await insert_audit(
                    conn,
                    created_at=created_at,
                    event_type="dedup_suppressed",
                    chat_id=item.chat_id,
                    message_id=item.message_id,
                    niche_id=match.niche_id,
                    rule_id=match.rule_id,
                    rule_type=match.rule_type,
                    sender_id=item.sender_id,
                    lead_id=lead_id,
                    details=audit.dedup_suppressed_details(),
                )
        except Exception:
            logger.exception(
                "audit write failed event_type=dedup_suppressed chat_id=%s message_id=%s "
                "niche_id=%s",
                item.chat_id,
                item.message_id,
                match.niche_id,
            )
            continue
        logger.info(
            "dedup suppressed niche_id=%s sender_id=%s lead_id=%s",
            match.niche_id,
            item.sender_id,
            lead_id,
        )
        _log_audit("dedup_suppressed", item.chat_id, item.message_id, match.niche_id)


async def _audit_vetoed(
    conn: aiosqlite.Connection,
    vetoed: dict[int, Any],
    item: IngestedMessage,
    lock: asyncio.Lock,
    created_at: str,
) -> None:
    """Write one ``vetoed`` row per vetoed niche, best effort."""
    for niche_id, veto in vetoed.items():
        await _insert_audit_best_effort(
            conn,
            lock,
            created_at=created_at,
            event_type="vetoed",
            chat_id=item.chat_id,
            message_id=item.message_id,
            niche_id=niche_id,
            rule_id=None,
            rule_type=None,
            sender_id=item.sender_id,
            lead_id=None,
            details=audit.vetoed(veto.stopword_id, veto.scope),
        )


async def _audit_skipped_regexes(
    conn: aiosqlite.Connection,
    engine: Any,
    state: WorkerState,
    lock: asyncio.Lock,
    created_at: str,
) -> None:
    """Audit each skipped regex id once per ruleset load (D-51).

    The rows are not tied to a chat or message: a broken pattern is a property of the
    ruleset. An id whose insert failed stays unaudited and is retried on the next message;
    an id that leaves the skipped set and returns is audited again.
    """
    skipped = frozenset(engine.ruleset.skipped_regex_ids)
    audited = set(state.audited_skipped & skipped)
    for rule_id in sorted(skipped - audited):
        written = await _insert_audit_best_effort(
            conn,
            lock,
            created_at=created_at,
            event_type="skipped_regex",
            chat_id=None,
            message_id=None,
            niche_id=None,
            rule_id=rule_id,
            rule_type="regex",
            sender_id=None,
            lead_id=None,
            details=audit.skipped_regex(rule_id),
        )
        if written:
            audited.add(rule_id)
    state.audited_skipped = frozenset(audited)


async def _insert_audit_best_effort(
    conn: aiosqlite.Connection,
    lock: asyncio.Lock,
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
) -> bool:
    """Write one audit row under the lock; log and swallow any failure."""
    try:
        async with lock:
            await insert_audit(
                conn,
                created_at=created_at,
                event_type=event_type,
                chat_id=chat_id,
                message_id=message_id,
                niche_id=niche_id,
                rule_id=rule_id,
                rule_type=rule_type,
                sender_id=sender_id,
                lead_id=lead_id,
                details=details,
            )
    except Exception:
        logger.exception(
            "audit write failed event_type=%s chat_id=%s message_id=%s niche_id=%s",
            event_type,
            chat_id,
            message_id,
            niche_id,
        )
        return False
    _log_audit(event_type, chat_id, message_id, niche_id)
    return True


def _log_audit(
    event_type: str, chat_id: int | None, message_id: int | None, niche_id: int | None
) -> None:
    logger.info(
        "audit logged event_type=%s chat_id=%s message_id=%s niche_id=%s",
        event_type,
        chat_id,
        message_id,
        niche_id,
    )


async def _heartbeat(
    conn: aiosqlite.Connection,
    chat_id: int,
    message_id: int | None,
    lock: asyncio.Lock,
    created_at: str,
) -> None:
    """Advance ``chat_heartbeats`` and the hourly count to the worker receipt time, best effort.

    Both rows commit in one transaction (D-47, D-59, D-80). The hour key is the first 13
    characters of the fixed-width receipt stamp (D-99).
    """
    try:
        async with lock:
            await upsert_heartbeat(
                conn, chat_id, created_at, message_id, count_hour=created_at[:13]
            )
    except Exception:
        logger.exception(
            "heartbeat write failed chat_id=%s message_id=%s", chat_id, message_id
        )


def _reject_reason(details: str) -> str | None:
    """Return the ``reason`` of a ``hygiene_filtered`` details JSON, or ``None`` if unreadable."""
    try:
        reason = json.loads(details).get("reason")
    except (ValueError, TypeError, AttributeError):
        return None
    return reason if isinstance(reason, str) else None


async def liveness_stamp(
    conn: aiosqlite.Connection,
    item: AuditOnly,
    lock: asyncio.Lock,
    now: Callable[[], datetime],
) -> None:
    """Advance the heartbeat and hourly count for a live hygiene reject that is not ``own`` (D-109).

    Every non-own message from an allowlisted chat that reaches ingest is chat activity, so a
    chat that only posts media, stickers or forwards is never reported silent. The NewMessage
    handler already forwards each reject as a ``hygiene_filtered`` item without I/O (D-48);
    this stamps it in the worker with the same best-effort rules as an accepted message. It
    writes no audit row and never raises. Own messages, edits, deletes, items without a chat
    and items whose ``details`` carry no readable reason stamp nothing.
    """
    if item.event_type != "hygiene_filtered" or item.chat_id is None:
        return
    reason = _reject_reason(item.details)
    if reason is None or reason == Reason.own:
        return
    await _heartbeat(conn, item.chat_id, item.message_id, lock, clock.format_ts(now()))
