# ChronosGraph — Technical Specification

This is the normative specification. Human onboarding starts at [README.md](README.md);
agent behavior is defined in [AGENTS.md](AGENTS.md). Configuration reference:
[docs/configuration.md](docs/configuration.md). The dedicated remote contract is
[docs/remote-mcp.md](docs/remote-mcp.md).

English is the canonical specification language under the
[yohi documentation standard](https://github.com/yohi/.github/blob/926a5360f38a9daf9bcb59cfb60c5cf2a178428d/docs/documentation-architecture.md).
Japanese text is retained only where it is literal classifier input, a
legacy link anchor or a link to a historical record. There is no separate
localized normative SPEC.

## Naming and compatibility

| Item | Canonical name |
| --- | --- |
| Project | ChronosGraph (formerly Context Store MCP) |
| Python distribution | `context-store-mcp` |
| Python module | `context_store` |
| Local CLI | `context-store` / `python -m context_store` |
| Remote CLI | `context-store-remote` (introduced in v3.3.0) |
| PostgreSQL database/user | `context_store` |
| External service names | `postgres`, `neo4j`, `redis` |
| Environment variables | Existing names, e.g. `POSTGRES_DB`; see configuration reference |

The historical rename did not itself require config or database changes. It
does not waive version-specific migration requirements; see [Migration](docs/migration.md)
and [CHANGELOG.md](CHANGELOG.md).

<a id="1-製品概要"></a>

## 1. Product overview

<a id="11-目的"></a>

### 1.1 Purpose

Provide persistent, session-spanning long-term memory to AI agents (Claude Code,
Gemini CLI, Cursor, and others) through the Model Context Protocol (MCP).

<a id="12-ターゲット"></a>

### 1.2 Target users

- Individual developers operating self-hosted infrastructure.
- Multiple AI agents sharing authorized memory.

<a id="13-コア機能"></a>

### 1.3 Core capabilities

| Capability | Description |
| --- | --- |
| Multi-layer memory | Automatic classification into episodic (experience), semantic (knowledge), and procedural (workflow) memory |
| Hybrid retrieval | Vector, keyword, and optional graph results fused using RRF |
| Automatic cleanup | Temporal decay, deduplication, and automatic archiving |
| Input sources | Automatic conversation-log ingestion, manual registration, and URL documents (local stdio surface) |
| Embedding abstraction | Configurable OpenAI, local model, LiteLLM, and custom API providers in local mode |
| Policy extension points | Interfaces for future reinforcement learning; no learned policy is implied |
| Remote MCP | Explicitly enabled private, authenticated save/search pilot; see §7.1.1 |

---

<a id="2-アーキテクチャ"></a>

## 2. Architecture

<a id="21-アーキテクチャパターン"></a>

### 2.1 Architecture pattern

**Pipeline-oriented architecture.** The Orchestrator coordinates ingestion,
retrieval and lifecycle. The two entry points reuse the shared core, but do
not expose the same tool or authorization surface.

```text
Local client (stdio)
  -> context-store / FastMCP
       -> local tools and resources (including batch ingestion)

Authorized remote client (Streamable HTTP)
  -> context-store-remote / separate FastMCP + ASGI
       -> request guard, credential registry, strict dispatcher, work limiter
       -> memory_save / memory_search only

Both entry points
  -> ChronosServer / Orchestrator
       -> Ingestion Pipeline / BatchProcessor / TaskRegistry (local batch)
       -> Retrieval Pipeline
       -> Lifecycle Manager
       -> Embedding / Storage / Graph / Cache abstractions
```

The remote entry point owns its process lifecycle and uses the restricted
configuration in [docs/remote-mcp.md](docs/remote-mcp.md).

<a id="22-バックエンド構成"></a>

### 2.2 Backend configuration

The following describes local backend capabilities. Remote is restricted to
SQLite, in-memory cache and offline local embedding.

| Component | Role | Failure behavior | Schema management |
| --- | --- | --- | --- |
| SQLite + sqlite-vec | Default lightweight database for memories, metadata, vectors and internal graph | Database failure stops operations | Automatic SQL migrations |
| PostgreSQL 16 + pgvector | Database for memories, metadata, vectors and FTS | Database failure stops operations | Automatic SQL migrations |
| Supabase (PostgREST) | Cloud PostgreSQL backend over HTTPS | Classify communication failures as fail-soft or fail-fast after retries | SQL migrations managed by Supabase CLI |
| Neo4j / Aura | External graph for PostgreSQL and Supabase; memory relationships | Local retrieval may skip graph search; async worker retries | Schema-less / Cypher initialization |
| Redis | Optional cache for search results and vectors | Operate without cache when the configured runtime supports degradation | Key-based |

<a id="23-実装言語フレームワーク"></a>

### 2.3 Implementation technologies

| Category | Technology |
| --- | --- |
| Language | Python 3.12+ |
| MCP framework | FastMCP |
| SQLite driver | aiosqlite + sqlite-vec |
| PostgreSQL driver | asyncpg |
| Supabase driver | supabase-py / PostgREST |
| Neo4j driver | neo4j-python-driver (async) |
| Japanese full-text search | PostgreSQL: pg_bigm or pgroonga / SQLite: LIKE with sqlite-vec |
| Local embedding | sentence-transformers |
| Configuration | pydantic-settings |
| Tests | pytest + pytest-asyncio |
| Containers | Docker Compose |

---

<a id="3-データモデル"></a>

## 3. Data model

<a id="31-memory-エンティティpostgresql"></a>

### 3.1 Memory entity (PostgreSQL)

```python
class MemoryType(str, Enum):
    EPISODIC = "episodic"       # Event or conversation records
    SEMANTIC = "semantic"       # Facts, knowledge, definitions
    PROCEDURAL = "procedural"   # Procedures, workflows, skills

class SourceType(str, Enum):
    CONVERSATION = "conversation"
    MANUAL = "manual"
    URL = "url"
```

| Field | Type | Description |
| --- | --- | --- |
| `id` | UUID | Primary key |
| `content` | text | Memory content |
| `memory_type` | MemoryType | Automatically classified memory type |
| `source_type` | SourceType | Input source type |
| `source_metadata` | jsonb | Source-specific details such as agent name, URL or project path |
| `embedding` | vector | Embedding vector; dimension depends on provider |
| `importance_score` | float | Importance score (0.0–1.0) |
| `semantic_relevance` | float | Contextual relevance from the last search (0.0–1.0); initial neutral value 0.5 before the first search |
| `access_count` | int | Number of times returned by search |
| `last_accessed_at` | timestamp | Last access |
| `created_at` | timestamp | Creation time |
| `updated_at` | timestamp | Last update |
| `archived_at` | timestamp? | Archive time; NULL means active |
| `tags` | text[] | Tags, including project-related tags |
| `project` | text? | Project identity; transport-specific input contract below |

For local stdio, the MCP entry point normalizes project input. Only `.` resolves
to the current Git repository root directory name. Other input is not resolved
against the filesystem or Git root: use the string basename after trimming
whitespace and trailing slashes, and lowercase it. A simple name is lowercased
without filesystem resolution. Examples: `.` → current Git repository name,
`/home/user/repo` → `repo`, `/path/to/chronos-graph` → `chronos-graph`,
`  DotFiles-AI/ ` → `dotfiles-ai`, `sibyl` → `sibyl`.

Remote does not use local normalization or path inference. Its effective
project is the single identity bound to the credential; the dispatcher
rejects nonmatching supplied identities. The exact rule is defined in the
[remote contract](docs/remote-mcp.md).

<a id="32-インデックス"></a>

### 3.2 Indexes

| Index | Type | Target |
| --- | --- | --- |
| HNSW | Vector nearest-neighbor search | `embedding` |
| pg_bigm / pgroonga | Japanese full-text search | `content` |
| B-tree | Filtering | `memory_type`, `source_type`, `archived_at`, `project` |
| GIN | Array search | `tags` |

<a id="33-グラフモデルneo4j"></a>

### 3.3 Graph model (Neo4j)

Node:

```text
(:Memory {id: UUID, memory_type: string})
```

Relationships (four categories):

| Category | Edge type | Properties | Description |
| --- | --- | --- | --- |
| Semantic | `SEMANTICALLY_RELATED` | `score: float` | Conceptual relationship based on vector similarity |
| Temporal | `TEMPORAL_NEXT` | `time_delta_hours: int` | Chronological order within session/project |
| | `TEMPORAL_PREV` | `time_delta_hours: int` | |
| Causal | `CAUSED_BY` | `confidence: float` | Cause and effect (future RL extension) |
| | `RESULTED_IN` | `confidence: float` | |
| Structural | `REFERENCES` | — | Explicit reference (URL, file path) |
| | `DEPENDS_ON` | — | Dependency |
| | `CONTRADICTS` | `detected_at: timestamp` | Conflicting information (future concept-drift detection) |
| | `SUPERSEDES` | — | New information replaces old information |
| | `CHUNK_NEXT` | — | Consecutive chunks within one document (previous to next) |
| | `CHUNK_PREV` | — | Consecutive chunks within one document (next to previous) |

<a id="34-記憶の自動分類ルール"></a>

### 3.4 Automatic memory classification

Do not use an LLM (zero token-consumption principle). Current classification
uses only rule-based keyword and syntax-pattern scoring. Comparing embedding
prototypes is an unimplemented extension candidate.

| Type | Classification signals |
| --- | --- |
| Episodic | Past-tense verbs (e.g. Japanese "〜した", "〜を決めた"), conversation logs, timestamp references |
| Semantic | Definitions (e.g. "〜とは", "〜の仕様は"), documents/URLs, conceptual explanations |
| Procedural | Procedure expressions (e.g. "〜する方法", "手順：", "1. 2. 3."), command sequences, step structures |

The fallback MemoryType for ambiguous input matching none of these rules or
patterns is `EPISODIC`. Such inputs may be noise (e.g. unnecessary backchannel
utterances); apply a penalty to the default `importance_score` (for example a
0.5 multiplier) to prevent them from dominating search results.

**Memory-type contract:** The classes are exactly `episodic`, `semantic` and
`procedural`, with the same meaning on every backend.

- PostgreSQL and Supabase enforce the set with `NOT NULL` and `CHECK`
  constraints. SQLite has `NOT NULL` only.
- A SQLite row holding any other value (legacy or externally edited) is
  unclassified. Never infer or backfill its type. Vector, keyword and graph
  retrieval exclude such rows, with or without a type filter, so that one row
  cannot fail the whole search. The stored value is left unchanged.
- Memory type does not affect ranking, decay, consolidation or purging.
  Type-specific or learned policy is future work and not implied here.

---

## 4. Ingestion Pipeline

<a id="41-処理フロー"></a>

### 4.1 Processing flow

```text
Input → Source Adapter → Chunker → Classifier → Embedding → Deduplicator → Graph Linker → Persistence
```

**session_flush (batch save):**
Processes a complete conversation log in the background. The `Orchestrator`
submits jobs to the `IngestionPipeline` through `BatchProcessor`; `TaskRegistry`
manages background-task lifecycles.

- **Fire-and-forget:** Immediately return `{"status": "accepted", "estimated_chunks": n}`
  when a job is accepted. `estimated_chunks` is a preliminary estimate from
  the Chunker, not a guarantee of persistence.
- **Concurrency limit:** `batch_max_concurrent_jobs` limits simultaneous jobs.
  Reject new jobs with an error when the limit is reached.
- **Shutdown semantics:** At shutdown, `TaskRegistry` forcibly cancels unfinished
  background jobs (`cancel_all`) without waiting for completion. Jobs submitted
  immediately before shutdown may therefore not persist.

**Transaction-boundary design principle:**
EmbeddingProvider vectorization (external API calls or expensive local
inference) MUST finish before beginning a storage write transaction such as
`save_memory`. Although SQLite's `busy_timeout=5000` provides contention
handling, waiting for network I/O inside a transaction blocks other agents'
(processes') writes for extended periods and can cause `SQLITE_BUSY`.
Explicitly enforce this in implementation and tests, for example by mocking
the calls and failing a test if a transactional operation such as
`StorageAdapter.save_memory` runs before `EmbeddingProvider.embed_batch`
finishes.

### 4.1.1 Hybrid Ingestion Mode

Memory saving supports switching between agent-directed selective mode and
automatic full-log saving at each turn in all mode.

- **Selective mode (default):** The agent invokes `memory_save` autonomously
  under its configured memory policy.
- **All mode:** Client hooks (such as `scripts/agent_turn_hook.py` or OpenCode's
  `chronos-turn-end` plugin) call `tools/call memory_save` in the background
  to save logs at turn end. Pre-execution safety evaluation is a separate
  ChronosGate responsibility.

This is the existing local/compatible-gateway ingestion contract, not the
managed remote pilot's tool surface.

**Key architectural decisions:**

1. **Configuration SSOT and propagation:** Centralize the type, default and
   environment-variable name of `CHRONOS_INGESTION_MODE` in the independent
   `src/chronos_shared/ingestion_mode.py` to avoid cross-package references.
   When used with ChronosGate, the gateway must propagate this environment
   variable to the context_store subprocess.
2. **Hook truncation and fail-soft behavior:** Before sending, `agent_turn_hook.py`
   retains the end of the log (most recent information first), discarding
   incomplete UTF-8 sequences at the boundary. Apply strict two-stage deadlines
   for the SSE handshake and entire POST request. On communication failures,
   handle errors and exit 0 so the main agent process does not crash.
3. **Noise suppression (Classifier):** Apply the existing Classifier fallback
   penalty (`FALLBACK_PENALTY=0.5`) to low-quality input in all mode to prevent
   noisy search results.

**Topology:**

```text
AI Agent (Claude Code / Codex / Cursor / Antigravity / OpenCode)
  Turn execution -> Stop / session.idle etc. at turn end
      |
      | stdin: conversation log or hook payload (JSON)
      v
scripts/agent_turn_hook.py (thin, fail-soft HTTP client)
  1. extract_payload: extract log according to --client
  2. truncate_log: retain last 8MB, respecting UTF-8 boundaries
  3. POST /messages -> tools/call memory_save (timeout=2.0s)
  4. Handle errors and exit 0
      |
      | HTTP (Bearer + x-mcp-intent: memory.ingest)
      v
context_store (FastMCP server)
  - memory_save tool: asynchronous processing via BatchProcessor
  - Chunker -> Classifier -> Embedding -> Deduplicator -> Storage
  - Fire-and-forget: immediately return {"status":"accepted"}
```

The diagram records the existing all-mode design, not a durable-ingestion
acknowledgement guarantee.

**Layered fail-soft design:**

| Layer | Failure handling |
| --- | --- |
| Client hook | Ignore process-spawn failure (client responsibility) |
| `agent_turn_hook.py` | Catch all exceptions and exit 0 to protect main process |
| context_store ingestion | Classification fallback: EPISODIC + `FALLBACK_PENALTY=0.5` |
| Shutdown | Force-cancel running jobs with `cancel_all` (loss accepted) |

**Limitations:**

1. Without `MCP_GATEWAY_API_KEY`, the hook is a no-op (ERROR log on stderr only).
2. Ingestion during shutdown is not guaranteed; in-flight jobs may disappear
   without being saved.
3. Database size increases substantially compared with selective mode; manage
   it using `purge_retention_days`.
4. Codex runs new hooks only after its initial `/hooks` review.

### 4.2 Source Adapter

Implement an adapter for each input source:

```python
class SourceAdapter(Protocol):
    def extract(self, input_data: Any) -> list[RawContent]: ...
```

| Adapter | Input | Processing |
| --- | --- | --- |
| `ConversationAdapter` | Conversation transcript (text) | Add agent name, session ID and project path to metadata |
| `ManualAdapter` | Manually entered text | Add tags and importance hint |
| `URLAdapter` | URL string | Fetch HTML, convert to Markdown, add title, URL and retrieval timestamp |

### 4.3 Chunker

To minimize memory footprint and avoid unnecessary garbage collection, use
lazy streaming/pipeline processing with Python generators (`yield`) rather
than returning all extracted results in a huge list.

**Smart chunking (protect code blocks):**
When splitting Markdown, if a boundary falls inside a fenced code block,
delay splitting until its end or otherwise preserve the semantic block.
Avoid fragmenting code and degrading retrieval accuracy.

| Source | Splitting method | Chunk size |
| --- | --- | --- |
| Conversation | Q&A pairs (user message + agent response) | 1–3 turns |
| Manual input | Unchanged or section split | Up to 1000 tokens |
| URL documents | Markdown H1/H2 headings with overlap | 500–1000 tokens |

### 4.4 Deduplicator

| Condition | Action |
| --- | --- |
| Same project and cosine similarity ≥ 0.90 | **Append-only replacement:** transition old memory to Archived (logical deletion), INSERT new node, and link new to old with `SUPERSEDES` |
| Same project and 0.85 ≤ similarity < 0.90 | Mark consolidation candidate (background processing) |
| Otherwise | Insert new memory |

Search the top 5 existing memories using the new chunk's vector.

> **Rationale:** Appending rather than physically overwriting (UPDATE) preserves
> change history in the graph, creates the correct old/new `SUPERSEDES` edge,
> and allows archived nodes to be removed naturally by Lifecycle Manager's Purger.
>
> **Architectural trade-off (eventual consistency):** In a multiprocess
> environment, concurrent writes of similar content may bypass best-effort
> ingestion locking and create duplicates at similarity ≥ 0.90. The background
> Consolidator repairs escaped duplicates after the fact; see its lifecycle
> requirements. This is an eventual-consistency design.

### 4.5 Graph Linker

Infer relationships automatically when registering new memories in Neo4j.

| Edge | Inference condition | Initial implementation |
| --- | --- | --- |
| `SEMANTICALLY_RELATED` | Vector similarity ≥ 0.70 | Yes |
| `TEMPORAL_NEXT/PREV` | Chronological order within same session/project | Yes |
| `SUPERSEDES` | Append-only replacement by Deduplicator (new → old) | Yes |
| `REFERENCES` | URLs and file paths extracted from chunk | Yes |
| `CHUNK_NEXT/PREV` | Order of consecutive chunks from the same document (URL or long text) | Yes |
| `CAUSED_BY/RESULTED_IN` | Causal inference | No (RL extension point) |

**Search range, edge limits and bulk processing:**
Bound the search range and number of edges to preserve performance. Register
multiple inferred edges in a single bulk operation via
`GraphAdapter.create_edges_batch` to prevent N+1 queries.

- Search the top 10 existing memories using the new chunk's vector.
- Create at most 5 top-ranked `SEMANTICALLY_RELATED` edges.
- HNSW indexing targets O(log N) search.

---

## 5. Retrieval Pipeline

<a id="51-処理フロー"></a>

### 5.1 Processing flow

```text
Query → Query Analyzer → [Vector / Keyword / Graph] → Result Fusion → Post Processor → Results
```

### 5.2 Query Analyzer

Analyze query intent with rules and determine search-engine weights.

```python
class SearchStrategy:
    vector_weight: float      # 0.0 - 1.0
    keyword_weight: float     # 0.0 - 1.0
    graph_weight: float       # 0.0 - 1.0
    graph_depth: int          # Graph traversal depth
    time_decay_enabled: bool
```

Strategy selection patterns:

| Query characteristics | vector | keyword | graph | Notes |
| --- | --- | --- | --- | --- |
| Conceptual/semantic | 0.5 | 0.2 | 0.3 | Default |
| Proper nouns, code snippets, error messages | 0.2 | 0.6 | 0.2 | Emphasize exact match |
| Why, cause, background | 0.2 | 0.1 | 0.7 | Emphasize causal reasoning |
| Time expressions (last week, previously) | 0.4 | 0.2 | 0.4 | Combine with temporal filtering |

<a id="53-検索エンジン"></a>

### 5.3 Search engines

<a id="vector-searchpgvector"></a>

#### Vector Search (pgvector)

- HNSW approximate nearest-neighbor search using cosine similarity.
- Threshold: `similarity ≥ 0.70`.
- Only active memories (`archived_at IS NULL`).

<a id="keyword-searchpostgresql-fts"></a>

#### Keyword Search (PostgreSQL FTS)

- Japanese full-text search with pg_bigm or pgroonga.
- Effective for proper nouns, code snippets and error messages.

<a id="graph-traversalneo4j"></a>

#### Graph Traversal (Neo4j)

This is the graph leg of hybrid retrieval (`memory_search`):

- Seed nodes: the top 3 vector-search results.
- Edge-type filter: none; all edge types are followed.
- Depth: `SearchStrategy.graph_depth` (default 2).
- Project and memory-type filters apply to the nodes it returns.

`memory_search_graph` uses the separate bounded traversal specified in §7.2.

### 5.4 Result Fusion

Composite scoring based on **Reciprocal Rank Fusion (RRF)**:

```text
rrf_score_raw = Σ (weight × 1/(K + rank + 1))    # K = 60
rrf_score = normalize_rrf(rrf_score_raw, weights_sum)  # Normalize against theoretical maximum
time_decay = 0.5 ^ (days_since_access / 30)        # Half-life 30 days
final_score = 0.5 × rrf_score + 0.3 × time_decay + 0.2 × importance_score
```

**RRF normalization (mandatory):**

Raw RRF scores are very small (about 0.016 even at K=60, rank=1), unlike
time_decay (approximately 0.0–1.0) or importance_score (0.0–1.0).
Min-max normalization can inflate a single result or weakly relevant result
to 1.0. Instead use static scaling against the theoretical maximum expected
score (rank=1):

```python
def normalize_rrf(scores: list[float], weights_sum: float = 1.0, k: int = 60) -> list[float]:
    if not scores:
        return []
    # Theoretical maximum RRF score (rank=1 for every metric).
    # Formula: 1 / (K + rank + 1) -> 1 / (60 + 1 + 1) = 1 / 62
    # Maximum expected score = sum(weights) * (1.0 / (K + 2))
    max_possible_score = weights_sum * (1.0 / (k + 2))
    # Divide by the maximum expected score; clip above 1.0.
    return [min(1.0, s / max_possible_score) for s in scores]
```

| Parameter | Default | Description |
| --- | --- | --- |
| `K` | 60 | RRF constant |
| Half-life | 30 days | Temporal decay half-life |
| RRF weight | 0.5 | Normalized retrieval score weight in final score |
| Recency weight | 0.3 | Temporal decay weight |
| Importance weight | 0.2 | importance_score weight |

### 5.5 Post Processor

- Optional filtering by project tag.
- Limit context consumption with maximum token count.
  - **Fully offline support:** `tiktoken` normally fetches encoding dictionaries
    over the network, risking failure in air-gapped environments. Require the
    following prioritized fallback chain and exception handling:
    1. **`tiktoken.encoding_for_model(model)`:** If network-related exceptions
       (`TimeoutError`, `ConnectionError`, `OSError`, `urllib.error.URLError`,
       etc.) occur at initialization or encoding, catch explicitly and jump
       directly to step 3.
    2. **`TokenCounter` Protocol:** Try a provider-specific fallback if available.
    3. **Character approximation with language-aware optimization** (dynamic
       margin based on ASCII ratio, referred to as §5.5.1 in the original
       design): as a last resort, conservatively overestimate using, for
       example, `token_count_approx = ceil(len(text) / 3.0 * safety_margin)`.
       For Japanese and similar languages, example safety margins are 1.2 or 3.0.
    Log every fallback at INFO/WARNING, identifying the failed function
    (e.g. encoding_for_model or TokenCounter) so operators can monitor frequency.
    The remote-specific log sanitization contract takes precedence for remote output.
- Update `last_accessed_at` and `access_count`.

---

## 6. Lifecycle Manager

<a id="61-記憶の状態遷移"></a>

### 6.1 Memory state transitions

```text
New insertion ──▶ Active ◀── Reactivation by access
                    │
   Composite score ≤ threshold and inactive for a period
                    │
                    ▼
                Archived (excluded from search; data retained)
                    │
             N days after archive
                    │
                    ▼
                 Purged (physical deletion)
```

<a id="62-イベント駆動型クリーンアップ"></a>

### 6.2 Event-driven cleanup

Local stdio MCP is an ephemeral process started/stopped by its client. A
time-based scheduler such as APScheduler may have no running process at the
scheduled time. Use event-driven lazy cleanup instead.

**Triggers (start asynchronous cleanup when any is satisfied):**

| Trigger | Condition |
| --- | --- |
| First startup | At least 1 day since last cleanup (`last_cleanup_at` persisted in DB) |
| Save count | Cumulative `memory_save` calls exceed threshold (default 50) |
| Explicit execution | `memory_prune` call |

**Jobs:**

| Job | Processing |
| --- | --- |
| Decay Scorer | Recalculate all active composite scores; mark below-threshold candidates |
| Auto Archiver | Transition marked memories to Archived; set graph-node `archived` flag |
| Consolidator | Merge candidates marked by Deduplicator (similarity 0.85–0.89); self-heal duplicate memories that escaped deduplication races (similarity ≥ 0.90) using retrospective append-only replacement and SUPERSEDES edges |
| Purger | Physically delete memories N days after archiving, coordinating storage and graph; cascade all incident edges including SUPERSEDES dependencies (e.g. Neo4j DETACH DELETE), leaving no dangling edges |
| Stats Collector | Record database usage, memory count, average score, etc. |

**Asynchronous task error handling:**

- Create cleanup tasks with `asyncio.create_task()`; register error handlers
  via `Task.add_done_callback()` to avoid silent failure.
- Emit complete tracebacks to stderr/logger for exceptions in the local
  diagnostic contract; remote output must obey its stricter log boundary.
- Use `try...finally` so the `cleanup_running` lock state is released on
  success, failure or cancellation.

**Implementation notes:**

- Persist `last_cleanup_at` and `save_count` in the DB rather than memory
  because process lifetimes are short.
- Run cleanup asynchronously using `asyncio.create_task()` without blocking
  tool responses.
- APScheduler is unnecessary and must not be a dependency.

**Graceful shutdown:**

A local stdio server may be abruptly killed by the agent. To prevent
corruption from running cleanup tasks:

- Prefer FastMCP lifecycle/lifespan hooks for shutdown cleanup.
- If the application handles SIGINT/SIGTERM, do not unconditionally replace
  signal handlers owned by the transport/server.
- Wait at most 5 seconds for running cleanup tasks.
- On timeout cancel tasks, and converge adapter `dispose()` within 5 seconds.
- During disposal, roll back uncommitted transactions and restore consistent
  `cleanup_running` state.

**Idempotency requirements:**

Each cleanup job (Archiver, Purger, Consolidator, etc.) must be idempotent.

- After interruption, subsequent execution converges to the same result.
- Commit in small batches (e.g. 100 records), avoiding huge transactions.
- Explicitly include skip conditions for already processed records in queries.

**Cross-process exclusion (SQLite):**

Prevent simultaneous cleanup by multiple agents using the same SQLite DB
and resulting lock contention (SQLITE_BUSY, etc.) with OS-level file locking,
e.g. Python's filelock. Create a dedicated lock file (e.g. `cleanup.lock`) in
the DB file's directory. Attempt acquisition before cleanup. If another
process holds it, skip immediately to avoid unnecessary DB access. The
SQLite lock is `<database file>.lifecycle.lock`; backends without a database
file use `lifecycle.lock` in the directory of `SQLITE_DB_PATH`.

**Crash recovery with native OS locks (mandatory):**
A process killed while holding a native OS lock (flock, or the Windows
equivalent) must not starve later runs. The kernel releases the lock when the
process exits, so a leftover lock file is harmless.

**Recovery limits of the fallback lock:**
`filelock` switches to a marker file only where `flock` reports `ENOSYS`; other
locking errors are raised. Reclaiming a leftover marker also needs an atomic
name exchange, available on Linux and macOS when the filesystem accepts it.
Without it (the filesystem rejects the exchange, or the platform has no such
call), no leftover marker is reclaimed, whatever its owner or content: every
attempt times out until manual recovery.

Where the exchange works, a leftover marker is reclaimed automatically when its
owner ran under the same hostname and PID namespace and is provably gone (the
process exited, or its PID was reused). It is not reclaimed when the hostname or
PID namespace differs (including a restarted container), when a live PID cannot
be told apart from the owner, or when the marker is empty. `filelock` also
reclaims a non-empty, unparsable marker after it stays unchanged for 2 seconds.
These limits describe `filelock` 4.7.0, the locked version.

When a marker is not reclaimed, the lock is not acquired: cleanup is skipped
(debug log only) and schema migration fails after `SQLITE_ACQUIRE_TIMEOUT`.
Manual recovery requires stopping every process that shares the volume, on all
hosts and containers, confirming that none is running, and then deleting that
lock file only.

Never delete or break a lock file based on its age: the file time says nothing
about whether the holder is alive. `STALE_LOCK_TIMEOUT_SECONDS` applies only to
the persisted DB state described below, not to the lock file.

**Mixed versions are not supported:**
Releases up to 3.4.1 delete `<database file>.lock` once it is older than their
stale timeout, even while a newer process holds it, and lock cleanup through
`.lifecycle.lock` in the working directory. Never run them against the same
SQLite database as a newer release; follow the switch and rollback procedure in
[docs/migration.md](docs/migration.md). The database-side cleanup lock is an
additional safeguard and does not make mixed operation safe.

Wrap subsequent database operations in `try...finally` after OS lock
acquisition, releasing it on normal completion or exceptions. This assumes an
OS lock that is released by the OS after abnormal process termination (e.g.
fcntl/flock).

After acquiring the OS lock, record persistent state in the DB
`lifecycle_state` table (single row, ID=1) to support recovery from client
restart/process crash. The design assumes the OS lock guarantees the sole
cleanup writer; overwrite DB cleanup state unconditionally:

```sql
-- After OS-lock acquisition, unconditionally update DB state (OS lock guarantees exclusion).
UPDATE lifecycle_state
SET cleanup_running = 1, cleanup_started_at = datetime('now')
WHERE id = 1;
```

On completion or failure, first reset `cleanup_running = 0` and commit, then
release the OS lock on a guaranteed cleanup path (finally, etc.). Release the
OS lock even if the database update fails (e.g. I/O error).

**Cross-process exclusion (PostgreSQL):**

In addition to the logical `lifecycle_state.cleanup_running` flag, only run
cleanup after obtaining a session-level advisory lock.

```sql
SELECT pg_try_advisory_lock(hashtext('cleanup_lock'));
-- If false, skip because another process is running cleanup.
```

Call `pg_advisory_unlock(...)` on completion and retain the stale-lock timeout
concept as for SQLite.

**Consolidator self-healing implementation and operations requirements:**

- **Detection strategy:**
  - Problem: scanning every vector for each candidate is computationally
    expensive and inefficient.
  - Solution: use a sliding window (e.g. last N hours or active nodes created/
    updated since last cleanup).
  - Two-stage filtering:
    1. Efficient batch candidate queries using DB HNSW functionality
       (PostgreSQL `ORDER BY embedding <=> $1 LIMIT $2` or sqlite-vec `MATCH`).
    2. Exact application-side threshold filtering (≥ 0.90).
- **Performance and scope:** For large datasets (10,000–100,000+ records),
  cap processing per Consolidator execution (e.g. batch size 100–500), deferring
  excess to the next cleanup cycle (backoff/throttling).
- **Priority:** Process self-healing for escaped duplicates (similarity ≥ 0.90)
  before ordinary merges (0.85–0.89).
- **Monitoring logs and metrics:**
  - Log self-healing at INFO or WARNING with structured information equivalent
    to `Self-healing: archived duplicate memory {id} due to similarity {score} (superseded by {new_id})`,
    subject to the remote log boundary.
  - Record `self_healing_duplicate_count`; aggregate and persist it via Stats Collector.

<a id="63-decay-scorer-仕様"></a>

### 6.3 Decay Scorer specification

```python
composite_score = (
    0.5 × semantic_relevance +   # Score at last search
    0.3 × recency +               # 0.5 ^ (elapsed days / HALF_LIFE_DAYS)
    0.2 × importance_score         # Importance
)
```

Memories with `composite_score ≤ ARCHIVE_THRESHOLD` are archive candidates.

<a id="64-設定パラメータ"></a>

### 6.4 Configuration parameters

| Parameter | Default | Description |
| --- | --- | --- |
| `DECAY_HALF_LIFE_DAYS` | 30 | Temporal decay half-life (days) |
| `ARCHIVE_THRESHOLD` | 0.05 | Composite score at or below which memory is a candidate |
| `CONSOLIDATION_THRESHOLD` | 0.85 | Cosine similarity threshold for consolidation |
| `PURGE_RETENTION_DAYS` | 90 | Retention days after archiving |

<a id="65-将来の拡張ポイント"></a>

### 6.5 Future extension points

Not included in the initial implementation, but architectural candidates:

- **Concept drift detection:** Automatically detect `CONTRADICTS` relationships.
- **Conflict resolution:** Prefer new information or consult the user.
- **Dynamic importance reassessment:** Promote/demote based on access patterns.

---

<a id="7-mcp-インターフェース"></a>

## 7. MCP interface

<a id="71-サーバー初期化"></a>

### 7.1 Server initialization

Local stdio uses FastMCP and lazy-loads heavy modules. Startup performs the
handshake; the first tool call initializes Orchestrator, storage and embedding.
An `asyncio.Lock` serializes initialization across concurrent calls.

<a id="711-トランスポート"></a>

### 7.1.1 Transport

The default `context-store` entry point uses stdio. Remote MCP (Issue #386,
introduced in v3.3.0) is a separate opt-in `context-store-remote` entry point.
It is disabled by default and fails closed on invalid startup configuration.

The dedicated [remote contract](docs/remote-mcp.md) owns its protocol, authorization,
error, lifecycle and deployment rules. In summary: stateless JSON Streamable HTTP,
static scoped bearer credentials, credential-bound project, two tools
(`memory_save`, `memory_search`), rejected unsupported arguments, dedicated
SQLite/in-memory/offline-model configuration. OAuth, stateful sessions and
MCP revision 2026-07-28 are outside pilot scope.

Sections 7.2–7.4 describe **local stdio** unless explicitly stated otherwise.
Remote tool schemas and failure semantics are in the dedicated contract.

<a id="72-ツール一覧"></a>

### 7.2 Local stdio tools

Local stdio exposes eight tools (including `session_flush` in §4) and two
resources (§7.3).

#### `memory_save` — Save memory

| Argument | Type | Required | Default | Description |
| --- | --- | --- | --- | --- |
| `content` | str | Yes | — | Content to remember |
| `source` | str | No | `"conversation"` | `"conversation"` / `"manual"` / `"url"` |
| `project` | str? | No | None | Project tag |
| `tags` | list[str] | No | [] | Additional tags; maximum 50 characters per element, pattern `^[a-zA-Z0-9_-]+$` |
| `importance` | float? | No | None | Importance hint (None means automatic) |

Memory type (episodic, semantic, procedural) is classified automatically.
Existing duplicates are processed by the deduplication contract in §4.4.

**Compatibility:** The default `source` changed to `"conversation"` from its
earlier value. Existing clients relying on a particular behavior should
specify it explicitly, e.g. `source: "manual"`.

#### `memory_save_url` — Ingest a URL

| Argument | Type | Required | Default | Description |
| --- | --- | --- | --- | --- |
| `url` | str | Yes | — | URL to ingest |
| `project` | str? | No | None | Project tag |
| `tags` | list[str] | No | [] | Additional tags; maximum 50 characters per element, pattern `^[a-zA-Z0-9_-]+$` |

Fetch URL content, convert to Markdown, split into chunks, and save memories.

**Security constraints (SSRF protection):** URL ingestion sends HTTP requests
to arbitrary URLs, so enforce the following controls. Configurable defaults
are owned by [Configuration Reference](docs/configuration.md#13-url-fetch-ssrf-protection).

| Constraint | Default |
| --- | --- |
| Allowed schemes | `http`, `https` only |
| Private IPs | Denied by default; explicit `ALLOW_PRIVATE_URLS=true` can override |
| Redirects | At most 3 |
| Response size | At most 10 MB; abort streaming immediately when exceeded |
| Timeout | 30 seconds |
| Content-Type | `text/*`, `application/json` |

Private-address checks include `127.0.0.0/8`, `10.0.0.0/8`, `172.16.0.0/12`,
`192.168.0.0/16`, `::1`, `fc00::/7`, and `169.254.0.0/16` (link-local /
cloud metadata). This protects a locally running MCP server from malicious
access to local services and cloud metadata endpoints.

**DNS rebinding protection:**

1. Resolve the URL hostname and obtain its IP addresses.
2. Validate resolved addresses against the private-address policy.
3. Connect to a validated IP while preserving the original hostname as TLS SNI
   and requiring full certificate validation including hostname matching.
   Refuse mismatches or failed validation.
4. Send the HTTP request using the validated IP and TLS configuration, with the
   original hostname as the Host header.
5. Validate the response Content-Type against the configured allow-list as
   soon as headers arrive, before streaming the body; abort on mismatch.
6. Stream with `httpx` and track the cumulative size for every chunk. Abort
   immediately once the configured limit (default 10 MB) is exceeded to avoid
   process memory exhaustion and excessive network use.
7. Repeat steps 1–6 for every redirect destination.

Use a custom transport to enforce DNS resolution, IP validation and hostname
verification. Do not rewrite the URL to an IP address: that can change TLS SNI
and HTTP Host and break certificate verification. Wrap
`httpcore.AsyncNetworkBackend` so `connect_tcp` routes to the validated IP
while the later `AsyncNetworkStream.start_tls(server_hostname=...)` retains
the original hostname and strict certificate verification.

**Concurrency:** Concurrent URL requests have an HTTP timeout (default 30
seconds) and could exhaust asynchronous workers and block lightweight calls
such as search. Apply an `asyncio.Semaphore` with `URL_FETCH_CONCURRENCY`
(default 3). Its scope is a server instance/process, not all processes on a
host; independent Claude and Cursor processes can exceed the aggregate limit.
Log that scope at DEBUG or INFO during initialization or first URL call and
document it in the developer-facing docstring.

#### `memory_search` — Hybrid retrieval

| Argument | Type | Required | Default | Description |
| --- | --- | --- | --- | --- |
| `query` | str | Yes | — | Search query |
| `project` | str? | No | None | Project filter |
| `memory_type` | str? | No | None | Return only this type: `episodic`, `semantic` or `procedural` |
| `top_k` | int | No | 10 | Result count |
| `max_tokens` | int? | No | None | Maximum result tokens |

Weight vector, keyword and graph search based on query intent; fuse with RRF
and temporal decay.

**Memory-type filter:**

- Omitted or None searches all types. Any other value, including an empty
  string or different letter case, is an error raised before searching.
- Vector and keyword search apply the filter in storage before cutting to
  `top_k`, so better-scoring memories of another type never hide a match.
  Graph candidates are filtered before fusion. A traversal may pass through
  nodes of another type but never returns them.
- No match returns an empty result. There is no fallback to another type.
- PostgreSQL and Supabase rank typed vector searches exactly instead of using
  the approximate HNSW index, which can miss rare types.
- Supabase needs the `vector_search_brief_by_type` migration. Without it a
  typed search fails with `StorageError(code="UNSUPPORTED_FILTER")`; untyped
  search is unaffected.
- The remote interface does not expose this argument.

**Response provenance:** Each result carries `memory_type` and `sources`, the
list of engines (`vector`, `keyword`, `graph`) that proposed it, kept after
deduplication. `degraded_sources` lists engines that failed or timed out, so
an empty result with an empty `degraded_sources` is a genuine zero-hit search.

#### `memory_search_graph` — Graph traversal search

| Argument | Type | Required | Default | Description |
| --- | --- | --- | --- | --- |
| `query` | str | Yes | — | Query to locate seed memories |
| `edge_types` | list[str]? | No | None | Edge types to follow; None or `[]` means all |
| `depth` | int | No | 2 | Maximum logical depth, 1 to `graph_max_logical_depth` |
| `project` | str? | No | None | Traversal scope; required at runtime, blank values are rejected |

Follow memory relationships from the memories closest to the query.
`GRAPH_ENABLED=true` is required; otherwise the call is an error. It never
falls back to hybrid search.

- **Seeds:** the top 3 vector-search results within `project`. No LLM is used.
  A failed seed search is an error, not an empty result.
- **Edge types:** the names in §3.3, case-sensitive. Any other name is an
  error. The filter applies to every hop.
- **Direction:** edges are followed from source to target on every backend.
- **Depth:** logical depth; `SUPERSEDES` edges do not consume it (§8). A
  non-integer, a value below 1 or a value above `graph_max_logical_depth` is
  an error. Each node is reported at its smallest reachable depth.
- **Limits:** `graph_fanout_limit` edges per node (chosen in stable ID order),
  `graph_max_physical_hops` hops, 1000 visited nodes, and
  `graph_traversal_timeout_seconds` for the whole traversal. At most 10
  results are returned; `total_count` counts seeds and all reached memories.
- **Project isolation:** every node is checked against the stored memory's
  `project` before it is visited. Memories of another project, or of none, are
  neither returned nor traversed through, and their edges are not reported.
- **Archived memories:** can be reached, typically through `SUPERSEDES`.
- **Cancellation** propagates to the caller.

Results use the `memory_search` fields plus `role` (`seed` or `expanded`) and
`graph_depth`. An expanded memory has `sources: ["graph"]`. A seed has
`"vector"`, and also `"graph"` when it was reached from another seed. The
`graph` object reports `edge_types`, `depth`, `reached_depth`, `seed_ids`, the
followed `edges`, and `status`:

| `graph.status` | Meaning | `degraded_sources` |
| --- | --- | --- |
| `completed` | Traversal finished; no expanded result means no neighbor | `[]` |
| `no_seeds` | No memory in the project to start from | `[]` |
| `truncated` | A fanout, hop or node limit cut the traversal | `[]` |
| `timeout` | Results found before the time limit | `["graph"]` |
| `unavailable` | Graph backend failed; seeds only | `["graph"]` |
| `unsupported` | Graph backend lacks bounded traversal; seeds only | `["graph"]` |

#### `memory_delete` — Delete memory

| Argument | Type | Required | Description |
| --- | --- | --- | --- |
| `memory_id` | str | Yes | Memory ID to delete |

Delete from the active StorageAdapter; when graph is enabled, remove the
corresponding node on a best-effort basis.

#### `memory_prune` — Cleanup

| Argument | Type | Required | Default | Description |
| --- | --- | --- | --- | --- |
| `older_than_days` | int | No | 90 | Select memories not accessed for at least this many days |
| `dry_run` | bool | No | True | Return candidate count without deletion |

Explicit pruning currently executes only on SQLite; PostgreSQL and Supabase
skip it as described in §6.

#### `memory_stats` — Statistics

| Argument | Type | Required | Default | Description |
| --- | --- | --- | --- | --- |
| `project` | str? | No | None | Project filter; None means global |

Return memory count, type breakdown, database usage, average scores and other
statistics.

### 7.3 MCP Resources

| URI | Description |
| --- | --- |
| `memory://stats` | System-wide statistics |
| `memory://projects` | Registered project list |

<a id="74-エラーハンドリング"></a>

### 7.4 Error handling

Unified storage error representation:

```python
class StorageError:
    code: str           # "NOT_FOUND" | "STORAGE_ERROR" | "EMBEDDING_ERROR" etc.
    message: str        # Human-readable message
    recoverable: bool   # Whether retry is possible
```

Graceful degradation in local mode:

| Failure | Behavior |
| --- | --- |
| Neo4j | `memory_search`: continue with vector and keyword retrieval and list `graph` in `degraded_sources`. `memory_search_graph`: return seeds only with `graph.status` `unavailable` |
| Redis | Query database directly without cache |
| PostgreSQL | All tools report errors (primary database) |
| SQLite | During WAL TRUNCATE or other lock contention (e.g. SQLITE_BUSY), return `StorageError(code="STORAGE_BUSY", recoverable=True)` to prompt client retry |
| Supabase | Communication/connection errors, STORAGE_TIMEOUT, HTTP 500/502/503 and 429 are recoverable with exponential backoff; HTTP 413, 23505 unique violation, and 401/403 authentication/authorization failures are nonrecoverable and fail fast |

Remote uses its separate strict retrieval and fixed error contracts;
[remote-mcp.md](docs/remote-mcp.md) is authoritative.

---

## 8. Storage Layer

### 8.1 Storage Adapter Protocol

```python
class StorageAdapter(Protocol):
    async def save_memory(self, memory: Memory) -> str: ...
    async def get_memory(self, memory_id: str) -> Memory | None: ...
    async def delete_memory(self, memory_id: str) -> bool: ...
    async def update_memory(self, memory_id: str, updates: dict) -> bool: ...
    async def vector_search(self, embedding: list[float], top_k: int, project: str | None = None, memory_type: str | None = None) -> list[ScoredMemory]: ...
    async def keyword_search(self, query: str, top_k: int, project: str | None = None, memory_type: str | None = None) -> list[ScoredMemory]: ...
    async def list_by_filter(self, filters: MemoryFilters) -> list[Memory]: ...
    async def get_vector_dimension(self) -> int | None: ...
    async def dispose(self) -> None: ...
```

### 8.2 Graph Adapter Protocol

```python
class EdgeParams(TypedDict):
    from_id: str
    to_id: str
    edge_type: str
    props: dict

class GraphAdapter(Protocol):
    async def create_node(self, memory_id: str, metadata: dict) -> None: ...
    async def create_edge(self, from_id: str, to_id: str, edge_type: str, props: dict) -> None: ...
    async def create_edges_batch(self, edges: list[EdgeParams]) -> None: ...
    async def traverse(self, seed_ids: list[str], edge_types: list[str], depth: int) -> GraphResult: ...
    async def delete_node(self, memory_id: str) -> None: ...
    async def dispose(self) -> None: ...

class GraphExpansionAdapter(Protocol):  # one hop of memory_search_graph; SQLite and Neo4j
    async def expand_edges(self, node_ids: list[str], edge_types: list[str], *, limit_per_node: int, timeout_seconds: float) -> list[Edge]: ...
```

### 8.3 Cache Adapter Protocol

```python
class CacheAdapter(Protocol):
    async def get(self, key: str) -> Any | None: ...
    async def set(self, key: str, value: Any, ttl: int) -> None: ...
    async def invalidate(self, key: str) -> None: ...
    async def invalidate_prefix(self, prefix: str) -> None: ...
    async def clear(self) -> None: ...
    async def dispose(self) -> None: ...
```

<a id="キャッシュ無効化ルール"></a>

#### Cache invalidation rules

Cache-key naming:

- Search result: `search:{project}:{query_hash}`
- Individual memory: `memory:{memory_id}`
- Statistics: `stats:{project}`

Invalidation on mutation:

| Operation | Invalidate |
| --- | --- |
| `save_memory` | `search:{project}:*` (prefix invalidation), `stats:{project}` |
| `update_memory` | `memory:{id}`, `search:{project}:*`, `stats:{project}` |
| `delete_memory` | `memory:{id}`, `search:{project}:*`, `stats:{project}` |
| `memory_prune` | All cache entries |

**Cross-process cache coherence (SQLite + InMemoryCacheAdapter):**
When multiple agents/processes share a SQLite DB, process-local caches cannot
otherwise observe updates by other processes and may serve stale data. Use
`SQLiteCacheCoherenceChecker` (or equivalent) in StorageFactory to poll
`system_metadata.updated_at` for `key = 'last_cache_update'`. Poll at a
configurable interval (e.g. `CACHE_COHERENCE_POLL_INTERVAL_SECONDS` = 5 seconds),
not at every get, to avoid performance degradation. If the DB timestamp is
newer than the in-memory timestamp, clear the in-memory cache via
`CacheAdapter.clear()`.

Redis `invalidate_prefix(prefix)` uses SCAN and batched DELETE, never KEYS:

```python
cursor = 0
while True:
    cursor, keys = await redis.scan(cursor, match=f"{prefix}*", count=100)
    if keys:
        await redis.delete(*keys)
    if cursor == 0:
        break
```

The InMemory implementation safely removes prefix-matching keys with equivalent
semantics. To avoid blocking the event loop or holding an asyncio.Lock for
too long with very large key counts, require one of these approaches:

(a) Release/reacquire the lock: acquire, fetch/delete at most N keys, release,
    yield to other tasks with `await asyncio.sleep(0.001)`, and repeat.
(b) Snapshot-based deletion: briefly hold the lock to snapshot target keys,
    release it, then safely delete each target.

Yielding with `await asyncio.sleep(0)` while holding asyncio.Lock alone is
insufficient because waiters on that lock can starve; combine it with one of
the lock-management approaches above.

<a id="84-初期実装"></a>

### 8.4 Initial implementations

**Full mode (PostgreSQL + Neo4j + Redis):**

- `PostgresStorageAdapter` — based on asyncpg.
- `Neo4jGraphAdapter` — based on neo4j-python-driver (async).
- `RedisCacheAdapter` — based on redis-py (async).

**Lightweight mode (SQLite, zero configuration):**

- `SQLiteStorageAdapter` — sqlite-vec vector search and FTS5 full-text search
  in one file, as specified in the original design.
- `SQLiteGraphAdapter` — memory_edges join table in the same DB and recursive
  CTE graph traversal.
- `InMemoryCacheAdapter` — TTL cache using Python dict and asyncio.Lock.

Lightweight mode needs only package installation, without Docker or external
services. Select it with `STORAGE_BACKEND` (default sqlite). Use the supported
uv-based installation and development paths in README and AGENTS.

<a id="sqlite-初期化-pragma"></a>

#### SQLite initialization PRAGMAs

SQLiteStorageAdapter and SQLiteGraphAdapter must execute these PRAGMAs
immediately after connecting:

```sql
PRAGMA journal_mode=WAL;          -- Allow concurrent reads and writes
PRAGMA busy_timeout=5000;          -- Retry lock contention for up to 5 seconds
PRAGMA foreign_keys=ON;            -- Enforce memory_edges referential integrity
PRAGMA synchronous=NORMAL;         -- Sufficient durability in WAL mode
```

> **Rationale:** Multiple agents (e.g. Claude Code and Gemini CLI) may connect
> to the same SQLite file. Default rollback-journal mode frequently causes
> SQLITE_BUSY, so WAL is effectively mandatory.
>
> **WAL auxiliary files:** WAL creates memories.db-wal and memories.db-shm.
> Explain their presence and required write access to the same directory in
> initialization logs and user documentation.
>
> **Filesystem constraint:** SQLite WAL supports same-machine access, not
> network filesystems such as NFS or CIFS.
>
> **Maintenance:** Run PRAGMA wal_checkpoint(PASSIVE) periodically in
> event-driven jobs such as Lifecycle Manager to handle WAL growth. PASSIVE
> attempts nonblocking checkpointing, but does not guarantee immediate
> truncation.
>
> **Automatic WAL-growth fail-safe:** If PASSIVE repeatedly fails and WAL
> physical size exceeds the threshold, log WARNING or ERROR and automatically
> attempt PRAGMA wal_checkpoint(TRUNCATE), accepting lock-contention risk, or
> defer to the next safe startup. Add decision logic to the job status holder;
> inject these settings through environment variables or Settings and allow
> test overrides:
>
> - `WAL_TRUNCATE_SIZE_BYTES` (104857600 bytes / 100 MB): WAL size threshold.
> - `WAL_PASSIVE_FAIL_CONSECUTIVE_THRESHOLD` (3): consecutive PASSIVE failures.
> - `WAL_PASSIVE_FAIL_WINDOW_SECONDS` (600 seconds / 10 minutes): sliding
>   failure-count window.
> - `WAL_PASSIVE_FAIL_WINDOW_COUNT_THRESHOLD` (5): failure count in that window.
>
> **Security:** Set database-file permissions to 0600 (owner read/write only)
> on creation (e.g. ~/.context-store/memories.db), because it holds memory
> data including conversation logs.

<a id="sqlitegraphadapter-のスキーマ"></a>

#### SQLiteGraphAdapter schema

```sql
-- Actual schema: src/context_store/storage/migrations/sqlite/*.sql
CREATE TABLE IF NOT EXISTS memory_edges (
    from_id TEXT NOT NULL,
    to_id TEXT NOT NULL,
    edge_type TEXT NOT NULL,
    properties TEXT DEFAULT '{}',  -- JSON
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (from_id, to_id, edge_type)
);
CREATE INDEX IF NOT EXISTS idx_edges_from ON memory_edges(from_id);
CREATE INDEX IF NOT EXISTS idx_edges_to ON memory_edges(to_id);
```

Implement traversal using a recursive CTE (no external graph DB):

```sql
WITH RECURSIVE graph AS (
    SELECT to_id, edge_type, 1 AS depth
    FROM memory_edges WHERE from_id = ?
    UNION ALL
    SELECT e.to_id, e.edge_type, g.depth + 1
    FROM graph g JOIN memory_edges e ON g.to_id = e.from_id
    WHERE g.depth < ?  -- Default: 2, hard limit: 5
)
SELECT DISTINCT to_id, edge_type, depth FROM graph;
```

The configuration loader (config.py, etc.) maps GRAPH_MAX_LOGICAL_DEPTH to
graph_max_logical_depth and GRAPH_MAX_PHYSICAL_HOPS to graph_max_physical_hops.

| Parameter | Default | Role |
| --- | --- | --- |
| `max_depth` | 2 | Default client-requested traversal depth |
| `graph_max_logical_depth` | 5 | Maximum client-visible logical depth; `memory_search_graph` rejects larger values, other callers are clamped |
| `graph_max_physical_hops` | 50 | Internal maximum physical hops to prevent infinite loops during transparent SUPERSEDES resolution |

> **Resolving SUPERSEDES chains:** Edges formed by append-only replacement
> represent logical identity of old and new information. Do not count
> SUPERSEDES traversal toward logical depth. Resolve transparently to the latest
> node in recursive CTE/traversal logic so frequently updated nodes do not
> exhaust the logical hard limit.
>
> Prevent cycles using visited_supersedes_ids (stop on revisit), or a physical
> hop sublimit such as 50 (graph_max_physical_hops). Do not silently fail at
> the limit; issue a warning via Python logging, for example:
> `logging.warning(f"Physical hops limit ({Settings.graph_max_physical_hops}) reached while resolving SUPERSEDES chain for node {node_id}. Returning last reachable node (may not be the latest active version).")`.
> Include these three Phase 5 / Phase 9 test cases:
>
> 1. Long SUPERSEDES chain: create 10 replacements of the same memory; verify
>    depth=2 traversal always reaches the latest Active node.
> 2. Mixed traversal: mix SUPERSEDES and other edges such as
>    SEMANTICALLY_RELATED; count logical depth only on other edges.
> 3. Hard-limit validation: logical depth excluding SUPERSEDES never exceeds
>    graph_max_logical_depth; graph_max_physical_hops prevents infinite loops
>    and a warning is emitted.

> **Circuit breaker (CPU exhaustion):** Dense recursive CTE traversal can
> explode in complexity despite physical hop limits. Require explicit query
> timeout in SQLiteGraphAdapter via GRAPH_TRAVERSAL_TIMEOUT_SECONDS
> (e.g. 1–2 seconds), configurable through environment or configuration.
>
> With aiosqlite, asyncio.wait_for cancels only the Python coroutine, while the
> SQLite background thread may continue consuming CPU. Require
> sqlite3.Connection.interrupt() (elapsed-time progress handler or delayed
> call from another task) to terminate SQLite execution.
>
> **Safe SQLite interrupt context manager:** Calling interrupt() from an
> asynchronous task after query completion can leave an interrupt flag on an
> idle connection and crash an unrelated pooled query with
> OperationalError: interrupted. Use a shared asynchronous context manager
> such as SafeSqliteInterruptCtx, enabling interruption only during actual
> query execution, never after completion or return to pool.
>
> **Atomicity:** No await between the timer's flag check and interrupt()
> invocation; yielding could allow __aexit__ to set the flag False. Example
> patterns:
>
> 1. Single synchronous step: check flag and interrupt without await.
> 2. asyncio.Lock: hold lock across check and invocation.
> 3. Task.cancel(): manage timer as asyncio.Task; cancel proactively at
>    context exit.
>
> On timeout, require graceful degradation via a circuit breaker: return
> the reached partial graph or a safe empty result rather than aborting with
> an exception; emit a warning. Neo4jGraphAdapter must also use
> GRAPH_TRAVERSAL_TIMEOUT_SECONDS for transaction timeout (e.g.
> tx.run(..., timeout=GRAPH_TRAVERSAL_TIMEOUT_SECONDS)) and equivalent
> degradation. Remote strict failure semantics and log rules are defined in
> the dedicated remote contract.

**SQLite backpressure:**
For concurrent FastMCP requests using aiosqlite, prevent thread exhaustion
and accumulation of in-memory tasks:

1. **Connection limit:** Initialize SQLiteStorageAdapter with
   asyncio.Semaphore(sqlite_max_concurrent_connections). Acquire/release
   self._semaphore for concurrent DB operations using asyncio.wait_for and
   try/finally.
2. **Bounded queue:** Limit waiting requests with a bounded queue/worker
   (e.g. request_queue with maxsize=sqlite_max_queued_requests) or explicit
   counters (e.g. SQLiteStorageAdapter._waiting_count and _waiting_lock).
   Do not rely on internal asyncio.Semaphore state. Exceeding the limit
   immediately raises StorageError(code="STORAGE_BUSY", recoverable=True).
3. **Acquire timeout and guaranteed release:**
   - Wrap all operations with
     `asyncio.wait_for(self._semaphore.acquire(), timeout=Settings.sqlite_acquire_timeout)`.
   - Require try/finally or an async with context manager to release the semaphore.
   - Convert acquisition TimeoutError and lock-related aiosqlite.OperationalError
     during DB operations (messages containing "database is locked", "locked",
     "busy", or codes SQLITE_BUSY (5), SQLITE_LOCKED (6), SQLITE_BUSY_SNAPSHOT
     (517)) to StorageError(code="STORAGE_BUSY", recoverable=True) to prompt
     client retry. Reraise unrelated errors.

This bounds waiting coroutines and preserves responsiveness. Use standard
public APIs and explicit queue/counter state as described above.

**Performance verification requirements:**

- Prepare a fixture with 10,000 realistic memory_edges.
- Measure latency and memory usage of recursive CTE traversal at depth=2 and depth=5.
- Vary from_id to obtain tail percentiles.
- Preserve results as benchmark artifacts for regression checks.

<a id="85-マイグレーションシステム"></a>

### 8.5 Migration system

A lightweight SQL-file migration system automatically applies schema changes.

- **MigrationRunner:** Async execution core for both SQLite and PostgreSQL.
- **Location:** `src/context_store/storage/migrations/{sqlite,postgres}/*.sql`.
- **Versioning:** Record applied versions (SQL filenames) in schema_migrations.
- **Baseline detection:** Detect databases predating migrations; skip the initial
  migration and record existing state as applied.
- **Atomicity:** Perform schema changes and version recording in the same
  SQLite/PostgreSQL transaction to prevent inconsistency.
- **Supabase exception:** STORAGE_BACKEND=supabase does not use the internal
  runner; deploy/manage SQL files in supabase/migrations/ with Supabase CLI.

<a id="86-ストレージ選択ロジック"></a>

### 8.6 Storage selection

Factory functions return adapter instances according to STORAGE_BACKEND,
CACHE_BACKEND and GRAPH_SYNC_MODE in config.py.

| Setting | StorageAdapter | GraphAdapter | CacheAdapter |
| --- | --- | --- | --- |
| sqlite (default) | SQLiteStorageAdapter | SQLiteGraphAdapter if GRAPH_ENABLED=true | InMemoryCacheAdapter or RedisCacheAdapter according to CACHE_BACKEND |
| postgres | PostgresStorageAdapter | Neo4jGraphAdapter if GRAPH_ENABLED=true* | InMemoryCacheAdapter or RedisCacheAdapter according to CACHE_BACKEND |
| supabase | SupabaseStorageAdapter | Neo4jGraphAdapter only if graph_sync_mode=async_outbox and GRAPH_ENABLED=true*; otherwise graph configuration unsupported/validation error | InMemoryCacheAdapter or RedisCacheAdapter according to CACHE_BACKEND |

\* GRAPH_ENABLED=false selects no GraphAdapter. Use Redis only when
CACHE_BACKEND=redis; no implicit fallback on connection failure.
Supabase supports graph only with async_outbox (asynchronous Neo4j Aura sync);
sync is unsupported because Neo4j Bolt cannot be encapsulated through HTTPS
in this configuration. SQLite also selects no GraphAdapter unless GRAPH_ENABLED=true.

---

<a id="87-supabase-storage-adapter-設計"></a>

### 8.7 Supabase Storage Adapter design

STORAGE_BACKEND=supabase uses Supabase Data API (PostgREST) over HTTPS port
443, replacing the former Prisma Accelerate implementation (storage-backend=prisma).

**Components:**

```text
Application (Python 3.12+)
  └── SupabaseStorageAdapter (storage/supabase.py)
        |   - supabase-py v2.4+ AsyncClient
        |   - Reuse postgres_helpers
        | HTTPS (port 443)
        v
Supabase Project (managed PostgreSQL)
  +-- PostgREST (/rest/v1/memories, /rest/v1/rpc/*)
  +-- PostgreSQL + pgvector + pg_trgm
  +-- memories table (vector(768))
```

**Design decisions:**

| Decision | Approach | Rationale |
| --- | --- | --- |
| Client initialization | classmethod .create(settings) | Consistent with Prisma; factory remains synchronous |
| Vector search | Postgres RPC vector_search | pgvector <=> via PostgREST |
| Startup validation | Thin probe (detect on first call) | Assumes prior Supabase CLI deployment |
| Atomic increment | RPC increment_memory_access_count | Avoid HTTP read-modify-write races |
| Preserve input order | dict[uuid -> Memory] and iterate in input order | Follow Prisma implementation |

**SQL design:**

- Manage schemas in supabase/migrations/ (Supabase CLI naming
  YYYYMMDDHHMMSS_<description>.sql).
- memories table: vector(768), HNSW index idx_memories_embedding_hnsw,
  pg_trgm FTS.
- RPC vector_search: cosine similarity with 1 - (m.embedding <=> query_embedding);
  LANGUAGE sql STABLE, SECURITY INVOKER, SET search_path = public.
- RPC list_projects: server-side DISTINCT (not expressible with PostgREST alone).
- RPC increment_memory_access_count: PL/pgSQL atomic increment and timestamp update.
- RPC get_embedding_dimension: schema vector dimension when no stored embeddings exist.

**Error mapping:**

| Condition | StorageError code | recoverable |
| --- | --- | --- |
| PostgreSQL unique_violation (23505) | DUPLICATE_CONTENT | false |
| Invalid input (22P02, 22023) | INVALID_INPUT | false |
| Missing resource (PGRST116) | NOT_FOUND | false |
| Timeout, 504, 503, ConnectionError | STORAGE_TIMEOUT | true |
| 413 Payload Too Large | STORAGE_PAYLOAD_TOO_LARGE | false (split input) |

**Implementation requirements:**

1. UPDATE column allow-list: same allowed set as Prisma; recalculate
   content_hash when content changes.
2. Cursor pagination: use or_ for composite (created_at, id) comparison;
   require full datetime representation isoformat(timespec=microseconds).
3. archived semantics: None=active only, True=archived only, False=both.
4. top_k clamp: SUPABASE_MAX_TOP_K=200.
5. keyword_search wildcards: intentionally do not escape % or _ for Prisma
   compatibility; sanitization is the caller's responsibility.
6. count_by_filter: head=True returns count only, not row data.
7. Secret protection: never include SUPABASE_KEY in exception messages,
   logs or stack traces.
8. Dimension validation: create() checks DB dimension against
   settings.embedding_dimension; fail fast with
   StorageError(code=INVALID_STATE, recoverable=False) on mismatch.

## 9. Embedding Provider

### 9.1 Protocol

```python
class EmbeddingProvider(Protocol):
    async def embed(self, text: str) -> list[float]: ...
    async def embed_batch(self, texts: list[str]) -> list[list[float]]: ...
    @property
    def dimension(self) -> int: ...
```

**Rate-limit handling:**
Large Markdown documents ingested via memory_save_url and split into many
chunks for embed_batch may hit external API TPM/RPM limits or payload size
limits (e.g. OpenAI). Provider implementations, particularly openai.py,
litellm.py and custom_api.py, must paginate internally using fixed-size
batches (e.g. 100 items) and transparently split requests. Returned vectors
must exactly match input texts order: attach original indexes, preserve
tracking, then reconstruct/sort by index after all requests finish. Require
exponential backoff with jitter (e.g. tenacity), an explicit maximum attempt
count (stop_after_attempt) or elapsed time (stop_after_delay), and explicitly
enumerated retryable exceptions (HTTP 429, network timeouts, 5xx server
errors, etc.). Retrying must not lose index tracking or change final ordering.

<a id="ベクトル次元数の整合性チェックフェイルファスト"></a>

#### Vector dimension consistency check (fail fast)

Changing embedding provider (e.g. OpenAI 1536 dimensions to local 768) may
conflict with an existing DB schema. Check at Orchestrator initialization:

```python
stored_dim = await storage.get_vector_dimension()
current_dim = embedding_provider.dimension
if stored_dim is not None and stored_dim != current_dim:
    raise ConfigurationError(
        f"Vector dimension mismatch: DB={stored_dim}, Provider={current_dim}.\n"
        f"Automatic migration is not supported.\n"
        f"Choose one of these ways to resolve the mismatch:\n"
        f"1. Change SQLITE_DB_PATH or the Postgres DB name to start separately.\n"
        f"2. Preserve existing data using the migration procedure.\n"
        f"3. Reset all data only after explicit approval and verified backup."
    )
```

The example expresses the fail-fast design, not an exact error-message
contract. Automatic re-embedding was originally planned for v2.1; the v2.0
design implemented safe stopping on mismatch. For current manual migration
and re-embedding procedures, follow [docs/migration.md](docs/migration.md).
Never infer permission to delete an existing database from this check.

<a id="92-実装一覧"></a>

### 9.2 Implementations

| Provider | Class | Setting |
| --- | --- | --- |
| OpenAI API | OpenAIEmbeddingProvider | EMBEDDING_PROVIDER=openai |
| Local model | LocalModelEmbeddingProvider | EMBEDDING_PROVIDER=local-model |
| LiteLLM Proxy | LiteLLMEmbeddingProvider | EMBEDDING_PROVIDER=litellm |
| Custom API | CustomAPIEmbeddingProvider | EMBEDDING_PROVIDER=custom-api |

Local models use sentence-transformers. Recommended model:
cl-nagoya/ruri-v3-310m (Japanese-oriented, 768 dimensions). Remote restricts
embedding to an approved offline local model as specified in its contract.

---

<a id="10-rl-拡張ポイント"></a>

## 10. RL extension points

Not implemented as learning functionality in the initial design. Provide the
following Orchestrator hook interfaces with NoOp implementations by default.

```python
class ActionLogger(Protocol):
    """Record agent actions (future RL training data)."""
    async def log_action(self, action: AgentAction) -> None: ...

class RewardSignal(Protocol):
    """Collect reward signals."""
    async def record_reward(self, memory_id: str, signal: float, context: dict) -> None: ...

class PolicyHook(Protocol):
    """Hook for retrieval-strategy decisions (future planner)."""
    async def adjust_strategy(self, query: str, base_strategy: SearchStrategy) -> SearchStrategy: ...
```

---

<a id="11-プロジェクト構成"></a>

## 11. Repository layout

**ChronosGate separation:** The pre-execution safety evaluation gateway is
a separate ChronosGate repository. ChronosGraph retains context_store and
shared primitives chronos_shared, without directly depending on ChronosGate.

```text
context-store-mcp/
├── pyproject.toml
├── docker-compose.yml
├── docker/remote/                # Remote pilot build and reference Compose
├── .env.example
├── SPEC.md                        # This specification
│
├── supabase/
│   └── migrations/                # Supabase-managed SQL migrations (Supabase CLI)
│
├── src/
│   ├── context_store/
│   │   ├── __init__.py
│   │   ├── server.py              # FastMCP server (local entry point)
│   │   ├── orchestrator.py        # Pipeline coordination
│   │   ├── config.py              # pydantic-settings configuration
│   │   ├── remote/               # Opt-in remote runtime, auth, limits, backup
│   │   │
│   │   ├── ingestion/             # Ingestion Pipeline
│   │   │   ├── __init__.py
│   │   │   ├── pipeline.py
│   │   │   ├── adapters.py        # ConversationAdapter / ManualAdapter / URLAdapter
│   │   │   ├── chunker.py
│   │   │   ├── classifier.py      # Automatic memory-type classification
│   │   │   ├── deduplicator.py
│   │   │   └── graph_linker.py
│   │   │
│   │   ├── retrieval/             # Retrieval Pipeline
│   │   │   ├── __init__.py
│   │   │   ├── pipeline.py
│   │   │   ├── query_analyzer.py
│   │   │   ├── vector_search.py
│   │   │   ├── keyword_search.py
│   │   │   ├── graph_traversal.py
│   │   │   ├── result_fusion.py
│   │   │   └── post_processor.py
│   │   │
│   │   ├── lifecycle/             # Lifecycle Manager
│   │   │   ├── __init__.py
│   │   │   ├── manager.py
│   │   │   ├── decay_scorer.py
│   │   │   ├── archiver.py
│   │   │   ├── consolidator.py
│   │   │   └── purger.py
│   │   │
│   │   ├── storage/               # Storage Layer
│   │   │   ├── __init__.py
│   │   │   ├── protocols.py
│   │   │   ├── factory.py            # Storage selection factory
│   │   │   ├── postgres.py
│   │   │   ├── sqlite.py             # Lightweight (sqlite-vec + FTS5)
│   │   │   ├── sqlite_graph.py       # SQLite local graph (recursive CTE)
│   │   │   ├── neo4j.py
│   │   │   ├── redis.py
│   │   │   └── inmemory.py           # InMemory Cache Adapter
│   │   │
│   │   ├── embedding/             # Embedding Provider
│   │   │   ├── __init__.py
│   │   │   ├── protocols.py
│   │   │   ├── openai.py
│   │   │   ├── local_model.py
│   │   │   ├── litellm.py
│   │   │   └── custom_api.py
│   │   │
│   │   ├── models/                # Data models
│   │   │   ├── __init__.py
│   │   │   ├── memory.py
│   │   │   ├── search.py
│   │   │   └── graph.py
│   │   │
│   │   └── extensions/            # RL extension points
│   │       ├── __init__.py
│   │       ├── protocols.py
│   │       └── noop.py
│   │
│   └── chronos_shared/            # ChronosGraph / ChronosGate shared primitives
│       ├── __init__.py
│       ├── ingestion_mode.py
│       └── py.typed
│
├── frontend/                      # Dashboard Web UI (React + Vite)
│   ├── src/
│   │   ├── api/                   # API client (stats/graph/logs/websocket)
│   │   ├── stores/                # Zustand stores (statsStore/graphStore/logStore)
│   │   ├── pages/                 # Pages (Dashboard/NetworkView/LogExplorer/Settings)
│   │   ├── components/            # Shared components (layout/common)
│   │   ├── types/                 # TypeScript types
│   │   └── utils/                 # Utilities (apiUtils/logUtils)
│   ├── e2e/                       # Playwright E2E tests
│   └── playwright.config.ts
│
├── tests/
│   ├── unit/
│   ├── integration/
│   └── conftest.py
│
└── docs/
    ├── configuration.md          # Configuration reference
    ├── remote-mcp.md             # Remote contract and operations
    ├── agent-setup-protocol.md   # Canonical agent setup
    └── superpowers/              # Historical designs and plans
```

---

<a id="12-環境変数"></a>

## 12. Environment variables

The following illustrates the existing configuration groups. It is not a
complete reference or a set of default values (for example, openai below is
an example provider choice). [docs/configuration.md](docs/configuration.md)
owns current setting defaults and constraints; .env.example is the input
template. Do not enable the remote service through a local stdio template.

```bash
# === Storage Backend ===
STORAGE_BACKEND=sqlite              # sqlite | postgres | supabase
GRAPH_ENABLED=false                 # true | false (Enable graph)
CACHE_BACKEND=inmemory              # inmemory | redis
SQLITE_DB_PATH=~/.context-store/memories.db  # For SQLite

# === PostgreSQL (STORAGE_BACKEND=postgres) ===
POSTGRES_HOST=localhost
POSTGRES_PORT=5432
POSTGRES_DB=context_store
POSTGRES_USER=context_store
POSTGRES_PASSWORD=<secret>
POSTGRES_SSL=false
POSTGRES_SSL_NO_VERIFY=false   # true skips certificate verification (unsafe except approved cases)
POSTGRES_STATEMENT_CACHE_SIZE=256  # 0 disables prepared statement cache (pgBouncer)

# === Supabase (STORAGE_BACKEND=supabase) ===
SUPABASE_URL=https://xxxxx.supabase.co
SUPABASE_KEY=<secret>
SUPABASE_REQUEST_TIMEOUT_SECONDS=10.0   # Supabase Data API timeout in seconds

# === Neo4j (GRAPH_ENABLED=true) ===
NEO4J_URI=bolt://localhost:7687
NEO4J_USER=neo4j
NEO4J_PASSWORD=<secret>

# === Graph Sync Mode (rev.11 Transactional Outbox) ===
GRAPH_SYNC_MODE=sync                   # sync | async_outbox
OUTBOX_POLL_INTERVAL_SECONDS=5.0
OUTBOX_BATCH_SIZE=100
OUTBOX_MAX_RETRIES=10
OUTBOX_BACKOFF_BASE_SECONDS=1.0
OUTBOX_BACKOFF_MAX_SECONDS=60.0

# === Redis (CACHE_BACKEND=redis) ===
REDIS_URL=redis://localhost:6379

# === Embedding ===
EMBEDDING_PROVIDER=openai           # openai | local-model | litellm | custom-api
OPENAI_API_KEY=sk-...               # For OpenAI
LOCAL_MODEL_NAME=cl-nagoya/ruri-v3-310m  # For local model
LITELLM_API_BASE=http://localhost:4000   # For LiteLLM
CUSTOM_API_ENDPOINT=http://...           # For custom API

# === Lifecycle ===
DECAY_HALF_LIFE_DAYS=30
ARCHIVE_THRESHOLD=0.05
CONSOLIDATION_THRESHOLD=0.85
PURGE_RETENTION_DAYS=90
STALE_LOCK_TIMEOUT_SECONDS=600  # 10 minutes; stale DB cleanup-state recovery threshold

# === Ingestion & Hook ===
CHRONOS_INGESTION_MODE=selective    # selective | all
MCP_HOOK_TIMEOUT_SECONDS=2.0
MCP_HOOK_SSE_TIMEOUT_SECONDS=1.0
MCP_HOOK_MAX_LOG_BYTES=8388608

# === Search ===
DEFAULT_TOP_K=10
SIMILARITY_THRESHOLD=0.70
DEDUP_THRESHOLD=0.90
GRAPH_MAX_LOGICAL_DEPTH=5
GRAPH_MAX_PHYSICAL_HOPS=50
GRAPH_TRAVERSAL_TIMEOUT_SECONDS=2.0
SQLITE_MAX_CONCURRENT_CONNECTIONS=5
SQLITE_MAX_QUEUED_REQUESTS=20        # Maximum queued semaphore waiters; reject excess immediately
SQLITE_ACQUIRE_TIMEOUT=2.0           # seconds (Semaphore acquisition timeout)

# === Remote MCP (shared Settings validate values in stdio too) ===
# See docs/configuration.md §14; leave unset for stdio. Invalid types/ranges can break startup.
REMOTE_ENABLED=false                 # true enables context-store-remote
REMOTE_HOST=127.0.0.1
REMOTE_PORT=8765
REMOTE_PATH=/mcp
REMOTE_CREDENTIALS_FILE=             # registry.json in read-only directory mount
REMOTE_ALLOWED_HOSTS=                # Required, comma-separated (e.g. 127.0.0.1:*,localhost:*)
REMOTE_ALLOWED_ORIGINS=              # Comma-separated; empty rejects requests with Origin
REMOTE_MAX_CONCURRENT_REQUESTS=8     # Excess returns tool error busy
REMOTE_REQUEST_TIMEOUT_SECONDS=30    # Excess returns timeout (save outcome unknown)
REMOTE_MAX_REQUEST_BODY_BYTES=262144
REMOTE_SHUTDOWN_GRACE_SECONDS=50     # Total shutdown budget; at least REQUEST_TIMEOUT + 8
REMOTE_MODEL_REVISION=               # Required; must match model manifest revision
```

---

<a id="13-パフォーマンス目標"></a>

## 13. Performance targets

| Metric | Target |
| --- | --- |
| Search latency (P95) | < 2,000 ms |
| Memory save latency | < 1,000 ms |
| MCP server startup (handshake) | < 500 ms |
| Supported memory count | 100,000+ |

These are design targets, not measurements or guarantees for the remote
pilot's process startup.

<a id="131-パフォーマンス最適化仕様-phase-1-実装完了"></a>

### 13.1 Performance optimization specification (Phase 1 implemented)

The following optimizations were implemented to substantially reduce p95
latency and timeouts with remote databases (Supabase Data API).

1. **Supabase projection optimization (payload reduction)**
   - Introduce vector_search_brief RPC: avoid transferring the 768-dimensional
     embedding column (about 10 KB JSON per record) during vector_search.
   - For get_memory, get_memories_batch, keyword_search and list_by_filter,
     replace select("*") with _MEMORY_BRIEF_COLUMNS projection excluding
     embedding. This substantially reduces HTTPS response payloads.
2. **Remove N+1 access-count updates**
   - Introduce increment_memory_access_counts RPC / StorageAdapter method
     accepting a UUID array and updating it in one bulk query instead of N
     HTTPS calls.
   - PostgreSQL uses WHERE id = ANY($1::uuid[]); SQLite batches with
     chunk_size = 997 to respect placeholder limits. PostProcessor uses the
     bulk API exclusively.
3. **Pre-batched ingestion embeddings**
   - Identify unique chunks by _compute_memo_key after splitting, embed them
     together in one embed_batch and propagate vectors into _process_chunk.
   - Complete embedding before transactions to prevent SQLite and other lock
     contention and reduce redundant individual HTTP/inference latency.
4. **Long-lived local embedding thread pool and lifecycle**
   - Create LocalModelEmbeddingProvider ThreadPoolExecutor once in __init__
     and reuse it to eliminate per-call pool-creation overhead.
   - Orchestrator dispose cascade calls IngestionPipeline and
     EmbeddingProvider.close() during shutdown, ensuring pool shutdown and
     preventing thread leaks on exit/error.
5. **Eliminate duplicate startup probes**
   - Cache the first SupabaseStorageAdapter.get_vector_dimension() result
     in an instance field so later Orchestrator dimension checks avoid
     redundant HTTPS round trips.
6. **Client-level timeout**
   - supabase_request_timeout_seconds configures postgrest_client_timeout
     in Supabase AsyncClientOptions, ensuring prompt failure on hung
     connections and exponential-backoff retries.

---

## 14. Dashboard Web UI

> Implementation status: implemented (completed 2026-04-14).

<a id="141-概要"></a>

### 14.1 Overview

Independent read-only visualization dashboard for memory graphs, real-time
events and system status.

Process isolation: launch with `python -m context_store.dashboard.api_server`
(using uv per AGENTS.md). It does not affect the existing MCP server.

<a id="142-アーキテクチャ"></a>

### 14.2 Architecture

```text
┌──────────────────┐     HTTP/WS      ┌─────────────────────────┐
│  React Frontend  │ <─────────────> │  FastAPI Bridge          │
│  (Vite + TS)     │  REST + WebSocket│  (api_server.py)         │
│  frontend/       │                  │  src/.../dashboard/      │
└──────────────────┘                  └────────┬────────────────┘
                                               │ Direct import (CQRS)
                                    ┌──────────┴──────────┐
                              ┌─────▼──────┐     ┌───────▼────────┐
                              │ Storage     │     │ Graph          │
                              │ Adapter     │     │ Adapter        │
                              │ (Read-Only) │     │ (Read-Only)    │
                              └────────────┘     └────────────────┘
```

**CQRS:** Obtain StorageAdapter and GraphAdapter directly using
`create_storage(settings, read_only=True)`, bypassing Orchestrator. The
dashboard search path initializes RetrievalPipeline and EmbeddingProvider
as needed, but not IngestionPipeline.

**Read-only guarantees:**

- SQLite: connect using file:{path}?mode=ro URI mode, prohibiting writes at OS level.
- Neo4j: issue only default_access_mode=READ_ACCESS sessions.
- PostgreSQL/Supabase: read-only StorageAdapter is unimplemented; dashboard
  startup falls back to ReadOnlyNoOpStorageAdapter for limited functionality.

**Two security layers:**

1. Docker port forwarding: 127.0.0.1:8000:8000 blocks access outside the host.
2. Application TrustedHostMiddleware rejects hosts other than localhost/127.0.0.1.

**Fail-fast for uninitialized DB:** If MCP has never initialized the DB,
create_storage() fails in lifespan, emits an error and shuts down immediately.

<a id="143-技術スタック"></a>

### 14.3 Technology stack

| Category | Technology |
| --- | --- |
| Frontend | React 18 + TypeScript + Vite |
| Graph rendering | Cytoscape.js + cose-bilkent layout |
| State management | Zustand |
| Styling | Tailwind CSS (dark mode) |
| Backend API | FastAPI |
| E2E testing | Playwright + @axe-core/playwright |

<a id="144-バックエンド-api"></a>

### 14.4 Backend API

| Method | Path | Function |
| --- | --- | --- |
| GET | `/api/stats/summary` | Summary: active/archived/total memories, edge count, project count |
| GET | `/api/stats/projects` | Per-project statistics |
| GET | `/api/graph/layout` | Cytoscape graph layout (limit default 500) |
| POST | `/api/graph/{id}/traverse` | Traversal from seed ID |
| GET | `/api/memories/{id}` | Get one memory |
| POST | `/api/memories/search` | Search memories |
| GET | `/api/system/config` | Allow-listed configuration summary |
| GET | `/api/logs/recent` | Recent logs from ring buffer |
| WebSocket | `/api/logs/ws` | Real-time log streaming |

<a id="145-フロントエンドページ構成"></a>

### 14.5 Frontend pages

| Page | Path | Function |
| --- | --- | --- |
| Dashboard | / | Statistic cards (active count, edges, projects, etc.) and project list |
| NetworkView | /network | Cytoscape graph, click-node detail panel, truncation warning |
| LogExplorer | /logs | Real-time log stream, severity/text filters |
| Settings | /settings | Theme, API base URL customization (persisted in localStorage) |

<a id="146-グラフ表示の設計"></a>

### 14.6 Graph presentation

- Node limit: 500 highest importance scores; display GraphTruncationWarning
  banner when exceeded.
- Node click: slide out NodeDetailPanel with content, memoryType, importance,
  project.
- Colors: [📜 Episodic] blue (#3B82F6), [🧠 Semantic] green (#10B981),
  [🕒 Procedural] yellow (#F59E0B).
- Layout: cose-bilkent physics-based automatic layout.

<a id="147-ダークモード"></a>

### 14.7 Dark mode

- Tailwind darkMode: 'class'.
- ThemeToggle switches the dark class on `<html>`.
- Persist localStorage('theme'); initialize on App.tsx mount.

<a id="148-e2e-テストplaywright"></a>

### 14.8 E2E tests (Playwright)

The following groups are implemented in frontend/e2e/dashboard.spec.ts:

| Group | Coverage |
| --- | --- |
| Dashboard page | StatCard renders mocked /api/stats/summary values |
| NetworkView page | Cytoscape container and truncation warning |
| SPA routing | Direct access to /network, /logs, /settings returns 200 |
| ThemeToggle | Dark mode persists in localStorage and propagates across pages |
| LogExplorer | Severity UI and text search filters |
| Accessibility | Zero critical axe-core WCAG2A/2AA violations on three main pages |

<a id="15-chronosgate-連携"></a>

## 15. ChronosGate integration

ChronosGate is a separate repository for pre-execution AI agent tool safety
evaluation (IBAC, guardrails, LLM evaluator). ChronosGraph acts as the
long-term memory server responding to memory queries from ChronosGate.
For its current specification and setup, see the [ChronosGate repository](https://github.com/yohi/chronos-gate).
The following records the existing integration boundary, not a second
normative specification of ChronosGate.

<a id="151-連携インターフェース"></a>

### 15.1 Integration interface

- HTTP API: POST /evaluate accepts pre-execution evaluation.
- CLI: chronos-gate evaluate --json-io reads JSON on stdin and returns a Decision on stdout.
- Decision: "allow", "deny" (reason required), or "ask" (ask_message required).

<a id="152-必要な環境変数chronosgraph-側"></a>

### 15.2 Required environment variables (ChronosGraph side)

| Variable | Default | Description |
| --- | --- | --- |
| MCP_GATEWAY_URL | http://127.0.0.1:9100 | ChronosGate HTTP endpoint |
| MCP_GATEWAY_API_KEY | Unset | API key sent by agent_turn_hook.py to ChronosGate |

---

<a id="16-ロードマップ"></a>

## 16. Development status and roadmap

GitHub Issues own priorities, planned work and completion status.
[CHANGELOG.md](CHANGELOG.md) records release history. Old schedules and plans
are not evidence of implementation.

### 16.1 Current implementation (v3.3.0 baseline)

Local stdio exposes eight tools and two resources. Remote MCP was implemented
in PR #387 and released in v3.3.0; upstream Issue #386 is closed. Stage A–C
evidence and limitations are in [remote-mcp.md](docs/remote-mcp.md). Stage D
admission remains separate under [Eternal #2](https://github.com/yohi/eternal/issues/2).
ChronosGate owns the independent policy gateway and its own roadmap.

### 16.2 Adaptive memory

[Roadmap #384](https://github.com/yohi/chronos-graph/issues/384) owns the direction:

| Phase | Issues |
| --- | --- |
| Semantic contract | #377 memory type, #378 dedicated graph traversal |
| Observation and evaluation | #379 feedback data plane, #380 evaluation, #381 decision providers |
| Adaptive policy | #382 learned retrieval, #383 outcome-driven lifecycle |

Observe before learning; evaluate before adaptation. Destructive lifecycle
changes require stronger evidence than reversible retrieval choices. RL is
not mandatory if it does not improve over a static policy.

[PR #385](https://github.com/yohi/chronos-graph/pull/385) remains a separate
durable OpenCode all-mode ingestion proposal; a historical design is not
evidence of current implementation or client compatibility.

### 16.3 Historical planning record

The old time-relative schedule, dashboard ideas and May 2026 performance
audit candidates remain available in the immutable
[pre-refactor §16](https://github.com/yohi/chronos-graph/blob/96758af056d6b37f8f0c301dcb0e22644057ac8d/SPEC.md#16-ロードマップ).
These are historical candidates, not current commitments. Their removal
from the active roadmap is not approval, rejection or implementation.

---

<a id="17-transactional-outbox-sync-非同期グラフ同期"></a>

## 17. Transactional Outbox Sync (asynchronous graph synchronization)

<a id="171-目的とアプローチ"></a>

### 17.1 Purpose and approach

ChronosGraph adopts the Transactional Outbox Pattern to improve agent
response latency and ensure atomicity of storage writes and their graph
synchronization events across the Storage Layer (PostgreSQL/SQLite/Supabase)
and Graph Layer (Neo4j).

When GRAPH_SYNC_MODE is "async_outbox", record the event in graph_sync_outbox
in the same transaction as the storage write. A background OutboxWorker
then synchronizes events to Neo4j asynchronously in bulk. Graph convergence
is asynchronous, not a distributed synchronous commit.

<a id="config-拡張とバリデーション"></a>

#### Configuration and validation

Settings (src/context_store/config.py) provides the following settings and
cross-field validation:

- graph_sync_mode: "sync" or "async_outbox"; default "sync".
- outbox_poll_interval_seconds: polling interval (default 5.0 seconds).
- outbox_batch_size: events per batch (default 100).
- outbox_max_retries: maximum retry count (default 10).
- outbox_backoff_base_seconds: exponential backoff base (default 1.0 seconds).
- outbox_backoff_max_seconds: maximum backoff (default 60.0 seconds).

**Cross-field validation:**

1. graph_sync_mode == "async_outbox" requires graph_enabled == true.
2. storage_backend == "supabase" with graph_enabled == true requires
   graph_sync_mode == "async_outbox", to avoid the firewall constraints
   on direct Neo4j Bolt connections in the Supabase design environment.

<a id="172-データモデル"></a>

### 17.2 Data model

graph_sync_outbox table:

| Column | PostgreSQL / Supabase type | SQLite type | Description |
| --- | --- | --- | --- |
| `id` | UUID PK | TEXT PK | Unique event ID |
| `event_type` | VARCHAR(20) CHECK | TEXT CHECK | SYNC_MEMORY / DELETE_MEMORY |
| `memory_id` | UUID | TEXT | Target memory ID (no foreign key) |
| `payload` | JSONB DEFAULT '{}' | TEXT DEFAULT '{}' | Metadata, e.g. for DELETE_MEMORY |
| `status` | VARCHAR(20) DEFAULT 'PENDING' | TEXT DEFAULT 'PENDING' | PENDING / PROCESSING / FAILED |
| `retry_count` | INT DEFAULT 0 | INTEGER DEFAULT 0 | Retry count |
| `next_retry_at` | TIMESTAMPTZ | TEXT (ISO8601) | Next eligible retry time (persistent backoff) |
| `error_message` | TEXT NULL | TEXT NULL | Last error message |
| `created_at` | TIMESTAMPTZ | TEXT (ISO8601) | Creation time |
| `updated_at` | TIMESTAMPTZ | TEXT (ISO8601) | Last update |

**Indexes:**

- idx_outbox_status_retry: (status, next_retry_at ASC), for efficient PENDING fetch.
- idx_outbox_memory_id: (memory_id), for operational/investigation queries.

<a id="外部キーfk制約を適用しない理由"></a>

#### Why no foreign key constraint

When processing DELETE_MEMORY, the storage memory has already been deleted.
A foreign key could cascade-delete the outbox record with the memory and
prevent the worker from performing Neo4j DETACH DELETE. Intentionally do
not apply that foreign key.

<a id="outboxwriter--outboxreader-プロトコル"></a>

#### OutboxWriter / OutboxReader protocols

Define write/read interfaces as Protocols to reduce synchronization coupling.

**OutboxWriter (src/context_store/sync/outbox_writer.py):**

```python
class OutboxWriter(Protocol):
    async def enqueue_sync(
        self,
        conn: Any,
        memory_id: str,
        event_type: str,
        payload: dict | None = None,
    ) -> None:
        """Enqueue an outbox event in the same storage transaction."""
        ...
```

**OutboxReader (src/context_store/sync/outbox_reader.py):**

```python
class OutboxReader(Protocol):
    async def fetch_pending(self, limit: int) -> list[OutboxEvent]:
        """Fetch up to limit PENDING events and transition them to PROCESSING."""
        ...

    async def delete_completed(self, event_ids: list[str]) -> None:
        """Physically delete completed events."""
        ...

    async def mark_failed(self, event_id: str, error_message: str) -> None:
        """Mark events that reached the retry limit FAILED and record the error."""
        ...

    async def reset_to_pending(
        self,
        event_id: str,
        retry_count: int,
        next_retry_at: datetime,
        error_message: str,
    ) -> None:
        """Return a retryable event to PENDING and update retry time and backoff count."""
        ...

    async def fetch_all_actionable(self) -> list[OutboxEvent]:
        """Fetch all PENDING / FAILED / PROCESSING events for recovery."""
        ...

    async def reset_stuck_processing(
        self,
        threshold_seconds: int = 300,
        max_retries: int = 10,
    ) -> int:
        """Detect stuck PROCESSING events and reset them or transition to FAILED."""
        ...
```

<a id="173-状態の収束契約deduplication-at-convergence"></a>

### 17.3 Convergence contract (Deduplication at Convergence)

Allow multiple SYNC_MEMORY events for the same memory_id to coexist in the
outbox. When processing, batch-fetch the current latest records from storage
and converge Neo4j state with UNWIND + MERGE. Do not use UNIQUE + UPSERT:
it can conflict with PROCESSING events or remaining FAILED records.

<a id="174-ワーカーの動作仕様と対障害性"></a>

### 17.4 Worker behavior and resilience

1. **Fetch and atomic transition:**
   - Fetch PENDING records with next_retry_at <= NOW() using
     OutboxReader.fetch_pending.
   - Atomically mark them PROCESSING to prevent double processing:
     FOR UPDATE SKIP LOCKED in PostgreSQL/Supabase; BEGIN IMMEDIATE and
     UPDATE in a loop for SQLite.
2. **Bulk synchronization:**
   - SYNC_MEMORY: fetch the latest state via StorageAdapter.get_memories_batch().
     Treat missing records as orphans; delete their events without synchronizing.
     Bulk MERGE existing memories into Neo4j using
     GraphSyncService.bulk_merge_memories().
   - DELETE_MEMORY: DETACH DELETE nodes in Neo4j using
     GraphSyncService.bulk_delete_nodes().
   - Physically delete successful events via delete_completed().
3. **Exponential backoff:**
   - On Neo4j connection failure, compute min(base * (2^retry_count), max)
     seconds, set next_retry_at and return to PENDING.
   - Transition to FAILED if retry_count exceeds the limit (default 10).
4. **Crash recovery:**
   - At worker startup, invoke reset_stuck_processing(threshold_seconds=300).
     Restore records left PROCESSING past the updated_at threshold to PENDING
     (FAILED if the retry limit is exceeded).

<a id="読み取りフォールバックとログ出力仕様"></a>

#### Read fallback and logging

In async_outbox mode, graph synchronization may lag memory saves by several
seconds. If GraphTraversal returns zero results during RetrievalPipeline.search(),
emit the following INFO log and compensate using vector and keyword RRF fusion:

```text
Graph traversal returned empty results; outbox sync lag may be a factor.
Falling back to vector+keyword fusion.
```

<a id="175-supabase-向け-rpc-制御と-ddl"></a>

### 17.5 Supabase RPC control and DDL

With Supabase (PostgREST), the application client cannot directly control
ad hoc transaction boundaries (BEGIN/COMMIT). Define and use these PL/pgSQL
RPC functions to ensure database atomicity.

#### RPC 1: `upsert_memory_with_outbox`

- Purpose: atomically INSERT a memory (UPDATE on conflict) and INSERT the
  SYNC_MEMORY outbox event in the same transaction.
- Arguments: p_id UUID, p_content TEXT, p_memory_type VARCHAR,
  p_source_type VARCHAR, p_source_metadata JSONB, p_embedding vector(768),
  p_semantic_relevance FLOAT, p_importance_score FLOAT, p_tags TEXT[],
  p_project TEXT, p_content_hash TEXT.
- Returns: inserted UUID.

#### RPC 2: `delete_memory_with_outbox`

- Purpose: atomically delete a memory and record a DELETE_MEMORY event
  containing its metadata (memory_type, tags, project) in payload.
- Argument: p_memory_id UUID.
- Returns: deletion success (BOOLEAN).

#### RPC 3: `fetch_pending_outbox`

- Purpose: safely bulk-fetch PENDING events while atomically transitioning
  them to PROCESSING to prevent multiple workers processing the same events.
  Use UPDATE ... RETURNING with FOR UPDATE SKIP LOCKED internally.
- Argument: p_limit INT.
- Returns: set of updated graph_sync_outbox records.

#### RPC 4: `reset_stuck_processing_outbox`

- Purpose: startup recovery. Find events left PROCESSING without updates
  past a threshold; mark FAILED if over the retry limit, otherwise increment
  retry_count and reset to PENDING.
- Arguments: p_threshold_seconds INT, p_max_retries INT.
- Returns: count of recovered records (INT).

<a id="176-リカバリ管理コマンドラインツール"></a>

### 17.6 Recovery and administration CLI

Provide a management CLI to repair inconsistencies between the database
and Neo4j Aura.

- File: scripts/sync_storage_to_neo4j.py
- Interface:

  ```bash
  uv run python scripts/sync_storage_to_neo4j.py [--full | --catchup] [--chunk-size N] [--dry-run] [--yes]
  ```

- Modes:
  - --full: scan all memories and relationships from storage and rebuild
    Neo4j in bulk (UNWIND + MERGE). Paginate using --chunk-size (default
    1000) to prevent exhaustion and timeouts.
  - --catchup: process all unfinished outbox events once using OutboxWorker
    polling logic, including PENDING/FAILED and stuck PROCESSING, and clean
    up remaining events.
  - --dry-run: output counts only, without changes to Neo4j or outbox.

<a id="--full-モードの制約とダウンタイム"></a>

#### Constraints and downtime of --full

--full purges all Neo4j Memory nodes with MATCH (m:Memory) DETACH DELETE m
before rebuilding, so graph queries may temporarily return empty results.

- Prohibited during normal operations: run only in a maintenance window,
  for example for recovery from corruption or schema changes.
- Prior approval: confirm counts with --dry-run before running. Unless
  --yes (noninteractive) is specified, prompt the operator for approval.
- Log start time, end time and processed count at INFO.
- Future candidate: --reconcile for zero-downtime differential synchronization
  (compare storage and Neo4j ID sets, MERGE/DELETE differences only); not
  part of the original release scope.

<a id="177-マイグレーションベースラインへの統合"></a>

### 17.7 Migration baseline integration

MigrationRunner (src/context_store/storage/migrations/runner.py) applies
SQLite/PostgreSQL migrations. Its baseline requirement mapping includes 0003
for adding outbox to existing databases:

```python
"0003": ["graph_sync_outbox"]
```

Existing DBs with the baseline already present are safely skipped; otherwise
0003_graph_sync_outbox.sql is applied automatically.

---

<a id="18-開発テストサンドボックス-opensandbox"></a>

## 18. Development and test sandbox (OpenSandbox)

> Implementation status: implemented (Phases 1 and 2 completed 2026-06-07).

<a id="181-概要"></a>

### 18.1 Overview

[OpenSandbox](https://github.com/opensandbox-group/OpenSandbox) provides
secure ephemeral environments for AI agents (Gemini, OpenCode, etc.) running
tests and static analysis. For agent execution under this sandbox contract,
run tests/lint in OpenSandbox, not the human developer's Devcontainer.

| Item | Scope |
| --- | --- |
| Phase 1 | Static analysis (ruff / mypy / tsc / eslint) and DB-independent unit tests in lite sandbox |
| Phase 2 | Integration tests (Postgres / Neo4j / Redis) in integration sandbox connecting to Devcontainer DB services |
| Out of scope | Phase 3 (E2E / heavy Dockerfile / headless Chrome), MCP Gateway sandbox tool integration, Kubernetes runtime, CI/CD pipeline integration |

**Design decisions:**

| Decision | Choice | Rationale |
| --- | --- | --- |
| Approach | Thin wrapper + declarative profiles | Simple incremental extension |
| Python | 3.12 | pyproject.toml requires-python = ">=3.12" |
| Frontend package manager | pnpm | Includes npm-to-pnpm migration |
| Runtime | Local Docker | Kubernetes future scope |
| User | AI agent | Programmatic control via OpenSandbox Python SDK |

<a id="182-実行フロー"></a>

### 18.2 Execution flow

```text
(Host) AI Agent
  └─ scripts/sandbox_runner.py
       └─ OpenSandbox Python SDK (SandboxSync)
            └─ OpenSandbox Server (Docker Runtime, 127.0.0.1:8090)
                 └─ Lite Pool (warm standby): python:3.12 + uv + pnpm
```

1. AI agent requests lint or test execution.
2. sandbox_runner.py determines profile (lite/integration) from command.
3. SDK acquires sandbox from Lite Pool or creates one.
4. Install dependencies (uv sync / pnpm install) and execute.
5. Forward stdout/stderr to host and propagate exit status (None → 1 fail-safe).
6. Destroy sandbox (stateless principle).

<a id="183-プロファイルルーティング"></a>

### 18.3 Profile routing

resolve_profile() in scripts/sandbox_runner.py selects profile from command.

| Task | Profile | DB connection | Egress |
| --- | --- | --- | --- |
| ruff / mypy / tsc / eslint | lite | None | pypi.org, npmjs.org |
| pytest tests/unit/ | lite | In-memory SQLite | pypi.org |
| pytest tests/integration/ | integration | Postgres / Neo4j / Redis | pypi.org + DB host |

First match wins; no match defaults to lite. Explicit --profile overrides regex.

```python
ROUTING_RULES = [
    (r"tests/integration", "integration"),
    (r"\btest_postgres\b", "integration"),
    (r"\btest_neo4j\b",    "integration"),
    (r"\btest_redis\b",    "integration"),
]
DEFAULT_PROFILE = "lite"
```

<a id="184-サンドボックスインフラ"></a>

### 18.4 Sandbox infrastructure

| File | Role |
| --- | --- |
| .devcontainer/opensandbox/lite.Dockerfile | Lite image |
| .devcontainer/opensandbox/sandbox.yaml | lite/integration profile definitions |
| docker-compose.yml opensandbox service | OpenSandbox server (sandbox profile) |

**Lite image (lite.Dockerfile):**

- Base python:3.12-slim and multistage node:22.11.0-slim (no curl-piped-to-bash).
- Pin uv 0.5.0, Node.js 22 LTS, pnpm 9.15.4 (via corepack), as recorded in the original sandbox design.
- No build-essential, git or gcc.
- Non-root sandbox user (UID 1000).
- venv: UV_PROJECT_ENVIRONMENT=/tmp/.venv (ephemeral, avoids permission issues).
- Verify uv / uvx / node / npm / pnpm versions both before and after USER sandbox.

**sandbox.yaml profiles:**

- lite: cpu: 2, memory: 2Gi, timeout: 300 (server reclaims after 5 minutes),
  pool min_ready: 1, max_instances: 3, idle_timeout: 600, egress allow
  pypi.org / files.pythonhosted.org / registry.npmjs.org.
- integration: extends lite, reuses lite image, adds DB host to egress
  (default host.docker.internal) and TEST_DB_*, TEST_NEO4J_*, TEST_REDIS_URL
  environment variables. Product names such as POSTGRES_* are never passed.
- Pass TEST_NEO4J_USER and TEST_NEO4J_PASSWORD separately rather than combined
  NEO4J_AUTH.
- Fallback defaults such as test_only_password are local-development only.
  Override TEST_DB_PASSWORD and similar variables in CI/production.

**docker-compose opensandbox service:**

- image: opensandbox/opensandbox-server:latest, profiles: [sandbox]
  (docker compose --profile sandbox up opensandbox required).
- Mount /var/run/docker.sock for Docker container management.
- Bind 127.0.0.1:8090:8080, local access only.

> **Two definitions (sandbox.yaml and sandbox_runner.py):** The runner passes
> egress rules and DB variables directly as SDK parameters
> (build_network_policy() / build_profile_env()), overriding the server profile
> at SandboxSync.create(). sandbox.yaml provides server defaults for direct
> API/manual Compose use. Keep both synchronized when changing DB/egress settings.

<a id="185-サンドボックスランナー-scriptssandbox_runnerpy"></a>

### 18.5 Sandbox runner (scripts/sandbox_runner.py)

Standalone ChronosGraph script independent of gateway implementation.
Manages profile selection, dependency installation, execution and destruction.

```bash
# Automatic profile selection
uv run python scripts/sandbox_runner.py -- uv run ruff check src/ tests/
uv run python scripts/sandbox_runner.py -- uv run pytest tests/unit/ -v
uv run python scripts/sandbox_runner.py -- uv run pytest tests/integration/ -v

# Explicit profile
uv run python scripts/sandbox_runner.py --profile integration -- uv run pytest tests/integration/ -v

# Frontend
uv run python scripts/sandbox_runner.py -- bash -c "cd frontend && pnpm install && pnpm lint"
```

**Key functions:**

| Function | Role |
| --- | --- |
| resolve_profile() | Explicit --profile > ROUTING_RULES regex > lite |
| normalize_command() | Prefix bare ruff/mypy/pytest with uv run to resolve venv |
| install_dependencies() | Run uv sync --frozen --all-extras / pnpm install --frozen-lockfile according to command; RuntimeError on failure |
| build_profile_env() | Always set OPENSANDBOX=1; add DB variables for integration and call _validate_db_host_consistency() |
| build_network_policy() | Egress allowlist, add DB host for integration |
| _validate_db_host_consistency() | All integration DB hosts (Postgres/Neo4j/Redis) must be one host; ValueError otherwise |
| setup_sandbox() | On pool exhaustion retry acquisition up to 2 times with exponential backoff |
| execute_in_sandbox() | Execute using RunCommandOpts(envs={"OPENSANDBOX": "1"}), forward output and exit code |
| teardown_sandbox() | Destroy with sandbox.kill(); handle destruction failure |

**Double OPENSANDBOX=1 setting (belt-and-suspenders):** Guarantee the variable
for lite and integration in both container creation
(build_profile_env() → SandboxSync.create(env=...)) and command execution
(RunCommandOpts(envs=...)), independent of entrypoint environment inheritance,
so Phase 2 test hooks (§18.6) run.

**Error handling:** Pool exhaustion uses exponential backoff (up to 2 retries).
Timeout is sandbox.yaml timeout: 300 (server reclaims after 5 minutes).
SIGTERM/SIGINT invokes teardown_sandbox; finally guarantees destruction.

<a id="186-phase-2-結合テストの標準化"></a>

### 18.6 Phase 2: Integration test standardization

**Temporary SQLite path (tests/conftest.py):**
_sandbox_aware_sqlite autouse fixture sets SQLITE_DB_PATH to a temporary
directory only when OPENSANDBOX=1.

```python
@pytest.fixture(autouse=True)
def _sandbox_aware_sqlite(tmp_path, monkeypatch, sandbox_aware_sqlite_env):
    if os.environ.get("OPENSANDBOX") == "1":
        monkeypatch.setenv("SQLITE_DB_PATH", str(tmp_path / "test.db"))
```

- SQLite stores memories and internal graph in one file (Settings.sqlite_db_path);
  set only SQLITE_DB_PATH. SQLITE_GRAPH_PATH does not exist and would be a no-op.
- tests/unit/conftest.py::clean_env skips removing sqlite_db_path when
  OPENSANDBOX=1, preserving path isolation regardless of autouse fixture order.

**DB connections (integration):**
Sandbox connects to Devcontainer DBs through host.docker.internal (Docker
bridge gateway). Devcontainer already exposes host ports: Postgres 5435:5432,
Neo4j 7474 and 7687, Redis 6379. build_profile_env() sets TEST_DB_*,
TEST_NEO4J_* and TEST_REDIS_URL, the only connection variables tests read.

**Test safety boundary (tests/safety.py):**
tests/conftest.py activates the boundary before any test module or product code
reads the environment. If it cannot be established, pytest does not start.

| Layer | Contract |
| --- | --- |
| OS isolation | Every test under tests/integration/ stops before it starts unless loopback is the only active interface in the network namespace. This is read from the kernel, not from an environment variable. |
| Credentials | Read only TEST_DB_{HOST,PORT,NAME,USER,PASSWORD}, TEST_NEO4J_{URI,USER,PASSWORD} and TEST_REDIS_URL, with no fallback or default. Remove every Settings variable, libpq PG* and DATABASE_URL from the process, and disable .env. Reject a test password that equals a product one. |
| Destination | Before creating a client, accept only loopback, an absolute UNIX socket directory, or host.docker.internal when OPENSANDBOX=1. Accept only *_test databases, bolt:// and redis:// with a non-zero DB. |
| Network | The standard Python socket wrapper validates or converts hostname destinations before the C resolver; the audit hook also rejects explicit DNS lookups and unapproved resolved addresses. Known DB ports on loopback need an approved target, because they may be tunnels. |
| Database identity | Every pooled connection, and again immediately before TRUNCATE, must have the admin-owned marker comment and a restricted role: no superuser-like attribute, no pg_* membership, not the database owner, no CONNECT on other databases. |

- Missing TEST_* settings skip with NOT_RUN. An unverified or unreachable
  PostgreSQL target fails with BLOCKED. Neither counts as a pass.
- Messages name variables and reasons, never values.
- Neo4j and Redis have no disposable-database marker, so fixtures expose only a
  connectivity probe without write access. Supabase has no integration target.
- The Python socket wrapper and audit hook are not network isolation: native
  code, direct `_socket` use and non-Python subprocesses can bypass them. OS
  isolation is the layer that stops those paths; integration tests still require
  a loopback-only namespace.
- A loopback-only namespace still shares mounted UNIX sockets. Do not mount
  docker.sock or a host database socket into the test environment.

Run without external backends, or with a disposable PostgreSQL container that has
no network of its own and shares its namespace with the test container:

```bash
unshare -rn sh -c 'ip link set lo up && uv run --no-sync pytest tests/integration/ -v'

docker run --network none --name <test-db> ...        # docker/postgres/ image and init files
docker run --network container:<test-db> ...          # TEST_DB_HOST=127.0.0.1, TEST_DB_PORT=5432
```

The OpenSandbox integration profile has a routed interface, and its egress policy
cannot be confirmed from inside. Integration tests are therefore BLOCKED there
until that boundary has been verified and the contract extended.

**Test DB isolation (docker/postgres/):**
Use context_store_test to avoid contaminating development context_store.
Static init.sql cannot read TEST_DB_NAME; it only creates extensions.
Delegate DB creation and schema application to docker/postgres/zz-apply-schema.sh
(the zz- prefix makes it run last during initialization).

```bash
# Excerpt from zz-apply-schema.sh
apply_schema "${POSTGRES_DB:-context_store}"
provision_test_database   # database, restricted role, schema, marker comment
```

- Initialization scripts run only on an empty data volume. A volume created
  before the marker existed stays BLOCKED until it is provisioned again.
- Neo4j: Community Edition uses a single DB, so tests only probe connectivity.
- Redis: SELECT 1 (DB 1) isolates tests from development DB 0.

**Integration egress:** Allow only pypi.org, files.pythonhosted.org and
host.docker.internal; block other outbound traffic.

<a id="187-pnpm-移行"></a>

### 18.7 pnpm migration

Frontend package manager migrated from npm to pnpm:

- Removed frontend/package-lock.json and generated frontend/pnpm-lock.yaml
  with pnpm import.
- frontend/.npmrc sets shamefully-hoist=true for React/Vite compatibility.
- frontend/playwright.config.ts command changed from 'npm run dev' to 'pnpm dev'.
- No package.json script changes needed because pnpm runs npm scripts natively.

<a id="188-制約"></a>

### 18.8 Constraints

1. Execution isolation: do not run agent tests/lint in the human Devcontainer;
   use OpenSandbox.
2. Dependencies: backend uv only (not pip); frontend pnpm.
3. Statelessness: Lite containers hold no state; finally, signal handlers and
   server timeout ensure destruction.
4. Dependency separation: ChronosGraph does not depend on ChronosGate.
   Runner is standalone under scripts/.
5. Docker socket security: /var/run/docker.sock grants full Docker API access
   and risks host privilege escalation. Restrict to sandbox profile and
   127.0.0.1 binding; local development only, never production/shared environments.
6. Single DB host: all integration DB services must be reachable through one
   host (default host.docker.internal). Splitting hosts requires updating
   sandbox.yaml egress.allow (§18.6) and the matching runner policy.

**Related files:**

| File | Role |
| --- | --- |
| .devcontainer/opensandbox/lite.Dockerfile | Lite sandbox image |
| .devcontainer/opensandbox/sandbox.yaml | lite/integration profiles |
| docker-compose.yml (opensandbox service) | OpenSandbox server (sandbox profile) |
| docker/postgres/init.sql / zz-apply-schema.sh | Create context_store_test |
| scripts/sandbox_runner.py | Runner routing and lifecycle |
| tests/conftest.py / tests/unit/conftest.py | OPENSANDBOX-aware SQLite path |
| tests/unit/test_sandbox_runner.py / test_conftest_sandbox.py | Unit tests |
| pyproject.toml | opensandbox>=0.1.0 (dev dependency) |

---

<a id="19-agent-skills-distribution-agent-資産同期"></a>

## 19. Agent Skills Distribution (agent asset synchronization)

<a id="191-目的"></a>

### 19.1 Purpose

Replace manually copied, permanently context-consuming memory system prompts
with global Agent Skills loaded when needed. Repository-owned agent-assets/
is the single source of truth (SSOT). scripts/bootstrap.sh delegates to
the internal CLI scripts/sync_agent_assets.py to install, synchronize, verify
and roll back assets.

- Supported agents: claudecode / codex / opencode (only agents with
  established official global installation paths).
- Out of scope: distribution to Cursor CLI / Antigravity; automatic deletion
  or migration of user-managed assets (nondestructive detection and warnings
  are in scope); bundling agent assets into wheels or adding a dedicated
  installer CLI.
- Nondestructive contract: preserve existing instructions outside markers
  byte-for-byte and do not change other Skills.
- Each SKILL.md is the sole SSOT for detailed behavior. Recall retains its
  task-start, prior-work reference, potentially known error resolution and
  convention-decision triggers, project-scoped retrieval, visible results
  and grounding against current state. Save retains selective-mode
  completion and failure-to-success triggers, Semantic/Procedural formats,
  autonomous memory_save within authorized scope, and the 8,000-character
  session_flush trigger where local stdio exposes it and its use is authorized.
  Remote pilot permits only exposed, authorized save/search; do not emulate
  session_flush or all-mode ingestion. Refer to the Skills for detailed rules.
- The distribution layer does not change memory_save, memory_search or
  session_flush APIs or trigger semantics, CHRONOS_INGESTION_MODE meaning,
  turn-end ingestion payload or transport processing, storage/retrieval engine,
  or existing Cursor/Antigravity payload parsers.

### 19.2 Repository SSOT (agent-assets/)

```text
agent-assets/
├── minimal-instructions.md          # Render-token template
└── skills/
    ├── chronos-memory-recall/
    │   ├── SKILL.md
    │   └── .chronosgraph-managed    # Ownership sentinel
    └── chronos-memory-save/
        ├── SKILL.md
        └── .chronosgraph-managed
```

- The sentinel is exactly `owner=chronosgraph\nformat=1\n` (28 bytes).
  A format mismatch is a collision, not evidence of ownership.
- minimal-instructions.md retains render tokens `{{BUNDLE_SHA256}}`,
  `{{INGESTION_MODE}}`, and `{{SAVE_MODE_RULE}}`; replace all at synchronization.
  Never install unresolved tokens.
- Old system-prompt templates under docs/agent-prompts/ were removed.
  Only regression fixtures for legacy detection remain in
  tests/fixtures/agent_assets/; runtime does not read them.

<a id="193-対応-agent-と配置先"></a>

### 19.3 Supported agents and destinations

| Agent ID | Global Skills root | Global instructions | Approved instructions root |
| --- | --- | --- | --- |
| `claudecode` | `~/.claude/skills/` | `~/.claude/CLAUDE.md` | `~/.claude/` |
| `codex` | `~/.agents/skills/` | `${CODEX_HOME:-~/.codex}/AGENTS.md` | `${CODEX_HOME:-~/.codex}/` |
| `opencode` | `~/.config/opencode/skills/` | `~/.config/opencode/AGENTS.md` | `~/.config/opencode/` |

The adapter table in scripts/agent_assets/models.py is the sole definition
of destinations. Only Codex can override its instructions root with
CODEX_HOME; its Skills root is always ~/.agents/skills/. Do not distribute
fallback prompts/assets to unsupported agents. Add future adapters only
after official global paths and automated verification are established.

<a id="194-bundle-digest-と-managed-block-render"></a>

### 19.4 Bundle digest and managed block rendering

- Sort every regular file in the SSOT by ascending relative POSIX path.
  For each file, feed SHA-256 the following sequence: 8-byte big-endian path
  length, path bytes, 8-byte big-endian content length, content bytes.
  Symlinks and undefined file types within the SSOT are validation errors.
- Recompute the digest and expected block from SSOT every time; never use
  installed copies as input. The digest is solely for SSOT consistency,
  without an external compatibility contract.
- The rendered block records bundle SHA-256 and ingestion mode in its
  chronosgraph-bundle metadata comment. No render tokens may remain.
- SAVE_MODE_RULE has fixed text by mode:

```text
selective: In selective mode, load and follow `chronos-memory-save` when its save trigger applies.
all: In all mode, do not call `memory_save` or `session_flush`; turn-end ingestion owns saving.
```

<a id="195-所有境界"></a>

### 19.5 Ownership boundary

- Instructions ownership is limited to the range enclosed by
  `<!-- BEGIN CHRONOSGRAPH MANAGED: agent-memory -->` and
  `<!-- END CHRONOSGRAPH MANAGED: agent-memory -->`. Allow zero pairs
  (creation) or one pair only; reject duplicates, missing counterpart or
  reversed order before writes. Always construct new target bytes as
  prefix + rendered block + suffix.
- Own a Skill only when its same-named directory contains a regular file
  with the exact sentinel. Create if absent; reject missing, nonregular
  or mismatched sentinel as collision.
- Snapshot unowned entries beneath the Skills root, including other
  user-managed Skills, by relative path, lstat type and fingerprint
  (content SHA-256 for regular files, link-target bytes for symlinks,
  structural existence for directories). Require equality before/after
  apply. Unsupported special files are preflight collisions. Preserve
  non-SSOT entries inside owned Skills by staging replication; these are
  outside snapshot verification (§19.8).

<a id="196-preflightwrite-前に全対象を検証し部分更新を許さない"></a>

### 19.6 Preflight (validate all targets before writes; no partial updates)

1. **Instructions symlinks:** Existing parent-directory symlink, broken
   link, cyclic link (ELOOP), target outside approved root or nonregular
   target are all preflight errors. For an in-root leaf symlink, preserve
   the symlink itself and update its resolved regular file. Shared
   instructions symlinks are unsupported in the initial implementation
   and are collisions. Any future shared-root support requires explicit
   opt-in and an approved root.
2. **Legacy prompt detection:** Match stable heading, versioned byte length
   and SHA-256 fingerprint in memory; never output prompt text.
   - selective: warn to manually remove legacy Save/Recall and continue.
   - all: legacy Save causes preflight collision before any write or
     hook setup; Recall only warns. A selective-to-all switch with legacy
     Save present must be rejected and may proceed only after manual
     removal and rerun.
3. **OpenCode all-mode hook configuration:** Existing opencode.jsonc or
   oh-my-opencode.jsonc is a collision (strict JSON writer never rewrites
   it). If opencode.json is absent, create minimal plugin-only JSON;
   otherwise append @yohi/opencode-plugin-chronos-turn-end exactly once
   to plugin array, preserving other keys.

If even one target fails (duplicate marker, corrupt SSOT, collision, etc.),
exit without changing any target.

<a id="197-opencode-all-モードの-registry-前提条件production-のみ"></a>

### 19.7 OpenCode all-mode registry prerequisites (production only)

- Require user-owned ~/.npmrc with @yohi:registry=https://npm.pkg.github.com
  and nonempty //npm.pkg.github.com/:_authToken (environment references such
  as `${ENV_VAR}` allowed). Never create, rewrite, log or persist .npmrc,
  bunfig.toml or tokens.
- Read-only probe GitHub Packages metadata. Classify 401/403 as
  registry-probe-access, other network failures as registry-probe-network,
  invalid credentials as registry-probe-credential; reject preflight with
  PluginRegistryPrerequisiteError. Diagnostics must not contain token value,
  response body or credential path.
- Do not probe in dry-run (intentional exception for offline dry-run;
  network I/O is not part of target-state verification).
- Current credential source is only ~/.npmrc. Bun-specific bunfig.toml
  precedence resolution remains a future extension.

<a id="198-transactionproduction-apply"></a>

### 19.8 Transaction (production apply)

Order: create journal (private temporary directory) → revalidate preflight
state (TOCTOU defense) → apply Skills/instructions → hook artifacts
(wrapper/opencode.json) → post-write verification → commit.

- **Wrapper:** Only for all mode when canonical agent set includes
  claudecode or codex, create scripts/chronos-turn-hook.sh (Windows .cmd).
  Require managed marker on line 2
  (`# chronosgraph-managed: turn-hook-wrapper format=1`, Windows `rem ...`);
  existing same-named unmarked wrapper is a hook collision. Invoke
  scripts/agent_turn_hook.py through local .venv, then uv, then python.
  Do not modify agent_turn_hook.py itself.
- **Skill:** Replicate the existing target according to snapshot into
  staging under target parent; replace only SKILL.md and
  .chronosgraph-managed from SSOT, then atomic swap.
- **Instructions:** Write a temporary file in the same directory preserving
  permissions; atomic replace. Create if absent.
- After journal creation, run rollback once on any exception and report
  ApplyError. build_bundle/preflight failures occur before journal creation
  and do not roll back.
- Rollback in reverse order; restore only owned paths whose current state
  matches the preflight snapshot condition. Leave externally modified paths
  untouched, retain backup artifact and report. Remove newly created paths
  only when confirmed created by this transaction. Report rollback failure
  as a separate category and exit nonzero.
- bootstrap uses set -e, so helper failure prevents displaying
  "Bootstrap complete!".

### 19.9 Post-write verification

- Recompute SSOT bundle digest and compare against preflight value; do not
  trust the preflight digest alone.
- Every target: Skill bytes equal SSOT and unowned snapshot matches;
  instructions equal expected bytes, including preservation outside markers.

### 19.10 Dry-run

- Use same parsing, validation, rendering and comparison as production;
  output bundle digest and per-target create/update/unchanged/diagnostics.
- No filesystem writes, including staging, temp files or directories.
  Preflight states rejected in production also exit nonzero in dry-run;
  §19.7 registry probe is the only exception.

<a id="1911-内部-cli-契約"></a>

### 19.11 Internal CLI contract

```bash
# Only CSV entry point: emit one canonical Agent ID per line
uv run python scripts/sync_agent_assets.py canonicalize --agents "opencode,claudecode,codex,opencode"

# sync accepts repeated --agent only (no CSV splitting)
uv run python scripts/sync_agent_assets.py sync \
  --repo-root . --mode production --ingestion-mode all \
  --agent claudecode --agent opencode
```

- --agents is required exactly once. Reject empty value/element and unknown
  IDs (including substrings such as notcodex). Normalize canonical order
  and deduplicate; no implicit environment fallback or substring matching.
- bootstrap runs canonicalize once before any filesystem side effect,
  including dependency installation, .env creation and MCP configuration.
  The resulting canonical set is the sole input for dry-run display and
  helper invocation. Hooks use exact membership of that set.
- Synchronize both Skills and managed block for every selected agent in
  selective and all modes. In all mode, synchronize only hook artifacts
  of agents in the same canonical set and same transaction.
- --source=local|remote selects the local MCP server launch method, not
  managed HTTP. Agent assets always come from agent-assets/ in the
  bootstrap's own checkout or release tarball, independent of --source.
  --agents is mandatory even with --non-interactive; no implicit selection.
- Error/warning output is restricted to agent ID, path, phase, action,
  mismatch category, digest and recovery-artifact identifier. Never output
  instruction text, other Skill text, prompt text or credentials.
  Preflight rejection exits 2; apply/rollback failure exits 1.

<a id="1912-コンポーネント構成"></a>

### 19.12 Components

| File | Role |
| --- | --- |
| agent-assets/ | Agent asset SSOT (§19.2) |
| scripts/sync_agent_assets.py | Internal CLI entry point (canonicalize / sync) |
| scripts/agent_assets/models.py | Agent IDs, modes, adapters, plans and parse_agent_csv |
| scripts/agent_assets/bundle.py | SSOT validation, digest and block rendering |
| scripts/agent_assets/preflight.py | Marker parsing, legacy detection, plan generation |
| scripts/agent_assets/preflight_files.py | Instructions symlink containment, Skill ownership and snapshot |
| scripts/agent_assets/hooks.py | Wrapper/OpenCode plugin plan and registry probe |
| scripts/agent_assets/transaction.py | Apply/verify/rollback facade |
| scripts/agent_assets/transaction_*.py | Staging, journal, rollback and post-write verification |
| scripts/agent_assets/cli.py | CLI boundary, deterministic plan and redacted diagnostics |
| scripts/bootstrap.sh | Single --agents parse and helper delegation |

Each new Python module must remain at most 250 pure lines. Runtime
dependencies are limited to the standard library and existing pyyaml
(used only for SKILL.md frontmatter validation).

<a id="1913-テスト"></a>

### 19.13 Tests

- Unit: tests/unit/test_agent_asset_sources.py (SSOT structure, frontmatter,
  sentinel); tests/unit/test_sync_agent_assets.py (parser, digest, markers,
  ownership, symlinks, legacy, transaction, diagnostics);
  tests/unit/test_bootstrap_agent_assets.py (CLI contract, delegation,
  dry-run, suppression of completion message);
  tests/unit/test_bootstrap_messages.py (regression for removed legacy guidance).
- Integration: tests/integration/test_sync_agent_assets.py (end-to-end,
  rollback and symlink classification in temporary HOME);
  tests/integration/test_opencode_turn_end_plugin.cjs (session.idle to
  scripts/agent_turn_hook.py plugin contract).
- Mandatory regression matrix: missing/malformed SSOT template, Skill layout,
  sentinel and render token; clean install for all three agents; no-op
  re-sync with identical SSOT; preserve instructions outside markers and
  other Skills; update only owned scope on SSOT changes; mode switch; no
  partial update on multi-agent preflight failure; I/O, post-write
  verification, hook setup and rollback failures; in-root/shared/root-external/
  broken/cyclic/parent symlinks; legacy Save/Recall mode guard; filesystem
  snapshot before/after dry-run; OpenCode session.idle plugin dispatch.
  Also manually QA clean install, re-sync, mode switch and hook artifacts
  for 3 agents × 2 ingestion modes in temporary HOME.
- Fixtures: tests/fixtures/agent_assets/legacy-save-v1.md and
  legacy-recall-v1.md (pinned legacy fingerprint inputs).

<a id="1914-要求トレーサビリティとリスク対応"></a>

### 19.14 Requirements traceability and risk mitigation

This section consolidates requirements, acceptance criteria and major
mitigations from the former design (removed
2026-08-27-agent-skills-distribution-design). The original
REQUIREMENTS_2026-08-14.md is not in this repository; the descriptions
summarize its intent.

<a id="要求functional-requirements"></a>

#### Functional requirements

| Requirement | SPEC coverage | Description |
| --- | --- | --- |
| R1 / R4 / R14 | §19.1, §19.2 | Two memory Skills are sole SSOT for detailed behavior; remove old system prompts |
| R2 | §19.3 | Install in global Skills roots of Claude Code, Codex, OpenCode |
| R3 | §19.2, §19.4 | Always-loaded block limited to Skill routing and mode guard |
| R5 / R6 | §19.1, §19.4 | Preserve Recall/Save behavior and ingestion mode meaning |
| R7 / R8 | §19.11, §19.12 | Complete installed state through bootstrap |
| R9 | §19.5, §19.6, §19.8 | Marker, owned-directory and symlink boundaries; unowned snapshot verification |
| R10 / R13 | §19.2, §19.4, §19.9 | Resynchronize from repository SSOT with digest comparison |
| R11 | §19.8, §19.9, §19.10 | Existence, digest, transactional rollback and nondestructiveness as completion conditions |
| R12 | §19.3, §19.11 | Allow only three officially supported agents |
| R15 | §19.2 (README / docs/agent-setup-protocol.md updated) | Remove old references from README, AGENTS, protocol, bootstrap |
| R16 | §19.10, §19.13 | No temporary files in dry-run; filesystem snapshot test |

<a id="受入基準acceptance-criteria"></a>

#### Acceptance criteria

| Criterion | SPEC coverage | Description |
| --- | --- | --- |
| AC1 / AC2 | §19.2, §19.11, §19.12 | Automated installation without manual copy; minimal instructions |
| AC3 / AC4 / AC5 | §19.1, §19.4, §19.11 | Preserve Recall in both modes, selective Save, all-mode hook |
| AC6 / AC7 | §19.5, §19.6, §19.8 | Snapshot verification for instructions outside markers and other Skills |
| AC8 / AC9 | §19.6–§19.9, §19.11 | Digest re-sync and verification before setup completion |
| AC10 | §19.10, §19.13 | No dry-run writes; filesystem snapshot test |
| AC11 / AC12 | §19.2, README | Remove old guidance and old prompt sources; read-only detection of existing copies |
| AC13 | §19.1, §19.11 | No fallback for unsupported agents |
| AC14 | §19.1, §19.2, §19.13 | Prevent regression of memory API, trigger semantics, ingestion mode |
| AC15 | §19.11, §19.13 | Strict single --agents parse, shared canonical set, validation before side effects |
| AC16 | §19.5, §19.6, §19.13 | Canonical path root containment; reject shared symlink collision |
| AC17 | §19.8, §19.9, §19.13 | Transactional rollback including post-write/hook failure and rollback failure |
| AC18 | §19.2, §19.6, §19.13 | Legacy warning, selective/all coexistence guard, upgrade integration |

<a id="主要リスクと緩和策"></a>

#### Major risks and mitigations

| Risk | Mitigation |
| --- | --- |
| Overwrite user-managed same-named Skill | Missing sentinel is a preflight collision (§19.5) |
| Replace user text due to malformed markers | Reject duplicate, missing counterpart or nested markers before writes (§19.5) |
| Partial multi-agent synchronization failure | All-target preflight, staged apply, rollback of ChronosGraph-owned parts (§19.6, §19.8) |
| Modify unowned area through instructions symlink outside root | Canonical containment, shared-root opt-in, preflight collision (§19.6) |
| Partial update from post-write or all-hook failure | Transaction journal including hook artifacts, reverse rollback, rollback failure reporting (§19.8) |
| Old Save rules fire on mode switch | Update block and Skill description mode guards (§19.4) |
| Legacy Save and all-mode managed block coexist and agent saves directly | Read-only detection, warning, all-mode preflight collision, rerun after manual migration (§19.6) |
| Missed SSOT update | Recompare target/current-source SHA-256 at completion (§19.9) |
| Hidden dry-run side effects | No write APIs including staging; filesystem snapshot test (§19.10, §19.13) |
| Uncertain future agent installation layout | No adapter until official global paths and verification are established (§19.3) |

---

<a id="参考文献"></a>

## References

- [sui-memory](https://zenn.dev/noprogllama/articles/7c24b2c2410213) — Local long-term memory with SQLite, FTS5 and Ruri v3.
- [engram](https://zenn.dev/kimmaru/articles/3dbd92dea9ede8) — MCP server implementation of sui-memory.
- [MAGMA](https://arxiv.org/html/2601.03236v1) — Multi-Graph based Agentic Memory Architecture.
- [MCP specification](https://modelcontextprotocol.io/) — Model Context Protocol.
- [CrewAI Memory](https://docs.crewai.com/en/concepts/memory) — Composite scoring reference implementation.
- AI agent long-term memory and reinforcement-learning plugin development — cognitive architecture, composite scoring and RL.
- [LayerX ccgate (Zenn)](https://zenn.dev/layerx/articles/20260428-ccgate) — Basis for server-defined prompts and permission-hook concepts.
- [tak848/ccgate (GitHub)](https://github.com/tak848/ccgate) — ccgate reference implementation.
