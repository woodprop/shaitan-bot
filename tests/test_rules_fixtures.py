"""Ruleset compile tracer test and the offline JSONL fixture harness."""

from __future__ import annotations

import asyncio
import socket
from dataclasses import FrozenInstanceError

import pytest
import rules_support

from shaitan.rules.compile import RulesetBuildError, build_ruleset
from shaitan.rules.engine import Engine
from shaitan.rules.models import ChatNiche, Keyword, Niche, PhraseRef, Ref
from shaitan.rules.norm import normalize

RECORDS = rules_support.load_records()


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    """The engine must never touch the network (RULE-01)."""

    def _refuse(*_args, **_kwargs):
        raise AssertionError("network access attempted in an offline rule test")

    monkeypatch.setattr(socket, "getaddrinfo", _refuse)
    monkeypatch.setattr(socket, "create_connection", _refuse)


def _engine_for(name: str) -> Engine:
    ruleset = rules_support.load_ruleset_file(name)

    async def loader():
        return ruleset

    return Engine(loader, ruleset, **rules_support.load_engine_options(name))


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


# --- offline JSONL harness ---------------------------------------------------------


def test_fixture_records_are_present_and_unique():
    ids = [record["id"] for record in RECORDS]
    assert len(ids) >= 4
    assert len(ids) == len(set(ids))


@pytest.mark.parametrize("record", RECORDS, ids=[r["id"] for r in RECORDS])
async def test_fixture_record(record):
    engine = _engine_for(record["ruleset_name"])
    text = rules_support.expand_input(record)

    evaluation = engine.evaluate(text, record["niche_ids"])
    assert rules_support.matches_as_dicts(evaluation) == record["expected_matches"]
    assert rules_support.vetoed_as_dict(evaluation) == record["expected_vetoed_by"]
    if "expected_skipped_regex_ids" in record:
        assert (
            list(evaluation.skipped_regex_ids) == record["expected_skipped_regex_ids"]
        )

    if "reload_to" in record:
        second = rules_support.load_ruleset_file(record["reload_to"])

        async def loader():
            return second

        reloaded = Engine(loader, engine.ruleset)
        assert await reloaded.reload() is True
        after = reloaded.evaluate(text, record["niche_ids"])
        assert (
            rules_support.matches_as_dicts(after)
            == record["expected_matches_after_reload"]
        )
        assert (
            rules_support.vetoed_as_dict(after)
            == record["expected_vetoed_by_after_reload"]
        )


# --- Engine behavior ---------------------------------------------------------------

WORD = "ремонт"


def test_no_hit_has_empty_matches_and_empty_veto():
    engine = _engine_for("baseline_v1")
    evaluation = engine.evaluate("hello world", [1, 2])
    assert evaluation.matches == []
    assert evaluation.vetoed == {}
    assert evaluation.skipped_regex_ids == ()
    assert engine.match("hello world", [1, 2]) == []


def test_unknown_niche_yields_no_matches_and_snippet_is_normalized():
    engine = _engine_for("baseline_v1")
    assert engine.match(WORD.upper(), [99]) == []
    (hit,) = engine.match(WORD.upper() + " ДОМА", [1])
    assert hit.snippet == WORD + " дома"


def test_niches_for_chat_reads_the_current_ruleset():
    engine = _engine_for("baseline_v1")
    assert engine.niches_for_chat(-1001) == (1, 2)
    assert engine.niches_for_chat(5) == ()


async def test_reload_swaps_ruleset_and_keeps_old_one_on_loader_error():
    old = rules_support.load_ruleset_file("baseline_v1")
    new = build_ruleset(niches=[Niche(1, "repair")], chat_niches=[], keywords=[])

    async def good():
        return new

    engine = Engine(good, old)
    assert engine.match(WORD, [1])
    assert await engine.reload() is True
    assert engine.ruleset is new
    assert engine.match(WORD, [1]) == []

    async def broken():
        raise RuntimeError("db down")

    failing = Engine(broken, old)
    with pytest.raises(RuntimeError):
        await failing.reload()
    assert failing.ruleset is old


async def test_reload_discards_stale_result_and_rejects_non_ruleset():
    old = rules_support.load_ruleset_file("baseline_v1")
    slow_result = build_ruleset(niches=[Niche(1, "slow")], chat_niches=[], keywords=[])
    fast_result = build_ruleset(niches=[Niche(1, "fast")], chat_niches=[], keywords=[])
    gate = asyncio.Event()
    calls = []

    async def loader():
        calls.append(len(calls))
        if calls[-1] == 0:
            await gate.wait()
            return slow_result
        return fast_result

    engine = Engine(loader, old)
    first = asyncio.ensure_future(engine.reload())
    await asyncio.sleep(0)
    assert await engine.reload() is True
    gate.set()
    assert await first is False
    assert engine.ruleset is fast_result

    async def wrong():
        return {}

    with pytest.raises(TypeError):
        await Engine(wrong, old).reload()
