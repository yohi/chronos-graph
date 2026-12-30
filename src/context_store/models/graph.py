from __future__ import annotations

from typing import Final

from pydantic import BaseModel, Field

SUPERSEDES: Final = "SUPERSEDES"

# SPEC.md §3.3 で定義されたエッジ種別。公開 API の edge_types はこの集合に限る。
EDGE_TYPES: Final[frozenset[str]] = frozenset(
    {
        "SEMANTICALLY_RELATED",
        "TEMPORAL_NEXT",
        "TEMPORAL_PREV",
        "CAUSED_BY",
        "RESULTED_IN",
        "REFERENCES",
        "DEPENDS_ON",
        "CONTRADICTS",
        SUPERSEDES,
        "CHUNK_NEXT",
        "CHUNK_PREV",
    }
)


class Edge(BaseModel):
    from_id: str
    to_id: str
    edge_type: str
    properties: dict[str, object] = Field(default_factory=dict)


class GraphResult(BaseModel):
    nodes: list[dict[str, object]]
    edges: list[Edge]
    traversal_depth: int = Field(..., ge=0)
    partial: bool = Field(
        default=False, description="Whether the traversal was interrupted and result is partial"
    )
    timeout: bool = Field(default=False, description="Whether the traversal timed out")
    truncated: bool = Field(
        default=False, description="Whether a fanout, hop or node limit cut the traversal"
    )


class GraphQuery(BaseModel):
    """検証済みの memory_search_graph 探索条件。"""

    edge_types: list[str] = Field(default_factory=list, description="空リストは全種別")
    depth: int = Field(..., ge=1)
