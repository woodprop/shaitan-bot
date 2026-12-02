"""Typed, fail-fast configuration (SESS-04).

Two layers:

* :class:`StateSettings` carries the state directory, the paths derived from it (D-06) and
  every behavioral knob, including the Phase 4 notifier, heartbeat and digest knobs (D-85,
  D-88, D-95). It holds no credential, so tools that only touch local state (the
  allowlist CLI) can load it without Telegram credentials.
* :class:`Settings` adds the Telegram credentials, the admin bot token
  (``admin_bot_token``), the destination chats (``notify_leads_chat_id`` and the optional
  ``notify_admin_chat_id``, with :attr:`Settings.effective_admin_chat_id`) and the log
  level (D-63).

:func:`load_settings` turns a pydantic ``ValidationError`` into a :class:`ConfigError`
whose text names environment variables only. It is built from the error location and
message, never from the error ``input``, so a secret value cannot leak into it.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, SecretStr, ValidationError, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from shaitan.db import DB_FILENAME

_DIGEST_TIME_RE = re.compile(r"^([01][0-9]|2[0-3]):[0-5][0-9]$", re.ASCII)
_BOT_TOKEN_RE = re.compile(r"^[0-9]+:[A-Za-z0-9_-]+$", re.ASCII)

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

    # Notifier, heartbeat and digest knobs (D-85, D-88, D-95). Same rule as above: every
    # consumer reads the configured value, never a module-level fallback.
    #
    # Cards sent individually before the burst tracker collapses the rest into a summary
    # (D-75). Consumer: the burst tracker.
    notify_burst_max_cards: int = Field(default=5, ge=1)
    # Length in seconds of the burst window (D-75). Consumer: the burst tracker.
    notify_burst_window_s: int = Field(default=60, ge=1)
    # Maximum lead lines listed in one burst summary message (D-75). Consumer: the burst
    # summary renderer.
    notify_burst_summary_lines: int = Field(default=20, ge=1)
    # Seconds between fallback polls of the pending-lead queue (D-71). Consumer: the
    # notifier loop.
    notify_poll_interval_s: int = Field(default=15, ge=1)
    # Cap in seconds on the notifier retry backoff (D-72). Consumer: the notifier retry
    # policy.
    notify_backoff_max_s: int = Field(default=300, ge=5)
    # A card sent more than this many seconds after the lead was recorded carries a late
    # marker (D-70). Zero marks every card. Consumer: the card renderer.
    notify_late_after_s: int = Field(default=300, ge=0)
    # Per-chat token bucket refill, messages per minute (D-95). Consumer: the notifier
    # rate limiter.
    notify_chat_max_per_min: int = Field(default=20, ge=1)
    # Per-chat token bucket capacity (D-95). Consumer: the notifier rate limiter.
    notify_chat_burst: int = Field(default=5, ge=1)
    # Delivery attempts for an alert before it is dropped (D-83) and the size of each
    # digest retry series (D-108). Consumer: the alert sender and the digest scheduler.
    notify_alert_max_attempts: int = Field(default=10, ge=1)
    # Seconds without an accepted message before a monitored chat counts as silent (D-77).
    # Consumer: the silence monitor.
    heartbeat_silence_default_s: int = Field(default=21_600, ge=60)
    # Seconds between silence-monitor ticks (D-78). Consumer: the silence monitor.
    heartbeat_check_interval_s: int = Field(default=300, ge=10)
    # Seconds without any update before the watchdog declares the client deaf (D-88).
    # Consumer: the watchdog.
    heartbeat_deaf_after_s: int = Field(default=1800, ge=60)
    # Seconds between watchdog probes of the monitored chats (D-88). Consumer: the watchdog.
    heartbeat_probe_interval_s: int = Field(default=120, ge=10)
    # Local time of the daily digest, HH:MM (OPS-08). Consumer: the digest scheduler.
    digest_time: str = "09:00"
    # IANA zone used to schedule the digest and to render times to the team (D-85).
    # Consumers: the digest scheduler and the card and alert renderers.
    display_tz: str = "Europe/Moscow"

    @field_validator("digest_time")
    @classmethod
    def _check_digest_time(cls, value: str) -> str:
        if not _DIGEST_TIME_RE.match(value):
            # Deliberately does not echo the value.
            raise ValueError("must be a time of day as HH:MM between 00:00 and 23:59")
        return value

    @field_validator("display_tz")
    @classmethod
    def _check_display_tz(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError, OSError):
            # Deliberately does not echo the value.
            raise ValueError(
                "must be an IANA time zone name such as Europe/Moscow"
            ) from None
        return value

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
    # BotFather token of the notification bot (D-63). A secret: never in a repr, error or log.
    admin_bot_token: SecretStr
    # Marked id of the private sales group that receives lead cards (D-63).
    notify_leads_chat_id: int
    # Optional ops chat for alerts and the digest; falls back to the leads chat (D-63).
    notify_admin_chat_id: int | None = None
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

    @field_validator("admin_bot_token")
    @classmethod
    def _check_bot_token(cls, value: SecretStr) -> SecretStr:
        if not _BOT_TOKEN_RE.match(value.get_secret_value()):
            # Deliberately does not echo the value.
            raise ValueError("must look like a BotFather token")
        return value

    @field_validator("notify_leads_chat_id", "notify_admin_chat_id")
    @classmethod
    def _check_chat_id(cls, value: int | None) -> int | None:
        if value == 0:
            raise ValueError("must be a non-zero chat id")
        return value

    @property
    def effective_admin_chat_id(self) -> int:
        """The chat that receives alerts and the digest (D-63)."""
        if self.notify_admin_chat_id is not None:
            return self.notify_admin_chat_id
        return self.notify_leads_chat_id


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
