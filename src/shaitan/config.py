"""Typed, fail-fast configuration (SESS-04).

Two layers:

* :class:`StateSettings` carries only the state directory and the paths derived from it
  (D-06). It holds no credential, so tools that only touch local state (the allowlist
  CLI) can load it without Telegram credentials.
* :class:`Settings` adds the Telegram credentials and the log level.

:func:`load_settings` turns a pydantic ``ValidationError`` into a :class:`ConfigError`
whose text names environment variables only. It is built from the error location and
message, never from the error ``input``, so a secret value cannot leak into it.
"""

from __future__ import annotations

import logging
from pathlib import Path

from pydantic import Field, SecretStr, ValidationError, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from shaitan.db import DB_FILENAME

LOCK_FILENAME = "shaitan.lock"
# Crash spool of accepted-but-uncommitted messages (D-54).
SPOOL_FILENAME = "ingest.spool"
# Telethon appends ".session" itself, so the session path carries no suffix.
SESSION_BASENAME = "shaitan"

# Client identity sent to Telegram in every init request (SESS-05).
#
# PINNED FOREVER (D-11, D-13). Telegram binds these strings to the account's session
# metadata; rotating them later shows up as a new client and can look like a session
# takeover. Never edit them to track Telegram Desktop releases. They are plain module
# constants on purpose: not Settings fields and never read from the environment (D-12).
# tests/test_device_pins.py repeats the same literals so an accidental edit fails.
DEVICE_MODEL = "Desktop"
SYSTEM_VERSION = "Windows 10"
APP_VERSION = "7.4.6 x64"
LANG_CODE = "ru"
SYSTEM_LANG_CODE = "ru"


def device_summary() -> str:
    """The pinned identity as one display line (never contains a secret)."""
    return (
        f"device_model={DEVICE_MODEL!r} system_version={SYSTEM_VERSION!r} "
        f"app_version={APP_VERSION!r} lang_code={LANG_CODE!r} "
        f"system_lang_code={SYSTEM_LANG_CODE!r}"
    )


class StateSettings(BaseSettings):
    """Where local state lives. Credential-free by design."""

    # env_ignore_empty: ``TG_API_HASH=`` (e.g. a copied .env.example) counts as unset.
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_ignore_empty=True,
        extra="ignore",
    )

    # Dev default ./var; production sets /var/lib/shaitan-bot via the systemd unit (D-06).
    state_dir: Path = Path("var")

    # Rule-engine knobs. They live here, not on Settings, so the credential-free rules
    # CLI can load them. shaitan.rules never imports this module, so the defaults are
    # duplicated there on purpose and tied together by tests. Every consumer must read
    # the configured value and must not fall back to a module default in production.
    #
    # Minimum normalized length of a keyword or stop-word stem (D-18). Consumers: the
    # CLI save path, through validate_keyword and validate_stopword.
    rules_min_kw_len: int = Field(default=3, ge=1)
    # Maximum regex pattern length (D-21 item 2). Consumers: the CLI save path through
    # lint_regex, and the loader through make_sqlite_loader and build_ruleset.
    rules_max_regex_len: int = Field(default=200, ge=1)
    # Cap on the normalized message text that regexes run on (D-21 item 1). Consumer: the Engine
    # composition root, as Engine(..., max_text_len=...).
    rules_max_text_len: int = Field(default=4096, ge=1)

    # Ingest-to-lead pipeline knobs (D-41). The env name is the upper-cased field name;
    # there is deliberately no alias for the old MAX_MESSAGE_AGE_S name (D-58).
    #
    # Messages older than this many seconds are dropped by the hygiene gate (D-56).
    # Consumer: the NewMessage handler's too_old check.
    ingest_max_message_age_s: int = Field(default=600, ge=1)
    # Length of the per-(niche, sender) dedup window in seconds (DEDUP-01). Consumer: the
    # worker, which turns it into the ``cutoff`` passed to ``accept_match``.
    dedup_window_s: int = Field(default=86_400, ge=60)
    # Days a lead keeps its verbatim message text before the purge blanks it (D-39).
    # Consumer: the raw-text purge loop.
    raw_text_retention_days: int = Field(default=30, ge=1)
    # Seconds between purge passes (D-39). Consumer: the raw-text purge loop.
    raw_text_purge_interval_s: int = Field(default=21_600, ge=60)
    # Queue depth at which the service logs a backlog warning. Consumer: the ingest queue
    # monitor in the composition root.
    ingest_queue_warn_depth: int = Field(default=1000, ge=1)

    @property
    def db_path(self) -> Path:
        return self.state_dir / DB_FILENAME

    @property
    def lock_path(self) -> Path:
        return self.state_dir / LOCK_FILENAME

    @property
    def session_path(self) -> Path:
        return self.state_dir / SESSION_BASENAME

    @property
    def spool_path(self) -> Path:
        return self.state_dir / SPOOL_FILENAME


class Settings(StateSettings):
    """Full service configuration."""

    tg_api_id: int
    tg_api_hash: SecretStr
    # Needed only by login.py, never by the service.
    tg_account_phone: str | None = None
    log_level: str = "INFO"

    @field_validator("log_level")
    @classmethod
    def _check_log_level(cls, value: str) -> str:
        name = value.strip().upper()
        if name not in logging.getLevelNamesMapping():
            # Deliberately does not echo the value.
            raise ValueError(
                "must be a standard logging level name such as INFO or DEBUG"
            )
        return name


class ConfigError(Exception):
    """Configuration is missing or invalid. The text never contains a value."""

    def __init__(
        self,
        message: str,
        *,
        missing: list[str] | None = None,
        invalid: list[str] | None = None,
    ) -> None:
        super().__init__(message)
        self.missing: list[str] = list(missing or [])
        self.invalid: list[str] = list(invalid or [])


def _env_name(field_name: str) -> str:
    return field_name.upper()


def load_settings(
    *, require_phone: bool = False, env_file: str | None = ".env"
) -> Settings:
    """Load :class:`Settings` or raise :class:`ConfigError` naming every bad variable."""
    try:
        settings = Settings(_env_file=env_file)
    except ValidationError as exc:
        missing: list[str] = []
        invalid: list[str] = []
        details: list[str] = []
        # include_input=False: the offending value must never reach a message (Pitfall 12).
        for err in exc.errors(
            include_input=False, include_url=False, include_context=False
        ):
            loc = err.get("loc") or ()
            name = _env_name(str(loc[0])) if loc else "settings"
            if err["type"] == "missing":
                if name not in missing:
                    missing.append(name)
            elif name not in invalid:
                invalid.append(name)
                details.append(f"{name} ({err['msg']})")
        parts: list[str] = []
        if missing:
            parts.append(
                f"Missing required environment value(s): {', '.join(missing)}. "
                "Set them in the process environment or in .env."
            )
        if invalid:
            parts.append(f"Invalid environment value(s): {', '.join(details)}.")
        raise ConfigError(" ".join(parts), missing=missing, invalid=invalid) from None

    if require_phone and not settings.tg_account_phone:
        raise ConfigError(
            "Missing required environment value(s): TG_ACCOUNT_PHONE. "
            "Set them in the process environment or in .env.",
            missing=["TG_ACCOUNT_PHONE"],
        )
    return settings
