"""Per-niche stop-word veto semantics (RULE-04, D-19 as amended by A6)."""

from __future__ import annotations

import pytest
import rules_support

from shaitan.rules import engine as engine_module
from shaitan.rules.compile import build_ruleset
from shaitan.rules.engine import evaluate
from shaitan.rules.models import Evaluation, Keyword, Niche, Stopword, VetoedBy


@pytest.fixture(scope="module")
def ruleset():
    return rules_support.load_ruleset_file("stopwords_v1")


def test_niche_veto_structure(ruleset):
    result = evaluate(ruleset, "Реклама: ремонт квартир", [1])
    assert isinstance(result, Evaluation)
    assert isinstance(result.matches, list)
    assert result.matches == []
    assert isinstance(result.vetoed, dict)
    assert result.vetoed == {1: VetoedBy(stopword_id=7, scope="niche")}
    assert isinstance(result.vetoed[1], VetoedBy)


def test_niche_stopword_does_not_leak_into_another_niche(ruleset):
    result = evaluate(ruleset, "Реклама: ремонт квартир", [1, 2])
    assert [(m.niche_id, m.rule_id) for m in result.matches] == [(2, 52)]
    assert set(result.vetoed) == {1}


def test_global_stopword_is_reported_for_each_vetoed_niche(ruleset):
    result = evaluate(ruleset, "ремонт бесплатно", [1, 2])
    assert result.matches == []
    assert result.vetoed == {
        1: VetoedBy(8, "global"),
        2: VetoedBy(8, "global"),
    }


def test_global_stopword_scanned_at_most_once_per_call(ruleset, monkeypatch):
    calls = []
    original = engine_module._scan

    def counting(index, spans):
        calls.append(index)
        return original(index, spans)

    monkeypatch.setattr(engine_module, "_scan", counting)
    evaluate(ruleset, "ремонт бесплатно", [1, 2])
    assert sum(1 for index in calls if index is ruleset.global_stop) == 1


def test_no_hit_leaves_vetoed_empty(ruleset):
    result = evaluate(ruleset, "ремонт квартир", [1, 2])
    assert result.vetoed == {}
    assert {m.niche_id for m in result.matches} == {1, 2}


def test_stopword_without_keyword_hit_records_nothing(ruleset):
    result = evaluate(ruleset, "бесплатно реклама", [1, 2])
    assert result.matches == []
    assert result.vetoed == {}


def test_niche_scope_outranks_global(ruleset):
    result = evaluate(ruleset, "реклама ремонт бесплатно", [1])
    assert result.vetoed == {1: VetoedBy(7, "niche")}


def test_lowest_stopword_id_wins_within_a_scope():
    ruleset = build_ruleset(
        niches=[Niche(1, "a")],
        chat_niches=[],
        keywords=[Keyword(1, 1, "ремонт", False, False)],
        stopwords=[
            Stopword(30, "niche", 1, "спам", False, False),
            Stopword(12, "niche", 1, "реклама", False, False),
            Stopword(20, "global", None, "ремонт", False, False),
            Stopword(5, "global", None, "бесплатно", False, False),
        ],
    )
    result = evaluate(ruleset, "ремонт спам реклама", [1])
    assert result.vetoed == {1: VetoedBy(12, "niche")}

    only_global = evaluate(ruleset, "ремонт бесплатно", [1])
    assert only_global.vetoed == {1: VetoedBy(5, "global")}


def test_exact_stopword_does_not_fire_on_longer_word(ruleset):
    result = evaluate(ruleset, "рекламный ремонт", [1])
    assert result.vetoed == {}
    assert [m.rule_id for m in result.matches] == [42]


def test_phrase_stopword_vetoes_phrase_keyword(ruleset):
    result = evaluate(ruleset, "ищу подрядчика, не надо", [1])
    assert result.matches == []
    assert result.vetoed == {1: VetoedBy(10, "global")}


def test_ruleset_without_stopwords_still_builds():
    ruleset = build_ruleset(
        niches=[Niche(1, "a")],
        chat_niches=[],
        keywords=[Keyword(1, 1, "ремонт", False, False)],
    )
    assert ruleset.niche_stop == {}
    assert ruleset.global_stop.exact == {}
    assert evaluate(ruleset, "ремонт", [1]).vetoed == {}
