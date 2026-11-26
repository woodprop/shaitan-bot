"""Save-time grammar for keywords and stop-words (RULE-03, RULE-04, D-17, D-18, D-19)."""

from __future__ import annotations

from shaitan.rules.compile import build_ruleset
from shaitan.rules.engine import Engine
from shaitan.rules.grammar import validate_keyword
from shaitan.rules.models import ChatNiche, Keyword, Niche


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
