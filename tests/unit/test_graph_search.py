"""Issue #378: memory_search_graph(edge_types, depth) の有界グラフ探索。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio

from context_store.ingestion.graph_linker import EdgeType
from context_store.models.graph import EDGE_TYPES
from context_store.models.memory import MemoryType
from context_store.retrieval.pipeline import SearchSourceError
from context_store.storage.neo4j import Neo4jGraphAdapter
from tests.unit.semantics_helpers import Env, ids, sqlite_env


@pytest_asyncio.fixture
async def env(tmp_path: Path) -> AsyncIterator[Env]:
    async with sqlite_env(tmp_path) as e:
        yield e


async def _seeded(env: Env) -> str:
    """類似度上位 3 件 (seed 上限) を占める記憶を作り、先頭の ID を返す。"""
    first = await env.add("seed 0", similarity=0.99)
    await env.add("seed 1", similarity=0.98)
    await env.add("seed 2", similarity=0.97)
    return first


async def _chain(env: Env, start: str, length: int, edge_type: str = "REFERENCES") -> list[str]:
    nodes = []
    for i in range(length):
        node = await env.add(f"chain {i}")
        await env.link(start, node, edge_type)
        nodes.append(node)
        start = node
    return nodes


def _expanded(result: Any) -> dict[str, int]:
    return {r["memory_id"]: r["graph_depth"] for r in result["results"] if r["role"] == "expanded"}


# --- edge_types / depth ---


@pytest.mark.asyncio
async def test_edge_types_constrain_every_hop(env: Env) -> None:
    seed = await _seeded(env)
    wanted = await env.add("wanted")
    blocked = await env.add("blocked")
    behind = await env.add("behind blocked")
    await env.link(seed, wanted, "REFERENCES")
    await env.link(seed, blocked, "TEMPORAL_NEXT")
    await env.link(blocked, behind, "REFERENCES")
    result = await env.orchestrator.search_graph(
        "query", edge_types=["REFERENCES"], depth=3, project="p"
    )
    assert _expanded(result) == {wanted: 1}
    assert {e["edge_type"] for e in result["graph"]["edges"]} == {"REFERENCES"}
    assert result["graph"]["edge_types"] == ["REFERENCES"]


@pytest.mark.asyncio
@pytest.mark.parametrize("edge_types", [None, []])
async def test_unspecified_and_empty_edge_types_mean_all(
    env: Env, edge_types: list[str] | None
) -> None:
    seed = await _seeded(env)
    a, b = await env.add("a"), await env.add("b")
    await env.link(seed, a, "REFERENCES")
    await env.link(seed, b, "SEMANTICALLY_RELATED")
    result = await env.orchestrator.search_graph("query", edge_types=edge_types, project="p")
    assert _expanded(result) == {a: 1, b: 1}


@pytest.mark.asyncio
@pytest.mark.parametrize("depth", [1, 2, 3, 5])
async def test_depth_controls_reach(env: Env, depth: int) -> None:
    chain = await _chain(env, await _seeded(env), 6)
    result = await env.orchestrator.search_graph("query", depth=depth, project="p")
    assert _expanded(result) == {node: i + 1 for i, node in enumerate(chain[:depth])}
    assert result["graph"]["status"] == "completed"
    assert result["graph"]["depth"] == depth
    assert result["graph"]["reached_depth"] == depth


@pytest.mark.asyncio
async def test_supersedes_does_not_consume_logical_depth(env: Env) -> None:
    seed = await _seeded(env)
    old = await _chain(env, seed, 3, "SUPERSEDES")
    tail = await env.add("tail")
    await env.link(old[-1], tail)
    result = await env.orchestrator.search_graph("query", depth=1, project="p")
    assert _expanded(result) == {**{node: 0 for node in old}, tail: 1}


@pytest.mark.asyncio
async def test_shortest_logical_depth_wins_across_paths(env: Env) -> None:
    """長い SUPERSEDES 経路が短い論理深さを与える場合、その先も探索できる。"""
    seed = await _seeded(env)
    direct, end = await env.add("direct"), await env.add("end")
    middle = await env.add("middle")
    await env.link(seed, direct)
    await env.link(seed, middle, "SUPERSEDES")
    await env.link(middle, direct, "SUPERSEDES")
    await env.link(direct, end)
    result = await env.orchestrator.search_graph("query", depth=1, project="p")
    assert _expanded(result) == {middle: 0, direct: 0, end: 1}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad", [["NOPE"], ["references"], [""], ["REFERENCES", "X-Y"], "REFERENCES"]
)
async def test_invalid_edge_types_are_rejected(env: Env, bad: Any) -> None:
    with pytest.raises(ValueError, match="edge_types"):
        await env.orchestrator.search_graph("query", edge_types=bad, project="p")


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [-1, 0, 6, True, "2", 1.5, None])
async def test_invalid_depth_is_rejected(env: Env, bad: Any) -> None:
    with pytest.raises(ValueError, match="depth"):
        await env.orchestrator.search_graph("query", depth=bad, project="p")


def test_public_edge_types_cover_every_type_the_linker_creates() -> None:
    created = {v for k, v in vars(EdgeType).items() if k.isupper()}
    assert created <= EDGE_TYPES


# --- 安全性: cycle / self-loop / fanout / 上限 ---


@pytest.mark.asyncio
async def test_cycles_self_loops_and_duplicate_paths_terminate(env: Env) -> None:
    seed = await _seeded(env)
    a, b = await env.add("a"), await env.add("b")
    for edge in ((seed, a), (seed, b), (a, b), (b, a), (b, seed), (a, a), (seed, seed)):
        await env.link(*edge)
    await env.link(a, b, "SUPERSEDES")
    await env.link(b, a, "SUPERSEDES")
    result = await env.orchestrator.search_graph("query", depth=5, project="p")
    assert len(ids(result)) == len(set(ids(result)))
    assert _expanded(result) == {a: 1, b: 1}


@pytest.mark.asyncio
async def test_fanout_limit_is_enforced_and_reported(tmp_path: Path) -> None:
    async with sqlite_env(tmp_path, graph_fanout_limit=4) as env:
        seed = await _seeded(env)
        for i in range(20):
            await env.link(seed, await env.add(f"leaf {i}"))
        first = await env.orchestrator.search_graph("query", project="p")
        second = await env.orchestrator.search_graph("query", project="p")
    assert first["graph"]["status"] == "truncated"
    assert len(first["graph"]["edges"]) == 4
    assert first["graph"]["edges"] == second["graph"]["edges"]


@pytest.mark.asyncio
async def test_physical_hop_limit_bounds_supersedes_chain(tmp_path: Path) -> None:
    async with sqlite_env(tmp_path, graph_max_physical_hops=3) as env:
        chain = await _chain(env, await _seeded(env), 6, "SUPERSEDES")
        result = await env.orchestrator.search_graph("query", project="p")
    assert set(_expanded(result)) == set(chain[:3])
    assert result["graph"]["status"] == "truncated"


@pytest.mark.asyncio
async def test_result_count_is_limited_but_total_is_reported(env: Env) -> None:
    seed = await _seeded(env)
    for i in range(20):
        await env.link(seed, await env.add(f"leaf {i}"))
    result = await env.orchestrator.search_graph("query", project="p")
    assert len(result["results"]) == 10
    assert result["total_count"] == 23


# --- Project 分離 ---


@pytest.mark.asyncio
async def test_traversal_never_passes_through_another_project(env: Env) -> None:
    seed = await _seeded(env)
    foreign = await env.add("foreign", project="other")
    beyond = await env.add("own memory behind foreign")
    unscoped = await env.add("no project", project=None)
    await env.link(seed, foreign)
    await env.link(foreign, beyond)
    await env.link(seed, unscoped)
    expand = env.graph.expand_edges
    asked: list[str] = []

    async def spy(node_ids: list[str], *args: Any, **kwargs: Any) -> Any:
        asked.extend(node_ids)
        return await expand(node_ids, *args, **kwargs)

    env.graph.expand_edges = spy  # type: ignore[method-assign]
    result = await env.orchestrator.search_graph("query", depth=5, project="p")
    assert _expanded(result) == {}
    assert result["graph"]["edges"] == []
    assert foreign not in asked and unscoped not in asked
    assert foreign not in str(result)


@pytest.mark.asyncio
async def test_unknown_legacy_memory_type_does_not_abort_scoped_traversal(env: Env) -> None:
    seed = await _seeded(env)
    legacy = await env.add("legacy", similarity=-0.5)
    valid = await env.add("valid neighbour", similarity=-0.5)
    behind_legacy = await env.add("behind legacy", similarity=-0.5)
    await env.link(seed, legacy)
    await env.link(seed, valid)
    await env.link(legacy, behind_legacy)
    async with env.storage._db() as conn:
        await conn.execute("UPDATE memories SET memory_type = 'fact' WHERE id = ?", (legacy,))
        await conn.commit()

    result = await env.orchestrator.search_graph("query", depth=3, project="p")

    assert result["graph"]["status"] == "completed"
    assert _expanded(result) == {valid: 1}
    assert legacy not in str(result)
    assert behind_legacy not in str(result)


@pytest.mark.asyncio
async def test_seeds_stay_in_project(env: Env) -> None:
    await env.add("foreign best match", similarity=1.0, project="other")
    mine = await env.add("mine", similarity=0.1)
    result = await env.orchestrator.search_graph("query", project="p")
    assert ids(result) == [mine]


@pytest.mark.asyncio
@pytest.mark.parametrize("project", [None, "", "   ", "/"])
async def test_blank_project_never_becomes_a_global_search(env: Env, project: str | None) -> None:
    await env.add("secret", similarity=1.0, project="other")
    with pytest.raises(ValueError, match="project is required"):
        await env.orchestrator.search_graph("query", project=project)


# --- Provenance ---


@pytest.mark.asyncio
async def test_seed_and_graph_results_are_distinguished(env: Env) -> None:
    seed = await _seeded(env)
    neighbour = await env.add("neighbour", memory_type=MemoryType.PROCEDURAL)
    await env.link(seed, neighbour)
    result = await env.orchestrator.search_graph("query", project="p")
    rows = {r["memory_id"]: r for r in result["results"]}
    assert (rows[seed]["role"], rows[seed]["sources"]) == ("seed", ["vector"])
    assert (rows[neighbour]["role"], rows[neighbour]["sources"]) == ("expanded", ["graph"])
    assert rows[neighbour]["memory_type"] == "procedural"
    assert seed in result["graph"]["seed_ids"] and neighbour not in result["graph"]["seed_ids"]
    assert result["strategy"]["keyword_weight"] == 0.0


@pytest.mark.asyncio
async def test_seed_reached_from_another_seed_keeps_both_sources(env: Env) -> None:
    first = await env.add("seed 0", similarity=0.99)
    second = await env.add("seed 1", similarity=0.98)
    await env.link(first, second)
    result = await env.orchestrator.search_graph("query", project="p")
    rows = {r["memory_id"]: r for r in result["results"]}
    assert len(result["results"]) == 2
    assert (rows[second]["role"], rows[second]["sources"]) == ("seed", ["vector", "graph"])
    assert rows[first]["sources"] == ["vector"]


@pytest.mark.asyncio
async def test_seed_selection_is_repeatable(env: Env) -> None:
    for i in range(6):
        await env.add(f"tie {i}", similarity=0.5)
    runs = [await env.orchestrator.search_graph("query", project="p") for _ in range(3)]
    assert len(runs[0]["graph"]["seed_ids"]) == 3
    assert all(r["graph"]["seed_ids"] == runs[0]["graph"]["seed_ids"] for r in runs)


# --- 0 件 / 障害 / Timeout / Cancellation の区別 ---


@pytest.mark.asyncio
async def test_no_seed_and_no_neighbour_are_distinct_successes(env: Env) -> None:
    empty = await env.orchestrator.search_graph("query", project="p")
    assert (empty["results"], empty["graph"]["status"]) == ([], "no_seeds")
    await env.add("alone", similarity=0.9)
    alone = await env.orchestrator.search_graph("query", project="p")
    assert (len(alone["results"]), alone["graph"]["status"]) == (1, "completed")
    assert alone["degraded_sources"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("exc", [ConnectionError("x"), RuntimeError("driver failure")])
async def test_backend_failure_is_reported_as_unavailable(env: Env, exc: Exception) -> None:
    seed = await _seeded(env)
    env.graph.expand_edges = AsyncMock(side_effect=exc)  # type: ignore[method-assign]
    result = await env.orchestrator.search_graph("query", project="p")
    assert result["graph"]["status"] == "unavailable"
    assert result["degraded_sources"] == ["graph"]
    assert seed in ids(result) and _expanded(result) == {}


@pytest.mark.asyncio
async def test_scope_read_failure_keeps_seeds_and_reports_unavailable(env: Env) -> None:
    seed = await _seeded(env)
    neighbour = await env.add("neighbour")
    await env.link(seed, neighbour)
    env.storage.get_memories_batch = AsyncMock(side_effect=RuntimeError("storage down"))  # type: ignore[method-assign]

    result = await env.orchestrator.search_graph("query", project="p")

    assert result["graph"]["status"] == "unavailable"
    assert result["degraded_sources"] == ["graph"]
    assert seed in ids(result) and neighbour not in ids(result)


@pytest.mark.asyncio
async def test_adapter_without_expansion_is_reported_as_unsupported(env: Env) -> None:
    await _seeded(env)
    env.pipeline.graph_traversal.graph_adapter = object()  # type: ignore[assignment]
    result = await env.orchestrator.search_graph("query", project="p")
    assert result["graph"]["status"] == "unsupported"
    assert result["degraded_sources"] == ["graph"]


@pytest.mark.asyncio
async def test_timeout_keeps_partial_results_and_is_reported(tmp_path: Path) -> None:
    async with sqlite_env(tmp_path, graph_traversal_timeout_seconds=0.3) as env:
        chain = await _chain(env, await _seeded(env), 2)
        expand = env.graph.expand_edges
        calls = 0

        async def slow_second(*args: Any, **kwargs: Any) -> Any:
            nonlocal calls
            calls += 1
            if calls > 1:
                await asyncio.sleep(30)
            return await expand(*args, **kwargs)

        env.graph.expand_edges = slow_second  # type: ignore[method-assign]
        result = await env.orchestrator.search_graph("query", project="p")
    assert result["graph"]["status"] == "timeout"
    assert result["degraded_sources"] == ["graph"]
    assert set(_expanded(result)) == {chain[0]}


@pytest.mark.asyncio
async def test_cancellation_propagates(env: Env) -> None:
    await _seeded(env)
    started = asyncio.Event()

    async def hang(*_: Any, **__: Any) -> Any:
        started.set()
        await asyncio.sleep(30)

    env.graph.expand_edges = hang  # type: ignore[method-assign]
    task = asyncio.create_task(env.orchestrator.search_graph("query", project="p"))
    await asyncio.wait_for(started.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_seed_search_failure_is_an_error_not_an_empty_result(env: Env) -> None:
    env.storage.vector_search = AsyncMock(side_effect=RuntimeError("down"))  # type: ignore[method-assign]
    with pytest.raises(SearchSourceError):
        await env.orchestrator.search_graph("query", project="p")


@pytest.mark.asyncio
async def test_normal_search_does_not_use_dedicated_traversal(env: Env) -> None:
    await _chain(env, await _seeded(env), 1)
    env.graph.expand_edges = AsyncMock()  # type: ignore[method-assign]
    result = await env.orchestrator.search("query", project="p")
    env.graph.expand_edges.assert_not_awaited()
    assert "graph" not in result
    assert all("role" not in r for r in result["results"])


# --- Neo4j アダプター (モック) ---


def _neo4j(run: AsyncMock) -> Neo4jGraphAdapter:
    session = MagicMock(run=run)
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=None)
    return Neo4jGraphAdapter(MagicMock(session=MagicMock(return_value=session)))


@pytest.mark.asyncio
async def test_neo4j_expansion_is_directed_filtered_and_limited() -> None:
    async def records() -> AsyncIterator[dict[str, Any]]:
        yield {"from_id": "a", "to_id": "b", "edge_type": "REFERENCES", "properties": {"w": 1}}

    run = AsyncMock(return_value=records())
    edges = await _neo4j(run).expand_edges(
        ["a"], ["REFERENCES"], limit_per_node=5, timeout_seconds=1.5
    )
    query = run.await_args.args[0]
    assert (query.timeout, "-[r]->" in query.text) == (1.5, True)
    assert "$edge_types" in query.text and "LIMIT $limit_per_node" in query.text
    assert run.await_args.kwargs == {
        "node_ids": ["a"],
        "edge_types": ["REFERENCES"],
        "limit_per_node": 5,
    }
    assert [(e.from_id, e.to_id, e.edge_type) for e in edges] == [("a", "b", "REFERENCES")]


@pytest.mark.asyncio
async def test_neo4j_failures_are_not_reported_as_complete_results() -> None:
    adapter = _neo4j(AsyncMock(side_effect=RuntimeError("down")))
    with pytest.raises(RuntimeError):
        await adapter.expand_edges(["a"], [], limit_per_node=5, timeout_seconds=1.0)
    assert (await adapter.traverse(["a"], [], depth=1)).partial is True
