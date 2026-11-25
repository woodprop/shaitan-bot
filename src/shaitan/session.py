"""Single-instance guard (SESS-02) and state-directory creation.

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
from typing import Self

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
