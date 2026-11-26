"""Save-time regex gate for the pure rule engine (RULE-05, D-21 reasons a to l, D-22).

``lint_regex`` is the single source of truth for which admin-authored regexes may be
stored. It returns an empty list for an acceptable pattern and otherwise one
``LintIssue`` per violated rule, each with a stable ``code`` and an admin-facing
message. Stdlib ``re`` only: there is no match-time timeout (a thread budget cannot
interrupt the C matcher, A1), so safety is static, plus the input cap in the engine.

Reasons and codes::

    a  too_long                    pattern longer than ``max_len`` (checked before parsing)
    b  inline_flags                global or scoped flag group (flags are fixed, D-22)
    c  invalid_syntax              parser or ``re.compile`` failure
    d  backreference               numbered, named or conditional group reference
    e  alternation_in_repeat       alternation inside any repetition
    f  multiple_unbounded_repeats  more than one unbounded repetition in the pattern
    g  unbounded_in_lookaround     unbounded repetition inside lookaround or atomic group
    h  repeat_bound_too_large      bounded repetition above ``MAX_BOUNDED_REPEAT``
    i  nested_variable_repeat      repeat whose body holds another variable-width repeat
    j  repeat_cost_too_high        product of repeat weights above ``MAX_REPEAT_COST``
    k  matches_empty_string        the pattern matches the empty string
    l  non_normalized_literal      source holds characters the normalizer would change

Reasons i, j and k close shapes that a to h accept but that measured 6 s to more than
40 s on a 4096-character input (CONTEXT D-21, amended 2026-11-26); the slowest shape
still accepted stays well under a second, pinned by a timing guard in the tests.

Reason l choice. CONTEXT leaves the exact check to the planner. Messages are
normalized (NFKC, casefold, yo-to-ie, ``Cf``/``Mn`` stripped) before matching, so a
regex source containing full-width letters, zero-width or soft-hyphen characters,
combining marks or compatibility forms such as the numero sign can never match and
would silently lose leads. Two checks feed the one code. The first compares the raw
source, casefolded with the two yo letters mapped to ie, against ``normalize(raw)``.
Case and yo are deliberately exempt: the engine compiles with IGNORECASE (D-22) and
rewrites yo at compile time (D-16, A10), so a literal reading that rejected every
upper-case literal would orphan valid rules such as ``САЙТ``. The source is only
compared, never modified.

The second check closes escape spellings (verification W2). An escape such as the
``\\u200b`` or ``\\uff21`` forms, a hex, octal or ``\\N{...}`` escape is not a literal
character in the source, so the raw comparison cannot see it. The lint therefore parses
the very source the engine compiles (the raw pattern with raw yo letters already
rewritten to ie, as ``compile._compile_regex`` does) and tests every literal code point
the parser produced, including class members and range endpoints, against the same
rule: ``chr(cp).casefold()`` must equal ``normalize(chr(cp))``. Only an escape can still
carry a yo letter after the rewrite, and such a literal never matches normalized text,
so it is rejected, while a raw yo letter stays accepted. Escapes that denote code points
normalization leaves alone (``\\x41``, ``\\101``, ``\\u0440``) still pass. Class range
interiors are not enumerated; only the two endpoints are checked.

``re._parser`` and ``re._constants`` are private; they are imported in this module only
and a test pins the node names relied on (RESEARCH Pitfall 17), so a future Python
change cannot silently turn the lint into a pass-everything function.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass
from re import _constants as _sre_constants
from re import _parser as _sre_parser

from .norm import normalize

DEFAULT_MAX_REGEX_LEN = 200
MAX_BOUNDED_REPEAT = 100
# Same constant the compile step uses (D-22): case-insensitive, Unicode, nothing else.
REGEX_FLAGS = re.UNICODE | re.IGNORECASE
# Weight of an unbounded repeat in the cumulative cost; calibrated against the
# measured 4096-character inputs the engine allows (see the timing guard in the tests).
UNBOUNDED_WEIGHT = 4096
MAX_REPEAT_COST = 12000

_MAXREPEAT = _sre_constants.MAXREPEAT
_REPEATS = frozenset(
    {
        _sre_constants.MAX_REPEAT,
        _sre_constants.MIN_REPEAT,
        _sre_constants.POSSESSIVE_REPEAT,
    }
)
_LOOKAROUNDS = frozenset({_sre_constants.ASSERT, _sre_constants.ASSERT_NOT})
_GROUPREFS = frozenset({_sre_constants.GROUPREF, _sre_constants.GROUPREF_EXISTS})

# Cyrillic small yo (U+0451) and small ie (U+0435), spelled as code points.
_YO = chr(0x0451)
_IE = chr(0x0435)
# Same rewrite the engine applies to the compile source (compile._YO_REWRITE).
_YO_REWRITE = {0x0451: 0x0435, 0x0401: 0x0435}
_LITERALS = frozenset({_sre_constants.LITERAL, _sre_constants.NOT_LITERAL})


@dataclass(frozen=True, slots=True)
class LintIssue:
    """One violated rule: a stable machine ``code`` and an admin-facing ``message``."""

    code: str
    message: str


_MESSAGES: dict[str, str] = {
    "inline_flags": "Inline flags such as (?i) or (?m) are not allowed. Matching is already case-insensitive; remove the flag group.",
    "backreference": "Backreferences such as \\1 or (?P=name) are not allowed. Repeat the sub-pattern instead of referring to it.",
    "alternation_in_repeat": "An alternation (a|b) inside a repeat is not allowed. Use a character class such as [ab], or split into separate rules.",
    "multiple_unbounded_repeats": "The regex has more than one unbounded repeat (*, + or {n,}). Keep one, and give the others a bounded limit such as .{0,50}.",
    "unbounded_in_lookaround": "An unbounded repeat (*, + or {n,}) inside a lookaround or atomic group is not allowed. Use a bounded repeat such as .{0,50}.",
    "repeat_bound_too_large": "A repeat bound is larger than "
    + str(MAX_BOUNDED_REPEAT)
    + ". Use a smaller bound such as {0,50}.",
    "nested_variable_repeat": "A variable repeat is nested inside another repeat, which can make matching extremely slow. Flatten it or split into separate rules.",
    "repeat_cost_too_high": "The combined cost of the repeats is too high and could make matching slow. Use a bounded upper limit or split into separate rules.",
    "matches_empty_string": "The regex matches the empty string and would fire on every message. Require at least one literal character.",
    "non_normalized_literal": "The regex contains full-width, invisible or combining characters (or other forms that normalization changes) and could never match. Retype it in canonical form: plain typed letters, no invisible, full-width or combining characters. Escapes such as \\u200b, \\uff21 or \\u0451 count too.",
}


def _issue(code: str) -> LintIssue:
    return LintIssue(code, _MESSAGES[code])


class _Findings:
    """Accumulator for one walk over a parsed pattern."""

    __slots__ = ("codes", "cost", "unbounded")

    def __init__(self) -> None:
        self.codes: set[str] = set()
        self.unbounded = 0
        self.cost = 1


def _walk(sub: object, found: _Findings, in_repeat: bool) -> tuple[bool, bool]:
    """Walk a parsed sequence; return ``(has_unbounded_repeat, has_variable_repeat)``."""
    has_unbounded = False
    has_variable = False
    for op, av in sub:  # type: ignore[attr-defined]
        unbounded, variable = _visit(op, av, found, in_repeat)
        has_unbounded = has_unbounded or unbounded
        has_variable = has_variable or variable
    return has_unbounded, has_variable


def _visit(
    op: object, av: object, found: _Findings, in_repeat: bool
) -> tuple[bool, bool]:
    if op in _REPEATS:
        low, high, body = av  # type: ignore[misc]
        unbounded = high == _MAXREPEAT
        variable = low != high
        if unbounded:
            found.unbounded += 1
        elif high > MAX_BOUNDED_REPEAT:
            found.codes.add("repeat_bound_too_large")
        if variable:
            found.cost *= UNBOUNDED_WEIGHT if unbounded else high - low + 1
        body_unbounded, body_variable = _walk(body, found, True)
        if high > 1 and body_variable:
            found.codes.add("nested_variable_repeat")
        return unbounded or body_unbounded, variable or body_variable
    if op == _sre_constants.SUBPATTERN:
        _group, add_flags, del_flags, body = av  # type: ignore[misc]
        if add_flags or del_flags:
            found.codes.add("inline_flags")
        return _walk(body, found, in_repeat)
    if op == _sre_constants.BRANCH:
        if in_repeat:
            found.codes.add("alternation_in_repeat")
        has_unbounded = has_variable = False
        for alternative in av[1]:  # type: ignore[index]
            unbounded, variable = _walk(alternative, found, in_repeat)
            has_unbounded = has_unbounded or unbounded
            has_variable = has_variable or variable
        return has_unbounded, has_variable
    if op in _LOOKAROUNDS or op == _sre_constants.ATOMIC_GROUP:
        body = av[1] if op in _LOOKAROUNDS else av  # type: ignore[index]
        unbounded, variable = _walk(body, found, in_repeat)
        if unbounded:
            found.codes.add("unbounded_in_lookaround")
        return unbounded, variable
    if op in _GROUPREFS:
        found.codes.add("backreference")
        if op == _sre_constants.GROUPREF_EXISTS:
            _group, yes_body, no_body = av  # type: ignore[misc]
            has_unbounded = has_variable = False
            for body in (yes_body, no_body):
                if body is not None:
                    unbounded, variable = _walk(body, found, in_repeat)
                    has_unbounded = has_unbounded or unbounded
                    has_variable = has_variable or variable
            return has_unbounded, has_variable
        return False, False
    return _walk_unknown(av, found, in_repeat)


def _walk_unknown(av: object, found: _Findings, in_repeat: bool) -> tuple[bool, bool]:
    """Fallback for node kinds this module does not know: never skip nested bodies."""
    if isinstance(av, _sre_parser.SubPattern):
        return _walk(av, found, in_repeat)
    has_unbounded = has_variable = False
    if isinstance(av, (list, tuple)):
        for item in av:
            unbounded, variable = _walk_unknown(item, found, in_repeat)
            has_unbounded = has_unbounded or unbounded
            has_variable = has_variable or variable
    return has_unbounded, has_variable


def _code_point_changes(cp: int) -> bool:
    """True when ``normalize`` would alter the character, ignoring plain case folding."""
    ch = chr(cp)
    return ch.casefold() != normalize(ch)


def _subpatterns(av: object) -> Iterator[object]:
    """Every parsed sub-sequence nested anywhere inside a node argument."""
    if isinstance(av, _sre_parser.SubPattern):
        yield av
    elif isinstance(av, (list, tuple)):
        for item in av:
            yield from _subpatterns(item)


def _has_changed_code_point(sub: object) -> bool:
    """True when a literal, class member or class range endpoint is not normalized."""
    for op, av in sub:  # type: ignore[attr-defined]
        if op in _LITERALS:
            if _code_point_changes(av):
                return True
        elif op == _sre_constants.IN:
            for member_op, member in av:  # type: ignore[misc]
                if member_op == _sre_constants.LITERAL:
                    if _code_point_changes(member):
                        return True
                elif member_op == _sre_constants.RANGE and any(
                    _code_point_changes(end) for end in member
                ):
                    return True
        else:
            for child in _subpatterns(av):
                if _has_changed_code_point(child):
                    return True
    return False


def _escape_spelled_non_normalized(raw: str) -> bool:
    """Check the code points the engine's compile source denotes (W2)."""
    try:
        parsed = _sre_parser.parse(raw.translate(_YO_REWRITE))
        return _has_changed_code_point(parsed)
    except (re.error, OverflowError, RecursionError):
        # The yo rewrite can break a class range; the engine skips such a row.
        return False


def _syntax_issue(exc: Exception) -> LintIssue:
    """Positions and parser wording only; the pattern body is never echoed."""
    if isinstance(exc, re.error):
        where = f" at position {exc.pos}" if exc.pos is not None else ""
        detail = f"{exc.msg}{where}"
    elif isinstance(exc, OverflowError):
        detail = "a repeat count is too large"
    else:
        detail = "the pattern is nested too deeply"
    return LintIssue(
        "invalid_syntax",
        f"The regex is not valid: {detail}. Fix the syntax and try again.",
    )


# Report order follows the reason letters of D-21.
_ORDER = (
    "inline_flags",
    "backreference",
    "alternation_in_repeat",
    "multiple_unbounded_repeats",
    "unbounded_in_lookaround",
    "repeat_bound_too_large",
    "nested_variable_repeat",
    "repeat_cost_too_high",
)


def lint_regex(raw: str, *, max_len: int = DEFAULT_MAX_REGEX_LEN) -> list[LintIssue]:
    """Return the reasons ``raw`` must be rejected; an empty list means accepted."""
    if len(raw) > max_len:
        return [
            LintIssue(
                "too_long",
                f"The regex is longer than {max_len} characters. "
                "Shorten it or split it into separate rules.",
            )
        ]

    try:
        parsed = _sre_parser.parse(raw)
        compiled = re.compile(raw, REGEX_FLAGS)
    except (re.error, OverflowError, RecursionError) as exc:
        return [_syntax_issue(exc)]

    found = _Findings()
    if parsed.state.flags & ~re.UNICODE:
        found.codes.add("inline_flags")
    try:
        _walk(parsed, found, False)
    except RecursionError as exc:
        return [_syntax_issue(exc)]
    if found.unbounded > 1:
        found.codes.add("multiple_unbounded_repeats")
    if found.cost > MAX_REPEAT_COST:
        found.codes.add("repeat_cost_too_high")

    issues = [_issue(code) for code in _ORDER if code in found.codes]
    if compiled.search("") is not None:
        issues.append(_issue("matches_empty_string"))
    if raw.casefold().replace(_YO, _IE) != normalize(
        raw
    ) or _escape_spelled_non_normalized(raw):
        issues.append(_issue("non_normalized_literal"))
    return issues
