"""Deep links to the original message (NOTIFY-03, D-68, T-04-02)."""

from __future__ import annotations

import pytest

from shaitan.notify.links import deep_link


def test_valid_username_gives_the_public_form():
    assert deep_link(-1001234567890, "testchat", 55) == "https://t.me/testchat/55"


def test_supergroup_id_without_username_gives_the_private_form():
    assert deep_link(-1001234567890, None, 55) == "https://t.me/c/1234567890/55"


def test_basic_group_has_no_link():
    assert deep_link(-4567, None, 5) is None


def test_bare_supergroup_prefix_has_no_link():
    assert deep_link(-100, None, 5) is None


def test_positive_id_has_no_link():
    assert deep_link(42, None, 5) is None


@pytest.mark.parametrize(
    "username",
    ["ab", "1abcde", "has space", 'x"><script>', "a" * 33, "под_чат", ""],
)
def test_invalid_username_is_ignored_and_falls_through_to_the_private_form(username):
    assert deep_link(-1001234567890, username, 7) == "https://t.me/c/1234567890/7"


def test_invalid_username_on_a_basic_group_gives_none():
    assert deep_link(-4567, "bad name", 7) is None


@pytest.mark.parametrize("message_id", [0, -1])
def test_non_positive_message_id_has_no_link(message_id):
    assert deep_link(-1001234567890, "testchat", message_id) is None
    assert deep_link(-1001234567890, None, message_id) is None
