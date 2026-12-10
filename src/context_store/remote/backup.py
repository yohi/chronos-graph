"""Consistent online SQLite backup for the remote pilot (spec §6.7)."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path


class BackupError(Exception):
    """Backup refused or failed; the message never contains paths."""


def backup_sqlite(src_path: Path, dest_path: Path) -> None:
    """Copy ``src_path`` to a new ``dest_path`` using the SQLite online backup API.

    The source is opened read-only on a separate connection, so the copy is
    consistent while the server keeps writing. The destination must not
    exist; it is created with mode 0600.
    """
    if not src_path.is_file():
        raise BackupError("source database does not exist")
    try:
        fd = os.open(dest_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        raise BackupError("destination already exists") from None
    except OSError:
        raise BackupError("destination cannot be created") from None
    os.close(fd)
    try:
        src = sqlite3.connect(f"{src_path.resolve().as_uri()}?mode=ro", uri=True)
        try:
            dest = sqlite3.connect(dest_path)
            try:
                src.backup(dest)
            finally:
                dest.close()
        finally:
            src.close()
        os.chmod(dest_path, 0o600)
    except (sqlite3.Error, OSError):
        dest_path.unlink(missing_ok=True)
        raise BackupError("backup failed") from None
