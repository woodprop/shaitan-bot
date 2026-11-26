"""Contract tests for the normalization pipeline (D-15 as amended by A2) and tokenizer.

Invisible, combining and look-alike characters are built with ``chr(...)`` so this file
cannot silently hold the wrong code point.
"""

from __future__ import annotations

import pytest

from shaitan.rules.norm import (
    SNIPPET_WIDTH,
    normalize,
    snippet_around,
    token_spans,
    tokens,
)

CYR_IE = chr(0x0435)
CYR_YO = chr(0x0451)
CYR_CAPITAL_YO = chr(0x0401)
CYR_A = chr(0x0430)
COMBINING_DIAERESIS = chr(0x0308)
COMBINING_ACUTE = chr(0x0301)
REMONT = "ремонт"


@pytest.mark.parametrize(
    "raw",
    ["РЕМОНТ", "Ремонт", REMONT],
    ids=["upper", "title", "lower"],
)
def test_case_is_folded(raw):
    assert normalize(raw) == REMONT


@pytest.mark.parametrize(
    "raw",
    [
        CYR_CAPITAL_YO + "ж",
        CYR_YO + "ж",
        CYR_IE + "ж",
        CYR_IE + COMBINING_DIAERESIS + "ж",
    ],
    ids=["capital-yo", "small-yo", "ie", "decomposed"],
)
def test_yo_folds_to_ie(raw):
    assert normalize(raw) == CYR_IE + "ж"


def test_decomposed_yo_alone_normalizes_to_ie():
    assert normalize(CYR_IE + COMBINING_DIAERESIS) == CYR_IE


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (
            "".join(chr(c) for c in (0xFF32, 0xFF25, 0xFF2D, 0xFF2F, 0xFF2E, 0xFF34))
            + "".join(chr(c) for c in (0xFF11, 0xFF12, 0xFF13)),
            "remont123",
        ),
        (chr(0xFF0A), "*"),
        ("".join(chr(c) for c in (0xFF11, 0xFF12, 0xFF13)), "123"),
    ],
    ids=["fullwidth-latin-digits", "fullwidth-asterisk", "fullwidth-digits"],
)
def test_fullwidth_forms_fold_to_ascii(raw, expected):
    assert normalize(raw) == expected


@pytest.mark.parametrize(
    "code_point",
    [0x200B, 0x200C, 0x200D, 0xFEFF, 0x2060, 0x00AD, 0x2068],
    ids=["zwsp", "zwnj", "zwj", "bom", "word-joiner", "soft-hyphen", "bidi-isolate"],
)
def test_format_characters_inside_a_word_are_removed(code_point):
    assert normalize("ре" + chr(code_point) + "монт") == REMONT


def test_combining_stress_mark_is_removed_and_word_stays_one_token():
    stressed = "м" + CYR_IE + COMBINING_ACUTE + "сто"
    assert normalize(stressed) == "место"
    assert len(tokens(normalize(stressed))) == 1


def test_latin_a_and_cyrillic_a_stay_different():
    """Documented homoglyph gap (T-02-03): no confusable folding."""
    assert normalize("a") == "a"
    assert normalize(CYR_A) == CYR_A
    assert normalize("a") != normalize(CYR_A)


def test_second_nfkc_pass_is_pinned_by_u01f0():
    """U+01F0 casefolds to j + U+030C; only a second NFKC recomposes it.

    Fails if the second NFKC step is removed or moves after the Mn strip: the strip
    would then leave the bare letter j. A plain idempotency check would still pass.
    """
    j_caron = chr(0x01F0)
    result = normalize(j_caron)
    assert result == j_caron
    assert result != "j"


def test_normalize_is_idempotent_over_the_bmp():
    offenders = []
    for code_point in range(0xFFFF + 1):
        if 0xD800 <= code_point <= 0xDFFF:
            continue
        once = normalize(chr(code_point))
        if normalize(once) != once:
            offenders.append(f"U+{code_point:04X}")
    assert not offenders, f"non-idempotent code points: {offenders}"


def test_empty_string():
    assert normalize("") == ""
    assert tokens("") == ()
    assert token_spans("") == ()


def test_tokens_keep_underscore_and_drop_punctuation():
    assert tokens("ремонт_кв") == ("ремонт_кв",)
    assert tokens("a,b; c") == ("a", "b", "c")
    assert tokens("#" + REMONT) == (REMONT,)


def test_token_spans_point_at_token_starts():
    norm = "ab  cd,ef"
    spans = token_spans(norm)
    assert spans == (("ab", 0), ("cd", 4), ("ef", 7))
    for token, offset in spans:
        assert norm[offset : offset + len(token)] == token


def test_snippet_window():
    assert SNIPPET_WIDTH == 80
    short = "short text"
    assert snippet_around(short, 3) == short

    long_text = "".join(chr(0x61 + i % 26) for i in range(300))
    snippet = snippet_around(long_text, 100)
    assert len(snippet) == 80
    assert snippet == long_text[60:140]
    assert snippet_around(long_text, 10) == long_text[0:80]
    assert snippet_around(long_text, 295) == long_text[255:300]
