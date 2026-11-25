"""Single-instance guard (SESS-02), state-directory creation, the pinned Telethon client
factory (SESS-05, INGEST-02) and owner-only session-file helpers (T-01-11).

The lock is a kernel-held exclusive lock on ``${STATE_DIR}/shaitan.lock``. There is no PID
file: the kernel releases the lock when the holder dies, so ``kill -9`` needs no cleanup.

The backend is chosen once by platform: ``msvcrt.locking`` on Windows (dev host) and
``fcntl.flock`` elsewhere (the Linux VPS). Only the matching module is imported because
``fcntl`` does not exist on Windows (Pitfall 8).
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from types import TracebackType
from typing import TYPE_CHECKING, Self

from telethon import TelegramClient

from shaitan.config import (
    APP_VERSION,
    DEVICE_MODEL,
    LANG_CODE,
    SYSTEM_LANG_CODE,
    SYSTEM_VERSION,
)

if TYPE_CHECKING:
    from shaitan.config import Settings

SESSION_SUFFIX = ".session"
PRIVATE_FILE_MODE = 0o600

if sys.platform == "win32":
    import msvcrt

    def _try_lock(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)

    def _unlock(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)

else:
    import fcntl

    def _try_lock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _unlock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)


class LockHeldError(RuntimeError):
    """Another process already holds the instance lock."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        super().__init__(
            f"Another instance is holding the lock at {self.path}; refusing to start."
        )


class InstanceLock:
    """Exclusive, non-blocking, kernel-held lock on a file. Also a context manager."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._fd: int | None = None

    @property
    def held(self) -> bool:
        return self._fd is not None

    def acquire(self) -> InstanceLock:
        if self._fd is not None:
            return self
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT)
        try:
            _try_lock(fd)
        except OSError as exc:
            os.close(fd)
            raise LockHeldError(self.path) from exc
        except BaseException:
            os.close(fd)
            raise
        self._fd = fd
        return self

    def release(self) -> None:
        fd, self._fd = self._fd, None
        if fd is None:
            return
        try:
            _unlock(fd)
        finally:
            os.close(fd)

    def __enter__(self) -> Self:
        return self.acquire()

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.release()


def ensure_state_dir(path: Path) -> Path:
    """Create the state directory tree (mode 0o700 on POSIX; the mode is ignored on Windows)."""
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def acquire_lock(path: Path) -> InstanceLock:
    """Take the instance lock at ``path`` or raise :class:`LockHeldError`."""
    path = Path(path)
    ensure_state_dir(path.parent)
    return InstanceLock(path).acquire()


def make_client(settings: Settings) -> TelegramClient:
    """Build the one Telethon client used by both ``login.py`` and the service.

    The identity strings come from module constants (D-11, D-12) and every
    identity-bearing parameter is passed explicitly so no Telethon default (library
    version, ``en`` system language) leaks to Telegram (Pitfalls 1, 2).

    ``catch_up=False`` is hardcoded (D-01): there is deliberately no parameter,
    setting or flag that changes it (D-02).
    """
    return TelegramClient(
        # Telethon appends ".session" itself.
        str(settings.session_path),
        settings.tg_api_id,
        settings.tg_api_hash.get_secret_value(),
        device_model=DEVICE_MODEL,
        system_version=SYSTEM_VERSION,
        app_version=APP_VERSION,
        lang_code=LANG_CODE,
        system_lang_code=SYSTEM_LANG_CODE,
        sequential_updates=True,
        catch_up=False,
        flood_sleep_threshold=60,
    )


def session_file(settings: Settings) -> Path:
    """Path of the Telethon session file (``<state_dir>/shaitan.session``)."""
    # String append, not with_suffix: it must match how Telethon names the file.
    return Path(str(settings.session_path) + SESSION_SUFFIX)


def _session_artifacts(settings: Settings) -> list[Path]:
    main = session_file(settings)
    return [main, main.with_name(main.name + "-journal")]


def apply_private_umask() -> int | None:
    """Make every file this process creates from now on owner-only (umask ``0o077``).

    Must run before the Telethon client is constructed: ``SQLiteSession`` creates the
    session file (and writes the auth key) during construction and ``connect()``, so a
    chmod after ``start()`` would leave a window at the inherited umask. Process-wide
    and intentionally not restored by production code.

    Returns the previous mask on POSIX so callers and tests can restore it. On Windows
    POSIX modes do not apply, so this does nothing and returns ``None``.
    """
    if os.name == "nt":
        return None
    return os.umask(0o077)


def session_is_private(path: Path) -> bool:
    """True when no group or other permission bit is set on ``path``.

    On Windows POSIX modes do not apply, so this always returns ``True``.
    """
    if os.name == "nt":
        return True
    return (os.stat(path).st_mode & 0o077) == 0


def restrict_session_permissions(settings: Settings) -> list[Path]:
    """Set the session file and its ``-journal`` sibling to ``0o600``.

    Skips any that does not exist (so it also repairs a copied-in session file with
    looser permissions) and returns the paths whose mode it changed. On Windows this is
    a no-op returning ``[]`` because POSIX modes do not apply.
    """
    if os.name == "nt":
        return []
    changed: list[Path] = []
    for path in _session_artifacts(settings):
        try:
            current = os.stat(path).st_mode & 0o777
        except FileNotFoundError:
            continue
        if current != PRIVATE_FILE_MODE:
            os.chmod(path, PRIVATE_FILE_MODE)
            changed.append(path)
    return changed
