# ChronosGraph — Technical Specification

This is the normative specification. Human onboarding starts at [README.md](README.md);
agent behavior is defined in [AGENTS.md](AGENTS.md). Configuration reference:
[docs/configuration.md](docs/configuration.md). The dedicated remote contract is
[docs/remote-mcp.md](docs/remote-mcp.md).

**Language migration status:** English is canonical under the
[yohi documentation standard](https://github.com/yohi/.github/blob/926a5360f38a9daf9bcb59cfb60c5cf2a178428d/docs/documentation-architecture.md).
Existing detailed Japanese sections remain normative until translated without
semantic loss. This is one specification; there is no separate localized SPEC.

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

#### Vector Search (pgvector)

- HNSW approximate nearest-neighbor search using cosine similarity.
- Threshold: `similarity ≥ 0.70`.
- Only active memories (`archived_at IS NULL`).

#### Keyword Search (PostgreSQL FTS)

- Japanese full-text search with pg_bigm or pgroonga.
- Effective for proper nouns, code snippets and error messages.

#### Graph Traversal (Neo4j)

- Seed nodes: selected from top vector-search results.
- Edge-type filter: according to the strategy determined by Query Analyzer.
- Depth: `SearchStrategy.graph_depth` (default 2).

These describe the retrieval design; the exposed dedicated traversal API
limitations are documented in §7.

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
process holds it, skip immediately to avoid unnecessary DB access.

**Mandatory stale-lock recovery:**
Using filelock alone may leave a stale lock file after a process is forcibly
terminated (e.g. SIGKILL), depending on the filesystem/environment, risking
permanent cleanup starvation. Provide a dedicated lock manager such as
`StaleAwareFileLock` wrapping filelock. Before acquiring, check mtime; when
older than the configured expiration (e.g. 10 minutes,
`STALE_LOCK_TIMEOUT_SECONDS`), support safe removal/reacquisition assuming
the previous process crashed. Prevent TOCTOU races when multiple processes
detect/remove/reacquire a stale lock:

1. Handle `FileNotFoundError` during removal safely (continue if another
   process already removed it).
2. Account for another process acquiring between removal and
   `filelock.acquire()`: revalidate mtime or created file after acquisition
   to confirm the acquired lock is new and legitimate, or immediately rely on
   filelock's atomic acquire after deletion.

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
| `memory_type` | str? | No | None | Memory-type filter (currently ignored) |
| `top_k` | int | No | 10 | Result count |
| `max_tokens` | int? | No | None | Maximum result tokens |

Weight vector, keyword and graph search based on query intent; fuse with RRF
and temporal decay.

**Current limitation (#377):** `memory_type` is accepted for API compatibility
but is not connected to a RetrievalPipeline filter. A supplied value triggers
a WARNING and does not affect results.

#### `memory_search_graph` — Graph traversal search

| Argument | Type | Required | Default | Description |
| --- | --- | --- | --- | --- |
| `query` | str | Yes | — | Query to locate seed memories |
| `edge_types` | list[str]? | No | None | Requested edge types |
| `depth` | int | No | 2 | Requested traversal depth |
| `project` | str? | No | None | Project filter; runtime requires project |

The intended dedicated traversal follows memory relationships and returns
relationship information.

**Current limitation (#378):** `GRAPH_ENABLED=true` is required. The dedicated
path passing `edge_types` and `depth` to GraphTraversal is unimplemented.
Non-default supplied filters produce a WARNING and fall back to standard
hybrid search with `top_k=5`. Do not claim the requested traversal occurred.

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
| Neo4j | Skip graph search and continue with vector and keyword retrieval |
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
    async def vector_search(self, embedding: list[float], top_k: int) -> list[ScoredMemory]: ...
    async def keyword_search(self, query: str, top_k: int) -> list[ScoredMemory]: ...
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

#### キャッシュ無効化ルール

キャッシュキー命名規則:

- 検索結果: `search:{project}:{query_hash}`
- 個別記憶: `memory:{memory_id}`
- 統計情報: `stats:{project}`

データ変更時の無効化マッピング:

| 操作 | 無効化対象 |
|---|---|
| `save_memory` | `search:{project}:*`（プレフィックス一括）、`stats:{project}` |
| `update_memory` | `memory:{id}`、`search:{project}:*`、`stats:{project}` |
| `delete_memory` | `memory:{id}`、`search:{project}:*`、`stats:{project}` |
| `memory_prune` | 全キャッシュをクリア |

**プロセス間キャッシュの一貫性（SQLite + InMemoryCacheAdapter）:**
複数のエージェント（プロセス）が同一の SQLite DB を共有する場合、単一プロセス内のキャッシュでは他プロセスの更新を検知できず、古いデータ（Stale Cache）を返すリスクがある。
これを防ぐため、`StorageFactory` 内で `SQLiteCacheCoherenceChecker`（または同等の監視コンポーネント）を用いて、DB の `system_metadata` テーブルの `key = 'last_cache_update'` の `updated_at` をポーリングする。
パフォーマンス劣化を防ぐため、ポーリングは `get` の呼び出し毎ではなく、設定可能な一定間隔（例: `CACHE_COHERENCE_POLL_INTERVAL_SECONDS` = 5秒）でのみ実行する。インメモリの最終更新時刻より DB 側の時刻が新しいことが検知された場合は、`CacheAdapter.clear()` を呼び出してインメモリキャッシュを一括クリアする。

`invalidate_prefix(prefix)` の Redis 実装は `KEYS` を使わず、`SCAN` + batched `DELETE` を用いる。
疑似コード:

```python
cursor = 0
while True:
    cursor, keys = await redis.scan(cursor, match=f"{prefix}*", count=100)
    if keys:
        await redis.delete(*keys)
    if cursor == 0:
        break
```

InMemory 実装はプレフィックス一致での安全なループ削除を行い、意味論を揃える。
同時に、キーが膨大になった場合にイベントループをブロックせず、かつ `asyncio.Lock` の競合を長期化させないため、以下のいずれかのアプローチを必須とする:
(a) ロックの一時解放・再取得（ロック取得 → 最大N件のキーを取得・削除 → ロック解放 → `await asyncio.sleep(0.001)` で他タスクへ制御を譲り、再度ロック取得のループを繰り返す）。
(b) スナップショットベースの削除（ロックを短時間保持して削除対象キーのリストをスナップショットとして抽出し、ロックを解放した後に各対象キーを安全に削除する）。
※ `asyncio.Lock` でのロック中における `await asyncio.sleep(0)` 単体による制御委譲は、他タスクが同じロックを待っている場合に飢餓状態（Starvation）を引き起こすため不十分であり、必ず上記いずれかのロック管理手段と組み合わせて実装すること。

### 8.4 初期実装

**フルモード（PostgreSQL + Neo4j + Redis）:**

- `PostgresStorageAdapter` — asyncpg ベース
- `Neo4jGraphAdapter` — neo4j-python-driver (async) ベース
- `RedisCacheAdapter` — redis-py (async) ベース

**ライトウェイトモード（SQLite、ゼロコンフィグ）:**

- `SQLiteStorageAdapter` — `sqlite-vec`（ベクトル検索）+ `FTS5`（全文検索）、単一ファイルで完結
- `SQLiteGraphAdapter` — 同一 SQLite DB 内の `memory_edges` 結合テーブル + 再帰的 CTE によるグラフトラバーサル
- `InMemoryCacheAdapter` — Python `dict` + `asyncio.Lock` による TTL 付きインメモリキャッシュ

ライトウェイトモードは `pip install` のみで動作し、Docker / 外部サービスを必要としない。
`STORAGE_BACKEND` 環境変数で切り替える（デフォルト: `sqlite`）。

#### SQLite 初期化 PRAGMA

`SQLiteStorageAdapter` / `SQLiteGraphAdapter` は、接続確立直後に以下の PRAGMA を強制実行する:

```sql
PRAGMA journal_mode=WAL;          -- 読み取り/書き込みの並行実行を許可
PRAGMA busy_timeout=5000;          -- ロック競合時に最大5秒まで自動リトライ
PRAGMA foreign_keys=ON;            -- memory_edges の参照整合性を強制
PRAGMA synchronous=NORMAL;         -- WAL モードでは NORMAL で十分な耐久性
```

> **設計根拠**: 複数のエージェント（Claude Code + Gemini CLI 等）が同一 SQLite ファイルに
> 同時接続する運用が想定される。デフォルトの rollback journal モードでは `SQLITE_BUSY` エラーが
> 頻発するため、WAL モードへの切り替えは事実上必須。
> 
> **運用上の注意 (WAL 補助ファイル)**: WAL モードでは `memories.db-wal` と `memories.db-shm` が併せて生成される。
> 初期化ログや README では、この補助ファイルの存在と同一ディレクトリへの書き込み権限が必要であることを明示する。
> 
> **注意 (ファイルシステム制約)**: SQLite の WAL モードは同一マシン上のアクセスには対応しますが、NFS や CIFS などのネットワークファイルシステム上では正しく動作しません。
> 
> **保守運用**: 長時間運用で WAL が肥大化した場合に備え、Lifecycle Manager などのイベント駆動ジョブにて定期的に `PRAGMA wal_checkpoint(PASSIVE)` を実行する。ただし PASSIVE は非ブロッキングにチェックポイント処理を試行するものの即時の WAL ファイル縮小（truncation）を保証しない。
> **WAL肥大化の自動フェイルセーフ**: `PRAGMA wal_checkpoint(PASSIVE)` が継続的に失敗し、かつ WAL ファイルの物理サイズが閾値を超過した場合は、システムのIOパフォーマンス低下を防ぐため、警告ログ（`WARNING` または `ERROR` レベル）を出力した上で、**システムが自動的に**ロック競合のリスクを承知で `PRAGMA wal_checkpoint(TRUNCATE)` を試行する（または次回の安全な起動時まで待機する）自動リカバリ機構を実装すること。
> 判定ロジックは該当ジョブのステータス保持箇所に追加し、テスト用に環境変数やアプリケーションの Settings オブジェクトから以下のパラメータ（設定キーとデフォルト値）を注入・参照できるように構成すること。これらのパラメータは Lifecycle Manager ジョブのステータスおよび判定ロジックにて利用され、テスト時にも書き換え可能でなければならない:
> - `WAL_TRUNCATE_SIZE_BYTES` (デフォルト: 104857600 バイト / 100MB): 自動 TRUNCATE をトリガーする WAL ファイルの最大サイズ閾値
> - `WAL_PASSIVE_FAIL_CONSECUTIVE_THRESHOLD` (デフォルト: 3): 連続して PASSIVE チェックポイントに失敗した回数の閾値
> - `WAL_PASSIVE_FAIL_WINDOW_SECONDS` (デフォルト: 600 秒 / 10分): 失敗回数をカウントする時間枠（スライディングウィンドウの秒数）
> - `WAL_PASSIVE_FAIL_WINDOW_COUNT_THRESHOLD` (デフォルト: 5): 指定時間枠内（例: 10分間）でのチェックポイント失敗回数の閾値
> 
> **セキュリティ制約 (パーミッション)**: 記憶データ（会話ログ等）を含むため、DB ファイル（`~/.context-store/memories.db`）の作成時にパーミッションを `0600`（所有者のみ読み書き可）に設定することを必須とします。

#### SQLiteGraphAdapter のスキーマ

```sql
-- 実際の設定は src/context_store/storage/migrations/sqlite/*.sql を参照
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

トラバーサルは再帰的 CTE で実装（外部グラフ DB 不要）:

```sql
WITH RECURSIVE graph AS (
    SELECT to_id, edge_type, 1 AS depth
    FROM memory_edges WHERE from_id = ?
    UNION ALL
    SELECT e.to_id, e.edge_type, g.depth + 1
    FROM graph g JOIN memory_edges e ON g.to_id = e.from_id
    WHERE g.depth < ?  -- デフォルト: 2, ハードリミット: 5
)
SELECT DISTINCT to_id, edge_type, depth FROM graph;
```

設定ローダー（`config.py` 等の環境変数を読み込むモジュール）によって、環境変数 `GRAPH_MAX_LOGICAL_DEPTH` は `graph_max_logical_depth` に、`GRAPH_MAX_PHYSICAL_HOPS` は `graph_max_physical_hops` にマッピングされます。これらのロールとデフォルト値は以下の通りです。

| パラメータ | デフォルト値 | 役割・説明 |
|---|---|---|
| `max_depth` | 2 | クライアントからの要求によるトラバーサルの深さのデフォルト値。 |
| `graph_max_logical_depth` | 5 | クライアントが指定できる最大論理深さ（クライアント向けの制限。これを超える値は強制的に制限される）。 |
| `graph_max_physical_hops` | 50 | 透過的・SUPERSEDES解決時の無限ループを防止するための内部的な最大物理ホップ数制限。 |

> **特記事項 (`SUPERSEDES` チェーンの解決)**:
> Deduplicator による Append-only 置換で形成される `SUPERSEDES` エッジは新旧情報の論理的な同一性を示すため、この種のトラバーサルは論理的な「深さ」とみなさないこと。再帰的CTEやトラバーサルロジック内において、`SUPERSEDES` を辿る操作は `depth` のカウントを加算させない（透過的に最新ノードへ解決する）よう実装し、更新頻度の高いノードがハードリミットにより最新版へ到達できなくなる問題を回避する。
> ※ この透過解決を実装する際は、サイクル（閉路）発生時の無限ループ再帰を防止するため、訪問済みノードセット（`visited_supersedes_ids`）を保持して再訪時は打ち切るか、または物理的な最大ホップ数（例: 最大50ホップ。`graph_max_physical_hops`）のサブ上限を設ける設計を必須とする。また、制限に到達した場合はサイレントフェイルとせず、Pythonの `logging` モジュールを使用して明確な警告ログ（例: `logging.warning(f"Physical hops limit ({Settings.graph_max_physical_hops}) reached while resolving SUPERSEDES chain for node {node_id}. Returning last reachable node (may not be the latest active version).")`）を出力すること。Phase 5 / Phase 9 のテスト要件として以下の3ケースを必ず含めること: (1) Long SUPERSEDES chain: 同じメモリへの10回のSUPERSEDESチェーンを作成し、depth=2のトラバーサルが常に最新のActiveノードに到達することを検証、(2) Mixed-traversal: SUPERSEDESとSEMANTICALLY_RELATED等の他のエッジを混在させ、論理深さがSUPERSEDES以外のエッジでのみカウントされることを検証、(3) Hard-limit validation: SUPERSEDESを除外した論理深さが設定した論理ハードリミット（`graph_max_logical_depth`）を超えないこと、かつ物理深さのリミット（`graph_max_physical_hops`）により無限ループを防止し、警告ログが出力されることを検証。

> **サーキットブレーカー（CPU時間枯渇対策）**:
> 密なグラフにおける再帰的CTEの実行は、物理ホップ数の制限（`graph_max_physical_hops`）を満たしていても計算量が爆発し、CPU時間を枯渇させるリスクがあります。このため、SQLiteGraphAdapter におけるトラバーサルクエリ実行時には、明示的なクエリタイムアウトを導入してください。タイムアウト値は環境変数または設定ファイルから取得可能な `GRAPH_TRAVERSAL_TIMEOUT_SECONDS`（例: 1〜2秒）を使用します。
> 
> **注意**: `aiosqlite` を用いた場合、`asyncio.wait_for` によるタイムアウトでは Python 側のコルーチンがキャンセルされるだけで、バックグラウンドの SQLite スレッドでの CPU 消費は継続してしまいます。これを防ぐため、必ず `sqlite3.Connection.interrupt()` （プログレスハンドラ等を用いた経過時間の監視、または別タスクからの遅延呼び出し）を用いて SQLite 内部の実行を強制終了させる機構を実装してください。
> **【重要な副作用と実装要件（安全な SQLite Interrupt コンテキストマネージャ）】**: 非同期タスクから単純に `interrupt()` を呼び出すと、クエリ完了後のアイドル状態のコネクションに割り込みフラグが残り、**プール内の後続の無関係なクエリが `OperationalError: interrupted` でクラッシュする**という深刻な副作用があります。
> これを防ぐため、共通基盤として非同期コンテキストマネージャ（例: `SafeSqliteInterruptCtx`）を実装してください。このコンテキストマネージャは、「クエリが確実に実行中である期間」のみ割り込みフラグを有効化し、クエリ終了後やプール返却時には絶対に割り込みが波及しないよう厳密な状態管理を行わなければなりません。
> **実装における原子性要件**: タイマータスク内でのフラグチェックと `interrupt()` 呼び出しの間に `await` を挟んではなりません。asyncio は協調的マルチタスクであるため、`await` による制御の譲渡により、コンテキストマネージャの `__aexit__` がフラグを `False` に設定する隙が生まれます。
> 実装パターン例:
> 1. **単一ステップ実装**: フラグチェックと `interrupt()` を同期的に実行（`await` なし）
> 2. **asyncio.Lock ベース**: ロックを保持したままチェック→呼び出しを実行
> 3. **Task.cancel() ベース**: タイマーを `asyncio.Task` として管理し、コンテキスト終了時に `task.cancel()` で先制的にキャンセル
> タイムアウト発生時は例外として処理を中断するのではなく、到達済みの部分グラフを返すか、安全に空結果を返す Graceful Degradation を行うサーキットブレーカー機構の実装を必須とします。タイムアウト発生時は警告ログも出力してください。
> Neo4jGraphAdapter においても、同様に `GRAPH_TRAVERSAL_TIMEOUT_SECONDS` を利用し、トランザクションのタイムアウト（例: `tx.run(..., timeout=GRAPH_TRAVERSAL_TIMEOUT_SECONDS)`）を設定して、同様の Graceful Degradation を行ってください。

**SQLite のバックプレッシャー制御:**
aiosqlite を用いた非同期実行において、FastMCP 側で大量の並行リクエストが発生した場合、スレッド枯渇やメモリ上のタスク滞留を防ぐため、以下のバックプレッシャー機構を実装すること：

1.  **同時接続制限**: `SQLiteStorageAdapter` 初期化時に `asyncio.Semaphore(sqlite_max_concurrent_connections)` を設定し、セマフォ (`self._semaphore`) は並行 DB 操作のために `asyncio.wait_for` と `try/finally` を使用し て取得・解放する。
2.  **待ち行列数制限 (Bounded Queueing)**: 待機リクエスト数を制限する機構を実装する。キュー・ワーカーパターン (例: `request_queue` と `maxsize=sqlite_max_queued_requests`) や明示的なカウンタ (例: `SQLiteStorageAdapter._waiting_count` と `_waiting_lock`) のいずれかを使用し、`asyncio.Semaphore` の内部状態への依存を避けること。制限を超過した場合は即座に `StorageError(code="STORAGE_BUSY", recoverable=True)` を送出してフェイルファストさせること。
3.  **取得タイムアウトと確実な解放**:  
    - すべての DB 操作を `asyncio.wait_for(self._semaphore.acquire(), timeout=Settings.sqlite_acquire_timeout)` でラップすること。
    - セマフォの確実な解放を保証するため、`try/finally` ブロックまたは `async with` コンテキストマネージャを必ず使用すること。
    - セマフォ取得時の `TimeoutError` および、DB 操作中に発生したロック関連の `aiosqlite.OperationalError` (捕捉対象: `"database is locked"`, `"locked"`, `"busy"` を含むメッセージ、およびエラーコード `SQLITE_BUSY` (5), `SQLITE_LOCKED` (6), `SQLITE_BUSY_SNAPSHOT` (517)) は、一律で `StorageError(code="STORAGE_BUSY", recoverable=True)` に変換して送出し、MCP クライアントにリトライを促すこと。ロック無関係のエラーは再スローすること。

これにより、イベントループ内での無制限なコルーチン滞留を防止し、システム全体の応答性を維持する。実装には上記のように `request_queue` や `self._waiting_count` といった標準的なパブリック API のみを用いること。

**性能検証要件:**

- `memory_edges` に 10,000 件の現実的なエッジを投入した fixture を用意する
- depth=2 と depth=5 の再帰的 CTE トラバーサルについて、レイテンシとメモリ使用量を測定する
- from_id を複数パターン切り替えて tail percentile を取得する
- 結果は benchmark artifact として保存し、性能回帰の確認に使う

### 8.5 マイグレーションシステム

SQLファイルベースの軽量なマイグレーションシステムを備え、スキーマ変更を自動的に適用する。

- **MigrationRunner**: SQLite および PostgreSQL の両方に対応した非同期実行コア。
- **格納場所**: `src/context_store/storage/migrations/{sqlite,postgres}/*.sql`
- **バージョン管理**: `schema_migrations` テーブルに適用済みのバージョン（SQLファイル名）を記録。
- **ベースライン検知**: マイグレーション導入前の既存データベースを検知し、初期マイグレーションをスキップして現状を「適用済み」として記録する。
- **原子性の保証**: スキーマ変更とバージョン記録を同一トランザクション内（SQLite/PostgreSQL）で実行し、不整合を防止。
- **Supabase の例外**: `STORAGE_BACKEND=supabase` の場合、内蔵のランナーは使用せず、Supabase CLI を用いて `supabase/migrations/` 配下の SQL ファイルでスキーマがデプロイ・管理されます。

### 8.6 ストレージ選択ロジック

`config.py` の `STORAGE_BACKEND` / `CACHE_BACKEND` / `GRAPH_SYNC_MODE` に応じて、
ファクトリ関数が適切なアダプターインスタンスを返す:

| 設定値 | StorageAdapter | GraphAdapter | CacheAdapter |
|---|---|---|---|
| `sqlite` (デフォルト) | SQLiteStorageAdapter | `GRAPH_ENABLED=true` の場合 SQLiteGraphAdapter | `CACHE_BACKEND` に応じて InMemoryCacheAdapter または RedisCacheAdapter |
| `postgres` | PostgresStorageAdapter | `GRAPH_ENABLED=true` の場合 Neo4jGraphAdapter* | `CACHE_BACKEND` に応じて InMemoryCacheAdapter または RedisCacheAdapter |
| `supabase` | SupabaseStorageAdapter | `graph_sync_mode=async_outbox` かつ `GRAPH_ENABLED=true` の場合 Neo4jGraphAdapter*。それ以外は非対応・バリデーションエラー | `CACHE_BACKEND` に応じて InMemoryCacheAdapter または RedisCacheAdapter |

\* `GRAPH_ENABLED=false` の場合は GraphAdapter を None にする。Redis は `CACHE_BACKEND=redis` のときのみ使用し、接続失敗時の暗黙フォールバックは行わない。
\* `supabase` バックエンドは `graph_sync_mode=async_outbox` の場合のみグラフ機能（Neo4j Aura への非同期同期）をサポートします（同期の `sync` モードは Neo4j Bolt を HTTPS 経由でカプセル化できないため非対応）。

> **注意**: `sqlite` モードでも `GRAPH_ENABLED=false` の場合は GraphAdapter を None にする。`GRAPH_ENABLED=true` の場合のみ SQLiteGraphAdapter を使用する。

---

### 8.7 Supabase Storage Adapter 設計

`STORAGE_BACKEND=supabase` は、Supabase Data API (PostgREST) を HTTPS (port 443) 経由で利用するストレージアダプタである。Prisma Accelerate ベースの旧実装 (`storage-backend=prisma`) からの置き換えとして設計された。

**コンポーネント構成:**

```text
Application (Python 3.12+)
  └── SupabaseStorageAdapter (storage/supabase.py)
        |   - supabase-py v2.4+ AsyncClient
        |   - postgres_helpers 再利用
        | HTTPS (port 443)
        v
Supabase Project (managed PostgreSQL)
  +-- PostgREST (/rest/v1/memories, /rest/v1/rpc/*)
  +-- PostgreSQL + pgvector + pg_trgm
  +-- memories テーブル (vector(768))
```

**主要設計判断:**

| 決定 | 採用案 | 根拠 |
|---|---|---|
| クライアント初期化 | `classmethod .create(settings)` | Prisma 実装と一貫、factory が同期コードのまま |
| ベクトル検索 | Postgres RPC `vector_search` | PostgREST 経由で pgvector `<=>` 演算子を利用 |
| 起動時検証 | 薄い probe (初回呼出時に検知) | Supabase CLI で事前適用が前提 |
| アトミック increment | RPC `increment_memory_access_count` | HTTP RMW 競合の根本回避 |
| 入力順保持 | `dict[uuid -> Memory]` + 入力順走査 | Prisma 実装踏襲 |

**SQL 設計の要点:**

- `supabase/migrations/` でスキーマ管理 (Supabase CLI 規約 `YYYYMMDDHHMMSS_<description>.sql`)。
- `memories` テーブル: `vector(768)`, HNSW インデックス (`idx_memories_embedding_hnsw`), pg_trgm FTS。
- RPC `vector_search`: `1 - (m.embedding <=> query_embedding)` でコサイン類似度。`LANGUAGE sql STABLE`, `SECURITY INVOKER`, `SET search_path = public`。
- RPC `list_projects`: サーバサイド DISTINCT (PostgREST 単独では表現不可)。
- RPC `increment_memory_access_count`: PL/pgSQL でアトミック increment + 時刻更新。
- RPC `get_embedding_dimension`: 既存 embedding がない場合にスキーマ上の vector 次元を取得。

**エラーマッピング:**

| 条件 | StorageError コード | recoverable |
|---|---|---|
| PostgreSQL unique_violation (23505) | `DUPLICATE_CONTENT` | false |
| 不正入力 (22P02, 22023) | `INVALID_INPUT` | false |
| リソース未検出 (PGRST116) | `NOT_FOUND` | false |
| タイムアウト・504・503・ConnectionError | `STORAGE_TIMEOUT` | true |
| 413 Payload Too Large | `STORAGE_PAYLOAD_TOO_LARGE` | false (入力分割が必要) |

**実装上の重要な注意点:**

1. **UPDATE 列ホワイトリスト**: Prisma 実装と同じ許可セット。`content` 更新時は `content_hash` を再計算。
2. **カーソルページング**: `or_` で `(created_at, id)` 複合比較。日時は `isoformat(timespec=microseconds)` の完全表現が必要。
3. **`archived` セマンティクス**: `None=active only`, `True=archived only`, `False=両方`。
4. **`top_k` clamp**: `SUPABASE_MAX_TOP_K=200` で頭打ち。
5. **`keyword_search` ワイルドカード**: `%`/`_` を意図的にエスケープしない (Prisma 互換)。サニタイズは呼出側の責務。
6. **`count_by_filter`**: `head=True` で行データを返さず count のみ取得。
7. **機密情報保護**: `SUPABASE_KEY` を例外メッセージ・ログ・スタックトレースに含めない。
8. **次元検証**: `create()` で DB 実次元と `settings.embedding_dimension` を照合。不一致なら `StorageError(code=INVALID_STATE, recoverable=False)` で fail-fast。

## 9. Embedding Provider

### 9.1 Protocol

```python
class EmbeddingProvider(Protocol):
    async def embed(self, text: str) -> list[float]: ...
    async def embed_batch(self, texts: list[str]) -> list[list[float]]: ...
    @property
    def dimension(self) -> int: ...
```

**レートリミット対策:**
`memory_save_url` 等で巨大なMarkdown文書を取り込み、多数のチャンクに分割して `embed_batch` に渡した場合、OpenAI等の外部APIのレートリミット（TPM/RPM）やペイロードサイズ上限に抵触する可能性があります。
`EmbeddingProvider` の実装（特に外部通信を伴う `openai.py`、`litellm.py`、`custom_api.py`）においては、内部で固定サイズ（例: 100件ごと）のバッチページネーション処理を行い、透過的に複数回のリクエストへ分割するロジックを実装してください。この際、**`embed_batch` が返すベクトルの順序は、入力された `texts` の順序と完全に一致すること**を厳密に保証する必要があります。具体的には、入力時に各テキストへ元のインデックスを付与して追跡状態を維持し、分割リクエスト完了後に元のインデックス順に再構築（ソート）してから返すように実装してください。さらに `tenacity` ライブラリ等を用いて Exponential Backoff にジッター (Jitter) を加えたリトライ機構を組み込むことが必須です。具体的な制約として、最大試行回数（`stop_after_attempt` 等）または最大経過時間（`stop_after_delay` 等）を明示し、リトライ対象とする例外（HTTP 429 Rate Limit、ネットワークタイムアウト、5xx系のサーバーサイドエラー等）を厳密に列挙指定してください。また、リトライが発生した場合でも前述のインデックス追跡が失われず、最終的な順序が常に保持されることを確保してください。

#### ベクトル次元数の整合性チェック（フェイルファスト）

Embedding Provider の切り替え（例: OpenAI 1536次元 → ローカルモデル 768次元）により
ベクトル次元数が変更された場合、既存の DB スキーマとの不整合が発生する。
これを防ぐため、Orchestrator 初期化時にフェイルファストチェックを行う:

```python
stored_dim = await storage.get_vector_dimension()
current_dim = embedding_provider.dimension
if stored_dim is not None and stored_dim != current_dim:
    raise ConfigurationError(
        f"ベクトル次元数の不一致: DB={stored_dim}, Provider={current_dim}.\\n"
        f"現行バージョンでは自動マイグレーションはサポートされていません。\\n"
        f"以下のいずれかの方法でデッドロック状態を回避してください:\\n"
        f"1. 環境変数 SQLITE_DB_PATH や Postgres の DB 名を変更して別環境として開始する\\n"
        f"2. 既存データを退避する場合、付属の退避スクリプト (`python scripts/migrate_dimension.py`) を実行する\\n"
        f"3. 全データを初期化する場合、DBファイルの手動削除（SQLite）やスキーマの再構築（PostgreSQL）を行う"
    )
```

> **注意**: 既存ベクトルの自動マイグレーション（再埋め込み）は v2.1 ロードマップとして計画。
> v2.0 では不一致検知時の安全な停止（フェイルファスト）のみを実装する。

### 9.2 実装一覧

| プロバイダー | クラス | 設定値 |
|---|---|---|
| OpenAI API | `OpenAIEmbeddingProvider` | `EMBEDDING_PROVIDER=openai` |
| ローカルモデル | `LocalModelEmbeddingProvider` | `EMBEDDING_PROVIDER=local-model` |
| LiteLLM Proxy | `LiteLLMEmbeddingProvider` | `EMBEDDING_PROVIDER=litellm` |
| カスタム API | `CustomAPIEmbeddingProvider` | `EMBEDDING_PROVIDER=custom-api` |

ローカルモデルは `sentence-transformers` を使用。推奨モデル: `cl-nagoya/ruri-v3-310m`（日本語特化, 768 次元）。

---

## 10. RL 拡張ポイント

初期実装は行わない。Orchestrator に以下のフックインターフェースを配置し、
NoOp 実装をデフォルトとして注入する。

```python
class ActionLogger(Protocol):
    """エージェントの行動ログを記録（将来の RL 学習データ源）"""
    async def log_action(self, action: AgentAction) -> None: ...

class RewardSignal(Protocol):
    """報酬シグナルの収集"""
    async def record_reward(self, memory_id: str, signal: float, context: dict) -> None: ...

class PolicyHook(Protocol):
    """検索戦略の決定に介入するフック（将来のプランナー用）"""
    async def adjust_strategy(self, query: str, base_strategy: SearchStrategy) -> SearchStrategy: ...
```

---

## 11. プロジェクト構成

**💡 ChronosGate 分離について**: ツール実行前の安全評価 Gateway は ChronosGraph 本体から分離され、独立リポジトリ ChronosGate として提供されます。ChronosGraph は `context_store` と共有プリミティブ `chronos_shared` を保持し、ChronosGate へ直接依存しません。

```text
context-store-mcp/
├── pyproject.toml
├── docker-compose.yml
├── docker/remote/                # Remote pilot build and reference Compose
├── .env.example
├── SPEC.md                        # 本ドキュメント
│
├── supabase/
│   └── migrations/                # Supabase 管理の SQL マイグレーションファイル（supabase CLI を使用）
│
├── src/
│   ├── context_store/
│   │   ├── __init__.py
│   │   ├── server.py              # FastMCP サーバー（エントリーポイント）
│   │   ├── orchestrator.py        # パイプラインの統合・調整
│   │   ├── config.py              # pydantic-settings 設定
│   │   ├── remote/               # Opt-in remote runtime, auth, limits, backup
│   │   │
│   │   ├── ingestion/             # Ingestion Pipeline
│   │   │   ├── __init__.py
│   │   │   ├── pipeline.py
│   │   │   ├── adapters.py        # ConversationAdapter / ManualAdapter / URLAdapter
│   │   │   ├── chunker.py
│   │   │   ├── classifier.py      # 記憶種別の自動分類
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
│   │   │   ├── factory.py            # ストレージ選択ファクトリ
│   │   │   ├── postgres.py
│   │   │   ├── sqlite.py             # ライトウェイト版 (sqlite-vec + FTS5)
│   │   │   ├── sqlite_graph.py       # SQLite ローカルグラフ (再帰的 CTE)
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
│   │   ├── models/                # データモデル
│   │   │   ├── __init__.py
│   │   │   ├── memory.py
│   │   │   ├── search.py
│   │   │   └── graph.py
│   │   │
│   │   └── extensions/            # RL 拡張ポイント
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
│   │   ├── api/                   # API クライアント（stats/graph/logs/websocket）
│   │   ├── stores/                # Zustand ストア（statsStore/graphStore/logStore）
│   │   ├── pages/                 # ページ（Dashboard/NetworkView/LogExplorer/Settings）
│   │   ├── components/            # 共有コンポーネント（layout/common）
│   │   ├── types/                 # TypeScript 型定義
│   │   └── utils/                 # ユーティリティ（apiUtils/logUtils）
│   ├── e2e/                       # Playwright E2E テスト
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

## 12. 環境変数

```bash
# === Storage Backend ===
STORAGE_BACKEND=sqlite              # sqlite | postgres | supabase
GRAPH_ENABLED=false                 # true | false (Neo4j の有効化)
CACHE_BACKEND=inmemory              # inmemory | redis
SQLITE_DB_PATH=~/.context-store/memories.db  # sqlite の場合

# === PostgreSQL (STORAGE_BACKEND=postgres の場合) ===
POSTGRES_HOST=localhost
POSTGRES_PORT=5432
POSTGRES_DB=context_store
POSTGRES_USER=context_store
POSTGRES_PASSWORD=<secret>
POSTGRES_SSL=false
POSTGRES_SSL_NO_VERIFY=false   # true で証明書検証をスキップ (Supabase 等)
POSTGRES_STATEMENT_CACHE_SIZE=256  # 0 で prepared statement キャッシュ無効化 (pgBouncer)

# === Supabase (STORAGE_BACKEND=supabase の場合) ===
SUPABASE_URL=https://xxxxx.supabase.co
SUPABASE_KEY=<secret>
SUPABASE_REQUEST_TIMEOUT_SECONDS=10.0   # Supabase Data API呼び出しのタイムアウト秒数

# === Neo4j (GRAPH_ENABLED=true の場合) ===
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

# === Redis (CACHE_BACKEND=redis の場合) ===
REDIS_URL=redis://localhost:6379

# === Embedding ===
EMBEDDING_PROVIDER=openai           # openai | local-model | litellm | custom-api
OPENAI_API_KEY=sk-...               # openai の場合
LOCAL_MODEL_NAME=cl-nagoya/ruri-v3-310m  # local-model の場合
LITELLM_API_BASE=http://localhost:4000   # litellm の場合
CUSTOM_API_ENDPOINT=http://...           # custom-api の場合

# === Lifecycle ===
DECAY_HALF_LIFE_DAYS=30
ARCHIVE_THRESHOLD=0.05
CONSOLIDATION_THRESHOLD=0.85
PURGE_RETENTION_DAYS=90
STALE_LOCK_TIMEOUT_SECONDS=600  # 10 minutes; stale filelock auto-recovery threshold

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
SQLITE_MAX_QUEUED_REQUESTS=20        # セマフォ取得待ちの最大キュー数 (超過時は即時拒否)
SQLITE_ACQUIRE_TIMEOUT=2.0           # seconds (セマフォ取得待ちタイムアウト)

# === Remote MCP (shared Settings validate values in stdio too) ===
# See docs/configuration.md §14; leave unset for stdio. Invalid types/ranges can break startup.
REMOTE_ENABLED=false                 # true で context-store-remote の起動を許可
REMOTE_HOST=127.0.0.1
REMOTE_PORT=8765
REMOTE_PATH=/mcp
REMOTE_CREDENTIALS_FILE=             # 読み取り専用ディレクトリマウント内の registry.json
REMOTE_ALLOWED_HOSTS=                # 必須。カンマ区切り (例: 127.0.0.1:*,localhost:*)
REMOTE_ALLOWED_ORIGINS=              # カンマ区切り。空なら Origin 付き要求を拒否
REMOTE_MAX_CONCURRENT_REQUESTS=8     # 超過時はツールエラー busy
REMOTE_REQUEST_TIMEOUT_SECONDS=30    # 超過時はツールエラー timeout (保存結果は不定)
REMOTE_MAX_REQUEST_BODY_BYTES=262144
REMOTE_SHUTDOWN_GRACE_SECONDS=50     # 停止時の総予算。REQUEST_TIMEOUT + 8 以上
REMOTE_MODEL_REVISION=               # 必須。モデルマニフェストの revision と一致すること
```

---

## 13. パフォーマンス目標

| メトリクス | 目標値 |
|---|---|
| 検索レイテンシ（P95） | < 2,000 ms |
| 記憶保存レイテンシ | < 1,000 ms |
| MCP サーバー起動（ハンドシェイク） | < 500 ms |
| 対応記憶数 | 100,000+ |

### 13.1 パフォーマンス最適化仕様 (Phase 1 実装完了)

リモートDB（Supabase Data API）使用時のp95レイテンシおよびタイムアウト頻度を大幅に削減するため、以下の最適化が実装されています。

1. **Supabase 射影最適化（ペイロード削減）**
   - **`vector_search_brief` RPC の導入**: ベクトル検索（`vector_search`）時、768次元の `embedding` カラム（1レコードあたり約10KBのJSON表現）の転送コストを排除するため、`embedding` カラムを除外した結果を返す専用RPC `vector_search_brief` を呼び出す。
   - **SELECT 射影の制限**: `get_memory`, `get_memories_batch`, `keyword_search`, `list_by_filter` の読込系クエリについて、`select("*")` を廃止し、`embedding` カラムを除外した `_MEMORY_BRIEF_COLUMNS` 射影を強制。これにより、検索結果返却時のHTTPS通信ペイロードが劇的に削減されます。

2. **N+1クエリ問題の解消（アクセス数の一括更新）**
   - **`increment_memory_access_counts` RPC / メソッド of StorageAdapter の追加**: 検索結果として返された複数のメモリに対するアクセスカウント更新（N回のHTTPS呼び出し）を廃止し、UUIDの配列を受け取って1回のクエリで一括更新するバルクAPIを新設。
   - Postgresアダプターは `WHERE id = ANY($1::uuid[])`、SQLiteアダプターはプレースホルダー上限を考慮した `chunk_size = 997` でのバッチ処理により一括更新を保証。後処理層 `PostProcessor` では本バルクAPIへ一本化。

3. **インジェストパイプラインの事前バッチ埋め込み化**
   - **ユニークチャンクの重複排除と事前一括埋め込み**: インジェスト対象のテキストをチャンク分割した後、`_compute_memo_key` に基づいてユニークなチャンクを特定（重複排除）。これらを1回の `embed_batch` で一括して埋め込みベクトルに変換し、各チャンクコア処理（`_process_chunk`）にパイプライン伝播させる。
   - トランザクション開始前の一括埋め込み生成を徹底し、SQLite等のロック競合を防ぐとともに、無駄な個別 HTTP/推論レイテンシを削減。

4. **ローカル埋め込みスレッドプールの長寿命化とライフサイクル統合**
   - **ThreadPoolExecutor の再利用**: `LocalModelEmbeddingProvider` の `ThreadPoolExecutor` を `__init__` で一度だけ生成して使い回す。これにより、呼び出しのたびに発生していたスレッドプール生成のオーバーヘッドをゼロに抑える。
   - **Orchestrator の `dispose` カスケード**: プロセス終了時やエラー時のスレッドリークを防止するため、Orchestrator のシャットダウンシーケンスで `IngestionPipeline` および `EmbeddingProvider.close()` が確実に呼ばれ、スレッドプールが `shutdown` されるライフサイクル管理を実装。

5. **二重スタートアッププローブのキャッシュ排除**
   - **get_vector_dimension の結果キャッシュ**: 起動時に Orchestrator が行うベクトル次元チェック時の二重のデータベース問い合わせを防止するため、`SupabaseStorageAdapter.get_vector_dimension()` の初回実行結果をメンバ変数にキャッシュし、2回目以降のHTTPSラウンドトリップを即座にショートサーキットする。

6. **クライアントレベルのタイムアウト制御**
   - **`supabase_request_timeout_seconds` 設定の追加**: Supabase AsyncClientOptions に対して `postgrest_client_timeout` を明示的に設定可能とし、接続ハング時の速やかなフェイルファストと Exponential Backoff リトライを保証。

---

## 14. Dashboard Web UI

> **実装状態**: 実装済み（2026-04-14 完了）

### 14.1 概要

MCP サーバーとは独立した Read-Only 可視化ダッシュボード。記憶グラフの可視化・リアルタイムイベント監視・システム状態把握を Web UI で提供する。

**プロセス分離**: `python -m context_store.dashboard.api_server` で起動。既存 MCP サーバー（`context_store`）には影響なし。

### 14.2 アーキテクチャ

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

**CQRS 設計方針**: Orchestrator を経由せず、`create_storage(settings, read_only=True)` で StorageAdapter と GraphAdapter を直接取得する。Dashboard 用検索経路では必要に応じて RetrievalPipeline と EmbeddingProvider を初期化するが、IngestionPipeline は初期化しない。

**Read-Only 保証**:
- SQLite: `file:{path}?mode=ro` URI モードで接続（OS レベルで書き込み不可）
- Neo4j: `default_access_mode=READ_ACCESS` セッションのみ発行
- PostgreSQL / Supabase: read-only StorageAdapter は未実装のため、Dashboard 起動時は限定機能用の `ReadOnlyNoOpStorageAdapter` にフォールバックする。

**セキュリティ（二層）**:
1. Docker ポートフォワード: `127.0.0.1:8000:8000` でホスト外アクセスを遮断
2. アプリケーション層: `TrustedHostMiddleware` で `localhost` / `127.0.0.1` 以外を拒否

**DB 未初期化時のフェイルファスト**: MCP サーバーが一度も起動していない場合、Lifespan 内で `create_storage()` が失敗しエラーメッセージを出力して即時シャットダウンする。

### 14.3 技術スタック

| 分類 | 技術 |
|------|------|
| フロントエンド | React 18 + TypeScript + Vite |
| グラフ描画 | Cytoscape.js + cose-bilkent レイアウト |
| 状態管理 | Zustand |
| スタイリング | Tailwind CSS（ダークモード対応） |
| バックエンド API | FastAPI |
| E2E テスト | Playwright + @axe-core/playwright |

### 14.4 バックエンド API

| Method | Path | 機能 |
|--------|------|------|
| GET | `/api/stats/summary` | 統計サマリ（アクティブ/アーカイブ/総数/エッジ数/プロジェクト数） |
| GET | `/api/stats/projects` | プロジェクト別統計 |
| GET | `/api/graph/layout` | Cytoscape 形式グラフレイアウト（`limit` デフォルト 500） |
| POST | `/api/graph/{id}/traverse` | グラフトラバーサル（seed ID からの探索） |
| GET | `/api/memories/{id}` | 単一メモリ取得 |
| POST | `/api/memories/search` | メモリ検索 |
| GET | `/api/system/config` | 設定サマリ（ホワイトリスト方式） |
| GET | `/api/logs/recent` | 直近ログ取得（リングバッファ） |
| WebSocket | `/api/logs/ws` | リアルタイムログストリーミング |

### 14.5 フロントエンドページ構成

| ページ | パス | 機能 |
|--------|------|------|
| Dashboard | `/` | 統計カード（アクティブ数・エッジ数・プロジェクト等）、プロジェクト一覧 |
| NetworkView | `/network` | Cytoscape.js グラフ可視化、ノードクリック詳細パネル、上限到達警告 |
| LogExplorer | `/logs` | リアルタイムログストリーミング、severity/テキストフィルター |
| Settings | `/settings` | テーマ設定、API Base URL カスタマイズ（localStorage 永続化） |

### 14.6 グラフ表示の設計

- **ノード上限**: 500（importance スコア上位）。超過時は `GraphTruncationWarning` バナーを表示
- **ノードクリック**: `NodeDetailPanel` がスライドアウト表示（content / memoryType / importance / project）
- **色分け**: [📜 Episodic]=青（`#3B82F6`）、[🧠 Semantic]=緑（`#10B981`）、[🕒 Procedural]=黄（`#F59E0B`）
- **レイアウト**: cose-bilkent（物理ベース自動レイアウト）

### 14.7 ダークモード

- Tailwind `darkMode: 'class'` 方式
- `ThemeToggle` コンポーネントで `<html>` の `dark` クラスを切替
- `localStorage('theme')` で永続化、App.tsx の mount 時に初期化

### 14.8 E2E テスト（Playwright）

`frontend/e2e/dashboard.spec.ts` に以下のテストグループが実装済み:

| テストグループ | 内容 |
|--------------|------|
| Dashboard page | StatCard が `/api/stats/summary` のモック値を正しく描画 |
| NetworkView page | Cytoscape コンテナ表示・truncation warning 動作 |
| SPA routing | `/network`, `/logs`, `/settings` への直接アクセスが 200 を返す |
| ThemeToggle | ダークモード切替が localStorage に永続化・別ページに伝播 |
| LogExplorer | severity フィルター UI・テキスト検索フィルターの動作確認 |
| Accessibility | axe-core WCAG2A/2AA による主要 3 ページの critical 違反ゼロ確認 |

## 15. ChronosGate 連携

ChronosGate は、ChronosGraph から分離された独立リポジトリで、AI エージェントのツール実行前にセキュリティ評価（IBAC / Guardrails / LLM Evaluator）を行います。ChronosGraph 本体は ChronosGate からの記憶検索リクエストに応答する長期記憶サーバーとして振る舞います。

詳細な仕様・構築手順は [ChronosGate リポジトリ](https://github.com/yohi/chronos-gate)（※プライベートリポジトリ）を参照してください。

### 15.1 連携インターフェース

- **HTTP API**: `POST /evaluate` でツール実行前評価を受け付けます。
- **CLI**: `chronos-gate evaluate --json-io` で stdin から JSON を受け取り、stdout に Decision を返します。
- **Decision**: `"allow"`, `"deny"` (reason 必須), `"ask"` (ask_message 必須) のいずれか。

### 15.2 必要な環境変数（ChronosGraph 側）

| 変数 | デフォルト | 説明 |
|---|---|---|
| `MCP_GATEWAY_URL` | `http://127.0.0.1:9100` | ChronosGate の HTTP エンドポイント |
| `MCP_GATEWAY_API_KEY` | 未設定 | `agent_turn_hook.py` が ChronosGate へ送る API キー |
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

## 17. Transactional Outbox Sync (非同期グラフ同期)

### 17.1 目的とアプローチ

ChronosGraph では、エージェントの応答レイテンシ向上と、Storage Layer (PostgreSQL/SQLite/Supabase) と Graph Layer (Neo4j) 間のトランザクション原子性（Atomicity）を保証するため、**Transactional Outbox Pattern** を採用する。

`GRAPH_SYNC_MODE` 環境変数に `"async_outbox"` を指定した場合、Storage Layer への書き込みと同一トランザクション内で Outbox テーブル (`graph_sync_outbox`) にイベントを記録し、バックグラウンドの `OutboxWorker` が非同期に Neo4j へバルク同期する。

#### Config 拡張とバリデーション

`Settings` クラス（`src/context_store/config.py`）に以下の設定が追加され、相関バリデーションが行われる。

- `graph_sync_mode`: グラフ同期モード (`"sync"` または `"async_outbox"`)。デフォルトは `"sync"`。
- `outbox_poll_interval_seconds`: ポーリング間隔（デフォルト: 5.0秒）
- `outbox_batch_size`: 1バッチの処理イベント数（デフォルト: 100）
- `outbox_max_retries`: 最大リトライ回数（デフォルト: 10）
- `outbox_backoff_base_seconds`: Exponential Backoff のベース待機秒数（デフォルト: 1.0秒）
- `outbox_backoff_max_seconds`: Exponential Backoff の最大待機秒数（デフォルト: 60.0秒）

**相関バリデーションルール:**
1. `graph_sync_mode == "async_outbox"` の場合、`graph_enabled == true` が必須。
2. `storage_backend == "supabase"` かつ `graph_enabled == true` の場合、`graph_sync_mode == "async_outbox"` が必須（Supabase 環境では Neo4j Bolt プロトコルの直接接続をブロックするファイアウォール制約を回避するため）。

### 17.2 データモデル

`graph_sync_outbox` テーブル構造:

| カラム | PostgreSQL / Supabase 型 | SQLite 型 | 説明 |
|---|---|---|---|
| `id` | UUID PK | TEXT PK | イベント一意識別子 |
| `event_type` | VARCHAR(20) CHECK | TEXT CHECK | `SYNC_MEMORY` / `DELETE_MEMORY` |
| `memory_id` | UUID | TEXT | 対象メモリ ID（外部キー制約は不適用） |
| `payload` | JSONB DEFAULT '{}' | TEXT DEFAULT '{}' | `DELETE_MEMORY` 時のメタデータなど |
| `status` | VARCHAR(20) DEFAULT 'PENDING' | TEXT DEFAULT 'PENDING' | `PENDING` / `PROCESSING` / `FAILED` |
| `retry_count` | INT DEFAULT 0 | INTEGER DEFAULT 0 | リトライ回数 |
| `next_retry_at` | TIMESTAMPTZ | TEXT (ISO8601) | 次回リトライ可能時刻（Backoff 永続化） |
| `error_message` | TEXT NULL | TEXT NULL | 最後のエラーメッセージ |
| `created_at` | TIMESTAMPTZ | TEXT (ISO8601) | 作成日時 |
| `updated_at` | TIMESTAMPTZ | TEXT (ISO8601) | 最終更新日時 |

**インデックス:**
- `idx_outbox_status_retry`: `(status, next_retry_at ASC)` — ワーカーの PENDING フェッチ高速化用
- `idx_outbox_memory_id`: `(memory_id)` — 運用/調査クエリ用

#### 外部キー（FK）制約を適用しない理由
`DELETE_MEMORY` イベント処理時に、すでに Storage 上のメモリは削除されている。FK制約があると `memories` 削除に伴い Outbox レコードもカスケード削除され、ワーカーが Neo4j 側のノード削除（`DETACH DELETE`）を実行できなくなるため、あえて FK 制約は適用しない。

#### OutboxWriter / OutboxReader プロトコル

同期処理の結合度を下げるため、書き込み用および読み込み用のインターフェースを Protocol として定義する。

**OutboxWriter (`src/context_store/sync/outbox_writer.py`):**
```python
class OutboxWriter(Protocol):
    async def enqueue_sync(
        self,
        conn: Any,
        memory_id: str,
        event_type: str,
        payload: dict | None = None,
    ) -> None:
        """Storage の同一トランザクション内で Outbox イベントをエンキューする"""
        ...
```

**OutboxReader (`src/context_store/sync/outbox_reader.py`):**
```python
class OutboxReader(Protocol):
    async def fetch_pending(self, limit: int) -> list[OutboxEvent]:
        """PENDING 状態のイベントを limit 件フェッチし、PROCESSING に遷移させる"""
        ...

    async def delete_completed(self, event_ids: list[str]) -> None:
        """処理完了したイベントを物理削除する"""
        ...

    async def mark_failed(self, event_id: str, error_message: str) -> None:
        """リトライ上限に達したイベントを FAILED 状態にし、エラーログを記録する"""
        ...

    async def reset_to_pending(
        self,
        event_id: str,
        retry_count: int,
        next_retry_at: datetime,
        error_message: str,
    ) -> None:
        """リトライ対象のイベントを PENDING に戻し、次回リトライ時刻と Backoff カウントを更新する"""
        ...

    async def fetch_all_actionable(self) -> list[OutboxEvent]:
        """リカバリスクリプト向けに、PENDING / FAILED / PROCESSING の全イベントをフェッチする"""
        ...

    async def reset_stuck_processing(
        self,
        threshold_seconds: int = 300,
        max_retries: int = 10,
    ) -> int:
        """スタックした PROCESSING イベントを検出し、リセットまたは FAILED 遷移を行う"""
        ...
```

### 17.3 状態の収束契約（Deduplication at Convergence）
同一 `memory_id` に対する複数の `SYNC_MEMORY` イベントが Outbox に並存することを許容する。ワーカーはイベント処理時に Storage から**現時点の最新レコード**をバッチ取得し、Neo4j 側に `UNWIND + MERGE` することによって状態を収束させる。UNIQUE 制約 + UPSERT は PROCESSING との競合や FAILED の残骸との衝突による副作用があるため採用しない。

### 17.4 ワーカーの動作仕様と対障害性

1. **フェッチとアトミックな状態遷移**:
   - `OutboxReader.fetch_pending` により、`next_retry_at <= NOW()` である `PENDING` レコードを取得。
   - 二重処理を防ぐため、フェッチと同時にステータスを `PROCESSING` に更新する（Postgres/Supabase は `FOR UPDATE SKIP LOCKED`、SQLite は `BEGIN IMMEDIATE` + ループ内 UPDATE を使用）。
2. **バルク同期**:
   - `SYNC_MEMORY` イベント: `StorageAdapter.get_memories_batch()` で最新メモリ状態を取得。存在しないものは "orphan"（孤児）として扱い同期せず Outbox から削除。存在するメモリを `GraphSyncService.bulk_merge_memories()` により Neo4j に一括 MERGE。
   - `DELETE_MEMORY` イベント: `GraphSyncService.bulk_delete_nodes()` により Neo4j 側のノードを `DETACH DELETE`。
   - 成功したイベントは `delete_completed()` により Outbox から物理削除。
3. **Exponential Backoff**:
   - Neo4j 接続失敗時、`min(base * (2^retry_count), max)` 秒のバックオフを計算し、`next_retry_at` に設定して status を `PENDING` に戻す。
   - `retry_count` が上限（デフォルト: 10）を超過した場合は `FAILED` に移行。
4. **クラッシュからのリカバリ**:
   - ワーカー起動時、`reset_stuck_processing(threshold_seconds=300)` を実行し、`updated_at` が閾値を超えて `PROCESSING` のままスタックしているレコードを `PENDING`（リトライ回数上限を超えている場合は `FAILED`）に復旧させる。

#### 読み取りフォールバックとログ出力仕様

`async_outbox` モードの特性上、メモリ保存からグラフ反映までに数秒の遅延（ラグ）が生じる。このラグの間、`RetrievalPipeline.search()` における `GraphTraversal` が空（0件）の結果を返した場合、システムは以下の INFO ログを出力して、VectorSearch + KeywordSearch の RRF 融合で結果を補完する。

```text
Graph traversal returned empty results; outbox sync lag may be a factor.
Falling back to vector+keyword fusion.
```

### 17.5 Supabase 向け RPC 制御と DDL

Supabase（PostgREST）を使用する場合、アプリケーションクライアントからトランザクションの直接制御（`BEGIN/COMMIT` などのアドホックなトランザクション境界）を行うことができない。そのため、データベースの原子性（Atomicity）を保証する以下のPL/pgSQL RPC関数を定義・利用する。

#### RPC 1: `upsert_memory_with_outbox`
- **目的**: メモリのインサート（衝突時は `UPDATE`）と、同一トランザクション内での `SYNC_MEMORY` イベントの Outbox 挿入をアトミックに実行する。
- **引数**:
  - `p_id` UUID, `p_content` TEXT, `p_memory_type` VARCHAR, `p_source_type` VARCHAR, `p_source_metadata` JSONB, `p_embedding` vector(768), `p_semantic_relevance` FLOAT, `p_importance_score` FLOAT, `p_tags` TEXT[], `p_project` TEXT, `p_content_hash` TEXT
- **戻り値**: 挿入された `UUID`。

#### RPC 2: `delete_memory_with_outbox`
- **目的**: メモリレコードを削除し、削除したレコードのメタデータ（`memory_type`, `tags`, `project`）を payload に含む `DELETE_MEMORY` イベントを Outbox にアトミックに記録する。
- **引数**: `p_memory_id` UUID
- **戻り値**: 削除に成功したか（`BOOLEAN`）。

#### RPC 3: `fetch_pending_outbox`
- **目的**: `PENDING` 状態のイベントを安全に一括フェッチしつつ、他ワーカーとの多重処理を避けるため、アトミックに `PROCESSING` に状態遷移させる。内部で `FOR UPDATE SKIP LOCKED` を含む `UPDATE ... RETURNING` クエリを使用する。
- **引数**: `p_limit` INT
- **戻り値**: 状態更新された `graph_sync_outbox` レコードのセット。

#### RPC 4: `reset_stuck_processing_outbox`
- **目的**: 起動時リカバリ用。一定時間 `PROCESSING` のまま更新がないスタックしたイベントを抽出し、リトライ上限超過なら `FAILED`、未満なら `retry_count` をインクリメントした上で `PENDING` にリセットする。
- **引数**: `p_threshold_seconds` INT, `p_max_retries` INT
- **戻り値**: 復旧処理したレコード件数（`INT`）。

### 17.6 リカバリ・管理コマンドラインツール

データベースと Neo4j Aura の不整合を手動で解消・修復するため、以下の管理コマンドラインツールを配置する。

- **ファイル**: `scripts/sync_storage_to_neo4j.py`
- **インターフェース**:
  ```bash
  uv run python scripts/sync_storage_to_neo4j.py [--full | --catchup] [--chunk-size N] [--dry-run] [--yes]
  ```
- **実行モード**:
  - `--full`: Storage Layer に存在するすべてのメモリ・関係性情報をフルスキャンし、Neo4j 側に一括再構築（UNWIND + MERGE）する。メモリ枯渇・タイムアウト防止のため、`--chunk-size`（デフォルト 1000）でページネーションを行う。
  - `--catchup`: `OutboxWorker` がポーリングするのと同じロジックで、Outbox 内のすべての未完了イベント（`PENDING`/`FAILED`、およびスタックしている `PROCESSING` イベント）を1回限り同期実行し、残存イベントを回収・クリーンアップする。
  - `--dry-run`: 実際に Neo4j や Outbox に変更を適用せず、同期対象となる件数のみを出力する。

#### `--full` モードの制約とダウンタイム

`--full` モードは `MATCH (m:Memory) DETACH DELETE m` で Neo4j 側の全ノードをパージしてから再構築するため、実行中は一時的にグラフ検索が空の結果を返す状態が発生する。これに伴い、以下の運用制約を厳守すること。

- **通常運用中の実行禁止**: データ破損からの復旧やスキーマ変更など、メンテナンス窓口内での実行を必須とする。
- **事前承認プロンプト**: `--dry-run` で事前に処理件数を確認した上で実行する。`--yes`（非対話フラグ）が指定されていない場合は、オペレータに確認プロンプトを提示して承認を得ること。
- **実行ログ記録**: 処理の開始時刻、終了時刻、処理件数を必ず `INFO` レベルのログに残すこと。
- **差分再同期の将来計画**: ダウンタイムのない再同期（Storage と Neo4j の ID 集合の差分を取り、差分のみを MERGE/DELETE する機能）として、将来的に `--reconcile` モードの追加を検討する（本リリースには含まない）。

### 17.7 マイグレーションベースラインへの統合

SQLite および PostgreSQL でマイグレーションを適用する `MigrationRunner`（`src/context_store/storage/migrations/runner.py`）において、既存のデータベースに Outbox テーブルを適用するために、ベースライン要件マッピングに `0003` を追加している。

```python
"0003": ["graph_sync_outbox"]
```

これによって、移行前の既存 DB は安全にスキップされつつ、テーブルが存在しない場合は `0003_graph_sync_outbox.sql` が自動的に適用される。

---

## 18. 開発・テストサンドボックス (OpenSandbox)

> **実装状態**: 実装済み（Phase 1 & 2 完了、2026-06-07）

### 18.1 概要

[OpenSandbox](https://github.com/opensandbox-group/OpenSandbox) を導入し、AIエージェント（Gemini / OpenCode 等）がテスト・静的解析を実行する際に、セキュアで使い捨て（Ephemeral）なサンドボックス環境を利用できるようにする。テスト・Lint は人間の Devcontainer 内では実行せず、必ず OpenSandbox 上で実行する。

| 項目 | 内容 |
|---|---|
| フェーズ1 | 静的解析（ruff / mypy / tsc / eslint）と DB 非依存の単体テストを `lite` サンドボックスで実行 |
| フェーズ2 | 結合テスト（Postgres / Neo4j / Redis 依存）を `integration` サンドボックスから Devcontainer の DB サービスへ接続して実行 |
| スコープ外 | Phase 3（E2E / Heavy Dockerfile / Headless Chrome）、MCP Gateway へのサンドボックスツール統合、Kubernetes ランタイム、CI/CD パイプライン統合 |

**設計判断:**

| 決定事項 | 選択 | 理由 |
|---|---|---|
| アプローチ | 薄いラッパースクリプト + 宣言的プロファイル | シンプル・段階的拡張が可能 |
| Python | 3.12 | `pyproject.toml` の `requires-python = ">=3.12"` に準拠 |
| フロントエンド PM | pnpm | npm → pnpm 移行を含む |
| ランタイム | Docker（ローカル） | Kubernetes は将来スコープ |
| 利用者 | AIエージェント | OpenSandbox Python SDK 経由でプログラマティックに操作 |

### 18.2 実行フロー

```text
(Host) AI Agent
  └─ scripts/sandbox_runner.py
       └─ OpenSandbox Python SDK (SandboxSync)
            └─ OpenSandbox Server (Docker Runtime, 127.0.0.1:8090)
                 └─ Lite Pool (warm standby): python:3.12 + uv + pnpm
```

1. AIエージェントが lint / テスト実行を指示する
2. `sandbox_runner.py` がコマンド文字列からプロファイルを判定（lite / integration）
3. SDK で Lite Pool からサンドボックスを取得（または新規作成）
4. 依存インストール（`uv sync` / `pnpm install`）後にコマンドを実行
5. 標準出力 / 標準エラーをホストへ転送し、終了コードを伝播（None → 1 のフェイルセーフ）
6. サンドボックスを破棄（Stateless 原則）

### 18.3 プロファイルルーティング

`scripts/sandbox_runner.py` の `resolve_profile()` がコマンド文字列からプロファイルを自動選択する。

| Task | Profile | DB 接続 | Egress |
|---|---|---|---|
| `ruff` / `mypy` / `tsc` / `eslint` | `lite` | なし | pypi.org, npmjs.org |
| `pytest tests/unit/` | `lite` | In-memory SQLite | pypi.org |
| `pytest tests/integration/` | `integration` | Postgres / Neo4j / Redis | pypi.org + DB ホスト |

ルーティング規則（先頭一致優先、未一致時は `lite`。`--profile` 明示指定は正規表現より優先）:

```python
ROUTING_RULES = [
    (r"tests/integration", "integration"),
    (r"\btest_postgres\b", "integration"),
    (r"\btest_neo4j\b",    "integration"),
    (r"\btest_redis\b",    "integration"),
]
DEFAULT_PROFILE = "lite"
```

### 18.4 サンドボックスインフラ

| ファイル | 役割 |
|---|---|
| `.devcontainer/opensandbox/lite.Dockerfile` | Lite イメージ定義 |
| `.devcontainer/opensandbox/sandbox.yaml` | プロファイル定義（lite / integration） |
| `docker-compose.yml` の `opensandbox` サービス | OpenSandbox サーバー（`sandbox` プロファイル） |

**Lite イメージ（`lite.Dockerfile`）の要点:**

- ベース: `python:3.12-slim` + マルチステージ `node:22.11.0-slim`（`curl | bash` を排除）
- バージョン固定: `uv 0.5.0`、Node.js 22 LTS、`pnpm 9.15.4`（corepack 経由）
- ビルドツール非搭載（`build-essential` / `git` / `gcc` なし）
- 非 root ユーザー `sandbox`（UID 1000）
- venv: `UV_PROJECT_ENVIRONMENT=/tmp/.venv`（Ephemeral、権限問題を回避）
- `USER sandbox` 切替の前後で `uv / uvx / node / npm / pnpm` のバージョン検証を二重実行

**`sandbox.yaml` プロファイル定義の要点:**

- `lite`: リソース上限 `cpu: 2` / `memory: 2Gi`、`timeout: 300`（5 分でサーバーが強制回収）、プール設定 `min_ready: 1` / `max_instances: 3` / `idle_timeout: 600`、egress 許可 `pypi.org` / `files.pythonhosted.org` / `registry.npmjs.org`
- `integration`: `lite` を継承（`extends: lite`。コンテナイメージも `lite` を再利用する）。egress に DB ホスト（既定 `host.docker.internal`）を追加し、`POSTGRES_*` / `NEO4J_USER` / `NEO4J_PASSWORD` / `REDIS_URL` を環境変数として定義
- NEO4J は本体 Settings（`src/context_store/config.py`）が `NEO4J_USER` / `NEO4J_PASSWORD` を個別に読むため、結合形式の `NEO4J_AUTH` ではなく分割して渡す
- フォールバック既定値（`dev_password` 等）はローカル開発専用。CI / 本番環境では `TEST_DB_PASSWORD` 等を必ずオーバーライドする

**docker-compose `opensandbox` サービス:**

- `image: opensandbox/opensandbox-server:latest`、`profiles: [sandbox]`（`docker compose --profile sandbox up opensandbox` が必要）
- `/var/run/docker.sock` をマウント（DinD によるコンテナ管理）
- `127.0.0.1:8090:8080` バインド（ローカルアクセスのみ）

> **二重定義の注意（sandbox.yaml ⇔ sandbox_runner.py）**: `sandbox_runner.py` は egress ルールと DB 環境変数を SDK パラメータ（`build_network_policy()` / `build_profile_env()`）として直接渡し、`SandboxSync.create()` 時にサーバー側プロファイルを実行時オーバーライドする。`sandbox.yaml` の値は直接 API 利用や手動 `docker compose` 起動時のサーバー側デフォルトとして機能する。DB 接続・egress 設定を変更する際は `sandbox.yaml` と `sandbox_runner.py` の両方を更新して同期を保つこと。

### 18.5 サンドボックスランナー (`scripts/sandbox_runner.py`)

Gateway 実装に依存しない ChronosGraph 用スタンドアロンスクリプト。プロファイル自動選択・依存インストール・コマンド実行・破棄のライフサイクルを一元管理する。

```bash
# プロファイル自動判定
python scripts/sandbox_runner.py -- uv run ruff check src/ tests/
python scripts/sandbox_runner.py -- uv run pytest tests/unit/ -v
python scripts/sandbox_runner.py -- uv run pytest tests/integration/ -v

# 明示指定
python scripts/sandbox_runner.py --profile integration -- uv run pytest tests/integration/ -v

# フロントエンド
python scripts/sandbox_runner.py -- bash -c "cd frontend && pnpm install && pnpm lint"
```

**主要関数:**

| 関数 | 役割 |
|---|---|
| `resolve_profile()` | `--profile` 明示 > `ROUTING_RULES` 正規表現 > `lite` の順でプロファイル決定 |
| `normalize_command()` | bare ツール（`ruff` / `mypy` / `pytest`）を `uv run` 前置で仮想環境解決 |
| `install_dependencies()` | コマンドに応じ `uv sync --frozen --all-extras` / `pnpm install --frozen-lockfile` を実行。失敗時は `RuntimeError` |
| `build_profile_env()` | `OPENSANDBOX=1` を常時設定。`integration` 時は DB 接続環境変数を追加し `_validate_db_host_consistency()` を実行 |
| `build_network_policy()` | egress allowlist を構築。`integration` 時は DB ホストを追加 |
| `_validate_db_host_consistency()` | `integration` の全 DB ホスト（Postgres / Neo4j / Redis）が単一ホストを指すことを検証。不一致時は `ValueError` |
| `setup_sandbox()` | プール枯渇時に指数バックオフで最大 2 回リトライしてサンドボックス取得 |
| `execute_in_sandbox()` | `RunCommandOpts(envs={"OPENSANDBOX": "1"})` でコマンド実行・出力転送・終了コード伝播 |
| `teardown_sandbox()` | `sandbox.kill()` で破棄（失敗してもエラーを握りつぶす） |

**OPENSANDBOX=1 の二重設定（belt-and-suspenders）**: ランナーは全実行（lite / integration 両方）で `OPENSANDBOX=1` を保証する。設定箇所は 2 点 — (1) コンテナ生成時 `build_profile_env()` → `SandboxSync.create(env=...)`、(2) コマンド実行時 `RunCommandOpts(envs=...)`。これによりコンテナの entrypoint の環境変数継承方法に依存せず、Phase 2 のテストフック（§18.6）が確実に発火する。

**エラーハンドリング**: プール枯渇は指数バックオフ（最大 2 回）／タイムアウトは `sandbox.yaml` の `timeout: 300`（5 分でサーバーが強制回収）／`SIGTERM`・`SIGINT` で `teardown_sandbox` 実行／`finally` で破棄を保証。

### 18.6 Phase 2: 結合テストの標準化

**SQLite 一時パス切替（`tests/conftest.py`）:**
`_sandbox_aware_sqlite`（autouse fixture）が `OPENSANDBOX=1` のときのみ `SQLITE_DB_PATH` を一時ディレクトリへ切り替える。

```python
@pytest.fixture(autouse=True)
def _sandbox_aware_sqlite(tmp_path, monkeypatch, sandbox_aware_sqlite_env):
    if os.environ.get("OPENSANDBOX") == "1":
        monkeypatch.setenv("SQLITE_DB_PATH", str(tmp_path / "test.db"))
```

- SQLite バックエンドは記憶・内部グラフを単一ファイル（`Settings.sqlite_db_path`）に保存するため、`SQLITE_DB_PATH` のみ設定する（`SQLITE_GRAPH_PATH` は存在せず no-op のため設定しない）。
- `tests/unit/conftest.py::clean_env` は `OPENSANDBOX=1` のとき `sqlite_db_path` の削除をスキップし、autouse fixture の実行順序に依存せずパス切替が保持される。

**DB 接続（`integration` プロファイル）:**
サンドボックスは `host.docker.internal`（Docker ブリッジゲートウェイ）経由で Devcontainer の DB へ接続する。Devcontainer 側は既にホストへポート公開済み（Postgres `5435:5432` / Neo4j `7474`,`7687` / Redis `6379`）。`build_profile_env()` が `POSTGRES_*` / `NEO4J_*` / `REDIS_URL` を設定し、`Settings`（`env_prefix=""`）が直接読み取る。

**テスト DB 分離（`docker/postgres/`）:**
開発 DB（`context_store`）の汚染を防ぐため、テスト専用 DB `context_store_test` を用意する。静的 SQL（`init.sql`）は `TEST_DB_NAME` 環境変数を読めないため、`init.sql` は拡張作成のみに留め、DB 作成 + スキーマ適用は `docker/postgres/zz-apply-schema.sh`（`zz-` 接頭辞で初期化時に最後に実行）へ委譲する。

```bash
# zz-apply-schema.sh（抜粋）
apply_schema "${POSTGRES_DB:-context_store}"
ensure_database "${TEST_DB_NAME:-context_store_test}"   # CREATE DATABASE + GRANT
apply_schema "${TEST_DB_NAME:-context_store_test}"
```

- Neo4j: Community Edition の単一 DB のため、テストの setup/teardown でクリーンアップ（既存パターン）。
- Redis: `SELECT 1`（DB 番号 1）で開発データ（DB 番号 0）から分離。

**Egress 制御（`integration`）:** `pypi.org` / `files.pythonhosted.org` / `host.docker.internal` のみ許可し、それ以外の外向き通信はすべてブロックする。

### 18.7 pnpm 移行

フロントエンドのパッケージマネージャを npm から pnpm へ移行済み:

- `frontend/package-lock.json` を削除し `frontend/pnpm-lock.yaml` を生成（`pnpm import`）
- `frontend/.npmrc` に `shamefully-hoist=true`（React / Vite 互換性）
- `frontend/playwright.config.ts` の `command: 'npm run dev'` → `'pnpm dev'`
- `package.json` の scripts は変更不要（pnpm は npm scripts をネイティブ実行）

### 18.8 制約

1. **実行隔離**: テスト・Lint は人間の Devcontainer 内で実行しない。常に OpenSandbox を使用する。
2. **依存管理**: バックエンドは `uv` 専用（`pip` は使わない）。フロントエンドは `pnpm`。
3. **Statelessness**: Lite コンテナは状態を持たない。破棄は `finally` + シグナルハンドラ + サーバータイムアウトで保証する。
4. **依存の分離**: ChronosGraph は ChronosGate に依存しない。ランナーは `scripts/` 配下のスタンドアロンスクリプト。
5. **Docker socket セキュリティ**: `/var/run/docker.sock` マウントは Docker API への完全アクセスを許可しホスト権限昇格リスクがあるため、`sandbox` プロファイル + `127.0.0.1` バインドに限定する。ローカル開発専用で、本番・共有環境では有効化しない。
6. **単一 DB ホスト**: 結合テストの全 DB サービス（Postgres / Neo4j / Redis）は単一ホスト（既定 `host.docker.internal`）経由で到達可能であること。複数ホストへ分割する場合は `sandbox.yaml` の `egress.allow` 更新が必要（§18.6）。

**関連ファイル一覧:**

| ファイル | 役割 |
|---|---|
| `.devcontainer/opensandbox/lite.Dockerfile` | Lite サンドボックスイメージ |
| `.devcontainer/opensandbox/sandbox.yaml` | プロファイル定義（lite / integration） |
| `docker-compose.yml`（`opensandbox` サービス） | OpenSandbox サーバー（sandbox profile） |
| `docker/postgres/init.sql` / `zz-apply-schema.sh` | テスト DB `context_store_test` 作成 |
| `scripts/sandbox_runner.py` | サンドボックスランナー（ルーティング + ライフサイクル） |
| `tests/conftest.py` / `tests/unit/conftest.py` | `OPENSANDBOX` 対応 SQLite パス切替 |
| `tests/unit/test_sandbox_runner.py` / `test_conftest_sandbox.py` | ユニットテスト |
| `pyproject.toml` | `opensandbox>=0.1.0`（dev 依存） |

---

## 19. Agent Skills Distribution (Agent 資産同期)

### 19.1 目的

Save / Recall の記憶運用ルールを、常時 context を消費する system prompt の手動コピーから、必要時にロードする global Agent Skills へ一本化する。リポジトリ内の `agent-assets/` を SSOT とし、`scripts/bootstrap.sh` が内部 CLI `scripts/sync_agent_assets.py` に委譲して導入・同期・検証・ロールバックまでを完結させる。

- 対応 Agent: `claudecode` / `codex` / `opencode`（公式の global 設置経路が確立した Agent のみ）
- 対象外: Cursor CLI / Antigravity への配布、ユーザー管理資産の自動削除・自動 migration（非破壊検出と warning は対象）、wheel への Agent 資産同梱と専用 installer CLI の追加
- 非破壊契約: 既存 instructions の marker 外は byte-for-byte 保持、他 Skills は変更しない
- 詳細な運用規則は各 `SKILL.md` が唯一の SSOT とする。Recall は task start / prior-work 参照 / 既知解決があり得る error / convention decision での project-scoped 検索、結果の可視化、current state への grounding を維持する。Save は `selective` での完了・failure-to-success trigger、Semantic / Procedural 形式、自律的な `memory_save`、ローカル stdio で公開済みかつ承認済みの場合の 8,000 文字時の `session_flush` を維持する。Remote Pilot では公開された保存・検索のみを使用し、`session_flush` や all-mode 取り込みを代替実行しない。詳細な行動規則は Skill を正本とする。
- この配布レイヤーは `memory_save`、`memory_search`、`session_flush` の API・発火 semantics、`CHRONOS_INGESTION_MODE` の意味、turn-end ingestion の payload / 送信処理、storage / retrieval engine、既存の Cursor / Antigravity payload parser を変更しない。

### 19.2 Repository SSOT (`agent-assets/`)

```text
agent-assets/
├── minimal-instructions.md          # render token テンプレート
└── skills/
    ├── chronos-memory-recall/
    │   ├── SKILL.md
    │   └── .chronosgraph-managed    # 所有 sentinel
    └── chronos-memory-save/
        ├── SKILL.md
        └── .chronosgraph-managed
```

- sentinel は正確に `owner=chronosgraph\nformat=1\n`（28 bytes）。形式不一致は所有と推定せず collision として扱う。
- `minimal-instructions.md` は render token `{{BUNDLE_SHA256}}` / `{{INGESTION_MODE}}` / `{{SAVE_MODE_RULE}}` を保持し、同期時にすべて置換する。token のまま対象へ配置しない。
- 旧 `docs/agent-prompts/` 配下の system prompt template は削除済み。legacy 検出器の regression 用 fixture のみ `tests/fixtures/agent_assets/` に保持し、runtime は読まない。

### 19.3 対応 Agent と配置先

| Agent ID | Global Skills root | Global instructions | Approved instructions root |
|---|---|---|---|
| `claudecode` | `~/.claude/skills/` | `~/.claude/CLAUDE.md` | `~/.claude/` |
| `codex` | `~/.agents/skills/` | `${CODEX_HOME:-~/.codex}/AGENTS.md` | `${CODEX_HOME:-~/.codex}/` |
| `opencode` | `~/.config/opencode/skills/` | `~/.config/opencode/AGENTS.md` | `~/.config/opencode/` |

配置先は `scripts/agent_assets/models.py` の adapter table が唯一の定義源。Codex のみ `CODEX_HOME` 環境変数で instructions root を上書きできる（Skills root は常に `~/.agents/skills/`）。正式対応外 Agent への fallback prompt / asset 配布は行わない。将来 Agent は公式 global paths と自動検証方法が確定してから adapter に追加する。

### 19.4 Bundle digest と managed block render

- SSOT 配下の全 regular file を relative POSIX path 昇順でソートし、各 file について `8-byte big-endian path 長 + path bytes + 8-byte big-endian content 長 + content bytes` を順に SHA-256 へ入力する（長さプレフィックス方式）。SSOT 内の symlink と未定義 file type は validation error。
- digest と期待 block は毎回 SSOT から再計算し、利用者側コピーを入力にしない。digest は SSOT 整合判定専用で、外部互換性を持たない。
- render 済み block は `chronosgraph-bundle` metadata comment に bundle SHA-256 と ingestion mode を記録する。render token は対象へ残してはならない。
- `SAVE_MODE_RULE` は mode 固定文言:

```text
selective: In selective mode, load and follow `chronos-memory-save` when its save trigger applies.
all: In all mode, do not call `memory_save` or `session_flush`; turn-end ingestion owns saving.
```

### 19.5 所有境界

- instructions は marker pair（`<!-- BEGIN CHRONOSGRAPH MANAGED: agent-memory -->` 〜 `<!-- END CHRONOSGRAPH MANAGED: agent-memory -->`）で囲まれた範囲のみ所有する。0 組（新規作成）または 1 組のみ許可し、重複・片側欠損・順序逆転は write 前 error。新 target bytes は常に `prefix + rendered block + suffix` として構築する。
- Skill は同名 directory が正確な sentinel を含む regular file を持つ場合のみ所有。未存在なら create、sentinel 無し・非 regular・内容不一致は collision として拒否。
- Skills root 配下の非所有 entry（他のユーザー管理 Skills を含む）は relative path / `lstat` type / fingerprint（regular file は content SHA-256、symlink は link target bytes、directory は構造的存在）で snapshot し、apply 前後で一致を要求する。unsupported special file は preflight collision。所有 Skill 配下の非 SSOT entry は staging 複製によって保持され、snapshot 検証対象外である（§19.8）。

### 19.6 Preflight（write 前に全対象を検証し、部分更新を許さない）

1. **instructions symlink**: 既存親 directory の symlink、broken、cyclic（ELOOP）、解決先が承認 root 外、non-regular target はすべて preflight error。root 内 leaf symlink は symlink 自体を保持したまま、解決先の regular file を更新対象とする。shared instructions symlink は初期実装では未サポートであり、検出時は collision とする。shared root を許可する将来変更には明示的な opt-in と承認済み root の指定を要する。
2. **legacy prompt 検出**: 安定 heading + versioned byte 長 + SHA-256 の fingerprint をメモリ内で照合し、prompt 本文は出力しない。
   - `selective`: Save / Recall とも手動削除を促す warning のみで継続。
   - `all`: legacy Save は preflight collision として全 write・hook setup 前に拒否（Recall は warning のみ）。legacy Save が残る `selective` → `all` 切替は必ず拒否され、手動削除後の再実行でのみ進行する。
3. **OpenCode `all` hook config**: `opencode.jsonc` / `oh-my-opencode.jsonc` が存在する場合は collision（strict JSON writer は書き換えない）。`opencode.json` 未存在なら plugin のみの minimal JSON を作成、存在すれば `plugin` 配列へ `@yohi/opencode-plugin-chronos-turn-end` を一度だけ追加し、他 key を保持する。

1 対象でも失敗した場合（marker 重複・SSOT 破損・collision 等）は全対象を無変更のまま終了する。

### 19.7 OpenCode `all` モードの registry 前提条件（production のみ）

- 前提: ユーザー所有の `~/.npmrc` が `@yohi:registry=https://npm.pkg.github.com` マッピングと非空の `//npm.pkg.github.com/:_authToken`（`${ENV_VAR}` 参照可）を持つこと。`.npmrc` / `bunfig.toml` / token を create・rewrite・log・persist しない。
- GitHub Packages の package metadata を read-only probe し、401/403 は `registry-probe-access`、その他のネットワーク系 failure は `registry-probe-network`、credential 不備は `registry-probe-credential` として `PluginRegistryPrerequisiteError` で preflight 拒否する。diagnostic に token 値・response body・credential path は含めない。
- dry-run では probe を実行しない（オフライン dry-run を可能にする意図的な例外。network I/O は同期対象の状態検証に含めない）。
- 現行実装の credential 解決源は `~/.npmrc` のみ。Bun 固有の `bunfig.toml` precedence 解決は将来拡張とする。

### 19.8 Transaction（production apply）

適用順序: journal 生成（private temp directory）→ preflight 状態の再検証（TOCTOU 対策）→ Skills / instructions の適用 → hook artifacts（wrapper / `opencode.json`）→ post-write verification → commit。

- **wrapper**: canonical set が `claudecode` または `codex` を含む `all` モードでのみ `scripts/chronos-turn-hook.sh`（Windows は `.cmd`）を作成。2 行目に管理 marker（`# chronosgraph-managed: turn-hook-wrapper format=1` / Windows は `rem ...`）を要求し、marker 無き同名 wrapper は hook collision。interpreter は local `.venv` → `uv` → `python` の順で `scripts/agent_turn_hook.py` を呼ぶ。`scripts/agent_turn_hook.py` 自体は変更しない。
- **Skill**: 対象 parent 内の staging に既存 target を snapshot どおり複製し、`SKILL.md` と `.chronosgraph-managed` のみ SSOT から置換してから atomic swap。
- **instructions**: 同一 directory の temporary file へ permission 保持で書き atomic replace。未存在なら作成する。
- journal 生成後の全例外は rollback を 1 回実行してから `ApplyError` として報告。`build_bundle` / preflight 失敗は journal 生成前に発生するため rollback しない。
- rollback は逆順で実行し、preflight snapshot と現在値が一致する owned path のみ復元。外部変更があった path は触れず backup artifact を保持して報告する。今回作成した path は transaction が作成したことを確認できる場合のみ除去。rollback 自体の失敗も別 category で報告し非ゼロ終了。
- bootstrap は `set -e` により helper 失敗時に `Bootstrap complete!` を表示しない。

### 19.9 Post-write verification

- SSOT bundle digest を**再計算**して preflight 値と照合する（preflight 値を信用しない）。
- 全 target: Skill は SSOT と byte 一致かつ非所有 snapshot 一致、instructions は期待 content と byte 一致（marker 外保持を包含）。

### 19.10 Dry-run

- production と同一の parse / validation / render / 比較を行い、bundle digest と target ごとの `create` / `update` / `unchanged` / diagnostics を出力する。
- staging・temporary file・directory 作成を含む filesystem write を一切行わない。production で失敗する preflight 状態は dry-run も非ゼロ終了する（§19.7 の registry probe のみ例外）。

### 19.11 内部 CLI 契約

```bash
# CSV を受け付ける唯一の口。canonical Agent ID を 1 行 1 件で出力
python scripts/sync_agent_assets.py canonicalize --agents "opencode,claudecode,codex,opencode"

# sync は繰り返し --agent のみ受け付ける（CSV 再分割なし）
python scripts/sync_agent_assets.py sync \
  --repo-root . --mode production --ingestion-mode all \
  --agent claudecode --agent opencode
```

- `--agents` は必須かつ 1 回のみ。空値・空要素・未知 ID（`notcodex` のような substring も含む）を拒否し、canonical order へ正規化して重複除去する。環境変数からの暗黙補完・substring 判定は禁止。
- bootstrap は canonicalize を依存 install・`.env` 作成・MCP 設定生成など全 filesystem side effect より前に 1 回実行し、得た canonical set を dry-run 表示と helper 呼び出しの唯一の入力とする。hook 側は canonical set の厳密な membership のみを使用する。
- 各 selected Agent には `selective` / `all` のいずれでも両 Skills と managed instruction block を同期する。`all` では同じ canonical set に含まれる Agent の hook artifact だけを同一 transaction で同期する。
- `--source=local|remote` は MCP server の実行方式だけを選ぶ。Agent asset は常に実行中 bootstrap と同じ checkout または release tarball の `agent-assets/` から同期し、`--source` で切り替わらない。`--non-interactive` でも Agent は暗黙選択せず、`--agents` を必須とする。
- error / warning 出力は Agent ID・path・phase・action・不一致 category・digest・復旧 artifact 識別子のみ。instructions 本文・他 Skill 本文・prompt 本文・credential は出力しない。preflight 拒否は exit 2、apply / rollback 失敗は exit 1。

### 19.12 コンポーネント構成

| ファイル | 役割 |
|---|---|
| `agent-assets/` | Agent 資産 SSOT（§19.2） |
| `scripts/sync_agent_assets.py` | 内部 CLI エントリポイント（`canonicalize` / `sync`） |
| `scripts/agent_assets/models.py` | Agent ID・mode・adapter・plan 等の型と `parse_agent_csv` |
| `scripts/agent_assets/bundle.py` | SSOT 検証・digest 計算・block render |
| `scripts/agent_assets/preflight.py` | marker 解析・legacy 検出・plan 生成 |
| `scripts/agent_assets/preflight_files.py` | instructions symlink containment・Skill 所有判定・snapshot |
| `scripts/agent_assets/hooks.py` | wrapper / OpenCode plugin 設定の plan と registry probe |
| `scripts/agent_assets/transaction.py` | apply / verify / rollback のファサード |
| `scripts/agent_assets/transaction_*.py` | staging・journal・rollback・post-write verification |
| `scripts/agent_assets/cli.py` | CLI 境界・決定論的 plan 出力・redacted diagnostics |
| `scripts/bootstrap.sh` | `--agents` の 1 回 parse と helper 委譲 |

各新規 Python module は pure 250 行以下を維持し、runtime 依存は標準ライブラリと既存の pyyaml（SKILL.md frontmatter 検証のみに使用）に限る。

### 19.13 テスト

- Unit: `tests/unit/test_agent_asset_sources.py`（SSOT 構造・frontmatter・sentinel）、`tests/unit/test_sync_agent_assets.py`（parser・digest・marker・所有・symlink・legacy・transaction・diagnostics）、`tests/unit/test_bootstrap_agent_assets.py`（CLI 契約・委譲・dry-run・完了メッセージ抑止）、`tests/unit/test_bootstrap_messages.py`（旧案内削除の regression）
- Integration: `tests/integration/test_sync_agent_assets.py`（temporary HOME での e2e・rollback・symlink 分類）、`tests/integration/test_opencode_turn_end_plugin.cjs`（`session.idle` → `scripts/agent_turn_hook.py` の plugin 契約）
- 必須 regression matrix: SSOT の missing / malformed template・Skill layout・sentinel・render token、3 Agent の clean install、同一 SSOT の no-op re-sync、marker 外 instructions と他 Skills の保持、SSOT 更新時の所有範囲だけの更新、mode switch、multi-Agent preflight failure 時の部分更新なし、I/O / post-write verification / hook setup / rollback failure、in-root / shared / root-external / broken / cyclic / parent symlink、legacy Save / Recall の mode guard、dry-run 前後の filesystem snapshot、OpenCode plugin の `session.idle` dispatch を検証する。3 Agent × 2 ingestion mode の clean install・再同期・mode switch・hook artifact は一時 HOME で manual QA も行う。
- fixtures: `tests/fixtures/agent_assets/legacy-save-v1.md` / `legacy-recall-v1.md`（legacy fingerprint 検出の pinned 入力）

### 19.14 要求トレーサビリティとリスク対応

旧設計仕様書（削除済み `2026-08-27-agent-skills-distribution-design`）の要求・受入基準の対応表と主要リスクの緩和策を本節に集約する。要求定義の原文（`REQUIREMENTS_2026-08-14.md`）はリポジトリに存在しないため、内容列がその趣旨を要約する。

#### 要求（Functional Requirements）

| 要件 | SPEC 上の充足箇所 | 内容 |
|---|---|---|
| R1 / R4 / R14 | §19.1、§19.2 | 2 つのメモリ Skill を詳細運用規則の唯一 SSOT とし、旧 system prompt を削除 |
| R2 | §19.3 | 3 Agent（Claude Code / Codex / OpenCode）の global Skills root へ導入 |
| R3 | §19.2、§19.4 | 常時 block を Skill routing と mode guard に限定 |
| R5 / R6 | §19.1、§19.4 | Recall / Save behavior と ingestion mode の意味を維持 |
| R7 / R8 | §19.11、§19.12 | bootstrap 経由で導入済み状態まで完了 |
| R9 | §19.5、§19.6、§19.8 | marker / owned directory / symlink 境界と非所有 entry の snapshot 検証 |
| R10 / R13 | §19.2、§19.4、§19.9 | Repository SSOT から digest 比較で再同期 |
| R11 | §19.8、§19.9、§19.10 | 存在確認、digest、transaction rollback、非破壊性を完了条件化 |
| R12 | §19.3、§19.11 | 正式対応 3 Agent のみ許可 |
| R15 | §19.2（README / `docs/agent-setup-protocol.md` の更新は完了済み） | README・AGENTS・Protocol・bootstrap の旧参照を削除 |
| R16 | §19.10、§19.13 | temporary file も作らない dry-run と filesystem snapshot test |

#### 受入基準（Acceptance Criteria）

| 受入基準 | SPEC 上の充足箇所 | 内容 |
|---|---|---|
| AC1 / AC2 | §19.2、§19.11、§19.12 | 手動 copy 無しの自動導入と minimal instructions |
| AC3 / AC4 / AC5 | §19.1、§19.4、§19.11 | 両 mode の Recall、selective Save、`all` hook を維持 |
| AC6 / AC7 | §19.5、§19.6、§19.8 | marker 外 instructions と他 Skills を snapshot 検証 |
| AC8 / AC9 | §19.6〜§19.9、§19.11 | digest 再同期と setup 完了前検証 |
| AC10 | §19.10、§19.13 | dry-run の write 禁止と filesystem snapshot test |
| AC11 / AC12 | §19.2、README | 旧案内と旧 system prompt source を削除し、既存 copy は read-only 検出 |
| AC13 | §19.1、§19.11 | 正式対応外 Agent へ fallback しない |
| AC14 | §19.1、§19.2、§19.13 | memory API・発火仕様・ingestion mode の回帰防止 |
| AC15 | §19.11、§19.13 | `--agents` の 1 回だけの厳格な parse、canonical set 共有、side effect 前検証 |
| AC16 | §19.5、§19.6、§19.13 | canonical path root containment と shared symlink の collision 拒否 |
| AC17 | §19.8、§19.9、§19.13 | post-write / hook failure および rollback failure を含む transaction rollback |
| AC18 | §19.2、§19.6、§19.13 | legacy prompt warning、selective / `all` 共存 guard、upgrade integration |

#### 主要リスクと緩和策

| リスク | 緩和策 |
|---|---|
| ユーザー管理の同名 Skill を上書き | sentinel 無しの同名 directory は preflight collision（§19.5） |
| 壊れた marker でユーザー本文を誤置換 | marker 重複・片側欠損・入れ子を write 前に拒否（§19.5） |
| 複数 Agent 同期の途中失敗 | 全対象 preflight、staged apply、ChronosGraph 所有部分の rollback（§19.6、§19.8） |
| 外部 root を指す instructions symlink で非所有領域を変更 | canonical path containment、shared root opt-in、preflight collision（§19.6） |
| post-write 検証 / `all` hook setup 失敗による部分更新 | hook artifact を含む transaction journal、逆順 rollback、rollback failure 報告（§19.8） |
| mode 切替で古い Save rules が誤発火 | block と Skill description の mode guard を更新（§19.4） |
| 旧 Save prompt と `all` managed block の併存で Agent が直接保存 | legacy prompt の read-only 検出、warning、`all` preflight collision、手動移行後再実行（§19.6） |
| SSOT 更新漏れ | target と current source の SHA-256 digest を完了時に再照合（§19.9） |
| dry-run の隠れた副作用 | staging を含む write API を呼ばず filesystem snapshot test で保証（§19.10、§19.13） |
| 将来 Agent の不確実な配置仕様 | 公式 global paths と検証方法が確定するまで adapter を追加しない（§19.3） |

---

## 参考文献

- [sui-memory](https://zenn.dev/noprogllama/articles/7c24b2c2410213) — SQLite + FTS5 + Ruri v3 によるローカル長期記憶
- [engram](https://zenn.dev/kimmaru/articles/3dbd92dea9ede8) — sui-memory の MCP サーバー化
- [MAGMA](https://arxiv.org/html/2601.03236v1) — Multi-Graph based Agentic Memory Architecture
- [MCP 仕様](https://modelcontextprotocol.io/) — Model Context Protocol
- [CrewAI Memory](https://docs.crewai.com/en/concepts/memory) — 複合スコアリングの参照実装
- AIエージェントの長期記憶と強化学習プラグイン開発 — コグニティブアーキテクチャ / 複合スコアリング / RL
- [LayerX ccgate (Zenn)](https://zenn.dev/layerx/articles/20260428-ccgate) — Server-defined Prompts / Permission Hook 概念の基礎
- [tak848/ccgate (GitHub)](https://github.com/tak848/ccgate) — ccgate 参照実装
