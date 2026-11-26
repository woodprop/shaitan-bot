"""Save-time grammar for keywords and stop-words (RULE-03, RULE-04, D-17, D-18, D-19)."""

from __future__ import annotations

import pytest

from shaitan.rules.compile import build_ruleset
from shaitan.rules.engine import Engine
from shaitan.rules.grammar import (
    DEFAULT_MIN_KW_LEN,
    GrammarError,
    PatternSpec,
    validate_keyword,
    validate_stopword,
)
from shaitan.rules.models import ChatNiche, Keyword, Niche

ZWSP = "\u200b"
FULLWIDTH_STAR = "\uff0a"
FULLWIDTH_REPAIR = "\uff52\uff45\uff50\uff41\uff49\uff52"  # fullwidth "repair"


def triple(spec: PatternSpec) -> tuple[str, bool, bool]:
    """The only fields the matcher consumes; ``pattern_raw`` differs per variant."""
    return (spec.pattern_normalized, spec.is_prefix, spec.is_phrase)


def test_tracer_validated_prefix_keyword_fires_through_the_engine():
    spec = validate_keyword("ремонт*")
    assert (spec.pattern_normalized, spec.is_prefix, spec.is_phrase) == (
        "ремонт",
        True,
        False,
    )

    ruleset = build_ruleset(
        niches=[Niche(1, "repair")],
        chat_niches=[ChatNiche(-100, 1)],
        keywords=[
            Keyword(
                id=7,
                niche_id=1,
                pattern_normalized=spec.pattern_normalized,
                is_prefix=spec.is_prefix,
                is_phrase=spec.is_phrase,
            )
        ],
    )
    engine = Engine(None, ruleset)

    matches = engine.match("нужен ремонтом и ремонта", [1])

    assert len(matches) == 1
    assert matches[0].rule_id == 7
    assert matches[0].rule_type == "keyword"
    assert matches[0].pattern == "ремонт"


# (raw, pattern_normalized, is_prefix, is_phrase)
ACCEPT = [
    ("ремонт", "ремонт", False, False),
    ("ремонт*", "ремонт", True, False),
    ("РЕМОНТ*", "ремонт", True, False),
    ("Ремонт*", "ремонт", True, False),
    ("ёлка*", "елка", True, False),
    ("Ёлка", "елка", False, False),
    (FULLWIDTH_REPAIR + FULLWIDTH_STAR, "repair", True, False),
    ("repair" + FULLWIDTH_STAR, "repair", True, False),
    ("ре" + ZWSP + "монт*", "ремонт", True, False),
    ("ремонт_квартир*", "ремонт_квартир", True, False),
    ("его*", "его", True, False),
    ("ищу подрядчика", "ищу подрядчика", False, True),
    ("ищу,подрядчика", "ищу подрядчика", False, True),
    ("ищу   подрядчика", "ищу подрядчика", False, True),
    ("ищу подрядчика ", "ищу подрядчика", False, True),
    ("  ищу подрядчика", "ищу подрядчика", False, True),
    ("я я", "я я", False, True),
]

# (raw, code)
REJECT = [
    ("", "empty"),
    ("   ", "empty"),
    (ZWSP, "empty"),
    ("ремонт?", "glob_question"),
    ("р?монт", "glob_question"),
    ("*ремонт", "leading_wildcard"),
    ("***", "leading_wildcard"),
    ("*", "leading_wildcard"),
    (FULLWIDTH_STAR + "ремонт", "leading_wildcard"),
    ("рем*нт", "embedded_wildcard"),
    ("ремонт**", "embedded_wildcard"),
    ("ремонт *", "embedded_wildcard"),
    ("ищу подрядчик*", "phrase_wildcard"),
    ("!!!", "no_word_characters"),
    ("да*", "too_short"),
    ("да", "too_short"),
]


@pytest.mark.parametrize(("raw", "normalized", "is_prefix", "is_phrase"), ACCEPT)
def test_accepted_shapes(raw, normalized, is_prefix, is_phrase):
    spec = validate_keyword(raw)
    assert triple(spec) == (normalized, is_prefix, is_phrase)
    assert spec.pattern_raw == raw.strip()


@pytest.mark.parametrize(("raw", "code"), REJECT)
def test_rejected_shapes_carry_a_stable_code(raw, code):
    with pytest.raises(GrammarError) as info:
        validate_keyword(raw)
    assert info.value.code == code
    assert str(info.value)
    assert isinstance(info.value, ValueError)


@pytest.mark.parametrize(("raw", "normalized", "is_prefix", "is_phrase"), ACCEPT)
def test_stopword_parity_on_accepted_shapes(raw, normalized, is_prefix, is_phrase):
    assert validate_stopword(raw) == validate_keyword(raw)


@pytest.mark.parametrize(("raw", "code"), REJECT)
def test_stopword_parity_on_rejected_shapes(raw, code):
    with pytest.raises(GrammarError) as info:
        validate_stopword(raw)
    assert info.value.code == code


def test_stopword_parity_honors_min_len_too():
    with pytest.raises(GrammarError) as info:
        validate_stopword("ремонт", min_len=7)
    assert info.value.code == "too_short"
    assert validate_stopword("ремонт", min_len=6) == validate_keyword(
        "ремонт", min_len=6
    )


@pytest.mark.parametrize(
    "variants",
    [
        [
            "ремонт*",
            "РЕМОНТ*",
            "Ремонт*",
            "ре" + ZWSP + "монт*",
            "ремонт" + FULLWIDTH_STAR,
        ],
        ["елка*", "ёлка*", "Ёлка*", "Елка*"],
        [
            "repair*",
            FULLWIDTH_REPAIR + FULLWIDTH_STAR,
            "REPAIR*",
            "repair" + FULLWIDTH_STAR,
        ],
        [
            "ищу подрядчика",
            "ищу,подрядчика",
            "ищу   подрядчика",
            "Ищу Подрядчика",
            " ищу подрядчика ",
            "ищу" + ZWSP + " подрядчика",
        ],
    ],
)
def test_variant_equivalence_collapses_to_one_triple(variants):
    specs = [validate_keyword(v) for v in variants]
    assert len({triple(spec) for spec in specs}) == 1
    # pattern_raw legitimately differs: each variant keeps its own stripped input.
    assert [spec.pattern_raw for spec in specs] == [v.strip() for v in variants]


def test_equivalence_variant_triples_match_the_plain_form():
    plain = triple(validate_keyword("ремонт*"))
    for variant in ("РЕМОНТ*", "ре" + ZWSP + "монт*", "ремонт" + FULLWIDTH_STAR):
        assert triple(validate_keyword(variant)) == plain
    assert (
        validate_keyword("РЕМОНТ*").pattern_raw
        != validate_keyword("ремонт*").pattern_raw
    )


def test_too_short_stem_is_rejected_at_the_default_floor():
    assert DEFAULT_MIN_KW_LEN == 3
    for raw in ("да*", "да", "я*", "а"):
        with pytest.raises(GrammarError) as info:
            validate_keyword(raw)
        assert info.value.code == "too_short"
    assert validate_keyword("его*").pattern_normalized == "его"


def test_too_short_message_states_the_length_and_the_minimum():
    with pytest.raises(GrammarError) as info:
        validate_keyword("да*")
    assert "2" in str(info.value)
    assert "3" in str(info.value)


def test_too_short_floor_counts_the_stem_not_the_star():
    # "ем*" is 2 stem characters plus a star; the star must not count toward the floor.
    with pytest.raises(GrammarError) as info:
        validate_keyword("ем*")
    assert info.value.code == "too_short"


def test_too_short_phrase_floor_uses_the_whole_normalized_phrase():
    assert validate_keyword("я я").pattern_normalized == "я я"  # 3 characters
    with pytest.raises(GrammarError) as info:
        validate_keyword("я я", min_len=4)
    assert info.value.code == "too_short"
    assert validate_keyword("я я я", min_len=5).is_phrase


def test_too_short_honors_a_non_default_minimum_at_the_boundary():
    assert validate_keyword("ремонт", min_len=5).pattern_normalized == "ремонт"
    assert validate_keyword("ремонт", min_len=6).pattern_normalized == "ремонт"
    with pytest.raises(GrammarError) as info:
        validate_keyword("ремонт", min_len=7)
    assert info.value.code == "too_short"
    with pytest.raises(GrammarError) as info:
        validate_keyword("рем", min_len=5)
    assert info.value.code == "too_short"
    assert validate_keyword("да", min_len=2).pattern_normalized == "да"


@pytest.mark.parametrize("bad", [0, -1])
def test_non_positive_min_len_is_a_value_error(bad):
    with pytest.raises(ValueError):
        validate_keyword("ремонт", min_len=bad)
    with pytest.raises(ValueError):
        validate_stopword("ремонт", min_len=bad)


def test_every_reject_row_has_a_distinct_known_code_set():
    codes = {code for _, code in REJECT}
    assert codes == {
        "empty",
        "glob_question",
        "leading_wildcard",
        "embedded_wildcard",
        "phrase_wildcard",
        "no_word_characters",
        "too_short",
    }
