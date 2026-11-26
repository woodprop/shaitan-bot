"""Fixture loader and record-schema helpers shared by every rules test.

Layout: ``tests/fixtures/rule_engine/**/*.jsonl`` holds one JSON record per line and
``tests/fixtures/rule_engine/rulesets/<name>.json`` holds the rule definitions a
record names through ``ruleset_name``.

Record schema (D-29 as amended by A8)::

    id                  str, unique across all fixture files
    input_text          str, raw message text
    niche_ids           list[int], niches the caller asks about
    ruleset_name        str, file name (without .json) under rulesets/
    expected_matches    list of {niche_id, rule_id, rule_type, pattern}; rule_id is
                        mandatory and pattern is the normalized stem without "*"
    expected_vetoed_by  null, or {"<niche_id>": {stopword_id, scope}}
    note                str, why the record exists
    category            optional str, fixture group label
    input_repeat        optional {text, times}; replaces input_text with text * times
    reload_to           optional str, second ruleset name loaded through Engine.reload
    expected_matches_after_reload     expected_matches once reload_to is applied
    expected_vetoed_by_after_reload   expected_vetoed_by once reload_to is applied
    expected_skipped_regex_ids        optional list[int], asserted against
                                      Evaluation.skipped_regex_ids

Ruleset file schema: ``niches`` ({id, name}), ``chat_niches`` ({chat_id, niche_id})
and ``keywords`` ({id, niche_id, pattern_raw, pattern_normalized, is_prefix,
is_phrase}) with the same columns a database row carries. An optional ``stopwords``
section carries ``id``, ``scope``, ``niche_id`` (null for global), ``pattern_raw``,
``pattern_normalized``, ``is_prefix`` and ``is_phrase``. An optional ``regexes`` section
carries ``id``, ``niche_id`` and the raw ``pattern``. An optional top-level ``engine``
object carries ``max_text_len`` (passed to ``Engine``) and ``max_regex_len`` (passed to
``build_ruleset``). A ``regexes`` row may carry ``"expect_lint_failure": true`` to
mark a pattern the production lint rejects on purpose (the engine then reports it in
``Evaluation.skipped_regex_ids``); the drift guard accepts only flagged rows that really
fail the lint.

Record kinds (``record_type``)::

    match       default when ``record_type`` is absent; goes through the engine test
    save_check  goes through the grammar validators instead of the engine

A ``save_check`` record carries::

    id, category, note   as for match records
    kind                 "keyword" or "stopword"
    pattern_raw          operator text passed to validate_keyword / validate_stopword
    min_len              optional int, default DEFAULT_MIN_KW_LEN
    expected_code        GrammarError code, or null when the text must be accepted
    expected_spec        when expected_code is null: {pattern_normalized, is_prefix,
                         is_phrase}
"""

from __future__ import annotations

import json
from pathlib import Path

from shaitan.rules.compile import build_ruleset
from shaitan.rules.models import (
    ChatNiche,
    Evaluation,
    Keyword,
    Niche,
    RegexRule,
    Ruleset,
    Stopword,
)

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "rule_engine"
RULESET_DIR = FIXTURE_DIR / "rulesets"


def _read_ruleset_file(name: str) -> dict:
    return json.loads((RULESET_DIR / f"{name}.json").read_text(encoding="utf-8"))


def load_engine_options(name: str) -> dict:
    """Keyword arguments for ``Engine`` defined by the ruleset file (``max_text_len``)."""
    engine = _read_ruleset_file(name).get("engine", {})
    return {"max_text_len": engine["max_text_len"]} if "max_text_len" in engine else {}


def load_ruleset_file(name: str) -> Ruleset:
    data = _read_ruleset_file(name)
    build_options = {}
    if "max_regex_len" in data.get("engine", {}):
        build_options["max_regex_len"] = data["engine"]["max_regex_len"]
    return build_ruleset(
        niches=[Niche(row["id"], row["name"]) for row in data.get("niches", [])],
        chat_niches=[
            ChatNiche(row["chat_id"], row["niche_id"])
            for row in data.get("chat_niches", [])
        ],
        keywords=[
            Keyword(
                row["id"],
                row["niche_id"],
                row["pattern_normalized"],
                bool(row["is_prefix"]),
                bool(row["is_phrase"]),
            )
            for row in data.get("keywords", [])
        ],
        stopwords=[
            Stopword(
                row["id"],
                row["scope"],
                row["niche_id"],
                row["pattern_normalized"],
                bool(row["is_prefix"]),
                bool(row["is_phrase"]),
            )
            for row in data.get("stopwords", [])
        ],
        regexes=[
            RegexRule(row["id"], row["niche_id"], row["pattern"])
            for row in data.get("regexes", [])
        ],
        **build_options,
    )


def load_records(include_real: bool = True) -> list[dict]:
    """Every JSONL record; ``include_real=False`` skips a ``real`` directory component."""
    records: list[dict] = []
    for path in sorted(FIXTURE_DIR.glob("**/*.jsonl")):
        if not include_real and "real" in path.relative_to(FIXTURE_DIR).parts:
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                records.append(json.loads(line))
    return records


def match_records(include_real: bool = True) -> list[dict]:
    """Records that go through the engine (``record_type`` absent or ``match``)."""
    return [
        record
        for record in load_records(include_real)
        if record.get("record_type", "match") == "match"
    ]


def save_check_records(include_real: bool = True) -> list[dict]:
    """Records that go through the grammar validators."""
    return [
        record
        for record in load_records(include_real)
        if record.get("record_type") == "save_check"
    ]


def ruleset_names() -> list[str]:
    """Sorted stem of every ruleset file."""
    return sorted(path.stem for path in RULESET_DIR.glob("*.json"))


def load_ruleset_json(name: str) -> dict:
    """The raw parsed ruleset file, for guards that inspect rows directly."""
    return _read_ruleset_file(name)


def expand_input(record: dict) -> str:
    repeat = record.get("input_repeat")
    if repeat is not None:
        return repeat["text"] * repeat["times"]
    return record["input_text"]


def matches_as_dicts(evaluation: Evaluation) -> list[dict]:
    return [
        {
            "niche_id": m.niche_id,
            "rule_id": m.rule_id,
            "rule_type": m.rule_type,
            "pattern": m.pattern,
        }
        for m in evaluation.matches
    ]


def vetoed_as_dict(evaluation: Evaluation) -> dict | None:
    if not evaluation.vetoed:
        return None
    return {
        str(niche_id): {"stopword_id": veto.stopword_id, "scope": veto.scope}
        for niche_id, veto in evaluation.vetoed.items()
    }
