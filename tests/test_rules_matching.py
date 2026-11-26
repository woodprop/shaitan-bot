"""Keyword, phrase, ordering, dedupe, snippet and multi-niche semantics (RULE-03/04/06).

Every rule row is built from raw admin strings through the production
``validate_keyword`` and ``validate_stopword`` so the save path feeds the matcher.
"""

from __future__ import annotations

import pytest

from shaitan.rules.compile import RulesetBuildError, build_ruleset
from shaitan.rules.engine import Engine, evaluate, match
from shaitan.rules.grammar import validate_keyword, validate_stopword
from shaitan.rules.models import (
    ChatNiche,
    Keyword,
    Niche,
    Ruleset,
    Stopword,
)
from shaitan.rules.norm import normalize

NICHES = [Niche(1, "repair"), Niche(2, "web")]


def kw(rule_id: int, niche_id: int, raw: str) -> Keyword:
    spec = validate_keyword(raw)
    return Keyword(
        rule_id, niche_id, spec.pattern_normalized, spec.is_prefix, spec.is_phrase
    )


def stop(rule_id: int, scope: str, niche_id: int | None, raw: str) -> Stopword:
    spec = validate_stopword(raw)
    return Stopword(
        rule_id,
        scope,  # type: ignore[arg-type]
        niche_id,
        spec.pattern_normalized,
        spec.is_prefix,
        spec.is_phrase,
    )


def ruleset(keywords, stopwords=(), chat_niches=(), niches=NICHES) -> Ruleset:
    return build_ruleset(
        niches=niches,
        chat_niches=chat_niches,
        keywords=keywords,
        stopwords=stopwords,
    )


def ids(matches):
    return [(m.niche_id, m.rule_type, m.rule_id) for m in matches]


# --- phrases (D-17, Pitfall 3) -------------------------------------------------------

PHRASE = "ищу подрядчика"


@pytest.fixture(scope="module")
def phrase_rules() -> Ruleset:
    return ruleset([kw(1, 1, PHRASE)])


@pytest.mark.parametrize(
    "text",
    [
        "Я ищу подрядчика на ремонт",
        "ИЩУ  ПОДРЯДЧИКА!",
        "ищу, подрядчика",
        "ищу под\u200bрядчика",
        "ищу подрядчика",
        "срочно: ищу подрядчика",
        "ищу подрядчика",
        "ищу\u200b подрядчика",
    ],
)
def test_phrase_positive(phrase_rules, text):
    (hit,) = match(phrase_rules, text, [1])
    assert hit.rule_type == "phrase"
    assert hit.pattern == PHRASE
    assert hit.rule_id == 1
    assert hit.niche_id == 1


@pytest.mark.parametrize(
    "text",
    [
        "нищу подрядчика сегодня",
        "ищу подрядчикам",
        "подрядчика ищу",
        "ищу срочно подрядчика",
        "ищущий подрядчика",
        "ищу",
    ],
)
def test_phrase_negative(phrase_rules, text):
    assert match(phrase_rules, text, [1]) == []


def test_phrase_matches_when_a_longer_token_run_follows():
    rules = ruleset([kw(1, 1, "ищу подрядчика")])
    assert match(rules, "ищу подрядчика подрядчика", [1])[0].rule_id == 1


def test_overlapping_phrase_starts_both_fire():
    rules = ruleset([kw(1, 1, "ищу подрядчика"), kw(2, 1, "ищу мастера")])
    assert ids(match(rules, "ищу мастера и ищу подрядчика", [1])) == [
        (1, "phrase", 1),
        (1, "phrase", 2),
    ]


def test_fullwidth_and_yo_variants_match():
    rules = ruleset([kw(1, 1, "repair"), kw(2, 1, "елка")])
    fullwidth = "".join(chr(ord(c) + 0xFEE0) for c in "REPAIR")
    assert ids(match(rules, fullwidth + " " + "Ёлка", [1])) == [
        (1, "keyword", 1),
        (1, "keyword", 2),
    ]


# --- exact versus prefix -----------------------------------------------------------


@pytest.fixture(scope="module")
def bot_rules() -> Ruleset:
    return ruleset([kw(7, 1, "бот"), kw(3, 1, "бот*")])


@pytest.mark.parametrize("text", ["бот", "Бот!", "мой бот работает"])
def test_exact_and_prefix_both_fire_on_the_bare_token(bot_rules, text):
    found = match(bot_rules, text, [1])
    assert [(m.rule_id, m.rule_type) for m in found] == [
        (3, "keyword"),
        (7, "keyword"),
    ]
    assert found[0].pattern == found[1].pattern == "бот"


def test_only_the_prefix_fires_on_a_longer_word(bot_rules):
    assert ids(match(bot_rules, "ботов", [1])) == [(1, "keyword", 3)]


def test_exact_alone_does_not_fire_on_a_longer_word():
    rules = ruleset([kw(7, 1, "бот")])
    assert match(rules, "ботов", [1]) == []
    assert match(rules, "робот", [1]) == []


def test_prefix_does_not_fire_inside_a_word():
    rules = ruleset([kw(3, 1, "бот*")])
    assert match(rules, "робот", [1]) == []


# --- dedupe and snippet ------------------------------------------------------------


def test_repeated_token_yields_one_match_per_rule():
    rules = ruleset([kw(1, 1, "ремонт*"), kw(2, 1, "ремонт")])
    found = match(rules, "ремонт ремонт ремонт", [1])
    assert ids(found) == [(1, "keyword", 1), (1, "keyword", 2)]


def test_snippet_is_centered_on_the_first_occurrence():
    filler = "аб " * 20
    text = filler + "ремонт и снова ремонт и еще слова после всех"
    (hit,) = match(ruleset([kw(1, 1, "ремонт")]), text, [1])
    norm = normalize(text)
    first = norm.index("ремонт")
    assert first == 60
    assert hit.snippet == norm[first - 40 : first - 40 + 80]
    assert len(hit.snippet) == 80
    assert hit.snippet.startswith(norm[20:25])


def test_snippet_of_a_short_text_is_the_whole_normalized_text():
    (hit,) = match(ruleset([kw(1, 1, "ремонт")]), "РЕМОНТ  Ёлки!", [1])
    assert hit.snippet == normalize("РЕМОНТ  Ёлки!")


def test_snippet_starts_at_zero_for_an_early_match_and_is_capped():
    text = "ремонт " + "я" * 200
    (hit,) = match(ruleset([kw(1, 1, "ремонт")]), text, [1])
    assert hit.snippet == normalize(text)[:80]


def test_snippet_uses_the_earliest_offset_across_prefix_and_phrase_hits():
    rules = ruleset([kw(1, 1, "ремонт*")])
    text = "x " * 30 + "ремонтом"
    (hit,) = match(rules, text, [1])
    assert "ремонтом" in hit.snippet
    assert hit.snippet == normalize(text)[20:100]


# --- order and identity (D-28 as amended by A4) ------------------------------------


def test_keyword_precedes_phrase_within_a_niche_for_any_rule_ids():
    rules = ruleset([kw(1, 1, "ищу подрядчика"), kw(9, 1, "ремонт")])
    assert ids(match(rules, "ищу подрядчика ремонт", [1])) == [
        (1, "keyword", 9),
        (1, "phrase", 1),
    ]


def test_matches_are_ordered_by_niche_id_across_niches():
    rules = ruleset([kw(5, 2, "ремонт"), kw(6, 1, "ремонт")])
    assert ids(match(rules, "ремонт", [2, 1])) == [
        (1, "keyword", 6),
        (2, "keyword", 5),
    ]


def test_same_rule_id_with_different_types_are_both_returned():
    rules = ruleset([kw(5, 1, "ремонт"), kw(5, 1, "ищу подрядчика")])
    assert ids(match(rules, "ремонт ищу подрядчика", [1])) == [
        (1, "keyword", 5),
        (1, "phrase", 5),
    ]


def test_result_is_independent_of_rule_input_order():
    rows = [kw(3, 1, "ремонт"), kw(1, 1, "ремонт*"), kw(2, 1, "ремонт")]
    forward = ids(match(ruleset(rows), "ремонт", [1]))
    backward = ids(match(ruleset(list(reversed(rows))), "ремонт", [1]))
    assert (
        forward == backward == [(1, "keyword", 1), (1, "keyword", 2), (1, "keyword", 3)]
    )


# --- multi-niche (RULE-06) ---------------------------------------------------------


@pytest.fixture(scope="module")
def multi() -> Ruleset:
    return ruleset(
        [kw(1, 1, "ремонт*"), kw(2, 2, "ремонт*")],
        chat_niches=[ChatNiche(-1001, 2), ChatNiche(-1001, 1), ChatNiche(-1001, 1)],
    )


def test_message_is_tagged_per_niche(multi):
    assert ids(match(multi, "ремонт", [1, 2])) == [
        (1, "keyword", 1),
        (2, "keyword", 2),
    ]
    assert ids(match(multi, "ремонт", [2])) == [(2, "keyword", 2)]


def test_unknown_duplicate_and_generator_niche_ids_are_accepted(multi):
    assert ids(match(multi, "ремонт", [99, 1])) == [(1, "keyword", 1)]
    assert ids(match(multi, "ремонт", [1, 1, 1])) == [(1, "keyword", 1)]
    assert ids(match(multi, "ремонт", (n for n in (2, 1)))) == [
        (1, "keyword", 1),
        (2, "keyword", 2),
    ]


def test_empty_niche_list_and_empty_text_yield_nothing(multi):
    assert match(multi, "ремонт", []) == []
    assert match(multi, "", [1, 2]) == []
    assert match(multi, "   \n\t ", [1, 2]) == []
    assert evaluate(multi, "", [1, 2]).vetoed == {}


def test_engine_resolves_chat_niches_and_feeds_evaluate(multi):
    async def loader():
        return multi

    engine = Engine(loader, multi)
    assert engine.niches_for_chat(-1001) == (1, 2)
    assert engine.niches_for_chat(-5) == ()
    found = engine.evaluate("ремонт", engine.niches_for_chat(-1001)).matches
    assert ids(found) == [(1, "keyword", 1), (2, "keyword", 2)]
    assert engine.evaluate("ремонт", engine.niches_for_chat(-5)).matches == []


def test_veto_and_matches_coexist_across_niches():
    rules = ruleset(
        [kw(1, 1, "ремонт*"), kw(2, 2, "ремонт*")],
        stopwords=[stop(8, "niche", 1, "реклама")],
    )
    result = evaluate(rules, "реклама ремонт", [1, 2])
    assert ids(result.matches) == [(2, "keyword", 2)]
    assert set(result.vetoed) == {1}


# --- build errors ------------------------------------------------------------------


@pytest.mark.parametrize(
    "kwargs",
    [
        {"keywords": [Keyword(1, 1, "ремонт", False, True)]},
        {"keywords": [Keyword(1, 1, "два слова", False, False)]},
        {"keywords": [Keyword(1, 9, "ремонт", False, False)]},
        {"stopwords": [Stopword(1, "global", 1, "ремонт", False, False)]},
        {"stopwords": [Stopword(1, "niche", None, "ремонт", False, False)]},
        {"stopwords": [Stopword(1, "niche", 9, "ремонт", False, False)]},
        {"stopwords": [Stopword(1, "other", None, "ремонт", False, False)]},  # type: ignore[arg-type]
        {"stopwords": [Stopword(1, "global", None, "ремонт", False, True)]},
        {"stopwords": [Stopword(1, "global", None, "два слова", False, False)]},
    ],
    ids=[
        "one-token-phrase",
        "two-token-non-phrase",
        "keyword-unknown-niche",
        "global-with-niche-id",
        "niche-without-niche-id",
        "niche-stop-unknown-niche",
        "invalid-scope",
        "stop-one-token-phrase",
        "stop-two-token-non-phrase",
    ],
)
def test_corrupt_rows_raise_ruleset_build_error(kwargs):
    base = {"niches": NICHES, "chat_niches": [], "keywords": []}
    with pytest.raises(RulesetBuildError):
        build_ruleset(**{**base, **kwargs})


def test_duplicate_niche_id_raises():
    with pytest.raises(RulesetBuildError):
        build_ruleset(
            niches=[Niche(1, "a"), Niche(1, "b")], chat_niches=[], keywords=[]
        )
