"""
StaleAwareFileLock: cross-process file lock with a bounded wait.

With a native OS lock, the kernel releases the lock when the holder exits, so a
leftover lock file blocks nobody. Where flock reports ENOSYS, filelock falls
back to a marker file and reclaims it only in limited cases (see SPEC.md,
"Recovery limits of the fallback lock"); otherwise the lock stays held.

Never delete a lock file because it looks old: the file time says nothing about
whether the holder is alive.

The file time is refreshed once on acquire because releases up to 3.4.1 delete
a lock file older than their stale timeout. Running them against the same
database as this release is still unsupported.
"""

from __future__ import annotations

import logging
import os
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
        try:
            os.utime(self._lock_path)
        except OSError as exc:
            logger.warning("Failed to refresh lock file time %s: %s", self._lock_path, exc)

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
