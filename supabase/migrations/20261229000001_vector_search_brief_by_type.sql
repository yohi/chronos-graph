-- ============================================================
-- vector_search_brief_by_type: vector_search_brief restricted to one
-- memory type (memory_search(memory_type=...), SPEC.md 7.2).
--
-- A separate function is used on purpose: adding a defaulted parameter to
-- vector_search_brief would create an overload that PostgREST cannot
-- disambiguate, and replacing it would couple untyped search to this
-- migration.
--
-- The type filter is applied before ranking. An HNSW scan filters only
-- after picking its approximate neighbours, which can lose every row of a
-- rare type.
-- ============================================================
CREATE OR REPLACE FUNCTION vector_search_brief_by_type(
    query_embedding vector(768),
    match_count     integer,
    p_memory_type   text,
    p_project       text DEFAULT NULL
)
RETURNS TABLE (
    id                 uuid,
    content            text,
    memory_type        varchar,
    source_type        varchar,
    source_metadata    jsonb,
    semantic_relevance float,
    importance_score   float,
    access_count       integer,
    last_accessed_at   timestamptz,
    created_at         timestamptz,
    updated_at         timestamptz,
    archived_at        timestamptz,
    tags               text[],
    project            text,
    content_hash       text,
    score              float
)
LANGUAGE sql
STABLE
SECURITY INVOKER
SET search_path = public
AS $$
    WITH candidates AS MATERIALIZED (
        SELECT m.id AS candidate_id, m.embedding <=> query_embedding AS distance
        FROM memories m
        WHERE m.archived_at IS NULL
          AND m.embedding IS NOT NULL
          AND m.memory_type = p_memory_type
          AND (p_project IS NULL OR m.project = p_project)
    )
    SELECT
        m.id, m.content, m.memory_type, m.source_type, m.source_metadata,
        m.semantic_relevance, m.importance_score, m.access_count,
        m.last_accessed_at, m.created_at, m.updated_at, m.archived_at,
        m.tags, m.project, m.content_hash,
        (1 - c.distance)::float AS score
    FROM candidates c
    JOIN memories m ON m.id = c.candidate_id
    ORDER BY c.distance, m.id
    LIMIT COALESCE(GREATEST(match_count, 0), 0);
$$;

REVOKE EXECUTE ON FUNCTION vector_search_brief_by_type(vector, integer, text, text) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION vector_search_brief_by_type(vector, integer, text, text) FROM anon;
REVOKE EXECUTE ON FUNCTION vector_search_brief_by_type(vector, integer, text, text) FROM authenticated;
GRANT EXECUTE ON FUNCTION vector_search_brief_by_type(vector, integer, text, text) TO service_role;
