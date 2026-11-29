"""Builder output shapes for ``match_audit.details`` (D-50, D-51)."""

from __future__ import annotations

import ast
import importlib
import inspect
import json
from pathlib import Path
from types import ModuleType

import pytest
from lead_support import fetch_all

from shaitan.db import DB_FILENAME, open_db

EXPECTED_EVENT_TYPES = (
    "hygiene_filtered",
    "dedup_suppressed",
    "vetoed",
    "skipped_regex",
    "edit_seen",
    "delete_seen",
)
TEXT_LIKE_NAMES = ("text", "body", "snippet", "message_text")


def _audit() -> ModuleType:
    # Loaded inside each test so a missing module is a test failure, not a collection error.
    return importlib.import_module("shaitan.lead.audit")


def _builders(audit: ModuleType) -> list:
    return [
        audit.hygiene_filtered,
        audit.dedup_suppressed_details,
        audit.vetoed,
        audit.skipped_regex,
        audit.edit_seen,
        audit.delete_seen,
    ]


async def test_event_types_match_the_match_audit_check_constraint(tmp_path):
    audit = _audit()
    assert audit.EVENT_TYPES == EXPECTED_EVENT_TYPES

    conn = await open_db(tmp_path / DB_FILENAME)
    try:
        rows = await fetch_all(
            conn, "SELECT sql FROM sqlite_master WHERE name = 'match_audit'"
        )
    finally:
        await conn.close()
    check_text = rows[0][0]
    for name in EXPECTED_EVENT_TYPES:
        assert f"'{name}'" in check_text


def test_hygiene_filtered_with_only_a_reason():
    assert _audit().hygiene_filtered("own") == '{"reason":"own"}'


def test_hygiene_filtered_too_old_carries_age_after_reason():
    out = _audit().hygiene_filtered("too_old", age_s=742)

    assert out == '{"reason":"too_old","age_s":742}'
    assert list(json.loads(out)) == ["reason", "age_s"]


def test_hygiene_filtered_emits_age_for_any_reason_when_given():
    assert _audit().hygiene_filtered("bot", age_s=5) == '{"reason":"bot","age_s":5}'


def test_vetoed_returns_stopword_id_then_scope():
    out = _audit().vetoed(42, "niche")

    assert out == '{"stopword_id":42,"scope":"niche"}'
    assert _audit().vetoed(7, "global") == '{"stopword_id":7,"scope":"global"}'


def test_vetoed_rejects_an_unknown_scope():
    with pytest.raises(ValueError):
        _audit().vetoed(42, "chat")


def test_skipped_regex_carries_the_rule_id_only():
    assert _audit().skipped_regex(7) == '{"rule_id":7}'


def test_edit_seen_carries_new_len_only_and_never_old_len():
    out = _audit().edit_seen(140)

    assert out == '{"new_len":140}'
    assert "old_len" not in out
    assert _audit().edit_seen(0) == '{"new_len":0}'


def test_edit_seen_rejects_a_negative_length():
    with pytest.raises(ValueError):
        _audit().edit_seen(-1)


def test_delete_seen_preserves_the_order_of_message_ids():
    assert _audit().delete_seen([5021, 5022]) == '{"message_ids":[5021,5022]}'
    assert _audit().delete_seen([9, 3, 5]) == '{"message_ids":[9,3,5]}'


def test_delete_seen_allows_an_empty_list():
    assert _audit().delete_seen([]) == '{"message_ids":[]}'


@pytest.mark.parametrize("bad", [["5021"], [5021, None], [1.5], [True]])
def test_delete_seen_rejects_non_int_elements(bad):
    with pytest.raises(TypeError):
        _audit().delete_seen(bad)


def test_dedup_suppressed_details_is_the_empty_object():
    assert _audit().dedup_suppressed_details() == "{}"


def test_every_builder_output_parses_as_json():
    audit = _audit()
    outputs = [
        audit.hygiene_filtered("too_old", age_s=1),
        audit.dedup_suppressed_details(),
        audit.vetoed(1, "global"),
        audit.skipped_regex(2),
        audit.edit_seen(3),
        audit.delete_seen([4, 5]),
    ]
    for out in outputs:
        assert isinstance(out, str)
        assert isinstance(json.loads(out), dict)
        assert ", " not in out
        assert ": " not in out


def test_no_builder_takes_a_text_like_parameter():
    audit = _audit()
    for builder in _builders(audit):
        for name in inspect.signature(builder).parameters:
            for forbidden in TEXT_LIKE_NAMES:
                assert forbidden not in name, f"{builder.__name__}({name})"


def test_audit_module_imports_only_json_and_typing():
    path = Path(_audit().__file__)
    tree = ast.parse(path.read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add((node.module or "").split(".")[0])
    assert imported <= {"__future__", "json", "typing"}, imported
