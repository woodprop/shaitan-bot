"""Pure hygiene filter: reason order, the too_old boundary and real Telethon objects (D-33, D-52, D-56)."""

from __future__ import annotations

import ast
import inspect
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from telethon.tl import types

from shaitan.lead import hygiene
from shaitan.lead.hygiene import (
    Reason,
    accept,
    age_seconds,
    is_too_old,
    message_age_s,
)

NOW = datetime(2026, 11, 23, 10, 10, 0, tzinfo=UTC)
MAX_AGE = 600
FRESH = NOW - timedelta(seconds=5)
CHAT = types.PeerChannel(5)


def _real_message(**overrides) -> types.Message:
    params = {
        "id": 1,
        "peer_id": CHAT,
        "from_id": types.PeerUser(9),
        "date": FRESH,
        "message": "need a website",
    }
    params.update(overrides)
    return types.Message(**params)


def _wrap(message) -> SimpleNamespace:
    return SimpleNamespace(
        chat_id=-1005, sender_id=message.sender_id, message=message
    )


def _aged(make_event, seconds: float, **kwargs) -> SimpleNamespace:
    return make_event(
        -1005, 1, "need a website", date=NOW - timedelta(seconds=seconds), **kwargs
    )


# --- Reason ------------------------------------------------------------------------


def test_reason_members_in_definition_order_with_name_values():
    assert [member.name for member in Reason] == [
        "own",
        "bot",
        "service",
        "no_sender",
        "empty_or_media_only",
        "forwarded",
        "too_old",
    ]
    assert all(member.value == member.name for member in Reason)


# --- clean path --------------------------------------------------------------------


def test_clean_fixture_event_is_accepted(make_event):
    assert accept(_aged(make_event, 5), NOW, MAX_AGE) is None


def test_clean_real_message_is_accepted():
    assert accept(_wrap(_real_message()), NOW, MAX_AGE) is None


# --- own ---------------------------------------------------------------------------


def test_own_message_is_rejected(make_event):
    assert accept(_aged(make_event, 5, out=True), NOW, MAX_AGE) is Reason.own


def test_own_real_message_is_rejected():
    event = _wrap(_real_message(out=True))
    assert accept(event, NOW, MAX_AGE) is Reason.own


# --- bot (cache-only, D-61) ----------------------------------------------------------


def test_cached_bot_sender_is_rejected(make_event):
    assert accept(_aged(make_event, 5, bot=True), NOW, MAX_AGE) is Reason.bot


def test_cached_non_bot_sender_is_accepted(make_event):
    assert accept(_aged(make_event, 5, bot=False), NOW, MAX_AGE) is None


def test_real_message_with_cached_bot_sender_is_rejected():
    message = _real_message()
    message._sender = types.User(id=9, bot=True)
    assert accept(_wrap(message), NOW, MAX_AGE) is Reason.bot


def test_uncached_sender_is_accepted_and_never_fetched():
    def tripwire(*_args, **_kwargs):
        raise AssertionError("hygiene tried to fetch the sender")

    message = _real_message()
    assert message.sender is None
    event = SimpleNamespace(
        chat_id=-1005,
        sender_id=message.sender_id,
        message=message,
        get_sender=tripwire,
    )
    assert accept(event, NOW, MAX_AGE) is None


# --- service -----------------------------------------------------------------------


def test_real_message_service_is_rejected():
    service = types.MessageService(
        id=2,
        peer_id=CHAT,
        from_id=types.PeerUser(9),
        date=FRESH,
        action=types.MessageActionChatJoinedByLink(inviter_id=3),
    )
    assert accept(_wrap(service), NOW, MAX_AGE) is Reason.service


def test_real_message_without_action_is_not_service():
    message = _real_message()
    assert message.action is None
    assert accept(_wrap(message), NOW, MAX_AGE) is None


def test_fixture_action_is_rejected_as_service(make_event):
    event = _aged(make_event, 5, action=object())
    assert accept(event, NOW, MAX_AGE) is Reason.service


# --- no_sender ---------------------------------------------------------------------


def test_missing_sender_id_is_rejected(make_event):
    assert accept(_aged(make_event, 5, sender_id=None), NOW, MAX_AGE) is Reason.no_sender


def test_real_channel_post_without_from_id_is_rejected():
    message = _real_message(from_id=None)
    assert message.sender_id is None
    assert accept(_wrap(message), NOW, MAX_AGE) is Reason.no_sender


# --- empty_or_media_only -------------------------------------------------------------


@pytest.mark.parametrize("text", [None, ""])
def test_empty_text_is_rejected(make_event, text):
    event = _aged(make_event, 5)
    event.message.message = text
    assert accept(event, NOW, MAX_AGE) is Reason.empty_or_media_only


def test_real_media_only_message_is_rejected():
    message = _real_message(message="", media=types.MessageMediaEmpty())
    assert accept(_wrap(message), NOW, MAX_AGE) is Reason.empty_or_media_only


def test_whitespace_only_text_is_accepted_and_left_to_the_engine(make_event):
    event = _aged(make_event, 5)
    event.message.message = "   \n "
    assert accept(event, NOW, MAX_AGE) is None


# --- forwarded -----------------------------------------------------------------------


def test_fixture_forward_is_rejected(make_event):
    assert accept(_aged(make_event, 5, fwd_from=object()), NOW, MAX_AGE) is Reason.forwarded


def test_real_forwarded_message_is_rejected():
    header = types.MessageFwdHeader(date=FRESH, from_name="Someone")
    event = _wrap(_real_message(fwd_from=header))
    assert accept(event, NOW, MAX_AGE) is Reason.forwarded


# --- too_old (D-56) ------------------------------------------------------------------


def test_exactly_max_age_is_accepted(make_event):
    assert accept(_aged(make_event, 600.0), NOW, MAX_AGE) is None


def test_a_millisecond_over_max_age_is_rejected(make_event):
    assert accept(_aged(make_event, 600.001), NOW, MAX_AGE) is Reason.too_old


def test_a_second_over_max_age_is_rejected(make_event):
    assert accept(_aged(make_event, 601), NOW, MAX_AGE) is Reason.too_old


def test_future_dated_message_is_accepted(make_event):
    assert accept(_aged(make_event, -30), NOW, MAX_AGE) is None


def test_offset_timezone_date_is_compared_in_absolute_time(make_event):
    plus3 = timezone(timedelta(hours=3))
    fresh = (NOW - timedelta(seconds=10)).astimezone(plus3)
    stale = (NOW - timedelta(seconds=700)).astimezone(plus3)
    assert accept(make_event(-1005, 1, "x", date=fresh), NOW, MAX_AGE) is None
    assert accept(make_event(-1005, 1, "x", date=stale), NOW, MAX_AGE) is Reason.too_old


def test_real_stale_message_is_rejected():
    event = _wrap(_real_message(date=NOW - timedelta(seconds=900)))
    assert accept(event, NOW, MAX_AGE) is Reason.too_old


# --- age helpers ---------------------------------------------------------------------


def test_message_age_s_is_whole_seconds(make_event):
    event = _aged(make_event, 742.9)
    assert message_age_s(event, NOW) == 742
    assert isinstance(message_age_s(event, NOW), int)


def test_age_seconds_truncates_to_whole_seconds():
    assert age_seconds(NOW - timedelta(seconds=742.9), NOW) == 742


def test_is_too_old_boundaries():
    assert is_too_old(NOW - timedelta(seconds=600), NOW, 600) is False
    assert is_too_old(NOW - timedelta(seconds=600.001), NOW, 600) is True
    assert is_too_old(NOW + timedelta(seconds=30), NOW, 600) is False


def test_accept_and_message_age_s_delegate_to_the_date_helpers(make_event):
    for seconds in (0, 599, 600, 600.001, 5000):
        event = _aged(make_event, seconds)
        date = event.message.date
        expected = Reason.too_old if is_too_old(date, NOW, MAX_AGE) else None
        assert accept(event, NOW, MAX_AGE) is expected
        assert message_age_s(event, NOW) == age_seconds(date, NOW)


# --- precedence ----------------------------------------------------------------------


def test_own_beats_forwarded_and_empty(make_event):
    event = _aged(make_event, 5, out=True, fwd_from=object())
    event.message.message = ""
    assert accept(event, NOW, MAX_AGE) is Reason.own


def test_forwarded_beats_too_old(make_event):
    event = _aged(make_event, 5000, fwd_from=object())
    assert accept(event, NOW, MAX_AGE) is Reason.forwarded


def test_empty_beats_too_old(make_event):
    event = _aged(make_event, 5000)
    event.message.message = ""
    assert accept(event, NOW, MAX_AGE) is Reason.empty_or_media_only


def test_bot_beats_service_and_service_beats_no_sender(make_event):
    assert (
        accept(_aged(make_event, 5, bot=True, action=object()), NOW, MAX_AGE)
        is Reason.bot
    )
    assert (
        accept(_aged(make_event, 5, sender_id=None, action=object()), NOW, MAX_AGE)
        is Reason.service
    )


def test_no_sender_beats_empty(make_event):
    event = _aged(make_event, 5, sender_id=None)
    event.message.message = ""
    assert accept(event, NOW, MAX_AGE) is Reason.no_sender


# --- purity --------------------------------------------------------------------------


def test_accept_is_a_plain_function_with_no_default_max_age():
    assert not inspect.iscoroutinefunction(accept)
    assert inspect.signature(accept).parameters["max_age_s"].default is inspect.Parameter.empty


def test_module_source_has_no_await_clock_or_io_import():
    tree = ast.parse(Path(hygiene.__file__).read_text(encoding="utf-8"))
    assert not [n for n in ast.walk(tree) if isinstance(n, ast.Await)]
    clock_calls = [
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Attribute)
        and n.func.attr in {"now", "utcnow", "today", "time", "monotonic"}
    ]
    assert not clock_calls
    imported = {
        (alias.name if isinstance(n, ast.Import) else n.module or "").split(".")[0]
        for n in ast.walk(tree)
        if isinstance(n, ast.Import | ast.ImportFrom)
        for alias in (n.names if isinstance(n, ast.Import) else [None])
    }
    assert imported <= {"__future__", "datetime", "enum", "typing"}
