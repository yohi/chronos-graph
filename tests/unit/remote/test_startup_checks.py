"""起動前検証 (オフライン強制・Pilot 構成・モデル同一性) のテスト。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from context_store.config import Settings
from context_store.remote.startup_checks import (
    RemoteConfigError,
    enforce_offline_env,
    validate_remote_settings,
)


@pytest.fixture
def model_dir(tmp_path: Path) -> Path:
    d = tmp_path / "models" / "ruri-v3-310m"
    d.mkdir(parents=True)
    (d / "modules.json").write_text("[]")
    (d / "config.json").write_text("{}")
    manifest = {"repo_id": "cl-nagoya/ruri-v3-310m", "revision": "abc123", "dimension": 768}
    (d / "chronos-model.json").write_text(json.dumps(manifest))
    return d


def settings_for(model_dir: Path, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "remote_enabled": True,
        "storage_backend": "sqlite",
        "cache_backend": "inmemory",
        "embedding_provider": "local-model",
        "local_model_name": str(model_dir),
        "embedding_dimension": 768,
        "remote_model_revision": "abc123",
        "remote_allowed_hosts": ["chronos.lan:8443"],
        "remote_credentials_file": "/run/chronos/credentials/registry.json",
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)  # type: ignore[call-arg]


@pytest.mark.parametrize("var", ["HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE"])
def test_offline_env_unset_becomes_one(var: str) -> None:
    env: dict[str, str] = {}
    enforce_offline_env(env)
    assert env == {"HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1"}


def test_offline_env_one_accepted() -> None:
    env = {"HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1"}
    enforce_offline_env(env)
    assert env == {"HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1"}


@pytest.mark.parametrize("var", ["HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE"])
@pytest.mark.parametrize("value", ["0", "false", "", "yes"])
def test_offline_env_disabling_values_rejected(var: str, value: str) -> None:
    with pytest.raises(RemoteConfigError, match=var):
        enforce_offline_env({var: value})


def test_valid_pilot_settings_pass(model_dir: Path) -> None:
    validate_remote_settings(settings_for(model_dir))


@pytest.mark.parametrize(
    ("overrides", "needle"),
    [
        ({"remote_enabled": False}, "REMOTE_ENABLED"),
        ({"log_level": "DEBUG"}, "LOG_LEVEL"),
        ({"storage_backend": "postgres", "postgres_password": "x"}, "STORAGE_BACKEND"),
        ({"cache_backend": "redis"}, "CACHE_BACKEND"),
        ({"embedding_provider": "openai", "openai_api_key": "sk"}, "EMBEDDING_PROVIDER"),
        ({"remote_allowed_hosts": []}, "REMOTE_ALLOWED_HOSTS"),
        ({"remote_credentials_file": ""}, "REMOTE_CREDENTIALS_FILE"),
        ({"remote_shutdown_grace_seconds": 30}, "REMOTE_SHUTDOWN_GRACE_SECONDS"),
        ({"remote_model_revision": ""}, "REMOTE_MODEL_REVISION"),
        ({"remote_model_revision": "other"}, "REMOTE_MODEL_REVISION"),
        ({"embedding_dimension": 1024}, "EMBEDDING_DIMENSION"),
        ({"local_model_name": "cl-nagoya/ruri-v3-310m"}, "LOCAL_MODEL_NAME"),
        ({"local_model_name": "models/ruri"}, "LOCAL_MODEL_NAME"),
    ],
)
def test_invalid_settings_rejected(model_dir: Path, overrides: dict[str, Any], needle: str) -> None:
    with pytest.raises(RemoteConfigError, match=needle):
        validate_remote_settings(settings_for(model_dir, **overrides))


@pytest.mark.parametrize(
    "missing", ["dir", "modules.json", "config.json", "chronos-model.json", "bad-manifest"]
)
def test_model_directory_checks(model_dir: Path, missing: str) -> None:
    if missing == "dir":
        settings = settings_for(model_dir.parent / "absent")
    elif missing == "bad-manifest":
        (model_dir / "chronos-model.json").write_text("{not json")
        settings = settings_for(model_dir)
    else:
        (model_dir / missing).unlink()
        settings = settings_for(model_dir)
    with pytest.raises(RemoteConfigError, match="LOCAL_MODEL_NAME"):
        validate_remote_settings(settings)


def test_error_messages_do_not_leak_paths(model_dir: Path) -> None:
    with pytest.raises(RemoteConfigError) as exc:
        validate_remote_settings(settings_for(model_dir / "nope"))
    assert str(model_dir) not in str(exc.value)
