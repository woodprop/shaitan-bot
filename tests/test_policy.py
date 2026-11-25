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
)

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
        for line, name in forbidden_identifier_hits(_parse(path))
    ]
    assert not offenders, "read-only policy (ToS 1.4) violated:\n" + "\n".join(
        offenders
    )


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
