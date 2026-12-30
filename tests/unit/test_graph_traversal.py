"""Graph Traversal のテスト"""

from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

import pytest

from context_store.models.graph import Edge, GraphResult
from context_store.retrieval.graph_traversal import GraphTraversal, _ScopedSearch


class _ExpansionAdapter:
    def __init__(self, edges: list[Edge]) -> None:
        self.edges = edges

    async def expand_edges(
        self,
        node_ids: list[str],
        edge_types: list[str],
        *,
        limit_per_node: int,
        timeout_seconds: float,
    ) -> list[Edge]:
        del limit_per_node, timeout_seconds
        return [
            edge
            for edge in self.edges
            if edge.from_id in node_ids and (not edge_types or edge.edge_type in edge_types)
        ]


@pytest.mark.asyncio
async def test_scoped_search_propagates_all_seed_origins() -> None:
    first, second, middle = "first", "second", "middle"
    adapter = _ExpansionAdapter(
        [
            Edge(from_id=first, to_id=middle, edge_type="LINKS"),
            Edge(from_id=second, to_id=middle, edge_type="LINKS"),
            Edge(from_id=middle, to_id=first, edge_type="LINKS"),
        ]
    )
    traversal = GraphTraversal(adapter, max_physical_hops=4)  # type: ignore[arg-type]

    result = await traversal.traverse_scoped(
        [first, second], ["LINKS"], 2, lambda node_ids: _all_in_scope(node_ids)
    )

    assert {node["id"] for node in result.nodes} == {first, middle}


async def _all_in_scope(node_ids: list[str]) -> set[str]:
    return set(node_ids)


@pytest.mark.asyncio
async def test_scoped_search_does_not_truncate_at_hop_limit_without_outgoing_edges() -> None:
    adapter = _ExpansionAdapter([Edge(from_id="seed", to_id="leaf", edge_type="LINKS")])
    traversal = GraphTraversal(adapter, max_physical_hops=1)  # type: ignore[arg-type]

    result = await traversal.traverse_scoped(["seed"], ["LINKS"], 2, _all_in_scope)

    assert result.truncated is False


@pytest.mark.asyncio
async def test_scoped_search_keeps_timeout_from_scope_check() -> None:
    adapter = _ExpansionAdapter([Edge(from_id="seed", to_id="leaf", edge_type="LINKS")])
    traversal = GraphTraversal(adapter, max_physical_hops=3)  # type: ignore[arg-type]

    async def timeout_scope_check(node_ids: list[str]) -> set[str]:
        raise TimeoutError("scope read timed out")

    result = await traversal.traverse_scoped(["seed"], ["LINKS"], 2, timeout_scope_check)

    assert result.timeout is True
    assert result.truncated is False


@pytest.mark.asyncio
async def test_scoped_search_expands_node_after_shorter_physical_route_is_found() -> None:
    adapter = _ExpansionAdapter([Edge(from_id="high", to_id="N", edge_type="LINKS")])
    traversal = GraphTraversal(adapter, max_physical_hops=3)  # type: ignore[arg-type]
    search = _ScopedSearch(traversal, adapter, ["high", "low"], ["LINKS"], _all_in_scope)
    search._hops.update({"high": 2, "low": 0})
    reached = await search._visit(
        [
            Edge(from_id="high", to_id="N", edge_type="LINKS"),
            Edge(from_id="low", to_id="N", edge_type="LINKS"),
        ],
        1,
    )
    search._adapter.edges.append(Edge(from_id="N", to_id="Y", edge_type="LINKS"))
    expanded = await search._expand(reached, last=False)
    await search._visit(expanded, 2)

    assert "Y" in {node["id"] for node in search.result(timed_out=False).nodes}


@pytest.fixture
def graph_adapter():
    """Graph Adapter のモック"""
    mock = MagicMock()
    mock.traverse = AsyncMock(
        return_value=GraphResult(
            nodes=[
                {"id": str(UUID("00000000-0000-0000-0000-000000000001")), "score": 0.85},
                {"id": str(UUID("00000000-0000-0000-0000-000000000002")), "score": 0.75},
            ],
            edges=[
                Edge(
                    from_id=str(UUID("00000000-0000-0000-0000-000000000001")),
                    to_id=str(UUID("00000000-0000-0000-0000-000000000002")),
                    edge_type="links",
                )
            ],
            traversal_depth=1,
        )
    )
    return mock


@pytest.fixture
def graph_traversal(graph_adapter):
    """GraphTraversal インスタンス"""
    return GraphTraversal(graph_adapter=graph_adapter)


class TestGraphTraversal:
    """グラフトラバーサルのテスト"""

    @pytest.mark.asyncio
    async def test_traverse_with_seed_ids(self, graph_traversal, graph_adapter):
        """Traverse the graph starting from seed node IDs."""
        seed_ids = [UUID("00000000-0000-0000-0000-000000000010")]
        edge_types = ["SEMANTICALLY_RELATED"]
        result = await graph_traversal.traverse(
            seed_ids=seed_ids,
            edge_types=edge_types,
            depth=2,
        )

        graph_adapter.traverse.assert_called_once()
        call_args = graph_adapter.traverse.call_args
        assert call_args[1]["seed_ids"] == [str(s) for s in seed_ids]
        assert call_args[1]["edge_types"] == edge_types
        assert call_args[1]["depth"] == 2
        assert isinstance(result, GraphResult)

    @pytest.mark.asyncio
    async def test_traverse_with_edge_type_filter(self, graph_traversal, graph_adapter):
        """Filter graph traversal by specific edge types."""
        seed_ids = [UUID("00000000-0000-0000-0000-000000000010")]
        edge_types = ["CAUSED_BY", "RESULTED_IN"]
        await graph_traversal.traverse(
            seed_ids=seed_ids,
            edge_types=edge_types,
            depth=3,
        )

        call_args = graph_adapter.traverse.call_args
        assert call_args[1]["edge_types"] == edge_types

    @pytest.mark.asyncio
    async def test_traverse_calls_adapter(self, graph_traversal, graph_adapter):
        """アダプターを正しく呼び出すこと"""
        graph_adapter.traverse.return_value = GraphResult(
            nodes=[
                {"id": "node1", "score": 0.85},
                {"id": "node2", "score": 0.75},
            ],
            edges=[Edge(from_id="node1", to_id="node2", edge_type="links")],
            traversal_depth=2,
        )
        seed_ids = [UUID("00000000-0000-0000-0000-000000000010")]

        result = await graph_traversal.traverse(
            seed_ids=seed_ids,
            edge_types=["links"],
            depth=3,
        )

        assert isinstance(result, GraphResult)
        assert len(result.nodes) == 2
        assert result.nodes[0]["score"] == 0.85
        graph_traversal.graph_adapter.traverse.assert_called_once_with(
            seed_ids=[str(seed_ids[0])],
            edge_types=["links"],
            depth=3,
        )

    @pytest.mark.asyncio
    async def test_traverse_returns_graph_result(self, graph_traversal):
        """GraphResult が返されること"""
        seed_ids = [UUID("00000000-0000-0000-0000-000000000010")]
        result = await graph_traversal.traverse(seed_ids=seed_ids, edge_types=None, depth=2)

        assert isinstance(result, GraphResult)
        assert len(result.nodes) == 2
        assert result.nodes[0]["score"] == 0.85

    @pytest.mark.asyncio
    async def test_traverse_handles_empty_results(self, graph_traversal, graph_adapter):
        """結果が空の場合に対応"""
        graph_adapter.traverse.return_value = GraphResult(nodes=[], edges=[], traversal_depth=2)
        seed_ids = [UUID("00000000-0000-0000-0000-000000000010")]

        result = await graph_traversal.traverse(seed_ids=seed_ids, edge_types=None, depth=2)

        assert isinstance(result, GraphResult)
        assert result.nodes == []
        assert result.edges == []

    @pytest.mark.asyncio
    async def test_traverse_with_default_depth(self, graph_traversal, graph_adapter):
        """デフォルトのグラフ深さを使用"""
        seed_ids = [UUID("00000000-0000-0000-0000-000000000010")]
        await graph_traversal.traverse(seed_ids=seed_ids)

        call_args = graph_adapter.traverse.call_args
        assert call_args[1]["depth"] == graph_traversal.default_depth  # デフォルト
        assert call_args[1]["edge_types"] == []

    @pytest.mark.asyncio
    async def test_traverse_graceful_degradation_on_error(self, graph_traversal, graph_adapter):
        """グラフアダプター失敗時に空の GraphResult を返す(Graceful Degradation)"""

        graph_adapter.traverse.side_effect = ConnectionError("Connection failed")
        seed_ids = [UUID("00000000-0000-0000-0000-000000000010")]

        result = await graph_traversal.traverse(seed_ids=seed_ids, edge_types=None, depth=2)

        assert isinstance(result, GraphResult)
        assert result.nodes == []
        assert result.edges == []
        assert result.traversal_depth == 0
        assert result.partial is True
        assert result.timeout is False

    @pytest.mark.asyncio
    async def test_traverse_graceful_degradation_on_timeout(self, graph_traversal, graph_adapter):
        """タイムアウト時に partial と timeout が立った GraphResult を返す。"""
        graph_adapter.traverse.side_effect = TimeoutError("Timeout")
        seed_ids = [UUID("00000000-0000-0000-0000-000000000010")]

        result = await graph_traversal.traverse(seed_ids=seed_ids, edge_types=None, depth=2)

        assert isinstance(result, GraphResult)
        assert result.nodes == []
        assert result.edges == []
        assert result.traversal_depth == 0
        assert result.partial is True
        assert result.timeout is True

    @pytest.mark.asyncio
    async def test_traverse_graceful_degradation_on_oserror(self, graph_traversal, graph_adapter):
        """OSError 時も graceful degradation で空結果を返す。"""
        graph_adapter.traverse.side_effect = OSError("Connection reset")
        seed_ids = [UUID("00000000-0000-0000-0000-000000000010")]

        result = await graph_traversal.traverse(seed_ids=seed_ids, edge_types=None, depth=2)

        assert isinstance(result, GraphResult)
        assert result.nodes == []
        assert result.edges == []
        assert result.traversal_depth == 0
        assert result.partial is True
        assert result.timeout is False

    @pytest.mark.asyncio
    async def test_traverse_seed_ids_converted_to_str(self, graph_traversal, graph_adapter):
        """UUID が文字列に変換されてアダプターに渡されること"""
        seed_ids = [
            UUID("00000000-0000-0000-0000-000000000010"),
            UUID("00000000-0000-0000-0000-000000000020"),
        ]
        await graph_traversal.traverse(seed_ids=seed_ids)

        call_args = graph_adapter.traverse.call_args
        passed_ids = call_args[1]["seed_ids"]
        expected_ids = [str(uid) for uid in seed_ids]
        assert passed_ids == expected_ids


# --- PR #387 F-001: strict モードでは接続系障害を空結果に変換しない ---


@pytest.mark.asyncio
@pytest.mark.parametrize("exc_type", [ConnectionError, TimeoutError, OSError])
async def test_strict_traverse_propagates_connection_failures(graph_adapter, exc_type):
    graph_adapter.traverse.side_effect = exc_type("graph down")
    traversal = GraphTraversal(graph_adapter=graph_adapter)
    with pytest.raises(exc_type):
        await traversal.traverse(seed_ids=["00000000-0000-0000-0000-000000000001"], strict=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("exc_type", [ConnectionError, TimeoutError, OSError])
async def test_non_strict_traverse_keeps_graceful_degradation(graph_adapter, exc_type):
    graph_adapter.traverse.side_effect = exc_type("graph down")
    traversal = GraphTraversal(graph_adapter=graph_adapter)
    result = await traversal.traverse(seed_ids=["00000000-0000-0000-0000-000000000001"])
    assert result.nodes == [] and result.partial is True


@pytest.mark.asyncio
async def test_strict_traverse_keeps_adapter_partial_result(graph_adapter):
    """アダプターが返す正当な部分探索結果 (時間制限) は strict でも障害扱いしない。"""
    partial = GraphResult(nodes=[], edges=[], traversal_depth=1, partial=True, timeout=True)
    graph_adapter.traverse.return_value = partial
    traversal = GraphTraversal(graph_adapter=graph_adapter)
    result = await traversal.traverse(
        seed_ids=["00000000-0000-0000-0000-000000000001"], strict=True
    )
    assert result is partial
