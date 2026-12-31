"""
StaleAwareFileLock: cross-process file lock that survives crashed holders.

Recovery from a dead holder is left to the operating system: the kernel drops
the lock when the process exits, so a leftover lock file does not block anyone.
On filesystems without flock, filelock falls back to a marker-based lock and
checks the holder itself.

Never delete a lock file because it looks old. A live holder does not refresh
the file, so deleting it lets a second process lock the same path.
"""

from __future__ import annotations

import logging
from pathlib import Path

import filelock

logger = logging.getLogger(__name__)


class StaleAwareFileLock:
    """Exclusive file lock with a bounded wait."""

    def __init__(self, lock_path: str | Path, timeout: float = 10.0) -> None:
        self._lock_path = Path(lock_path)
        self._timeout = timeout
        self._lock = filelock.FileLock(str(lock_path))

    def acquire(self, timeout: float | None = None) -> None:
        """Acquire the lock, raising ``filelock.Timeout`` if the wait runs out."""
        effective_timeout = timeout if timeout is not None else self._timeout
        self._lock.acquire(timeout=effective_timeout, poll_interval=0.05)

    def release(self) -> None:
        """Release the lock."""
        try:
            self._lock.release()
        except RuntimeError as exc:
            logger.warning("Failed to release file lock %s: %s", self._lock_path, exc)

    def __enter__(self) -> "StaleAwareFileLock":
        self.acquire()
        return self

    def __exit__(self, *args: object) -> None:
        self.release()
