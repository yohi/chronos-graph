"""Stage B: リモート MCP のアプリケーション統合テスト (SDK クライアント使用)。

- 2 つのクライアントセッション間の記憶共有、セッション終了後・再起動後の取得
- 拒否マトリクス (行数だけでなく別 Project の記憶・アーカイブ・エッジ・アクセス記録)
- Registry の原子的置換による失効の即時反映
"""

from __future__ import annotations

import asyncio
import json
import secrets
import string
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from mcp import types

from context_store.config import Settings
from context_store.models.memory import SourceType
from context_store.orchestrator import Orchestrator
from context_store.remote.app import build_remote_app
from context_store.remote.credentials import CredentialRegistry
from context_store.remote.runtime import RemoteRuntime
from context_store.server import ChronosServer
from context_store.storage.protocols import MemoryFilters
from tests.unit.remote.conftest import (  # noqa: F401 - fixtures
    TOKENS,
    mock_embeddings,
    registry_document,
    registry_path,
    remote_settings,
    run_asgi,
    sdk_client,
    write_registry,
)

pytestmark = pytest.mark.usefixtures("mock_embeddings")
OTHER = "pilot-denied"


def unique_word(length: int = 16) -> str:
    """英字のみの一意識別子 (数字列は取り込みガードの PII 検出に一致し得るため使わない)。"""
    return "".join(secrets.choice(string.ascii_lowercase) for _ in range(length))


@pytest.fixture
def settings(remote_settings: Settings) -> Settings:  # noqa: F811
    # 自動 Lifecycle をテスト期間中に起動させず、リモート操作の影響だけを観測する
    return remote_settings.model_copy(
        update={"cleanup_save_count_threshold": 100_000, "cleanup_interval_hours": 100_000}
    )


@asynccontextmanager
async def serve(settings: Settings) -> AsyncIterator[tuple[str, ChronosServer]]:
    server = ChronosServer(settings=settings)
    runtime = RemoteRuntime(server, settings)
    registry = CredentialRegistry(Path(settings.remote_credentials_file))
    async with run_asgi(build_remote_app(settings, runtime, registry)) as base:
        yield f"{base}/mcp", server


def orch(server: ChronosServer) -> Orchestrator:
    assert server.orchestrator is not None
    return server.orchestrator


def text(result: types.CallToolResult) -> str:
    content = result.content[0]
    assert isinstance(content, types.TextContent)
    return content.text


async def all_memories(server: ChronosServer) -> list[Any]:
    return await orch(server)._storage.list_by_filter(MemoryFilters(archived=None, limit=10_000))


async def snapshot_project(server: ChronosServer, project: str) -> dict[str, Any]:
    """別 Project の記憶を内容・アーカイブ・アクセス記録・エッジまで含めて記録する。"""
    memories = [m for m in await all_memories(server) if m.project == project]
    ids = [str(m.id) for m in memories]
    edges = await orch(server)._graph.list_edges_for_memories(ids) if ids else []
    return {
        "rows": sorted(
            (
                str(m.id),
                m.content,
                m.archived_at,
                m.access_count,
                m.last_accessed_at,
                m.updated_at,
                m.importance_score,
            )
            for m in memories
        ),
        "edges": sorted(str(e) for e in edges),
    }


async def seed_other_project(server: ChronosServer, content: str) -> str:
    results = await orch(server).save(
        content, source_type=SourceType.MANUAL, metadata={"project": OTHER}
    )
    return results[0].memory_id


@pytest.mark.asyncio
async def test_two_sessions_share_memory_across_session_end_and_restart(
    settings: Settings,
) -> None:
    marker = f"synthetic-marker-{unique_word()}"
    async with serve(settings) as (url, _):
        async with sdk_client(url, TOKENS["cred-a"]) as a:
            assert not (await a.call_tool("memory_save", {"content": marker})).isError
        async with sdk_client(url, TOKENS["cred-b"]) as b:
            found = json.loads(text(await b.call_tool("memory_search", {"query": marker})))
        assert any(r["content"] == marker for r in found["results"])
    async with serve(settings) as (url, _):
        async with sdk_client(url, TOKENS["cred-b"]) as b2:
            found = json.loads(text(await b2.call_tool("memory_search", {"query": marker})))
    assert any(r["content"] == marker for r in found["results"])


@pytest.mark.asyncio
async def test_out_of_scope_principal_cannot_see_marker(settings: Settings) -> None:
    marker = f"synthetic-marker-{unique_word()}"
    async with serve(settings) as (url, _):
        async with sdk_client(url, TOKENS["cred-a"]) as a:
            await a.call_tool("memory_save", {"content": marker})
        async with sdk_client(url, TOKENS["cred-x"]) as x:
            found = json.loads(text(await x.call_tool("memory_search", {"query": marker})))
    assert found["results"] == []


@pytest.mark.asyncio
async def test_remote_activity_never_touches_other_project(settings: Settings) -> None:
    """S4: 同一内容の保存・検索でも別 Project の記憶を更新/アーカイブ/リンク/アクセス記録しない。"""
    shared_text = "identical text in two projects for boundary test"
    async with serve(settings) as (url, server):
        other_id = await seed_other_project(server, shared_text)
        before = await snapshot_project(server, OTHER)
        async with sdk_client(url, TOKENS["cred-a"]) as a:
            saved = await a.call_tool("memory_save", {"content": shared_text})
            assert not saved.isError
            await a.call_tool("memory_save", {"content": shared_text + " (variant)"})
            found = json.loads(text(await a.call_tool("memory_search", {"query": shared_text})))
        after = await snapshot_project(server, OTHER)
        synthetic = [m for m in await all_memories(server) if m.project == "pilot-synthetic"]
    assert after == before
    assert all(r["memory_id"] != other_id for r in found["results"])
    assert synthetic, "the remote save must create its own row in the bound project"
    for edge in before["edges"] + after["edges"]:
        assert all(str(m.id) not in edge for m in synthetic)


@pytest.mark.asyncio
async def test_lifecycle_cleanup_respects_project_boundary(settings: Settings) -> None:
    """S4: 自動 Lifecycle を明示実行した影響を区別して確認する (統合は Project 内のみ)。"""
    shared_text = "lifecycle boundary probe text"
    async with serve(settings) as (url, server):
        other_id = await seed_other_project(server, shared_text)
        async with sdk_client(url, TOKENS["cred-a"]) as a:
            await a.call_tool("memory_save", {"content": shared_text})
        await orch(server)._lifecycle_manager.run_cleanup()
        other = await orch(server)._storage.get_memory(other_id)
        edges = await orch(server)._graph.list_edges_for_memories([other_id])
        synthetic_ids = {
            str(m.id) for m in await all_memories(server) if m.project == "pilot-synthetic"
        }
    assert other is not None and other.project == OTHER
    assert other.archived_at is None  # 新しい記憶は減衰アーカイブの対象外。統合もされない
    for edge in edges:
        assert str(edge.from_id) not in synthetic_ids and str(edge.to_id) not in synthetic_ids


HTTP_DENIALS = [
    ("none", None),
    ("wrong", "cgr_wrong"),
    ("revoked", TOKENS["cred-revoked"]),
    ("expired", TOKENS["cred-expired"]),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("label", "token"), HTTP_DENIALS, ids=[d[0] for d in HTTP_DENIALS])
async def test_http_denials_are_401_without_mutation(
    settings: Settings, label: str, token: str | None
) -> None:
    headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    call = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "memory_save", "arguments": {"content": "should not be stored"}},
    }
    async with serve(settings) as (url, server):
        before = len(await all_memories(server))
        async with httpx.AsyncClient() as client:
            resp = await client.post(url, json=call, headers=headers)
        after = len(await all_memories(server))
    assert resp.status_code == 401
    assert after == before


TOOL_DENIALS = [
    ("cred-ro", "memory_save", {"content": "c"}, "forbidden"),
    ("cred-a", "memory_save", {"content": "c", "project": OTHER}, "project_not_authorized"),
    ("cred-a", "memory_search", {"query": "c", "project": OTHER}, "project_not_authorized"),
    ("cred-a", "memory_search", {"query": "c", "memory_type": "semantic"}, "invalid_arguments"),
    ("cred-a", "memory_save", {"content": "c", "source": "url"}, "invalid_arguments"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("cid", "tool", "args", "code"), TOOL_DENIALS)
async def test_tool_denials_without_mutation(
    settings: Settings, cid: str, tool: str, args: dict[str, Any], code: str
) -> None:
    async with serve(settings) as (url, server):
        await seed_other_project(server, "other project content c")
        before_count = len(await all_memories(server))
        before_other = await snapshot_project(server, OTHER)
        async with sdk_client(url, TOKENS[cid]) as s:
            result = await s.call_tool(tool, args)
        after_count = len(await all_memories(server))
        after_other = await snapshot_project(server, OTHER)
    assert result.isError and text(result) == code
    assert after_count == before_count
    assert after_other == before_other


@pytest.mark.asyncio
async def test_revoked_token_rejected_after_atomic_replace(
    settings: Settings,
    registry_path: Path,  # noqa: F811
) -> None:
    async with serve(settings) as (url, _):
        async with sdk_client(url, TOKENS["cred-a"]) as a:
            assert not (await a.call_tool("memory_search", {"query": "q"})).isError
        write_registry(registry_path, registry_document({"cred-a": {"revoked": True}}))
        with pytest.raises(Exception):  # noqa: B017 - SDK raises on HTTP 401 during initialize
            async with sdk_client(url, TOKENS["cred-a"]) as a2:
                await a2.call_tool("memory_search", {"query": "q"})
        async with sdk_client(url, TOKENS["cred-b"]) as b:
            assert not (await b.call_tool("memory_search", {"query": "q"})).isError


@pytest.mark.asyncio
async def test_concurrent_saves_from_two_clients(settings: Settings) -> None:
    async with serve(settings) as (url, server):
        async with sdk_client(url, TOKENS["cred-a"]) as a, sdk_client(url, TOKENS["cred-b"]) as b:
            calls = [
                (a if i % 2 == 0 else b).call_tool(
                    "memory_save", {"content": f"concurrent unique fact {unique_word()}"}
                )
                for i in range(8)
            ]
            results = await asyncio.gather(*calls)
        rows = [m for m in await all_memories(server) if m.project == "pilot-synthetic"]
    assert all(not r.isError for r in results), [text(r) for r in results if r.isError]
    assert len(rows) == 8
