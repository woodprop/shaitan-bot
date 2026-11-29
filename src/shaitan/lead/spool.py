"""Skeleton."""

from __future__ import annotations

import os  # noqa: F401
from pathlib import Path

from shaitan.lead.items import IngestedMessage

COMPACT_AFTER = 64


class Spool:
    def __init__(self, path: Path, *, compact_after: int = COMPACT_AFTER) -> None:
        self.path = path

    @property
    def pending(self) -> int:
        return 0

    def recover(self) -> list[IngestedMessage]:
        return []

    def append(self, item: IngestedMessage) -> None:
        return None

    def done(self) -> None:
        return None

    def close(self) -> None:
        return None
