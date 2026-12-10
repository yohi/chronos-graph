"""Fail-closed startup validation for ``context-store-remote``.

Error messages name only the failed check, never paths or values.
"""

from __future__ import annotations

import json
from collections.abc import MutableMapping
from pathlib import Path

from context_store.config import Settings
from context_store.remote.limits import minimum_shutdown_grace

OFFLINE_VARIABLES = ("HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE")
MODEL_REQUIRED_FILES = ("modules.json", "config.json", "chronos-model.json")


class RemoteConfigError(Exception):
    """Startup refused; the message names the failed check only."""


def enforce_offline_env(environ: MutableMapping[str, str]) -> None:
    """Force model libraries offline; refuse any attempt to disable it."""
    for name in OFFLINE_VARIABLES:
        value = environ.get(name)
        if value is None:
            environ[name] = "1"
        elif value != "1":
            raise RemoteConfigError(f"{name} must be unset or '1' in remote mode")


def _validate_model(settings: Settings) -> None:
    model_path = Path(settings.local_model_name)
    if not model_path.is_absolute() or not model_path.is_dir():
        raise RemoteConfigError("LOCAL_MODEL_NAME must be an absolute path to a local model")
    for name in MODEL_REQUIRED_FILES:
        if not (model_path / name).is_file():
            raise RemoteConfigError(f"LOCAL_MODEL_NAME is missing {name}")
    try:
        manifest = json.loads((model_path / "chronos-model.json").read_text())
    except (OSError, ValueError):
        raise RemoteConfigError("LOCAL_MODEL_NAME has an unreadable chronos-model.json") from None
    if not isinstance(manifest, dict) or not {"repo_id", "revision", "dimension"} <= set(manifest):
        raise RemoteConfigError("LOCAL_MODEL_NAME has an invalid chronos-model.json")
    if not settings.remote_model_revision or manifest["revision"] != settings.remote_model_revision:
        raise RemoteConfigError("REMOTE_MODEL_REVISION does not match the model manifest")
    if manifest["dimension"] != settings.embedding_dimension:
        raise RemoteConfigError("EMBEDDING_DIMENSION does not match the model manifest")


def validate_remote_settings(settings: Settings) -> None:
    if not settings.remote_enabled:
        raise RemoteConfigError("REMOTE_ENABLED must be true")
    if settings.log_level == "DEBUG":
        raise RemoteConfigError("LOG_LEVEL=DEBUG is not allowed in remote mode")
    if settings.storage_backend != "sqlite":
        raise RemoteConfigError("STORAGE_BACKEND must be sqlite in the remote pilot")
    if settings.cache_backend != "inmemory":
        raise RemoteConfigError("CACHE_BACKEND must be inmemory in the remote pilot")
    if settings.embedding_provider != "local-model":
        raise RemoteConfigError("EMBEDDING_PROVIDER must be local-model in the remote pilot")
    if not settings.remote_allowed_hosts:
        raise RemoteConfigError("REMOTE_ALLOWED_HOSTS must not be empty")
    if not settings.remote_credentials_file:
        raise RemoteConfigError("REMOTE_CREDENTIALS_FILE must be set")
    if settings.remote_shutdown_grace_seconds < minimum_shutdown_grace(settings):
        raise RemoteConfigError(
            "REMOTE_SHUTDOWN_GRACE_SECONDS must be at least REMOTE_REQUEST_TIMEOUT_SECONDS + 8"
        )
    if not settings.remote_model_revision:
        raise RemoteConfigError("REMOTE_MODEL_REVISION must be set")
    _validate_model(settings)
