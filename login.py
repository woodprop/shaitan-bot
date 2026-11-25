"""One-time interactive Telegram login (SESS-01). Run on the VPS as ``uv run python login.py``.

This is the only module in the project allowed to call ``client.start()``: it prompts for
the login code and the 2FA password. The service never does; it only connects and checks
``is_user_authorized()``.

It builds the client through the same :func:`shaitan.session.make_client` factory and
takes the same exclusive lock as the service, so the identity sent to Telegram is
identical and the session file is never opened by two processes (T-01-13).

Nothing typed here is stored. The phone, the code, the password and ``api_hash`` are
never printed or logged; RPC errors are reported by class name only (T-01-12).

Exit codes: 0 success, 1 Telegram error or insecure session file, 2 configuration,
3 lock held, 130 aborted.
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import sys
from collections.abc import Callable
from typing import Any

from telethon.errors import FloodWaitError, RPCError

from shaitan.config import ConfigError, Settings, device_summary, load_settings
from shaitan.logging import setup_logging
from shaitan.main import EXIT_CONFIG, EXIT_LOCK_HELD, EXIT_OK
from shaitan.session import (
    LockHeldError,
    acquire_lock,
    apply_private_umask,
    ensure_state_dir,
    make_client,
    restrict_session_permissions,
    session_file,
    session_is_private,
)

EXIT_LOGIN_FAILED = 1
EXIT_ABORTED = 130


def _ask_code() -> str:
    """Read the login code from the terminal. Module-level so tests can replace it."""
    return input("Enter the login code Telegram sent you: ").strip()


def _ask_password() -> str:
    """Read the 2FA password without echo. Module-level so tests can replace it."""
    return getpass.getpass("Two-step verification password (input hidden): ")


def _report_rpc_error(exc: RPCError) -> None:
    # Class name only: str(exc) can echo request details (T-01-12).
    line = f"Login failed: Telegram returned {type(exc).__name__}"
    if isinstance(exc, FloodWaitError):
        line += f" (wait {exc.seconds} seconds before trying again)"
    print(line, file=sys.stderr)


def _check_private(settings: Settings) -> bool:
    restrict_session_permissions(settings)
    path = session_file(settings)
    if path.exists() and not session_is_private(path):
        print(
            f"Login failed: session file {path} is not owner-only; "
            "refusing to continue.",
            file=sys.stderr,
        )
        return False
    return True


async def run_login(
    settings: Settings, *, client_factory: Callable[[Settings], Any] = make_client
) -> int:
    # FIRST statement, before any client exists: the session file is created during
    # client construction and connect(), so the umask must already be in force (T-01-11).
    apply_private_umask()

    client = client_factory(settings)
    try:
        await client.connect()
        # Second guard: repair a pre-existing, looser session file.
        if not _check_private(settings):
            return EXIT_LOGIN_FAILED

        if await client.is_user_authorized():
            print("Session is already authorized; nothing to do (start() not called).")
        else:
            await client.start(
                phone=settings.tg_account_phone,
                code_callback=_ask_code,
                password=_ask_password,
            )
        if not _check_private(settings):
            return EXIT_LOGIN_FAILED

        me = await client.get_me()
        print(f"Logged in: user_id={me.id}")
        print(f"Session file: {session_file(settings).resolve()}")
        print(f"Device identity: {device_summary()}")
        print(
            "Next: open Telegram, Settings, Devices (Active Sessions) and confirm "
            "exactly one entry for this login."
        )
        return EXIT_OK
    except RPCError as exc:
        _report_rpc_error(exc)
        return EXIT_LOGIN_FAILED
    except (EOFError, KeyboardInterrupt):
        print("login aborted", file=sys.stderr)
        return EXIT_ABORTED
    finally:
        await client.disconnect()


def main(argv: list[str] | None = None) -> int:
    argparse.ArgumentParser(
        prog="login.py",
        description="One-time interactive Telegram login (stop the service first).",
    ).parse_args(argv)

    try:
        settings = load_settings(require_phone=True)
    except ConfigError as exc:
        print(exc, file=sys.stderr)
        return EXIT_CONFIG

    setup_logging(settings.log_level)
    ensure_state_dir(settings.state_dir)

    try:
        lock = acquire_lock(settings.lock_path)
    except LockHeldError as exc:
        print(f"{exc} Stop the service first, then run login.py again.", file=sys.stderr)
        return EXIT_LOCK_HELD

    try:
        return asyncio.run(run_login(settings))
    except KeyboardInterrupt:
        print("login aborted", file=sys.stderr)
        return EXIT_ABORTED
    finally:
        lock.release()


if __name__ == "__main__":
    raise SystemExit(main())
