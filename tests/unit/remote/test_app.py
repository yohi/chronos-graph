"""Remote アプリ (FastMCP + Starlette) の HTTP/MCP レベルのテスト。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from mcp import types

from context_store.config import Settings
from context_store.models.memory import SourceType
from context_store.remote.app import build_remote_app
from context_store.remote.credentials import CredentialRegistry
from context_store.remote.runtime import RemoteRuntime
from context_store.server import ChronosServer
from tests.unit.remote.conftest import (
    TOKENS,
    registry_document,
    run_asgi,
    sdk_client,
    write_registry,
)

pytestmark = pytest.mark.usefixtures("mock_embeddings")
SENTINEL = "SENTINEL-guard-7f3a"
HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


def auth(cid: str = "cred-a") -> dict[str, str]:
    return {**HEADERS, "Authorization": f"Bearer {TOKENS[cid]}"}


def build(settings: Settings) -> tuple[Any, ChronosServer]:
    server = ChronosServer(settings=settings)
    runtime = RemoteRuntime(server, settings)
    registry = CredentialRegistry(Path(settings.remote_credentials_file))
    return build_remote_app(settings, runtime, registry), server


def text(result: types.CallToolResult) -> str:
    content = result.content[0]
    assert isinstance(content, types.TextContent)
    return content.text


@pytest.mark.asyncio
async def test_list_tools_exposes_only_two(remote_settings: Settings) -> None:
    app, _ = build(remote_settings)
    async with run_asgi(app) as base, sdk_client(f"{base}/mcp", TOKENS["cred-a"]) as s:
        tools = {t.name: t for t in (await s.list_tools()).tools}
    assert set(tools) == {"memory_save", "memory_search"}
    assert "memory_type" not in tools["memory_search"].inputSchema["properties"]
    source = tools["memory_save"].inputSchema["properties"]["source"]
    assert source["enum"] == ["conversation", "manual"]


@pytest.mark.asyncio
async def test_save_then_search_same_project(remote_settings: Settings) -> None:
    app, server = build(remote_settings)
    async with run_asgi(app) as base:
        async with sdk_client(f"{base}/mcp", TOKENS["cred-a"]) as s:
            saved = await s.call_tool("memory_save", {"content": "remote pilot fact alpha"})
            assert not saved.isError
            found = await s.call_tool("memory_search", {"query": "remote pilot fact alpha"})
        payload = json.loads(text(found))
        hits = [r for r in payload["results"] if r["content"] == "remote pilot fact alpha"]
        assert hits
        assert server.orchestrator is not None
        memory_id = hits[0]["memory_id"]
        stored = await server.orchestrator._storage.get_memory(memory_id)
        assert stored is not None and stored.project == "pilot-synthetic"


@pytest.mark.asyncio
async def test_search_never_returns_other_project(remote_settings: Settings) -> None:
    app, server = build(remote_settings)
    async with run_asgi(app) as base:
        assert server.orchestrator is not None
        await server.orchestrator.save(
            "confidential denied project note",
            source_type=SourceType.MANUAL,
            metadata={"project": "pilot-denied"},
        )
        async with sdk_client(f"{base}/mcp", TOKENS["cred-a"]) as s:
            found = await s.call_tool(
                "memory_search", {"query": "confidential denied project note"}
            )
    assert json.loads(text(found))["results"] == []


@pytest.mark.asyncio
async def test_rejected_search_does_not_touch_access_records(remote_settings: Settings) -> None:
    app, server = build(remote_settings)
    async with run_asgi(app) as base:
        assert server.orchestrator is not None
        ids = await server.orchestrator.save(
            "access record probe",
            source_type=SourceType.MANUAL,
            metadata={"project": "pilot-synthetic"},
        )
        storage = server.orchestrator._storage
        before = await storage.get_memory(ids[0].memory_id)
        async with sdk_client(f"{base}/mcp", TOKENS["cred-a"]) as s:
            rejected = await s.call_tool(
                "memory_search", {"query": "access record probe", "memory_type": "semantic"}
            )
        after = await storage.get_memory(ids[0].memory_id)
    assert text(rejected) == "invalid_arguments"
    assert before is not None and after is not None
    assert (after.access_count, after.last_accessed_at) == (
        before.access_count,
        before.last_accessed_at,
    )


@pytest.mark.asyncio
async def test_search_storage_failure_is_internal_error(remote_settings: Settings) -> None:
    app, server = build(remote_settings)
    async with run_asgi(app) as base:
        assert server.orchestrator is not None
        storage = server.orchestrator._storage
        storage.vector_search = AsyncMock(side_effect=RuntimeError("db down"))  # type: ignore[method-assign]
        async with sdk_client(f"{base}/mcp", TOKENS["cred-a"]) as s:
            result = await s.call_tool("memory_search", {"query": "anything"})
    assert result.isError and text(result) == "internal_error"


@pytest.mark.asyncio
async def test_healthz_ok_and_readyz_ready(remote_settings: Settings) -> None:
    app, _ = build(remote_settings)
    async with run_asgi(app) as base, httpx.AsyncClient() as client:
        health = await client.get(f"{base}/healthz")
        ready = await client.get(f"{base}/readyz")
    assert (health.status_code, health.json()) == (200, {"status": "ok"})
    assert (ready.status_code, ready.json()) == (200, {"status": "ready"})


@pytest.mark.asyncio
async def test_readyz_tracks_registry_without_auth_calls(
    remote_settings: Settings, registry_path: Path
) -> None:
    app, _ = build(remote_settings)
    async with run_asgi(app) as base, httpx.AsyncClient() as client:
        write_registry(registry_path, "{")
        assert (await client.get(f"{base}/readyz")).status_code == 503
        registry_path.unlink()
        assert (await client.get(f"{base}/readyz")).status_code == 503
        denied = await client.post(
            f"{base}/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"}, headers=auth()
        )
        assert denied.status_code == 401
        write_registry(registry_path, registry_document())
        ready = await client.get(f"{base}/readyz")
        assert (ready.status_code, ready.json()) == (200, {"status": "ready"})
        ok = await client.post(
            f"{base}/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"}, headers=auth()
        )
        assert ok.status_code == 200


@pytest.mark.asyncio
async def test_readyz_not_ready_when_storage_probe_fails(remote_settings: Settings) -> None:
    app, server = build(remote_settings)
    async with run_asgi(app) as base, httpx.AsyncClient() as client:
        assert server.orchestrator is not None
        server.orchestrator.health_check = AsyncMock(return_value=False)  # type: ignore[method-assign]
        resp = await client.get(f"{base}/readyz")
    assert (resp.status_code, resp.json()) == (503, {"status": "not_ready"})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("extra", "status"),
    [({"Host": "evil.example"}, 421), ({"Origin": "https://evil.example"}, 403)],
    ids=["host", "origin"],
)
async def test_bad_host_and_origin_rejected(
    remote_settings: Settings, extra: dict[str, str], status: int
) -> None:
    app, _ = build(remote_settings)
    async with run_asgi(app) as base, httpx.AsyncClient() as client:
        resp = await client.post(
            f"{base}/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "memory_save", "arguments": {"content": "x"}},
            },
            headers={**auth(), **extra},
        )
    assert resp.status_code == status
    assert "saved" not in resp.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "code"),
    [
        (
            '{"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": 5, '
            f'"x": "{SENTINEL}"}}',
            -32600,
        ),
        (f"not json {SENTINEL}", -32700),
    ],
    ids=["invalid-request", "parse-error"],
)
async def test_request_guard_fixed_errors(remote_settings: Settings, body: str, code: int) -> None:
    app, _ = build(remote_settings)
    async with run_asgi(app) as base, httpx.AsyncClient() as client:
        resp = await client.post(f"{base}/mcp", content=body, headers=auth())
    assert resp.status_code == 400
    assert resp.json() == {
        "jsonrpc": "2.0",
        "id": None,
        "error": {"code": code, "message": "Invalid request"},
    }
    assert SENTINEL not in resp.text


@pytest.mark.asyncio
async def test_request_guard_rejects_large_body(remote_settings: Settings) -> None:
    app, _ = build(remote_settings)
    big = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {"p": "x" * 300_000}})
    async with run_asgi(app) as base, httpx.AsyncClient() as client:
        resp = await client.post(f"{base}/mcp", content=big, headers=auth())
    assert resp.status_code == 413


@pytest.mark.asyncio
@pytest.mark.parametrize("exc_type", [ConnectionError, TimeoutError, OSError])
async def test_search_graph_failure_is_internal_error(
    remote_settings: Settings, exc_type: type[Exception]
) -> None:
    """PR #387 F-001: グラフ探索の接続系障害は成功 (空結果) ではなく internal_error。"""
    app, server = build(remote_settings)
    async with run_asgi(app) as base:
        assert server.orchestrator is not None
        async with sdk_client(f"{base}/mcp", TOKENS["cred-a"]) as s:
            await s.call_tool("memory_save", {"content": "graph probe related fact"})
            graph = server.orchestrator._retrieval_pipeline.graph_traversal
            graph.graph_adapter.traverse = AsyncMock(  # type: ignore[method-assign]
                side_effect=exc_type(f"graph down {SENTINEL}")
            )
            result = await s.call_tool(
                "memory_search", {"query": "graph probe related fact", "top_k": 5}
            )
    assert graph.graph_adapter.traverse.await_count >= 1
    assert result.isError and text(result) == "internal_error"
    assert SENTINEL not in text(result)
