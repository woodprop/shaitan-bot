"""AST import wall for ``shaitan.rules`` (D-26, RULE-01, A11).

Every module under ``src/shaitan/rules`` is parsed, so modules added by later plans are
covered without editing this file. Only ``load.py`` may import ``aiosqlite``.
"""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
RULES_DIR = REPO_ROOT / "src" / "shaitan" / "rules"

FORBIDDEN_MODULES: frozenset[str] = frozenset(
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
FORBIDDEN_BUILTIN_CALLS: frozenset[str] = frozenset({"open", "print", "input"})
LOADER_MODULE = "load.py"
LOADER_ALLOWED: frozenset[str] = frozenset({"aiosqlite"})


def _module_files() -> list[Path]:
    files = sorted(RULES_DIR.glob("*.py"))
    assert files, f"no python files found under {RULES_DIR}"
    return files


def forbidden_import_hits(
    tree: ast.AST, allowed: frozenset[str] = frozenset()
) -> list[tuple[int, str]]:
    """(line, module) for every forbidden import at any nesting depth."""
    hits: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            modules = [node.module]
        else:
            continue
        for module in modules:
            top = module.split(".")[0]
            if top in FORBIDDEN_MODULES and top not in allowed:
                hits.append((node.lineno, module))
    return hits


def foreign_shaitan_hits(tree: ast.AST) -> list[tuple[int, str]]:
    """(line, module) for imports of shaitan modules outside ``shaitan.rules``."""
    hits: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "shaitan" or (
                    alias.name.startswith("shaitan.")
                    and not alias.name.startswith("shaitan.rules")
                ):
                    hits.append((node.lineno, alias.name))
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            if node.module == "shaitan":
                hits.append((node.lineno, "shaitan"))
            elif node.module.startswith("shaitan.") and not (
                node.module == "shaitan.rules"
                or node.module.startswith("shaitan.rules.")
            ):
                hits.append((node.lineno, node.module))
    return hits


def forbidden_call_hits(tree: ast.AST) -> list[tuple[int, str]]:
    """(line, name) for every call to a forbidden builtin."""
    return [
        (node.lineno, node.func.id)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in FORBIDDEN_BUILTIN_CALLS
    ]


def all_offenders(source: str, allowed: frozenset[str] = frozenset()) -> list[str]:
    tree = ast.parse(source)
    return (
        [
            f"line {line} imports {name}"
            for line, name in forbidden_import_hits(tree, allowed)
        ]
        + [f"line {line} imports {name}" for line, name in foreign_shaitan_hits(tree)]
        + [f"line {line} calls {name}()" for line, name in forbidden_call_hits(tree)]
    )


@pytest.mark.parametrize("path", _module_files(), ids=lambda p: p.name)
def test_module_respects_the_import_wall(path):
    allowed = LOADER_ALLOWED if path.name == LOADER_MODULE else frozenset()
    offenders = [
        f"{path}: {problem}"
        for problem in all_offenders(path.read_text(encoding="utf-8"), allowed)
    ]
    assert not offenders, "pure-module boundary violated:\n" + "\n".join(offenders)


def test_importing_the_package_leaves_io_modules_unloaded(child_env):
    # -I ignores PYTHONPATH, so the script puts this checkout's src first itself; the
    # assertion on __file__ proves the package under test is the one in this tree.
    script = (
        "import sys\n"
        f"sys.path.insert(0, {str(RULES_DIR.parent.parent)!r})\n"
        "import shaitan.rules as r\n"
        f"assert r.__file__.startswith({str(RULES_DIR)!r}), r.__file__\n"
        "r.Engine(None, r.build_ruleset(niches=[], chat_niches=[], keywords=[])).match('x', [1])\n"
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


def _imports_top_level(tree: ast.AST, name: str) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.Import) and any(
            alias.name.split(".")[0] == name for alias in node.names
        ):
            return True
        if (
            isinstance(node, ast.ImportFrom)
            and node.level == 0
            and node.module
            and node.module.split(".")[0] == name
        ):
            return True
    return False


def test_only_the_loader_module_imports_aiosqlite():
    importers = sorted(
        path.name
        for path in _module_files()
        if _imports_top_level(ast.parse(path.read_text(encoding="utf-8")), "aiosqlite")
    )
    assert importers == [LOADER_MODULE]


@pytest.mark.parametrize(
    ("module", "expect_aiosqlite"),
    [
        ("shaitan.rules.engine", False),
        ("shaitan.rules", False),
        ("shaitan.rules.load", True),
    ],
)
def test_aiosqlite_is_loaded_only_by_the_loader_module(
    child_env, module, expect_aiosqlite
):
    script = (
        "import sys\n"
        f"sys.path.insert(0, {str(RULES_DIR.parent.parent)!r})\n"
        f"import {module}\n"
        f"assert ({module}.__file__ or '').startswith({str(RULES_DIR.parent)!r})\n"
        "print('aiosqlite' in sys.modules)\n"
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
    assert result.stdout.strip() == str(expect_aiosqlite)


# --- the checkers must actually fail on violations ----------------------------------


def test_checker_flags_forbidden_import():
    assert all_offenders("import aiosqlite\n")
    assert all_offenders("def f():\n    from sqlite3 import connect\n")


def test_checker_flags_print_call():
    assert all_offenders("print('x')\n")


def test_checker_flags_foreign_shaitan_import():
    assert all_offenders("from shaitan import db\n")
    assert all_offenders("from shaitan.config import Settings\n")
    assert all_offenders("import shaitan.db\n")


def test_checker_accepts_pure_source_and_package_relative_imports():
    assert all_offenders("import re\nimport unicodedata\n") == []
    assert (
        all_offenders("from .models import Match\nfrom shaitan.rules.norm import x\n")
        == []
    )


def test_loader_may_import_aiosqlite_but_nothing_else_forbidden():
    assert all_offenders("import aiosqlite\n", LOADER_ALLOWED) == []
    assert all_offenders("import aiosqlite\nimport socket\n", LOADER_ALLOWED)
