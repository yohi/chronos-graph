"""Neo4j Graph Adapter using the official neo4j async driver."""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from pydantic import SecretStr

from context_store.models.graph import Edge, GraphResult
from context_store.storage.protocols import StorageError

logger = logging.getLogger(__name__)
_EDGE_TYPE_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _is_valid_edge_type(edge_type: str) -> bool:
    return bool(_EDGE_TYPE_PATTERN.fullmatch(edge_type))


class Neo4jGraphAdapter:
    """GraphAdapter implementation backed by Neo4j.

    All methods implement Graceful Degradation: connection/query failures are
    logged and silently ignored so that the rest of the system continues to
    function without graph capabilities.
    """

    # ------------------------------------------------------------------
    # Factory
    # ------------------------------------------------------------------

    @classmethod
    async def create(
        cls,
        uri: str,
        user: str,
        password: str | SecretStr,
        *,
        read_only: bool = False,
    ) -> "Neo4jGraphAdapter":
        """Create a new adapter by connecting to Neo4j."""
        import neo4j
        from pydantic import SecretStr

        actual_password = (
            password.get_secret_value() if isinstance(password, SecretStr) else password
        )
        driver = neo4j.AsyncGraphDatabase.driver(uri, auth=(user, actual_password))
        return cls(driver, read_only=read_only)

    def __init__(self, driver: Any, *, read_only: bool = False) -> None:
        self._driver = driver
        self._read_only = read_only

    # ------------------------------------------------------------------
    # GraphAdapter Protocol
    # ------------------------------------------------------------------

    async def create_node(self, memory_id: str, metadata: dict[str, Any]) -> None:
        """Create or upsert a graph node for the given memory ID."""
        if self._read_only:
            logger.debug("Neo4j create_node skipped (read_only)")
            return

        import neo4j

        cypher = """
            MERGE (m:Memory {id: $id})
            ON CREATE SET m += $props
            ON MATCH  SET m += $props
        """
        try:
            async with self._session(access_mode=neo4j.WRITE_ACCESS) as session:
                await session.run(cypher, id=memory_id, props=metadata)
        except Exception as exc:
            logger.warning("Neo4j create_node failed (degraded): %s", exc)

    async def create_edge(
        self, from_id: str, to_id: str, edge_type: str, props: dict[str, Any]
    ) -> None:
        """Create a directed edge between two nodes."""
        if self._read_only:
            logger.debug("Neo4j create_edge skipped (read_only)")
            return

        import neo4j

        if not _is_valid_edge_type(edge_type):
            logger.warning("Neo4j create_edge skipped invalid edge_type: %s", edge_type)
            return
        cypher = f"""
            MATCH (a:Memory {{id: $from_id}})
            MATCH (b:Memory {{id: $to_id}})
            MERGE (a)-[r:{edge_type}]->(b)
            ON CREATE SET r += $props
            ON MATCH  SET r += $props
        """
        try:
            async with self._session(access_mode=neo4j.WRITE_ACCESS) as session:
                await session.run(cypher, from_id=from_id, to_id=to_id, props=props)
        except Exception as exc:
            logger.warning("Neo4j create_edge failed (degraded): %s", exc)

    async def create_edges_batch(self, edges: list[dict[str, Any]]) -> None:
        """Create multiple edges in a single UNWIND operation."""
        if self._read_only:
            logger.debug("Neo4j create_edges_batch skipped (read_only)")
            return

        if not edges:
            return

        import neo4j

        # Build per-type batches to avoid dynamic relationship type in UNWIND
        # (Neo4j does not support parameterised rel types without APOC)
        batches: dict[str, list[dict[str, Any]]] = {}
        for edge in edges:
            t = edge["edge_type"]
            if not _is_valid_edge_type(t):
                logger.warning("Neo4j create_edges_batch skipped invalid edge_type: %s", t)
                continue
            batches.setdefault(t, []).append(edge)

        if not batches:
            return

        try:
            async with self._session(access_mode=neo4j.WRITE_ACCESS) as session:
                for edge_type, batch in batches.items():
                    cypher = f"""
                        UNWIND $edges AS e
                        MATCH (a:Memory {{id: e.from_id}})
                        MATCH (b:Memory {{id: e.to_id}})
                        MERGE (a)-[r:{edge_type}]->(b)
                        ON CREATE SET r += e.props
                        ON MATCH  SET r += e.props
                    """
                    await session.run(cypher, edges=batch)
        except Exception as exc:
            logger.warning("Neo4j create_edges_batch failed (degraded): %s", exc)

    async def traverse(self, seed_ids: list[str], edge_types: list[str], depth: int) -> GraphResult:
        """Traverse the graph from seed nodes up to the given depth."""
        if edge_types:
            valid_edge_types = [
                edge_type for edge_type in edge_types if _is_valid_edge_type(edge_type)
            ]
            invalid_edge_types = [
                edge_type for edge_type in edge_types if not _is_valid_edge_type(edge_type)
            ]
            for edge_type in invalid_edge_types:
                logger.warning("Neo4j traverse skipped invalid edge_type: %s", edge_type)

            rel_filter = "|".join(valid_edge_types)
            rel_pattern = f"[:{rel_filter}*1..{depth}]" if rel_filter else f"[*1..{depth}]"
        else:
            rel_pattern = f"[*1..{depth}]"

        cypher = f"""
            MATCH (start:Memory)
            WHERE start.id IN $seed_ids
            CALL {{
                WITH start
                MATCH path = (start)-{rel_pattern}-(other:Memory)
                RETURN nodes(path) AS nodes, relationships(path) AS rels
            }}
            RETURN nodes, rels
        """
        try:
            import neo4j

            async with self._session(access_mode=neo4j.READ_ACCESS) as session:
                result = await session.run(cypher, seed_ids=seed_ids)
                nodes: list[dict[str, Any]] = []
                edges: list[Edge] = []
                seen_node_ids: set[str] = set()
                seen_edge_keys: set[object] = set()
                async for record in result:
                    for node in record["nodes"]:
                        node_dict = dict(node)
                        nid = node_dict.get("id", "")
                        if nid and nid not in seen_node_ids:
                            seen_node_ids.add(nid)
                            nodes.append(node_dict)
                    for rel in record["rels"]:
                        properties = dict(rel)
                        edge_key = getattr(rel, "id", None) or getattr(rel, "identity", None)
                        if edge_key is None:
                            edge_key = (
                                str(rel.start_node["id"]),
                                str(rel.end_node["id"]),
                                rel.type,
                                tuple(sorted(properties.items())),
                            )
                        if edge_key in seen_edge_keys:
                            continue
                        seen_edge_keys.add(edge_key)
                        edges.append(
                            Edge(
                                from_id=str(rel.start_node["id"]),
                                to_id=str(rel.end_node["id"]),
                                edge_type=rel.type,
                                properties=properties,
                            )
                        )
        except Exception as exc:
            logger.warning("Neo4j traverse failed (degraded): %s", exc)
            return GraphResult(
                nodes=[],
                edges=[],
                traversal_depth=depth,
                partial=True,
                timeout=isinstance(exc, TimeoutError),
            )

        return GraphResult(nodes=nodes, edges=edges, traversal_depth=depth)

    async def expand_edges(
        self,
        node_ids: list[str],
        edge_types: list[str],
        *,
        limit_per_node: int,
        timeout_seconds: float,
    ) -> list[Edge]:
        """Return bounded outgoing edges for one traversal hop.

        Unlike ``traverse`` this raises on failure, so that callers can tell a
        broken backend from a node without neighbours.
        """
        import neo4j

        cypher = """
            UNWIND $node_ids AS node_id
            CALL {
                WITH node_id
                MATCH (a:Memory {id: node_id})-[r]->(b:Memory)
                WHERE a.id <> b.id
                  AND (size($edge_types) = 0 OR type(r) IN $edge_types)
                RETURN b.id AS to_id, type(r) AS edge_type, properties(r) AS properties
                ORDER BY to_id, edge_type
                LIMIT $limit_per_node
            }
            RETURN node_id AS from_id, to_id, edge_type, properties
            ORDER BY from_id, to_id, edge_type
        """
        async with self._session(access_mode=neo4j.READ_ACCESS) as session:
            result = await session.run(
                neo4j.Query(cypher, timeout=timeout_seconds),
                node_ids=node_ids,
                edge_types=edge_types,
                limit_per_node=limit_per_node,
            )
            return [
                Edge(
                    from_id=record["from_id"],
                    to_id=record["to_id"],
                    edge_type=record["edge_type"],
                    properties=dict(record["properties"]),
                )
                async for record in result
            ]

    async def delete_node(self, memory_id: str) -> None:
        """Delete a node and all its incident edges."""
        if self._read_only:
            logger.debug("Neo4j delete_node skipped (read_only)")
            return

        import neo4j

        cypher = "MATCH (m:Memory {id: $id}) DETACH DELETE m"
        try:
            async with self._session(access_mode=neo4j.WRITE_ACCESS) as session:
                await session.run(cypher, id=memory_id)
        except Exception as exc:
            logger.warning("Neo4j delete_node failed (degraded): %s", exc)

    async def execute_write(self, cypher: str, parameters: dict[str, Any]) -> None:
        """任意の書き込み Cypher を実行する。

        Outbox Worker / リカバリスクリプトから使用される汎用書き込み API。
        Read-only モードでは StorageError を送出する。
        失敗は呼び出し側で Exponential Backoff されるため、例外は再送する。
        """
        if self._read_only:
            raise StorageError(
                "Neo4jGraphAdapter is in read-only mode; execute_write disallowed",
                code="READ_ONLY",
                recoverable=False,
            )
        import neo4j

        async with self._session(access_mode=neo4j.WRITE_ACCESS) as session:
            await session.run(cypher, parameters)

    async def dispose(self) -> None:
        """Close the driver."""
        await self._driver.close()

    def _session(self, access_mode: str | None = None) -> Any:
        """Create a session with the given access mode, or fallback to instance default."""
        import neo4j

        if access_mode is None:
            access_mode = neo4j.READ_ACCESS if self._read_only else neo4j.WRITE_ACCESS

        return self._driver.session(default_access_mode=access_mode)

    # ------------------------------------------------------------------
    # Dashboard graph queries (PR 3-4)
    # ------------------------------------------------------------------

    async def list_edges_for_memories(self, memory_ids: list[str]) -> list[Edge]:
        """Return all edges where BOTH endpoints are in ``memory_ids``.

        This implementation chunks the input IDs by ``from_id`` for efficiency
        and filters ``to_id`` in Python to avoid O(n^2) queries or large parameter sets.
        """
        if not memory_ids:
            return []

        import neo4j

        ids_set = set(memory_ids)
        unique_ids = list(ids_set)
        # Neo4j has no hard parameter limit like SQLite (999),
        # but chunking ensures stability with very large memory_ids sets.
        CHUNK_SIZE = 1000
        all_edges: list[Edge] = []

        query = """
        MATCH (a:Memory)-[r]->(b:Memory)
        WHERE a.id IN $from_chunk
        RETURN a.id AS from_id, b.id AS to_id, type(r) AS edge_type, properties(r) AS properties
        """

        try:
            async with self._session(access_mode=neo4j.READ_ACCESS) as session:
                for i in range(0, len(unique_ids), CHUNK_SIZE):
                    from_chunk = unique_ids[i : i + CHUNK_SIZE]
                    result = await session.run(query, from_chunk=from_chunk)
                    async for record in result:
                        # Filter to_id in Python to avoid large parameter transfer or O(n^2) queries
                        if record["to_id"] in ids_set:
                            all_edges.append(
                                Edge(
                                    from_id=record["from_id"],
                                    to_id=record["to_id"],
                                    edge_type=record["edge_type"],
                                    properties=dict(record["properties"]),
                                )
                            )
            return all_edges
        except Exception as exc:
            logger.warning("Neo4j list_edges_for_memories failed: %s", exc)
            return []

    async def list_all_edges(self) -> list[Edge]:
        """Return all edges in the graph."""
        import neo4j

        cypher = """
            MATCH (a:Memory)-[r]->(b:Memory)
            RETURN a.id AS from_id, b.id AS to_id, type(r) AS edge_type, properties(r) AS properties
        """
        edges: list[Edge] = []
        try:
            async with self._session(access_mode=neo4j.READ_ACCESS) as session:
                result = await session.run(cypher)
                async for record in result:
                    edges.append(
                        Edge(
                            from_id=record["from_id"],
                            to_id=record["to_id"],
                            edge_type=record["edge_type"],
                            properties=dict(record["properties"]),
                        )
                    )
        except Exception as exc:
            logger.warning("Neo4j list_all_edges failed (degraded): %s", exc)
        return edges

    async def count_edges(self) -> int:
        """Return the total number of edges in the graph."""
        import neo4j

        query = "MATCH ()-[r]->() RETURN count(r) AS cnt"
        try:
            async with self._session(access_mode=neo4j.READ_ACCESS) as session:
                result = await session.run(query)
                record = await result.single()
            return int(record["cnt"]) if record else 0
        except Exception as exc:
            logger.warning("Neo4j count_edges failed (degraded): %s", exc)
            return 0
