"""Service entry point. Run as ``python -m shaitan.main`` (never by file path, Pitfall 14).

Startup guard order is fixed: configuration, logging, state directory, instance lock,
then database work. A bad configuration stops startup before anything else is touched.

``run_service`` is the composition root of the ingest-to-lead pipeline (D-42). Startup order:
owner-only umask, writer connection, allowlist, the destination guard (a destination chat that
is also monitored stops the start with exit code 2, D-94), rule engine, one shared write lock,
the unbounded queue, the crash spool (recovered items are queued before anything live), the
shared wake event, the worker task and the purge task, the Bot API sender from ``sender_factory``
wrapped in one ``PacedSender``, the notifier, silence monitor and digest tasks, and only then the
Telegram client, its connection and the handlers. After authorization the Raw stamp handler is
registered, the watchdog task starts and the startup notice goes out in a background task.
Shutdown order (``_drain``): the client disconnects, then the watchdog, digest, silence and
startup tasks are cancelled, the notifier is stopped after its in-flight send and mark, the stop
sentinel is queued and the worker awaited so every earlier item is committed, the purge task is
cancelled, the spool and the connection are closed, and the Bot API session is closed last in
its own ``finally`` (D-97). Every step is isolated, so one failing step never skips the next.

Exit codes: 0 clean stop, 2 configuration, 3 lock held, 4 not authorized, 5 a watched
background task died (worker, notifier, silence monitor, digest or watchdog), 6 the client was
deaf (the watchdog's active probe failed for the configured time). The first fatal reason wins.

Telethon's ``catch_up`` stays off (INGEST-06), but that does not disable the library's own
``getDifference`` gap recovery after a reconnect (research P9, A10). Whatever it delivers that
is younger than ``INGEST_MAX_MESSAGE_AGE_S`` is processed as live; the ``too_old`` hygiene
filter is the only age guard (D-56). The earlier D-43 rationale that catch-up being off meant
no backlog is withdrawn.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import signal
import sys
import traceback
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import aiosqlite

from shaitan.config import ConfigError, Settings, load_settings
from shaitan.db import Chat, load_allowlist, open_db
from shaitan.ingest import register_edit_delete, register_ingest
from shaitan.lead import clock
from shaitan.lead.items import WORKER_STOP
from shaitan.lead.purge import run_purge
from shaitan.lead.spool import Spool
from shaitan.lead.store import open_writer
from shaitan.lead.worker import run_worker, watch_worker
from shaitan.logging import setup_logging
from shaitan.notify.alerts import render_startup_notice
from shaitan.notify.digest import run_digest
from shaitan.notify.outbox import count_pending, run_notifier
from shaitan.notify.paced import PacedSender, send_bounded
from shaitan.notify.silence import run_silence_monitor
from shaitan.notify.telegram import make_sender
from shaitan.notify.watchdog import (
    WatchState,
    make_probe,
    register_watchdog,
    run_watchdog,
)
from shaitan.rules import Engine
from shaitan.rules.load import make_sqlite_loader
from shaitan.session import (
    LockHeldError,
    acquire_lock,
    apply_private_umask,
    ensure_state_dir,
    make_client,
    restrict_session_permissions,
)

EXIT_OK = 0
EXIT_CONFIG = 2
EXIT_LOCK_HELD = 3
EXIT_NOT_AUTHORIZED = 4
EXIT_WORKER_FAILED = 5
EXIT_DEAF = 6

# Upper bound on waiting for the notifier to finish its in-flight send and mark (D-110): the 10 s
# Bot API request timeout (D-86) plus 5 s for the mark transaction to take the write lock.
NOTIFIER_STOP_TIMEOUT_S = 15

log = logging.getLogger("shaitan.main")


async def _preflight(db_path: Path) -> None:
    conn = await open_db(db_path)
    try:
        allowlist = await load_allowlist(conn)
    finally:
        await conn.close()
    log.info("preflight ok chats=%d db=%s", len(allowlist), db_path)


def _install_signal_handlers(client: Any) -> Callable[[], None]:
    """Make SIGTERM and SIGINT disconnect ``client`` so ``run_until_disconnected`` returns.

    Returns a function that removes the handlers again. Where the loop cannot install
    signal handlers (Windows raises NotImplementedError) nothing is installed and Ctrl+C
    falls back to the KeyboardInterrupt path in :func:`main`.
    """
    loop = asyncio.get_running_loop()
    tasks: set[asyncio.Task[Any]] = set()  # hold references so tasks are not collected

    def _request_stop(sig: signal.Signals) -> None:
        log.info("received %s; disconnecting", sig.name)
        # Telethon's disconnect() is a plain def that returns an asyncio.shield(...) Future,
        # not a coroutine. loop.create_task() only accepts coroutines and would raise
        # TypeError. asyncio.ensure_future() accepts either. Tests used async def fakes and
        # hid this against the real client on every SIGTERM/SIGINT.
        task = asyncio.ensure_future(client.disconnect())
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    installed: list[signal.Signals] = []
    try:
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, _request_stop, sig)
            installed.append(sig)
    except NotImplementedError:
        pass

    def _remove() -> None:
        for sig in installed:
            loop.remove_signal_handler(sig)

    return _remove


def _frames(exc: BaseException) -> str:
    """The ``file:line:function`` frames of ``exc``, innermost first; never its text or source."""
    return " <- ".join(
        f"{Path(f.filename).name}:{f.lineno}:{f.name}"
        for f in reversed(traceback.extract_tb(exc.__traceback__))
    )


class _FatalWatch:
    """Records the first fatal reason and disconnects the client when a watched task dies.

    ``failure`` and ``exit_code`` hold the first report only; later reports are ignored, so a
    cascade (a worker dying, then the notifier failing on the closed connection) cannot change
    the exit code. ``draining`` is set by :func:`_drain`: a loop task that returns once the
    service is already stopping is not a failure (D-97).
    """

    def __init__(self) -> None:
        self.failure: BaseException | None = None
        self.exit_code: int | None = None
        self.draining = False
        self._tasks: set[asyncio.Future[Any]] = set()

    def report(self, client: Any, code: int, exc: BaseException) -> None:
        if self.exit_code is not None:
            return
        self.failure = exc
        self.exit_code = code
        # Telethon's disconnect() may return a Future, not a coroutine (see the signal
        # handler above), so ensure_future rather than create_task.
        task = asyncio.ensure_future(client.disconnect())
        self._tasks.add(task)
        task.add_done_callback(self._finished)

    def callback(
        self, client: Any, code: int = EXIT_WORKER_FAILED
    ) -> Callable[[BaseException], None]:
        """The ``on_failure`` function accepted by ``watch_worker``."""

        def on_failure(exc: BaseException) -> None:
            self.report(client, code, exc)

        return on_failure

    def deaf_callback(self, client: Any) -> Callable[[], None]:
        """The no-argument ``on_deaf`` function accepted by ``run_watchdog`` (exit code 6)."""

        def on_deaf() -> None:
            self.report(client, EXIT_DEAF, RuntimeError("client deaf"))

        return on_deaf

    def watch_loop(self, task: asyncio.Task[Any], client: Any, name: str) -> None:
        """Watch a task that must never end: an exception or an early return is fatal."""

        def _done(finished: asyncio.Task[Any]) -> None:
            if finished.cancelled():
                return
            exc = finished.exception()
            if exc is not None:
                log.error(
                    "task failed name=%s exc_type=%s frames=%s",
                    name,
                    type(exc).__name__,
                    _frames(exc),
                )
                self.report(client, EXIT_WORKER_FAILED, exc)
            elif not self.draining:
                log.error("task ended unexpectedly name=%s", name)
                self.report(client, EXIT_WORKER_FAILED, RuntimeError(f"{name} task returned"))

        task.add_done_callback(_done)

    def _finished(self, task: asyncio.Future[Any]) -> None:
        self._tasks.discard(task)
        if not task.cancelled():
            task.exception()  # mark retrieved; a failing disconnect must not log twice


@dataclass
class _Pipeline:
    """The resources :func:`_drain` stops. Every field is ``None`` until it is created."""

    worker: asyncio.Task[Any] | None = None
    queue: asyncio.Queue | None = None
    purge: asyncio.Task[Any] | None = None
    spool: Spool | None = None
    notifier: asyncio.Task[Any] | None = None
    notifier_stop: asyncio.Event | None = None
    wake: asyncio.Event | None = None
    silence: asyncio.Task[Any] | None = None
    digest: asyncio.Task[Any] | None = None
    watchdog: asyncio.Task[Any] | None = None
    startup: asyncio.Task[Any] | None = None
    sender: Any = None
    watch: _FatalWatch | None = None


def _step_failed(step: str, exc: BaseException) -> None:
    """Log one failed shutdown step by name and exception type only (no value, no text)."""
    log.error("shutdown step failed step=%s exc_type=%s", step, type(exc).__name__)


async def _run_step(name: str, work: Callable[[], Awaitable[Any]]) -> None:
    """Run one shutdown step; a failure is logged by name and class and never propagates."""
    try:
        await work()
    except Exception as exc:  # noqa: BLE001 - one failed step never skips the next
        _step_failed(name, exc)


async def _cancel_task(task: asyncio.Task[Any], *, reported: bool = False) -> None:
    """Cancel ``task`` and wait for it.

    ``reported`` is for tasks a done-callback already reported: an exception such as theirs
    is retrieved silently instead of being logged a second time as a failed step.
    """
    if reported and task.done():
        if not task.cancelled():
            task.exception()  # mark retrieved
        return
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


async def _stop_notifier(pipe: _Pipeline) -> None:
    """Let the notifier finish its in-flight send and mark, bounded by the stop timeout (D-97)."""
    task = pipe.notifier
    if task is None:
        return
    if pipe.notifier_stop is not None:
        pipe.notifier_stop.set()
    if pipe.wake is not None:
        pipe.wake.set()
    if task.done():
        if not task.cancelled():
            task.exception()  # mark retrieved; the watch already reported it
        return
    try:
        # An Exception from the notifier itself was already reported by the watch.
        with contextlib.suppress(Exception):
            await asyncio.wait_for(task, NOTIFIER_STOP_TIMEOUT_S)
    finally:
        if not task.done():
            task.cancel()
    if task.cancelled():
        # wait_for timed out and cancelled the task; its unmarked lead stays pending (R-04-01).
        log.warning("notifier did not stop in time; cancelled")


async def _stop_worker(pipe: _Pipeline) -> None:
    worker, queue = pipe.worker, pipe.queue
    if worker is None or queue is None:
        return
    # The worker's own failure was already reported by the done-callback, so an Exception
    # from it is swallowed here.
    with contextlib.suppress(Exception):
        if worker.done():
            if not worker.cancelled():
                worker.exception()  # mark the exception retrieved
        else:
            # Queued after everything the handlers enqueued, so each earlier item is
            # committed before the worker returns.
            queue.put_nowait(WORKER_STOP)
            await worker


def _sync(func: Callable[[], Any]) -> Callable[[], Awaitable[None]]:
    """Wrap a plain callable as the awaitable ``_run_step`` expects."""

    async def work() -> None:
        func()

    return work


async def _drain(pipe: _Pipeline, conn: aiosqlite.Connection) -> None:
    """Stop the pipeline in the confirmed order (D-97, D-110).

    Order: watchdog, digest, silence, startup notice, notifier (after its in-flight send and
    mark), worker, purge, spool, connection; the Bot API session closes last, in its own
    ``finally``. Runs from a ``finally`` and may therefore start with only part of the pipeline
    built: every resource but ``conn`` is optional and its step is skipped when it is missing.
    Each step is isolated, so a failing step is logged and never skips a later one or replaces
    the exception already propagating.
    """
    if pipe.watch is not None:
        pipe.watch.draining = True
    try:
        if pipe.watchdog is not None:
            await _run_step("watchdog", lambda: _cancel_task(pipe.watchdog, reported=True))
        if pipe.digest is not None:
            await _run_step("digest", lambda: _cancel_task(pipe.digest, reported=True))
        if pipe.silence is not None:
            await _run_step("silence", lambda: _cancel_task(pipe.silence, reported=True))
        if pipe.startup is not None:
            await _run_step("startup", lambda: _cancel_task(pipe.startup))
        if pipe.notifier is not None:
            await _run_step("notifier", lambda: _stop_notifier(pipe))
        if pipe.worker is not None:
            await _run_step("worker", lambda: _stop_worker(pipe))
        if pipe.purge is not None:
            await _run_step("purge", lambda: _cancel_task(pipe.purge))
        if pipe.spool is not None:
            await _run_step("spool", _sync(pipe.spool.close))
        await _run_step("connection", conn.close)
    finally:
        if pipe.sender is not None:
            await _run_step("sender", pipe.sender.aclose)


def destination_conflict(settings: Settings, allowlist: dict[int, Chat]) -> list[int]:
    """The destination chat ids that are also monitored chats, sorted and distinct (D-94).

    A card posted into a monitored chat would be read back by the userbot and matched as a lead,
    so the service refuses to start while this is non-empty.
    """
    destinations = {settings.notify_leads_chat_id, settings.effective_admin_chat_id}
    return sorted(chat_id for chat_id in destinations if chat_id in allowlist)


async def _startup_notice(
    conn: aiosqlite.Connection,
    lock: asyncio.Lock,
    paced: PacedSender,
    settings: Settings,
    chats: int,
) -> None:
    """Tell the admin chat the service is up, with the chat and unsent lead counts (D-66).

    Best effort: nothing is persisted, a failure is logged by class only and never blocks or
    stops the service.
    """
    try:
        pending = await count_pending(conn, lock)
        await send_bounded(
            paced,
            settings.effective_admin_chat_id,
            render_startup_notice(chats, pending),
            kind="startup",
            max_attempts=settings.notify_alert_max_attempts,
            backoff_cap_s=settings.notify_backoff_max_s,
        )
    except Exception as exc:  # noqa: BLE001 - the startup notice is best effort
        log.warning("startup notice failed exc_type=%s", type(exc).__name__)


async def _serve(
    client: Any,
    settings: Settings,
    allowlist: dict[int, Chat],
    queue: asyncio.Queue,
    spool: Spool,
    watch: _FatalWatch,
    *,
    pipe: _Pipeline,
    paced: PacedSender,
    conn: aiosqlite.Connection,
    lock: asyncio.Lock,
    install_signal_handlers: bool,
) -> int:
    """Connect, check the session, register the handlers and run until disconnected."""
    # The service never calls client.start(): under a supervisor there is no TTY and it
    # would block on input() (Pitfall 7). Only connect() and is_user_authorized().
    try:
        await client.connect()
        # Second guard: repair a pre-existing, looser session file.
        restrict_session_permissions(settings)

        if not await client.is_user_authorized():
            log.error(
                "session is not authorized; run login.py on the VPS "
                "(stop the service first), then restart the service"
            )
            return EXIT_NOT_AUTHORIZED

        register_ingest(
            client,
            allowlist,
            queue=queue,
            max_age_s=settings.ingest_max_message_age_s,
            spool=spool,
            trace=settings.log_level == "DEBUG",
        )
        register_edit_delete(client, allowlist, queue=queue)

        # Only an authorized session reaches this point: the unauthorized path registers no
        # handler and starts neither the watchdog nor the startup notice.
        watch_state = WatchState()
        register_watchdog(client, watch_state)
        pipe.watchdog = asyncio.create_task(
            run_watchdog(
                watch_state, make_probe(client), paced, settings, watch.deaf_callback(client)
            )
        )
        watch_worker(pipe.watchdog, watch.callback(client))
        pipe.startup = asyncio.create_task(
            _startup_notice(conn, lock, paced, settings, len(allowlist))
        )
        log.info("service ready chats=%d", len(allowlist))

        if watch.failure is not None:
            return EXIT_OK  # the worker died before the client was up; run_service reports it
        remove_signal_handlers = (
            _install_signal_handlers(client) if install_signal_handlers else None
        )
        try:
            await client.run_until_disconnected()
        finally:
            if remove_signal_handlers is not None:
                remove_signal_handlers()
        return EXIT_OK
    finally:
        await client.disconnect()


async def run_service(
    settings: Settings,
    *,
    client_factory: Callable[[Settings], Any] = make_client,
    sender_factory: Callable[[Settings], Any] = make_sender,
    install_signal_handlers: bool = True,
) -> int:
    # FIRST statement, before the database is opened and before any client exists: the
    # database, WAL, spool and session files are created from here on, including on the
    # unauthorized path, so the umask must already be in force (T-01-11, T-01-20, T-03-35).
    apply_private_umask()

    conn = await open_writer(settings.db_path)
    # Bound before anything can fail, so the drain below never meets an unbound name.
    pipe = _Pipeline()
    watch = _FatalWatch()
    pipe.watch = watch
    code = EXIT_OK
    try:
        allowlist = await load_allowlist(conn)
        # Before any task, sender or client exists: the bot's own cards must never re-enter
        # ingest (D-94). Ids only, never titles.
        conflict = destination_conflict(settings, allowlist)
        if conflict:
            log.error("destination chat id is also a monitored chat ids=%s", conflict)
            return EXIT_CONFIG
        if not allowlist:
            log.warning("allowlist is empty; the service will run but ingest nothing")

        loader = make_sqlite_loader(settings.db_path, settings)
        engine = Engine(loader, await loader(), max_text_len=settings.rules_max_text_len)
        lock = asyncio.Lock()
        queue: asyncio.Queue = asyncio.Queue()
        pipe.queue = queue
        spool = Spool(settings.spool_path)
        pipe.spool = spool
        # Recovered items go in first, so they precede every live item.
        for item in spool.recover():
            queue.put_nowait(item)
        # One wake event: the worker sets it after a commit, the notifier waits on it (D-86).
        wake = asyncio.Event()
        pipe.wake = wake
        # The worker, the purge task and the notification tasks exist before the client
        # connects: the first live message finds a consumer already running.
        pipe.worker = asyncio.create_task(
            run_worker(conn, engine, queue, settings, lock, spool=spool, wake=wake)
        )
        pipe.purge = asyncio.create_task(run_purge(conn, settings, lock))

        sender = sender_factory(settings)
        pipe.sender = sender  # closed last by the drain, even if a later line raises
        # One bucket per destination chat, shared by cards, summaries, alerts and digests (D-95).
        paced = PacedSender(
            sender,
            capacity=settings.notify_chat_burst,
            per_minute=settings.notify_chat_max_per_min,
        )
        tz = ZoneInfo(settings.display_tz)
        notifier_stop = asyncio.Event()
        pipe.notifier_stop = notifier_stop
        pipe.notifier = asyncio.create_task(
            run_notifier(conn, lock, paced, settings, wake, stop=notifier_stop, tz=tz)
        )
        pipe.silence = asyncio.create_task(
            run_silence_monitor(conn, lock, paced, settings, service_start=clock.now_utc())
        )
        pipe.digest = asyncio.create_task(run_digest(conn, lock, paced, settings, tz=tz))

        client = client_factory(settings)
        watch_worker(pipe.worker, watch.callback(client))
        watch.watch_loop(pipe.notifier, client, "notifier")
        watch.watch_loop(pipe.silence, client, "silence")
        watch.watch_loop(pipe.digest, client, "digest")
        code = await _serve(
            client,
            settings,
            allowlist,
            queue,
            spool,
            watch,
            pipe=pipe,
            paced=paced,
            conn=conn,
            lock=lock,
            install_signal_handlers=install_signal_handlers,
        )
    finally:
        await _drain(pipe, conn)

    if watch.exit_code is not None and code == EXIT_OK:
        return watch.exit_code
    return code


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m shaitan.main")
    parser.add_argument(
        "--check",
        action="store_true",
        help="validate configuration, take the lock, open the database, report and exit "
        "(default: run the live service)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)

    # stdout carries UTF-8 JSON records (D-07); do not depend on the console code page.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    try:
        settings = load_settings()
    except ConfigError as exc:
        print(exc, file=sys.stderr)
        return EXIT_CONFIG

    setup_logging(settings.log_level)
    ensure_state_dir(settings.state_dir)

    try:
        lock = acquire_lock(settings.lock_path)
    except LockHeldError as exc:
        print(exc, file=sys.stderr)
        return EXIT_LOCK_HELD

    try:
        if args.check:
            asyncio.run(_preflight(settings.db_path))
            return EXIT_OK
        try:
            return asyncio.run(run_service(settings))
        except KeyboardInterrupt:
            return EXIT_OK
    finally:
        lock.release()


if __name__ == "__main__":
    sys.exit(main())
