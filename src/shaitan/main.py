"""Service entry point. Run as ``python -m shaitan.main`` (never by file path, Pitfall 14).

Startup guard order is fixed: configuration, logging, state directory, instance lock,
then database work. A bad configuration stops startup before anything else is touched.

``run_service`` is the composition root of the ingest-to-lead pipeline (D-42). Startup order:
owner-only umask, writer connection, allowlist, rule engine, one shared write lock, the
unbounded queue, the crash spool (recovered items are queued before anything live), the worker
task and the purge task, and only then the Telegram client, its connection and the handlers.
Shutdown order: the client disconnects, the stop sentinel is queued and the worker awaited so
every earlier item is committed, the purge task is cancelled, the spool and the connection are
closed. A dead worker disconnects the client and ends the run with ``EXIT_WORKER_FAILED``.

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
from collections.abc import Callable
from pathlib import Path
from typing import Any

import aiosqlite

from shaitan.config import ConfigError, Settings, load_settings
from shaitan.db import Chat, load_allowlist, open_db
from shaitan.ingest import register_edit_delete, register_ingest
from shaitan.lead.items import WORKER_STOP
from shaitan.lead.purge import run_purge
from shaitan.lead.spool import Spool
from shaitan.lead.store import open_writer
from shaitan.lead.worker import run_worker, watch_worker
from shaitan.logging import setup_logging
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


class _WorkerWatch:
    """Remembers that the worker task died and disconnects the client when it does (D-49)."""

    def __init__(self) -> None:
        self.failure: BaseException | None = None
        self._tasks: set[asyncio.Future[Any]] = set()

    def callback(self, client: Any) -> Callable[[BaseException], None]:
        def on_failure(exc: BaseException) -> None:
            self.failure = exc
            # Telethon's disconnect() may return a Future, not a coroutine (see the signal
            # handler above), so ensure_future rather than create_task.
            task = asyncio.ensure_future(client.disconnect())
            self._tasks.add(task)
            task.add_done_callback(self._finished)

        return on_failure

    def _finished(self, task: asyncio.Future[Any]) -> None:
        self._tasks.discard(task)
        if not task.cancelled():
            task.exception()  # mark retrieved; a failing disconnect must not log twice


def _step_failed(step: str, exc: BaseException) -> None:
    """Log one failed shutdown step by name and exception type only (no value, no text)."""
    log.error("shutdown step failed step=%s exc_type=%s", step, type(exc).__name__)


async def _drain(
    worker: asyncio.Task[Any] | None,
    queue: asyncio.Queue | None,
    purge: asyncio.Task[Any] | None,
    spool: Spool | None,
    conn: aiosqlite.Connection,
) -> None:
    """Stop the pipeline in order: worker, purge task, spool, connection (D-42, D-39).

    Runs from a ``finally`` and may therefore start with only part of the pipeline built:
    every resource but ``conn`` is optional and its step runs only when it exists. Each step
    is isolated, so a failing step is logged and never skips a later one or replaces the
    exception already propagating.
    """
    if worker is not None and queue is not None:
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
    if purge is not None:
        try:
            purge.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await purge
        except Exception as exc:  # noqa: BLE001 - one failed step never skips the next
            _step_failed("purge", exc)
    if spool is not None:
        try:
            spool.close()
        except Exception as exc:  # noqa: BLE001
            _step_failed("spool", exc)
    try:
        await conn.close()
    except Exception as exc:  # noqa: BLE001
        _step_failed("connection", exc)


async def _serve(
    client: Any,
    settings: Settings,
    allowlist: dict[int, Chat],
    queue: asyncio.Queue,
    spool: Spool,
    watch: _WorkerWatch,
    *,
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
    install_signal_handlers: bool = True,
) -> int:
    # FIRST statement, before the database is opened and before any client exists: the
    # database, WAL, spool and session files are created from here on, including on the
    # unauthorized path, so the umask must already be in force (T-01-11, T-01-20, T-03-35).
    apply_private_umask()

    conn = await open_writer(settings.db_path)
    # Bound before anything can fail, so the drain below never meets an unbound name.
    queue: asyncio.Queue | None = None
    worker: asyncio.Task[Any] | None = None
    purge: asyncio.Task[Any] | None = None
    spool: Spool | None = None
    watch = _WorkerWatch()
    code = EXIT_OK
    try:
        allowlist = await load_allowlist(conn)
        if not allowlist:
            log.warning("allowlist is empty; the service will run but ingest nothing")

        loader = make_sqlite_loader(settings.db_path, settings)
        engine = Engine(loader, await loader(), max_text_len=settings.rules_max_text_len)
        lock = asyncio.Lock()
        queue = asyncio.Queue()
        spool = Spool(settings.spool_path)
        # Recovered items go in first, so they precede every live item.
        for item in spool.recover():
            queue.put_nowait(item)
        # The worker and the purge task exist before the client connects: the first live
        # message finds a consumer already running.
        worker = asyncio.create_task(run_worker(conn, engine, queue, settings, lock, spool=spool))
        purge = asyncio.create_task(run_purge(conn, settings, lock))

        client = client_factory(settings)
        watch_worker(worker, watch.callback(client))
        code = await _serve(
            client,
            settings,
            allowlist,
            queue,
            spool,
            watch,
            install_signal_handlers=install_signal_handlers,
        )
    finally:
        await _drain(worker, queue, purge, spool, conn)

    if watch.failure is not None and code == EXIT_OK:
        return EXIT_WORKER_FAILED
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
