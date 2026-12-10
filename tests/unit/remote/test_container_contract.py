"""コンテナ成果物の静的契約テスト (spec §6.6)。"""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3] / "docker" / "remote"
DOCKERFILE = ROOT / "Dockerfile"
COMPOSE = ROOT / "compose.example.yml"
DOWNLOAD = ROOT / "download_model.py"


@pytest.fixture(scope="module")
def dockerfile() -> str:
    return DOCKERFILE.read_text()


@pytest.fixture(scope="module")
def service() -> dict[str, Any]:
    doc = yaml.safe_load(COMPOSE.read_text())
    (svc,) = doc["services"].values()
    return dict(svc)


def test_every_base_image_is_pinned_by_digest(dockerfile: str) -> None:
    froms = re.findall(r"^FROM\s+(\S+)", dockerfile, flags=re.MULTILINE)
    assert froms
    for image in froms:
        assert re.fullmatch(r"python:3\.12-slim@sha256:[0-9a-f]{64}", image), image


def test_frozen_sync_without_dev(dockerfile: str) -> None:
    assert "uv sync --frozen --no-dev --extra remote" in dockerfile


def test_model_revision_required(dockerfile: str) -> None:
    assert re.search(r"^ARG MODEL_REVISION$", dockerfile, flags=re.MULTILINE)
    assert 'test -n "$MODEL_REVISION"' in dockerfile


def test_runtime_user_and_env(dockerfile: str) -> None:
    assert re.search(r"^USER 10001:10001$", dockerfile, flags=re.MULTILINE)
    for expected in (
        "HF_HUB_OFFLINE=1",
        "TRANSFORMERS_OFFLINE=1",
        "LOCAL_MODEL_NAME=/opt/models/ruri-v3-310m",
        "EMBEDDING_DIMENSION=768",
        "REMOTE_MODEL_REVISION=",
        "SQLITE_DB_PATH=/data/memories.db",
        "REMOTE_CREDENTIALS_FILE=/run/chronos/credentials/registry.json",
        "REMOTE_ENABLED=true",
    ):
        assert expected in dockerfile, expected


def test_healthcheck_and_entrypoint(dockerfile: str) -> None:
    healthcheck = re.search(r"^HEALTHCHECK.*$(?:\n\s+.*$)*", dockerfile, flags=re.MULTILINE)
    assert healthcheck and "/readyz" in healthcheck.group(0)
    assert re.search(r'^ENTRYPOINT \["context-store-remote"\]$', dockerfile, flags=re.MULTILINE)


def test_download_model_writes_manifest() -> None:
    source = DOWNLOAD.read_text()
    ast.parse(source)
    assert "snapshot_download" in source
    assert 'repo_id="cl-nagoya/ruri-v3-310m"' in source or "cl-nagoya/ruri-v3-310m" in source
    assert "chronos-model.json" in source
    for key in ('"repo_id"', '"revision"', '"dimension"'):
        assert key in source
    assert "768" in source


def test_compose_has_no_literal_secrets() -> None:
    text = COMPOSE.read_text()
    assert not re.search(r"cgr_[A-Za-z0-9_-]{8,}", text)
    assert not re.search(r"(?i)(api[_-]?key|password|token)\s*[:=]\s*\S+", text)


def test_compose_publishes_loopback_only(service: dict[str, Any]) -> None:
    ports = service["ports"]
    assert ports
    assert all(str(port).startswith("127.0.0.1:") for port in ports)


def test_compose_runtime_hardening(service: dict[str, Any]) -> None:
    assert service["read_only"] is True
    assert "/tmp" in service["tmpfs"]  # noqa: S108 - compose tmpfs target
    assert service["stop_grace_period"] == "60s"
    assert service["mem_limit"]
    assert service["cpus"]


def test_compose_credentials_directory_mount(service: dict[str, Any]) -> None:
    mounts = [str(v) for v in service["volumes"]]
    creds = [m for m in mounts if ":/run/chronos/credentials" in m]
    assert creds == [m for m in creds if m.endswith(":/run/chronos/credentials:ro")]
    assert len(creds) == 1
    assert not any("registry.json" in m.split(":")[1] for m in mounts if ":" in m)


def test_runtime_workdir_is_writable_data(dockerfile: str) -> None:
    # LifecycleManager は相対パス ".lifecycle.lock" を使う。読み取り専用ルートでは失敗する。
    final_stage = dockerfile.rsplit("\nFROM ", 1)[1]
    assert re.search(r"^WORKDIR /data$", final_stage, flags=re.MULTILINE)
