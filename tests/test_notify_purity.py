"""AST import wall for ``shaitan.notify`` (D-103, research C-17).

Every ``*.py`` file under ``src/shaitan/notify`` is parsed, so modules added by later plans are
covered without editing the parametrization. A module must be named in ``PURE_MODULES`` or
``IO_MODULES``; an unclassified file fails ``test_every_notify_module_is_classified``, so a new
module cannot escape the wall. Pure modules take values and return values: no clock
(``time``), no randomness (``random``), no logging, no asyncio, no network, no SQLite. I/O
modules may use the local database, asyncio, logging, the clock and randomness, but the
Bot API library only in ``telegram.py`` and Telethon only in ``watchdog.py``. No module may
call ``print`` or ``input`` or hand a string-built statement to ``execute``.

``IO_MODULES`` names modules that later plans add, so nothing can be added unclassified;
plan 04-11 adds the final check that every name in it exists.
"""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
NOTIFY_DIR = SRC_DIR / "shaitan" / "notify"
NOTIFY_PACKAGE = "shaitan.notify"

PURE_MODULES: frozenset[str] = frozenset(
    {
        "__init__.py",
        "errors.py",
        "links.py",
        "card.py",
        "burst.py",
        "pacing.py",
        "alerts.py",
        "digest_render.py",
    }
)
IO_MODULES: frozenset[str] = frozenset(
    {"telegram.py", "paced.py", "outbox.py", "silence.py", "watchdog.py", "digest.py"}
)

# Clocks and randomness are injected into pure code, so they join the lead pure wall.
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
        "time",
        "random",
    }
)
IO_FORBIDDEN: frozenset[str] = frozenset(
    {
        "telethon",
        "aiogram",
        "aiohttp",
        "httpx",
        "requests",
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
    {"aiosqlite", "sqlite3", "asyncio", "os", "pathlib", "logging", "time", "random", "json"}
)
# The one module each network library may be imported from.
LIBRARY_HOMES: dict[str, str] = {"aiogram": "telegram.py", "telethon": "watchdog.py"}
IO_SHAITAN_PREFIXES: tuple[str, ...] = (
    "shaitan.notify",
    "shaitan.lead",
    "shaitan.db",
    "shaitan.config",
)
PURE_SHAITAN_PREFIXES: tuple[str, ...] = ("shaitan.notify",)

ALWAYS_FORBIDDEN_CALLS: frozenset[str] = frozenset({"print", "input"})
SQL_EXECUTE_NAMES: frozenset[str] = frozenset({"execute", "executemany", "executescript"})


def _module_files() -> list[Path]:
    files = sorted(NOTIFY_DIR.glob("*.py"))
    assert files, f"no python files found under {NOTIFY_DIR}"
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
                base = NOTIFY_PACKAGE + (f".{node.module}" if node.module else "")
            else:  # beyond the package: climb to shaitan
                base = "shaitan" + (f".{node.module}" if node.module else "")
            if base in {"shaitan", ""}:
                # ``from shaitan import db`` names the module in the alias
                found.extend((node.lineno, f"shaitan.{alias.name}") for alias in node.names)
            else:
                found.append((node.lineno, base))
    return found


def import_offenders(tree: ast.AST, *, filename: str) -> list[str]:
    io_module = filename in IO_MODULES
    if io_module:
        forbidden = (PURE_FORBIDDEN - IO_EXTRA_ALLOWED) | IO_FORBIDDEN
        forbidden = forbidden - {lib for lib, home in LIBRARY_HOMES.items() if home == filename}
    else:
        forbidden = PURE_FORBIDDEN
    shaitan_prefixes = IO_SHAITAN_PREFIXES if io_module else PURE_SHAITAN_PREFIXES
    problems: list[str] = []
    for line, module in _imported_modules(tree):
        top = module.split(".")[0]
        if top == "shaitan":
            if not any(_under(module, prefix) for prefix in shaitan_prefixes):
                problems.append(f"line {line} imports {module}")
        elif top in forbidden:
            problems.append(f"line {line} imports {module}")
        elif not io_module and top not in sys.stdlib_module_names:
            problems.append(f"line {line} imports non-standard-library module {module}")
    return problems


def call_offenders(tree: ast.AST) -> list[str]:
    return [
        f"line {node.lineno} calls {node.func.id}()"
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in ALWAYS_FORBIDDEN_CALLS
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
            isinstance(node, ast.Call) and _call_name(node) in SQL_EXECUTE_NAMES and node.args
        ):
            continue
        statement = node.args[0]
        built = isinstance(statement, ast.JoinedStr | ast.BinOp) or (
            isinstance(statement, ast.Call)
            and isinstance(statement.func, ast.Attribute)
            and statement.func.attr == "format"
        )
        if built:
            problems.append(f"line {node.lineno} passes string-built SQL to {_call_name(node)}()")
    return problems


def all_offenders(source: str, *, filename: str = "pure.py") -> list[str]:
    tree = ast.parse(source)
    return import_offenders(tree, filename=filename) + call_offenders(tree) + sql_offenders(tree)


@pytest.mark.parametrize("path", _module_files(), ids=lambda p: p.name)
def test_module_respects_the_notify_wall(path):
    offenders = [
        f"{path.name}: {problem}"
        for problem in all_offenders(path.read_text(encoding="utf-8"), filename=path.name)
    ]
    assert not offenders, "shaitan.notify wall violated:\n" + "\n".join(offenders)


def test_every_notify_module_is_classified():
    unclassified = {path.name for path in _module_files()} - PURE_MODULES - IO_MODULES

    assert not unclassified, (
        f"classify {sorted(unclassified)} in PURE_MODULES or IO_MODULES of {Path(__file__).name}"
    )


def test_a_module_is_never_both_pure_and_io():
    assert not PURE_MODULES & IO_MODULES


def test_io_module_names_that_exist_are_in_the_io_set():
    # A typo in IO_MODULES would silently hold a real I/O module to the pure wall.
    existing = {path.name for path in _module_files()}
    assert "outbox.py" in existing
    assert "outbox.py" in IO_MODULES
    for name in existing & {"telegram.py", "paced.py", "silence.py", "watchdog.py", "digest.py"}:
        assert name in IO_MODULES, name


def test_every_io_module_name_exists():
    # Every plan has landed: a name in IO_MODULES that matches no file is a typo or a module
    # that was never written, and would silently weaken the wall.
    existing = {path.name for path in _module_files()}
    missing = IO_MODULES - existing
    assert not missing, f"IO_MODULES names files that do not exist: {sorted(missing)}"


def test_pure_modules_leave_io_libraries_unloaded(child_env):
    # -I ignores PYTHONPATH, so the script puts this checkout's src first itself; the
    # assertion on __file__ proves the modules under test are the ones in this tree.
    existing = {path.name for path in _module_files()}
    stems = sorted(name.removesuffix(".py") for name in PURE_MODULES & existing)
    stems = [stem for stem in stems if stem != "__init__"]
    imports = "".join(f"import {NOTIFY_PACKAGE}.{stem}\n" for stem in stems)
    script = (
        "import sys\n"
        f"sys.path.insert(0, {str(SRC_DIR)!r})\n"
        f"{imports}"
        "import shaitan.notify.card as card\n"
        f"assert card.__file__.startswith({str(NOTIFY_DIR)!r}), card.__file__\n"
        "bad = [m for m in ('aiogram', 'telethon', 'aiosqlite') if m in sys.modules]\n"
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


# --- the checkers must actually fail on violations ----------------------------------


def test_checker_flags_aiosqlite_import_in_a_pure_module():
    assert all_offenders("import aiosqlite\n", filename="card.py")
    assert all_offenders("def f():\n    from sqlite3 import connect\n", filename="burst.py")


def test_checker_flags_logging_import_in_a_pure_module():
    assert all_offenders("import logging\n", filename="alerts.py")


def test_checker_flags_time_and_random_imports_in_a_pure_module():
    assert all_offenders("import time\n", filename="pacing.py")
    assert all_offenders("from random import random\n", filename="pacing.py")
    assert all_offenders("import asyncio\n", filename="digest_render.py")


def test_checker_flags_a_third_party_import_in_a_pure_module():
    assert all_offenders("import yaml\n", filename="card.py")


def test_checker_flags_foreign_shaitan_imports_in_a_pure_module():
    assert all_offenders("from shaitan import db\n", filename="card.py")
    assert all_offenders("from shaitan.lead import clock\n", filename="card.py")
    assert all_offenders("import shaitan.rules.engine\n", filename="card.py")


def test_checker_flags_aiogram_import_in_outbox():
    offenders = all_offenders("from aiogram import Bot\n", filename="outbox.py")
    assert offenders and "aiogram" in offenders[0]


def test_checker_accepts_aiogram_in_telegram_only():
    both = "from aiogram import Bot\nimport aiogram.exceptions\n"
    assert all_offenders(both, filename="telegram.py") == []
    assert all_offenders("import aiogram\n", filename="telegram.py") == []
    assert all_offenders("import aiogram\n", filename="watchdog.py")
    assert all_offenders("import aiogram\n", filename="paced.py")


def test_checker_flags_telethon_import_in_telegram():
    offenders = all_offenders("from telethon import events\n", filename="telegram.py")
    assert offenders and "telethon" in offenders[0]


def test_checker_accepts_telethon_in_watchdog_only():
    assert all_offenders("from telethon import events\n", filename="watchdog.py") == []
    assert all_offenders("from telethon import events\n", filename="outbox.py")


def test_checker_flags_network_and_subprocess_in_an_io_module():
    for name in ("socket", "subprocess", "httpx", "gspread", "threading"):
        assert all_offenders(f"import {name}\n", filename="outbox.py"), name


def test_checker_flags_an_fstring_passed_to_execute():
    source = "async def f(conn, name):\n    await conn.execute(f'SELECT {name}')\n"
    assert any("string-built SQL" in p for p in all_offenders(source, filename="outbox.py"))
    assert any("string-built SQL" in p for p in all_offenders(source, filename="card.py"))


def test_checker_flags_percent_format_and_concat_passed_to_execute():
    percent = "async def f(conn, v):\n    await conn.execute('SELECT %s' % v)\n"
    concat = "async def f(conn, v):\n    await conn.execute('SELECT ' + v)\n"
    dot_format = "async def f(conn, v):\n    await conn.execute('SELECT {}'.format(v))\n"
    for source in (percent, concat, dot_format):
        assert any("string-built SQL" in p for p in all_offenders(source, filename="outbox.py"))


def test_checker_flags_print_and_input_calls_in_every_module():
    for name in (
        "card.py",
        "outbox.py",
        "telegram.py",
        "watchdog.py",
        "paced.py",
        "silence.py",
        "digest.py",
    ):
        assert all_offenders("print('x')\n", filename=name), name
        assert all_offenders("input()\n", filename=name), name


def test_checker_accepts_a_conforming_io_module():
    source = (
        "from __future__ import annotations\n"
        "import asyncio\n"
        "import json\n"
        "import logging\n"
        "import os\n"
        "import random\n"
        "import time\n"
        "from pathlib import Path\n"
        "import aiosqlite\n"
        "from shaitan.db import open_db\n"
        "from shaitan.lead import clock\n"
        "from shaitan.config import Settings\n"
        "from shaitan.notify.card import render_card\n"
        "from .errors import Sender\n"
        "_SQL = 'SELECT 1'\n"
        "async def f(conn, params):\n"
        "    await conn.execute(_SQL, params)\n"
        "    await conn.execute('SELECT ?', params)\n"
        "    await conn.executemany(_SQL, [params])\n"
    )
    assert all_offenders(source, filename="outbox.py") == []


def test_checker_accepts_a_conforming_pure_module():
    source = (
        "from __future__ import annotations\n"
        "import html\n"
        "import re\n"
        "from collections.abc import Sequence\n"
        "from dataclasses import dataclass\n"
        "from datetime import UTC, datetime\n"
        "from enum import StrEnum\n"
        "from shaitan.notify.card import format_duration\n"
        "from shaitan.notify import links\n"
        "from . import errors\n"
        "from .links import deep_link\n"
    )
    assert all_offenders(source, filename="alerts.py") == []


def test_pure_modules_may_not_use_the_io_extras():
    for name in ("asyncio", "logging", "os", "pathlib", "time", "random"):
        assert all_offenders(f"import {name}\n", filename="card.py"), name
        assert all_offenders(f"import {name}\n", filename="outbox.py") == [], name
