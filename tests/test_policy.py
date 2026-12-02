"""Static policy tests: the userbot stays read-only, never logs in interactively, and never
builds a client before the owner-only umask is in force.

These are pure AST checks over source files, so they run on every platform. They exist
to block future changes that would violate Telegram ToS 1.4 (no actions on behalf of the
account: no sends, edits, deletes, forwards, reactions, read receipts or joins), the
no-TTY rule for the supervised service (Pitfall 7) and the session-file secrecy rule
(T-01-11, T-01-20).
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
PACKAGE_DIR = REPO_ROOT / "src" / "shaitan"
LOGIN_PY = REPO_ROOT / "login.py"
MAIN_PY = PACKAGE_DIR / "main.py"
INGEST_PY = PACKAGE_DIR / "ingest.py"

# Identifiers that must not appear anywhere under src/shaitan (attribute, name, import).
FORBIDDEN_IDENTIFIERS: tuple[str, ...] = (
    "send_message",
    "send_file",
    "send_read_acknowledge",
    "forward_messages",
    "edit_message",
    "delete_messages",
    "pin_message",
    "JoinChannelRequest",
    "ImportChatInviteRequest",
    "SendReactionRequest",
    "ReadHistoryRequest",
    "ReadMentionsRequest",
    "GetMessagesViewsRequest",
    "SendMessage",
)

# (package-relative posix path -> identifiers allowed there), by (module, identifier) pair. The
# Bot API adapter is a different identity from the Telethon userbot: the BotFather bot may send to
# its own destination chats, the userbot never may (D-101). Every other identifier stays
# forbidden in that module too, and every identifier stays forbidden in every other module.
ALLOWED_IDENTIFIER_SITES: dict[str, frozenset[str]] = {
    "notify/telegram.py": frozenset({"send_message"}),
}
BOT_API_ADAPTER = PACKAGE_DIR / "notify" / "telegram.py"

# Method names that may be *called* as ``<obj>.name(...)`` in the package. client.start()
# is the interactive login; only login.py (outside the package) may call it.
FORBIDDEN_CALLED_ATTRIBUTES: frozenset[str] = frozenset({"start"})
ALLOWED_START_CALL_SITES: frozenset[str] = frozenset()


def _package_files() -> list[Path]:
    files = sorted(PACKAGE_DIR.rglob("*.py"))
    assert files, f"no python files found under {PACKAGE_DIR}"
    return files


def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def forbidden_identifier_hits(
    tree: ast.AST, forbidden: tuple[str, ...] = FORBIDDEN_IDENTIFIERS
) -> list[tuple[int, str]]:
    """(line, identifier) for every forbidden attribute, name, import or alias in ``tree``."""
    hits: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        names: list[str] = []
        if isinstance(node, ast.Attribute):
            names.append(node.attr)
        elif isinstance(node, ast.Name):
            names.append(node.id)
        elif isinstance(node, ast.ImportFrom):
            names.extend(alias.name for alias in node.names)
            names.extend(alias.asname for alias in node.names if alias.asname)
        elif isinstance(node, ast.Import):
            names.extend(alias.name.split(".")[-1] for alias in node.names)
            names.extend(alias.asname for alias in node.names if alias.asname)
        hits.extend(
            (getattr(node, "lineno", 0), name) for name in names if name in forbidden
        )
    return hits


def unallowed_identifier_hits(path_key: str, tree: ast.AST) -> list[tuple[int, str]]:
    """Forbidden-identifier hits in ``tree`` that ``path_key`` is not allowlisted for."""
    allowed = ALLOWED_IDENTIFIER_SITES.get(path_key, frozenset())
    return [
        (line, name)
        for line, name in forbidden_identifier_hits(tree)
        if name not in allowed
    ]


def start_call_hits(tree: ast.AST) -> list[tuple[int, str]]:
    """(line, attribute) for every ``<obj>.start(...)`` style call."""
    return [
        (node.lineno, node.func.attr)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in FORBIDDEN_CALLED_ATTRIBUTES
    ]


def _call_name(node: ast.Call) -> str | None:
    if isinstance(node.func, ast.Name):
        return node.func.id
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    return None


def first_call_line(func: ast.AST, name: str) -> int | None:
    lines = [
        node.lineno
        for node in ast.walk(func)
        if isinstance(node, ast.Call) and _call_name(node) == name
    ]
    return min(lines) if lines else None


def find_function(tree: ast.AST, name: str, kind: type = ast.AsyncFunctionDef):
    for node in ast.walk(tree):
        if isinstance(node, kind) and node.name == name:
            return node
    return None


def umask_ordering_problem(source: str, function_name: str) -> str | None:
    """None when apply_private_umask() is called strictly before client_factory(...)."""
    func = find_function(ast.parse(source), function_name)
    if func is None:
        return f"async function {function_name} not found"
    umask_line = first_call_line(func, "apply_private_umask")
    client_line = first_call_line(func, "client_factory")
    if umask_line is None:
        return f"{function_name} never calls apply_private_umask"
    if client_line is None:
        return f"{function_name} never calls client_factory"
    if umask_line >= client_line:
        return (
            f"{function_name} calls apply_private_umask (line {umask_line}) "
            f"at or after client_factory (line {client_line})"
        )
    return None


# --- the package is read-only and never calls start() ---------------------------------


def test_package_has_no_start_call():
    offenders = []
    for path in _package_files():
        for line, attr in start_call_hits(_parse(path)):
            site = f"{path.name}:{line}"
            if site not in ALLOWED_START_CALL_SITES:
                offenders.append(f"{path}:{line} calls .{attr}()")
    assert not offenders, "interactive login in the service package:\n" + "\n".join(
        offenders
    )


def test_package_uses_no_forbidden_write_identifier():
    offenders = [
        f"{path}:{line} uses {name}"
        for path in _package_files()
        for line, name in unallowed_identifier_hits(
            path.relative_to(PACKAGE_DIR).as_posix(), _parse(path)
        )
    ]
    assert not offenders, "read-only policy (ToS 1.4) violated:\n" + "\n".join(
        offenders
    )


# --- the Bot API adapter is the one scoped exception to the read-only policy (D-101) -------


def test_allowlist_names_only_the_bot_api_adapter():
    assert ALLOWED_IDENTIFIER_SITES == {"notify/telegram.py": frozenset({"send_message"})}


def test_bot_api_adapter_file_exists():
    for key in ALLOWED_IDENTIFIER_SITES:
        assert (PACKAGE_DIR / key).is_file(), f"allowlist key {key} names no file"
    assert BOT_API_ADAPTER.is_file()


def test_allowlisted_module_still_rejects_other_identifiers():
    source = (
        "async def f(bot, client):\n"
        "    await bot.send_message(1, 'x')\n"
        "    await client.send_file(1, 'f')\n"
        "    await client(ReadHistoryRequest(1, 0))\n"
        "    await bot(SendMessage(chat_id=1, text='x'))\n"
    )
    tree = ast.parse(source)

    adapter_hits = unallowed_identifier_hits("notify/telegram.py", tree)
    assert {name for _line, name in adapter_hits} >= {"send_file", "ReadHistoryRequest"}
    assert len(adapter_hits) == 3, "send_message is allowed there, the other three are not"
    assert "send_message" not in {name for _line, name in adapter_hits}

    for other in ("ingest.py", "main.py", "notify/outbox.py"):
        other_hits = unallowed_identifier_hits(other, tree)
        assert "send_message" in {name for _line, name in other_hits}, other
        assert len(other_hits) == 4, other


def test_raw_send_method_class_is_forbidden_even_in_the_adapter():
    tree = ast.parse("async def f(bot):\n    await bot(SendMessage(chat_id=1, text='x'))\n")

    assert unallowed_identifier_hits("notify/telegram.py", tree) != []
    assert unallowed_identifier_hits("ingest.py", tree) != []


def test_aiogram_is_imported_only_by_the_bot_api_adapter():
    offenders = [
        f"{path}:{line} imports {module}"
        for path in _package_files()
        if path != BOT_API_ADAPTER
        for line, module in imported_module_hits(_parse(path), frozenset({"aiogram"}))
    ]
    assert not offenders, "aiogram escaped the Bot API adapter:\n" + "\n".join(offenders)
    assert imported_module_hits(_parse(BOT_API_ADAPTER), frozenset({"aiogram"})), (
        "the adapter must import aiogram"
    )


def test_bot_api_adapter_does_not_import_telethon():
    assert imported_module_hits(_parse(BOT_API_ADAPTER), frozenset({"telethon"})) == []


# --- the handler never blocks the sequential dispatch loop -----------------------------


def test_on_new_message_has_no_await():
    handler = find_function(_parse(INGEST_PY), "on_new_message")
    assert handler is not None, "on_new_message not found in ingest.py"
    offenders = [
        f"{INGEST_PY}:{node.lineno} {type(node).__name__}"
        for node in ast.walk(handler)
        if isinstance(node, ast.Await | ast.AsyncFor | ast.AsyncWith)
    ]
    assert not offenders, "on_new_message must stay synchronous in body:\n" + "\n".join(
        offenders
    )


def test_register_ingest_attaches_unfiltered_handler():
    func = find_function(_parse(INGEST_PY), "register_ingest", ast.FunctionDef)
    assert func is not None, "register_ingest not found in ingest.py"

    add_calls = [
        n
        for n in ast.walk(func)
        if isinstance(n, ast.Call) and _call_name(n) == "add_event_handler"
    ]
    assert len(add_calls) == 1, (
        "register_ingest must call add_event_handler exactly once"
    )
    add_call = add_calls[0]
    assert len(add_call.args) == 2, "add_event_handler takes exactly (handler, builder)"
    assert add_call.keywords == [], "add_event_handler must pass no keyword arguments"

    builders = [
        n
        for n in ast.walk(func)
        if isinstance(n, ast.Call) and _call_name(n) == "NewMessage"
    ]
    assert len(builders) == 1, (
        "register_ingest must build exactly one events.NewMessage()"
    )
    assert builders[0].args == [] and builders[0].keywords == [], (
        "events.NewMessage() must be unfiltered (no chats=, incoming=, outgoing=)"
    )


# --- the owner-only umask is in force before any client exists -------------------------


@pytest.mark.parametrize(
    ("path", "function_name"),
    [(LOGIN_PY, "run_login"), (MAIN_PY, "run_service")],
    ids=["login.run_login", "main.run_service"],
)
def test_umask_is_applied_before_client_factory(path, function_name):
    problem = umask_ordering_problem(path.read_text(encoding="utf-8"), function_name)
    assert problem is None, f"{path}: {problem}"


# --- the checkers themselves must actually fail on violations --------------------------


def test_checker_detects_umask_after_client_factory():
    bad = (
        "async def run_service(settings, *, client_factory):\n"
        "    client = client_factory(settings)\n"
        "    apply_private_umask()\n"
    )
    assert "at or after client_factory" in umask_ordering_problem(bad, "run_service")


def test_checker_detects_missing_umask_call():
    bad = "async def run_login(settings, *, client_factory):\n    client_factory(settings)\n"
    assert "never calls apply_private_umask" in umask_ordering_problem(bad, "run_login")


def test_checker_detects_forbidden_identifiers_in_every_form():
    source = (
        "from telethon.tl.functions.channels import JoinChannelRequest\n"
        "async def f(client):\n"
        "    await client.send_message(1, 'x')\n"
        "    await client(ReadHistoryRequest(1, 0))\n"
    )
    found = {name for _line, name in forbidden_identifier_hits(ast.parse(source))}
    assert found == {"JoinChannelRequest", "send_message", "ReadHistoryRequest"}


def test_checker_detects_start_call():
    tree = ast.parse("async def f(client):\n    await client.start()\n")
    assert start_call_hits(tree) == [(2, "start")]


# --- all three ingest handlers are non-blocking, SQLite-free and network-free ---------------

HANDLER_NAMES = ("on_new_message", "on_edit", "on_delete")

# Calls that would reach the network or the database from inside the dispatch loop (D-48).
NETWORK_CALL_NAMES: frozenset[str] = frozenset(
    {
        "get_sender",
        "get_chat",
        "get_entity",
        "get_input_sender",
        "get_input_chat",
        "get_input_entity",
        "get_me",
        "iter_messages",
        "get_messages",
        "download_media",
    }
)
SQL_CALL_NAMES: frozenset[str] = frozenset(
    {"execute", "executemany", "executescript", "commit", "cursor"}
)
SQL_MODULES: frozenset[str] = frozenset({"sqlite3", "aiosqlite"})


def await_hits(func: ast.AST) -> list[tuple[int, str]]:
    """(line, node type) for every Await, AsyncFor and AsyncWith inside ``func``."""
    return [
        (node.lineno, type(node).__name__)
        for node in ast.walk(func)
        if isinstance(node, ast.Await | ast.AsyncFor | ast.AsyncWith)
    ]


def called_name_hits(tree: ast.AST, names: frozenset[str]) -> list[tuple[int, str]]:
    """(line, name) for every call whose callee name is in ``names``."""
    return [
        (node.lineno, name)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and (name := _call_name(node)) in names
    ]


def imported_module_hits(tree: ast.AST, modules: frozenset[str]) -> list[tuple[int, str]]:
    """(line, module) for every import of a module whose top-level package is in ``modules``."""
    hits: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            hits.extend(
                (node.lineno, alias.name)
                for alias in node.names
                if alias.name.split(".")[0] in modules
            )
        elif isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] in modules:
            hits.append((node.lineno, node.module or ""))
    return hits


@pytest.mark.parametrize("name", HANDLER_NAMES)
def test_ingest_handler_is_an_async_function_without_await(name):
    handler = find_function(_parse(INGEST_PY), name)
    assert handler is not None, f"{name} must be an async def in ingest.py"
    offenders = await_hits(handler)
    assert not offenders, f"{name} must stay synchronous in body: {offenders}"


def test_ingest_module_has_no_sqlite_import_or_call():
    tree = _parse(INGEST_PY)
    assert imported_module_hits(tree, SQL_MODULES) == []
    assert called_name_hits(tree, SQL_CALL_NAMES) == []


def test_ingest_module_makes_no_entity_or_message_fetch():
    assert called_name_hits(_parse(INGEST_PY), NETWORK_CALL_NAMES) == []


def test_register_edit_delete_attaches_edited_and_deleted_builders_once():
    func = find_function(_parse(INGEST_PY), "register_edit_delete", ast.FunctionDef)
    assert func is not None, "register_edit_delete not found in ingest.py"

    add_calls = [
        n
        for n in ast.walk(func)
        if isinstance(n, ast.Call) and _call_name(n) == "add_event_handler"
    ]
    assert len(add_calls) == 2, "register_edit_delete must call add_event_handler twice"
    for call in add_calls:
        assert len(call.args) == 2, "add_event_handler takes exactly (handler, builder)"
        assert call.keywords == [], "add_event_handler must pass no keyword arguments"

    for builder in ("MessageEdited", "MessageDeleted"):
        calls = [
            n
            for n in ast.walk(func)
            if isinstance(n, ast.Call) and _call_name(n) == builder
        ]
        assert len(calls) == 1, f"register_edit_delete must build exactly one {builder}()"
        assert calls[0].args == [] and calls[0].keywords == [], f"{builder}() must be bare"


def test_checker_detects_await_in_handler():
    tree = ast.parse(
        "async def on_edit(event):\n"
        "    await queue.put(1)\n"
        "    async with lock:\n"
        "        pass\n"
        "    async for x in y:\n"
        "        pass\n"
    )
    assert {kind for _line, kind in await_hits(tree)} == {"Await", "AsyncWith", "AsyncFor"}


def test_checker_detects_sqlite_imports_and_calls():
    tree = ast.parse(
        "import sqlite3\n"
        "import aiosqlite.core\n"
        "from sqlite3 import connect\n"
        "def f(conn):\n"
        "    conn.execute('x')\n"
        "    conn.commit()\n"
    )
    assert [m for _l, m in imported_module_hits(tree, SQL_MODULES)] == [
        "sqlite3",
        "aiosqlite.core",
        "sqlite3",
    ]
    assert {name for _l, name in called_name_hits(tree, SQL_CALL_NAMES)} == {
        "execute",
        "commit",
    }


def test_checker_detects_entity_and_message_fetch_calls():
    tree = ast.parse(
        "async def f(event, client):\n"
        "    await event.get_sender()\n"
        "    await client.get_input_entity(1)\n"
        "    await client.get_me()\n"
        "    client.iter_messages(1)\n"
    )
    assert {name for _l, name in called_name_hits(tree, NETWORK_CALL_NAMES)} == {
        "get_sender",
        "get_input_entity",
        "get_me",
        "iter_messages",
    }


# --- the composition root starts the pipeline in the confirmed order (D-42, D-53) --------

# (earlier call, later call): each pair is a line-order rule inside run_service. The worker and
# purge calls sit inside asyncio.create_task(...), which ast.walk reaches like any other call.
SERVICE_ORDER: tuple[tuple[str, str], ...] = (
    ("apply_private_umask", "open_writer"),
    ("open_writer", "client_factory"),
    ("run_worker", "client_factory"),
    ("run_purge", "client_factory"),
    ("destination_conflict", "run_worker"),
    ("destination_conflict", "sender_factory"),
    ("run_worker", "sender_factory"),
    ("sender_factory", "run_notifier"),
    ("run_notifier", "client_factory"),
    ("run_silence_monitor", "client_factory"),
    ("run_digest", "client_factory"),
)


def call_order_problem(source: str, function_name: str, first: str, second: str) -> str | None:
    """None when ``first(...)`` is called strictly before ``second(...)`` in the function."""
    func = find_function(ast.parse(source), function_name)
    if func is None:
        return f"async function {function_name} not found"
    first_line = first_call_line(func, first)
    second_line = first_call_line(func, second)
    if first_line is None:
        return f"{function_name} never calls {first}"
    if second_line is None:
        return f"{function_name} never calls {second}"
    if first_line >= second_line:
        return (
            f"{function_name} calls {first} (line {first_line}) "
            f"at or after {second} (line {second_line})"
        )
    return None


@pytest.mark.parametrize(
    ("first", "second"), SERVICE_ORDER, ids=[f"{a}-before-{b}" for a, b in SERVICE_ORDER]
)
def test_run_service_starts_the_pipeline_in_order(first, second):
    problem = call_order_problem(MAIN_PY.read_text(encoding="utf-8"), "run_service", first, second)
    assert problem is None, f"{MAIN_PY}: {problem}"


def test_checker_detects_database_opened_before_the_umask():
    bad = (
        "async def run_service(settings, *, client_factory):\n"
        "    conn = await open_writer(settings.db_path)\n"
        "    apply_private_umask()\n"
        "    client = client_factory(settings)\n"
    )
    problem = call_order_problem(bad, "run_service", "apply_private_umask", "open_writer")
    assert problem is not None and "at or after open_writer" in problem


def test_checker_detects_worker_created_after_the_client():
    bad = (
        "async def run_service(settings, *, client_factory):\n"
        "    client = client_factory(settings)\n"
        "    worker = asyncio.create_task(run_worker(conn))\n"
    )
    problem = call_order_problem(bad, "run_service", "run_worker", "client_factory")
    assert problem is not None and "at or after client_factory" in problem


def test_checker_detects_a_missing_call():
    bad = "async def run_service(settings, *, client_factory):\n    client_factory(settings)\n"
    problem = call_order_problem(bad, "run_service", "run_purge", "client_factory")
    assert problem is not None and "never calls run_purge" in problem


# --- the watchdog's Raw stamp handler is as inert as the ingest handlers (D-88, D-103) -------

WATCHDOG_PY = PACKAGE_DIR / "notify" / "watchdog.py"


def _raw_handler():
    handler = find_function(_parse(WATCHDOG_PY), "on_raw")
    assert handler is not None, "on_raw must be an async def inside make_raw_stamp in watchdog.py"
    return handler


def called_names(func: ast.AST) -> list[str]:
    """The callee name of every call inside ``func``."""
    return [
        name
        for node in ast.walk(func)
        if isinstance(node, ast.Call) and (name := _call_name(node)) is not None
    ]


def _raw_builder_calls(tree: ast.AST) -> list[ast.Call]:
    return [n for n in ast.walk(tree) if isinstance(n, ast.Call) and _call_name(n) == "Raw"]


def test_raw_stamp_handler_has_no_await():
    assert await_hits(_raw_handler()) == []


def test_raw_stamp_handler_makes_no_network_or_sql_call():
    handler = _raw_handler()

    assert called_name_hits(handler, NETWORK_CALL_NAMES | SQL_CALL_NAMES) == []
    # The only call the handler may make is the injected clock: one assignment, nothing else.
    assert called_names(handler) == ["clock"]


def test_register_watchdog_attaches_one_bare_raw_builder():
    func = find_function(_parse(WATCHDOG_PY), "register_watchdog", ast.FunctionDef)
    assert func is not None, "register_watchdog not found in watchdog.py"

    add_calls = [
        n
        for n in ast.walk(func)
        if isinstance(n, ast.Call) and _call_name(n) == "add_event_handler"
    ]
    assert len(add_calls) == 1, "register_watchdog must call add_event_handler exactly once"
    assert len(add_calls[0].args) == 2, "add_event_handler takes exactly (handler, builder)"
    assert add_calls[0].keywords == [], "add_event_handler must pass no keyword arguments"

    builders = _raw_builder_calls(func)
    assert len(builders) == 1, "register_watchdog must build exactly one events.Raw()"
    assert builders[0].args == [] and builders[0].keywords == [], "events.Raw() must be bare"


def test_ingest_module_registers_no_raw_handler():
    assert _raw_builder_calls(_parse(INGEST_PY)) == []


# --- the drain stops the pipeline in the confirmed order, the Bot API session last (D-97) ----

DRAIN_STEPS: tuple[str, ...] = (
    "watchdog",
    "digest",
    "silence",
    "startup",
    "notifier",
    "worker",
    "purge",
    "spool",
    "connection",
    "sender",
)


def _run_step_names(func: ast.AST) -> list[str]:
    """The literal first argument of every ``_run_step`` call, in source order."""
    calls = [
        node
        for node in ast.walk(func)
        if isinstance(node, ast.Call)
        and _call_name(node) == "_run_step"
        and node.args
        and isinstance(node.args[0], ast.Constant)
    ]
    calls.sort(key=lambda node: (node.lineno, node.col_offset))
    return [call.args[0].value for call in calls]


def _sender_step_in_a_finally(func: ast.AST) -> bool:
    for node in ast.walk(func):
        if not isinstance(node, ast.Try):
            continue
        for statement in node.finalbody:
            for inner in ast.walk(statement):
                if (
                    isinstance(inner, ast.Call)
                    and _call_name(inner) == "_run_step"
                    and inner.args
                    and isinstance(inner.args[0], ast.Constant)
                    and inner.args[0].value == "sender"
                ):
                    return True
    return False


def drain_order_problem(source: str, expected: tuple[str, ...] = DRAIN_STEPS) -> str | None:
    """None when ``_drain`` runs exactly ``expected`` in order, with ``sender`` in a finally."""
    func = find_function(ast.parse(source), "_drain")
    if func is None:
        return "async function _drain not found"
    names = _run_step_names(func)
    if names != list(expected):
        return f"_drain runs steps {names}, expected {list(expected)}"
    if not _sender_step_in_a_finally(func):
        return "the sender step is not inside the finalbody of a try"
    return None


def test_drain_runs_steps_in_the_confirmed_order():
    problem = drain_order_problem(MAIN_PY.read_text(encoding="utf-8"))
    assert problem is None, f"{MAIN_PY}: {problem}"


def test_exit_codes_are_distinct_and_deaf_is_6():
    from shaitan import main as main_module

    codes = [
        main_module.EXIT_OK,
        main_module.EXIT_CONFIG,
        main_module.EXIT_LOCK_HELD,
        main_module.EXIT_NOT_AUTHORIZED,
        main_module.EXIT_WORKER_FAILED,
        main_module.EXIT_DEAF,
    ]
    assert main_module.EXIT_WORKER_FAILED == 5
    assert main_module.EXIT_DEAF == 6
    assert len(set(codes)) == len(codes)


def _synthetic_drain(steps: list[str], *, sender_in_finally: bool = True) -> str:
    body = "".join(f"        await _run_step({name!r}, work)\n" for name in steps if name != "sender")
    if sender_in_finally:
        return (
            "async def _drain(pipe, conn):\n"
            "    try:\n"
            f"{body}"
            "    finally:\n"
            "        await _run_step('sender', work)\n"
        )
    return (
        "async def _drain(pipe, conn):\n"
        "    try:\n"
        f"{body}"
        "    finally:\n"
        "        pass\n"
        "    await _run_step('sender', work)\n"
    )


def test_checker_accepts_a_conforming_drain():
    assert drain_order_problem(_synthetic_drain(list(DRAIN_STEPS))) is None


def test_checker_detects_a_sender_step_before_the_connection_step():
    steps = list(DRAIN_STEPS)
    steps.remove("sender")
    steps.insert(steps.index("connection"), "sender")
    source = (
        "async def _drain(pipe, conn):\n"
        + "".join(f"    await _run_step({name!r}, work)\n" for name in steps)
    )

    problem = drain_order_problem(source)

    assert problem is not None and "expected" in problem


def test_checker_detects_a_sender_step_outside_a_finally():
    problem = drain_order_problem(_synthetic_drain(list(DRAIN_STEPS), sender_in_finally=False))
    assert problem is not None and "finalbody" in problem


def test_checker_detects_a_drain_missing_a_step():
    steps = [name for name in DRAIN_STEPS if name != "silence"]
    problem = drain_order_problem(_synthetic_drain(steps))
    assert problem is not None and "silence" in problem


def test_checker_flags_a_raw_handler_that_awaits_or_calls_out():
    tree = ast.parse(
        "def make_raw_stamp(state, clock):\n"
        "    async def on_raw(update):\n"
        "        await queue.put(update)\n"
        "        state.last = clock()\n"
        "        client.get_me()\n"
    )
    handler = find_function(tree, "on_raw")

    assert {kind for _line, kind in await_hits(handler)} == {"Await"}
    assert called_names(handler) != ["clock"]
    assert called_name_hits(handler, NETWORK_CALL_NAMES) != []
