"""Remote log boundary and audit log (spec §6.5).

The remote entry point installs one root handler carrying ``RemoteLogFilter``.
Records from ``context_store.remote.*`` pass unchanged: those loggers only
emit allow-listed fields. Every other record is dropped below WARNING and, at
WARNING or above, reduced to ``"<logger> <LEVEL> <exception class or '-'>"``.
Stdio-shared log statements are not edited; the boundary is this filter.
"""

from __future__ import annotations

import json
import logging
import sys
from datetime import UTC, datetime
from typing import TextIO

REMOTE_PREFIX = "context_store.remote"
AUDIT_LOGGER = "context_store.remote.audit"
AUDIT_FIELDS = (
    "credential_id",
    "principal",
    "tool",
    "decision",
    "duration_ms",
    "result_count",
    "saved_count",
)
FORMAT = "%(name)s %(levelname)s %(message)s"

_audit_logger = logging.getLogger(AUDIT_LOGGER)
_handler: logging.Handler | None = None


def _is_remote(name: str) -> bool:
    return name == REMOTE_PREFIX or name.startswith(REMOTE_PREFIX + ".")


class RemoteLogFilter(logging.Filter):
    """Drop or reduce every non-remote record so no payload text is emitted."""

    def filter(self, record: logging.LogRecord) -> bool:
        if _is_remote(record.name):
            return True
        if record.levelno < logging.WARNING:
            return False
        exc_type = record.exc_info[0] if record.exc_info else None
        record.msg = exc_type.__name__ if exc_type is not None else "-"
        record.args = None
        record.exc_info = None
        record.exc_text = None
        record.stack_info = None
        return True


def enforce_log_boundary() -> None:
    """Route non-remote loggers that own handlers through the root boundary.

    Libraries such as torch and transformers attach their own stderr handlers
    with ``propagate=False``, which would bypass the root filter. No-op unless
    ``install_remote_logging`` has run.
    """
    if _handler is None:
        return
    for logger in list(logging.Logger.manager.loggerDict.values()):
        if not isinstance(logger, logging.Logger) or _is_remote(logger.name):
            continue
        if logger.handlers or not logger.propagate:
            logger.handlers.clear()
            logger.propagate = True


def install_remote_logging(level: str, stream: TextIO | None = None) -> None:
    """Install the single filtered root handler for the remote process."""
    global _handler
    root = logging.getLogger()
    handler = logging.StreamHandler(stream if stream is not None else sys.stderr)
    handler.setFormatter(logging.Formatter(FORMAT))
    handler.addFilter(RemoteLogFilter())
    root.handlers[:] = [handler]
    root.setLevel(level)
    _audit_logger.setLevel(logging.INFO)  # audit lines are kept at any LOG_LEVEL
    _handler = handler
    logging.captureWarnings(True)
    enforce_log_boundary()


def uninstall_for_tests() -> None:
    """Forget the installed handler (test isolation only)."""
    global _handler
    _handler = None


def audit(**fields: object) -> None:
    """Emit one audit line with allow-listed fields; missing fields are null."""
    unknown = set(fields) - set(AUDIT_FIELDS)
    if unknown:
        raise ValueError(f"audit fields not allowed: {sorted(unknown)}")
    record: dict[str, object] = {"ts": datetime.now(UTC).isoformat()}
    record.update({name: fields.get(name) for name in AUDIT_FIELDS})
    _audit_logger.info(json.dumps(record, separators=(",", ":")))
