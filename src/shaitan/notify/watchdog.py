"""Deaf-client watchdog: an active read-only probe, never a silence timer (OPS-03, D-79, D-88).

A Telethon client can stay connected and still receive nothing. systemd cannot see that, and an
absence of updates cannot be used to detect it: a quiet account legitimately receives nothing
for hours, and Telethon treats 15 minutes without updates as normal (RESEARCH F6). So deafness
is decided by asking Telegram instead of waiting for it:

* every ``heartbeat_probe_interval_s`` the watchdog awaits ``GetStateRequest`` under a
  :data:`PROBE_TIMEOUT_S` timeout. It is the lightest read-only state getter and the only
  request the userbot ever makes on its own (ToS 1.4: nothing is sent, read or joined);
* a probe that succeeds resets the clock, however long no update arrived;
* when no probe has succeeded for ``heartbeat_deaf_after_s`` (greater than or equal) the
  watchdog logs CRITICAL once, sends the stop notice to the effective admin chat best-effort
  within ``notice_timeout_s``, calls ``on_deaf`` and ends. A notice that fails or hangs never
  prevents the restart. The exit-code plumbing that turns ``on_deaf`` into exit code 6 through
  the drain path is the composition root's job (plan 04-11).

The ``events.Raw`` stamp (:func:`make_raw_stamp`) records only the monotonic time of the latest
update. It is informational: a stale stamp logs one WARNING per episode and never changes
control flow. Its handler is as inert as the ingest handlers (one assignment, no await, no I/O,
no call except the injected clock; INGEST-05, D-48, D-103) and lives here, not in ingest.py
(D-88, C-18).

Logs carry exception class names and durations only, never message text, titles or tokens
(D-87). ``asyncio.CancelledError`` is never caught.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from telethon import events
from telethon.tl.functions.updates import GetStateRequest

from shaitan.notify import alerts

logger = logging.getLogger("shaitan.notify.watchdog")

PROBE_TIMEOUT_S = 30.0
NOTICE_TIMEOUT_S = 10.0


@dataclass
class WatchState:
    """Mutable liveness state shared by the Raw stamp and the watchdog loop.

    ``last_raw_monotonic`` is ``None`` until the first update arrives. ``raw_stale_warned``
    makes the informational staleness warning fire once per episode.
    """

    last_raw_monotonic: float | None = None
    last_probe_ok_monotonic: float = 0.0
    raw_stale_warned: bool = False


def make_raw_stamp(
    state: WatchState, clock: Callable[[], float] = time.monotonic
) -> Callable[[Any], Awaitable[None]]:
    """Return the ``events.Raw`` callback: one assignment of the injected clock, nothing else."""

    async def on_raw(update):
        state.last_raw_monotonic = clock()

    return on_raw


def register_watchdog(
    client: Any, state: WatchState, *, clock: Callable[[], float] = time.monotonic
) -> Callable[[Any], Awaitable[None]]:
    """Attach the Raw stamp handler to ``client`` and return it.

    The builder is bare: every update type is stamped, nothing is filtered.
    """
    handler = make_raw_stamp(state, clock)
    client.add_event_handler(handler, events.Raw())
    return handler


def make_probe(
    client: Any, timeout_s: float = PROBE_TIMEOUT_S
) -> Callable[[], Awaitable[Any]]:
    """Return the liveness probe: one ``GetStateRequest`` under ``timeout_s``.

    It issues no other request and sends nothing. A client that never answers makes the probe
    raise ``TimeoutError``; the wrapped request is cancelled with it.
    """

    async def probe() -> Any:
        return await asyncio.wait_for(client(GetStateRequest()), timeout_s)

    return probe


def _check_raw_staleness(state: WatchState, settings: Any, now: float) -> None:
    """Warn once per episode when the Raw stamp is old; never alters control flow (D-88)."""
    last_raw = state.last_raw_monotonic
    if last_raw is None:
        return
    age = now - last_raw
    if age > settings.heartbeat_deaf_after_s:
        if not state.raw_stale_warned:
            state.raw_stale_warned = True
            logger.warning("no raw updates for %d s (informational)", int(age))
    else:
        state.raw_stale_warned = False


async def run_watchdog(
    state: WatchState,
    probe: Callable[[], Awaitable[Any]],
    sender: Any,
    settings: Any,
    on_deaf: Callable[[], Any],
    *,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    notice_timeout_s: float = NOTICE_TIMEOUT_S,
) -> None:
    """Probe every ``heartbeat_probe_interval_s``; declare deafness after a failed threshold.

    Returns after calling ``on_deaf`` once. A quiet account whose probes succeed is never
    reported, however long it receives no updates (D-88).
    """
    state.last_probe_ok_monotonic = monotonic()
    while True:
        await sleep(settings.heartbeat_probe_interval_s)
        try:
            await probe()
        except Exception as exc:  # noqa: BLE001 - a failed probe is evidence, not a crash
            logger.warning("liveness probe failed exc_type=%s", type(exc).__name__)
        else:
            state.last_probe_ok_monotonic = monotonic()
        now = monotonic()
        silent_for = now - state.last_probe_ok_monotonic
        _check_raw_staleness(state, settings, now)
        if silent_for < settings.heartbeat_deaf_after_s:
            continue
        logger.critical("client deaf: no successful probe for %d s", int(silent_for))
        minutes = int(silent_for // 60)
        try:
            await asyncio.wait_for(
                sender.send_text(
                    settings.effective_admin_chat_id, alerts.render_deaf_notice(minutes)
                ),
                notice_timeout_s,
            )
        except Exception as exc:  # noqa: BLE001 - the notice must never stop the restart
            logger.warning("deaf notice not sent exc_type=%s", type(exc).__name__)
        on_deaf()
        return
