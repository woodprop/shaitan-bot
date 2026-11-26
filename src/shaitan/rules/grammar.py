"""Save-time grammar for keywords and stop-words (D-17, D-18, D-19).

One validator serves the CLI now and the admin bot in Phase 6, so save semantics
and match semantics cannot drift: the text is normalized with the very same
``normalize`` and ``tokens`` the matcher uses (D-16).

Exactly two shapes are accepted: a single token with an optional trailing ``*``
(prefix rule) and a multi-token phrase with no wildcard. Stop-words use the
identical grammar and minimum length (D-19 as amended by A6).

Imports are limited to ``dataclasses`` and ``shaitan.rules.norm`` (D-26).
"""

from __future__ import annotations

from dataclasses import dataclass

from .norm import normalize, tokens

# Must equal ``StateSettings.rules_min_kw_len``'s default; tests/test_config.py ties them.
DEFAULT_MIN_KW_LEN = 3


@dataclass(frozen=True, slots=True)
class PatternSpec:
    """A validated pattern, ready to be stored as a keyword or stop-word row.

    ``pattern_normalized`` holds the stem without the star (A8). The matcher
    consumes only ``pattern_normalized``, ``is_prefix`` and ``is_phrase``;
    ``pattern_raw`` keeps the operator's own text for display.
    """

    pattern_raw: str
    pattern_normalized: str
    is_prefix: bool
    is_phrase: bool


class GrammarError(ValueError):
    """The operator text breaks the pattern grammar.

    ``code`` is a stable machine-readable string; the message is an admin-facing
    English sentence that names the broken rule and how to fix it.
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _validate(raw: str, min_len: int) -> PatternSpec:
    if min_len < 1:
        raise ValueError("min_len must be at least 1")

    pattern_raw = raw.strip()
    # A full-width star or question mark is already ASCII after NFKC (D-16).
    text = normalize(raw).strip()

    if not text:
        raise GrammarError(
            "empty", "The pattern is empty. Enter a word or a phrase."
        )
    if "?" in text:
        raise GrammarError(
            "glob_question",
            "A question mark is not supported. Write the exact word, or end a "
            "single word with * to match any continuation.",
        )

    star_count = text.count("*")
    is_prefix = False
    stem = text
    if star_count:
        if text[0] == "*":
            raise GrammarError(
                "leading_wildcard",
                "A leading * is not supported. A star may only end a single word, "
                "for example ремонт*.",
            )
        if star_count > 1 or text[-1] != "*" or text[-2].isspace():
            raise GrammarError(
                "embedded_wildcard",
                "Use at most one * and place it directly after the last letter of "
                "a single word, for example ремонт*.",
            )
        is_prefix = True
        stem = text[:-1]

    parts = tokens(stem)
    if not parts:
        raise GrammarError(
            "no_word_characters",
            "The pattern contains no letters or digits. Enter a word or a phrase.",
        )
    if is_prefix and len(parts) > 1:
        raise GrammarError(
            "phrase_wildcard",
            "A phrase cannot end with *. Use a single word with *, or the exact "
            "phrase without *.",
        )

    pattern_normalized = " ".join(parts)
    if len(pattern_normalized) < min_len:
        raise GrammarError(
            "too_short",
            f"The pattern is {len(pattern_normalized)} character(s) long after "
            f"normalization (the star is not counted); the minimum is {min_len}. "
            "Use a longer word or phrase.",
        )

    return PatternSpec(
        pattern_raw=pattern_raw,
        pattern_normalized=pattern_normalized,
        is_prefix=is_prefix,
        is_phrase=len(parts) > 1,
    )


def validate_keyword(raw: str, *, min_len: int = DEFAULT_MIN_KW_LEN) -> PatternSpec:
    """Turn admin text into a keyword ``PatternSpec`` or raise ``GrammarError``."""
    return _validate(raw, min_len)


def validate_stopword(raw: str, *, min_len: int = DEFAULT_MIN_KW_LEN) -> PatternSpec:
    """Stop-word grammar mirrors keyword grammar exactly (D-19 as amended by A6)."""
    return _validate(raw, min_len)
