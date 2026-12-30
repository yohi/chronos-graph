"""Graph Traversal - グラフトラバーサル検索"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Final, Protocol
from uuid import UUID

from context_store.models.graph import SUPERSEDES, Edge, GraphResult
from context_store.storage.protocols import GraphExpansionAdapter

logger = logging.getLogger(__name__)

# 1 回の探索で訪問するノード数の上限。
MAX_VISITED_NODES: Final = 1000


class GraphUnavailableError(RuntimeError):
    """グラフバックエンドの障害により探索を開始・継続できない。"""


class GraphUnsupportedError(RuntimeError):
    """グラフバックエンドが有界探索に対応していない。"""


class GraphTraversalAdapter(Protocol):
    """GraphTraversal が依存する minimum なアダプター契約。"""

    async def traverse(self, seed_ids: list[str], edge_types: list[str], depth: int) -> GraphResult:
        """指定条件でグラフを探索する。"""
        ...


class GraphTraversal:
    """グラフトラバーサルエンジン"""

    def __init__(
        self,
        graph_adapter: GraphTraversalAdapter | None,
        default_depth: int = 2,
        fanout_limit: int = 100,
        max_physical_hops: int = 50,
        timeout_seconds: float = 2.0,
    ) -> None:
        """
        初期化

        Args:
            graph_adapter: グラフアダプター
            default_depth: デフォルトのグラフ深さ
            fanout_limit: 各ノードからのエッジ展開上限
            max_physical_hops: 物理的な最大ホップ数
            timeout_seconds: traverse_scoped() 全体の制限時間
        """
        self.graph_adapter = graph_adapter
        self.default_depth = default_depth
        self.fanout_limit = fanout_limit
        self.max_physical_hops = max_physical_hops
        self.timeout_seconds = timeout_seconds

    async def traverse(
        self,
        seed_ids: list[UUID] | list[str],
        edge_types: list[str] | None = None,
        depth: int | None = None,
        strict: bool = False,
    ) -> GraphResult:
        """
        グラフをトラバース

        Args:
            seed_ids: 起点ノードID
            edge_types: フィルタするエッジタイプ（Noneで全タイプ）
            depth: トラバーサルの深さ（Noneでデフォルト値）
            strict: True の場合、接続系障害を空結果に変換せず送出する (リモート用)。
                アダプターが返す正当な部分探索結果 (時間制限) はそのまま返す。

        Returns:
            GraphResult: トラバーサル結果
        """
        # 通常検索用の経路。上限の適用はアダプター側の挙動に依存する。
        # 上限と Project 境界を保証する探索には traverse_scoped() を使う。

        if self.graph_adapter is None:
            return GraphResult(nodes=[], edges=[], traversal_depth=0)

        if depth is None:
            depth = self.default_depth

        try:
            result: GraphResult = await self.graph_adapter.traverse(
                seed_ids=[str(sid) for sid in seed_ids],
                edge_types=edge_types or [],
                depth=depth,
            )
            return result

        except (ConnectionError, TimeoutError, OSError) as exc:
            if strict:
                raise
            # Graceful Degradation: 接続系の期待された障害のみ空結果に変換
            # RUF010: f-string や str() ではなく、フォーマット指定子を使用
            logger.warning(
                "Graph traversal failed: %s: %s. Returning empty results.",
                type(exc).__name__,
                exc,
                exc_info=True,
            )
            return GraphResult(
                nodes=[],
                edges=[],
                traversal_depth=0,
                partial=True,
                timeout=isinstance(exc, TimeoutError),
            )

    async def traverse_scoped(
        self,
        seed_ids: list[str],
        edge_types: list[str],
        depth: int,
        keep_in_scope: Callable[[list[str]], Awaitable[set[str]]],
    ) -> GraphResult:
        """
        スコープ内のノードだけを通る有界の幅優先探索

        エッジは from → to の向きに辿る。SUPERSEDES は論理深さを消費しない。
        keep_in_scope が返さなかったノードは結果に含めず、その先も探索しない。

        Args:
            seed_ids: 起点ノードID (スコープ内であること)
            edge_types: 辿るエッジ種別 (空リストで全種別)
            depth: 論理深さの上限
            keep_in_scope: ID のうちスコープ内のものを返す関数

        Returns:
            nodes は {"id", "depth"} で、グラフ経由で到達したノードのみを近い順に含む。
            seed は、別の seed から到達した場合に限り含まれる。

        Raises:
            GraphUnsupportedError: アダプターが有界探索に対応していない
            GraphUnavailableError: グラフバックエンドの障害
        """
        adapter = self.graph_adapter
        if not isinstance(adapter, GraphExpansionAdapter):
            raise GraphUnsupportedError(type(adapter).__name__)

        search = _ScopedSearch(self, adapter, seed_ids, edge_types, keep_in_scope)
        timed_out = False
        try:
            async with asyncio.timeout(self.timeout_seconds):
                await search.run(depth)
        except TimeoutError:
            logger.warning(
                "Graph traversal exceeded %.2fs; returning partial result.", self.timeout_seconds
            )
            timed_out = True
        return search.result(timed_out=timed_out)


class _ScopedSearch:
    """traverse_scoped() 1 回分の探索状態。"""

    def __init__(
        self,
        limits: GraphTraversal,
        adapter: GraphExpansionAdapter,
        seed_ids: list[str],
        edge_types: list[str],
        keep_in_scope: Callable[[list[str]], Awaitable[set[str]]],
    ) -> None:
        self._limits = limits
        self._adapter = adapter
        self._edge_types = edge_types
        self._keep_in_scope = keep_in_scope
        self._seeds = set(seed_ids)
        self._depth = dict.fromkeys(seed_ids, 0)
        self._hops = dict.fromkeys(seed_ids, 0)
        self._origins = {seed: {seed} for seed in seed_ids}
        self._reached: dict[str, int] = {}
        self._edges: list[Edge] = []
        self._edge_keys: set[tuple[str, str, str]] = set()
        self._truncated = False

    async def run(self, max_depth: int) -> None:
        level = list(self._depth)
        for depth in range(max_depth + 1):
            # 論理深さ depth + 1 の候補。SUPERSEDES でより浅く届く可能性があるため、
            # この深さの SUPERSEDES を辿り終えてから確定する。
            deeper: list[Edge] = []
            while level:
                edges = await self._expand(level, last=depth == max_depth)
                deeper.extend(e for e in edges if e.edge_type != SUPERSEDES)
                level = await self._visit([e for e in edges if e.edge_type == SUPERSEDES], depth)
            level = await self._visit(deeper, depth + 1)
            if not level:
                return

    async def _expand(self, node_ids: list[str], *, last: bool) -> list[Edge]:
        """1 ホップ分のエッジを、fanout と物理ホップの上限内で取得する。"""
        edge_types = self._edge_types
        if last:
            # 最深部では論理深さを消費しない SUPERSEDES だけを辿れる
            if edge_types and SUPERSEDES not in edge_types:
                return []
            edge_types = [SUPERSEDES]
        if not node_ids:
            return []

        fanout = self._limits.fanout_limit
        try:
            found = await self._adapter.expand_edges(
                node_ids,
                edge_types,
                # 上限を超えたことを検出するため 1 件多く取得する
                limit_per_node=fanout + 1,
                timeout_seconds=self._limits.timeout_seconds,
            )
        except TimeoutError:
            raise
        except Exception as exc:
            logger.warning("Graph expansion failed: %s", type(exc).__name__, exc_info=True)
            raise GraphUnavailableError(type(exc).__name__) from exc

        used: dict[str, int] = {}
        edges: list[Edge] = []
        for edge in found:
            used[edge.from_id] = used.get(edge.from_id, 0) + 1
            if used[edge.from_id] > fanout:
                self._truncated = True
            elif self._hops[edge.from_id] >= self._limits.max_physical_hops:
                self._truncated = True
            else:
                edges.append(edge)
        if self._truncated:
            logger.warning(
                "Traversal limit reached (fanout=%d, physical_hops=%d).",
                fanout,
                self._limits.max_physical_hops,
            )
        return edges

    async def _visit(self, edges: list[Edge], depth: int) -> list[str]:
        """エッジの終点を深さ depth で訪問し、新しく訪問したノードを返す。"""
        unseen = list(dict.fromkeys(e.to_id for e in edges if e.to_id not in self._depth))
        try:
            in_scope = await self._keep_in_scope(unseen) if unseen else set()
        except TimeoutError:
            raise
        except Exception as exc:
            logger.warning("Graph scope check failed: %s", type(exc).__name__, exc_info=True)
            raise GraphUnavailableError(type(exc).__name__) from exc

        added: list[str] = []
        for edge in edges:
            target = edge.to_id
            source_origins = self._origins[edge.from_id]
            if target not in self._depth:
                if target not in in_scope:
                    continue
                if len(self._depth) >= MAX_VISITED_NODES:
                    self._truncated = True
                    continue
                self._depth[target] = depth
                self._hops[target] = self._hops[edge.from_id] + 1
                self._origins[target] = set(source_origins)
                self._reached[target] = depth
                added.append(target)
            else:
                origins = self._origins[target]
                origins_added = source_origins - origins
                if origins_added:
                    origins.update(origins_added)
                    added.append(target)

                if target not in self._seeds:
                    candidate_hops = self._hops[edge.from_id] + 1
                    if depth < self._depth[target] or (
                        depth == self._depth[target] and candidate_hops < self._hops[target]
                    ):
                        self._depth[target] = depth
                        self._hops[target] = candidate_hops
                        self._reached[target] = depth
                        if target not in added:
                            added.append(target)

            if target in self._seeds and any(origin != target for origin in source_origins):
                self._reached[target] = min(self._reached.get(target, depth), depth)

            key = (edge.from_id, edge.to_id, edge.edge_type)
            if key not in self._edge_keys:
                self._edge_keys.add(key)
                self._edges.append(edge)
        return list(dict.fromkeys(added))

    def result(self, *, timed_out: bool) -> GraphResult:
        nodes: list[dict[str, object]] = [
            {"id": node_id, "depth": depth} for node_id, depth in self._reached.items()
        ]
        return GraphResult(
            nodes=nodes,
            edges=self._edges,
            traversal_depth=max(self._depth.values(), default=0),
            partial=timed_out or self._truncated,
            timeout=timed_out,
            truncated=self._truncated,
        )
