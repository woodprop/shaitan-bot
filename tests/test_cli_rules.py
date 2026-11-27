"""Operator CLI for niches and rules: the shared validators gate every write (RULE-03..06)."""

from __future__ import annotations

import subprocess
import sys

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


# ---------------------------------------------------------------- Task 2: expansion


def seed_niche(capsys, name: str = "repair") -> None:
    assert main(["niches", "add", name]) == 0
    capsys.readouterr()


def err_of(capsys) -> str:
    """Return stderr after asserting that a rejected command printed nothing on stdout."""
    captured = capsys.readouterr()
    assert captured.out == ""
    return captured.err


@pytest.mark.parametrize("verb", ["remove", "rm"])
def test_keywords_remove_deletes_the_row_and_unknown_id_is_refused(state, capsys, verb):
    seed_niche(capsys)
    assert main(["keywords", "add", "repair", "ремонт*"]) == 0
    capsys.readouterr()

    assert main(["keywords", verb, "1"]) == 0
    assert "removed keyword id=1" in capsys.readouterr().out
    assert rows(capsys, "keywords", "list") == []

    assert main(["keywords", verb, "1"]) == 2
    assert "not found" in err_of(capsys)
    assert main(["keywords", verb, "99999999999999999999"]) == 2
    assert err_of(capsys).startswith("error: ")


def test_stopwords_scopes_listing_and_remove(state, capsys):
    seed_niche(capsys)
    seed_niche(capsys, "sites")
    assert main(["stopwords", "add", "бесплатно", "--global"]) == 0
    assert "added stopword id=1 scope=global" in capsys.readouterr().out
    assert main(["stopwords", "add", "вакансия*", "--niche", "repair"]) == 0
    assert "scope=niche niche=1" in capsys.readouterr().out
    assert main(["stopwords", "add", "вакансия*", "--niche", "sites"]) == 0
    capsys.readouterr()

    everything = rows(capsys, "stopwords", "list")
    assert [r[:3] for r in everything] == [
        ["1", "global", ""],
        ["2", "niche", "1"],
        ["3", "niche", "2"],
    ]
    assert everything[1][3:7] == ["вакансия*", "вакансия", "1", "0"]
    assert everything[0][7].endswith("Z")

    # a niche filter returns that niche's rows plus the global rows
    assert [r[0] for r in rows(capsys, "stopwords", "list", "--niche", "repair")] == ["1", "2"]
    assert [r[0] for r in rows(capsys, "stopwords", "list", "--niche", "2")] == ["1", "3"]

    assert main(["stopwords", "remove", "2"]) == 0
    assert "removed stopword id=2" in capsys.readouterr().out
    assert main(["stopwords", "rm", "2"]) == 2
    assert "not found" in err_of(capsys)


def test_stopwords_need_exactly_one_scope_flag(state, capsys):
    seed_niche(capsys)
    # argparse usage errors are mapped to exit code 2 by main, as for the chats commands
    assert main(["stopwords", "add", "бесплатно"]) == 2
    assert main(["stopwords", "add", "бесплатно", "--global", "--niche", "repair"]) == 2
    capsys.readouterr()
    assert rows(capsys, "stopwords", "list") == []


def test_stopwords_reject_bad_grammar_unknown_niche_and_duplicates(state, capsys):
    seed_niche(capsys)
    assert main(["stopwords", "add", "да*", "--global"]) == 2
    assert err_of(capsys).startswith("error: too_short: ")
    assert main(["stopwords", "add", "бесплатно", "--niche", "ghost"]) == 2
    assert "ghost" in err_of(capsys)

    assert main(["stopwords", "add", "бесплатно", "--global"]) == 0
    capsys.readouterr()
    assert main(["stopwords", "add", "БЕСПЛАТНО", "--global"]) == 2
    assert "stopword already exists" in err_of(capsys)
    assert main(["stopwords", "add", "бесплатно", "--niche", "repair"]) == 0  # global + niche
    capsys.readouterr()
    assert main(["stopwords", "add", "бесплатно", "--niche", "repair"]) == 2
    assert "stopword already exists" in err_of(capsys)
    assert len(rows(capsys, "stopwords", "list")) == 2


def test_regexes_add_list_remove_store_the_text_raw(state, capsys):
    seed_niche(capsys)
    assert main(["regexes", "add", "repair", "ремонт.*квартир"]) == 0
    assert "added regex id=1 niche=1" in capsys.readouterr().out
    assert main(["regexes", "add", "repair", "ёлк.{0,5}"]) == 0  # yo is never rewritten
    capsys.readouterr()

    listed = rows(capsys, "regexes", "list")
    assert [r[:3] for r in listed] == [
        ["1", "1", "ремонт.*квартир"],
        ["2", "1", "ёлк.{0,5}"],
    ]
    assert listed[0][3].endswith("Z")
    assert rows(capsys, "regexes", "list", "--niche", "repair") == listed

    assert main(["regexes", "add", "repair", "ремонт.*квартир"]) == 2
    assert "regex already exists" in err_of(capsys)

    assert main(["regexes", "remove", "1"]) == 0
    assert "removed regex id=1" in capsys.readouterr().out
    assert main(["regexes", "rm", "1"]) == 2
    assert "not found" in err_of(capsys)
    assert [r[0] for r in rows(capsys, "regexes", "list")] == ["2"]


def test_regexes_reject_every_lint_issue_and_write_nothing(state, capsys):
    seed_niche(capsys)
    # a backreference and two unbounded repeats: one error line per issue
    assert main(["regexes", "add", "repair", r"(a)\1.*b.*c"]) == 2
    lines = err_of(capsys).splitlines()
    assert len(lines) >= 2
    assert all(line.startswith("error: ") for line in lines)
    codes = {line.split(":")[1].strip() for line in lines}
    assert {"backreference", "multiple_unbounded_repeats"} <= codes

    assert main(["regexes", "add", "repair", "(unclosed"]) == 2
    assert "invalid_syntax" in err_of(capsys)
    assert main(["regexes", "add", "repair", ""]) == 2
    assert "matches_empty_string" in err_of(capsys)
    assert main(["regexes", "add", "ghost", "ремонт.*"]) == 2
    assert "ghost" in err_of(capsys)
    assert rows(capsys, "regexes", "list") == []


def test_regexes_have_no_global_form(state, capsys):
    seed_niche(capsys)
    assert main(["regexes", "add", "ремонт.*"]) == 2  # niche argument is required
    assert main(["regexes", "add", "--global", "ремонт.*"]) == 2
    capsys.readouterr()
    assert rows(capsys, "regexes", "list") == []


def test_chat_niche_mappings(state, capsys):
    seed_niche(capsys)
    seed_niche(capsys, "sites")
    assert main(["niches", "map", "repair", "-1001"]) == 2
    assert "chats add" in err_of(capsys)

    assert main(["chats", "add", "-1002", "--title", "B"]) == 0
    assert main(["chats", "add", "t.me/c/1", "--title", "A"]) == 0  # -1001
    capsys.readouterr()

    assert main(["niches", "map", "sites", "-1002"]) == 0
    assert main(["niches", "map", "repair", "-1002"]) == 0  # one chat, several niches
    assert main(["niches", "map", "repair", "t.me/c/2/55"]) == 0  # idempotent, link form
    assert main(["niches", "map", "1", "-1001"]) == 0
    capsys.readouterr()
    assert rows(capsys, "niches", "mappings") == [
        ["-1002", "1"],
        ["-1002", "2"],
        ["-1001", "1"],
    ]

    assert main(["niches", "unmap", "repair", "-1002"]) == 0
    capsys.readouterr()
    assert main(["niches", "unmap", "repair", "-1002"]) == 2
    assert "not mapped" in err_of(capsys)
    assert rows(capsys, "niches", "mappings") == [["-1002", "2"], ["-1001", "1"]]


def test_chat_niche_mapping_rejections(state, capsys):
    seed_niche(capsys)
    assert main(["chats", "add", "-1001"]) == 0
    capsys.readouterr()
    assert main(["niches", "map", "ghost", "-1001"]) == 2
    assert "ghost" in err_of(capsys)
    assert main(["niches", "map", "repair", "@somechat"]) == 2
    assert "numeric chat id" in err_of(capsys)
    assert main(["niches", "unmap", "ghost", "-1001"]) == 2
    assert "ghost" in err_of(capsys)
    assert rows(capsys, "niches", "mappings") == []


def test_configured_min_length_reaches_the_validators(state, capsys, monkeypatch):
    seed_niche(capsys)
    monkeypatch.setenv("RULES_MIN_KW_LEN", "4")
    assert main(["keywords", "add", "repair", "сад*"]) == 2
    assert "too_short" in err_of(capsys)
    assert main(["stopwords", "add", "сад*", "--global"]) == 2
    assert "too_short" in err_of(capsys)
    assert rows(capsys, "keywords", "list") == []
    assert rows(capsys, "stopwords", "list") == []

    monkeypatch.delenv("RULES_MIN_KW_LEN")
    assert main(["keywords", "add", "repair", "сад*"]) == 0
    assert main(["stopwords", "add", "сад*", "--global"]) == 0


def test_configured_max_regex_length_reaches_lint(state, capsys, monkeypatch):
    seed_niche(capsys)
    pattern = "ремонт.*" + "а" * 292
    assert len(pattern) == 300
    assert main(["regexes", "add", "repair", pattern]) == 2
    assert "too_long" in err_of(capsys)

    monkeypatch.setenv("RULES_MAX_REGEX_LEN", "400")
    assert main(["regexes", "add", "repair", pattern]) == 0
    assert len(rows(capsys, "regexes", "list")) == 1


def test_invalid_rule_setting_is_named_without_a_traceback(state, capsys, monkeypatch):
    seed_niche(capsys)
    monkeypatch.setenv("RULES_MIN_KW_LEN", "0")
    assert main(["keywords", "add", "repair", "ремонт*"]) == 2
    assert "RULES_MIN_KW_LEN" in err_of(capsys)


@pytest.mark.parametrize(
    "argv",
    [
        ["chats", "list"],
        ["chats", "add", "-1001", "--title", "T"],
        ["niches", "list"],
        ["niches", "mappings"],
    ],
)
def test_invalid_rule_setting_is_handled_across_subcommands(
    state, capsys, monkeypatch, argv
):
    # Every sub-command must route StateSettings construction through _load_settings,
    # so an invalid RULES_* value is reported by name (no pydantic traceback, no value
    # echo, exit 2) regardless of which sub-command the operator ran. Regression for
    # chats/* which previously built StateSettings() directly and leaked the value.
    monkeypatch.setenv("RULES_MIN_KW_LEN", "0")
    assert main(argv) == 2
    err = err_of(capsys)
    assert "RULES_MIN_KW_LEN" in err
    assert "Traceback" not in err
    assert "'0'" not in err


def test_hostile_text_is_stored_verbatim(state, capsys):
    name = "we'rd\"; DROP TABLE niches;--"
    assert main(["niches", "add", name]) == 0
    assert main(["keywords", "add", name, "o'brien; drop table keywords"]) == 0
    assert main(["regexes", "add", name, "x';--.*y\""]) == 0
    capsys.readouterr()
    assert rows(capsys, "niches", "list")[0][1] == name
    assert rows(capsys, "keywords", "list")[0][2] == "o'brien; drop table keywords"
    assert rows(capsys, "regexes", "list")[0][2] == "x';--.*y\""


def test_leading_dash_patterns_work_after_double_dash(state, capsys):
    seed_niche(capsys)
    assert main(["keywords", "add", "repair", "--", "-ремонт"]) == 0
    assert main(["stopwords", "add", "--global", "--", "-бесплатно"]) == 0
    assert main(["regexes", "add", "repair", "--", "-ремонт.*"]) == 0
    capsys.readouterr()
    assert rows(capsys, "keywords", "list")[0][2] == "-ремонт"
    assert rows(capsys, "stopwords", "list")[0][3] == "-бесплатно"
    assert rows(capsys, "regexes", "list")[0][2] == "-ремонт.*"


def test_chats_commands_still_work_next_to_the_rule_groups(state, capsys):
    assert main(["chats", "add", "-1001", "--title", "X"]) == 0
    assert main(["chats", "remove", "-1"]) == 2
    assert main(["niches"]) == 2
    capsys.readouterr()
    assert rows(capsys, "chats", "list")[0][:2] == ["-1001", "X"]


def test_rule_commands_run_as_module_without_credentials(tmp_path, child_env):
    env = child_env(STATE_DIR=str(tmp_path))
    assert not any(name in env for name in TG_ENV_VARS)

    def run(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "shaitan.cli", *args],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            encoding="utf-8",
            timeout=60,
            check=False,
        )

    assert run("niches", "add", "repair").returncode == 0
    assert run("keywords", "add", "repair", "ремонт*").returncode == 0
    bad = run("keywords", "add", "repair", "да*")
    assert (bad.returncode, bad.stdout) == (2, "")
    assert "too_short" in bad.stderr
    listed = run("keywords", "list")
    assert listed.returncode == 0
    assert listed.stdout.split("\t")[2:4] == ["ремонт*", "ремонт"]
