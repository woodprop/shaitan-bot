"""The Bot API adapter: error classification, send, probe and construction (D-64, D-90, D-100).

No test touches the network: aiogram's own exception classes are constructed directly and the
``Bot`` is replaced by a small stub with the same async surface.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
from aiogram.client.telegram import PRODUCTION
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramEntityTooLarge,
    TelegramForbiddenError,
    TelegramMigrateToChat,
    TelegramNetworkError,
    TelegramNotFound,
    TelegramRetryAfter,
    TelegramServerError,
    TelegramUnauthorizedError,
)
from aiogram.methods import SendMessage
from pydantic import SecretStr

from shaitan.notify import telegram
from shaitan.notify.errors import (
    DestinationError,
    NotifyError,
    PermanentSendError,
    RetryAfter,
    TransientSendError,
)
from shaitan.notify.telegram import (
    DESTINATION_400_FRAGMENTS,
    BotSender,
    classify,
    make_bot,
    make_sender,
)

TOKEN = "123456789:" + "AbCdEfGhIjKlMnOpQrStUvWxYz-_0123456"
SECRET_TEXT = "Bad Request: SECRET-DESCRIPTION-TEXT"


def _method() -> SendMessage:
    return SendMessage(chat_id=1, text="x")


def _bad_request(message: str) -> TelegramBadRequest:
    return TelegramBadRequest(method=_method(), message=message)


def _api_error(
    cls: type[TelegramAPIError], message: str = SECRET_TEXT
) -> TelegramAPIError:
    return cls(method=_method(), message=message)


class StubSession:
    def __init__(self) -> None:
        self.closed = 0

    async def close(self) -> None:
        self.closed += 1


class StubBot:
    """The slice of ``aiogram.Bot`` the adapter uses."""

    def __init__(
        self, failure: BaseException | None = None, message_id: int = 4242
    ) -> None:
        self.failure = failure
        self.message_id = message_id
        self.send_calls: list[dict[str, Any]] = []
        self.get_me_calls = 0
        self.get_chat_calls: list[int] = []
        self.session = StubSession()

    async def send_message(self, **kwargs: Any) -> SimpleNamespace:
        self.send_calls.append(kwargs)
        if self.failure is not None:
            raise self.failure
        return SimpleNamespace(message_id=self.message_id)

    async def get_me(self) -> SimpleNamespace:
        self.get_me_calls += 1
        return SimpleNamespace(id=1)

    async def get_chat(self, chat_id: int) -> SimpleNamespace:
        self.get_chat_calls.append(chat_id)
        if self.failure is not None:
            raise self.failure
        return SimpleNamespace(id=chat_id)


# --- classification --------------------------------------------------------------------

CLASSIFY_CASES: list[tuple[str, BaseException, type[NotifyError], dict[str, Any]]] = [
    (
        "retry_after",
        TelegramRetryAfter(_method(), SECRET_TEXT, 7),
        RetryAfter,
        {"retry_after_s": 7.0},
    ),
    (
        "bad_request_chat_not_found",
        _bad_request("Bad Request: chat not found"),
        DestinationError,
        {"reason": "destination", "migrate_to": None},
    ),
    (
        "bad_request_cant_parse",
        _bad_request("Bad Request: can't parse entities: Unsupported start tag"),
        PermanentSendError,
        {"reason": "bad_request"},
    ),
    (
        "bad_request_too_long",
        _bad_request("Bad Request: message is too long"),
        PermanentSendError,
        {"reason": "bad_request"},
    ),
    (
        "unauthorized",
        _api_error(TelegramUnauthorizedError),
        DestinationError,
        {"reason": "unauthorized", "migrate_to": None},
    ),
    (
        "forbidden",
        _api_error(TelegramForbiddenError),
        DestinationError,
        {"reason": "forbidden", "migrate_to": None},
    ),
    (
        "not_found",
        _api_error(TelegramNotFound),
        DestinationError,
        {"reason": "not_found", "migrate_to": None},
    ),
    (
        "migrated",
        TelegramMigrateToChat(_method(), SECRET_TEXT, -1001234567890),
        DestinationError,
        {"reason": "migrated", "migrate_to": -1001234567890},
    ),
    (
        "entity_too_large",
        _api_error(TelegramEntityTooLarge),
        PermanentSendError,
        {"reason": "entity_too_large"},
    ),
    (
        "network",
        _api_error(TelegramNetworkError),
        TransientSendError,
        {"reason": "network", "ambiguous": True},
    ),
    (
        "server",
        _api_error(TelegramServerError),
        TransientSendError,
        {"reason": "server", "ambiguous": True},
    ),
    (
        "bare_api_error",
        _api_error(TelegramAPIError),
        TransientSendError,
        {"reason": "api", "ambiguous": True},
    ),
    (
        "timeout",
        TimeoutError("took too long"),
        TransientSendError,
        {"reason": "unknown", "ambiguous": True},
    ),
    (
        "runtime_error",
        RuntimeError("boom"),
        TransientSendError,
        {"reason": "unknown", "ambiguous": True},
    ),
]


@pytest.mark.parametrize(
    ("exc", "expected_type", "expected_attrs"),
    [case[1:] for case in CLASSIFY_CASES],
    ids=[case[0] for case in CLASSIFY_CASES],
)
def test_classify_table(exc, expected_type, expected_attrs):
    error = classify(exc)

    assert type(error) is expected_type
    for name, value in expected_attrs.items():
        assert getattr(error, name) == value


def test_classify_treats_asyncio_timeout_error_as_transient_and_ambiguous():
    error = classify(TimeoutError())

    assert isinstance(error, TransientSendError)
    assert error.ambiguous is True


@pytest.mark.parametrize("fragment", DESTINATION_400_FRAGMENTS)
def test_destination_fragments_match_case_insensitively(fragment):
    for message in (fragment.upper(), f"Bad Request: {fragment.title()} (extra)"):
        error = classify(_bad_request(message))

        assert isinstance(error, DestinationError), message
        assert error.reason == "destination"


def test_destination_fragments_are_lowercase_and_include_chat_not_found():
    assert "chat not found" in DESTINATION_400_FRAGMENTS
    assert all(fragment == fragment.lower() for fragment in DESTINATION_400_FRAGMENTS)


def test_entity_too_large_is_permanent_not_transient():
    error = classify(_api_error(TelegramEntityTooLarge))

    assert isinstance(error, PermanentSendError)
    assert not isinstance(error, TransientSendError)


def test_typed_errors_never_carry_message_text_or_token():
    leaky = f"{SECRET_TEXT} token={TOKEN}"
    exceptions = [
        TelegramRetryAfter(_method(), leaky, 3),
        TelegramMigrateToChat(_method(), leaky, -100999),
        _bad_request(leaky),
        _bad_request(f"chat not found {leaky}"),
        _api_error(TelegramUnauthorizedError, leaky),
        _api_error(TelegramForbiddenError, leaky),
        _api_error(TelegramNotFound, leaky),
        _api_error(TelegramEntityTooLarge, leaky),
        _api_error(TelegramNetworkError, leaky),
        _api_error(TelegramServerError, leaky),
        _api_error(TelegramAPIError, leaky),
        RuntimeError(leaky),
    ]
    for exc in exceptions:
        error = classify(exc)
        rendered = f"{error!s} {error!r} {error.args!r}"

        assert "SECRET-DESCRIPTION-TEXT" not in rendered, type(exc).__name__
        assert TOKEN not in rendered, type(exc).__name__
        assert TOKEN.split(":")[0] not in rendered, type(exc).__name__


# --- send ------------------------------------------------------------------------------


async def test_send_text_defaults_to_html_with_previews_disabled():
    bot = StubBot()

    await BotSender(bot).send_text(-1001, "<b>hi</b>")

    (call,) = bot.send_calls
    assert call["chat_id"] == -1001
    assert call["text"] == "<b>hi</b>"
    assert call["parse_mode"] == "HTML"
    assert call["link_preview_options"].is_disabled is True


async def test_send_text_plain_mode_sends_no_parse_mode():
    bot = StubBot()

    await BotSender(bot).send_text(-1001, "plain", parse_html=False)

    (call,) = bot.send_calls
    assert call["parse_mode"] is None


async def test_send_text_can_leave_previews_enabled():
    bot = StubBot()

    await BotSender(bot).send_text(-1001, "x", disable_preview=False)

    (call,) = bot.send_calls
    assert call["link_preview_options"] is None


async def test_send_text_returns_the_message_id():
    bot = StubBot(message_id=987)

    assert await BotSender(bot).send_text(-1001, "x") == 987


async def test_send_text_surfaces_the_classified_error():
    bot = StubBot(failure=TelegramRetryAfter(_method(), SECRET_TEXT, 11))

    with pytest.raises(RetryAfter) as caught:
        await BotSender(bot).send_text(-1001, "x")

    assert caught.value.retry_after_s == 11.0


async def test_send_text_error_has_no_chained_cause():
    bot = StubBot(failure=_bad_request(f"{SECRET_TEXT} {TOKEN}"))

    with pytest.raises(NotifyError) as caught:
        await BotSender(bot).send_text(-1001, "x")

    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    assert caught.value.__suppress_context__ is True


async def test_send_text_lets_cancellation_propagate():
    bot = StubBot(failure=asyncio.CancelledError())

    with pytest.raises(asyncio.CancelledError):
        await BotSender(bot).send_text(-1001, "x")


def test_sender_exposes_the_shared_bot():
    bot = StubBot()

    assert BotSender(bot).bot is bot


# --- probe -----------------------------------------------------------------------------


async def test_probe_checks_token_and_each_destination():
    bot = StubBot()

    await BotSender(bot).probe([-1001, -1002, 5])

    assert bot.get_me_calls == 1
    assert bot.get_chat_calls == [-1001, -1002, 5]
    assert bot.send_calls == []


async def test_probe_classifies_a_failing_destination():
    bot = StubBot(failure=_bad_request("Bad Request: chat not found"))

    with pytest.raises(DestinationError) as caught:
        await BotSender(bot).probe([-1001])

    assert caught.value.reason == "destination"
    assert caught.value.__cause__ is None
    assert bot.send_calls == []


# --- construction ----------------------------------------------------------------------


def test_make_bot_has_ten_second_timeout_and_default_api_server():
    bot = make_bot(TOKEN)

    assert bot.session.timeout == 10
    assert bot.session.api == PRODUCTION
    assert bot.session.api.base.startswith("https://api.telegram.org/")


def test_make_bot_accepts_a_custom_timeout_but_no_api_server():
    bot = make_bot(TOKEN, timeout_s=3)

    assert bot.session.timeout == 3
    assert bot.session.api == PRODUCTION


def test_make_sender_reads_the_secret_token():
    settings = SimpleNamespace(admin_bot_token=SecretStr(TOKEN))

    sender = make_sender(settings)

    assert isinstance(sender, BotSender)
    assert sender.bot.id == int(TOKEN.split(":")[0])


async def test_aclose_closes_the_session():
    bot = StubBot()

    await BotSender(bot).aclose()

    assert bot.session.closed == 1


def test_sender_names_are_reexported_from_telegram():
    from shaitan.notify import errors

    for name in (
        "Sender",
        "NotifyError",
        "RetryAfter",
        "TransientSendError",
        "PermanentSendError",
        "DestinationError",
    ):
        assert getattr(telegram, name) is getattr(errors, name)
        assert name in telegram.__all__
