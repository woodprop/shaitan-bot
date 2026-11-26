"""Ruleset compile tracer test; the JSONL harness is added in the next commit."""

from __future__ import annotations

from dataclasses import FrozenInstanceError

import pytest

from shaitan.rules.compile import RulesetBuildError, build_ruleset
from shaitan.rules.models import ChatNiche, Keyword, Niche, PhraseRef, Ref
from shaitan.rules.norm import normalize


def _keyword(rule_id, niche_id, raw, *, is_prefix=False, is_phrase=False):
    return Keyword(rule_id, niche_id, normalize(raw), is_prefix, is_phrase)


def test_normalized_rows_compile_into_ruleset():
    ruleset = build_ruleset(
        niches=[Niche(1, "repair"), Niche(2, "web")],
        chat_niches=[ChatNiche(-1001, 2), ChatNiche(-1001, 1), ChatNiche(-1001, 1)],
        keywords=[
            _keyword(42, 1, "РЕМОНТ", is_prefix=True),
            _keyword(43, 1, "Бот"),
            _keyword(
                44,
                1,
                "Ищу Подрядчика",
                is_phrase=True,
            ),
        ],
    )

    index = ruleset.keywords[1]
    stem = "ремонт"
    assert [length for length, _ in index.prefix] == [6]
    assert index.prefix[0][1][stem] == (Ref(42, stem),)
    assert index.exact["бот"] == (Ref(43, "бот"),)
    phrase = "ищу подрядчика"
    assert index.phrases["ищу"] == (
        PhraseRef(
            44,
            phrase,
            ("ищу", "подрядчика"),
        ),
    )
    assert ruleset.keywords[2].exact == {}
    assert ruleset.chat_niches[-1001] == (1, 2)
    assert dict(ruleset.niche_names) == {1: "repair", 2: "web"}

    with pytest.raises(FrozenInstanceError):
        ruleset.keywords = {}
    with pytest.raises(TypeError):
        ruleset.keywords[3] = index
    with pytest.raises(TypeError):
        index.exact["x"] = ()


def test_corrupt_rows_fail_the_build_loudly():
    niches = [Niche(1, "repair")]

    with pytest.raises(RulesetBuildError):
        build_ruleset(
            niches=niches,
            chat_niches=[],
            keywords=[Keyword(1, 1, "ремонт", False, True)],
        )
    with pytest.raises(RulesetBuildError):
        build_ruleset(
            niches=niches,
            chat_niches=[],
            keywords=[Keyword(1, 9, "ремонт", False, False)],
        )
    with pytest.raises(RulesetBuildError):
        build_ruleset(
            niches=[Niche(1, "a"), Niche(1, "b")], chat_niches=[], keywords=[]
        )
    with pytest.raises(RulesetBuildError):
        build_ruleset(
            niches=niches,
            chat_niches=[],
            keywords=[Keyword(1, 1, "two words", False, False)],
        )
