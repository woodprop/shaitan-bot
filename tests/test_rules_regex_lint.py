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
