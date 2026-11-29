"""AST import wall for ``shaitan.lead`` (INGEST-05, D-26 carry-forward, research security V5).

Every module under ``src/shaitan/lead`` is parsed, so modules added by later plans are
covered without editing this file. Modules named in ``IO_MODULES`` may touch the local
database and filesystem but never the network, Telethon, the Bot API, Sheets or a
subprocess; every other module, including a future one, is held to the pure wall. No module
may hand a string-built statement to ``execute``.
"""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
LEAD_DIR = SRC_DIR / "shaitan" / "lead"

IO_MODULES: frozenset[str] = frozenset({"store.py", "worker.py", "purge.py", "spool.py"})
OPEN_ALLOWED_MODULES: frozenset[str] = frozenset({"spool.py"})

PURE_FORBIDDEN: frozenset[str] = frozenset(
    {
        "aiosqlite",
        "sqlite3",
        "telethon",
        "aiogram",
        "httpx",
        "requests",
        "aiohttp",
        "urllib",
        "http",
        "socket",
        "ssl",
        "logging",
        "threading",
        "signal",
        "subprocess",
        "multiprocessing",
        "concurrent",
        "asyncio",
        "os",
        "pathlib",
        "shutil",
        "tempfile",
        "pydantic",
        "pydantic_settings",
    }
)
IO_FORBIDDEN: frozenset[str] = frozenset(
    {
        "telethon",
        "aiogram",
        "httpx",
        "requests",
        "aiohttp",
        "urllib",
        "http",
        "socket",
        "ssl",
        "subprocess",
        "multiprocessing",
        "threading",
        "concurrent",
        "signal",
        "gspread",
        "google",
    }
)
# What an I/O module may import on top of the pure wall.
IO_EXTRA_ALLOWED: frozenset[str] = frozenset(
    {"aiosqlite", "sqlite3", "asyncio", "os", "pathlib", "logging"}
)
IO_SHAITAN_PREFIXES: tuple[str, ...] = (
    "shaitan.lead",
    "shaitan.rules",
    "shaitan.db",
    "shaitan.config",
)
PURE_SHAITAN_PREFIXES: tuple[str, ...] = ("shaitan.lead",)

ALWAYS_FORBIDDEN_CALLS: frozenset[str] = frozenset({"print", "input"})
SQL_EXECUTE_NAMES: frozenset[str] = frozenset({"execute", "executemany", "executescript"})


def _module_files() -> list[Path]:
    files = sorted(LEAD_DIR.glob("*.py"))
    assert files, f"no python files found under {LEAD_DIR}"
    return files


def _under(module: str, prefix: str) -> bool:
    return module == prefix or module.startswith(prefix + ".")


def _imported_modules(tree: ast.AST) -> list[tuple[int, str]]:
    """(line, dotted module) for every import at any depth, relative imports resolved."""
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.extend((node.lineno, alias.name) for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0:
                base = node.module or ""
            elif node.level == 1:
                base = "shaitan.lead" + (f".{node.module}" if node.module else "")
            else:  # beyond the package: climb to shaitan
                base = "shaitan" + (f".{node.module}" if node.module else "")
            if base in {"shaitan", ""}:
                # ``from shaitan import db`` names the module in the alias
                found.extend(
                    (node.lineno, f"shaitan.{alias.name}") for alias in node.names
                )
            else:
                found.append((node.lineno, base))
    return found


def import_offenders(tree: ast.AST, *, io_module: bool) -> list[str]:
    forbidden = (
        (PURE_FORBIDDEN - IO_EXTRA_ALLOWED) | IO_FORBIDDEN if io_module else PURE_FORBIDDEN
    )
    shaitan_prefixes = IO_SHAITAN_PREFIXES if io_module else PURE_SHAITAN_PREFIXES
    problems: list[str] = []
    for line, module in _imported_modules(tree):
        top = module.split(".")[0]
        if top == "shaitan":
            if not any(_under(module, prefix) for prefix in shaitan_prefixes):
                problems.append(f"line {line} imports {module}")
        elif top in forbidden:
            problems.append(f"line {line} imports {module}")
    return problems


def call_offenders(tree: ast.AST, *, allow_open: bool) -> list[str]:
    forbidden = ALWAYS_FORBIDDEN_CALLS | (frozenset() if allow_open else {"open"})
    return [
        f"line {node.lineno} calls {node.func.id}()"
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in forbidden
    ]


def _call_name(node: ast.Call) -> str | None:
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    if isinstance(node.func, ast.Name):
        return node.func.id
    return None


def sql_offenders(tree: ast.AST) -> list[str]:
    """String-built SQL: an f-string, concatenation, ``%`` or ``.format`` as the statement."""
    problems: list[str] = []
    for node in ast.walk(tree):
        if not (
            isinstance(node, ast.Call)
            and _call_name(node) in SQL_EXECUTE_NAMES
            and node.args
        ):
            continue
        statement = node.args[0]
        built = isinstance(statement, ast.JoinedStr | ast.BinOp) or (
            isinstance(statement, ast.Call)
            and isinstance(statement.func, ast.Attribute)
            and statement.func.attr == "format"
        )
        if built:
            problems.append(
                f"line {node.lineno} passes string-built SQL to {_call_name(node)}()"
            )
    return problems


def all_offenders(source: str, *, filename: str = "pure.py") -> list[str]:
    tree = ast.parse(source)
    return (
        import_offenders(tree, io_module=filename in IO_MODULES)
        + call_offenders(tree, allow_open=filename in OPEN_ALLOWED_MODULES)
        + sql_offenders(tree)
    )


@pytest.mark.parametrize("path", _module_files(), ids=lambda p: p.name)
def test_module_respects_the_lead_wall(path):
    offenders = [
        f"{path.name}: {problem}"
        for problem in all_offenders(
            path.read_text(encoding="utf-8"), filename=path.name
        )
    ]
    assert not offenders, "shaitan.lead wall violated:\n" + "\n".join(offenders)


def test_importing_the_pure_modules_leaves_io_modules_unloaded(child_env):
    # -I ignores PYTHONPATH, so the script puts this checkout's src first itself; the
    # assertion on __file__ proves the modules under test are the ones in this tree.
    modules = ["hygiene", "clock", "ids", "items"]
    if (LEAD_DIR / "audit.py").exists():
        modules.append("audit")
    imports = "".join(f"import shaitan.lead.{name}\n" for name in modules)
    script = (
        "import sys\n"
        f"sys.path.insert(0, {str(SRC_DIR)!r})\n"
        f"{imports}"
        "import shaitan.lead.hygiene as h\n"
        f"assert h.__file__.startswith({str(LEAD_DIR)!r}), h.__file__\n"
        "bad = [m for m in ('aiosqlite', 'telethon', 'sqlite3') if m in sys.modules]\n"
        "assert not bad, bad\n"
    )
    result = subprocess.run(
        [sys.executable, "-I", "-c", script],
        env=child_env(),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_io_module_set_names_only_files_in_the_lead_package():
    # A typo in IO_MODULES would silently hold a real I/O module to the pure wall.
    assert {path.name for path in _module_files()} >= {"store.py", "worker.py"}
    assert {"store.py", "worker.py"} <= IO_MODULES


# --- the checkers must actually fail on violations ----------------------------------


def test_checker_flags_aiosqlite_import_in_a_pure_module():
    assert all_offenders("import aiosqlite\n")
    assert all_offenders("def f():\n    from sqlite3 import connect\n")


def test_checker_flags_foreign_shaitan_import_in_a_pure_module():
    assert all_offenders("from shaitan import db\n")
    assert all_offenders("from shaitan.config import Settings\n")
    assert all_offenders("import shaitan.rules.engine\n")


def test_checker_flags_socket_import_in_an_io_module():
    offenders = all_offenders("import socket\n", filename="store.py")
    assert offenders and "socket" in offenders[0]
    assert all_offenders("from telethon import TelegramClient\n", filename="worker.py")
    assert all_offenders("import gspread\n", filename="purge.py")
    assert all_offenders("import subprocess\n", filename="spool.py")


def test_checker_flags_an_fstring_passed_to_execute():
    source = "async def f(conn, name):\n    await conn.execute(f'SELECT {name}')\n"
    assert all_offenders(source, filename="store.py")


def test_checker_flags_percent_format_and_concat_passed_to_execute():
    percent = "async def f(conn, v):\n    await conn.execute('SELECT %s' % v)\n"
    concat = "async def f(conn, v):\n    await conn.execute('SELECT ' + v)\n"
    dot_format = "async def f(conn, v):\n    await conn.execute('SELECT {}'.format(v))\n"
    for source in (percent, concat, dot_format):
        assert any("string-built SQL" in p for p in all_offenders(source, filename="store.py"))


def test_checker_flags_print_and_input_calls():
    assert all_offenders("print('x')\n")
    assert all_offenders("input()\n", filename="worker.py")


def test_open_is_forbidden_everywhere_except_the_spool_module():
    assert all_offenders("open('x')\n")
    assert all_offenders("open('x')\n", filename="store.py")
    assert all_offenders("open('x')\n", filename="spool.py") == []


def test_checker_accepts_a_conforming_io_module():
    source = (
        "from __future__ import annotations\n"
        "import asyncio\n"
        "import logging\n"
        "import os\n"
        "from pathlib import Path\n"
        "import aiosqlite\n"
        "from shaitan.db import open_db\n"
        "from shaitan.lead import clock\n"
        "from .items import IngestedMessage\n"
        "_SQL = 'SELECT 1'\n"
        "async def f(conn, params):\n"
        "    await conn.execute(_SQL, params)\n"
        "    await conn.execute('SELECT ?', params)\n"
        "    await conn.executemany(_SQL, [params])\n"
    )
    assert all_offenders(source, filename="store.py") == []


def test_checker_accepts_a_conforming_pure_module():
    source = (
        "from __future__ import annotations\n"
        "import json\n"
        "import uuid\n"
        "from datetime import datetime\n"
        "from shaitan.lead import clock\n"
        "from shaitan.lead.ids import new_lead_id\n"
        "from .items import WORKER_STOP\n"
    )
    assert all_offenders(source) == []


def test_pure_modules_may_not_use_the_io_extras():
    for name in ("asyncio", "logging", "os", "pathlib"):
        assert all_offenders(f"import {name}\n"), name
        assert all_offenders(f"import {name}\n", filename="store.py") == [], name
