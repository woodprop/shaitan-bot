"""Lead identifiers (D-36).

``lead_id`` is a canonical 36-character UUID version 7 string. UUIDv7 puts a millisecond
timestamp in the high bits and a monotonic counter behind it, so ids minted back to back
are distinct and sort as strings in creation order. ``uuid.uuid7`` is stdlib from
Python 3.14, which is the project floor.
"""

from __future__ import annotations

import uuid


def new_lead_id() -> str:
    """Mint a new lead id: ``str(uuid.uuid7())``, 36 characters, never empty."""
    return str(uuid.uuid7())
