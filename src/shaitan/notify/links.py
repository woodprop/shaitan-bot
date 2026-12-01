"""Deep links to the original message (NOTIFY-03, D-68).

Pure: only ``re`` is imported. The username comes from the ``chats`` table and the ids from
SQLite, so a value that does not look like a Telegram username is treated as absent and can
never put attacker-controlled characters into an ``href`` (T-04-02).
"""

from __future__ import annotations

import re

_USERNAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{4,31}")
_SUPERGROUP_PREFIX = "-100"


def deep_link(chat_id: int, chat_username: str | None, message_id: int) -> str | None:
    """Return a ``t.me`` link to the message, or ``None`` when none can be built.

    * a valid public username gives ``https://t.me/{username}/{message_id}``;
    * otherwise a supergroup or channel id (``-100`` followed by digits) gives
      ``https://t.me/c/{digits}/{message_id}``, which opens only for members;
    * every other id (a legacy basic group) gives ``None``.
    """
    if isinstance(message_id, bool) or not isinstance(message_id, int) or message_id <= 0:
        return None
    if chat_username is not None and _USERNAME.fullmatch(chat_username):
        return f"https://t.me/{chat_username}/{message_id}"
    if isinstance(chat_id, bool) or not isinstance(chat_id, int):
        return None
    text = str(chat_id)
    if text.startswith(_SUPERGROUP_PREFIX) and len(text) > len(_SUPERGROUP_PREFIX):
        digits = text[len(_SUPERGROUP_PREFIX) :]
        if digits.isdigit() and digits.isascii():
            return f"https://t.me/c/{digits}/{message_id}"
    return None
