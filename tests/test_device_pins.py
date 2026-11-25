"""Golden test for the pinned client identity (SESS-05, D-11, D-12, D-13) and make_client.

The literals below are written out on purpose, duplicating ``shaitan.config``: an
accidental edit of either side must fail this file. The values were chosen once (plan
01-03 Task 1, option ``desktop-7-4-6``) and are pinned forever.
"""

from __future__ import annotations

import inspect

from shaitan import config, session
from shaitan.config import Settings
from shaitan.session import ensure_state_dir, make_client, session_file

GOLDEN_DEVICE_MODEL = "Desktop"
GOLDEN_SYSTEM_VERSION = "Windows 10"
GOLDEN_APP_VERSION = "7.4.6 x64"
GOLDEN_LANG_CODE = "ru"
GOLDEN_SYSTEM_LANG_CODE = "ru"


def test_pinned_identity_constants_are_golden():
    assert config.DEVICE_MODEL == "Desktop"
    assert config.SYSTEM_VERSION == "Windows 10"
    assert config.APP_VERSION == "7.4.6 x64"
    assert config.LANG_CODE == "ru"
    assert config.SYSTEM_LANG_CODE == "ru"


def test_device_summary_shows_all_five_values():
    summary = config.device_summary()
    for value in (
        GOLDEN_DEVICE_MODEL,
        GOLDEN_SYSTEM_VERSION,
        GOLDEN_APP_VERSION,
        GOLDEN_LANG_CODE,
        GOLDEN_SYSTEM_LANG_CODE,
    ):
        assert value in summary


def test_identity_is_not_environment_configurable(clean_env, tmp_path):
    clean_env.setenv("APP_VERSION", "9.9.9 x64")
    clean_env.setenv("DEVICE_MODEL", "Other")
    assert "app_version" not in Settings.model_fields
    assert "device_model" not in Settings.model_fields
    assert config.APP_VERSION == GOLDEN_APP_VERSION
    assert config.DEVICE_MODEL == GOLDEN_DEVICE_MODEL


def test_make_client_passes_exactly_the_pinned_arguments(settings_factory, monkeypatch):
    calls: list[tuple[tuple, dict]] = []

    def spy(*args, **kwargs):
        calls.append((args, kwargs))
        return object()

    monkeypatch.setattr(session, "TelegramClient", spy)
    settings = settings_factory()

    make_client(settings)

    assert len(calls) == 1
    args, kwargs = calls[0]
    assert args == (str(settings.session_path), 12345, "0123456789abcdef")
    assert kwargs == {
        "device_model": GOLDEN_DEVICE_MODEL,
        "system_version": GOLDEN_SYSTEM_VERSION,
        "app_version": GOLDEN_APP_VERSION,
        "lang_code": GOLDEN_LANG_CODE,
        "system_lang_code": GOLDEN_SYSTEM_LANG_CODE,
        "sequential_updates": True,
        "catch_up": False,
        "flood_sleep_threshold": 60,
    }


def test_catch_up_cannot_be_changed(settings_factory, monkeypatch):
    # D-02: no parameter, setting or flag turns catch-up on.
    assert list(inspect.signature(make_client).parameters) == ["settings"]
    assert "catch_up" not in Settings.model_fields

    seen: list[dict] = []
    monkeypatch.setattr(
        session, "TelegramClient", lambda *a, **kw: seen.append(kw) or object()
    )
    make_client(settings_factory())
    assert seen[0]["catch_up"] is False


def test_session_file_appends_suffix(settings_factory):
    settings = settings_factory()
    assert session_file(settings).name == "shaitan.session"
    assert session_file(settings).parent == settings.state_dir


async def test_real_client_carries_the_pinned_identity(settings_factory):
    settings = settings_factory()
    ensure_state_dir(settings.state_dir)

    client = make_client(settings)
    try:
        assert client.session.filename.endswith("shaitan.session")
        # Telethon 1.46.0 stores the init request on the client (verified in the wheel).
        init = client._init_request
        assert init.device_model == GOLDEN_DEVICE_MODEL
        assert init.system_version == GOLDEN_SYSTEM_VERSION
        assert init.app_version == GOLDEN_APP_VERSION
        assert init.lang_code == GOLDEN_LANG_CODE
        assert init.system_lang_code == GOLDEN_SYSTEM_LANG_CODE
        assert client._sequential_updates is True
        assert client._catch_up is False
    finally:
        client.session.close()

