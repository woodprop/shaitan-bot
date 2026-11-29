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
    assert settings.spool_path == tmp_path / "ingest.spool"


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
    assert settings.spool_path == settings.state_dir / "ingest.spool"


# --- rule-engine knobs (D-18, D-21 items 1 and 2) -------------------------------------

RULES_KNOBS = (
    ("RULES_MIN_KW_LEN", "rules_min_kw_len", 3),
    ("RULES_MAX_REGEX_LEN", "rules_max_regex_len", 200),
    ("RULES_MAX_TEXT_LEN", "rules_max_text_len", 4096),
)


def _credentials(clean_env) -> None:
    clean_env.setenv("TG_API_ID", "12345")
    clean_env.setenv("TG_API_HASH", "0123456789abcdef")


def test_rules_knob_defaults_on_state_settings_and_settings(
    clean_env, settings_factory
):
    state = StateSettings(_env_file=None)
    full = settings_factory()
    for _, attribute, default in RULES_KNOBS:
        assert getattr(state, attribute) == default
        assert getattr(full, attribute) == default


def test_rules_knobs_exist_without_credentials(clean_env):
    settings = StateSettings(_env_file=None)
    assert (
        settings.rules_min_kw_len,
        settings.rules_max_regex_len,
        settings.rules_max_text_len,
    ) == (3, 200, 4096)


@pytest.mark.parametrize(("variable", "attribute", "default"), RULES_KNOBS)
def test_rules_knob_env_override(clean_env, variable, attribute, default):
    _credentials(clean_env)
    clean_env.setenv(variable, "17")
    assert getattr(StateSettings(_env_file=None), attribute) == 17
    assert getattr(load_settings(env_file=None), attribute) == 17


@pytest.mark.parametrize(("variable", "attribute", "default"), RULES_KNOBS)
@pytest.mark.parametrize("bad", ["0", "-98765", "abc98765", "3.5"])
def test_rules_knob_invalid_value_is_named_but_not_echoed(
    clean_env, variable, attribute, default, bad
):
    _credentials(clean_env)
    clean_env.setenv(variable, bad)
    with pytest.raises(ConfigError) as info:
        load_settings(env_file=None)
    assert info.value.invalid == [variable]
    assert variable in str(info.value)
    assert bad not in str(info.value).replace(variable, "")


def test_rules_min_kw_len_default_matches_the_grammar_default():
    from shaitan.rules.grammar import DEFAULT_MIN_KW_LEN

    assert StateSettings(_env_file=None).rules_min_kw_len == DEFAULT_MIN_KW_LEN


def test_rules_knob_default_matches_the_regex_lint_default():
    from shaitan.rules.regex_lint import DEFAULT_MAX_REGEX_LEN

    assert StateSettings(_env_file=None).rules_max_regex_len == DEFAULT_MAX_REGEX_LEN


@pytest.fixture
def dirty_rules_env(monkeypatch):
    """Simulate a developer shell that exports rule knobs; request it before ``clean_env``."""
    for variable, _, _ in RULES_KNOBS:
        monkeypatch.setenv(variable, "99")


def test_clean_env_scrubs_rules_variables_from_the_shell(dirty_rules_env, clean_env):
    settings = StateSettings(_env_file=None)
    assert (
        settings.rules_min_kw_len,
        settings.rules_max_regex_len,
        settings.rules_max_text_len,
    ) == (3, 200, 4096)


# --- ingest-to-lead knobs (D-41, D-58) -------------------------------------------------

# (environment variable, attribute, default, lowest valid value)
LEAD_KNOBS = (
    ("INGEST_MAX_MESSAGE_AGE_S", "ingest_max_message_age_s", 600, 1),
    ("DEDUP_WINDOW_S", "dedup_window_s", 86_400, 60),
    ("RAW_TEXT_RETENTION_DAYS", "raw_text_retention_days", 30, 1),
    ("RAW_TEXT_PURGE_INTERVAL_S", "raw_text_purge_interval_s", 21_600, 60),
    ("INGEST_QUEUE_WARN_DEPTH", "ingest_queue_warn_depth", 1000, 1),
)


def test_lead_knob_defaults_on_state_settings_and_settings(
    clean_env, settings_factory
):
    state = StateSettings(_env_file=None)
    full = settings_factory()
    for _, attribute, default, _ in LEAD_KNOBS:
        assert getattr(state, attribute) == default
        assert getattr(full, attribute) == default


@pytest.mark.parametrize(("variable", "attribute", "default", "lowest"), LEAD_KNOBS)
def test_lead_knob_env_override(clean_env, variable, attribute, default, lowest):
    _credentials(clean_env)
    clean_env.setenv(variable, "12345")
    assert getattr(StateSettings(_env_file=None), attribute) == 12345
    assert getattr(load_settings(env_file=None), attribute) == 12345


@pytest.mark.parametrize(("variable", "attribute", "default", "lowest"), LEAD_KNOBS)
def test_lead_knob_lowest_valid_value_is_accepted(
    clean_env, variable, attribute, default, lowest
):
    _credentials(clean_env)
    clean_env.setenv(variable, str(lowest))
    assert getattr(load_settings(env_file=None), attribute) == lowest


@pytest.mark.parametrize(("variable", "attribute", "default", "lowest"), LEAD_KNOBS)
def test_lead_knob_value_below_the_bound_is_refused_by_name(
    clean_env, variable, attribute, default, lowest
):
    _credentials(clean_env)
    below = str(lowest - 1)
    clean_env.setenv(variable, below)
    with pytest.raises(ConfigError) as info:
        load_settings(env_file=None)
    assert info.value.invalid == [variable]
    assert variable in str(info.value)
    assert below not in str(info.value).replace(variable, "")


@pytest.mark.parametrize(("variable", "attribute", "default", "lowest"), LEAD_KNOBS)
@pytest.mark.parametrize("bad", ["-98765", "abc98765", "3.5"])
def test_lead_knob_invalid_value_is_named_but_not_echoed(
    clean_env, variable, attribute, default, lowest, bad
):
    _credentials(clean_env)
    clean_env.setenv(variable, bad)
    with pytest.raises(ConfigError) as info:
        load_settings(env_file=None)
    assert info.value.invalid == [variable]
    assert bad not in str(info.value).replace(variable, "")


def test_lead_knob_old_age_variable_name_has_no_effect(clean_env):
    _credentials(clean_env)
    clean_env.setenv("MAX_MESSAGE_AGE_S", "5")
    assert load_settings(env_file=None).ingest_max_message_age_s == 600


@pytest.fixture
def dirty_lead_env(monkeypatch):
    """Simulate a developer shell that exports lead knobs; request it before ``clean_env``."""
    for variable, _, _, _ in LEAD_KNOBS:
        monkeypatch.setenv(variable, "99999")


def test_lead_knob_clean_env_scrubs_variables_from_the_shell(dirty_lead_env, clean_env):
    settings = StateSettings(_env_file=None)
    for _, attribute, default, _ in LEAD_KNOBS:
        assert getattr(settings, attribute) == default
