"""Retrieval Pipeline - 検索パイプライン統合."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Final, NotRequired, TypedDict, cast

from context_store.models.graph import GraphQuery, GraphResult
from context_store.models.memory import Memory, MemorySource, ScoredMemory
from context_store.models.search import SearchStrategy
from context_store.retrieval.graph_traversal import (
    GraphTraversal,
    GraphUnavailableError,
    GraphUnsupportedError,
)
from context_store.retrieval.keyword_search import KeywordSearch
from context_store.retrieval.post_processor import PostProcessor
from context_store.retrieval.query_analyzer import QueryAnalyzer
from context_store.retrieval.result_fusion import ResultFusion
from context_store.retrieval.vector_search import VectorSearch
from context_store.storage.protocols import StorageAdapter, StorageError

if TYPE_CHECKING:
    from context_store.config import Settings
    from context_store.embedding.protocols import EmbeddingProvider
    from context_store.storage.protocols import GraphAdapter

logger = logging.getLogger(__name__)


# グラフ探索の起点にするベクトル検索上位の件数
GRAPH_SEED_LIMIT: Final = 3


class RetrievalResponse(TypedDict):
    query: str
    strategy: dict[str, Any]
    results: list[dict[str, Any]]
    total_count: int
    # 障害または時間切れで完全な候補を返せなかった検索ソース
    degraded_sources: list[str]
    # memory_search_graph のみ: 実際に行った探索の条件と結末
    graph: NotRequired[dict[str, Any]]


SearchFunc = Callable[..., Awaitable[list[ScoredMemory]]]


def _coerce_graph_score(raw_score: Any) -> float:
    """グラフノード由来の score を安全に float へ変換する。"""
    score = 0.5
    if isinstance(raw_score, (int, float)):
        score = float(raw_score)
    elif isinstance(raw_score, str):
        try:
            score = float(raw_score)
        except ValueError:
            score = 0.5
    return max(0.0, min(1.0, score))


class SearchSourceError(RuntimeError):
    """strict モードで検索ソース (vector/keyword/graph) が失敗したことを示す。"""


class RetrievalPipeline:
    """検索パイプライン統合"""

    @classmethod
    async def create_for_dashboard(
        cls,
        *,
        storage: StorageAdapter,
        graph: GraphAdapter | None,
        settings: Settings,
    ) -> RetrievalPipeline:
        """Build a RetrievalPipeline for the read-only dashboard."""
        from context_store.embedding import create_embedding_provider

        embedding_provider = create_embedding_provider(settings)
        return await cls.create_from_parts(
            storage=storage,
            graph=graph,
            embedding_provider=embedding_provider,
            settings=settings,
        )

    @classmethod
    async def create_from_parts(
        cls,
        *,
        storage: StorageAdapter,
        graph: GraphAdapter | None,
        embedding_provider: EmbeddingProvider,
        settings: Settings,
    ) -> RetrievalPipeline:
        """Shared builder used by Orchestrator and Dashboard."""
        return cls(
            query_analyzer=QueryAnalyzer(),
            vector_search=VectorSearch(
                embedding_provider=embedding_provider,
                storage_adapter=storage,
            ),
            keyword_search=KeywordSearch(storage_adapter=storage),
            graph_traversal=GraphTraversal(
                graph_adapter=graph,
                default_depth=settings.graph_max_logical_depth,
                fanout_limit=settings.graph_fanout_limit,
                max_physical_hops=settings.graph_max_physical_hops,
                timeout_seconds=settings.graph_traversal_timeout_seconds,
            ),
            result_fusion=ResultFusion(),
            post_processor=PostProcessor(storage_adapter=storage),
            storage_adapter=storage,
        )

    def __init__(
        self,
        query_analyzer: QueryAnalyzer,
        vector_search: VectorSearch,
        keyword_search: KeywordSearch,
        graph_traversal: GraphTraversal,
        result_fusion: ResultFusion,
        post_processor: PostProcessor,
        storage_adapter: StorageAdapter,
    ) -> None:
        self.query_analyzer = query_analyzer
        self.vector_search = vector_search
        self.keyword_search = keyword_search
        self.graph_traversal = graph_traversal
        self.result_fusion = result_fusion
        self.post_processor = post_processor
        self.storage_adapter = storage_adapter

    async def search(
        self,
        query: str,
        project: str | None = None,
        top_k: int = 10,
        max_tokens: int | None = None,
        strategy: SearchStrategy | None = None,
        strict: bool = False,
        memory_type: str | None = None,
        graph_query: GraphQuery | None = None,
    ) -> RetrievalResponse:
        """
        統合検索を実行

        Args:
            query: クエリ
            project: プロジェクトフィルタ
            top_k: 返す結果数
            max_tokens: 最大トークン数
            strategy: 検索戦略 (None の場合は QueryAnalyzer で生成)
            memory_type: 記憶種別フィルタ。全ソースの候補に適用する。グラフ探索の
                途中で通過するノードの種別は問わない。
            graph_query: 指定時は統合検索の代わりに専用のグラフ探索を行う
                (memory_type とは併用できない)

        Returns:
            検索結果
        """
        # ステップ 0: 入力バリデーションとクランプ
        if not isinstance(top_k, int) or top_k < 1:
            top_k = 10
        if max_tokens is not None and (not isinstance(max_tokens, int) or max_tokens <= 0):
            max_tokens = None

        # ステップ 1: クエリ分析
        if strategy is None:
            strategy = self.query_analyzer.analyze(query)
            logger.info(
                "Query analyzed. Strategy: vector=%0.2f, keyword=%0.2f, graph=%0.2f",
                strategy.vector_weight,
                strategy.keyword_weight,
                strategy.graph_weight,
            )
        else:
            logger.info(
                "Using provided strategy. Strategy: vector=%0.2f, keyword=%0.2f, graph=%0.2f",
                strategy.vector_weight,
                strategy.keyword_weight,
                strategy.graph_weight,
            )

        if graph_query is not None:
            if memory_type is not None or project is None:
                raise ValueError("graph_query requires project and does not support memory_type")
            return await self._search_graph(
                query, project, top_k, max_tokens, strategy, graph_query
            )

        degraded: list[str] = []
        # 種別指定のない呼び出しは従来の形を保つ
        type_filter = {"memory_type": memory_type} if memory_type is not None else {}

        # ステップ 2: ベクトル検索とキーワード検索を並列実行
        vector_task = self._safe_search(
            self.vector_search.search,
            query,
            top_k,
            strategy.vector_weight,
            strict=strict,
            source=MemorySource.VECTOR,
            degraded=degraded,
            project=project,
            **type_filter,
        )
        keyword_task = self._safe_search(
            self.keyword_search.search,
            query,
            top_k,
            strategy.keyword_weight,
            strict=strict,
            source=MemorySource.KEYWORD,
            degraded=degraded,
            project=project,
            **type_filter,
        )
        if strict:
            # 一方が失敗しても開始済みの他方を管理外で走らせない。両方の終了を待って
            # から最初の障害を送出する (リモートの WorkLimiter は親タスク終了で枠を解放する)。
            gathered = await asyncio.gather(vector_task, keyword_task, return_exceptions=True)
            for outcome in gathered:
                if isinstance(outcome, BaseException):
                    raise outcome
            vector_results, keyword_results = cast(
                tuple[list[ScoredMemory], list[ScoredMemory]], tuple(gathered)
            )
        else:
            vector_results, keyword_results = await asyncio.gather(vector_task, keyword_task)

        # ステップ 3: グラフ検索 (ベクトル結果の上位3件を起点に実行)
        graph_memories: list[ScoredMemory] = []
        if strategy.graph_weight > 0 and vector_results:
            seed_ids = [r.memory.id for r in vector_results[:3]]
            try:
                # strict はリモート専用。stdio の呼び出し形を変えないため True のときだけ渡す。
                graph_extra: dict[str, bool] = {"strict": True} if strict else {}
                graph_result = await self.graph_traversal.traverse(
                    seed_ids=seed_ids,
                    edge_types=None,
                    depth=strategy.graph_depth,
                    **graph_extra,
                )
                if graph_result.partial is True:
                    degraded.append(MemorySource.GRAPH.value)
                # GraphResult のノードからメモリを取得し ScoredMemory に変換
                if graph_result.nodes:
                    graph_memories = await self._resolve_graph_nodes(graph_result.nodes)
                    if memory_type is not None:
                        graph_memories = [
                            m for m in graph_memories if m.memory.memory_type.value == memory_type
                        ]
            except Exception as exc:
                logger.error("Graph traversal failed: %s", exc, exc_info=True)
                if strict:
                    raise SearchSourceError("graph") from exc
                degraded.append(MemorySource.GRAPH.value)
                # グラフ検索失敗時は空リストのまま続行 (degraded behavior)

        logger.info(
            "Search completed. Vector: %d, Keyword: %d, Graph: %d",
            len(vector_results),
            len(keyword_results),
            len(graph_memories),
        )

        # ステップ 4: 結果統合 (RRF)
        results_dict: dict[MemorySource, list[ScoredMemory]] = {
            MemorySource.VECTOR: vector_results,
            MemorySource.KEYWORD: keyword_results,
            MemorySource.GRAPH: graph_memories,
        }
        fused = self.result_fusion.fuse_multiple_sources(results_dict, strategy)

        # ステップ 5: fused_results を ScoredMemory に戻す (ID で lookup)
        all_memories: dict[str, ScoredMemory] = {
            str(m.memory.id): m for src in results_dict.values() for m in src
        }
        filtered = self._filter_fused_by_project(fused, all_memories, project)
        scored: list[ScoredMemory] = []
        for item in filtered[:top_k]:
            base = all_memories.get(item["memory_id"])
            if base:
                scored.append(
                    ScoredMemory(
                        memory=base.memory,
                        score=float(item["final_score"]),
                        source=base.source,
                    )
                )

        # ステップ 6: 後処理 (トークン制限・アクセス記録更新)
        scored = await self.post_processor.process(
            results=scored,
            project=None,  # すでに _filter_fused_by_project でフィルタ済み
            max_tokens=max_tokens,
        )

        return {
            "query": query,
            "strategy": self._strategy_payload(strategy),
            "results": [self._result_payload(m, results_dict) for m in scored],
            "total_count": len(filtered),
            "degraded_sources": sorted(set(degraded)),
        }

    async def _search_graph(
        self,
        query: str,
        project: str,
        top_k: int,
        max_tokens: int | None,
        strategy: SearchStrategy,
        graph_query: GraphQuery,
    ) -> RetrievalResponse:
        """クエリに近い記憶を起点に、project 内のグラフだけを探索する。

        起点の検索に失敗した場合は返せる結果がないため SearchSourceError を送出する。
        グラフ側の障害では起点のみを返し、graph.status でその旨を示す。
        """
        try:
            candidates = await self.vector_search.search(
                query, top_k=GRAPH_SEED_LIMIT, project=project
            )
        except Exception as exc:
            raise SearchSourceError("vector") from exc
        seeds = [c for c in candidates if c.memory.project == project]
        memories: dict[str, Memory] = {str(s.memory.id): s.memory for s in seeds}
        seed_ids = list(memories)

        async def keep_in_scope(node_ids: list[str]) -> set[str]:
            # グラフのメタデータではなく、記憶本体の project を境界の根拠にする
            found = await self.storage_adapter.get_memories_batch(node_ids)
            in_scope = {str(m.id): m for m in found if m.project == project}
            memories.update(in_scope)
            return set(in_scope)

        graph = GraphResult(nodes=[], edges=[], traversal_depth=0)
        if not seed_ids:
            status = "no_seeds"
        else:
            try:
                graph = await self.graph_traversal.traverse_scoped(
                    seed_ids, graph_query.edge_types, graph_query.depth, keep_in_scope
                )
                status = (
                    "timeout" if graph.timeout else "truncated" if graph.truncated else "completed"
                )
            except GraphUnsupportedError:
                status = "unsupported"
            except GraphUnavailableError:
                status = "unavailable"

        # キーワード検索は行わないため、残る 2 ソースで重みを正規化する
        total = strategy.vector_weight + strategy.graph_weight
        vector_weight = strategy.vector_weight / total if total > 0 else 0.5
        strategy = SearchStrategy(
            vector_weight=vector_weight,
            keyword_weight=0.0,
            graph_weight=1.0 - vector_weight,
            graph_depth=graph_query.depth,
            time_decay_enabled=strategy.time_decay_enabled,
        )
        results_dict = {
            MemorySource.VECTOR: seeds,
            MemorySource.GRAPH: [
                ScoredMemory(memory=memories[str(node["id"])], score=0.0, source=MemorySource.GRAPH)
                for node in graph.nodes
            ],
        }
        fused = self.result_fusion.fuse_multiple_sources(results_dict, strategy)
        scored = await self.post_processor.process(
            results=[
                ScoredMemory(
                    memory=memories[item["memory_id"]],
                    score=float(item["final_score"]),
                    source=(
                        MemorySource.VECTOR if item["memory_id"] in seed_ids else MemorySource.GRAPH
                    ),
                )
                for item in fused[:top_k]
            ],
            project=None,  # 起点・探索の両方で project を検証済み
            max_tokens=max_tokens,
        )

        depths = {str(node["id"]): node["depth"] for node in graph.nodes}
        results = []
        for m in scored:
            is_seed = str(m.memory.id) in seed_ids
            results.append(
                {
                    **self._result_payload(m, results_dict),
                    "role": "seed" if is_seed else "expanded",
                    "graph_depth": 0 if is_seed else depths[str(m.memory.id)],
                }
            )
        degraded = status in ("timeout", "unavailable", "unsupported")
        return {
            "query": query,
            "strategy": self._strategy_payload(strategy),
            "results": results,
            "total_count": len(fused),
            "degraded_sources": [MemorySource.GRAPH.value] if degraded else [],
            "graph": {
                "status": status,
                "edge_types": graph_query.edge_types,
                "depth": graph_query.depth,
                "reached_depth": graph.traversal_depth,
                "seed_ids": seed_ids,
                "edges": [
                    {"from_id": e.from_id, "to_id": e.to_id, "edge_type": e.edge_type}
                    for e in graph.edges
                ],
            },
        }

    @staticmethod
    def _strategy_payload(strategy: SearchStrategy) -> dict[str, Any]:
        return {
            "vector_weight": strategy.vector_weight,
            "keyword_weight": strategy.keyword_weight,
            "graph_weight": strategy.graph_weight,
            "graph_depth": strategy.graph_depth,
            "time_decay_enabled": strategy.time_decay_enabled,
        }

    @staticmethod
    def _result_payload(
        scored: ScoredMemory, results_dict: dict[MemorySource, list[ScoredMemory]]
    ) -> dict[str, Any]:
        memory = scored.memory
        return {
            "memory_id": str(memory.id),
            "content": memory.content,
            "score": scored.score,
            "source_type": memory.source_type,
            "metadata": memory.source_metadata,
            "memory_type": memory.memory_type.value,
            # 重複排除後も、この記憶を候補に挙げた全ソースを残す
            "sources": [
                source.value
                for source, candidates in results_dict.items()
                if any(c.memory.id == memory.id for c in candidates)
            ],
        }

    def _filter_fused_by_project(
        self,
        fused: list[dict[str, Any]],
        all_memories: dict[str, ScoredMemory],
        project: str | None,
    ) -> list[dict[str, Any]]:
        """project フィルタを top_k 適用前の fused 結果へ反映する。"""
        if project is None:
            return fused
        return [
            item
            for item in fused
            if (base := all_memories.get(item["memory_id"])) is not None
            and base.memory.project == project
        ]

    async def _safe_search(
        self,
        search_func: SearchFunc,
        query: str,
        top_k: int,
        weight: float,
        *,
        strict: bool = False,
        source: MemorySource,
        degraded: list[str],
        **kwargs: Any,
    ) -> list[ScoredMemory]:
        """重みが 0 のソースをスキップし、例外を空リストに変換して degraded に記録する

        指定された条件にストレージが対応していない場合は、0 件と区別するため送出する。
        """
        if weight <= 0:
            return []
        try:
            results: list[ScoredMemory] = list(await search_func(query, top_k=top_k, **kwargs))
            return results
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(
                "Search failed (%s, type=%s): %s",
                getattr(search_func, "__qualname__", repr(search_func)),
                type(e).__name__,
                e,
                exc_info=True,
            )
            if strict:
                raise SearchSourceError(type(e).__name__) from e
            if isinstance(e, StorageError) and e.code == "UNSUPPORTED_FILTER":
                raise
            degraded.append(source.value)
            return []

    async def _resolve_graph_nodes(
        self,
        nodes: list[dict[str, Any]],
    ) -> list[ScoredMemory]:
        """GraphResult のノードリストから Memory を取得し ScoredMemory に変換"""
        node_ids = [str(node.get("id", "")) for node in nodes if str(node.get("id", ""))]
        memory_by_id: dict[str, Any] = {}
        if node_ids:
            batch_memories = await self.storage_adapter.get_memories_batch(node_ids)
            memory_by_id = {str(memory.id): memory for memory in batch_memories}

        results: list[ScoredMemory] = []
        for node in nodes:
            node_id = str(node.get("id", ""))
            if not node_id:
                continue
            memory = memory_by_id.get(node_id)
            if memory:
                results.append(
                    ScoredMemory(
                        memory=memory,
                        score=_coerce_graph_score(node.get("score")),
                        source=MemorySource.GRAPH,
                    )
                )
        return results
