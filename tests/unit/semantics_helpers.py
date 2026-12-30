"""Issue #377 / #378 の検索意味論テストで共有する実 SQLite 環境。

外部サービスには接続しない。埋め込みは本文から決まる固定ベクトルを使う。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

from context_store.config import Settings
from context_store.models.memory import Memory, MemoryType, SourceType
from context_store.orchestrator import Orchestrator
from context_store.retrieval.pipeline import RetrievalPipeline
from context_store.storage.sqlite import SQLiteStorageAdapter
from context_store.storage.sqlite_graph import SQLiteGraphAdapter
from tests.unit.conftest import make_settings

QUERY = "query"


class StubEmbedding:
    """クエリは常に [1, 0]。保存側のベクトルで類似度を制御する。"""

    dimension = 2

    async def embed(self, text: str) -> list[float]:
        return [1.0, 0.0]


class Env:
    def __init__(
        self, storage: SQLiteStorageAdapter, graph: SQLiteGraphAdapter, settings: Settings
    ) -> None:
        self.storage = storage
        self.graph = graph
        self.settings = settings
        self.pipeline: RetrievalPipeline
        self.orchestrator: Orchestrator

    async def add(
        self,
        content: str,
        *,
        similarity: float = 0.0,
        project: str | None = "p",
        memory_type: MemoryType = MemoryType.SEMANTIC,
        **kwargs: Any,
    ) -> str:
        """記憶とグラフノードを追加し ID を返す。"""
        memory = Memory(
            content=content,
            memory_type=memory_type,
            source_type=SourceType.MANUAL,
            project=project,
            embedding=[similarity, (1.0 - similarity**2) ** 0.5],
            **kwargs,
        )
        await self.storage.save_memory(memory)
        await self.graph.create_node(str(memory.id), {"project": project})
        return str(memory.id)

    async def link(self, from_id: str, to_id: str, edge_type: str = "REFERENCES") -> None:
        await self.graph.create_edge(from_id, to_id, edge_type, {})


@asynccontextmanager
async def sqlite_env(tmp_path: Path, **overrides: Any) -> AsyncIterator[Env]:
    db_path = str(tmp_path / "semantics.db")
    settings = make_settings(sqlite_db_path=db_path, **overrides)
    storage = await SQLiteStorageAdapter.create(settings)
    graph = SQLiteGraphAdapter(db_path=db_path, settings=settings)
    await graph.initialize()
    env = Env(storage, graph, settings)
    env.pipeline = await RetrievalPipeline.create_from_parts(
        storage=storage,
        graph=graph,
        embedding_provider=StubEmbedding(),  # type: ignore[arg-type]
        settings=settings,
    )
    env.orchestrator = Orchestrator(
        storage=storage,
        graph=graph,
        cache=AsyncMock(),
        embedding_provider=StubEmbedding(),  # type: ignore[arg-type]
        ingestion_pipeline=MagicMock(),
        retrieval_pipeline=env.pipeline,
        lifecycle_manager=MagicMock(),
        task_registry=MagicMock(),
        settings=settings,
    )
    try:
        yield env
    finally:
        await graph.dispose()
        await storage.dispose()


def ids(response: Any) -> list[str]:
    return [item["memory_id"] for item in response["results"]]
