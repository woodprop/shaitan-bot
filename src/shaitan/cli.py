"""Operator CLI for the chat allowlist (D-05) and the rule tables (RULE-03 to RULE-06).

    python -m shaitan.cli chats add <chat> [--title TITLE] [--username USERNAME]
    python -m shaitan.cli chats list
    python -m shaitan.cli chats silence <chat> <seconds|off|default>
    python -m shaitan.cli niches add <name>
    python -m shaitan.cli niches list
    python -m shaitan.cli keywords add <niche> <pattern>
    python -m shaitan.cli keywords list [--niche <niche>]
    python -m shaitan.cli keywords remove <id>
    python -m shaitan.cli stopwords add <pattern> (--global | --niche <niche>)
    python -m shaitan.cli stopwords list [--niche <niche>]
    python -m shaitan.cli stopwords remove <id>
    python -m shaitan.cli regexes add <niche> <pattern>
    python -m shaitan.cli regexes list [--niche <niche>]
    python -m shaitan.cli regexes remove <id>
    python -m shaitan.cli niches map <niche> <chat>
    python -m shaitan.cli niches unmap <niche> <chat>
    python -m shaitan.cli niches mappings

The allowlist stores *marked* chat ids only, the form ``event.chat_id`` yields, so a
wrong id is rejected here instead of silently matching nothing at ingest time
(Pitfall 6). The CLI uses :class:`StateSettings` (never ``Settings``), so it needs no
Telegram credentials (D-06). Exit codes: 0 success, 2 invalid input.

A niche is addressed by id or by name. Keywords go through the shared grammar validator
with the configured minimum length, so the CLI and the future admin bot cannot drift.
Interactive output (tab-separated rows and one-line confirmations on stdout, errors on
stderr) follows the Phase 1 ``chats`` precedent: this is an operator tool, not a data
channel. A pattern that starts with ``-`` is passed after ``--``.
"""

from __future__ import annotations

import argparse
import asyncio
import re
import sqlite3
import sys
from collections.abc import Awaitable, Callable, Sequence

import aiosqlite
from pydantic import ValidationError

from shaitan.config import StateSettings
from shaitan.db import (
    add_chat,
    add_keyword,
    add_niche,
    add_regex,
    add_stopword,
    chat_exists,
    find_niche_id,
    list_chat_niches,
    list_chats,
    list_keywords,
    list_niches,
    list_regexes,
    list_stopwords,
    map_chat_niche,
    open_db,
    remove_keyword,
    remove_regex,
    remove_stopword,
    set_chat_silence,
    unmap_chat_niche,
)
from shaitan.rules.grammar import (
    GrammarError,
    PatternSpec,
    validate_keyword,
    validate_stopword,
)
from shaitan.rules.regex_lint import lint_regex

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
_DIGITS_RE = re.compile(r"[0-9]+", re.ASCII)

_MAX_NICHE_NAME_LEN = 64


class _CliError(Exception):
    """A rejected command: every message is printed as ``error: <message>``; exit code 2."""

    def __init__(self, *messages: str) -> None:
        super().__init__(messages[0] if messages else "")
        self.messages = messages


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
        prog="python -m shaitan.cli",
        description="Manage the Shaitan chat allowlist, niches and matching rules.",
    )
    groups = parser.add_subparsers(dest="group", required=True)

    chats = groups.add_parser("chats", help="chat allowlist")
    actions = chats.add_subparsers(dest="action", required=True)

    add = actions.add_parser("add", help="add a chat or update its title/username")
    add.add_argument("chat", help="marked chat id (-100...) or t.me/c/<id>/... link")
    add.add_argument("--title", help="human-readable chat title")
    add.add_argument("--username", help="public username, with or without @")
    add.set_defaults(handler=_cmd_chats_add)

    listing = actions.add_parser(
        "list", help="print the allowlist, one tab-separated row per chat"
    )
    listing.set_defaults(handler=_cmd_chats_list)

    silence = actions.add_parser(
        "silence", help="set how long a chat may stay silent before an alert (D-98)"
    )
    silence.add_argument("chat", help="marked chat id (-100...) or t.me/c/<id>/... link")
    silence.add_argument(
        "value", help="seconds from 60 to 31536000, off (never alert), or default"
    )
    silence.set_defaults(handler=_cmd_chats_silence)

    niches = groups.add_parser("niches", help="niches (lead categories) and chat mappings")
    actions = niches.add_subparsers(dest="action", required=True)
    add = actions.add_parser("add", help="create a niche")
    add.add_argument("name", help="niche name (not purely digits, at most 64 characters)")
    add.set_defaults(handler=_cmd_niches_add)
    listing = actions.add_parser(
        "list", help="print the niches, one tab-separated row each"
    )
    listing.set_defaults(handler=_cmd_niches_list)
    for verb, handler, text in (
        ("map", _cmd_niches_map, "map a chat from the allowlist to a niche"),
        ("unmap", _cmd_niches_unmap, "remove a chat-to-niche mapping"),
    ):
        mapper = actions.add_parser(verb, help=text)
        mapper.add_argument("niche", help="niche id or name")
        mapper.add_argument("chat", help="marked chat id (-100...) or t.me/c/<id>/... link")
        mapper.set_defaults(handler=handler)
    mappings = actions.add_parser(
        "mappings", help="print chat_id and niche_id pairs, one tab-separated row each"
    )
    mappings.set_defaults(handler=_cmd_niches_mappings)

    keywords = groups.add_parser("keywords", help="niche keywords")
    actions = keywords.add_subparsers(dest="action", required=True)
    add = actions.add_parser(
        "add",
        help="add a keyword: a word, a word* prefix, or a multi-word phrase",
        description="Add a keyword. Put -- before a pattern that starts with '-'.",
    )
    add.add_argument("niche", help="niche id or name")
    add.add_argument("pattern", help="word, word* or an exact phrase")
    add.set_defaults(handler=_cmd_keywords_add)
    listing = actions.add_parser(
        "list", help="print keywords, one tab-separated row each"
    )
    listing.add_argument("--niche", help="only this niche (id or name)")
    listing.set_defaults(handler=_cmd_keywords_list)
    _add_remove_parser(actions, "keyword", remove_keyword)

    stopwords = groups.add_parser(
        "stopwords", help="stop-words that veto a niche match (global or per niche)"
    )
    actions = stopwords.add_subparsers(dest="action", required=True)
    add = actions.add_parser(
        "add",
        help="add a stop-word with the keyword grammar, global or for one niche",
        description="Add a stop-word. Put -- before a pattern that starts with '-'.",
    )
    add.add_argument("pattern", help="word, word* or an exact phrase")
    scope = add.add_mutually_exclusive_group(required=True)
    scope.add_argument(
        "--global", dest="is_global", action="store_true", help="applies to every niche"
    )
    scope.add_argument("--niche", help="applies to this niche only (id or name)")
    add.set_defaults(handler=_cmd_stopwords_add)
    listing = actions.add_parser(
        "list", help="print stop-words, one tab-separated row each"
    )
    listing.add_argument(
        "--niche", help="only this niche's stop-words plus the global ones"
    )
    listing.set_defaults(handler=_cmd_stopwords_list)
    _add_remove_parser(actions, "stopword", remove_stopword)

    regexes = groups.add_parser("regexes", help="per-niche regular expressions")
    actions = regexes.add_subparsers(dest="action", required=True)
    add = actions.add_parser(
        "add",
        help="add a regex to a niche after the safety lint",
        description="Add a regex. Put -- before a pattern that starts with '-'.",
    )
    add.add_argument("niche", help="niche id or name")
    add.add_argument("pattern", help="regular expression")
    add.set_defaults(handler=_cmd_regexes_add)
    listing = actions.add_parser(
        "list", help="print regexes, one tab-separated row each"
    )
    listing.add_argument("--niche", help="only this niche (id or name)")
    listing.set_defaults(handler=_cmd_regexes_list)
    _add_remove_parser(actions, "regex", remove_regex)

    return parser


def _add_remove_parser(
    actions: argparse._SubParsersAction[argparse.ArgumentParser],
    noun: str,
    remover: Callable[[aiosqlite.Connection, int], Awaitable[bool]],
) -> None:
    """Register ``remove ID`` (alias ``rm``) for one rule table."""
    parser = actions.add_parser(
        "remove", aliases=["rm"], help=f"delete a {noun} by id (see the list output)"
    )
    parser.add_argument("id", type=int, help=f"{noun} id")
    parser.set_defaults(handler=_remove_handler(noun, remover))


def _tsv_field(value: object) -> str:
    """Render a column; tabs and line breaks inside titles must not break the row shape."""
    if value is None:
        return ""
    return " ".join(str(value).replace("\t", " ").splitlines())


def _tsv(*values: object) -> str:
    return "\t".join(_tsv_field(v) for v in values)


def _flag(value: bool) -> int:
    return 1 if value else 0


def _load_settings() -> StateSettings:
    """Build settings per call; a bad variable is named, its value is never echoed."""
    try:
        return StateSettings()
    except ValidationError as exc:
        names = sorted(
            {
                str(err["loc"][0]).upper()
                for err in exc.errors(include_input=False)
                if err["loc"]
            }
        )
        raise _CliError(f"invalid configuration value(s): {', '.join(names)}") from None


def _with_db[T](
    settings: StateSettings, work: Callable[[aiosqlite.Connection], Awaitable[T]]
) -> T:
    """Run ``work`` on a fresh connection to the state database, then close it."""

    async def runner() -> T:
        conn = await open_db(settings.db_path)
        try:
            return await work(conn)
        finally:
            await conn.close()

    return asyncio.run(runner())


def _validate_pattern(check: Callable[[], PatternSpec]) -> PatternSpec:
    """Run a shared grammar validator and turn its refusal into a CLI error.

    The caller writes the validator call itself, with ``min_len`` passed explicitly, so
    the wiring check in tests/test_rules_contract.py can see every limit being threaded.
    """
    try:
        return check()
    except GrammarError as exc:
        raise _CliError(f"{exc.code}: {exc}") from None


def _is_unique_violation(exc: sqlite3.IntegrityError) -> bool:
    return "UNIQUE" in str(exc)


async def _resolve_niche(conn: aiosqlite.Connection, ref: str) -> int:
    niche_id = await find_niche_id(conn, ref)
    if niche_id is None:
        raise _CliError(f"unknown niche {ref!r}; create it with: niches add <name>")
    return niche_id


async def _chats_add(
    settings: StateSettings, chat_id: int, title: str | None, username: str | None
) -> str | None:
    """Upsert the chat and return the title that ended up stored."""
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


async def _chats_list(settings: StateSettings) -> list[str]:
    conn = await open_db(settings.db_path)
    try:
        chats = await list_chats(conn)
    finally:
        await conn.close()
    return [_tsv(c.id, c.title, c.username, c.added_at) for c in chats]


def _cmd_chats_add(args: argparse.Namespace) -> int:
    settings = _load_settings()
    try:
        chat_id = normalize_chat_id(args.chat)
        username = _normalize_username(args.username)
    except ChatIdError as exc:
        raise _CliError(str(exc)) from None
    title = asyncio.run(_chats_add(settings, chat_id, args.title, username))
    print(f"added chat id={chat_id} title={_tsv_field(title)}")
    return 0


def _cmd_chats_list(args: argparse.Namespace) -> int:
    settings = _load_settings()
    for line in asyncio.run(_chats_list(settings)):
        print(line)
    return 0


_SILENCE_MIN_S = 60
_SILENCE_MAX_S = 31_536_000
_SILENCE_HINT = (
    f"silence threshold must be a whole number of seconds from {_SILENCE_MIN_S} to "
    f"{_SILENCE_MAX_S}, 'off' or 'default'"
)


def _parse_silence_value(raw: str) -> int | None:
    """Parse the ``chats silence`` value: seconds, ``off`` (0) or ``default`` (``None``)."""
    text = raw.strip().lower()
    if text == "off":
        return 0
    if text == "default":
        return None
    if not _DIGITS_RE.fullmatch(text):
        raise _CliError(_SILENCE_HINT)
    seconds = int(text)
    if seconds == 0:
        raise _CliError("a threshold of 0 is not allowed; use 'off' to disable alerts", _SILENCE_HINT)
    if not _SILENCE_MIN_S <= seconds <= _SILENCE_MAX_S:
        raise _CliError(_SILENCE_HINT)
    return seconds


def _cmd_chats_silence(args: argparse.Namespace) -> int:
    settings = _load_settings()
    try:
        chat_id = normalize_chat_id(args.chat)
    except ChatIdError as exc:
        raise _CliError(str(exc)) from None
    threshold = _parse_silence_value(args.value)

    async def work(conn: aiosqlite.Connection) -> bool:
        return await set_chat_silence(conn, chat_id, threshold)

    if not _with_db(settings, work):
        raise _CliError(
            f"chat {chat_id} is not in the allowlist; run `chats add {chat_id}` first"
        )
    shown = "default" if threshold is None else "off" if threshold == 0 else str(threshold)
    print(f"silence chat id={chat_id} threshold={shown}")
    return 0


def _cmd_niches_add(args: argparse.Namespace) -> int:
    name = args.name.strip()
    if not name:
        raise _CliError("niche name is empty")
    if len(name) > _MAX_NICHE_NAME_LEN:
        raise _CliError(f"niche name is longer than {_MAX_NICHE_NAME_LEN} characters")
    if _DIGITS_RE.fullmatch(name):
        raise _CliError("niche name must not be purely digits: digits are read as an id")

    async def work(conn: aiosqlite.Connection) -> int:
        try:
            return await add_niche(conn, name)
        except sqlite3.IntegrityError as exc:
            if _is_unique_violation(exc):
                raise _CliError(f"niche {name!r} already exists") from None
            raise

    niche_id = _with_db(_load_settings(), work)
    print(f"added niche id={niche_id} name={_tsv_field(name)}")
    return 0


def _cmd_niches_list(args: argparse.Namespace) -> int:
    for niche in _with_db(_load_settings(), list_niches):
        print(_tsv(niche.id, niche.name, niche.created_at))
    return 0


def _cmd_keywords_add(args: argparse.Namespace) -> int:
    settings = _load_settings()
    spec = _validate_pattern(
        lambda: validate_keyword(args.pattern, min_len=settings.rules_min_kw_len)
    )

    async def work(conn: aiosqlite.Connection) -> tuple[int, int]:
        niche_id = await _resolve_niche(conn, args.niche)
        try:
            row_id = await add_keyword(
                conn,
                niche_id,
                spec.pattern_raw,
                spec.pattern_normalized,
                spec.is_prefix,
                spec.is_phrase,
            )
        except sqlite3.IntegrityError as exc:
            if _is_unique_violation(exc):
                raise _CliError("keyword already exists") from None
            raise
        return row_id, niche_id

    row_id, niche_id = _with_db(settings, work)
    print(
        f"added keyword id={row_id} niche={niche_id} "
        f"pattern={_tsv_field(spec.pattern_normalized)} "
        f"prefix={_flag(spec.is_prefix)} phrase={_flag(spec.is_phrase)}"
    )
    return 0


def _cmd_keywords_list(args: argparse.Namespace) -> int:
    async def work(conn: aiosqlite.Connection) -> list[str]:
        niche_id = None if args.niche is None else await _resolve_niche(conn, args.niche)
        return [
            _tsv(
                k.id,
                k.niche_id,
                k.pattern_raw,
                k.pattern_normalized,
                _flag(k.is_prefix),
                _flag(k.is_phrase),
                k.created_at,
            )
            for k in await list_keywords(conn, niche_id)
        ]

    for line in _with_db(_load_settings(), work):
        print(line)
    return 0


def _cmd_niches_map(args: argparse.Namespace) -> int:
    try:
        chat_id = normalize_chat_id(args.chat)
    except ChatIdError as exc:
        raise _CliError(str(exc)) from None

    async def work(conn: aiosqlite.Connection) -> tuple[int, bool]:
        niche_id = await _resolve_niche(conn, args.niche)
        if not await chat_exists(conn, chat_id):
            raise _CliError(
                f"chat {chat_id} is not in the allowlist; run `chats add {chat_id}` first"
            )
        return niche_id, await map_chat_niche(conn, chat_id, niche_id)

    niche_id, added = _with_db(_load_settings(), work)
    state = "mapped" if added else "already mapped"
    print(f"{state} chat={chat_id} niche={niche_id}")
    return 0


def _cmd_niches_unmap(args: argparse.Namespace) -> int:
    try:
        chat_id = normalize_chat_id(args.chat)
    except ChatIdError as exc:
        raise _CliError(str(exc)) from None

    async def work(conn: aiosqlite.Connection) -> tuple[int, bool]:
        niche_id = await _resolve_niche(conn, args.niche)
        return niche_id, await unmap_chat_niche(conn, chat_id, niche_id)

    niche_id, removed = _with_db(_load_settings(), work)
    if not removed:
        raise _CliError(f"chat {chat_id} is not mapped to niche {niche_id}")
    print(f"unmapped chat={chat_id} niche={niche_id}")
    return 0


def _cmd_niches_mappings(args: argparse.Namespace) -> int:
    for chat_id, niche_id in _with_db(_load_settings(), list_chat_niches):
        print(_tsv(chat_id, niche_id))
    return 0


def _remove_handler(
    noun: str, remover: Callable[[aiosqlite.Connection, int], Awaitable[bool]]
) -> Callable[[argparse.Namespace], int]:
    def handler(args: argparse.Namespace) -> int:
        async def work(conn: aiosqlite.Connection) -> bool:
            return await remover(conn, args.id)

        if not _with_db(_load_settings(), work):
            raise _CliError(f"{noun} id={args.id} not found")
        print(f"removed {noun} id={args.id}")
        return 0

    return handler


def _cmd_stopwords_add(args: argparse.Namespace) -> int:
    settings = _load_settings()
    spec = _validate_pattern(
        lambda: validate_stopword(args.pattern, min_len=settings.rules_min_kw_len)
    )
    scope = "global" if args.is_global else "niche"

    async def work(conn: aiosqlite.Connection) -> tuple[int, int | None]:
        niche_id = None if args.is_global else await _resolve_niche(conn, args.niche)
        try:
            row_id = await add_stopword(
                conn,
                scope,
                niche_id,
                spec.pattern_raw,
                spec.pattern_normalized,
                spec.is_prefix,
                spec.is_phrase,
            )
        except sqlite3.IntegrityError as exc:
            if _is_unique_violation(exc):
                raise _CliError("stopword already exists") from None
            raise
        return row_id, niche_id

    row_id, niche_id = _with_db(settings, work)
    where = f"scope={scope}" + ("" if niche_id is None else f" niche={niche_id}")
    print(
        f"added stopword id={row_id} {where} "
        f"pattern={_tsv_field(spec.pattern_normalized)} "
        f"prefix={_flag(spec.is_prefix)} phrase={_flag(spec.is_phrase)}"
    )
    return 0


def _cmd_stopwords_list(args: argparse.Namespace) -> int:
    async def work(conn: aiosqlite.Connection) -> list[str]:
        niche_id = None if args.niche is None else await _resolve_niche(conn, args.niche)
        return [
            _tsv(
                s.id,
                s.scope,
                s.niche_id,
                s.pattern_raw,
                s.pattern_normalized,
                _flag(s.is_prefix),
                _flag(s.is_phrase),
                s.created_at,
            )
            for s in await list_stopwords(conn, niche_id)
        ]

    for line in _with_db(_load_settings(), work):
        print(line)
    return 0


def _cmd_regexes_add(args: argparse.Namespace) -> int:
    settings = _load_settings()
    issues = lint_regex(args.pattern, max_len=settings.rules_max_regex_len)
    if issues:
        raise _CliError(*(f"{issue.code}: {issue.message}" for issue in issues))

    async def work(conn: aiosqlite.Connection) -> tuple[int, int]:
        niche_id = await _resolve_niche(conn, args.niche)
        try:
            return await add_regex(conn, niche_id, args.pattern), niche_id
        except sqlite3.IntegrityError as exc:
            if _is_unique_violation(exc):
                raise _CliError("regex already exists") from None
            raise

    row_id, niche_id = _with_db(settings, work)
    print(f"added regex id={row_id} niche={niche_id}")
    return 0


def _cmd_regexes_list(args: argparse.Namespace) -> int:
    async def work(conn: aiosqlite.Connection) -> list[str]:
        niche_id = None if args.niche is None else await _resolve_niche(conn, args.niche)
        return [
            _tsv(r.id, r.niche_id, r.pattern, r.created_at)
            for r in await list_regexes(conn, niche_id)
        ]

    for line in _with_db(_load_settings(), work):
        print(line)
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:  # argparse exits with 2 on usage errors
        return exc.code if isinstance(exc.code, int) else 2

    try:
        return args.handler(args)
    except _CliError as exc:
        for message in exc.messages:
            print(f"error: {message}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
