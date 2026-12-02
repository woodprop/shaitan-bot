"""Deaf-client watchdog (plan 04-10, OPS-03, D-79, D-88, D-103).

Time is a ``FakeClock``: its ``sleep`` advances the monotonic clock, so a hundred simulated
hours cost nothing. The probe is a scripted coroutine; the only real waits are the two
``wait_for`` timeouts of the hanging-client and hanging-notice tests (a few milliseconds).
"""

from __future__ import annotations

import asyncio
import logging

import pytest
from notify_support import FakeClock, FakeSender, make_settings
from telethon import events
from telethon.tl.functions.updates import GetStateRequest

from shaitan.notify import alerts
from shaitan.notify.errors import TransientSendError
from shaitan.notify.watchdog import (
    PROBE_TIMEOUT_S,
    WatchState,
    make_probe,
    make_raw_stamp,
    register_watchdog,
    run_watchdog,
)

ADMIN_CHAT = -1007770000002
HOUR = 3600.0


class _Stop(Exception):
    """Raised by a test sleep to end an otherwise endless watchdog loop."""


class FakeTelethonClient:
    """Records ``add_event_handler`` calls and every request passed to ``__call__``."""

    def __init__(self, *, hang: bool = False) -> None:
        self.handlers: list[tuple[tuple, dict]] = []
        self.requests: list[object] = []
        self.hang = hang
        self.cancelled = False

    def add_event_handler(self, *args, **kwargs) -> None:
        self.handlers.append((args, kwargs))

    async def __call__(self, request):
        self.requests.append(request)
        if self.hang:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                self.cancelled = True
                raise
        return "state"


class Probe:
    """A scripted probe: ``script`` entries are ``True`` (ok) or an exception; then ``default``."""

    def __init__(self, script=(), default: bool | Exception = True) -> None:
        self.script = list(script)
        self.default = default
        self.calls = 0

    async def __call__(self) -> str:
        self.calls += 1
        outcome = self.script.pop(0) if self.script else self.default
        if isinstance(outcome, Exception):
            raise outcome
        return "ok"


class Deaf:
    """An ``on_deaf`` callback that records how many times and when it was called."""

    def __init__(self, clock: FakeClock) -> None:
        self.clock = clock
        self.at: list[float] = []

    def __call__(self) -> None:
        self.at.append(self.clock.mono)

    @property
    def calls(self) -> int:
        return len(self.at)


def _settings(tmp_path, **overrides):
    values = {
        "heartbeat_probe_interval_s": 120,
        "heartbeat_deaf_after_s": 1800,
        "notify_admin_chat_id": ADMIN_CHAT,
    }
    values.update(overrides)
    return make_settings(tmp_path, **values)


async def _run(state, probe, sender, settings, clock, deaf, **kwargs):
    await run_watchdog(
        state,
        probe,
        sender,
        settings,
        deaf,
        monotonic=clock.monotonic,
        sleep=clock.sleep,
        **kwargs,
    )


def _stop_after(clock: FakeClock, seconds: float):
    """A ``sleep`` that advances the clock and raises ``_Stop`` once ``seconds`` have passed."""
    start = clock.mono

    async def sleep(delay: float) -> None:
        await clock.sleep(delay)
        if clock.mono - start >= seconds:
            raise _Stop

    return sleep


# --- the Raw stamp and its registration -------------------------------------------------------


async def test_raw_stamp_records_the_clock_and_nothing_else():
    state = WatchState()
    ticks = iter([41.5, 99.0])
    handler = make_raw_stamp(state, clock=lambda: next(ticks))

    first = await handler(object())
    assert first is None and state.last_raw_monotonic == 41.5

    await handler("anything at all")
    assert state.last_raw_monotonic == 99.0
    assert state.last_probe_ok_monotonic == 0.0
    assert state.raw_stale_warned is False


def test_register_watchdog_attaches_one_bare_raw_builder():
    client = FakeTelethonClient()
    state = WatchState()

    handler = register_watchdog(client, state, clock=lambda: 7.0)

    assert len(client.handlers) == 1
    args, kwargs = client.handlers[0]
    assert kwargs == {}
    assert len(args) == 2 and args[0] is handler
    assert isinstance(args[1], events.Raw)
    assert client.requests == []


# --- the quiet account is never restarted -------------------------------------------------------


async def test_quiet_account_with_successful_probes_is_never_restarted(tmp_path):
    clock = FakeClock()
    state = WatchState()
    sender = FakeSender()
    deaf = Deaf(clock)
    probe = Probe()

    with pytest.raises(_Stop):
        await run_watchdog(
            state,
            probe,
            sender,
            _settings(tmp_path),
            deaf,
            monotonic=clock.monotonic,
            sleep=_stop_after(clock, 100 * HOUR),
        )

    assert clock.mono - 1000.0 >= 100 * HOUR
    # one probe per 120 s for 100 hours; the final sleep raises before its probe would run
    assert probe.calls == 100 * 30 - 1
    assert state.last_raw_monotonic is None  # not one update arrived the whole time
    assert deaf.calls == 0
    assert sender.calls == []


# --- deafness is declared only by failed probes, exactly once --------------------------------


async def test_failing_probes_for_the_full_threshold_notify_and_report_deaf_once(
    tmp_path, caplog
):
    clock = FakeClock()
    sender = FakeSender()
    deaf = Deaf(clock)
    probe = Probe(default=TimeoutError())

    with caplog.at_level(logging.WARNING, logger="shaitan.notify.watchdog"):
        await _run(WatchState(), probe, sender, _settings(tmp_path), clock, deaf)

    assert deaf.calls == 1
    assert probe.calls == 15
    assert len(sender.calls) == 1
    call = sender.calls[0]
    assert call.chat_id == ADMIN_CHAT
    assert call.text == alerts.render_deaf_notice(30)
    assert "30 мин" in call.text
    critical = [r for r in caplog.records if r.levelno == logging.CRITICAL]
    assert len(critical) == 1
    assert "client deaf" in critical[0].getMessage()


@pytest.mark.parametrize(
    ("interval", "deaf_after", "cycles"),
    [(120, 1800, 15), (120, 1790, 15), (100, 1800, 18), (60, 60, 1)],
)
async def test_threshold_is_met_at_exactly_deaf_after_seconds(
    tmp_path, interval, deaf_after, cycles
):
    clock = FakeClock()
    deaf = Deaf(clock)
    probe = Probe(default=TimeoutError())
    settings = _settings(
        tmp_path, heartbeat_probe_interval_s=interval, heartbeat_deaf_after_s=deaf_after
    )

    await _run(WatchState(), probe, FakeSender(), settings, clock, deaf)

    assert probe.calls == cycles
    assert deaf.at == [1000.0 + interval * cycles]
    assert interval * cycles >= deaf_after
    assert interval * (cycles - 1) < deaf_after


async def test_one_successful_probe_resets_the_clock(tmp_path):
    clock = FakeClock()
    deaf = Deaf(clock)
    # ten failures (1200 s silent), one success at 1320 s, then failures until 1800 s pass again
    probe = Probe([TimeoutError()] * 10 + [True], default=TimeoutError())

    await _run(WatchState(), probe, FakeSender(), _settings(tmp_path), clock, deaf)

    assert probe.calls == 11 + 15
    assert deaf.at == [1000.0 + 120 * 11 + 1800]


# --- the notice never prevents the restart -------------------------------------------------------


async def test_notice_failure_does_not_prevent_the_restart(tmp_path, caplog):
    clock = FakeClock()
    deaf = Deaf(clock)
    sender = FakeSender([TransientSendError("boom")])

    with caplog.at_level(logging.WARNING, logger="shaitan.notify.watchdog"):
        await _run(
            WatchState(),
            Probe(default=TimeoutError()),
            sender,
            _settings(tmp_path),
            clock,
            deaf,
        )

    assert deaf.calls == 1
    assert len(sender.calls) == 1
    assert any("TransientSendError" in r.getMessage() for r in caplog.records)


class HangingSender:
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.cancelled = False

    async def send_text(self, chat_id, text, **kwargs):
        self.started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        return 1


async def test_hanging_notice_is_bounded_and_does_not_prevent_the_restart(tmp_path):
    clock = FakeClock()
    deaf = Deaf(clock)
    sender = HangingSender()

    await asyncio.wait_for(
        _run(
            WatchState(),
            Probe(default=TimeoutError()),
            sender,
            _settings(tmp_path),
            clock,
            deaf,
            notice_timeout_s=0.05,
        ),
        timeout=5,
    )

    assert sender.started.is_set()
    assert sender.cancelled
    assert deaf.calls == 1


# --- the Raw stamp is informational only --------------------------------------------------------


async def test_raw_staleness_only_warns_once_per_episode_and_never_restarts(tmp_path, caplog):
    clock = FakeClock()
    state = WatchState(last_raw_monotonic=clock.mono)
    deaf = Deaf(clock)
    start = clock.mono
    calls = 0

    async def sleep(delay: float) -> None:
        nonlocal calls
        calls += 1
        await clock.sleep(delay)
        if clock.mono - start == 3 * HOUR:
            state.last_raw_monotonic = clock.mono  # a fresh update ends the first episode
        if clock.mono - start >= 6 * HOUR:
            raise _Stop

    with (
        caplog.at_level(logging.WARNING, logger="shaitan.notify.watchdog"),
        pytest.raises(_Stop),
    ):
        await run_watchdog(
            state,
            Probe(),
            FakeSender(),
            _settings(tmp_path),
            deaf,
            monotonic=clock.monotonic,
            sleep=sleep,
        )

    stale = [r for r in caplog.records if "no raw updates" in r.getMessage()]
    assert len(stale) == 2  # one per episode, not one per cycle
    assert all(r.levelno == logging.WARNING for r in stale)
    assert all("informational" in r.getMessage() for r in stale)
    assert deaf.calls == 0
    assert not [r for r in caplog.records if r.levelno >= logging.CRITICAL]


# --- the probe is read-only ---------------------------------------------------------------------


async def test_make_probe_requests_only_get_state():
    client = FakeTelethonClient()

    result = await make_probe(client)()

    assert result == "state"
    assert len(client.requests) == 1
    assert isinstance(client.requests[0], GetStateRequest)
    assert client.handlers == []
    assert PROBE_TIMEOUT_S == 30.0


async def test_hanging_client_makes_the_probe_time_out():
    client = FakeTelethonClient(hang=True)

    with pytest.raises(TimeoutError):
        await make_probe(client, timeout_s=0.05)()

    assert client.cancelled  # the abandoned request is cancelled, not leaked
    assert len(client.requests) == 1


# --- logging and cancellation -------------------------------------------------------------------


async def test_logs_carry_no_text(tmp_path, caplog):
    clock = FakeClock()
    secret = "SECRET-BODY-TEXT"
    sender = FakeSender([RuntimeError(secret)])

    with caplog.at_level(logging.DEBUG):
        await _run(
            WatchState(),
            Probe(default=RuntimeError(secret)),
            sender,
            _settings(tmp_path),
            clock,
            Deaf(clock),
        )

    records = [r for r in caplog.records if r.name == "shaitan.notify.watchdog"]
    assert records
    for record in records:
        rendered = record.getMessage()
        assert secret not in rendered
        assert "123456:ABC" not in rendered
        assert record.exc_info is None
    assert any("RuntimeError" in r.getMessage() for r in records)


@pytest.mark.parametrize("where", ["probe", "notice"])
async def test_cancellation_propagates(tmp_path, where):
    clock = FakeClock()
    deaf = Deaf(clock)
    sender = HangingSender()
    entered = asyncio.Event()

    async def hanging_probe():
        entered.set()
        await asyncio.Event().wait()

    if where == "probe":
        probe, started = hanging_probe, entered
    else:
        probe, started = Probe(default=TimeoutError()), sender.started

    task = asyncio.ensure_future(
        _run(
            WatchState(),
            probe,
            sender,
            _settings(tmp_path),
            clock,
            deaf,
            notice_timeout_s=60,
        )
    )
    await asyncio.wait_for(started.wait(), timeout=5)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task
    assert sender.cancelled is (where == "notice")
    assert deaf.calls == 0
