"""Service entry point. Run as ``python -m shaitan.main`` (never by file path, Pitfall 14).

Startup guard order is fixed: configuration, logging, state directory, instance lock,
then database work. A bad configuration stops startup before anything else is touched.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from shaitan.config import ConfigError, Settings, load_settings
from shaitan.db import load_allowlist, open_db
from shaitan.ingest import register_ingest
from shaitan.logging import setup_logging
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


async def run_service(
    settings: Settings,
    *,
    client_factory: Callable[[Settings], Any] = make_client,
    install_signal_handlers: bool = True,
) -> int:
    # FIRST statement, before the database is opened and before any client exists: the
    # session file is created during client construction and connect(), including on the
    # unauthorized path below, so the umask must already be in force (T-01-11, T-01-20).
    apply_private_umask()

    conn = await open_db(settings.db_path)
    try:
        allowlist = await load_allowlist(conn)
    finally:
        await conn.close()
    if not allowlist:
        log.warning("allowlist is empty; the service will run but ingest nothing")

    client = client_factory(settings)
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

        register_ingest(client, allowlist)
        log.info("service ready chats=%d", len(allowlist))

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
