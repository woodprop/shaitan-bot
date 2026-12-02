"""login.py flow tests with a fake client (only the Telegram network boundary is faked)."""

from __future__ import annotations

import inspect
import logging
import os
import stat
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import TEST_BOT_TOKEN, TEST_LEADS_CHAT_ID
from telethon.errors import FloodWaitError, PhoneCodeInvalidError

import login
from shaitan import session
from shaitan.config import device_summary
from shaitan.session import (
    LockHeldError,
    acquire_lock,
    apply_private_umask,
    ensure_state_dir,
    make_client,
    restrict_session_permissions,
    session_file,
    session_is_private,
)

PHONE = "+15551234567"
TYPED_CODE = "12345"
TYPED_PASSWORD = "hunter2-pw"

posix_only = pytest.mark.skipif(
    sys.platform == "win32", reason="POSIX file modes and umask do not apply on Windows"
)


@pytest.fixture(autouse=True)
def _restore_umask():
    """``apply_private_umask`` is process-wide; never let it leak into other tests."""
    previous = os.umask(0)
    os.umask(previous)
    yield
    os.umask(previous)


@pytest.fixture(autouse=True)
def _restore_root_handlers():
    """``main()`` installs a stderr handler; drop it so it never outlives capture."""
    root = logging.getLogger()
    before = list(root.handlers)
    yield
    root.handlers[:] = before


class FakeLoginClient:
    """Stand-in for ``TelegramClient`` covering only what login.py touches."""

    def __init__(self, *, authorized: bool = False, start_error: BaseException | None = None):
        self.authorized = authorized
        self.start_error = start_error
        self.start_kwargs: dict | None = None
        self.start_calls = 0
        self.connected = False
        self.disconnected = False
        self.call_callbacks = False

    async def connect(self) -> None:
        self.connected = True

    async def is_user_authorized(self) -> bool:
        return self.authorized

    async def start(self, **kwargs) -> None:
        self.start_calls += 1
        self.start_kwargs = kwargs
        if self.call_callbacks:
            kwargs["code_callback"]()
            kwargs["password"]()
        if self.start_error is not None:
            raise self.start_error
        self.authorized = True

    async def get_me(self):
        return SimpleNamespace(id=42)

    async def disconnect(self) -> None:
        self.disconnected = True


def _settings(settings_factory, **overrides):
    return settings_factory(tg_account_phone=PHONE, **overrides)


# --- happy path ---------------------------------------------------------------------------


async def test_fresh_login_calls_start_with_callbacks_and_reports(
    settings_factory, capsys, caplog, monkeypatch
):
    settings = _settings(settings_factory)
    fake = FakeLoginClient()
    fake.call_callbacks = True
    monkeypatch.setattr("builtins.input", lambda prompt="": TYPED_CODE)
    monkeypatch.setattr("getpass.getpass", lambda prompt="": TYPED_PASSWORD)

    with caplog.at_level(logging.DEBUG):
        code = await login.run_login(settings, client_factory=lambda s: fake)

    out, err = capsys.readouterr()
    assert code == 0
    assert fake.start_calls == 1
    assert fake.start_kwargs["phone"] == PHONE
    assert callable(fake.start_kwargs["code_callback"])
    assert callable(fake.start_kwargs["password"])
    assert fake.disconnected

    assert "Logged in: user_id=42" in out
    assert str(session_file(settings).resolve()) in out
    assert device_summary() in out
    assert "Active Sessions" in out

    everything = out + err + caplog.text
    for secret in (PHONE, settings.tg_api_hash.get_secret_value(), TYPED_CODE, TYPED_PASSWORD):
        assert secret not in everything


def test_password_callback_reads_getpass(monkeypatch):
    monkeypatch.setattr("getpass.getpass", lambda prompt="": TYPED_PASSWORD)
    assert login._ask_password() == TYPED_PASSWORD


def test_code_callback_reads_input(monkeypatch):
    monkeypatch.setattr("builtins.input", lambda prompt="": f"  {TYPED_CODE}\n")
    assert login._ask_code() == TYPED_CODE


async def test_already_authorized_never_calls_start(settings_factory, capsys):
    settings = _settings(settings_factory)
    fake = FakeLoginClient(authorized=True)

    code = await login.run_login(settings, client_factory=lambda s: fake)

    out = capsys.readouterr().out
    assert code == 0
    assert fake.start_calls == 0
    assert "already authorized" in out
    assert "Active Sessions" in out
    assert fake.disconnected


def test_run_login_defaults_to_the_shared_factory():
    default = inspect.signature(login.run_login).parameters["client_factory"].default
    assert default is make_client


# --- failure paths ------------------------------------------------------------------------


async def test_rpc_error_prints_class_name_only(settings_factory, capsys):
    settings = _settings(settings_factory)
    error = PhoneCodeInvalidError(request=None)
    fake = FakeLoginClient(start_error=error)

    code = await login.run_login(settings, client_factory=lambda s: fake)

    out, err = capsys.readouterr()
    assert code == 1
    assert "PhoneCodeInvalidError" in err
    assert str(error) not in out + err  # RPC messages can echo request details
    assert fake.disconnected


async def test_flood_wait_prints_seconds(settings_factory, capsys):
    settings = _settings(settings_factory)
    fake = FakeLoginClient(start_error=FloodWaitError(request=None, capture=300))

    code = await login.run_login(settings, client_factory=lambda s: fake)

    err = capsys.readouterr().err
    assert code == 1
    assert "FloodWaitError" in err
    assert "300" in err
    assert fake.disconnected


@pytest.mark.parametrize("error", [EOFError(), KeyboardInterrupt()])
async def test_abort_returns_130_without_traceback(settings_factory, capsys, error):
    settings = _settings(settings_factory)
    fake = FakeLoginClient(start_error=error)

    code = await login.run_login(settings, client_factory=lambda s: fake)

    err = capsys.readouterr().err
    assert code == 130
    assert "login aborted" in err
    assert "Traceback" not in err
    assert fake.disconnected


async def test_typed_values_never_leak_on_failure(
    settings_factory, capsys, caplog, monkeypatch
):
    settings = _settings(settings_factory)
    fake = FakeLoginClient(start_error=PhoneCodeInvalidError(request=None))
    fake.call_callbacks = True
    monkeypatch.setattr("builtins.input", lambda prompt="": TYPED_CODE)
    monkeypatch.setattr("getpass.getpass", lambda prompt="": TYPED_PASSWORD)

    with caplog.at_level(logging.DEBUG):
        await login.run_login(settings, client_factory=lambda s: fake)

    out, err = capsys.readouterr()
    everything = out + err + caplog.text
    for secret in (TYPED_CODE, TYPED_PASSWORD, PHONE):
        assert secret not in everything


# --- main() -------------------------------------------------------------------------------


def test_main_clean_env_names_api_id(clean_env, tmp_path, capsys):
    clean_env.chdir(tmp_path)

    assert login.main([]) == 2

    err = capsys.readouterr().err
    assert "TG_API_ID" in err
    assert "Traceback" not in err


def test_main_without_phone_names_phone(service_env, tmp_path, capsys):
    clean_env = service_env
    clean_env.chdir(tmp_path)
    clean_env.setenv("STATE_DIR", str(tmp_path / "state"))

    assert login.main([]) == 2

    err = capsys.readouterr().err
    assert "TG_ACCOUNT_PHONE" in err
    assert "0123456789abcdef" not in err


def _full_env(clean_env, tmp_path):
    clean_env.chdir(tmp_path)
    clean_env.setenv("TG_API_ID", "12345")
    clean_env.setenv("TG_API_HASH", "0123456789abcdef")
    clean_env.setenv("ADMIN_BOT_TOKEN", TEST_BOT_TOKEN)
    clean_env.setenv("NOTIFY_LEADS_CHAT_ID", str(TEST_LEADS_CHAT_ID))
    clean_env.setenv("TG_ACCOUNT_PHONE", PHONE)
    clean_env.setenv("STATE_DIR", str(tmp_path / "state"))


def test_main_lock_held_returns_3(clean_env, tmp_path, capsys):
    _full_env(clean_env, tmp_path)

    def _held(path):
        raise LockHeldError(path)

    clean_env.setattr(login, "acquire_lock", _held)

    assert login.main([]) == 3

    err = capsys.readouterr().err
    assert "Another instance is holding the lock" in err
    assert "Stop the service first" in err


def test_main_holds_the_shared_lock_while_running_and_releases_it(
    clean_env, tmp_path
):
    _full_env(clean_env, tmp_path)
    lock_path = tmp_path / "state" / "shaitan.lock"
    seen: dict[str, bool] = {}

    async def _fake_run(settings):
        try:
            acquire_lock(lock_path)
        except LockHeldError:
            seen["blocked"] = True
        return 0

    clean_env.setattr(login, "run_login", _fake_run)

    assert login.main([]) == 0
    assert seen == {"blocked": True}
    acquire_lock(lock_path).release()  # released afterwards


# --- permissions (T-01-11) -----------------------------------------------------------------


def _mode(path: Path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows branch")
def test_permission_helpers_are_noops_on_windows(settings_factory):
    settings = settings_factory()
    assert apply_private_umask() is None
    assert restrict_session_permissions(settings) == []
    assert session_is_private(session_file(settings)) is True


@posix_only
def test_apply_private_umask_returns_previous_mask():
    os.umask(0o022)
    assert apply_private_umask() == 0o022
    current = os.umask(0)
    os.umask(current)
    assert current == 0o077


@posix_only
def test_restrict_repairs_loose_file_and_journal(settings_factory):
    settings = settings_factory()
    ensure_state_dir(settings.state_dir)
    main_file = session_file(settings)
    journal = main_file.with_name(main_file.name + "-journal")
    for path in (main_file, journal):
        path.write_bytes(b"x")
        os.chmod(path, 0o644)

    changed = restrict_session_permissions(settings)

    assert set(changed) == {main_file, journal}
    assert _mode(main_file) == 0o600
    assert _mode(journal) == 0o600
    assert session_is_private(main_file)
    assert restrict_session_permissions(settings) == []


@posix_only
def test_restrict_skips_missing_files(settings_factory):
    settings = settings_factory()
    ensure_state_dir(settings.state_dir)
    assert restrict_session_permissions(settings) == []


@posix_only
def test_session_is_private_detects_group_and_other_bits(tmp_path):
    path = tmp_path / "f"
    path.write_bytes(b"x")
    for mode, expected in ((0o600, True), (0o640, False), (0o604, False), (0o700, True)):
        os.chmod(path, mode)
        assert session_is_private(path) is expected


class CreatingFakeClient(FakeLoginClient):
    """Creates the session file the way Telethon's sqlite session does: plain open()."""

    def __init__(self, path: Path):
        super().__init__(authorized=False, start_error=PhoneCodeInvalidError(request=None))
        self.path = path
        self.mode_after_connect: int | None = None

    async def connect(self) -> None:
        with open(self.path, "wb") as handle:  # noqa: ASYNC230 - default creation mode, honours the umask
            handle.write(b"auth-key")
        self.mode_after_connect = _mode(self.path)
        await super().connect()


@posix_only
async def test_session_file_is_private_from_creation_even_when_login_fails(
    settings_factory,
):
    settings = _settings(settings_factory)
    ensure_state_dir(settings.state_dir)
    path = session_file(settings)
    fake = CreatingFakeClient(path)
    mask_at_factory: list[int] = []

    def factory(s):
        current = os.umask(0)
        os.umask(current)
        mask_at_factory.append(current)
        return fake

    os.umask(0o022)  # the loose inherited umask
    code = await login.run_login(settings, client_factory=factory)

    assert mask_at_factory == [0o077]  # applied before any client exists
    assert fake.mode_after_connect == 0o600  # private after connect(), before start()
    assert _mode(path) == 0o600
    assert code == 1


@posix_only
async def test_real_client_creates_private_session_file_at_construction(
    settings_factory,
):
    # Telethon's SQLiteSession opens (creates) the file inside TelegramClient.__init__.
    settings = settings_factory()
    ensure_state_dir(settings.state_dir)
    os.umask(0o022)
    apply_private_umask()

    client = make_client(settings)
    try:
        path = session_file(settings)
        assert path.exists()
        assert _mode(path) == 0o600
    finally:
        client.session.close()


@posix_only
async def test_preexisting_loose_session_file_is_repaired(settings_factory):
    settings = _settings(settings_factory)
    ensure_state_dir(settings.state_dir)
    path = session_file(settings)
    path.write_bytes(b"copied-in")
    os.chmod(path, 0o644)
    fake = FakeLoginClient(authorized=True)

    code = await login.run_login(settings, client_factory=lambda s: fake)

    assert code == 0
    assert _mode(path) == 0o600
    assert fake.start_calls == 0


@posix_only
async def test_insecure_session_file_after_login_fails(settings_factory, monkeypatch, capsys):
    settings = _settings(settings_factory)
    ensure_state_dir(settings.state_dir)
    path = session_file(settings)
    path.write_bytes(b"x")
    # Simulate a chmod that does not take effect (e.g. a foreign filesystem).
    monkeypatch.setattr(login, "restrict_session_permissions", lambda s: [])
    os.chmod(path, 0o644)
    fake = FakeLoginClient(authorized=True)

    code = await login.run_login(settings, client_factory=lambda s: fake)

    assert code == 1
    assert "not owner-only" in capsys.readouterr().err
    assert fake.disconnected


def test_session_module_is_the_only_client_builder():
    # login.py reaches Telethon only through the shared factory.
    assert "TelegramClient(" not in inspect.getsource(login)
    assert session.make_client is make_client
