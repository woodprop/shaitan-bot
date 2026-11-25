"""Configuration edge cases (SESS-04): names only, never values."""

from __future__ import annotations

from pathlib import Path

import pytest

from shaitan.config import ConfigError, Settings, StateSettings, load_settings

SECRET = "s3cr3t-value-123"


def test_all_missing_names_both_in_field_order(clean_env):
    with pytest.raises(ConfigError) as info:
        load_settings(env_file=None)
    assert info.value.missing == ["TG_API_ID", "TG_API_HASH"]
    assert info.value.invalid == []
    message = str(info.value)
    assert message.startswith(
        "Missing required environment value(s): TG_API_ID, TG_API_HASH."
    )
    assert "TG_API_ID" in message
    assert "TG_API_HASH" in message


def test_blank_value_counts_as_missing(clean_env):
    clean_env.setenv("TG_API_ID", "12345")
    clean_env.setenv("TG_API_HASH", "")
    with pytest.raises(ConfigError) as info:
        load_settings(env_file=None)
    assert info.value.missing == ["TG_API_HASH"]
    assert "TG_API_HASH" in str(info.value)
    assert "TG_API_ID" not in str(info.value)


def test_non_integer_api_id_is_named_but_not_echoed(clean_env):
    clean_env.setenv("TG_API_ID", "not-a-number")
    clean_env.setenv("TG_API_HASH", "0123456789abcdef")
    with pytest.raises(ConfigError) as info:
        load_settings(env_file=None)
    assert info.value.invalid == ["TG_API_ID"]
    assert info.value.missing == []
    assert "TG_API_ID" in str(info.value)
    assert "not-a-number" not in str(info.value)
    assert "not-a-number" not in repr(info.value)


def test_secret_never_leaks_into_error_or_repr(clean_env, settings_factory):
    clean_env.setenv("TG_API_ID", "not-a-number")
    clean_env.setenv("TG_API_HASH", SECRET)
    with pytest.raises(ConfigError) as info:
        load_settings(env_file=None)
    assert SECRET not in str(info.value)
    assert SECRET not in repr(info.value)

    settings = settings_factory(tg_api_hash=SECRET)
    assert settings.tg_api_hash.get_secret_value() == SECRET
    assert SECRET not in repr(settings)
    assert SECRET not in str(settings)


def test_phone_required_only_on_request(clean_env):
    clean_env.setenv("TG_API_ID", "12345")
    clean_env.setenv("TG_API_HASH", "0123456789abcdef")

    assert load_settings(env_file=None).tg_account_phone is None

    with pytest.raises(ConfigError) as info:
        load_settings(require_phone=True, env_file=None)
    assert info.value.missing == ["TG_ACCOUNT_PHONE"]
    assert "TG_ACCOUNT_PHONE" in str(info.value)

    clean_env.setenv("TG_ACCOUNT_PHONE", "+10000000000")
    assert (
        load_settings(require_phone=True, env_file=None).tg_account_phone
        == "+10000000000"
    )


def test_log_level_is_normalized_and_validated(clean_env):
    clean_env.setenv("TG_API_ID", "12345")
    clean_env.setenv("TG_API_HASH", "0123456789abcdef")

    assert load_settings(env_file=None).log_level == "INFO"

    clean_env.setenv("LOG_LEVEL", "debug")
    assert load_settings(env_file=None).log_level == "DEBUG"

    clean_env.setenv("LOG_LEVEL", "LOUD")
    with pytest.raises(ConfigError) as info:
        load_settings(env_file=None)
    assert info.value.invalid == ["LOG_LEVEL"]
    assert "LOG_LEVEL" in str(info.value)
    assert "LOUD" not in str(info.value)


def test_env_file_is_read_and_process_env_wins(clean_env, tmp_path):
    env_file = tmp_path / "test.env"
    env_file.write_text(
        "TG_API_ID=111\nTG_API_HASH=from-file\nLOG_LEVEL=WARNING\n", encoding="utf-8"
    )

    settings = load_settings(env_file=str(env_file))
    assert settings.tg_api_id == 111
    assert settings.tg_api_hash.get_secret_value() == "from-file"
    assert settings.log_level == "WARNING"

    clean_env.setenv("TG_API_ID", "222")
    assert load_settings(env_file=str(env_file)).tg_api_id == 222


def test_blank_env_file_value_counts_as_missing(clean_env, tmp_path):
    # A copied .env.example has empty TG_API_ID= / TG_API_HASH= lines.
    env_file = tmp_path / "copied.env"
    env_file.write_text(
        "TG_API_ID=\nTG_API_HASH=\nTG_ACCOUNT_PHONE=\n", encoding="utf-8"
    )
    with pytest.raises(ConfigError) as info:
        load_settings(env_file=str(env_file))
    assert info.value.missing == ["TG_API_ID", "TG_API_HASH"]


def test_state_settings_needs_no_credentials(clean_env, tmp_path):
    settings = StateSettings(_env_file=None, state_dir=tmp_path)
    assert settings.db_path == tmp_path / "shaitan.db"
    assert settings.lock_path == tmp_path / "shaitan.lock"
    assert settings.session_path == tmp_path / "shaitan"
    assert settings.session_path.suffix == ""


def test_state_dir_from_env_and_default(clean_env, tmp_path):
    assert StateSettings(_env_file=None).state_dir == Path("var")

    clean_env.setenv("STATE_DIR", str(tmp_path))
    settings = StateSettings(_env_file=None)
    assert settings.state_dir == tmp_path
    assert settings.db_path == tmp_path / "shaitan.db"


def test_settings_extends_state_settings(settings_factory, tmp_path):
    settings = settings_factory()
    assert isinstance(settings, StateSettings)
    assert isinstance(settings, Settings)
    assert settings.db_path.parent == tmp_path / "state"
