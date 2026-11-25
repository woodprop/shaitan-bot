"""Allowlist CLI: marked-id normalization (Pitfall 6) and ``chats add|list`` end to end."""

from __future__ import annotations

import subprocess
import sys

import pytest

from shaitan.cli import ChatIdError, main, normalize_chat_id

TG_ENV_VARS = ("TG_API_ID", "TG_API_HASH", "TG_ACCOUNT_PHONE")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("-1001234567890", -1001234567890),  # marked supergroup/channel passes through
        ("  -1001234567890\n", -1001234567890),  # surrounding whitespace is stripped
        ("-4567", -4567),  # legacy basic group
        ("-100", -100),
        ("t.me/c/1234567890", -1001234567890),
        ("t.me/c/1234567890/55", -1001234567890),
        ("https://t.me/c/1234567890/55", -1001234567890),
        ("http://www.t.me/c/1234567890/12/34", -1001234567890),  # topic/message path
        ("https://t.me/c/1234567890/55?thread=7", -1001234567890),
        ("T.ME/c/123", -100123),
    ],
)
def test_normalize_accepts(raw, expected):
    assert normalize_chat_id(raw) == expected


@pytest.mark.parametrize("raw", ["1234567890", "0", "+42", "-0", " 7 "])
def test_normalize_rejects_zero_and_positive_with_hint(raw):
    with pytest.raises(ChatIdError) as excinfo:
        normalize_chat_id(raw)
    message = str(excinfo.value)
    if raw.strip().lstrip("+") != "0" and not raw.startswith("-"):
        assert "-100" in message
        assert "t.me/c" in message


@pytest.mark.parametrize(
    "raw",
    ["@somechat", "t.me/somechat", "https://t.me/somechat", "https://t.me/joinchat/AbC"],
)
def test_normalize_rejects_usernames_and_public_links(raw):
    with pytest.raises(ChatIdError, match="numeric chat id is required"):
        normalize_chat_id(raw)


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "abc",
        "-abc",
        "12.5",
        "-100.5",
        "1_000",
        "-1_000",
        "١٢٣",  # Arabic-Indic digits are not ASCII digits
        "t.me/c/",
        "t.me/c/abc",
        "t.me/c/0",
        "-99999999999999999999",  # beyond SQLite's 64-bit INTEGER
        "t.me/c/99999999999999999999",
    ],
)
def test_normalize_rejects_garbage(raw):
    with pytest.raises(ChatIdError):
        normalize_chat_id(raw)


def test_garbage_message_explains_expected_format():
    with pytest.raises(ChatIdError, match=r"-1001234567890"):
        normalize_chat_id("abc")


@pytest.fixture
def state(tmp_path, monkeypatch):
    """Temp state dir; cwd is moved so a developer .env is never read; no TG creds."""
    for name in TG_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("STATE_DIR", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    return tmp_path


def test_list_on_empty_allowlist_prints_nothing(state, capsys):
    assert main(["chats", "list"]) == 0
    out = capsys.readouterr()
    assert out.out == ""
    assert out.err == ""


def test_add_then_list_then_readd_updates_title_keeps_added_at(state, capsys):
    rc = main(
        [
            "chats",
            "add",
            "-1001234567890",
            "--title",
            "X",
            "--username",
            "@testchat",
        ]
    )
    assert rc == 0
    assert "id=-1001234567890" in capsys.readouterr().out

    assert main(["chats", "list"]) == 0
    rows = capsys.readouterr().out.splitlines()
    assert len(rows) == 1
    chat_id, title, username, added_at = rows[0].split("\t")
    assert (chat_id, title, username) == ("-1001234567890", "X", "testchat")
    assert added_at.endswith("Z")

    assert main(["chats", "add", "-1001234567890", "--title", "Renamed"]) == 0
    capsys.readouterr()
    assert main(["chats", "list"]) == 0
    rows = capsys.readouterr().out.splitlines()
    assert len(rows) == 1
    chat_id2, title2, username2, added_at2 = rows[0].split("\t")
    assert chat_id2 == chat_id
    assert title2 == "Renamed"
    assert username2 == "testchat"  # omitted --username keeps the stored one
    assert added_at2 == added_at


def test_readd_without_title_keeps_stored_title(state, capsys):
    assert main(["chats", "add", "-1001", "--title", "Keep me"]) == 0
    assert main(["chats", "add", "-1001"]) == 0
    capsys.readouterr()
    main(["chats", "list"])
    assert capsys.readouterr().out.split("\t")[1] == "Keep me"


def test_add_via_private_link_stores_marked_id(state, capsys):
    assert main(["chats", "add", "t.me/c/123", "--title", "Linked"]) == 0
    capsys.readouterr()
    main(["chats", "list"])
    assert capsys.readouterr().out.split("\t")[0] == "-100123"


def test_list_orders_by_id_and_blanks_missing_columns(state, capsys):
    assert main(["chats", "add", "-1002"]) == 0
    assert main(["chats", "add", "-1001", "--title", "Has\ttab\nand newline"]) == 0
    capsys.readouterr()
    main(["chats", "list"])
    rows = capsys.readouterr().out.splitlines()
    assert [r.split("\t")[0] for r in rows] == ["-1002", "-1001"]  # -1002 < -1001
    assert all(len(r.split("\t")) == 4 for r in rows)
    assert rows[0].split("\t")[1:3] == ["", ""]
    assert rows[1].split("\t")[1] == "Has tab and newline"


@pytest.mark.parametrize("chat", ["1234567890", "0", "", "garbage", "@somechat"])
def test_add_rejects_bad_input_with_exit_2_and_stores_nothing(state, capsys, chat):
    assert main(["chats", "add", chat, "--title", "X"]) == 2
    captured = capsys.readouterr()
    assert captured.err.startswith("error: ")
    assert captured.out == ""
    main(["chats", "list"])
    assert capsys.readouterr().out == ""


def test_positive_id_error_mentions_minus_100_form(state, capsys):
    assert main(["chats", "add", "1234567890", "--title", "X"]) == 2
    assert "-100" in capsys.readouterr().err


def test_username_at_is_rejected_with_reasoning(state, capsys):
    assert main(["chats", "add", "@somechat"]) == 2
    err = capsys.readouterr().err
    assert "cannot be resolved" in err
    assert "numeric chat id" in err


@pytest.mark.parametrize("username", ["abcd", "1abcde", "has-dash", "a" * 33, "_abcde", ""])
def test_invalid_username_rejected_with_exit_2(state, capsys, username):
    assert main(["chats", "add", "-1001", "--username", username]) == 2
    assert "invalid username" in capsys.readouterr().err
    main(["chats", "list"])
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("username", ["abcde", "@abcde", "A" + "b" * 31])
def test_valid_username_accepted(state, capsys, username):
    assert main(["chats", "add", "-1001", "--username", username]) == 0


def test_usage_errors_return_2(state, capsys):
    assert main([]) == 2
    assert main(["chats"]) == 2
    assert main(["chats", "add"]) == 2
    assert main(["chats", "remove", "-1"]) == 2


def test_negative_id_is_not_mistaken_for_an_option(state):
    assert main(["chats", "add", "-1001234567890"]) == 0


def test_cli_runs_as_module_without_credentials(tmp_path, child_env):
    """Real subprocess: no TG_* variables anywhere, state dir via STATE_DIR."""
    env = child_env(STATE_DIR=str(tmp_path))
    assert not any(name in env for name in TG_ENV_VARS)

    def run(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "shaitan.cli", *args],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            encoding="utf-8",  # the child runs with PYTHONUTF8=1
            timeout=60,
            check=False,
        )

    empty = run("chats", "list")
    assert (empty.returncode, empty.stdout, empty.stderr) == (0, "", "")

    bad = run("chats", "add", "1234567890", "--title", "X")
    assert bad.returncode == 2
    assert "-100" in bad.stderr
    assert bad.stdout == ""

    ok = run("chats", "add", "-1001234567890", "--title", "Тест")
    assert ok.returncode == 0, ok.stderr

    listed = run("chats", "list")
    assert listed.returncode == 0
    assert listed.stdout.split("\t")[:3] == ["-1001234567890", "Тест", ""]
