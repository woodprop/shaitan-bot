"""Crash spool: accepted messages survive a kill between enqueue and commit (D-54, INGEST-05).

The handler appends every accepted message as one fsynced JSON line before it enqueues the
item. At the next start :meth:`Spool.recover` returns the lines still on disk, in order, so the
composition root can enqueue them ahead of live items. The worker calls :meth:`Spool.done`
after each spooled item, in FIFO order: when nothing is pending the file is truncated to zero
bytes, and while a backlog keeps it from ever emptying it is atomically rewritten once
``compact_after`` committed lines have piled up.

Local file I/O only: no network and no SQLite. The file and its compaction sibling are created
with mode 0600. Nothing here logs message text, a record or an exception value: only line
numbers, byte counts and exception type names (research V12, D-44).

Everything runs on the one event loop thread and each call is synchronous, so appends and
releases never interleave inside a call.
"""

from __future__ import annotations

import json
import logging
import os
from collections import deque
from pathlib import Path

from shaitan.lead.items import IngestedMessage, from_record, to_record

logger = logging.getLogger("shaitan.lead.spool")

# Internal file-hygiene tuning, not a behavioural setting (the D-41 knobs live on
# StateSettings): how many committed lines may stay in the file under a sustained backlog.
COMPACT_AFTER = 64

PRIVATE_FILE_MODE = 0o600
COMPACT_SUFFIX = ".compact"


def _binary_flag() -> int:
    return getattr(os, "O_BINARY", 0)


class Spool:
    """An append-only file of accepted, not yet committed messages."""

    def __init__(self, path: Path, *, compact_after: int = COMPACT_AFTER) -> None:
        self._path = Path(path)
        self._compact_after = compact_after
        self._fd: int | None = None
        # Encoded lines (newline included) of the messages not yet processed, oldest first.
        self._lines: deque[bytes] = deque()
        self._committed = 0
        self._recovered = False
        self._closed = False

    @property
    def pending(self) -> int:
        """Number of spooled messages whose processing has not been reported by done()."""
        return len(self._lines)

    @property
    def _temp_path(self) -> Path:
        return self._path.with_name(self._path.name + COMPACT_SUFFIX)

    def recover(self) -> list[IngestedMessage]:
        """Read the file back, repair its tail and open it for appending.

        Returns the valid items in file order, each marked spooled and recovered. A torn final
        line is cut off; a corrupt complete line is skipped with a warning naming its number.
        """
        if self._recovered:
            raise RuntimeError("spool was already recovered")
        self._path.parent.mkdir(parents=True, exist_ok=True)
        # A leftover of a crash during compaction; the main file is authoritative because the
        # replace is atomic, so the sibling is never read.
        self._temp_path.unlink(missing_ok=True)
        data = self._path.read_bytes() if self._path.exists() else b""
        *complete, tail = data.split(b"\n")

        items: list[IngestedMessage] = []
        self._lines.clear()
        for number, raw in enumerate(complete, start=1):
            if not raw.strip():
                continue
            try:
                item = from_record(json.loads(raw))
            except (ValueError, TypeError, RecursionError):
                logger.warning("spool line %d is corrupt and was skipped", number)
                continue
            items.append(item)
            self._lines.append(raw + b"\n")

        fd = self._open_main()
        self._fd = fd
        if tail:
            logger.warning("spool discarded a torn final line bytes=%d", len(tail))
        if not items:
            if data:
                os.ftruncate(fd, 0)
                os.fsync(fd)
        elif tail:
            os.ftruncate(fd, len(data) - len(tail))
            os.fsync(fd)
        self._committed = 0
        self._recovered = True
        return items

    def append(self, item: IngestedMessage) -> None:
        """Write one line and fsync it; on any failure leave the file as it was and re-raise."""
        fd = self._writable()
        line = (
            json.dumps(to_record(item), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            + b"\n"
        )
        # The descriptor is opened for appending, so this size is where the line starts.
        start = os.fstat(fd).st_size
        try:
            self._write_all(fd, line)
            os.fsync(fd)
        except BaseException:
            self._roll_back(fd, start)
            raise
        self._lines.append(line)

    def done(self) -> None:
        """Release the oldest pending line: truncate when empty, compact past the bound."""
        if not self._lines:
            return
        self._lines.popleft()
        self._committed += 1
        if not self._lines:
            fd = self._writable()
            os.ftruncate(fd, 0)
            os.fsync(fd)
            self._committed = 0
        elif self._committed >= self._compact_after:
            self._compact()

    def close(self) -> None:
        """Close the descriptor; safe to call repeatedly or before recover()."""
        self._closed = True
        fd, self._fd = self._fd, None
        if fd is not None:
            os.close(fd)

    # --- internals -------------------------------------------------------------------

    def _open_main(self) -> int:
        flags = os.O_RDWR | os.O_CREAT | os.O_APPEND | _binary_flag()
        fd = os.open(self._path, flags, PRIVATE_FILE_MODE)
        if hasattr(os, "fchmod"):
            # An older file may predate the private umask; the mode never stays loose.
            os.fchmod(fd, PRIVATE_FILE_MODE)
        return fd

    def _writable(self) -> int:
        if not self._recovered or self._closed:
            raise RuntimeError("spool is not open: call recover() first and do not close it")
        if self._fd is None:  # a compaction closed it and could not reopen it
            self._fd = self._open_main()
        return self._fd

    @staticmethod
    def _write_all(fd: int, data: bytes) -> None:
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise OSError("spool write made no progress")
            view = view[written:]

    @staticmethod
    def _roll_back(fd: int, size: int) -> None:
        """Cut the file back to ``size``; a failure here is logged and never replaces the cause.

        A fragment left by a failed rollback is a torn tail that recover() cuts at the next
        start, or one corrupt line that recover() skips; compaction or a truncate-to-zero
        rebuilds the file without it.
        """
        try:
            os.ftruncate(fd, size)
        except Exception as exc:  # noqa: BLE001 - never mask the original append failure
            logger.error("spool rollback failed exc_type=%s", type(exc).__name__)

    def _compact(self) -> None:
        """Rewrite the file to hold only the pending lines; failures are logged and retried."""
        temp = self._temp_path
        try:
            flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | _binary_flag()
            temp_fd = os.open(temp, flags, PRIVATE_FILE_MODE)
            try:
                self._write_all(temp_fd, b"".join(self._lines))
                os.fsync(temp_fd)
            finally:
                os.close(temp_fd)
            fd, self._fd = self._fd, None
            if fd is not None:
                os.close(fd)
            os.replace(temp, self._path)
            self._fsync_directory()
            self._fd = self._open_main()
            self._committed = 0
        except OSError as exc:
            logger.warning("spool compaction failed exc_type=%s", type(exc).__name__)
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                pass
            if self._fd is None:
                try:
                    self._fd = self._open_main()
                except OSError as reopen_exc:
                    # append() reopens lazily, so the spool stays usable.
                    logger.warning("spool reopen failed exc_type=%s", type(reopen_exc).__name__)

    def _fsync_directory(self) -> None:
        """Make the replace durable; best effort and POSIX only."""
        if not hasattr(os, "O_DIRECTORY"):
            return
        try:
            dir_fd = os.open(self._path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
