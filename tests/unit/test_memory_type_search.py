"""Issue #377: memory_search(memory_type=...) の検索条件化。"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio

from context_store.ingestion.adapters import RawContent
from context_store.ingestion.classifier import Classifier
from context_store.models.memory import MemoryType, SourceType
from context_store.models.search import SearchStrategy
from context_store.storage.postgres import PostgresStorageAdapter
from context_store.storage.protocols import StorageError
from context_store.storage.supabase import SupabaseStorageAdapter
from tests.unit.semantics_helpers import Env, ids, sqlite_env

ALL_TYPES = [t.value for t in MemoryType]


@pytest_asyncio.fixture
async def env(tmp_path: Path) -> AsyncIterator[Env]:
    async with sqlite_env(tmp_path) as e:
        yield e


# --- 実 SQLite: 公開 API から Storage まで ---


@pytest.mark.asyncio
@pytest.mark.parametrize("wanted", ALL_TYPES)
async def test_only_requested_type_is_returned(env: Env, wanted: str) -> None:
    by_type = {
        t.value: await env.add(f"query about {t.value}", similarity=0.9, memory_type=t)
        for t in MemoryType
    }
    result = await env.orchestrator.search("query", project="p", memory_type=wanted)
    assert ids(result) == [by_type[wanted]]
    assert result["results"][0]["memory_type"] == wanted
    assert result["total_count"] == 1


@pytest.mark.asyncio
async def test_unspecified_type_returns_all_types(env: Env) -> None:
    expected = {
        await env.add(f"query {t.value}", similarity=0.9, memory_type=t) for t in MemoryType
    }
    result = await env.orchestrator.search("query", project="p")
    assert set(ids(result)) == expected
    assert {r["memory_type"] for r in result["results"]} == set(ALL_TYPES)


@pytest.mark.asyncio
async def test_match_beyond_unfiltered_top_k_is_found(env: Env) -> None:
    """より類似度の高い別種別が top_k を埋めても、該当種別は欠落しない。"""
    for i in range(12):
        await env.add(f"query noise {i}", similarity=0.99, memory_type=MemoryType.EPISODIC)
    target = await env.add("query target", similarity=0.3, memory_type=MemoryType.PROCEDURAL)

    result = await env.orchestrator.search("query", project="p", memory_type="procedural", top_k=3)
    assert ids(result) == [target]


@pytest.mark.asyncio
async def test_no_match_returns_empty_without_fallback(env: Env) -> None:
    await env.add("query fact", similarity=0.9, memory_type=MemoryType.SEMANTIC)
    result = await env.orchestrator.search("query", project="p", memory_type="episodic")
    assert result["results"] == []
    assert result["total_count"] == 0
    assert result["degraded_sources"] == []


@pytest.mark.asyncio
async def test_type_filter_keeps_project_isolation(env: Env) -> None:
    mine = await env.add("query mine", similarity=0.5, project="p")
    await env.add("query other", similarity=0.99, project="other")
    result = await env.orchestrator.search("query", project="p", memory_type="semantic")
    assert ids(result) == [mine]


@pytest.mark.asyncio
async def test_type_filter_preserves_relative_ranking(env: Env) -> None:
    expected = []
    for i, similarity in enumerate((0.95, 0.8, 0.6)):
        expected.append(await env.add(f"memo {i}", similarity=similarity))
        await env.add(f"noise {i}", similarity=similarity, memory_type=MemoryType.EPISODIC)
    strategy = SearchStrategy(vector_weight=0.7, keyword_weight=0.3, graph_weight=0)
    unfiltered = [
        i
        for i in ids(await env.pipeline.search("q", project="p", strategy=strategy))
        if i in expected
    ]
    filtered = ids(
        await env.pipeline.search("q", project="p", strategy=strategy, memory_type="semantic")
    )
    assert filtered == unfiltered == expected


@pytest.mark.asyncio
async def test_graph_derived_candidates_obey_type_but_may_pass_through_others(env: Env) -> None:
    seed = await env.add("query seed", similarity=0.95)
    middle = await env.add("middle", memory_type=MemoryType.EPISODIC)
    far = await env.add("far", similarity=-0.5)
    await env.link(seed, middle)
    await env.link(middle, far)
    result = await env.orchestrator.search("query", project="p", memory_type="semantic", top_k=10)
    sources = {r["memory_id"]: r["sources"] for r in result["results"]}
    assert middle not in sources
    assert "graph" in sources[far]
    assert "vector" in sources[seed] and "keyword" in sources[seed]


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["", "SEMANTIC", "semantic ", "unknown"])
async def test_invalid_type_is_rejected_before_search(env: Env, bad: str) -> None:
    env.pipeline.search = AsyncMock()  # type: ignore[method-assign]
    with pytest.raises(ValueError, match="memory_type"):
        await env.orchestrator.search("query", project="p", memory_type=bad)
    env.pipeline.search.assert_not_awaited()


@pytest.mark.asyncio
async def test_supported_type_no_longer_logs_ignored_warning(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING):
        await env.orchestrator.search("query", project="p", memory_type="semantic")
    assert "memory_type" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", ["", "EPISODIC", "fact"])
async def test_unrecognised_legacy_type_is_never_reported_as_classified(
    env: Env, legacy: str
) -> None:
    """旧形式の行は推測で分類せず、かつ正常な行の検索を壊さない。"""
    old = await env.add("query legacy", similarity=0.99)
    good = await env.add("query good", similarity=0.5)
    async with env.storage._db() as conn:
        await conn.execute("UPDATE memories SET memory_type = ? WHERE id = ?", (legacy, old))
        await conn.commit()
    await env.link(good, old)

    for memory_type in (None, "semantic"):
        result = await env.orchestrator.search(
            "query", project="p", memory_type=memory_type, top_k=1
        )
        assert ids(result) == [good]
        assert result["degraded_sources"] == []
    for memory_type in ("episodic", "procedural"):
        result = await env.orchestrator.search("query", project="p", memory_type=memory_type)
        assert result["results"] == []
    async with env.storage._db() as conn:
        async with conn.execute("SELECT memory_type FROM memories WHERE id = ?", (old,)) as cur:
            row = await cur.fetchone()
    assert row is not None and row[0] == legacy


@pytest.mark.asyncio
async def test_source_failure_is_reported_as_degraded_not_as_empty(env: Env) -> None:
    env.storage.vector_search = AsyncMock(side_effect=RuntimeError("down"))  # type: ignore[method-assign]
    result = await env.orchestrator.search("nothing", project="p", memory_type="semantic")
    assert result["results"] == []
    assert result["degraded_sources"] == ["vector"]


@pytest.mark.asyncio
@pytest.mark.parametrize("memory_type", list(MemoryType))
async def test_classified_type_survives_persistence_and_search(
    env: Env, memory_type: MemoryType
) -> None:
    content = {
        MemoryType.EPISODIC: "[Episodic] 2026-01-01 query を実行した。",
        MemoryType.SEMANTIC: "[Semantic] query とは検索条件を指す",
        MemoryType.PROCEDURAL: "[Procedural] query の手順: 1. 実行する",
    }[memory_type]
    classified = Classifier().classify(
        RawContent(content=content, source_type=SourceType.MANUAL, metadata={})
    )
    assert classified.memory_type is memory_type
    mid = await env.add(content, similarity=0.9, memory_type=classified.memory_type)
    result = await env.orchestrator.search("query", project="p", memory_type=memory_type.value)
    assert ids(result) == [mid]


# --- PostgreSQL / Supabase アダプター (モック) ---


def _postgres(conn: Any) -> PostgresStorageAdapter:
    pool = MagicMock()
    pool.acquire.return_value.__aenter__ = AsyncMock(return_value=conn)
    pool.acquire.return_value.__aexit__ = AsyncMock(return_value=None)
    return PostgresStorageAdapter(pool)


@pytest.mark.asyncio
@pytest.mark.parametrize("project", [None, "p"])
async def test_postgres_filters_type_inside_query(project: str | None) -> None:
    conn = SimpleNamespace(fetch=AsyncMock(return_value=[]))
    adapter = _postgres(conn)
    await adapter.vector_search([0.1], top_k=7, project=project, memory_type="semantic")
    await adapter.keyword_search("q", top_k=7, project=project, memory_type="semantic")
    for index, call in enumerate(conn.fetch.await_args_list):
        sql, *params = call.args
        position = params.index("semantic") + 1
        assert f"memory_type = ${position}" in sql
        assert sql.index("memory_type =") < sql.index("LIMIT")
        project_position = 4 if index == 0 else 3
        assert f"project = ${project_position}" in sql
        assert params[project_position - 1] == project
    # HNSW の近似候補に後段フィルタが掛かると稀な種別が欠落するため、先に絞り込む。
    assert "MATERIALIZED" in conn.fetch.await_args_list[0].args[0]


@pytest.mark.asyncio
async def test_postgres_query_disables_type_filter_when_type_is_omitted() -> None:
    conn = SimpleNamespace(fetch=AsyncMock(return_value=[]))
    adapter = _postgres(conn)
    await adapter.vector_search([0.1], top_k=7)
    await adapter.keyword_search("q", top_k=7)
    assert "memory_type" not in conn.fetch.await_args_list[0].args[0]
    assert conn.fetch.await_args_list[1].args[-1] is None


def _supabase(rpc_execute: AsyncMock) -> tuple[SupabaseStorageAdapter, MagicMock, MagicMock]:
    client = MagicMock()
    client.rpc.return_value.execute = rpc_execute
    builder = MagicMock()
    for name in ("select", "ilike", "is_", "limit", "eq"):
        getattr(builder, name).return_value = builder
    builder.execute = AsyncMock(return_value=SimpleNamespace(data=[]))
    client.table.return_value = builder
    return SupabaseStorageAdapter(client), client, builder


@pytest.mark.asyncio
async def test_supabase_filters_type_on_the_server() -> None:
    adapter, client, builder = _supabase(AsyncMock(return_value=SimpleNamespace(data=[])))
    await adapter.vector_search([0.1], top_k=5, project="p", memory_type="episodic")
    name, params = client.rpc.call_args.args
    assert name == "vector_search_brief_by_type"
    assert params["p_memory_type"] == "episodic" and params["p_project"] == "p"
    await adapter.keyword_search("q", top_k=5, memory_type="episodic")
    builder.eq.assert_called_once_with("memory_type", "episodic")


@pytest.mark.asyncio
async def test_supabase_untyped_search_does_not_need_the_new_migration() -> None:
    adapter, client, _ = _supabase(AsyncMock(return_value=SimpleNamespace(data=[])))
    await adapter.vector_search([0.1], top_k=5, project="p")
    name, params = client.rpc.call_args.args
    assert name == "vector_search_brief" and "p_memory_type" not in params


@pytest.mark.asyncio
async def test_missing_supabase_migration_fails_explicitly(env: Env) -> None:
    """未適用の migration を「0 件」として隠さない。"""

    class MissingFunction(Exception):
        code = "PGRST202"
        message = "Could not find the function"

    adapter, _, _ = _supabase(AsyncMock(side_effect=MissingFunction()))
    env.pipeline.vector_search.storage_adapter = adapter
    with pytest.raises(StorageError) as exc_info:
        await env.orchestrator.search("query", project="p", memory_type="semantic")
    assert exc_info.value.code == "UNSUPPORTED_FILTER"


def test_supabase_migration_is_additive_and_restricted() -> None:
    matches = list(Path("supabase/migrations").glob("*_vector_search_brief_by_type.sql"))
    assert len(matches) == 1
    sql = matches[0].read_text()
    assert "DROP" not in sql.upper()
    assert "m.memory_type = p_memory_type" in sql
    assert "MATERIALIZED" in sql
    signature = "vector_search_brief_by_type(vector, integer, text, text)"
    for role in ("PUBLIC", "anon", "authenticated"):
        assert f"REVOKE EXECUTE ON FUNCTION {signature} FROM {role}" in sql
    assert f"GRANT EXECUTE ON FUNCTION {signature} TO service_role" in sql
