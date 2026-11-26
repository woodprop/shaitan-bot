"""Regex rule semantics for ``build_ruleset`` and ``evaluate`` (RULE-05, RULE-06).

Rows are built directly so every behavior line of the plan is pinned without the
fixture harness. Line-break, full-width and zero-width inputs are spelled as escapes.
"""

from __future__ import annotations

import time

import pytest

from shaitan.rules.compile import RulesetBuildError, build_ruleset
from shaitan.rules.engine import DEFAULT_MAX_TEXT_LEN, Engine, evaluate
from shaitan.rules.models import Evaluation, Keyword, Niche, RegexRule, Stopword
from shaitan.rules.norm import normalize
from shaitan.rules.regex_lint import lint_regex

YO = chr(0x0451)
IE = chr(0x0435)
ZWSP = chr(0x200B)
FULLWIDTH_DIGITS = "".join(chr(0xFF10 + int(d)) for d in "5551234")  # 5551234
NEWLINE = chr(10)


def ruleset(regexes, *, keywords=(), stopwords=(), niches=(1,), **options):
    return build_ruleset(
        niches=[Niche(n, f"niche{n}") for n in niches],
        chat_niches=[],
        keywords=list(keywords),
        stopwords=list(stopwords),
        regexes=[RegexRule(*row) for row in regexes],
        **options,
    )


def hits(rules, text, niche_ids=(1,), **options):
    evaluation = evaluate(rules, text, niche_ids, **options)
    return [(m.niche_id, m.rule_type, m.rule_id) for m in evaluation.matches]


def kw(rule_id, niche_id, word, *, prefix=False):
    return Keyword(rule_id, niche_id, normalize(word), prefix, False)


def stop(rule_id, word, *, niche_id=None):
    scope = "global" if niche_id is None else "niche"
    return Stopword(rule_id, scope, niche_id, normalize(word), False, False)


# --- flags -------------------------------------------------------------------------


def test_case_insensitive_unicode_flags():
    rules = ruleset([(1, 1, "РЕМОНТ")])
    assert hits(rules, "ремонт") == [(1, "regex", 1)]
    assert hits(rules, "РЕМОНТ") == [(1, "regex", 1)]


def test_dot_does_not_cross_a_line_break():
    rules = ruleset([(1, 1, "ремонт.*квартир")])
    assert hits(rules, "ремонт" + NEWLINE + "квартир") == []
    assert hits(rules, "ремонт новой квартир") == [(1, "regex", 1)]


def test_caret_anchors_only_the_text_start():
    rules = ruleset([(1, 1, "^ремонт")])
    assert hits(rules, "ремонт квартир") == [(1, "regex", 1)]
    assert hits(rules, "нужен ремонт") == []
    assert hits(rules, "нужен" + NEWLINE + "ремонт") == []


# --- normalized input and raw storage ------------------------------------------------


def test_regex_sees_normalized_text():
    rules = ruleset([(1, 1, r"\d{3}-\d{4}"), (2, 1, "[а-я" + YO + "]{2}")])
    assert hits(rules, "9 " + FULLWIDTH_DIGITS[:3] + "-" + FULLWIDTH_DIGITS[3:]) == [
        (1, "regex", 1)
    ]
    assert hits(rules, "ЁЖ") == [(1, "regex", 2)]


def test_zero_width_characters_in_the_message_do_not_defeat_a_literal():
    rules = ruleset([(1, 1, "ремонт")])
    assert hits(rules, "ре" + ZWSP + "монт") == [(1, "regex", 1)]


def test_match_pattern_is_the_raw_stored_text():
    rules = ruleset([(1, 1, YO + "ж")])
    (match,) = evaluate(rules, "Видел ЕЖ в лесу", [1]).matches
    assert match.pattern == YO + "ж"
    assert match.rule_type == "regex"
    assert rules.regexes[1][0].pattern == YO + "ж"


def test_yo_class_spelling_is_supported():
    rules = ruleset([(1, 1, "[а-я" + YO + "]+x")])
    assert hits(rules, "ёx") == [(1, "regex", 1)]
    assert hits(rules, "еx") == [(1, "regex", 1)]


def test_lone_yo_rule_fires_on_the_plain_ie_letter():
    rules = ruleset([(1, 1, YO + "ж"), (2, 1, YO.upper() + "ж")])
    assert hits(rules, "еж") == [(1, "regex", 1), (1, "regex", 2)]
    lone = ruleset([(1, 1, YO)])
    assert hits(lone, IE) == [(1, "regex", 1)]


def test_snippet_comes_from_the_regex_offset():
    rules = ruleset([(1, 1, "ремонт")])
    text = "я" * 50 + " ремонт"
    (match,) = evaluate(rules, text, [1]).matches
    norm = normalize(text)
    assert match.snippet == norm[norm.index("ремонт") - 40 :][:80]


# --- input cap scope -----------------------------------------------------------------


def test_cap_hides_a_regex_target_beginning_at_the_cap():
    rules = ruleset([(1, 1, "хвост")])
    assert hits(rules, "я" * 30 + "хвост", max_text_len=30) == []
    assert hits(rules, "я" * 29 + "хвост", max_text_len=30) == []


def test_cap_keeps_a_regex_target_ending_exactly_at_the_cap():
    rules = ruleset([(1, 1, "хвост")])
    assert hits(rules, "я" * 25 + "хвост", max_text_len=30) == [(1, "regex", 1)]


def test_cap_does_not_hide_a_keyword_behind_the_cap():
    rules = ruleset([], keywords=[kw(5, 1, "ремонт")])
    assert hits(rules, "я" * 40 + " ремонт", max_text_len=30) == [(1, "keyword", 5)]


def test_cap_does_not_hide_a_stopword_behind_the_cap():
    rules = ruleset(
        [(1, 1, "ремонт")],
        keywords=[kw(5, 1, "ремонт")],
        stopwords=[stop(8, "бесплатно")],
    )
    evaluation = evaluate(
        rules, "ремонт " + "я" * 40 + " бесплатно", [1], max_text_len=30
    )
    assert evaluation.matches == []
    assert evaluation.vetoed[1].stopword_id == 8


def test_default_cap_constant_and_validation():
    rules = ruleset([(1, 1, "хвост")])
    assert DEFAULT_MAX_TEXT_LEN == 4096
    assert hits(rules, "я" * 4096 + "хвост") == []
    assert hits(rules, "я" * 4091 + "хвост") == [(1, "regex", 1)]
    with pytest.raises(ValueError):
        Engine(None, rules, max_text_len=0)
    with pytest.raises(ValueError):
        evaluate(rules, "x", [1], max_text_len=0)


def test_engine_passes_its_cap_through():
    rules = ruleset([(1, 1, "хвост")])
    narrow = Engine(None, rules, max_text_len=30)
    assert narrow.match("я" * 40 + "хвост", [1]) == []
    wide = Engine(None, rules, max_text_len=100)
    assert [m.rule_id for m in wide.match("я" * 40 + "хвост", [1])] == [1]


# --- skipping ------------------------------------------------------------------------


def test_lint_failure_is_skipped_and_other_rules_keep_working():
    rules = ruleset([(9, 1, "(.*)+"), (3, 1, "ремонт")])
    assert rules.skipped_regex_ids == (9,)
    evaluation = evaluate(rules, "нужен ремонт", [1])
    assert [m.rule_id for m in evaluation.matches] == [3]
    assert evaluation.skipped_regex_ids == (9,)


def test_zero_width_character_in_the_source_is_skipped():
    source = "ре" + ZWSP + "монт"
    assert [i.code for i in lint_regex(source)] == ["non_normalized_literal"]
    rules = ruleset([(4, 1, source), (5, 1, "ремонт")])
    assert rules.skipped_regex_ids == (4,)
    assert hits(rules, "ремонт") == [(1, "regex", 5)]


def test_pattern_longer_than_the_build_limit_is_skipped():
    rules = ruleset([(1, 1, "ремонт.*квартир"), (2, 1, "бот")], max_regex_len=10)
    assert rules.skipped_regex_ids == (1,)
    assert hits(rules, "ремонт квартир бот") == [(1, "regex", 2)]


def test_compile_failure_is_skipped():
    rules = ruleset([(6, 1, "(?<!a+)b"), (7, 1, "бот")])
    assert rules.skipped_regex_ids == (6,)
    assert hits(rules, "бот") == [(1, "regex", 7)]


def test_skipped_ids_are_sorted_and_deduplicated():
    rules = ruleset([(9, 1, "(.*)+"), (4, 1, "(.+)*"), (9, 1, "(.*)+")])
    assert rules.skipped_regex_ids == (4, 9)
    assert isinstance(rules.skipped_regex_ids, tuple)
    evaluation = evaluate(rules, "anything", [1])
    assert evaluation.skipped_regex_ids == (4, 9)
    assert all(isinstance(i, int) for i in evaluation.skipped_regex_ids)


def test_unknown_niche_on_a_regex_row_fails_the_build():
    with pytest.raises(RulesetBuildError):
        ruleset([(1, 99, "ремонт")])


# --- veto ----------------------------------------------------------------------------


def test_niche_stopword_vetoes_a_regex_match():
    rules = ruleset([(1, 1, "ремонт")], stopwords=[stop(7, "реклама", niche_id=1)])
    evaluation = evaluate(rules, "реклама ремонт", [1])
    assert evaluation.matches == []
    assert (evaluation.vetoed[1].stopword_id, evaluation.vetoed[1].scope) == (
        7,
        "niche",
    )


def test_global_stopword_vetoes_a_regex_match():
    rules = ruleset([(1, 1, "ремонт")], stopwords=[stop(8, "бесплатно")])
    evaluation = evaluate(rules, "ремонт бесплатно", [1])
    assert evaluation.matches == []
    assert (evaluation.vetoed[1].stopword_id, evaluation.vetoed[1].scope) == (
        8,
        "global",
    )


def test_vetoed_niche_does_not_leak_into_matches():
    rules = ruleset(
        [(1, 1, "ремонт"), (2, 2, "ремонт")],
        niches=(1, 2),
        stopwords=[stop(7, "реклама", niche_id=1)],
    )
    evaluation = evaluate(rules, "реклама ремонт", [1, 2])
    assert [(m.niche_id, m.rule_id) for m in evaluation.matches] == [(2, 2)]
    assert list(evaluation.vetoed) == [1]


def test_stopword_without_a_regex_hit_records_no_veto():
    rules = ruleset([(1, 1, "ремонт")], stopwords=[stop(8, "бесплатно")])
    evaluation = evaluate(rules, "бесплатно", [1])
    assert evaluation.matches == []
    assert evaluation.vetoed == {}


# --- ordering and determinism --------------------------------------------------------


def test_keyword_precedes_regex_and_regexes_order_by_rule_id():
    rules = ruleset(
        [(7, 1, "ремонт"), (3, 1, "квартир")],
        keywords=[kw(50, 1, "ремонт", prefix=True)],
    )
    assert hits(rules, "ремонт квартир") == [
        (1, "keyword", 50),
        (1, "regex", 3),
        (1, "regex", 7),
    ]


def test_keyword_and_regex_with_the_same_numeric_id_are_both_returned():
    rules = ruleset([(5, 1, "ремонт")], keywords=[kw(5, 1, "ремонт")])
    assert hits(rules, "ремонт") == [(1, "keyword", 5), (1, "regex", 5)]


def test_evaluation_is_deterministic_across_calls_and_engines():
    rows = [(2, 1, "ремонт.*квартир"), (1, 1, YO + "ж"), (9, 1, "(.*)+")]
    first = Engine(None, ruleset(rows))
    second = Engine(None, ruleset(rows))
    text = "ремонт квартир, ежи"
    result = first.evaluate(text, [1])
    assert isinstance(result, Evaluation)
    assert first.evaluate(text, [1]) == result
    assert second.evaluate(text, [1]) == result


# --- hostile-input regression guard (ROADMAP criterion 4) ----------------------------

ACCEPTED_SHAPES = [
    r"\w+\d",
    "ремонт.*квартир",
    r"\w{1,30}x",
    "a+b",
    r"\w+\s?\d",
    "x{1,5}y",
    "a{0,100}a{0,100}x",
    r"(?:\d{3}-){3}",
]
REJECTED_SHAPES = [
    "a+.{0,100}x",
    "(?:a{1,10}){1,10}x",
    "(?:a{0,100}){0,100}b",
    "a{0,30}a{0,30}a{0,30}x",
    "a*",
    "(a+)+",
    "(foo|bar)+",
]
HOSTILE_TEXTS = {
    "cyrillic_4096": "я" * 4096,
    "latin_4096": "a" * 4096,
    "near_miss_4096": "a" * 4095 + "!",
    "spaces_4096": " " * 4096,
    "repeated_word_4096": ("ремонт " * 800)[:4096],
    "latin_20000": "a" * 20000,
    "repeated_word_20000": ("ремонт " * 3000)[:20000],
}
TIME_BOUND_SECONDS = 3.0


def test_accepted_shapes_really_are_accepted():
    for shape in ACCEPTED_SHAPES:
        assert lint_regex(shape) == [], shape


@pytest.mark.parametrize("label", sorted(HOSTILE_TEXTS))
def test_accepted_shapes_finish_within_the_guard(label):
    for shape in ACCEPTED_SHAPES:
        assert lint_regex(shape) == [], "guard must only time accepted shapes"
    rules = ruleset([(i, 1, shape) for i, shape in enumerate(ACCEPTED_SHAPES, 1)])
    assert rules.skipped_regex_ids == ()
    engine = Engine(None, rules)
    text = HOSTILE_TEXTS[label]

    start = time.perf_counter()
    engine.evaluate(text, [1])
    elapsed = time.perf_counter() - start
    assert elapsed < TIME_BOUND_SECONDS, (
        f"accepted shapes on text {label} took {elapsed:.2f} seconds"
    )


@pytest.mark.parametrize("shape", ACCEPTED_SHAPES)
def test_each_accepted_shape_is_bounded_on_the_hostile_texts(shape):
    rules = ruleset([(1, 1, shape)])
    assert rules.skipped_regex_ids == ()
    for label, text in HOSTILE_TEXTS.items():
        start = time.perf_counter()
        evaluate(rules, text, [1])
        elapsed = time.perf_counter() - start
        assert elapsed < TIME_BOUND_SECONDS, (
            f"shape {shape!r} on text {label} took {elapsed:.2f} seconds"
        )


@pytest.mark.parametrize("shape", REJECTED_SHAPES)
def test_rejected_shapes_never_reach_the_matcher(shape):
    rules = ruleset([(11, 1, shape), (12, 1, "ремонт")])
    assert rules.skipped_regex_ids == (11,)
    assert [rule.rule_id for rule in rules.regexes[1]] == [12]
    start = time.perf_counter()
    evaluate(rules, HOSTILE_TEXTS["latin_20000"], [1])
    assert time.perf_counter() - start < TIME_BOUND_SECONDS
