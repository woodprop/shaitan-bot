"""Regression test for SESS-03: secret patterns stay ignored, the template stays tracked."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


def _git(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )


def _inside_work_tree() -> bool:
    try:
        result = _git("rev-parse", "--is-inside-work-tree")
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0 and result.stdout.strip() == "true"


pytestmark = pytest.mark.skipif(
    not _inside_work_tree(), reason="not inside a git work tree"
)

IGNORED = [
    ".env",
    ".env.local",
    "shaitan.session",
    "shaitan.session-journal",
    "sheets-sa.json",
    "var/shaitan.db",
    "var/shaitan.lock",
    ".venv/x",
    "tests/fixtures/rule_engine/real/example.jsonl",
]
NOT_IGNORED = [
    ".env.example",
    "uv.lock",
    ".python-version",
    "pyproject.toml",
    "tests/fixtures/rule_engine/keywords_core.jsonl",
]


@pytest.mark.parametrize("path", IGNORED)
def test_secret_and_state_paths_are_ignored(path):
    assert _git("check-ignore", "-q", path).returncode == 0, (
        f"{path} must be git-ignored"
    )


@pytest.mark.parametrize("path", NOT_IGNORED)
def test_tracked_files_are_not_ignored(path):
    assert _git("check-ignore", "-q", path).returncode == 1, (
        f"{path} must not be ignored"
    )


def test_no_tracked_secret_files():
    result = _git("ls-files")
    assert result.returncode == 0, result.stderr
    offenders = []
    for listed in result.stdout.splitlines():
        name = listed.rsplit("/", 1)[-1]
        if name in {".env", "sheets-sa.json"} or name.endswith(
            (".session", ".session-journal")
        ):
            offenders.append(listed)
    assert offenders == []
