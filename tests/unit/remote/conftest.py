"""Remote MCP テスト用の共有ヘルパー。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
import uvicorn
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client
from starlette.types import ASGIApp


@asynccontextmanager
async def run_asgi(app: ASGIApp) -> AsyncIterator[str]:
    """ASGI アプリを 127.0.0.1 の空きポートで起動し、ベース URL を返す。"""
    config = uvicorn.Config(app, host="127.0.0.1", port=0, lifespan="on", log_level="warning")
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    try:
        while not server.started:
            if task.done():
                task.result()
                raise RuntimeError("server failed to start")
            await asyncio.sleep(0.01)
        port = server.servers[0].sockets[0].getsockname()[1]
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        await task


@asynccontextmanager
async def sdk_client(url: str, token: str | None = None) -> AsyncIterator[ClientSession]:
    """MCP SDK の Streamable HTTP クライアントセッションを初期化して返す。"""
    headers = {"Authorization": f"Bearer {token}"} if token is not None else {}
    async with httpx.AsyncClient(headers=headers, timeout=30) as http_client:
        async with streamable_http_client(url, http_client=http_client) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                yield session


# ---------------------------------------------------------------------------
# Remote アプリ用の共有 fixture
# ---------------------------------------------------------------------------

import json  # noqa: E402
import os  # noqa: E402
from collections.abc import Iterator  # noqa: E402
from pathlib import Path  # noqa: E402
from typing import Any  # noqa: E402
from unittest.mock import patch  # noqa: E402

import pytest  # noqa: E402
from pydantic import SecretStr  # noqa: E402

from context_store.config import Settings  # noqa: E402
from context_store.remote.credentials import hash_token  # noqa: E402
from tests.conftest import make_mock_embedding_provider  # noqa: E402

TOKENS = {
    "cred-a": "cgr_token-a",
    "cred-b": "cgr_token-b",
    "cred-x": "cgr_token-x",
    "cred-ro": "cgr_token-ro",
    "cred-revoked": "cgr_token-revoked",
    "cred-expired": "cgr_token-expired",
}


def registry_document(overrides: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
    overrides = overrides or {}
    creds = []
    for cid, token in TOKENS.items():
        entry: dict[str, Any] = {
            "id": cid,
            "principal": f"principal-{cid}",
            "token_sha256": hash_token(token),
            "project": "pilot-denied" if cid == "cred-x" else "pilot-synthetic",
            "tools": ["memory_search"] if cid == "cred-ro" else ["memory_save", "memory_search"],
            "expires_at": "2000-01-01T00:00:00Z"
            if cid == "cred-expired"
            else "2099-01-01T00:00:00Z",
            "revoked": cid == "cred-revoked",
        }
        entry.update(overrides.get(cid, {}))
        creds.append(entry)
    return {"version": 1, "projects": ["pilot-synthetic", "pilot-denied"], "credentials": creds}


def write_registry(path: Path, doc: dict[str, Any] | str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(doc if isinstance(doc, str) else json.dumps(doc))
    os.chmod(tmp, 0o440)
    os.replace(tmp, path)


@pytest.fixture
def registry_path(tmp_path: Path) -> Path:
    directory = tmp_path / "credentials"
    directory.mkdir(mode=0o750)
    path = directory / "registry.json"
    write_registry(path, registry_document())
    return path


@pytest.fixture
def remote_settings(tmp_path: Path, registry_path: Path) -> Settings:
    return Settings(
        _env_file=None,  # type: ignore[call-arg]
        storage_backend="sqlite",
        sqlite_db_path=str(tmp_path / "remote.db"),
        cache_backend="inmemory",
        embedding_provider="openai",
        openai_api_key=SecretStr("test-key"),
        embedding_dimension=16,
        graph_enabled=True,
        graph_sync_mode="sync",
        remote_enabled=True,
        remote_allowed_hosts=["127.0.0.1:*"],
        remote_credentials_file=str(registry_path),
        remote_request_timeout_seconds=5,
        remote_shutdown_grace_seconds=13,
    )


@pytest.fixture
def mock_embeddings() -> Iterator[None]:
    with patch(
        "context_store.embedding.create_embedding_provider",
        return_value=make_mock_embedding_provider(dim=16),
    ):
        yield
