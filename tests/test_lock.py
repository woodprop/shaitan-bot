"""Instance lock (SESS-02) across real processes; works on the msvcrt and fcntl backends."""

from __future__ import annotations

import pytest

from shaitan.session import InstanceLock, LockHeldError, acquire_lock, ensure_state_dir


def test_second_process_is_refused_with_the_path(tmp_path, lock_holder):
    lock_path = tmp_path / "shaitan.lock"
    lock_holder(lock_path)

    with pytest.raises(LockHeldError) as info:
        acquire_lock(lock_path)

    assert info.value.path == lock_path
    assert str(info.value) == (
        f"Another instance is holding the lock at {lock_path}; refusing to start."
    )


def test_lock_is_acquirable_after_holder_releases(tmp_path, lock_holder):
    lock_path = tmp_path / "shaitan.lock"
    holder = lock_holder(lock_path)
    with pytest.raises(LockHeldError):
        acquire_lock(lock_path)

    holder.send("release")
    assert holder.readline() == "RELEASED"
    assert holder.proc.poll() is None  # still alive; only the lock was dropped

    lock = acquire_lock(lock_path)
    try:
        assert lock.held
    finally:
        lock.release()


def test_lock_is_acquirable_after_holder_is_killed(tmp_path, lock_holder):
    # kill -9 semantics: the kernel drops the lock, no manual cleanup.
    lock_path = tmp_path / "shaitan.lock"
    holder = lock_holder(lock_path)
    with pytest.raises(LockHeldError):
        acquire_lock(lock_path)

    holder.kill()

    lock = acquire_lock(lock_path)
    try:
        assert lock.held
    finally:
        lock.release()


def test_same_process_second_acquire_is_refused(tmp_path):
    lock_path = tmp_path / "shaitan.lock"
    with acquire_lock(lock_path) as first:
        assert first.held
        with pytest.raises(LockHeldError):
            InstanceLock(lock_path).acquire()
    # Released by the context manager.
    again = acquire_lock(lock_path)
    again.release()


def test_release_is_idempotent(tmp_path):
    lock = acquire_lock(tmp_path / "shaitan.lock")
    lock.release()
    lock.release()
    assert not lock.held


def test_no_pid_file_is_written(tmp_path):
    lock_path = tmp_path / "shaitan.lock"
    lock = acquire_lock(lock_path)
    try:
        assert lock_path.stat().st_size == 0
    finally:
        lock.release()


def test_acquire_lock_creates_missing_parent_directories(tmp_path):
    lock_path = tmp_path / "a" / "b" / "shaitan.lock"
    lock = acquire_lock(lock_path)
    try:
        assert lock_path.exists()
    finally:
        lock.release()


def test_ensure_state_dir_is_idempotent_and_nested(tmp_path):
    target = tmp_path / "x" / "y"
    assert ensure_state_dir(target) == target
    assert target.is_dir()
    assert ensure_state_dir(target) == target
