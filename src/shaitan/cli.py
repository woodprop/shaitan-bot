"""Operator CLI for the chat allowlist (D-05).

    python -m shaitan.cli chats add <chat> [--title TITLE] [--username USERNAME]
    python -m shaitan.cli chats list

The allowlist stores *marked* chat ids only, the form ``event.chat_id`` yields, so a
wrong id is rejected here instead of silently matching nothing at ingest time
(Pitfall 6). The CLI uses :class:`StateSettings` (never ``Settings``), so it needs no
Telegram credentials (D-06). Exit codes: 0 success, 2 invalid input.
"""

from __future__ import annotations

import argparse
import asyncio
import re
import sys
from collections.abc import Sequence

from shaitan.config import StateSettings
from shaitan.db import add_chat, list_chats, open_db

# SQLite INTEGER PRIMARY KEY is a signed 64-bit value.
_MAX_ID_MAGNITUDE = 2**63 - 1

_MARKED_RE = re.compile(r"-\d+", re.ASCII)
_POSITIVE_RE = re.compile(r"\+?\d+", re.ASCII)
_PRIVATE_LINK_RE = re.compile(
    r"(?:https?://)?(?:www\.)?t\.me/c/(\d+)(?:[/?#].*)?", re.ASCII | re.IGNORECASE
)
_PUBLIC_LINK_RE = re.compile(
    r"(?:https?://)?(?:www\.)?t\.me/\S+", re.ASCII | re.IGNORECASE
)
_USERNAME_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]{4,31}", re.ASCII)


class ChatIdError(ValueError):
    """The operator's chat reference cannot be stored as a marked chat id."""


def normalize_chat_id(raw: str) -> int:
    """Turn operator input into a marked chat id, or raise :class:`ChatIdError`.

    * ``-100...`` and any other negative integer pass through (already marked; legacy
      basic groups use a plain negative id).
    * ``t.me/c/<id>[/<msg>]`` becomes ``-100<id>``.
    * Zero, positive ids, ``@name`` and ``t.me/<name>`` are rejected.
    """
    text = raw.strip()

    if _MARKED_RE.fullmatch(text):
        value = int(text)
        if value == 0 or abs(value) > _MAX_ID_MAGNITUDE:
            raise ChatIdError(f"chat id {text!r} is out of range")
        return value

    if _POSITIVE_RE.fullmatch(text):
        raise ChatIdError(
            f"{text!r} is not a marked chat id: Telegram events report supergroups and "
            "channels as -100<id>. Pass the id in the -100 form (for example "
            f"-100{text.lstrip('+')}) or paste a t.me/c/<id>/<message> link."
        )

    link = _PRIVATE_LINK_RE.fullmatch(text)
    if link:
        digits = link.group(1)
        if int(digits) == 0:
            raise ChatIdError(f"{text!r} does not contain a valid chat id")
        value = -int("100" + digits)
        if abs(value) > _MAX_ID_MAGNITUDE:
            raise ChatIdError(f"chat id from {text!r} is out of range")
        return value

    if text.startswith("@") or _PUBLIC_LINK_RE.fullmatch(text):
        raise ChatIdError(
            f"{text!r} is a username or public link; usernames cannot be resolved "
            "offline, so a numeric chat id is required. Pass the -100 form of the id "
            "or a t.me/c/<id>/<message> link."
        )

    raise ChatIdError(
        f"cannot understand {raw!r} as a chat id. Expected a negative marked id "
        "(-1001234567890) or a t.me/c/<id>/<message> link."
    )


def _normalize_username(raw: str | None) -> str | None:
    if raw is None:
        return None
    name = raw.strip().removeprefix("@")
    if not _USERNAME_RE.fullmatch(name):
        raise ChatIdError(
            f"invalid username {raw!r}: expected 5 to 32 letters, digits or "
            "underscores, starting with a letter."
        )
    return name


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m shaitan.cli", description="Manage the Shaitan chat allowlist."
    )
    groups = parser.add_subparsers(dest="group", required=True)

    chats = groups.add_parser("chats", help="chat allowlist")
    actions = chats.add_subparsers(dest="action", required=True)

    add = actions.add_parser("add", help="add a chat or update its title/username")
    add.add_argument("chat", help="marked chat id (-100...) or t.me/c/<id>/... link")
    add.add_argument("--title", help="human-readable chat title")
    add.add_argument("--username", help="public username, with or without @")

    actions.add_parser("list", help="print the allowlist, one tab-separated row per chat")
    return parser


def _tsv_field(value: object) -> str:
    """Render a column; tabs and line breaks inside titles must not break the row shape."""
    if value is None:
        return ""
    return " ".join(str(value).replace("	", " ").splitlines())


async def _chats_add(
    chat_id: int, title: str | None, username: str | None
) -> str | None:
    """Upsert the chat and return the title that ended up stored."""
    settings = StateSettings()
    conn = await open_db(settings.db_path)
    try:
        # add_chat overwrites title/username, so keep stored values the operator omitted.
        existing = {c.id: c for c in await list_chats(conn)}.get(chat_id)
        if existing is not None:
            title = title if title is not None else existing.title
            username = username if username is not None else existing.username
        await add_chat(conn, chat_id, title, username)
        return title
    finally:
        await conn.close()


async def _chats_list() -> list[str]:
    settings = StateSettings()
    conn = await open_db(settings.db_path)
    try:
        chats = await list_chats(conn)
    finally:
        await conn.close()
    return [
        "\t".join(
            _tsv_field(v) for v in (c.id, c.title, c.username, c.added_at)
        )
        for c in chats
    ]


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:  # argparse exits with 2 on usage errors
        return exc.code if isinstance(exc.code, int) else 2

    if args.action == "add":
        try:
            chat_id = normalize_chat_id(args.chat)
            username = _normalize_username(args.username)
        except ChatIdError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        title = asyncio.run(_chats_add(chat_id, args.title, username))
        print(f"added chat id={chat_id} title={_tsv_field(title)}")
        return 0

    for line in asyncio.run(_chats_list()):
        print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
