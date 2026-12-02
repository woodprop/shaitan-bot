"""Configuration edge cases (SESS-04): names only, never values."""

from __future__ import annotations

from pathlib import Path

import pytest
from conftest import TEST_BOT_TOKEN, TEST_LEADS_CHAT_ID
from pydantic import ValidationError

from shaitan.config import ConfigError, Settings, StateSettings, load_settings

SECRET = "s3cr3t-value-123"


def test_all_missing_names_every_required_value_in_field_order(clean_env):
    with pytest.raises(ConfigError) as info:
        load_settings(env_file=None)
    assert info.value.missing == [
        "TG_API_ID",
        "TG_API_HASH",
        "ADMIN_BOT_TOKEN",
        "NOTIFY_LEADS_CHAT_ID",
    ]
    assert info.value.invalid == []
    message = str(info.value)
    assert message.startswith(
        "Missing required environment value(s): TG_API_ID, TG_API_HASH, "
        "ADMIN_BOT_TOKEN, NOTIFY_LEADS_CHAT_ID."
    )


def test_blank_value_counts_as_missing(service_env):
    service_env.setenv("TG_API_HASH", "")
    with pytest.raises(ConfigError) as info:
        load_settings(env_file=None)
    assert info.value.missing == ["TG_API_HASH"]
    assert "TG_API_HASH" in str(info.value)
    assert "TG_API_ID" not in str(info.value)


def test_non_integer_api_id_is_named_but_not_echoed(service_env):
    service_env.setenv("TG_API_ID", "not-a-number")
    with pytest.raises(ConfigError) as info:
        load_settings(env_file=None)
    assert info.value.invalid == ["TG_API_ID"]
    assert info.value.missing == []
    assert "TG_API_ID" in str(info.value)
    assert "not-a-number" not in str(info.value)
    assert "not-a-number" not in repr(info.value)


def test_secret_never_leaks_into_error_or_repr(service_env, settings_factory):
    service_env.setenv("TG_API_ID", "not-a-number")
    service_env.setenv("TG_API_HASH", SECRET)
    with pytest.raises(ConfigError) as info:
        load_settings(env_file=None)
    assert SECRET not in str(info.value)
    assert SECRET not in repr(info.value)

    settings = settings_factory(tg_api_hash=SECRET)
    assert settings.tg_api_hash.get_secret_value() == SECRET
    assert SECRET not in repr(settings)
    assert SECRET not in str(settings)

    # The bot token is a secret too: never in a repr, str or ConfigError (T-04-09).
    assert settings.admin_bot_token.get_secret_value() == TEST_BOT_TOKEN
    assert TEST_BOT_TOKEN not in repr(settings)
    assert TEST_BOT_TOKEN not in str(settings)
    bad_token = TEST_BOT_TOKEN + " bad"
    service_env.setenv("ADMIN_BOT_TOKEN", bad_token)
    with pytest.raises(ConfigError) as bad:
        load_settings(env_file=None)
    assert "ADMIN_BOT_TOKEN" in bad.value.invalid
    assert TEST_BOT_TOKEN not in str(bad.value)
    assert TEST_BOT_TOKEN not in repr(bad.value)


def test_phone_required_only_on_request(service_env):
    clean_env = service_env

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


def test_log_level_is_normalized_and_validated(service_env):
    clean_env = service_env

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
        "TG_API_ID=111\nTG_API_HASH=from-file\n"
        f"ADMIN_BOT_TOKEN={TEST_BOT_TOKEN}\nNOTIFY_LEADS_CHAT_ID={TEST_LEADS_CHAT_ID}\n"
        "LOG_LEVEL=WARNING\n",
        encoding="utf-8",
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
        "TG_API_ID=\nTG_API_HASH=\nADMIN_BOT_TOKEN=\nNOTIFY_LEADS_CHAT_ID=\n"
        "NOTIFY_ADMIN_CHAT_ID=\nTG_ACCOUNT_PHONE=\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError) as info:
        load_settings(env_file=str(env_file))
    assert info.value.missing == [
        "TG_API_ID",
        "TG_API_HASH",
        "ADMIN_BOT_TOKEN",
        "NOTIFY_LEADS_CHAT_ID",
    ]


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
    clean_env.setenv("ADMIN_BOT_TOKEN", TEST_BOT_TOKEN)
    clean_env.setenv("NOTIFY_LEADS_CHAT_ID", str(TEST_LEADS_CHAT_ID))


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


# --- Phase 4 notifier, heartbeat and digest knobs (D-85, D-88, D-95) ------------------

# (environment variable, attribute, default, lowest valid value)
PHASE4_KNOBS = (
    ("NOTIFY_BURST_MAX_CARDS", "notify_burst_max_cards", 5, 1),
    ("NOTIFY_BURST_WINDOW_S", "notify_burst_window_s", 60, 1),
    ("NOTIFY_BURST_SUMMARY_LINES", "notify_burst_summary_lines", 20, 1),
    ("NOTIFY_POLL_INTERVAL_S", "notify_poll_interval_s", 15, 1),
    ("NOTIFY_BACKOFF_MAX_S", "notify_backoff_max_s", 300, 5),
    ("NOTIFY_LATE_AFTER_S", "notify_late_after_s", 300, 0),
    ("NOTIFY_CHAT_MAX_PER_MIN", "notify_chat_max_per_min", 20, 1),
    ("NOTIFY_CHAT_BURST", "notify_chat_burst", 5, 1),
    ("NOTIFY_ALERT_MAX_ATTEMPTS", "notify_alert_max_attempts", 10, 1),
    ("HEARTBEAT_SILENCE_DEFAULT_S", "heartbeat_silence_default_s", 21_600, 60),
    ("HEARTBEAT_CHECK_INTERVAL_S", "heartbeat_check_interval_s", 300, 10),
    ("HEARTBEAT_DEAF_AFTER_S", "heartbeat_deaf_after_s", 1800, 60),
    ("HEARTBEAT_PROBE_INTERVAL_S", "heartbeat_probe_interval_s", 120, 10),
)


def test_phase4_knob_defaults_without_credentials(clean_env):
    settings = StateSettings(_env_file=None)
    for _, attribute, default, _ in PHASE4_KNOBS:
        assert getattr(settings, attribute) == default, attribute
    assert settings.digest_time == "09:00"
    assert settings.display_tz == "Europe/Moscow"


@pytest.mark.parametrize(("variable", "attribute", "default", "lowest"), PHASE4_KNOBS)
def test_phase4_knob_minimum_accepted_and_below_rejected(
    clean_env, variable, attribute, default, lowest
):
    _credentials(clean_env)
    clean_env.setenv(variable, str(lowest))
    assert getattr(load_settings(env_file=None), attribute) == lowest

    below = str(lowest - 1)
    clean_env.setenv(variable, below)
    with pytest.raises(ConfigError) as info:
        load_settings(env_file=None)
    assert info.value.invalid == [variable]
    assert variable in str(info.value)
    assert below not in str(info.value).replace(variable, "")


@pytest.mark.parametrize(("variable", "attribute", "default", "lowest"), PHASE4_KNOBS)
def test_phase4_knob_env_override(clean_env, variable, attribute, default, lowest):
    _credentials(clean_env)
    clean_env.setenv(variable, "98765")
    assert getattr(StateSettings(_env_file=None), attribute) == 98765
    assert getattr(load_settings(env_file=None), attribute) == 98765


@pytest.fixture
def dirty_phase4_env(monkeypatch):
    """Simulate a developer shell exporting Phase 4 variables; request it before ``clean_env``."""
    for variable, _, _, _ in PHASE4_KNOBS:
        monkeypatch.setenv(variable, "99999")
    monkeypatch.setenv("DIGEST_TIME", "03:33")
    monkeypatch.setenv("DISPLAY_TZ", "UTC")
    monkeypatch.setenv("ADMIN_BOT_TOKEN", TEST_BOT_TOKEN)
    monkeypatch.setenv("NOTIFY_LEADS_CHAT_ID", "-1005550000003")
    monkeypatch.setenv("NOTIFY_ADMIN_CHAT_ID", "-1005550000004")


def test_phase4_clean_env_scrubs_variables_from_the_shell(dirty_phase4_env, clean_env):
    settings = StateSettings(_env_file=None)
    for _, attribute, default, _ in PHASE4_KNOBS:
        assert getattr(settings, attribute) == default, attribute
    assert settings.digest_time == "09:00"
    assert settings.display_tz == "Europe/Moscow"
    with pytest.raises(ConfigError) as info:
        load_settings(env_file=None)
    assert "ADMIN_BOT_TOKEN" in info.value.missing
    assert "NOTIFY_LEADS_CHAT_ID" in info.value.missing


@pytest.mark.parametrize("good", ["00:00", "09:00", "23:59", "12:30"])
def test_digest_time_accepts_valid_times(clean_env, good):
    assert StateSettings(_env_file=None, digest_time=good).digest_time == good


@pytest.mark.parametrize("bad", ["9:00", "24:00", "09:60", "abc", "09:0", "09-00"])
def test_digest_time_validation(clean_env, bad):
    _credentials(clean_env)
    clean_env.setenv("DIGEST_TIME", bad)
    with pytest.raises(ConfigError) as info:
        load_settings(env_file=None)
    assert info.value.invalid == ["DIGEST_TIME"]
    assert "DIGEST_TIME" in str(info.value)
    assert bad not in str(info.value).replace("DIGEST_TIME", "")


def test_digest_time_empty_string_is_rejected_when_passed_directly(clean_env):
    with pytest.raises(ValidationError):
        StateSettings(_env_file=None, digest_time="")


@pytest.mark.parametrize("good", ["Europe/Moscow", "UTC", "Asia/Yekaterinburg"])
def test_display_tz_accepts_known_zones(clean_env, good):
    assert StateSettings(_env_file=None, display_tz=good).display_tz == good


@pytest.mark.parametrize("bad", ["Mars/Olympus-Mons", "../../etc/passwd", "no such zone"])
def test_display_tz_validation(clean_env, bad):
    _credentials(clean_env)
    clean_env.setenv("DISPLAY_TZ", bad)
    with pytest.raises(ConfigError) as info:
        load_settings(env_file=None)
    assert info.value.invalid == ["DISPLAY_TZ"]
    assert "DISPLAY_TZ" in str(info.value)
    assert bad not in str(info.value).replace("DISPLAY_TZ", "")


@pytest.mark.parametrize(
    "bad", ["abcdef", "123456", "123456:", ":ABC", "12 34:ABC", "123456:AB CD", "12:AB!"]
)
def test_bot_token_shape_and_secrecy(service_env, bad):
    service_env.setenv("ADMIN_BOT_TOKEN", bad)
    with pytest.raises(ConfigError) as info:
        load_settings(env_file=None)
    assert info.value.invalid == ["ADMIN_BOT_TOKEN"]
    assert "ADMIN_BOT_TOKEN" in str(info.value)
    assert bad not in str(info.value).replace("ADMIN_BOT_TOKEN", "")
    assert bad not in repr(info.value)


def test_valid_bot_token_is_loaded_and_never_shown(service_env):
    settings = load_settings(env_file=None)
    assert settings.admin_bot_token.get_secret_value() == TEST_BOT_TOKEN
    assert TEST_BOT_TOKEN not in repr(settings)
    assert TEST_BOT_TOKEN not in str(settings)
    assert TEST_BOT_TOKEN not in repr(settings.admin_bot_token)


def test_leads_chat_id_must_be_nonzero(service_env):
    service_env.setenv("NOTIFY_LEADS_CHAT_ID", "0")
    with pytest.raises(ConfigError) as info:
        load_settings(env_file=None)
    assert info.value.invalid == ["NOTIFY_LEADS_CHAT_ID"]

    service_env.setenv("NOTIFY_LEADS_CHAT_ID", str(TEST_LEADS_CHAT_ID))
    service_env.setenv("NOTIFY_ADMIN_CHAT_ID", "0")
    with pytest.raises(ConfigError) as info:
        load_settings(env_file=None)
    assert info.value.invalid == ["NOTIFY_ADMIN_CHAT_ID"]


def test_effective_admin_chat_id_falls_back_to_the_leads_chat(service_env):
    unset = load_settings(env_file=None)
    assert unset.notify_admin_chat_id is None
    assert unset.effective_admin_chat_id == TEST_LEADS_CHAT_ID

    service_env.setenv("NOTIFY_ADMIN_CHAT_ID", "-1009990000002")
    configured = load_settings(env_file=None)
    assert configured.notify_admin_chat_id == -1009990000002
    assert configured.effective_admin_chat_id == -1009990000002

    # A blank value counts as unset (a copied .env.example), so the fallback still holds.
    service_env.setenv("NOTIFY_ADMIN_CHAT_ID", "")
    assert load_settings(env_file=None).effective_admin_chat_id == TEST_LEADS_CHAT_ID


def test_knobs_are_not_required_on_the_credential_free_state_settings(clean_env):
    settings = StateSettings(_env_file=None)
    assert not hasattr(settings, "admin_bot_token")
    assert not hasattr(settings, "notify_leads_chat_id")
    assert settings.heartbeat_probe_interval_s == 120
    assert settings.notify_chat_burst == 5
