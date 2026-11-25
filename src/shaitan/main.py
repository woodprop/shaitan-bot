"""Service entry point. Run as ``python -m shaitan.main`` (never by file path, Pitfall 14).

Startup guard order is fixed: configuration, logging, state directory, instance lock,
then database work. A bad configuration stops startup before anything else is touched.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from pathlib import Path

from shaitan.config import ConfigError, load_settings
from shaitan.db import load_allowlist, open_db
from shaitan.logging import setup_logging
from shaitan.session import LockHeldError, acquire_lock, ensure_state_dir

EXIT_OK = 0
EXIT_CONFIG = 2
EXIT_LOCK_HELD = 3

log = logging.getLogger("shaitan.main")


async def _preflight(db_path: Path) -> None:
    conn = await open_db(db_path)
    try:
        allowlist = await load_allowlist(conn)
    finally:
        await conn.close()
    log.info("preflight ok chats=%d db=%s", len(allowlist), db_path)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m shaitan.main")
    # --check is the only mode until the live mode lands (plan 01-04).
    parser.add_argument(
        "--check",
        action="store_true",
        required=True,
        help="validate configuration, take the lock, open the database, report and exit",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    _build_parser().parse_args(argv)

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
        asyncio.run(_preflight(settings.db_path))
    finally:
        lock.release()
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
