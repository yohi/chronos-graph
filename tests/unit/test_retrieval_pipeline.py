from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

import pytest

from context_store.models.memory import Memory, MemorySource, MemoryType, ScoredMemory, SourceType
from context_store.models.search import SearchStrategy
from context_store.retrieval.pipeline import RetrievalPipeline
from context_store.retrieval.result_fusion import ResultFusion


@pytest.mark.asyncio
async def test_search_passes_project_to_vector_and_keyword_search() -> None:
    vector_search = MagicMock()
    vector_search.search = AsyncMock(return_value=[])
    keyword_search = MagicMock()
    keyword_search.search = AsyncMock(return_value=[])
    graph_traversal = MagicMock()
    graph_traversal.traverse = AsyncMock()
    post_processor = MagicMock()
    post_processor.process = AsyncMock(return_value=[])

    pipeline = RetrievalPipeline(
        query_analyzer=MagicMock(),
        vector_search=vector_search,
        keyword_search=keyword_search,
        graph_traversal=graph_traversal,
        result_fusion=ResultFusion(),
        post_processor=post_processor,
        storage_adapter=MagicMock(),
    )

    await pipeline.search(
        "query",
        project="proj-a",
        top_k=7,
        strategy=SearchStrategy(vector_weight=0.5, keyword_weight=0.5, graph_weight=0.0),
    )

    vector_search.search.assert_awaited_once_with("query", top_k=7, project="proj-a")
    keyword_search.search.assert_awaited_once_with("query", top_k=7, project="proj-a")
    graph_traversal.traverse.assert_not_called()


@pytest.mark.asyncio
async def test_search_filters_fused_results_by_project() -> None:
    proj_a_memory = Memory(
        id=UUID("00000000-0000-0000-0000-000000000001"),
        content="project a memory",
        memory_type=MemoryType.SEMANTIC,
        source_type=SourceType.MANUAL,
        project="proj-a",
    )
    proj_b_memory = Memory(
        id=UUID("00000000-0000-0000-0000-000000000002"),
        content="project b memory",
        memory_type=MemoryType.SEMANTIC,
        source_type=SourceType.MANUAL,
        project="proj-b",
    )
    vector_search = MagicMock()
    vector_search.search = AsyncMock(
        return_value=[
            ScoredMemory(memory=proj_b_memory, score=0.99, source=MemorySource.VECTOR),
            ScoredMemory(memory=proj_a_memory, score=0.98, source=MemorySource.VECTOR),
        ]
    )
    keyword_search = MagicMock()
    keyword_search.search = AsyncMock(return_value=[])
    post_processor = MagicMock()
    post_processor.process = AsyncMock(side_effect=lambda results, **_: results)

    pipeline = RetrievalPipeline(
        query_analyzer=MagicMock(),
        vector_search=vector_search,
        keyword_search=keyword_search,
        graph_traversal=MagicMock(),
        result_fusion=ResultFusion(),
        post_processor=post_processor,
        storage_adapter=MagicMock(),
    )

    result = await pipeline.search(
        "query",
        project="proj-a",
        top_k=10,
        strategy=SearchStrategy(vector_weight=0.5, keyword_weight=0.5, graph_weight=0.0),
    )

    assert result["total_count"] == 1
    assert [item["memory_id"] for item in result["results"]] == [str(proj_a_memory.id)]


@pytest.mark.asyncio
async def test_search_filters_graph_results_by_project() -> None:
    """graph_weight > 0 のときも project フィルタで他プロジェクトの graph 結果が除外される"""
    proj_a_memory = Memory(
        id=UUID("00000000-0000-0000-0000-000000000001"),
        content="project a memory",
        memory_type=MemoryType.SEMANTIC,
        source_type=SourceType.MANUAL,
        project="proj-a",
    )
    proj_a_graph_memory = Memory(
        id=UUID("00000000-0000-0000-0000-000000000003"),
        content="graph connected to project a",
        memory_type=MemoryType.SEMANTIC,
        source_type=SourceType.MANUAL,
        project="proj-a",
    )
    proj_b_graph_memory = Memory(
        id=UUID("00000000-0000-0000-0000-000000000004"),
        content="graph connected to project b",
        memory_type=MemoryType.SEMANTIC,
        source_type=SourceType.MANUAL,
        project="proj-b",
    )

    vector_search = MagicMock()
    vector_search.search = AsyncMock(
        return_value=[
            ScoredMemory(memory=proj_a_memory, score=0.99, source=MemorySource.VECTOR),
        ]
    )
    keyword_search = MagicMock()
    keyword_search.search = AsyncMock(return_value=[])

    async def mock_traverse(*, seed_ids, edge_types, depth):
        return MagicMock(
            nodes=[
                {"id": str(proj_a_graph_memory.id), "score": 0.85},
                {"id": str(proj_b_graph_memory.id), "score": 0.84},
            ]
        )

    graph_traversal = MagicMock()
    graph_traversal.traverse = AsyncMock(side_effect=mock_traverse)

    storage_adapter = MagicMock()
    storage_adapter.get_memories_batch = AsyncMock(
        return_value=[proj_a_graph_memory, proj_b_graph_memory]
    )

    post_processor = MagicMock()
    post_processor.process = AsyncMock(side_effect=lambda results, **_: results)

    pipeline = RetrievalPipeline(
        query_analyzer=MagicMock(),
        vector_search=vector_search,
        keyword_search=keyword_search,
        graph_traversal=graph_traversal,
        result_fusion=ResultFusion(),
        post_processor=post_processor,
        storage_adapter=storage_adapter,
    )

    result = await pipeline.search(
        "query",
        project="proj-a",
        top_k=10,
        strategy=SearchStrategy(vector_weight=0.5, keyword_weight=0.0, graph_weight=0.5),
    )

    assert result["total_count"] == 2
    result_ids = {item["memory_id"] for item in result["results"]}
    assert result_ids == {str(proj_a_memory.id), str(proj_a_graph_memory.id)}
    assert str(proj_b_graph_memory.id) not in result_ids


# --- Issue #386: strict モード (検索 0 件と障害の区別) ---


@pytest.mark.asyncio
@pytest.mark.parametrize("failing", ["vector", "keyword"])
async def test_strict_search_raises_on_source_failure(failing: str) -> None:
    from unittest.mock import AsyncMock, MagicMock

    from context_store.retrieval.pipeline import RetrievalPipeline, SearchSourceError

    vector = MagicMock()
    keyword = MagicMock()
    vector.search = AsyncMock(return_value=[])
    keyword.search = AsyncMock(return_value=[])
    locals()[failing].search.side_effect = RuntimeError("storage down")
    pipeline = RetrievalPipeline.__new__(RetrievalPipeline)
    pipeline.vector_search = vector
    pipeline.keyword_search = keyword
    pipeline.query_analyzer = MagicMock()
    pipeline.query_analyzer.analyze.return_value = MagicMock(
        vector_weight=1.0, keyword_weight=1.0, graph_weight=0.0, graph_depth=1
    )

    with pytest.raises(SearchSourceError):
        await pipeline.search("q", project="p", strict=True)


@pytest.mark.asyncio
async def test_non_strict_search_keeps_degraded_behavior() -> None:
    from unittest.mock import AsyncMock, MagicMock

    from context_store.retrieval.pipeline import RetrievalPipeline

    pipeline = RetrievalPipeline.__new__(RetrievalPipeline)
    pipeline.vector_search = MagicMock(search=AsyncMock(side_effect=RuntimeError("down")))
    pipeline.keyword_search = MagicMock(search=AsyncMock(return_value=[]))
    pipeline.query_analyzer = MagicMock()
    pipeline.query_analyzer.analyze.return_value = MagicMock(
        vector_weight=1.0, keyword_weight=1.0, graph_weight=0.0, graph_depth=1
    )
    pipeline.result_fusion = MagicMock()
    pipeline.result_fusion.fuse_multiple_sources.return_value = []
    pipeline.post_processor = MagicMock(process=AsyncMock(return_value=[]))

    result = await pipeline.search("q", project="p")
    assert result["results"] == []
