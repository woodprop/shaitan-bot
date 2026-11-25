"""Logging setup (D-10, D-14).

stdout is the JSON-lines data channel, so every log record goes to stderr. journald
captures both streams of the systemd service.
"""

from __future__ import annotations

import logging
import sys
from datetime import UTC, datetime

_HANDLER_MARK = "_shaitan_handler"


class _UtcFormatter(logging.Formatter):
    """``<UTC timestamp>Z level logger message``."""

    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:
        moment = datetime.fromtimestamp(record.created, UTC)
        return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{int(record.msecs):03d}Z"


def setup_logging(level_name: str) -> None:
    """Install one stderr handler; telethon at WARNING, the ``shaitan`` namespace at ``level_name``.

    Safe to call repeatedly: the handler is replaced, never duplicated. Never log the phone,
    api_hash or session content anywhere.
    """
    root = logging.getLogger()
    for handler in list(root.handlers):
        if getattr(handler, _HANDLER_MARK, False):
            root.removeHandler(handler)

    handler = logging.StreamHandler(sys.stderr)
    setattr(handler, _HANDLER_MARK, True)
    handler.setFormatter(
        _UtcFormatter("%(asctime)s %(levelname)s %(name)s %(message)s")
    )
    root.addHandler(handler)
    if root.level == logging.NOTSET or root.level > logging.WARNING:
        root.setLevel(logging.WARNING)

    logging.getLogger("telethon").setLevel(logging.WARNING)
    logging.getLogger("shaitan").setLevel(level_name.upper())
