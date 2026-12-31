import os
import subprocess
import sys
import time

import filelock
import pytest

from context_store.utils.stale_lock import StaleAwareFileLock


def test_released_lock_can_be_acquired_again(tmp_path):
    """Release hands the lock over, whether or not the file stays on disk."""
    lock_path = tmp_path / "test.lock"
    with StaleAwareFileLock(lock_path):
        pass

    other = StaleAwareFileLock(lock_path)
    other.acquire(timeout=0.3)
    other.release()


def test_held_lock_is_never_taken_over_however_old_the_file_is(tmp_path):
    """A live holder keeps the lock even after the lock file looks ancient."""
    lock_path = tmp_path / "test.lock"
    holder = StaleAwareFileLock(lock_path)
    holder.acquire()
    try:
        ten_hours_ago = time.time() - 36_000
        os.utime(lock_path, (ten_hours_ago, ten_hours_ago))

        contender = StaleAwareFileLock(lock_path)
        with pytest.raises(filelock.Timeout):
            contender.acquire(timeout=0.3)
    finally:
        holder.release()


def test_lock_of_a_killed_process_can_be_acquired(tmp_path):
    """A crashed holder does not block the next process."""
    lock_path = tmp_path / "test.lock"
    script = (
        "import sys, time\n"
        "from context_store.utils.stale_lock import StaleAwareFileLock\n"
        "lock = StaleAwareFileLock(sys.argv[1])\n"  # keep a reference: GC releases
        "lock.acquire()\n"
        "print('held', flush=True)\n"
        "time.sleep(60)\n"
    )
    child = subprocess.Popen(  # noqa: S603
        [sys.executable, "-c", script, str(lock_path)], stdout=subprocess.PIPE, text=True
    )
    try:
        assert child.stdout is not None
        assert child.stdout.readline().strip() == "held"
        contender = StaleAwareFileLock(lock_path)
        with pytest.raises(filelock.Timeout):
            contender.acquire(timeout=0.3)
    finally:
        child.kill()
        child.wait(timeout=10)

    lock = StaleAwareFileLock(lock_path)
    lock.acquire(timeout=5.0)
    lock.release()


def test_lock_held_through_filelock_is_respected(tmp_path):
    """The wrapper excludes, and is excluded by, a plain FileLock."""
    lock_path = tmp_path / "test.lock"
    real_lock = filelock.FileLock(str(lock_path), timeout=5)
    real_lock.acquire()
    try:
        contender = StaleAwareFileLock(lock_path)
        with pytest.raises(filelock.Timeout):
            contender.acquire(timeout=0.1)
    finally:
        real_lock.release()


def test_acquire_refreshes_the_lock_file_time(tmp_path):
    """Releases up to 3.4.1 delete a lock file older than 600s, even while it is held."""
    lock_path = tmp_path / "test.lock"
    with StaleAwareFileLock(lock_path):
        pass
    if lock_path.exists():  # some platforms delete the file on release
        ten_hours_ago = time.time() - 36_000
        os.utime(lock_path, (ten_hours_ago, ten_hours_ago))

    with StaleAwareFileLock(lock_path):
        assert time.time() - lock_path.stat().st_mtime < 60
