"""Ruleset compile tracer test and the offline JSONL fixture harness."""

from __future__ import annotations

import asyncio
import socket
from dataclasses import FrozenInstanceError

import pytest
import rules_support

from shaitan.rules.compile import RulesetBuildError, build_ruleset
from shaitan.rules.engine import Engine
from shaitan.rules.grammar import (
    DEFAULT_MIN_KW_LEN,
    GrammarError,
    validate_keyword,
    validate_stopword,
)
from shaitan.rules.models import ChatNiche, Keyword, Niche, PhraseRef, Ref
from shaitan.rules.norm import normalize
from shaitan.rules.regex_lint import DEFAULT_MAX_REGEX_LEN, lint_regex

ALL_RECORDS = rules_support.load_records()
RECORDS = rules_support.match_records()
SAVE_CHECKS = rules_support.save_check_records()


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
    ids = [record["id"] for record in ALL_RECORDS]
    assert len(ids) >= 4
    duplicates = sorted({i for i in ids if ids.count(i) > 1})
    assert not duplicates, f"duplicate fixture record ids: {duplicates}"


def _failure_tag(record: dict) -> str:
    """Prefix for assertion messages so a failing record names its category.

    A failing ``morphology_known_gaps`` record means the documented prefix-wildcard
    limit moved (a deliberate engine change or a regression), which is not an ordinary
    matching bug; the tag says so.
    """
    tag = f"[{record.get('category', 'uncategorized')}] {record['id']}"
    if record.get("category") == "morphology_known_gaps":
        tag += (
            ": KNOWN MORPHOLOGY GAP CHANGED, re-read RESEARCH Morphology before editing"
        )
    return tag


@pytest.mark.parametrize("record", RECORDS, ids=[r["id"] for r in RECORDS])
async def test_fixture_record(record):
    engine = _engine_for(record["ruleset_name"])
    text = rules_support.expand_input(record)

    tag = _failure_tag(record)

    evaluation = engine.evaluate(text, record["niche_ids"])
    assert rules_support.matches_as_dicts(evaluation) == record["expected_matches"], tag
    assert rules_support.vetoed_as_dict(evaluation) == record["expected_vetoed_by"], tag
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


# --- Harness drift guards (T-02-21, T-02-24) ---------------------------------------


def test_every_record_is_routed_to_exactly_one_test():
    """A record the harness stops collecting would pass as silently as a no-match."""
    kinds = {record.get("record_type", "match") for record in ALL_RECORDS}
    assert kinds <= {"match", "save_check"}, f"unknown record_type values: {kinds}"
    assert len(RECORDS) + len(SAVE_CHECKS) == len(ALL_RECORDS)
    routed = [r["id"] for r in RECORDS] + [r["id"] for r in SAVE_CHECKS]
    assert sorted(routed) == sorted(r["id"] for r in ALL_RECORDS)


def test_real_directory_records_are_excluded_on_request():
    without_real = rules_support.load_records(include_real=False)
    assert len(without_real) <= len(ALL_RECORDS)
    if not (rules_support.FIXTURE_DIR / "real").exists():
        assert without_real == ALL_RECORDS


@pytest.mark.parametrize("name", rules_support.ruleset_names())
def test_ruleset_rows_match_production_grammar_and_lint(name):
    data = rules_support.load_ruleset_json(name)
    max_regex_len = data.get("engine", {}).get("max_regex_len", DEFAULT_MAX_REGEX_LEN)

    for section, validate in (
        ("keywords", validate_keyword),
        ("stopwords", validate_stopword),
    ):
        for row in data.get(section, []):
            where = f"{name}.json {section} id={row['id']}"
            spec = validate(row["pattern_raw"])
            assert row["pattern_normalized"] == spec.pattern_normalized, where
            assert row["is_prefix"] in (0, 1, True, False), where
            assert bool(row["is_prefix"]) == spec.is_prefix, where
            assert bool(row["is_phrase"]) == spec.is_phrase, where
            if section == "stopwords":
                assert (row["scope"] == "global") == (row["niche_id"] is None), where

    for row in data.get("regexes", []):
        where = f"{name}.json regexes id={row['id']}"
        issues = lint_regex(row["pattern"], max_len=max_regex_len)
        if row.get("expect_lint_failure"):
            assert issues, f"{where} is flagged expect_lint_failure but lints clean"
        else:
            assert not issues, f"{where} fails the lint: {[i.code for i in issues]}"


def _rule_index(ruleset_name: str) -> dict[str, dict]:
    data = rules_support.load_ruleset_json(ruleset_name)
    return {
        "keyword": {row["id"]: row for row in data.get("keywords", [])},
        "regex": {row["id"]: row for row in data.get("regexes", [])},
        "stopword": {row["id"]: row for row in data.get("stopwords", [])},
    }


def _check_expectation(
    record_id: str, ruleset_name: str, matches: list[dict], vetoes: dict | None
) -> None:
    index = _rule_index(ruleset_name)
    for match in matches:
        where = f"{record_id}: {match} in {ruleset_name}"
        rule_type = match["rule_type"]
        assert rule_type in {"keyword", "phrase", "regex"}, where
        table = index["regex" if rule_type == "regex" else "keyword"]
        assert match["rule_id"] in table, f"{where}: unknown rule_id"
        row = table[match["rule_id"]]
        assert row["niche_id"] == match["niche_id"], f"{where}: niche mismatch"
        if rule_type == "regex":
            assert row["pattern"] == match["pattern"], where
        else:
            assert row["pattern_normalized"] == match["pattern"], where
            assert bool(row["is_phrase"]) == (rule_type == "phrase"), where
    for niche_id, veto in (vetoes or {}).items():
        where = f"{record_id}: veto {niche_id} in {ruleset_name}"
        assert veto["stopword_id"] in index["stopword"], f"{where}: unknown stopword_id"
        stopword = index["stopword"][veto["stopword_id"]]
        assert stopword["scope"] == veto["scope"], where
        if veto["scope"] == "niche":
            assert str(stopword["niche_id"]) == niche_id, where


def test_expected_rule_ids_resolve_in_the_named_ruleset():
    known = set(rules_support.ruleset_names())
    for record in RECORDS:
        assert record["ruleset_name"] in known, record["id"]
        _check_expectation(
            record["id"],
            record["ruleset_name"],
            record["expected_matches"],
            record["expected_vetoed_by"],
        )
        if "reload_to" in record:
            assert record["reload_to"] in known, record["id"]
            _check_expectation(
                record["id"],
                record["reload_to"],
                record["expected_matches_after_reload"],
                record["expected_vetoed_by_after_reload"],
            )


def test_match_records_carry_their_mandatory_fields():
    mandatory = {
        "id",
        "niche_ids",
        "ruleset_name",
        "expected_matches",
        "expected_vetoed_by",
    }
    for record in RECORDS:
        missing = mandatory - record.keys()
        assert not missing, f"{record.get('id')}: missing {sorted(missing)}"
        assert ("input_text" in record) != ("input_repeat" in record), record["id"]
        if "reload_to" in record:
            assert "expected_matches_after_reload" in record, record["id"]
            assert "expected_vetoed_by_after_reload" in record, record["id"]


@pytest.mark.parametrize("record", SAVE_CHECKS, ids=[r["id"] for r in SAVE_CHECKS])
def test_save_check_record(record):
    assert record["kind"] in {"keyword", "stopword"}
    validate = validate_keyword if record["kind"] == "keyword" else validate_stopword
    min_len = record.get("min_len", DEFAULT_MIN_KW_LEN)

    if record["expected_code"] is not None:
        with pytest.raises(GrammarError) as raised:
            validate(record["pattern_raw"], min_len=min_len)
        assert raised.value.code == record["expected_code"]
        return

    spec = validate(record["pattern_raw"], min_len=min_len)
    expected = record["expected_spec"]
    assert spec.pattern_normalized == expected["pattern_normalized"]
    assert spec.is_prefix is expected["is_prefix"]
    assert spec.is_phrase is expected["is_phrase"]


# --- Category coverage (T-02-24) ---------------------------------------------------

# Floors on the whole synthetic corpus (CONTEXT D-30 and Claude's Discretion list).
REQUIRED_CATEGORIES = {
    "yo_ye": 3,
    "fullwidth": 2,
    "zero_width": 3,
    "mixed_case": 2,
    "prefix_positive": 4,
    "exact_token": 2,
    "phrase_positive": 3,
    "phrase_negative": 3,
    "niche_veto": 3,
    "global_veto": 2,
    "regex_positive": 3,
    "multi_niche": 2,
    "post_reload": 2,
    "morphology_known_gaps": 3,
    "hostile_input": 2,
    "no_match": 2,
    "trailing_wildcard_rejected_under_min_length": 3,
}
MIN_TOTAL_RECORDS = 60


def test_every_required_category_meets_its_minimum():
    corpus = rules_support.load_records(include_real=False)
    counts: dict[str, int] = {}
    for record in corpus:
        category = record.get("category")
        counts[category] = counts.get(category, 0) + 1

    short = {
        category: f"{counts.get(category, 0)} < {minimum}"
        for category, minimum in REQUIRED_CATEGORIES.items()
        if counts.get(category, 0) < minimum
    }
    assert not short, f"fixture categories below their minimum: {short}"
    assert len(corpus) >= MIN_TOTAL_RECORDS, f"only {len(corpus)} synthetic records"


def test_every_record_carries_a_category_and_a_note():
    for record in rules_support.load_records(include_real=False):
        assert record.get("category"), f"{record['id']}: no category"
        assert record.get("note"), f"{record['id']}: no note"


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
