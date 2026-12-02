"""``run_service`` end to end against a fake Telethon client (no network)."""

from __future__ import annotations

import asyncio
import inspect
import io
import json
import logging
import os
import signal
import stat
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from lead_support import fetch_all, make_item, seed_basic
from notify_support import FakeSender
from telethon import events

import shaitan.main as main_module
import shaitan.notify.outbox as outbox_module
import shaitan.notify.telegram as telegram_module
import shaitan.session as session_module
from shaitan.db import add_chat, open_db
from shaitan.ingest import emit
from shaitan.lead.spool import Spool
from shaitan.main import EXIT_NOT_AUTHORIZED, EXIT_OK, run_service
from shaitan.notify.alerts import render_startup_notice
from shaitan.notify.errors import DestinationError
from shaitan.session import acquire_lock, session_file

ALLOWED_CHAT = -1001234567890
FOREIGN_CHAT = -1009999999999

posix_only = pytest.mark.skipif(
    sys.platform == "win32", reason="POSIX permission and signal semantics"
)


@pytest.fixture(autouse=True)
def _restore_umask():
    """run_service sets a process-wide umask; never leak it into other tests."""
    previous = os.umask(0)
    os.umask(previous)
    yield
    os.umask(previous)


class FakeClient:
    """The Telegram boundary, minus everything the service must never touch.

    There is deliberately no ``start`` and no send/join/read-ack method: accessing one
    raises ``AttributeError`` and fails the test. Events are dispatched to the handlers by
    the exact builder type, because ``MessageEdited`` subclasses ``NewMessage``.
    """

    def __init__(
        self,
        *,
        authorized: bool = True,
        events: list[Any] | None = None,
        edit_events: list[Any] | None = None,
        delete_events: list[Any] | None = None,
        create_on_connect: Path | None = None,
    ) -> None:
        self.calls: list[str] = []
        self.handlers: list[tuple[Any, Any]] = []
        self.mode_after_connect: int | None = None
        self.on_connect: Any = None
        self._authorized = authorized
        self._events = list(events or [])
        self._edit_events = list(edit_events or [])
        self._delete_events = list(delete_events or [])
        self._create_on_connect = create_on_connect

    def add_event_handler(self, callback, builder) -> None:
        self.calls.append("add_event_handler")
        self.handlers.append((callback, builder))

    async def connect(self) -> None:
        self.calls.append("connect")
        if self.on_connect is not None:
            self.on_connect()
        if self._create_on_connect is not None:
            # Plain open(): default creation mode, honours the process umask, like
            # Telethon's sqlite session file.
            path = self._create_on_connect
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "wb"):  # noqa: ASYNC230 - mimics sync sqlite file creation
                pass
            self.mode_after_connect = stat.S_IMODE(os.stat(path).st_mode)

    async def is_user_authorized(self) -> bool:
        self.calls.append("is_user_authorized")
        return self._authorized

    async def run_until_disconnected(self) -> None:
        self.calls.append("run_until_disconnected")
        for callback, builder in self.handlers:
            kind = type(builder)
            if kind is events.NewMessage:
                batch = self._events
            elif kind is events.MessageEdited:
                batch = self._edit_events
            elif kind is events.MessageDeleted:
                batch = self._delete_events
            else:
                continue
            for event in batch:
                await callback(event)

    async def disconnect(self) -> None:
        self.calls.append("disconnect")


class WaitingClient(FakeClient):
    """Blocks in ``run_until_disconnected`` until ``disconnect`` is called."""

    def __init__(self, *, on_running=None, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._stop = asyncio.Event()
        self._on_running = on_running

    async def run_until_disconnected(self) -> None:
        self.calls.append("run_until_disconnected")
        if self._on_running is not None:
            self._on_running()
        await self._stop.wait()

    async def disconnect(self) -> None:
        await super().disconnect()
        self._stop.set()


class LingeringClient(FakeClient):
    """Yields to the loop for a moment so tasks started by the service get to run."""

    async def run_until_disconnected(self) -> None:
        self.calls.append("run_until_disconnected")
        await asyncio.sleep(0.05)


async def _seed_allowlist(settings, *chat_ids: int) -> None:
    conn = await open_db(settings.db_path)
    try:
        for chat_id in chat_ids:
            await add_chat(conn, chat_id, f"Chat {chat_id}", None)
    finally:
        await conn.close()


async def _seed_rules(settings, chat_id: int = ALLOWED_CHAT) -> None:
    """Seed the allowlisted chat, the ``repair`` niche, its keyword and the mapping."""
    conn = await open_db(settings.db_path)
    try:
        await seed_basic(conn, chat_id)
    finally:
        await conn.close()


async def _query(settings, sql: str, params: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
    conn = await open_db(settings.db_path)
    try:
        return await fetch_all(conn, sql, params)
    finally:
        await conn.close()


def _factory(client):
    def factory(settings):
        return client

    return factory


def _sender_factory(sender=None):
    """A sender factory that never builds a real Bot API session (D-102).

    Without an argument every call returns a fresh ``FakeSender``.
    """

    def factory(settings):
        return sender if sender is not None else FakeSender()

    return factory


async def _run(settings, client, sender=None, **kwargs):
    """``run_service`` with both factories injected and no signal handlers."""
    kwargs.setdefault("install_signal_handlers", False)
    return await run_service(
        settings,
        client_factory=_factory(client),
        sender_factory=_sender_factory(sender),
        **kwargs,
    )


def _event(make_event, chat_id: int, message_id: int, text: str, **kwargs: Any):
    """A fresh event: dated now, so the age filter lets it through."""
    kwargs.setdefault("date", datetime.now(UTC))
    return make_event(chat_id, message_id, text, **kwargs)


def _edit_event(chat_id: int, message_id: int, text: str):
    message = SimpleNamespace(id=message_id, message=text)
    return SimpleNamespace(chat_id=chat_id, sender_id=111, message=message)


def _delete_event(chat_id: int, deleted_ids: list[int]):
    return SimpleNamespace(chat_id=chat_id, deleted_ids=deleted_ids)


def _capture_writer(monkeypatch) -> list[Any]:
    """Record every writer connection ``run_service`` opens, for closed-ness checks."""
    captured: list[Any] = []
    real = main_module.open_writer

    async def wrapper(path):
        conn = await real(path)
        captured.append(conn)
        return conn

    monkeypatch.setattr(main_module, "open_writer", wrapper)
    return captured


async def _assert_closed(conn) -> None:
    with pytest.raises(ValueError):
        await conn.execute("SELECT 1")


def _leftover_tasks(before: set[asyncio.Task]) -> list[asyncio.Task]:
    current = asyncio.current_task()
    return [
        task
        for task in asyncio.all_tasks()
        if task not in before and task is not current and not task.done()
    ]


async def test_authorized_run_commits_leads_and_a_heartbeat_with_quiet_stdout(
    settings_factory, make_event, capsys
):
    settings = settings_factory()
    await _seed_rules(settings)
    events_ = [
        _event(make_event, ALLOWED_CHAT, 1, "Нужен ремонт квартиры", sender_id=111),
        _event(make_event, ALLOWED_CHAT, 2, "Срочно ремонт офиса", sender_id=222),
        _event(make_event, ALLOWED_CHAT, 3, "просто привет", sender_id=333),
        _event(make_event, FOREIGN_CHAT, 99, "ремонт у соседей", sender_id=444),
    ]
    client = FakeClient(events=events_)

    code = await run_service(
        settings, sender_factory=_sender_factory(), client_factory=_factory(client), install_signal_handlers=False
    )

    assert code == EXIT_OK
    # Delivery now races the shutdown, so tg_notified_at is not asserted here.
    leads = await _query(
        settings,
        "SELECT message_id, sheets_appended_at FROM leads ORDER BY message_id",
    )
    assert leads == [(1, None), (2, None)]
    heartbeats = await _query(settings, "SELECT chat_id FROM chat_heartbeats")
    assert heartbeats == [(ALLOWED_CHAT,)]
    assert capsys.readouterr().out == ""
    assert client.calls == [
        "connect",
        "is_user_authorized",
        "add_event_handler",
        "add_event_handler",
        "add_event_handler",
        "add_event_handler",  # the watchdog's Raw stamp
        "run_until_disconnected",
        "disconnect",
    ]


async def test_debug_level_prints_accepted_messages_in_order(
    settings_factory, make_event, capsys
):
    settings = settings_factory(log_level="DEBUG")
    await _seed_rules(settings)
    events_ = [_event(make_event, ALLOWED_CHAT, i, f"message {i}") for i in range(1, 6)]
    events_.insert(3, _event(make_event, FOREIGN_CHAT, 99, "foreign"))
    events_.insert(1, _event(make_event, ALLOWED_CHAT, 50, "own words", out=True))
    client = FakeClient(events=events_)

    code = await run_service(
        settings, sender_factory=_sender_factory(), client_factory=_factory(client), install_signal_handlers=False
    )

    assert code == EXIT_OK
    lines = capsys.readouterr().out.splitlines()
    records = [json.loads(line) for line in lines]
    assert [r["message_id"] for r in records] == [1, 2, 3, 4, 5]
    assert all(r["chat_id"] == ALLOWED_CHAT for r in records)
    assert list(records[0]) == [
        "ts",
        "chat_id",
        "chat_title",
        "message_id",
        "sender_id",
        "sender_username",
        "sender_display_name",
        "text",
    ]


async def test_cyrillic_text_round_trips_under_debug(settings_factory, make_event, capsys):
    settings = settings_factory(log_level="DEBUG")
    await _seed_rules(settings)
    text = "Нужен сайт для бизнеса, кто делает?"
    client = FakeClient(events=[_event(make_event, ALLOWED_CHAT, 1, text)])

    await run_service(
        settings, sender_factory=_sender_factory(), client_factory=_factory(client), install_signal_handlers=False
    )

    out = capsys.readouterr().out
    assert text in out  # ensure_ascii=False: raw Cyrillic, not \u escapes
    assert json.loads(out.splitlines()[0])["text"] == text


async def test_hygiene_rejects_leave_audit_rows_and_edit_delete_are_audited(
    settings_factory, make_event
):
    settings = settings_factory()
    await _seed_rules(settings)
    events_ = [
        _event(make_event, ALLOWED_CHAT, 10, "ремонт сам", out=True),
        _event(make_event, ALLOWED_CHAT, 11, "ремонт бот", bot=True),
        _event(make_event, ALLOWED_CHAT, 12, "ремонт пересылка", fwd_from=object()),
        _event(make_event, ALLOWED_CHAT, 13, ""),
        _event(
            make_event,
            ALLOWED_CHAT,
            14,
            "ремонт давно",
            date=datetime.now(UTC) - timedelta(hours=1),
        ),
    ]
    client = FakeClient(
        events=events_,
        edit_events=[_edit_event(ALLOWED_CHAT, 20, "ремонт правка")],
        delete_events=[_delete_event(ALLOWED_CHAT, [21, 22])],
    )

    code = await run_service(
        settings, sender_factory=_sender_factory(), client_factory=_factory(client), install_signal_handlers=False
    )

    assert code == EXIT_OK
    assert await _query(settings, "SELECT count(*) FROM leads") == [(0,)]
    rows = await _query(
        settings,
        "SELECT event_type, count(*) FROM match_audit GROUP BY event_type ORDER BY event_type",
    )
    assert rows == [("delete_seen", 1), ("edit_seen", 1), ("hygiene_filtered", 5)]


async def test_worker_and_purge_tasks_exist_before_the_client_connects(settings_factory):
    settings = settings_factory()
    names: list[str] = []
    client = FakeClient()

    def probe() -> None:
        names.extend(task.get_coro().__name__ for task in asyncio.all_tasks())

    client.on_connect = probe

    code = await run_service(
        settings, sender_factory=_sender_factory(), client_factory=_factory(client), install_signal_handlers=False
    )

    assert code == EXIT_OK
    assert "run_worker" in names
    assert "run_purge" in names
    assert "run_notifier" in names
    assert "run_silence_monitor" in names
    assert "run_digest" in names


async def test_dead_worker_disconnects_the_client_and_exits_5(settings_factory, monkeypatch):
    settings = settings_factory()
    writers = _capture_writer(monkeypatch)

    async def failing_worker(*args, **kwargs):
        raise RuntimeError("worker boom")

    monkeypatch.setattr(main_module, "run_worker", failing_worker)
    client = WaitingClient()

    code = await asyncio.wait_for(
        run_service(
            settings, sender_factory=_sender_factory(), client_factory=_factory(client), install_signal_handlers=False
        ),
        timeout=20,
    )

    assert code == main_module.EXIT_WORKER_FAILED == 5
    assert "disconnect" in client.calls
    await _assert_closed(writers[0])
    conn = await open_db(settings.db_path)  # the database file is free again
    await conn.close()


async def test_unauthorized_session_still_returns_4_with_a_healthy_worker(
    settings_factory, monkeypatch
):
    settings = settings_factory()
    writers = _capture_writer(monkeypatch)
    client = FakeClient(authorized=False)
    before = set(asyncio.all_tasks())

    code = await run_service(
        settings, sender_factory=_sender_factory(), client_factory=_factory(client), install_signal_handlers=False
    )

    assert code == EXIT_NOT_AUTHORIZED
    assert _leftover_tasks(before) == []
    await _assert_closed(writers[0])


async def test_recovered_spool_item_becomes_one_lead_and_the_spool_ends_empty(
    settings_factory,
):
    settings = settings_factory()
    await _seed_rules(settings)
    spool = Spool(settings.spool_path)
    spool.recover()
    spool.append(
        make_item(
            chat_id=ALLOWED_CHAT,
            message_id=5,
            message_ts=datetime.now(UTC) - timedelta(seconds=5),
        )
    )
    spool.close()
    assert settings.spool_path.stat().st_size > 0

    code = await run_service(
        settings, sender_factory=_sender_factory(), client_factory=_factory(FakeClient()), install_signal_handlers=False
    )

    assert code == EXIT_OK
    assert await _query(settings, "SELECT message_id FROM leads") == [(5,)]
    assert settings.spool_path.stat().st_size == 0


async def test_recovered_spool_item_older_than_the_limit_creates_no_lead(settings_factory):
    settings = settings_factory()
    await _seed_rules(settings)
    spool = Spool(settings.spool_path)
    spool.recover()
    spool.append(
        make_item(
            chat_id=ALLOWED_CHAT,
            message_id=6,
            message_ts=datetime.now(UTC) - timedelta(hours=2),
        )
    )
    spool.close()

    code = await run_service(
        settings, sender_factory=_sender_factory(), client_factory=_factory(FakeClient()), install_signal_handlers=False
    )

    assert code == EXIT_OK
    assert await _query(settings, "SELECT count(*) FROM leads") == [(0,)]
    (row,) = await _query(
        settings, "SELECT message_id, details FROM match_audit WHERE event_type='hygiene_filtered'"
    )
    assert row[0] == 6
    assert json.loads(row[1])["reason"] == "too_old"
    assert settings.spool_path.stat().st_size == 0


async def test_unauthorized_exits_4_without_handler(settings_factory, caplog, capsys):
    settings = settings_factory()
    await _seed_allowlist(settings, ALLOWED_CHAT)
    client = FakeClient(authorized=False)
    caplog.set_level(logging.INFO, logger="shaitan")

    code = await run_service(
        settings, sender_factory=_sender_factory(), client_factory=_factory(client), install_signal_handlers=False
    )

    assert code == EXIT_NOT_AUTHORIZED == 4
    assert client.handlers == []
    assert "login.py" in caplog.text
    assert "0123456789abcdef" not in caplog.text  # api_hash never logged
    assert client.calls[-1] == "disconnect"
    assert "run_until_disconnected" not in client.calls
    assert "add_event_handler" not in client.calls
    assert capsys.readouterr().out == ""


def test_lock_is_releasable_after_main_returns(
    settings_factory, service_env, clean_env, tmp_path, monkeypatch
):
    settings = settings_factory()
    seen: list[Any] = []

    async def fake_run_service(received_settings):
        seen.append(received_settings)
        return EXIT_NOT_AUTHORIZED

    clean_env.setenv("STATE_DIR", str(settings.state_dir))
    clean_env.chdir(tmp_path)  # no .env here
    monkeypatch.setattr(main_module, "run_service", fake_run_service)
    monkeypatch.setattr(main_module, "setup_logging", lambda level: None)

    assert main_module.main([]) == EXIT_NOT_AUTHORIZED
    assert len(seen) == 1

    lock = acquire_lock(settings.lock_path)  # raises LockHeldError if still held
    lock.release()


def test_keyboard_interrupt_returns_ok_and_releases_lock(
    settings_factory, service_env, clean_env, tmp_path, monkeypatch, capsys
):
    settings = settings_factory()

    async def interrupted(_settings):
        raise KeyboardInterrupt

    clean_env.setenv("STATE_DIR", str(settings.state_dir))
    clean_env.chdir(tmp_path)
    monkeypatch.setattr(main_module, "run_service", interrupted)
    monkeypatch.setattr(main_module, "setup_logging", lambda level: None)

    assert main_module.main([]) == EXIT_OK
    assert "Traceback" not in capsys.readouterr().err
    acquire_lock(settings.lock_path).release()


def test_client_factory_defaults_to_make_client():
    default = inspect.signature(run_service).parameters["client_factory"].default
    assert default is session_module.make_client


async def test_empty_allowlist_warns_but_runs(
    settings_factory, caplog, capsys, make_event
):
    settings = settings_factory()
    client = FakeClient(events=[_event(make_event, ALLOWED_CHAT, 1, "nobody listens")])
    caplog.set_level(logging.INFO, logger="shaitan")

    code = await run_service(
        settings, sender_factory=_sender_factory(), client_factory=_factory(client), install_signal_handlers=False
    )

    assert code == EXIT_OK
    assert any(
        r.levelno == logging.WARNING and "allowlist is empty" in r.getMessage()
        for r in caplog.records
    )
    assert "service ready chats=0" in caplog.text
    assert "run_until_disconnected" in client.calls
    assert capsys.readouterr().out == ""


async def test_ready_log_carries_count_not_text(
    settings_factory, caplog, make_event, capsys
):
    settings = settings_factory()
    await _seed_rules(settings)
    client = FakeClient(events=[_event(make_event, ALLOWED_CHAT, 1, "secret ремонт text")])
    caplog.set_level(logging.INFO, logger="shaitan")

    await run_service(
        settings, sender_factory=_sender_factory(), client_factory=_factory(client), install_signal_handlers=False
    )

    assert "service ready chats=1" in caplog.text
    assert "secret ремонт text" not in caplog.text
    capsys.readouterr()


async def test_client_disconnected_and_pipeline_stopped_when_run_raises(
    settings_factory, monkeypatch
):
    settings = settings_factory()
    writers = _capture_writer(monkeypatch)
    state: dict[str, Any] = {}
    real_worker = main_module.run_worker

    async def tracking_worker(*args, **kwargs):
        await real_worker(*args, **kwargs)
        state["worker_returned"] = True

    monkeypatch.setattr(main_module, "run_worker", tracking_worker)

    class Boom(LingeringClient):
        async def run_until_disconnected(self) -> None:
            await super().run_until_disconnected()
            raise RuntimeError("boom")

    client = Boom()
    before = set(asyncio.all_tasks())
    with pytest.raises(RuntimeError, match="boom"):
        await run_service(
            settings, sender_factory=_sender_factory(), client_factory=_factory(client), install_signal_handlers=False
        )
    assert client.calls[-1] == "disconnect"
    assert state == {"worker_returned": True}
    assert _leftover_tasks(before) == []
    await _assert_closed(writers[0])


def _loader_fails(monkeypatch) -> None:
    def broken(*args, **kwargs):
        raise RuntimeError("loader boom")

    monkeypatch.setattr(main_module, "make_sqlite_loader", broken)


def _recover_fails(monkeypatch) -> None:
    def broken(self):
        raise OSError("recover boom")

    monkeypatch.setattr(Spool, "recover", broken)


def _factory_fails(monkeypatch) -> None:
    pass  # the failing factory is passed to run_service directly


@pytest.mark.parametrize(
    ("break_it", "expected"),
    [
        (_loader_fails, RuntimeError),
        (_recover_fails, OSError),
        (_factory_fails, RuntimeError),
    ],
    ids=["loader", "spool_recover", "client_factory"],
)
async def test_startup_failure_raises_the_original_error_and_cleans_up(
    settings_factory, monkeypatch, break_it, expected
):
    settings = settings_factory()
    writers = _capture_writer(monkeypatch)
    state: dict[str, Any] = {}
    real_worker = main_module.run_worker

    async def tracking_worker(*args, **kwargs):
        await real_worker(*args, **kwargs)
        state["worker_returned"] = True

    monkeypatch.setattr(main_module, "run_worker", tracking_worker)
    break_it(monkeypatch)

    def exploding_factory(received):
        raise RuntimeError("factory boom")

    factory = exploding_factory if break_it is _factory_fails else _factory(FakeClient())
    before = set(asyncio.all_tasks())

    with pytest.raises(expected) as excinfo:
        await run_service(settings, sender_factory=_sender_factory(), client_factory=factory, install_signal_handlers=False)

    assert type(excinfo.value) is expected
    assert not isinstance(excinfo.value, NameError | UnboundLocalError)
    await _assert_closed(writers[0])
    assert _leftover_tasks(before) == []
    if break_it is _factory_fails:
        # The worker existed, so it was stopped through the sentinel and returned normally.
        assert state == {"worker_returned": True}
    else:
        assert state == {}


async def test_drain_step_failure_never_masks_the_original_error(
    settings_factory, monkeypatch, caplog
):
    settings = settings_factory()
    writers = _capture_writer(monkeypatch)
    caplog.set_level(logging.INFO, logger="shaitan")

    def broken_close(self):
        raise OSError("secret-spool-detail")

    monkeypatch.setattr(Spool, "close", broken_close)

    class Boom(FakeClient):
        async def run_until_disconnected(self) -> None:
            self.calls.append("run_until_disconnected")
            raise RuntimeError("original")

    with pytest.raises(RuntimeError, match="original"):
        await run_service(
            settings, sender_factory=_sender_factory(), client_factory=_factory(Boom()), install_signal_handlers=False
        )

    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1
    message = errors[0].getMessage()
    assert "spool" in message
    assert "OSError" in message
    assert "secret-spool-detail" not in caplog.text
    await _assert_closed(writers[0])


async def test_purge_task_is_cancelled_during_shutdown(settings_factory, monkeypatch):
    settings = settings_factory()
    state: dict[str, bool] = {}

    async def watching_purge(conn, received, lock):
        state["started"] = True
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            state["cancelled"] = True
            raise

    monkeypatch.setattr(main_module, "run_purge", watching_purge)
    before = set(asyncio.all_tasks())

    code = await run_service(
        settings, sender_factory=_sender_factory(), client_factory=_factory(LingeringClient()), install_signal_handlers=False
    )

    assert code == EXIT_OK
    assert state == {"started": True, "cancelled": True}
    assert _leftover_tasks(before) == []


def test_main_reconfigures_stdout_to_utf8(
    settings_factory, service_env, clean_env, tmp_path, monkeypatch
):
    """An ascii console must not raise UnicodeEncodeError on Cyrillic JSON lines."""
    settings = settings_factory()
    raw = io.BytesIO()
    ascii_stdout = io.TextIOWrapper(
        raw, encoding="ascii", errors="strict", newline="\n"
    )

    async def fake_run_service(_settings):
        emit({"text": "Привет"})
        return EXIT_OK

    clean_env.setenv("STATE_DIR", str(settings.state_dir))
    clean_env.chdir(tmp_path)
    monkeypatch.setattr(sys, "stdout", ascii_stdout)
    monkeypatch.setattr(main_module, "run_service", fake_run_service)
    monkeypatch.setattr(main_module, "setup_logging", lambda level: None)

    assert main_module.main([]) == EXIT_OK
    ascii_stdout.flush()
    assert raw.getvalue().decode("utf-8") == '{"text": "Привет"}\n'


@posix_only
async def test_unauthorized_path_creates_session_file_owner_only(settings_factory):
    settings = settings_factory()
    os.umask(0o022)  # the loose case: inherited umask would give 0o644
    masks: list[int] = []

    session = session_file(settings)
    client = FakeClient(authorized=False, create_on_connect=session)

    def factory(received):
        previous = os.umask(0o077)
        os.umask(previous)
        masks.append(previous)
        return client

    code = await run_service(
        settings, sender_factory=_sender_factory(), client_factory=factory, install_signal_handlers=False
    )

    assert code == EXIT_NOT_AUTHORIZED
    assert masks == [0o077]
    assert client.mode_after_connect == 0o600
    assert stat.S_IMODE(os.stat(session).st_mode) == 0o600


@posix_only
async def test_preexisting_loose_session_file_is_repaired(settings_factory):
    settings = settings_factory()
    session = session_file(settings)
    session.parent.mkdir(parents=True, exist_ok=True)
    session.write_bytes(b"")
    os.chmod(session, 0o644)

    code = await run_service(
        settings, sender_factory=_sender_factory(), client_factory=_factory(FakeClient()), install_signal_handlers=False
    )

    assert code == EXIT_OK
    assert stat.S_IMODE(os.stat(session).st_mode) == 0o600


@posix_only
async def test_sigterm_disconnects_and_returns_zero(settings_factory):
    settings = settings_factory()
    client = WaitingClient(on_running=lambda: os.kill(os.getpid(), signal.SIGTERM))

    code = await asyncio.wait_for(
        run_service(settings, sender_factory=_sender_factory(), client_factory=_factory(client)), timeout=20
    )

    assert code == EXIT_OK
    assert "disconnect" in client.calls


async def test_signal_handler_registration_failure_is_tolerated(
    settings_factory, monkeypatch
):
    """Windows loops raise NotImplementedError from add_signal_handler; the run goes on."""
    settings = settings_factory()
    loop = asyncio.get_running_loop()

    def unsupported(*args, **kwargs):
        raise NotImplementedError

    monkeypatch.setattr(loop, "add_signal_handler", unsupported)

    code = await run_service(settings, sender_factory=_sender_factory(), client_factory=_factory(FakeClient()))
    assert code == EXIT_OK


async def test_request_stop_handles_future_returning_disconnect(monkeypatch):
    """Regression for CR-01: real Telethon ``disconnect()`` returns an ``asyncio.Future``.

    Before the fix, ``loop.create_task(client.disconnect())`` raised ``TypeError`` on
    every SIGTERM/SIGINT because ``create_task`` only accepts coroutines. The signal
    callback then logged "Exception in callback _request_stop" with a traceback and
    broke runbook HC-1. The fake clients in this file all use ``async def disconnect``
    (coroutines) and hid the bug. Run on every platform — no real signal needed.
    """

    class FutureReturningClient:
        """Mirrors Telethon 1.46's ``TelegramClient.disconnect`` signature."""

        def __init__(self) -> None:
            self.disconnect_calls = 0

        def disconnect(self):
            self.disconnect_calls += 1
            fut: asyncio.Future[None] = asyncio.get_event_loop().create_future()
            fut.set_result(None)
            return asyncio.shield(fut)

    client = FutureReturningClient()
    loop = asyncio.get_running_loop()
    recorded: list[Any] = []

    def record(sig, callback, *args):
        recorded.append((sig, callback, args))

    monkeypatch.setattr(loop, "add_signal_handler", record)
    remove = main_module._install_signal_handlers(client)
    assert len(recorded) == 2  # SIGTERM + SIGINT recorded

    # Invoke the recorded callback exactly as asyncio would — would raise TypeError
    # on the pre-fix code path.
    _sig, callback, args = recorded[0]
    callback(*args)
    # Let the created task run so the Future is awaited and done-callbacks fire.
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert client.disconnect_calls == 1

    # remove() iterates installed handlers; make it a no-op here since we never
    # actually registered.
    monkeypatch.setattr(loop, "remove_signal_handler", lambda sig: None)
    remove()


# --- the generalized fatal-task watch and the ordered drain (D-97) -----------------------


class _DisconnectCounter:
    """The smallest client the fatal watch needs: counts disconnect calls."""

    def __init__(self) -> None:
        self.disconnect_calls = 0

    async def disconnect(self) -> None:
        self.disconnect_calls += 1


async def _settle() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


async def test_first_fatal_reason_wins():
    watch = main_module._FatalWatch()
    client = _DisconnectCounter()
    first = RuntimeError("first")

    watch.report(client, main_module.EXIT_WORKER_FAILED, first)
    watch.report(client, main_module.EXIT_DEAF, ValueError("second"))
    await _settle()

    assert watch.exit_code == main_module.EXIT_WORKER_FAILED
    assert watch.failure is first
    assert client.disconnect_calls == 1


async def test_watch_loop_reports_exit_5_for_an_exception_and_for_an_unexpected_return(
    caplog,
):
    caplog.set_level(logging.INFO, logger="shaitan")

    async def raises() -> None:
        raise RuntimeError("secret-detail")

    async def returns() -> None:
        return None

    for name, body in (("notifier", raises), ("digest", returns)):
        watch = main_module._FatalWatch()
        client = _DisconnectCounter()
        task = asyncio.create_task(body())
        watch.watch_loop(task, client, name)
        await _settle()

        assert watch.exit_code == main_module.EXIT_WORKER_FAILED == 5, name
        assert client.disconnect_calls == 1, name

    assert "task failed name=notifier exc_type=RuntimeError" in caplog.text
    assert "task ended unexpectedly name=digest" in caplog.text
    assert "secret-detail" not in caplog.text


async def test_watch_loop_ignores_cancellation_and_a_return_while_draining():
    watch = main_module._FatalWatch()
    client = _DisconnectCounter()

    sleeper = asyncio.create_task(asyncio.sleep(3600))
    watch.watch_loop(sleeper, client, "silence")
    sleeper.cancel()
    await _settle()

    async def returns() -> None:
        return None

    watch.draining = True
    finisher = asyncio.create_task(returns())
    watch.watch_loop(finisher, client, "digest")
    await _settle()

    assert watch.exit_code is None
    assert watch.failure is None
    assert client.disconnect_calls == 0


async def test_deaf_callback_reports_exit_6_and_disconnects_the_client():
    watch = main_module._FatalWatch()
    client = _DisconnectCounter()

    watch.deaf_callback(client)()
    await _settle()

    assert watch.exit_code == main_module.EXIT_DEAF == 6
    assert isinstance(watch.failure, RuntimeError)
    assert client.disconnect_calls == 1


async def test_drain_closes_the_sender_last_even_when_an_earlier_step_fails(
    settings_factory, caplog
):
    settings = settings_factory()
    caplog.set_level(logging.INFO, logger="shaitan")
    conn = await main_module.open_writer(settings.db_path)
    seen: dict[str, Any] = {}

    class BrokenSpool:
        def close(self) -> None:
            raise OSError("secret-spool-detail")

    class RecordingSender:
        async def aclose(self) -> None:
            try:
                await conn.execute("SELECT 1")
            except ValueError:
                seen["connection_closed_first"] = True
            else:
                seen["connection_closed_first"] = False

    pipe = main_module._Pipeline(spool=BrokenSpool(), sender=RecordingSender())

    await main_module._drain(pipe, conn)

    assert seen == {"connection_closed_first": True}
    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert errors == ["shutdown step failed step=spool exc_type=OSError"]
    assert "secret-spool-detail" not in caplog.text


async def test_drain_skips_every_step_whose_resource_is_none(settings_factory, caplog):
    settings = settings_factory()
    caplog.set_level(logging.INFO, logger="shaitan")
    conn = await main_module.open_writer(settings.db_path)
    pipe = main_module._Pipeline()

    await main_module._drain(pipe, conn)

    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []
    await _assert_closed(conn)


# --- the Phase 4 composition: sender, notifier, silence, digest, watchdog (D-86, D-94) ----

CARD_MARK = "🎯"  # the lead card header; the startup notice starts with 🟢 instead
STARTUP_MARK = "🟢"
ADMIN_CHAT = -1005550000001


class UntilClient(FakeClient):
    """Dispatches its events, then keeps the service up until ``until()`` holds.

    Bounded: ``timed_out`` is set instead of hanging when the condition never becomes true.
    """

    def __init__(self, until, *, timeout: float = 15.0, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._until = until
        self._timeout = timeout
        self.timed_out = False

    async def run_until_disconnected(self) -> None:
        await super().run_until_disconnected()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._timeout
        while not self._until():
            if loop.time() > deadline:
                self.timed_out = True
                return
            await asyncio.sleep(0.01)


def _cards(sender: FakeSender) -> list[Any]:
    return [call for call in sender.calls if CARD_MARK in call.text]


def _startup_notices(sender: FakeSender) -> list[Any]:
    return [call for call in sender.calls if STARTUP_MARK in call.text]


def test_sender_factory_defaults_to_make_sender():
    default = inspect.signature(run_service).parameters["sender_factory"].default
    assert default is telegram_module.make_sender


async def test_authorized_run_delivers_a_lead_end_to_end_through_the_sender(
    settings_factory, make_event
):
    settings = settings_factory()
    await _seed_rules(settings)
    sender = FakeSender()
    client = UntilClient(
        lambda: bool(_cards(sender)),
        events=[_event(make_event, ALLOWED_CHAT, 1, "Нужен ремонт квартиры", sender_id=111)],
    )

    code = await asyncio.wait_for(_run(settings, client, sender), timeout=30)

    assert code == EXIT_OK
    assert not client.timed_out
    (card,) = _cards(sender)
    assert card.chat_id == settings.notify_leads_chat_id
    assert "Нужен ремонт квартиры" in card.text
    (row,) = await _query(settings, "SELECT message_id, tg_notified_at FROM leads")
    assert row[0] == 1
    assert row[1] is not None  # the row is marked delivered
    assert sender.closed


async def test_startup_notice_reaches_the_admin_chat_with_counts(settings_factory):
    settings = settings_factory(notify_admin_chat_id=ADMIN_CHAT)
    await _seed_rules(settings)
    sender = FakeSender()
    client = UntilClient(lambda: bool(_startup_notices(sender)))

    code = await asyncio.wait_for(_run(settings, client, sender), timeout=30)

    assert code == EXIT_OK
    assert not client.timed_out
    (notice,) = _startup_notices(sender)
    assert notice.chat_id == ADMIN_CHAT
    assert notice.text == render_startup_notice(1, 0)


class _Unreachable:
    """A factory that fails the test if the service ever calls it."""

    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, settings):
        self.calls += 1
        raise AssertionError("the service must not get this far")


async def _seed_titled_chat(settings, chat_id: int, title: str) -> None:
    conn = await open_db(settings.db_path)
    try:
        await add_chat(conn, chat_id, title, None)
    finally:
        await conn.close()


async def test_leads_chat_in_the_allowlist_refuses_to_start_with_exit_2(
    settings_factory, monkeypatch, caplog
):
    settings = settings_factory()
    await _seed_titled_chat(settings, settings.notify_leads_chat_id, "Secret Title")
    writers = _capture_writer(monkeypatch)
    caplog.set_level(logging.INFO, logger="shaitan")
    client_factory, sender_factory = _Unreachable(), _Unreachable()
    before = set(asyncio.all_tasks())

    code = await run_service(
        settings,
        client_factory=client_factory,
        sender_factory=sender_factory,
        install_signal_handlers=False,
    )

    assert code == main_module.EXIT_CONFIG == 2
    assert client_factory.calls == 0
    assert sender_factory.calls == 0
    assert str(settings.notify_leads_chat_id) in caplog.text
    assert "Secret Title" not in caplog.text
    assert _leftover_tasks(before) == []
    await _assert_closed(writers[0])


async def test_admin_chat_in_the_allowlist_refuses_to_start_with_exit_2(
    settings_factory, monkeypatch, caplog
):
    settings = settings_factory(notify_admin_chat_id=ADMIN_CHAT)
    await _seed_titled_chat(settings, ADMIN_CHAT, "Secret Title")
    writers = _capture_writer(monkeypatch)
    caplog.set_level(logging.INFO, logger="shaitan")
    client_factory, sender_factory = _Unreachable(), _Unreachable()
    before = set(asyncio.all_tasks())

    code = await run_service(
        settings,
        client_factory=client_factory,
        sender_factory=sender_factory,
        install_signal_handlers=False,
    )

    assert code == main_module.EXIT_CONFIG
    assert client_factory.calls == 0
    assert sender_factory.calls == 0
    assert str(ADMIN_CHAT) in caplog.text
    assert "Secret Title" not in caplog.text
    assert _leftover_tasks(before) == []
    await _assert_closed(writers[0])


def test_destination_conflict_lists_sorted_distinct_ids(settings_factory):
    settings = settings_factory(notify_admin_chat_id=ADMIN_CHAT)
    allowlist = {
        ADMIN_CHAT: object(),
        settings.notify_leads_chat_id: object(),
        ALLOWED_CHAT: object(),
    }

    found = main_module.destination_conflict(settings, allowlist)

    assert found == sorted([ADMIN_CHAT, settings.notify_leads_chat_id])
    assert main_module.destination_conflict(settings, {ALLOWED_CHAT: object()}) == []
    same = settings_factory()  # the admin chat falls back to the leads chat
    assert main_module.destination_conflict(same, {same.notify_leads_chat_id: object()}) == [
        same.notify_leads_chat_id
    ]


async def test_dead_notifier_disconnects_the_client_and_exits_5(settings_factory, monkeypatch):
    settings = settings_factory()
    writers = _capture_writer(monkeypatch)
    sender = FakeSender()

    async def failing_notifier(*args, **kwargs):
        raise RuntimeError("notifier boom")

    monkeypatch.setattr(main_module, "run_notifier", failing_notifier)
    client = WaitingClient()

    code = await asyncio.wait_for(_run(settings, client, sender), timeout=20)

    assert code == main_module.EXIT_WORKER_FAILED == 5
    assert "disconnect" in client.calls
    await _assert_closed(writers[0])
    assert sender.closed


async def test_unexpectedly_returning_notifier_exits_5(settings_factory, monkeypatch, caplog):
    settings = settings_factory()
    caplog.set_level(logging.INFO, logger="shaitan")

    async def returning_notifier(*args, **kwargs):
        return None

    monkeypatch.setattr(main_module, "run_notifier", returning_notifier)
    client = WaitingClient()

    code = await asyncio.wait_for(_run(settings, client), timeout=20)

    assert code == main_module.EXIT_WORKER_FAILED
    assert "disconnect" in client.calls
    assert "task ended unexpectedly name=notifier" in caplog.text


@pytest.mark.parametrize("name", ["run_silence_monitor", "run_digest"])
async def test_dead_silence_monitor_or_digest_exits_5(settings_factory, monkeypatch, name):
    settings = settings_factory()
    sender = FakeSender()

    async def failing(*args, **kwargs):
        raise RuntimeError("loop boom")

    monkeypatch.setattr(main_module, name, failing)
    client = WaitingClient()

    code = await asyncio.wait_for(_run(settings, client, sender), timeout=20)

    assert code == main_module.EXIT_WORKER_FAILED
    assert "disconnect" in client.calls
    assert sender.closed


async def test_deaf_watchdog_exits_6_through_the_drain(settings_factory, monkeypatch):
    settings = settings_factory()
    writers = _capture_writer(monkeypatch)
    sender = FakeSender()

    async def deaf_watchdog(state, probe, paced, received, on_deaf, **kwargs):
        on_deaf()

    monkeypatch.setattr(main_module, "run_watchdog", deaf_watchdog)
    client = WaitingClient()

    code = await asyncio.wait_for(_run(settings, client, sender), timeout=20)

    assert code == main_module.EXIT_DEAF == 6
    assert "disconnect" in client.calls
    await _assert_closed(writers[0])
    assert sender.closed


class _AlwaysDestinationError(FakeSender):
    async def send_text(self, chat_id, text, **kwargs):
        await super().send_text(chat_id, text, **kwargs)
        raise DestinationError("chat not found")


async def test_bot_api_failure_never_stops_ingest(settings_factory, make_event):
    settings = settings_factory()
    await _seed_rules(settings)
    sender = _AlwaysDestinationError()
    events_ = [
        _event(make_event, ALLOWED_CHAT, 1, "Нужен ремонт квартиры", sender_id=111),
        _event(make_event, ALLOWED_CHAT, 2, "Срочно ремонт офиса", sender_id=222),
    ]
    client = UntilClient(lambda: bool(_cards(sender)), events=events_)
    before = set(asyncio.all_tasks())

    code = await asyncio.wait_for(_run(settings, client, sender), timeout=30)

    assert code == EXIT_OK  # a failing sender never ends the service
    assert not client.timed_out
    leads = await _query(settings, "SELECT message_id, tg_notified_at FROM leads ORDER BY 1")
    assert leads == [(1, None), (2, None)]  # committed and still pending
    assert _leftover_tasks(before) == []
    assert sender.closed


class _HoldingSender(FakeSender):
    """Holds every card in flight until ``release`` is set."""

    def __init__(self) -> None:
        super().__init__()
        self.in_flight = asyncio.Event()
        self.release = asyncio.Event()
        self.finished: list[str] = []

    async def send_text(self, chat_id, text, **kwargs):
        if CARD_MARK not in text:
            return await super().send_text(chat_id, text, **kwargs)
        self.in_flight.set()
        await self.release.wait()
        message_id = await super().send_text(chat_id, text, **kwargs)
        self.finished.append(text)
        return message_id


async def test_stop_during_an_in_flight_send_finishes_and_marks_it(
    settings_factory, make_event, monkeypatch
):
    settings = settings_factory()
    await _seed_rules(settings)
    writers = _capture_writer(monkeypatch)
    sender = _HoldingSender()

    class DisconnectReleasesLate(UntilClient):
        async def disconnect(self) -> None:
            await super().disconnect()
            # The send ends only after the drain has already begun to wait for it.
            asyncio.get_running_loop().call_later(0.3, sender.release.set)

    client = DisconnectReleasesLate(
        sender.in_flight.is_set,
        events=[_event(make_event, ALLOWED_CHAT, 1, "Нужен ремонт квартиры", sender_id=111)],
    )

    code = await asyncio.wait_for(_run(settings, client, sender), timeout=30)

    assert code == EXIT_OK
    assert not client.timed_out
    assert len(sender.finished) == 1  # the card on the wire completed
    await _assert_closed(writers[0])
    (row,) = await _query(settings, "SELECT tg_notified_at FROM leads")
    assert row[0] is not None  # and its mark committed before the connection closed
    assert sender.closed


async def test_digest_and_silence_and_watchdog_tasks_are_cancelled_during_shutdown(
    settings_factory, monkeypatch
):
    settings = settings_factory()
    started: set[str] = set()
    cancelled: set[str] = set()

    def forever(name: str):
        async def task(*args, **kwargs):
            started.add(name)
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                cancelled.add(name)
                raise

        return task

    for name in ("run_digest", "run_silence_monitor", "run_watchdog"):
        monkeypatch.setattr(main_module, name, forever(name))
    client = UntilClient(lambda: len(started) == 3)
    before = set(asyncio.all_tasks())

    code = await asyncio.wait_for(_run(settings, client), timeout=30)

    assert code == EXIT_OK
    assert not client.timed_out
    assert started == cancelled == {"run_digest", "run_silence_monitor", "run_watchdog"}
    assert _leftover_tasks(before) == []


async def test_restart_over_the_same_database_resends_nothing(
    settings_factory, make_event, monkeypatch
):
    settings = settings_factory()
    await _seed_rules(settings)
    first_sender = FakeSender()
    first = UntilClient(
        lambda: bool(_cards(first_sender)),
        events=[_event(make_event, ALLOWED_CHAT, 1, "Нужен ремонт квартиры", sender_id=111)],
    )
    assert await asyncio.wait_for(_run(settings, first, first_sender), timeout=30) == EXIT_OK
    assert not first.timed_out
    assert len(_cards(first_sender)) == 1

    passes: list[int] = []
    real_pass = outbox_module.notify_pass

    async def counting_pass(*args, **kwargs):
        result = await real_pass(*args, **kwargs)
        passes.append(1)
        return result

    monkeypatch.setattr(outbox_module, "notify_pass", counting_pass)
    second_sender = FakeSender()
    second = UntilClient(lambda: bool(passes) and bool(_startup_notices(second_sender)))

    assert await asyncio.wait_for(_run(settings, second, second_sender), timeout=30) == EXIT_OK

    assert not second.timed_out
    assert _cards(second_sender) == []  # the delivered lead is not sent again
    (notice,) = _startup_notices(second_sender)
    assert notice.text == render_startup_notice(1, 0)  # nothing is left unsent


async def test_unauthorized_path_has_no_watchdog_and_no_leftover_task(
    settings_factory, monkeypatch
):
    settings = settings_factory()
    writers = _capture_writer(monkeypatch)
    started: list[str] = []

    async def watchdog(*args, **kwargs):
        started.append("run_watchdog")

    monkeypatch.setattr(main_module, "run_watchdog", watchdog)
    sender = FakeSender()
    client = FakeClient(authorized=False)
    before = set(asyncio.all_tasks())

    code = await _run(settings, client, sender)

    assert code == EXIT_NOT_AUTHORIZED
    assert client.handlers == []  # no ingest handler and no Raw stamp
    assert started == []
    assert _startup_notices(sender) == []
    assert _leftover_tasks(before) == []
    await _assert_closed(writers[0])
    assert sender.closed
