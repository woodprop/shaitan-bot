"""Accept and reject matrix for ``shaitan.rules.regex_lint`` (RULE-05, D-21 reasons a to h).

Each reject row asserts the exact set of codes among the eight locked reasons a to h, so
the later measured-gap codes (i, j, k) and reason l cannot break these rows.
"""

from __future__ import annotations

import re
import time
from re import _constants as sre_constants

import pytest

from shaitan.rules.regex_lint import (
    DEFAULT_MAX_REGEX_LEN,
    REGEX_FLAGS,
    LintIssue,
    lint_regex,
)

LOCKED_CODES = frozenset(
    {
        "too_long",
        "inline_flags",
        "invalid_syntax",
        "backreference",
        "alternation_in_repeat",
        "multiple_unbounded_repeats",
        "unbounded_in_lookaround",
        "repeat_bound_too_large",
    }
)


def codes(pattern: str, **kwargs: int) -> list[str]:
    return [issue.code for issue in lint_regex(pattern, **kwargs)]


def test_tracer_accepts_plain_and_rejects_nested_unbounded():
    assert lint_regex("ремонт.*квартир") == []
    assert "multiple_unbounded_repeats" in codes("(.*)+")


REJECT_ROWS = [
    ("(.*)+", {"multiple_unbounded_repeats"}),
    ("(.+)*", {"multiple_unbounded_repeats"}),
    ("(a+)+", {"multiple_unbounded_repeats"}),
    ("a*a*b", {"multiple_unbounded_repeats"}),
    (r"(a)\1", {"backreference"}),
    ("(?P<x>a)(?P=x)", {"backreference"}),
    ("(?i)abc", {"inline_flags"}),
    ("(?i:abc)", {"inline_flags"}),
    ("(?m)x", {"inline_flags"}),
    ("(foo|bar)+", {"alternation_in_repeat"}),
    ("(?:ab|cd){2}", {"alternation_in_repeat"}),
    (r"(?=\w+)b", {"unbounded_in_lookaround"}),
    ("(?>a+)b", {"unbounded_in_lookaround"}),
    ("x{1,101}", {"repeat_bound_too_large"}),
    ("x{101}", {"repeat_bound_too_large"}),
    ("(?<!a+)b", {"invalid_syntax"}),
    ("a{99999999999}", {"invalid_syntax"}),
    ("(unclosed", {"invalid_syntax"}),
    ("a" * 201, {"too_long"}),
]


@pytest.mark.parametrize(("pattern", "expected"), REJECT_ROWS)
def test_reject_table(pattern, expected):
    assert set(codes(pattern)) & LOCKED_CODES == expected


ACCEPT_PATTERNS = [
    "ремонт.*квартир",
    "x{1,5}y",
    "(?:ab){2,4}",
    r"\d{3}-\d{4}",
    r"ищу\s+(?:подрядчика|мастера)",
    r"\w{1,30}x",
    "[а-яё]+",
    r"ремонт\s?квартир",
    "(a|b)+",
]


@pytest.mark.parametrize("pattern", ACCEPT_PATTERNS)
def test_accept_table(pattern):
    assert lint_regex(pattern) == []


def test_custom_max_len_is_honored():
    assert codes("abcdef", max_len=5) == ["too_long"]
    assert codes("abcde", max_len=5) == []
    assert codes("a" * 201, max_len=300) == []


def test_over_length_pattern_returns_one_issue_without_parsing():
    start = time.perf_counter()
    issues = lint_regex("(" * 10000)
    elapsed = time.perf_counter() - start
    assert [i.code for i in issues] == ["too_long"]
    assert elapsed < 0.5


def test_every_issue_has_a_message():
    for pattern, _expected in REJECT_ROWS:
        for issue in lint_regex(pattern):
            assert isinstance(issue, LintIssue)
            assert issue.message.strip()


def test_invalid_syntax_message_does_not_echo_the_pattern():
    (issue,) = lint_regex("(secretbody")
    assert "secretbody" not in issue.message


def test_each_code_appears_at_most_once():
    result = codes("(a|b|(c|d)+)+(e|f)*")
    assert len(result) == len(set(result))


def test_default_limit_and_flags_constants():
    assert DEFAULT_MAX_REGEX_LEN == 200
    assert REGEX_FLAGS == re.UNICODE | re.IGNORECASE


def test_parser_node_names_are_pinned():
    # Pitfall 17: the lint reads private parser internals; if a future Python renames
    # a node this fails loudly instead of the lint silently passing everything.
    for name in (
        "MAX_REPEAT",
        "MIN_REPEAT",
        "POSSESSIVE_REPEAT",
        "ATOMIC_GROUP",
        "BRANCH",
        "GROUPREF",
        "GROUPREF_EXISTS",
        "ASSERT",
        "ASSERT_NOT",
        "SUBPATTERN",
        "MAXREPEAT",
    ):
        assert hasattr(sre_constants, name), name
    assert "multiple_unbounded_repeats" in codes("(.*)+")
    assert "backreference" in codes(r"(a)\1")
    assert "unbounded_in_lookaround" in codes(r"(?=\w+)b")
    assert "alternation_in_repeat" in codes("(foo|bar)+")


# --- measured-gap reasons i, j, k (D-21 amended 2026-11-26) ---------------------------

MEASURED_GAP_ROWS = [
    ("(?:a{1,10}){1,10}x", "nested_variable_repeat"),
    ("(?:a{0,100}){0,100}b", "nested_variable_repeat"),
    (r"(?:\d+\s?){1,5}", "nested_variable_repeat"),
    ("a+.{0,100}x", "repeat_cost_too_high"),
    ("a{0,30}a{0,30}a{0,30}x", "repeat_cost_too_high"),
    ("a{0,10}a{0,10}a{0,10}a{0,10}x", "repeat_cost_too_high"),
    ("a{0,100}a{0,100}a{0,100}x", "repeat_cost_too_high"),
    ("a*", "matches_empty_string"),
    (r"\d*", "matches_empty_string"),
    ("(?:)", "matches_empty_string"),
    ("", "matches_empty_string"),
]


@pytest.mark.parametrize(("pattern", "code"), MEASURED_GAP_ROWS)
def test_measured_gap_shapes_are_rejected(pattern, code):
    assert code in codes(pattern)


def test_exact_codes_for_the_documented_gap_shapes():
    assert codes("a+.{0,100}x") == ["repeat_cost_too_high"]
    assert codes("(?:a{1,10}){1,10}x") == ["nested_variable_repeat"]
    assert codes("a*") == ["matches_empty_string"]


DOCUMENTED_ACCEPTED_SHAPES = [
    "a{0,100}a{0,100}x",
    r"\w+\d",
    "ремонт.*квартир",
    r"\w{1,30}x",
    "a+b",
    r"\w+\s?\d",
    r"(?:\d{3}-){3}",
]


@pytest.mark.parametrize("pattern", DOCUMENTED_ACCEPTED_SHAPES)
def test_documented_shapes_stay_accepted(pattern):
    assert lint_regex(pattern) == []


# --- reason l: non_normalized_literal -------------------------------------------------

_REMONT_HEAD = chr(0x0440) + chr(0x0435)
_REMONT_TAIL = chr(0x043C) + chr(0x043E) + chr(0x043D) + chr(0x0442)
_FULL_WIDTH_REMONT = "".join(
    chr(c) for c in (0xFF52, 0xFF45, 0xFF4D, 0xFF4F, 0xFF4E, 0xFF54)
)

NON_NORMALIZED = [
    _FULL_WIDTH_REMONT + r"\d{3}",  # full-width letters
    _REMONT_HEAD + chr(0x200B) + _REMONT_TAIL,  # zero-width space
    _REMONT_HEAD + chr(0x00AD) + _REMONT_TAIL,  # soft hyphen
    _REMONT_HEAD + chr(0x0301) + _REMONT_TAIL,  # combining acute
    _REMONT_HEAD
    + _REMONT_TAIL
    + r"\s?"
    + chr(0x0438)
    + chr(0x0306),  # decomposed short i
    chr(0x2116) + r"\d{3}",  # numero sign
]


@pytest.mark.parametrize("pattern", NON_NORMALIZED, ids=ascii)
def test_non_normalized_source_is_rejected_with_only_that_code(pattern):
    issues = lint_regex(pattern)
    assert [i.code for i in issues] == ["non_normalized_literal"]
    assert "canonical form" in issues[0].message


NORMALIZATION_EXEMPT = [
    r"САЙТ\s?под\s?ключ",
    "Ремонт.*Квартир",
    "РЕМОНТ",
    "ёж",
    "Ёж",
    "[а-яё]+",
    r"\D\d{3}x",
]


@pytest.mark.parametrize("pattern", NORMALIZATION_EXEMPT, ids=ascii)
def test_case_yo_and_escapes_are_exempt(pattern):
    assert lint_regex(pattern) == []


# --- timing guard (ROADMAP criterion 4) -----------------------------------------------

HOSTILE_TEXTS = {
    "cyrillic": "я" * 4096,
    "latin": "a" * 4096,
    "near_miss": "a" * 4095 + "!",
    "spaces": " " * 4096,
    "repeated_word": ("ремонт " * 800)[:4096],
}
TIME_BOUND_SECONDS = 3.0


@pytest.mark.parametrize("pattern", DOCUMENTED_ACCEPTED_SHAPES)
@pytest.mark.parametrize("label", sorted(HOSTILE_TEXTS))
def test_accepted_shapes_finish_within_the_guard(pattern, label):
    assert lint_regex(pattern) == [], "guard must only time accepted shapes"
    text = HOSTILE_TEXTS[label]
    assert len(text) == 4096
    compiled = re.compile(pattern, REGEX_FLAGS)
    start = time.perf_counter()
    compiled.search(text)
    elapsed = time.perf_counter() - start
    assert elapsed < TIME_BOUND_SECONDS, f"{pattern!r} on {label} took {elapsed:.2f}s"
