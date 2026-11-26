"""Operator CLI for niches and rules: the shared validators gate every write (RULE-03..06)."""

from __future__ import annotations

import pytest

from shaitan.cli import main

TG_ENV_VARS = ("TG_API_ID", "TG_API_HASH", "TG_ACCOUNT_PHONE")
RULE_ENV_VARS = ("RULES_MIN_KW_LEN", "RULES_MAX_REGEX_LEN", "RULES_MAX_TEXT_LEN")


@pytest.fixture
def state(tmp_path, monkeypatch):
    """Temp state dir; cwd is moved so a developer .env is never read; no TG creds."""
    for name in (*TG_ENV_VARS, *RULE_ENV_VARS):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("STATE_DIR", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    return tmp_path


def rows(capsys, *argv: str) -> list[list[str]]:
    """Run a list command, assert success, return its tab-separated rows."""
    capsys.readouterr()
    assert main(list(argv)) == 0
    return [line.split("\t") for line in capsys.readouterr().out.splitlines()]


def test_tracer_niche_then_keyword_stores_the_stem(state, capsys):
    assert main(["niches", "add", "repair"]) == 0
    assert "added niche id=1 name=repair" in capsys.readouterr().out

    assert main(["keywords", "add", "repair", "ремонт*"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("added keyword id=1 niche=1 pattern=ремонт prefix=1 phrase=0")

    listed = rows(capsys, "keywords", "list")
    assert len(listed) == 1
    _id, niche_id, raw, normalized, is_prefix, is_phrase, created_at = listed[0]
    assert (niche_id, raw, normalized, is_prefix, is_phrase) == (
        "1",
        "ремонт*",
        "ремонт",
        "1",
        "0",
    )
    assert created_at.endswith("Z")


def test_too_short_keyword_is_refused_and_nothing_is_written(state, capsys):
    assert main(["niches", "add", "repair"]) == 0
    assert main(["keywords", "add", "repair", "ремонт*"]) == 0
    capsys.readouterr()

    assert main(["keywords", "add", "repair", "да*"]) == 2
    captured = capsys.readouterr()
    assert captured.err.startswith("error: too_short: ")
    assert captured.out == ""
    assert len(rows(capsys, "keywords", "list")) == 1


def test_duplicate_keyword_spelled_differently_is_refused(state, capsys):
    assert main(["niches", "add", "repair"]) == 0
    assert main(["keywords", "add", "repair", "ремонт*"]) == 0
    capsys.readouterr()

    assert main(["keywords", "add", "repair", "РЕМОНТ*"]) == 2
    assert "keyword already exists" in capsys.readouterr().err
    assert len(rows(capsys, "keywords", "list")) == 1


def test_unknown_niche_is_refused_with_its_name(state, capsys):
    assert main(["keywords", "add", "ghost", "ремонт*"]) == 2
    assert "ghost" in capsys.readouterr().err
    assert rows(capsys, "keywords", "list") == []


@pytest.mark.parametrize("name", ["123", "  42 ", "", "   ", "x" * 65])
def test_bad_niche_names_are_refused(state, capsys, name):
    assert main(["niches", "add", name]) == 2
    assert capsys.readouterr().err.startswith("error: ")
    assert rows(capsys, "niches", "list") == []


def test_niche_is_addressable_by_id_or_name_and_duplicates_are_refused(state, capsys):
    assert main(["niches", "add", "  repair  "]) == 0
    assert main(["niches", "add", "repair"]) == 2
    capsys.readouterr()

    assert main(["keywords", "add", "1", "ремонт*"]) == 0
    assert main(["keywords", "add", "repair", "сайт"]) == 0
    assert [r[1] for r in rows(capsys, "keywords", "list", "--niche", "repair")] == ["1", "1"]
    listed = rows(capsys, "niches", "list")
    assert [r[:2] for r in listed] == [["1", "repair"]]
