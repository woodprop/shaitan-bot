"""Contract tests that keep the rule engine pieces from drifting (RULE-01, D-20, D-24, D-27).

Immutability, settings versus module constants, public signatures and exports, the
explicit-limit wiring of the production call sites, and the database-free engine import.
"""

from __future__ import annotations

import ast
import dataclasses
import inspect
import re
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType

import pytest

import shaitan.rules as rules_pkg
from shaitan.config import StateSettings
from shaitan.rules.compile import build_ruleset
from shaitan.rules.engine import DEFAULT_MAX_TEXT_LEN, Engine
from shaitan.rules.grammar import DEFAULT_MIN_KW_LEN
from shaitan.rules.models import (
    ChatNiche,
    Evaluation,
    Keyword,
    Match,
    Niche,
    RegexRule,
    Ruleset,
    Stopword,
)
from shaitan.rules.regex_lint import DEFAULT_MAX_REGEX_LEN

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
RULES_DIR = SRC_DIR / "shaitan" / "rules"

# --- immutability (D-24, RESEARCH Pitfall 13) --------------------------------------

_SCALARS = (str, bytes, int, float, bool, type(None), re.Pattern, frozenset)


def mutable_paths(obj: object, path: str = "ruleset") -> list[str]:
    """Paths of every dict, list, set or non-frozen dataclass reachable from ``obj``."""
    if isinstance(obj, _SCALARS):
        return []
    if isinstance(obj, tuple):
        return [p for i, v in enumerate(obj) for p in mutable_paths(v, f"{path}[{i}]")]
    if isinstance(obj, MappingProxyType):
        found: list[str] = []
        for key, value in obj.items():
            found += mutable_paths(key, f"{path}<key {key!r}>")
            found += mutable_paths(value, f"{path}[{key!r}]")
        return found
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        if not type(obj).__dataclass_params__.frozen:
            return [f"{path} (non-frozen {type(obj).__name__})"]
        return [
            p
            for f in dataclasses.fields(obj)
            for p in mutable_paths(getattr(obj, f.name), f"{path}.{f.name}")
        ]
    return [f"{path} ({type(obj).__name__})"]


def rich_ruleset() -> Ruleset:
    return build_ruleset(
        niches=[Niche(1, "repair"), Niche(2, "web")],
        chat_niches=[ChatNiche(-1001, 1), ChatNiche(-1001, 2)],
        keywords=[
            Keyword(1, 1, "ремонт", True, False),
            Keyword(2, 1, "демонтаж", False, False),
            Keyword(3, 1, "отопление дома", False, True),
            Keyword(4, 2, "сайт", True, False),
        ],
        stopwords=[
            Stopword(1, "global", None, "бесплатно", False, False),
            Stopword(2, "niche", 1, "не работает", False, True),
            Stopword(3, "niche", 2, "реклам", True, False),
        ],
        regexes=[
            RegexRule(1, 1, "ремонт.*квартир"),
            RegexRule(2, 2, "сайт.{0,20}заказ"),
            RegexRule(3, 1, "(а+)+$"),  # nested quantifier: skipped by the lint
        ],
    )


def test_rich_ruleset_is_not_vacuous():
    ruleset = rich_ruleset()
    assert ruleset.skipped_regex_ids == (3,)
    assert ruleset.global_stop.exact
    assert ruleset.niche_stop[1].phrases
    assert ruleset.keywords[1].phrases
    assert ruleset.keywords[1].prefix
    assert ruleset.regexes[1] and ruleset.regexes[2]


def test_ruleset_is_deeply_immutable():
    assert mutable_paths(rich_ruleset()) == []


def test_ruleset_assignment_and_mapping_writes_are_refused():
    ruleset = rich_ruleset()
    with pytest.raises(dataclasses.FrozenInstanceError):
        ruleset.skipped_regex_ids = ()  # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        ruleset.keywords[1].exact = {}  # type: ignore[misc]
    with pytest.raises(TypeError):
        ruleset.keywords[99] = ruleset.keywords[1]  # type: ignore[index]
    with pytest.raises(TypeError):
        ruleset.chat_niches[-1001] = ()  # type: ignore[index]
    assert isinstance(ruleset.chat_niches, Mapping)
    assert not isinstance(ruleset.chat_niches, dict)


def test_mutable_walker_reports_a_dict_list_set_and_unfrozen_dataclass():
    @dataclasses.dataclass
    class Loose:
        items: list

    assert mutable_paths({"a": 1})
    assert mutable_paths((1, [2])) == ["ruleset[1] (list)"]
    assert mutable_paths(MappingProxyType({"k": {1}}))
    assert mutable_paths(Loose([]))
    assert mutable_paths(MappingProxyType({"k": (1, "x", None)})) == []


# --- settings versus module constants (A1) ----------------------------------------


def test_rules_settings_defaults_equal_the_module_constants():
    settings = StateSettings(_env_file=None)
    assert settings.rules_min_kw_len == DEFAULT_MIN_KW_LEN
    assert settings.rules_max_regex_len == DEFAULT_MAX_REGEX_LEN
    assert settings.rules_max_text_len == DEFAULT_MAX_TEXT_LEN


def test_exactly_three_rules_settings_and_none_is_a_timeout():
    names = [n for n in StateSettings.model_fields if n.startswith("rules_")]
    assert sorted(names) == [
        "rules_max_regex_len",
        "rules_max_text_len",
        "rules_min_kw_len",
    ]
    assert not [n for n in names if "timeout" in n]


# --- public signatures and exports (D-20, D-27) -----------------------------------


@pytest.mark.parametrize("method", [Engine.match, Engine.evaluate])
def test_engine_match_and_evaluate_take_exactly_text_and_niche_ids(method):
    assert list(inspect.signature(method).parameters) == ["self", "text", "niche_ids"]


def test_result_types_have_the_documented_fields_in_order():
    assert Evaluation.__dataclass_params__.frozen
    assert Match.__dataclass_params__.frozen
    assert [f.name for f in dataclasses.fields(Evaluation)] == [
        "matches",
        "vetoed",
        "skipped_regex_ids",
    ]
    assert [f.name for f in dataclasses.fields(Match)] == [
        "niche_id",
        "rule_id",
        "rule_type",
        "pattern",
        "snippet",
    ]
    result = Engine(None, rich_ruleset()).evaluate("ремонт", [1])
    assert type(result) is Evaluation


def test_package_exports_the_pure_public_surface_and_not_the_loader():
    assert set(rules_pkg.__all__) == {
        "Engine",
        "Evaluation",
        "Match",
        "Ruleset",
        "VetoedBy",
        "build_ruleset",
        "evaluate",
        "match",
        "normalize",
    }
    for name in rules_pkg.__all__:
        assert hasattr(rules_pkg, name), name
    assert "make_sqlite_loader" not in rules_pkg.__all__


# --- explicit-limit wiring (CONTEXT: a module default in production is a bug) ------

# callee -> the keyword every production call must pass
WIRING: dict[str, dict[str, str]] = {
    "src/shaitan/cli.py": {
        "lint_regex": "max_len",
        "validate_keyword": "min_len",
        "validate_stopword": "min_len",
    },
    "src/shaitan/rules/compile.py": {"lint_regex": "max_len"},
    "src/shaitan/rules/load.py": {"build_ruleset": "max_regex_len"},
}


def _callee_name(node: ast.Call) -> str | None:
    if isinstance(node.func, ast.Name):
        return node.func.id
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    return None


def scan_wiring(
    source: str, filename: str, expected: Mapping[str, str]
) -> tuple[list[tuple[str, int, str, str]], dict[str, int]]:
    """Offenders as (file, line, callee, missing keyword) plus the call count per callee."""
    offenders: list[tuple[str, int, str, str]] = []
    counts = dict.fromkeys(expected, 0)
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        name = _callee_name(node)
        if name not in expected:
            continue
        counts[name] += 1
        if not any(kw.arg == expected[name] for kw in node.keywords):
            offenders.append((filename, node.lineno, name, expected[name]))
    return offenders, counts


@pytest.mark.parametrize("relative", sorted(WIRING))
def test_every_limit_is_passed_explicitly_at_production_call_sites(relative):
    source = (REPO_ROOT / relative).read_text(encoding="utf-8")
    offenders, counts = scan_wiring(source, relative, WIRING[relative])
    assert not offenders, "call without its limit keyword: " + "; ".join(
        f"{f}:{line} {callee}() lacks {kw}=" for f, line, callee, kw in offenders
    )
    assert all(n >= 1 for n in counts.values()), f"vacuous check, call counts: {counts}"


def test_wiring_scanner_fails_on_a_dropped_limit_and_accepts_a_passed_one():
    expected = {"lint_regex": "max_len"}
    bad, _ = scan_wiring("lint_regex(p)\n", "x.py", expected)
    assert bad == [("x.py", 1, "lint_regex", "max_len")]
    bad, _ = scan_wiring("mod.lint_regex(p, 200)\n", "x.py", expected)
    assert len(bad) == 1
    ok, counts = scan_wiring("lint_regex(p, max_len=n)\n", "x.py", expected)
    assert ok == [] and counts == {"lint_regex": 1}
    _, counts = scan_wiring("x = 1\n", "x.py", expected)
    assert counts == {"lint_regex": 0}


# --- imports -----------------------------------------------------------------------


def test_importing_the_engine_never_loads_aiosqlite(child_env):
    # -I ignores PYTHONPATH, so the script puts this checkout's src first itself.
    script = (
        "import sys\n"
        f"sys.path.insert(0, {str(SRC_DIR)!r})\n"
        "import shaitan.rules.engine as e\n"
        f"assert e.__file__.startswith({str(RULES_DIR)!r}), e.__file__\n"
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
    assert result.stdout.strip() == "False"


def test_rules_package_holds_the_expected_modules():
    present = {p.stem for p in RULES_DIR.glob("*.py")}
    expected = {
        "__init__",
        "norm",
        "models",
        "grammar",
        "regex_lint",
        "compile",
        "engine",
        "load",
    }
    assert expected <= present, f"missing modules: {sorted(expected - present)}"
