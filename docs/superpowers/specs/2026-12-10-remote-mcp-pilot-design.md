# Remote MCP Pilot (Issue #386) Design

Status: Approved for limited implementation (HEAD 5805993). Implemented on
`feature/386-remote-mcp-pilot-design`; see §11 for implementation deltas.
Revision 2 (2026-12-10): limited correction for review findings RG-001 to
RG-006 against SDK 1.29.0. Architecture A is unchanged.
Revision 3 (2026-12-10): implementation deltas recorded in §11.

## 1. Intent

Let ChronosGraph run as an explicitly enabled, authenticated remote MCP
service on operator-owned infrastructure so that two independent OpenCode
2.4.2 client sessions share memory in one synthetic project, while the
existing stdio server stays byte-for-byte compatible. The result is an
upstream runtime and deployment contract that Eternal can admit
(`yohi/eternal` SPEC §3.2–§3.5) without reimplementing ChronosGraph logic.

## 2. Owner decisions (fixed inputs)

| Topic | Decision |
| --- | --- |
| Authentication | Scoped static Bearer token (option A). OAuth is a future extension. |
| SDK | Stay on MCP SDK v1; SDK 1.29.0 is the implementation baseline. No new runtime dependencies. |
| Primary client | OpenCode 2.4.2. Two independent client sessions sharing memory is a mandatory acceptance criterion. |
| Secondary client | Claude Code: additional compatibility check, not mandatory. |
| Transport | Stateless Streamable HTTP. No automatic switch to stateful mode. |
| Credential model | Principal, single project, tool scope, expiry, revocation per credential. |
| Remote tools | `memory_save`, `memory_search` only. |
| Project identity | Derived server-side from the credential; caller input can never widen it. |
| Responsibility split | Eternal owns ingress, TLS, secret injection, host and volumes; ChronosGraph owns transport, authn/authz, storage semantics, runtime behavior. |

### 2.1 Gate and acceptance stages (Owner decisions for approval, RG-006)

The stages are independent states. Passing one never implies the next.

| Stage | Scope | Evidence | Passing it permits |
| --- | --- | --- | --- |
| A. SDK Compatibility Gate | SDK 1.29.0, stateless Streamable HTTP, Bearer auth, auth context propagation into tools, process-lifespan ownership | Plan Task 1 tests with the Python SDK client | Continuing the Owner-approved limited implementation (Tasks 2–8). Failure stops dependent tasks and returns to the Owner. |
| B. Application Integration | Save/search, project binding, denial matrix, restart persistence, limits, sanitization, backup | Plan Tasks 3–6 automated tests | Nothing beyond completing the implementation; final acceptance stays open. |
| C. Actual Client Acceptance | OpenCode 2.4.2, two independent sessions, Bearer auth, `protocol: "legacy"`, retrieval after session end and runtime restart | Plan Task 9 (separate Owner approval) | Pilot final acceptance. While Task 9 is NOT_RUN, the pilot is not accepted. |
| D. Eternal Deployment Admission | Exact artifact, environment, credentials, exposure, real evidence (Eternal SPEC §3.2) | Eternal-side process | Live deployment. Separate Owner approval. |

Rules

- Task 1 success is SDK compatibility only, never OpenCode compatibility.
- If OpenCode fails in Task 9, record the failure as an unproven pilot and
  return any change of approach (including stateful mode) to the Owner.
- Stateless-to-stateful switching is never automatic.
- This document's acceptance is not implementation approval.

## 3. Goals, non-goals, anti-goals

Goals

- Opt-in remote entry point, disabled by default and fail-closed.
- Authenticated, per-request project/tool authorization with explicit
  rejection of unsupported arguments.
- Long-lived process-owned runtime: initialization, readiness, bounded
  concurrency, timeouts, graceful shutdown, sanitized logs and errors,
  no runtime egress.
- Reproducible container build contract with pinned base image, lockfile
  and embedding model revision; backup/restore/rollback documented and tested.
- Upstream deployment interface document for Eternal.

Non-goals

- OAuth, dynamic client registration, protected resource metadata.
- MCP revision 2026-07-28 (requires a future SDK migration, see #356 long-term).
- Remote `memory_save_url`, `memory_search_graph`, `memory_delete`,
  `memory_prune`, `memory_stats`, `session_flush`, MCP resources, dashboard.
- Multi-tenant isolation claims, multiple projects per credential,
  Postgres/Supabase/Neo4j/Redis/OpenAI/LiteLLM in remote mode.
- In-app TLS (terminated by Eternal ingress), image publishing to a registry,
  live deployment, data migration, #379–#384, PR #385.

Anti-goals (failure even if it "works")

- Any change to stdio behavior, tool signatures, lifecycle, logging or
  configuration defaults.
- A stdio-to-HTTP relay or proxy.
- Cross-project disclosure or mutation through any reachable path.
- Silent acceptance or silent dropping of an argument (e.g. `memory_type`,
  #377).
- Remote mode reaching Hugging Face, paid APIs or telemetry at runtime.
- Tokens, content, queries, tags, memory ids or raw exception text in remote
  responses or logs.
- Reintroducing `mcp_gateway/` or a generic policy gateway (ChronosGate #354).

## 4. Current state (inspected at 6eaf561, SDK 1.29.0)

- `context_store/__main__.py` calls `mcp.run()` (stdio only). `server.py`
  defines one global `FastMCP` with 8 tools and 2 resources around a shared
  `ChronosServer` instance; startup happens in the FastMCP lifespan and loads
  the embedding model through `_check_vector_dimension()`.
- #356 is already mitigated in code: `mcp[cli]>=1.0.0,<2.0.0`, locked at
  1.29.0. The issue remains open only for the long-term v2 migration.
- SDK 1.29.0 facts that constrain this design (all CONFIRMED by source):
  - `lowlevel/server.py:661`: `Server.run()` enters `self.lifespan(self)` on
    every call; `streamable_http_manager.py:212-229` calls `run()` once per
    HTTP request in stateless mode. A FastMCP `lifespan` is therefore a
    per-request scope there.
  - `fastmcp/server.py:1048`: `streamable_http_app()` sets the Starlette
    lifespan to `session_manager.run()`; `StreamableHTTPSessionManager.run()`
    raises `RuntimeError` when started twice (`streamable_http_manager.py:133`).
  - `fastmcp/server.py:311`: FastMCP registers `call_tool(validate_input=False)`,
    so the low-level JSON Schema validation does not run.
    `func_metadata.py:48-66`: `ArgModelBase` keeps pydantic's default
    `extra="ignore"`, so unknown arguments are silently dropped.
  - `fastmcp/tools/base.py:117`: tool failures, including pydantic
    `ValidationError` (which carries `input_value`), become
    `ToolError(f"Error executing tool {name}: {e}")`, returned to the client.
  - `lowlevel/server.py:791-794`: other handler exceptions become
    `ErrorData(code=0, message=str(err))`.
  - `shared/session.py:383`: request validation failures are logged at
    WARNING with the full exception text; the response is the fixed
    `INVALID_PARAMS` "Invalid request parameters".
  - `streamable_http.py:496,504`: malformed JSON or JSON-RPC bodies get an
    HTTP 400 whose message embeds `str(e)` (input values).
  - Supported protocol revisions: up to `2025-11-25`.
- `LocalModelEmbedding` (`embedding/local_model.py`) runs `encode` on its own
  `ThreadPoolExecutor(max_workers=1)`; when `dimension` is configured it
  reports that value without checking the model's real output size.
- `project` is an optional caller argument. `None` means "all projects" for
  search and stats; `"."` resolves through the server cwd's git root;
  other values are lowercased basenames. `memory_delete(memory_id)` and
  `memory://projects` ignore project boundaries.
- Project boundary review of internal paths:
  - Deduplicator and GraphLinker semantic edges call `vector_search(project=memory.project)`.
  - Temporal edges and `_get_previous_memories` filter by project, except
    that a shared `session_id` links across projects (remote tools never set
    `session_id`, so not reachable remotely).
  - Retrieval: vector and keyword search take `project`; graph traversal does
    not, but `_filter_fused_by_project` removes out-of-project results before
    `top_k` and before `post_processor` records access.
  - Consolidator skips candidates whose project differs.
  - Conclusion: existing implementation is adequate when `project` is always
    a non-`None` server-bound value. No reimplementation; add regression tests.
- The ingestion pipeline uses compensation (`delete_memory` rollback), not a
  single transaction spanning memory row, vector and graph edges; existing
  log lines include memory ids and exception text (`pipeline.py:537-597`).
- `memory_search(memory_type=...)` is accepted and ignored with a warning (#377).
  `memory_search_graph` has known semantic gaps (#378).
- Clients available locally: `opencode v2.4.2`, Claude Code `2.1.337`.
  OpenCode remote config supports `headers`, `oauth: false`, and
  `protocol: auto | legacy | 2026-07-28` (per OpenCode docs, not observed).

## 5. Approaches considered

| Approach | Trade-off | Verdict |
| --- | --- | --- |
| A. Separate remote `FastMCP` instance in a new `context_store/remote/` package, reusing `ChronosServer`, with only the two remote tools | Stdio object untouched; remote surface is explicit by construction; small duplication of two tool wrappers | **Selected** |
| B. Add `--transport streamable-http` to the existing global `mcp` and hide tools by policy | One server object, but every existing tool/resource becomes reachable unless every path is filtered; easy to leak a new tool later | Rejected |
| C. Upgrade to MCP SDK v2 / FastMCP 4 for revision 2026-07-28 | Native newest protocol, but a major migration contradicts the Owner's dependency policy and enlarges risk | Deferred |

Session mode: stateless + JSON response, because each HTTP request is
re-authenticated, revocation needs no session invalidation, and restart
semantics are trivial. If Stage A or Stage C fails, the change of approach
is an Owner decision (§2.1); stateful mode is not adopted automatically.

## 6. Design

### 6.1 Entry point, opt-in and offline runtime

- New console script `context-store-remote = "context_store.remote.__main__:main"`.
  `context-store` (stdio) is not modified.
- `context_store/remote/__main__.py` imports only the standard library,
  `pydantic-settings` config and `context_store.remote.credentials` at module
  level. Everything that can import `huggingface_hub`, `transformers` or
  `sentence_transformers` (`context_store.server`, orchestrator, embedding)
  is imported lazily after the offline check.
- Offline enforcement (before any lazy import):
  - `HF_HUB_OFFLINE` and `TRANSFORMERS_OFFLINE` unset → set to `"1"`.
  - Set to `"1"` → accepted.
  - Any other value (including `"0"`, `"false"`, empty) → refuse to start.
- The process refuses to start (exit code 2, sanitized one-line message
  naming only the failed check) unless all of the following hold:
  - `REMOTE_ENABLED=true`
  - offline variables satisfy the rule above
  - `LOG_LEVEL` is not `DEBUG`
  - pilot profile: `STORAGE_BACKEND=sqlite`, `CACHE_BACKEND=inmemory`,
    `EMBEDDING_PROVIDER=local-model`
  - `LOCAL_MODEL_NAME` is an absolute path to an existing directory that
    contains `modules.json`, `config.json` and `chronos-model.json`
    (identity manifest `{"repo_id", "revision", "dimension"}`); hub ids are
    rejected
  - the manifest `revision` equals `REMOTE_MODEL_REVISION` and the manifest
    `dimension` equals `EMBEDDING_DIMENSION`
  - `REMOTE_ALLOWED_HOSTS` is non-empty
  - the credential registry loads as VALID (§6.3), its path is not a
    single-file mount point (checked via `/proc/self/mountinfo`)
- During runtime start (§6.5), after the model loads, an embedding probe of a
  fixed string must return exactly `EMBEDDING_DIMENSION` floats, and the
  existing `_check_vector_dimension()` must pass; otherwise start fails.
- A missing or incomplete local model fails startup; nothing is downloaded.
  Eternal's network egress denial remains required as defense in depth.
- New optional extra `remote = ["context-store-mcp[embedding-local]"]`
  (composition only, no new packages). Stdio model loading is unchanged.

### 6.2 Configuration (`Settings`, env prefix `""`, all new, all defaulted)

| Variable | Default | Meaning |
| --- | --- | --- |
| `REMOTE_ENABLED` | `false` | Master switch |
| `REMOTE_HOST` | `127.0.0.1` | Bind address (container sets `0.0.0.0` on a private network) |
| `REMOTE_PORT` | `8765` | Bind port |
| `REMOTE_PATH` | `/mcp` | Streamable HTTP endpoint |
| `REMOTE_CREDENTIALS_FILE` | `""` | Registry path inside a dedicated read-only directory mount |
| `REMOTE_ALLOWED_HOSTS` | `[]` | Exact `Host` values accepted (DNS rebinding protection always on) |
| `REMOTE_ALLOWED_ORIGINS` | `[]` | Accepted `Origin` values; requests without `Origin` are allowed (non-browser clients), any other `Origin` is rejected |
| `REMOTE_MAX_CONCURRENT_REQUESTS` | `8` | Work slots (§6.5); excess gets tool error `busy` |
| `REMOTE_REQUEST_TIMEOUT_SECONDS` | `30` | Response deadline per tool call |
| `REMOTE_MAX_REQUEST_BODY_BYTES` | `262144` | Enforced by the request guard and passed to SDK `max_request_body_size` |
| `REMOTE_SHUTDOWN_GRACE_SECONDS` | `50` | Total shutdown budget split between uvicorn graceful wait, limiter drain and dispose margin (§11) |
| `REMOTE_MODEL_REVISION` | `""` | Expected model revision; must match the manifest |

Existing settings keep their names and defaults.

### 6.3 Credential registry, token verification and rotation

File format (JSON, contains hashes only, never raw tokens):

```json
{
  "version": 1,
  "projects": ["pilot-synthetic", "pilot-denied"],
  "credentials": [
    {
      "id": "cred-opencode-a",
      "principal": "opencode-a",
      "token_sha256": "<64 hex>",
      "project": "pilot-synthetic",
      "tools": ["memory_save", "memory_search"],
      "expires_at": "2027-03-31T00:00:00Z",
      "revoked": false
    }
  ]
}
```

Content rules

- Tokens are random, at least 32 bytes, base64url, prefixed `cgr_`. Helpers
  `context-store-remote credential-hash` (token on stdin → SHA-256) and
  `credential-generate` (prints a new token and its hash once) write no files.
  Creating real credentials stays an operator action.
- Unique `id` and hash; `project` matches `^[a-z0-9][a-z0-9_-]{0,63}$`,
  equals `normalize_project_name(project)`, and is listed in `projects`;
  `tools` is a non-empty subset of the remote tool set; `expires_at` is
  timezone-aware; `version == 1`. Any error rejects the whole file.

Single registry state (shared by startup, authentication and readiness)

- `CredentialRegistry.refresh() -> RegistryStatus` is the only code path that
  reads the file. It `stat`s the path; when the signature
  `(st_ino, st_mtime_ns, st_size)` is unchanged it returns the cached status.
  Otherwise it reads the file through one opened descriptor, compares the
  `fstat` signature before and after reading, parses, validates, builds a new
  immutable snapshot and publishes it with a single reference assignment
  under an `asyncio.Lock`. Readers never see a partial snapshot.
- Status values: `VALID`, `MISSING`, `UNREADABLE`, `INSECURE_PERMISSIONS`,
  `MALFORMED` (JSON), `INVALID_SCHEMA`. Logs carry only the status code.
- Callers:
  - startup: `refresh()` must return `VALID`, else exit 2;
  - `RegistryTokenVerifier.verify_token`: calls `refresh()` first; any status
    other than `VALID` denies every token (old credentials are never used);
  - `/readyz`: calls `refresh()`; non-`VALID` means 503.
- Recovery: the first `refresh()` that observes a changed signature and valid
  content returns to `VALID` for both authentication and readiness.
- Effect: revocation or expiry applies to the next HTTP request; in-flight
  work finishes as described in §6.5. Stateless mode keeps no sessions.

Permissions and placement

- The registry file must not be group- or world-writable and must be owned
  by the runtime UID or root; its directory must not be world-writable. The
  runtime UID/GID is `10001:10001`; the file is readable by that UID
  (recommended `0440`, group `10001`).
- The registry lives in a dedicated directory mounted read-only
  (container path `/run/chronos/credentials/`, file `registry.json`).
  A single-file bind mount is unsupported: after a host-side atomic rename
  the container can keep reading the old inode, so revocation would not
  apply. Startup refuses a registry path that is itself a mount point.
- Host-side rotation: write `registry.json.tmp` in the same directory,
  `fsync`, set mode/owner, then `rename` over `registry.json`.

Auth wiring

- `AuthSettings` is configured only because the SDK requires it with a
  verifier (`issuer_url` = first allowed host URL, `resource_server_url=None`,
  no required scopes); no OAuth metadata routes are mounted. The 401
  response carries `WWW-Authenticate: Bearer` without `resource_metadata`.
  Clients must set `oauth: false` (OpenCode) to avoid OAuth discovery.
- `AccessToken(token="<redacted>", client_id=id, subject=principal,
  scopes=tools, expires_at=epoch, claims={"project": project})`.

### 6.4 Remote MCP surface, argument validation and authorization

`build_remote_app(settings, runtime, registry) -> Starlette` creates a
dedicated `FastMCP("chronos-graph", stateless_http=True, json_response=True,
token_verifier=RegistryTokenVerifier(registry), auth=...,
transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=True,
allowed_hosts=..., allowed_origins=...), max_request_body_size=...,
streamable_http_path=REMOTE_PATH)` with **no FastMCP `lifespan`** (the SDK
default no-op runs per request; see §6.5).

Advertised tools (registered with `@remote_mcp.tool()` so `tools/list`
schemas are generated by the SDK; names and core arguments match stdio):

- `memory_save(content, source: Literal["conversation", "manual"] =
  "conversation", project: str | None = None, tags: list[str] | None = None,
  importance: float | None = None)`
- `memory_search(query, project: str | None = None, top_k: int = 10,
  max_tokens: int | None = None)`. `memory_type` is not offered (#377).

Call dispatch (RG-002, RG-005): after constructing the FastMCP instance,
`build_remote_app` replaces the low-level handler
`remote_mcp._mcp_server.request_handlers[types.CallToolRequest]` with
`RemoteToolDispatcher.handle(req: types.CallToolRequest) -> types.ServerResult`.
FastMCP's `call_tool` and pydantic argument models are never executed for
remote calls, so arguments cannot be dropped and `ToolError` text cannot
leak. Steps per call:

1. Unknown tool name → error `unknown_tool`.
2. Validate `req.params.arguments` (raw dict, before anything discards
   keys) against a strict per-tool model `MemorySaveArgs` / `MemorySearchArgs`
   (`ConfigDict(extra="forbid", strict=True)`, `source` literal, `top_k`
   `1..50`, `max_tokens` `>= 1`, tags reuse the existing pattern
   `^[a-zA-Z0-9_-]+$`, max 50 chars). Any failure → `invalid_arguments`;
   the `ValidationError` is discarded without logging.
3. `authorize(tool, requested_project, get_access_token())`: missing token or
   tool not in scopes → `forbidden`; `requested_project` given (after
   whitespace strip) and not equal to the credential project (including
   `"."`, paths, case variants, unknown names) → `project_not_authorized`.
4. Run the `ChronosServer` method with the effective project through the
   work limiter (§6.5).
5. Success → `CallToolResult(content=[TextContent(text=<existing JSON>)],
   isError=False)`.

Client error contract (tool-level, `isError: true`, text is exactly one of):
`unknown_tool`, `invalid_arguments`, `forbidden`, `project_not_authorized`,
`busy`, `timeout`, `internal_error`. Protocol-level errors keep their MCP
codes; their messages are fixed (§6.5). Rejected calls perform no save, no
search and no access-record update. `tools/list` returns both tools to every
credential.

The stdio server, its FastMCP instance and its argument handling are not
modified.

### 6.5 Process runtime, HTTP surface, limits and sanitization

Process lifespan ownership (RG-001)

- `RemoteRuntime(server: ChronosServer, settings)` owns the `ChronosServer`
  and therefore the `Orchestrator` for the whole process. The SDK
  per-request lifespan owns nothing.
- `build_remote_app` takes the Starlette app returned by
  `remote_mcp.streamable_http_app()` and replaces
  `app.router.lifespan_context` with `process_lifespan`, which composes, in
  order:
  1. `await runtime.start()` — `ChronosServer.startup()` (existing lazy init:
     migrations, dimension check, model load), then the embedding probe;
     on any exception `runtime.stop()` is awaited (idempotent cleanup of a
     partially created orchestrator) and the exception propagates so uvicorn
     exits non-zero.
  2. `async with remote_mcp.session_manager.run():` — started exactly once,
     here only; the SDK's own `lambda app: session_manager.run()` is thereby
     replaced, not duplicated.
  3. state `READY` while yielding.
  4. on exit: state `DRAINING`; leave the session manager context; await
     `WorkLimiter.drain(REMOTE_SHUTDOWN_GRACE_SECONDS)`; then
     `runtime.stop()` → `ChronosServer.shutdown()` disposes the orchestrator
     exactly once; state `STOPPED`.
- States: `STARTING → READY → DRAINING → STOPPED`, and `STARTING → FAILED`.
- `ChronosServer.shutdown()` is a new idempotent public method used only by
  the remote runtime; the stdio `_server_lifespan` is unchanged.

HTTP surface

- Routes: `POST/GET/DELETE {REMOTE_PATH}` (SDK, auth required),
  `GET /healthz` (liveness: `{"status":"ok"}`), `GET /readyz`
  (`{"status":"ready"|"not_ready"}`, 200/503, no details). Health routes are
  unauthenticated and intended for the private network.
- Readiness is `ready` only when: runtime state is `READY`,
  `registry.refresh()` is `VALID`, and `Orchestrator.health_check()`
  (reads `get_vector_dimension()` with a 2s timeout) succeeds.
- uvicorn runs with `proxy_headers=False`, `server_header=False`,
  `access_log=False`,
  `timeout_graceful_shutdown=REMOTE_REQUEST_TIMEOUT_SECONDS + 2` (§11);
  forwarded headers are never trusted.

Request guard (pure ASGI, wraps `REMOTE_PATH` only, outside the SDK)

- For `POST`, reads the body up to `REMOTE_MAX_REQUEST_BODY_BYTES` (larger →
  413, fixed body), parses JSON and validates it with
  `types.JSONRPCMessage.model_validate`. Failure → HTTP 400 JSON-RPC error
  with code `-32700` (parse) or `-32600` (invalid request) and fixed message
  `"Invalid request"`. Valid bodies are replayed unchanged to the SDK. This
  prevents the SDK's `Parse error: {e}` / `Validation error: {e}` responses.

Work limiter, timeout and cancellation

- `WorkLimiter(max_slots=REMOTE_MAX_CONCURRENT_REQUESTS)`: a dispatcher call
  must acquire a slot without waiting; none free → tool error `busy`.
  (No HTTP-level 503 for MCP calls; health routes are not limited.)
- The `ChronosServer` call runs as a separate task registered in the limiter.
  The dispatcher waits for it with `asyncio.wait_for(asyncio.shield(task),
  REMOTE_REQUEST_TIMEOUT_SECONDS)`.
  - Deadline exceeded → response `timeout`; the task is **not** cancelled and
    keeps its slot until it finishes, so timed-out work counts against the
    limit and cannot accumulate beyond `max_slots`.
  - Rationale: `asyncio` cancellation does not stop a running executor
    thread (`LocalModelEmbedding` uses a 1-worker pool), and cancelling a
    save mid-pipeline would exercise compensation paths unpredictably.
- A `timeout` on `memory_save` means "outcome unknown": the memory may or may
  not be committed. Clients must not assume it was not saved; retrying may
  create a near-duplicate that deduplication may or may not merge (dedup is
  similarity-based, not an idempotency key).
- Client disconnect does not cancel accepted work. MCP
  `notifications/cancelled` cannot reach a stateless request. Both are
  documented limitations.

Shutdown and termination

- SIGTERM: uvicorn stops accepting connections and waits up to the grace
  period for open responses; `process_lifespan` then drains limiter tasks up
  to the same deadline, cancels any remaining tasks, and disposes the
  orchestrator (WAL checkpoint).
- Guarantee scope: work that finishes within the grace period is complete;
  work cancelled after it, or killed by SIGKILL/OOM, may leave a memory
  without some graph edges or vectors because the pipeline uses compensation
  rather than one transaction. SQLite transactions themselves remain atomic
  (WAL). Container `stop_grace_period` must exceed the grace period.

Log and error sanitization (RG-005)

- Remote log boundary: the remote entry point installs one root handler with
  `RemoteLogFilter`. Records from `context_store.remote.*` pass unchanged
  (these loggers only ever emit allow-listed fields). Records from any other
  logger (`context_store.*`, `mcp.*`, `uvicorn.*`, root) below WARNING are
  dropped; at WARNING or above they are rewritten to
  `"<logger> <LEVEL> <exception class name or '-'>"` with `args`,
  `exc_info`, `exc_text` and `stack_info` cleared. This covers the SDK's
  validation warning, pipeline memory-id lines and uvicorn errors without
  editing stdio-shared log statements.
- `LOG_LEVEL=DEBUG` is refused in remote mode (§6.1).
- Audit log `context_store.remote.audit`, one line per tool call, allowed
  fields only: timestamp, credential id, principal, tool, decision
  (`allowed` or the error code), duration in ms, result count (search) and
  saved count (save). Never: token, content, query, tags, memory ids,
  exception text.
- Response boundary: tool calls only return the fixed codes of §6.4; the
  request guard fixes HTTP 400 bodies; `INVALID_PARAMS` from
  `shared/session.py` is already fixed text; the dispatcher catches every
  exception, so `lowlevel/server.py:794` `str(err)` is unreachable for tool
  calls.
- Stdio logging and error behavior are unchanged.

Egress

- Runtime needs no outbound connections. Offline enforcement (§6.1) covers
  the model; URL ingestion is not exposed. The deployment contract states
  "no egress" for Eternal to enforce at the network layer.

### 6.6 Runtime artifact

- `docker/remote/Dockerfile`: multi-stage; base `python:3.12-slim` pinned by
  digest; `uv sync --frozen --no-dev --extra remote`; CPU-only torch is a
  builder concern if the lockfile resolves CUDA wheels (record image size);
  the build stage downloads the embedding model at a required build argument
  `MODEL_REVISION` into `/opt/models/ruri-v3-310m` and writes
  `chronos-model.json`; runtime sets `LOCAL_MODEL_NAME=/opt/models/ruri-v3-310m`,
  `EMBEDDING_DIMENSION=768`, `REMOTE_MODEL_REVISION=$MODEL_REVISION`,
  `HF_HUB_OFFLINE=1`, `TRANSFORMERS_OFFLINE=1`.
  Runtime user `10001:10001`; data volume `/data`
  (`SQLITE_DB_PATH=/data/memories.db`); credentials directory
  `/run/chronos/credentials/` mounted read-only with
  `REMOTE_CREDENTIALS_FILE=/run/chronos/credentials/registry.json`;
  read-only root filesystem compatible (writable `/data`, `/tmp` tmpfs);
  `HEALTHCHECK` on `/readyz`; `ENTRYPOINT ["context-store-remote"]`.
- `docker/remote/compose.example.yml`: reference only (no secrets, loopback
  publish, resource limits `cpus`/`mem_limit`, `stop_grace_period: 60s` (§11),
  credentials as a directory mount `:ro`). Eternal owns real composition.
- Provenance: the contract is "full source commit + `docker build` with the
  pinned base digest, `uv.lock` and `MODEL_REVISION`". Registry publishing
  and attestations are a separate Owner decision.

### 6.7 State, backup, restore, rollback

- One writer process per database file; no network filesystems.
- Backup: `context-store-remote backup --output PATH` uses the SQLite online
  backup API on a separate read connection (consistent while running; does
  not copy the live main file). Output file permissions `0600`.
- Restore: stop service, place the backup file as `/data/memories.db` in an
  isolated volume, start, verify synthetic memory via search.
- Rollback: migrations are forward-only. Rolling back the image is allowed
  only when the stored schema version is unchanged between artifacts;
  otherwise restore the pre-upgrade backup with the previous artifact.
- Embedding identity: model repo, revision and dimension 768 are recorded in
  the manifest and the contract; startup enforces them (§6.1) and
  `_check_vector_dimension()` refuses stored-dimension mismatches.

### 6.8 Documentation

- `docs/remote-mcp.md`: the upstream deployment interface for Eternal,
  mapped field-by-field to Eternal SPEC §3.2 (identity, artifact, runtime,
  MCP interface, network, authorization, secrets, state, availability,
  observability, economics), the stage model of §2.1, client configuration
  examples (OpenCode with `protocol: "legacy"`, `oauth: false`,
  `headers.Authorization: "Bearer {env:CHRONOS_REMOTE_TOKEN}"`; Claude Code
  `--transport http --header`), credential rotation and directory-mount
  constraints, the error-code contract, timeout/termination semantics,
  failure modes and limitations, and a verification record.
- `SPEC.md` §7.1.1: replace "future" text with the remote mode summary and
  a link; §12 adds the new variables. `docs/configuration.md` gets the table.

## 7. MCP interface contract (for Eternal)

| Item | Value |
| --- | --- |
| Transport | Streamable HTTP, stateless, JSON responses, single endpoint `REMOTE_PATH` |
| Protocol revisions | `2025-11-25`, `2025-06-18`, `2025-03-26` (SDK 1.29 negotiation). Not `2026-07-28`. |
| Client setting | OpenCode 2.4.2: `mcp.servers.<name>` form with `oauth: false`; `protocol: "legacy"` recommended, `auto` observed to fall back to legacy (Task 9). The flat `mcp.<name>` form loses `protocol`. |
| Auth | `Authorization: Bearer cgr_…`; 401 for missing/unknown/revoked/expired or when the registry is not VALID |
| Host/Origin | Exact allow-lists; violations rejected by the SDK |
| Tools | `memory_save`, `memory_search`; unknown arguments rejected |
| Tool errors | `unknown_tool`, `invalid_arguments`, `forbidden`, `project_not_authorized`, `busy`, `timeout`, `internal_error` |
| Credentials mount | Directory, read-only; atomic rename rotation; single-file mount unsupported |

## 8. Acceptance criteria mapping

| Issue criterion | Stage | Evidence produced by the plan |
| --- | --- | --- |
| Implementation/SDK inspected; stdio preserved | A, B | §4; existing `test_server.py`/`test_main.py` unchanged and passing; new test asserts stdio tool set, entry point and lifespan unchanged |
| Opt-in + transport/client/auth contract tested | A, B | Task 1 SDK gate; Task 4 startup refusal tests; Task 9 for OpenCode (C) |
| Authorized save/search; denials without mutation | B | Task 3/5 tests incl. unknown arguments, invalid `source`, bad Host/Origin; row counts and access records unchanged |
| Two sessions share memory incl. after session end and restart | B, C | Task 5 with SDK clients (B); Task 9 with OpenCode 2.4.2 (C, Owner-gated, NOT_RUN until approved) |
| Limits, readiness, dependency failure, cancellation, shutdown, sanitized logs | A, B | Task 1 lifespan tests; Task 3 limiter/timeout/readiness/sanitization tests |
| Storage/embedding compatibility; backup/restore/rollback | B | Task 4 model checks; Task 6 backup/restore test; documented rollback rule |
| Immutable artifact / reproducible build | B | Task 7 Dockerfile and static contract tests; build, offline run and rotation in a container NOT_RUN unless approved |
| Checks, NOT_RUN/UNKNOWN, residual risks recorded | all | Verification record in `docs/remote-mcp.md` (Task 8) |

Stage D (Eternal admission) is outside this plan.

## 8a. SDK security advisories (Task 1 evaluation)

| Advisory | Affects 1.29.0 | Status in this design |
| --- | --- | --- |
| GHSA-fmmv-w9g8-j3gc (unbounded request bodies) | Partly: Streamable HTTP already capped (4 MiB) in 1.29.0; SSE and OAuth AS routes fixed in 1.29.1 | Not exposed: no SSE or OAuth AS routes are mounted; `max_request_body_size=262144` plus the request guard cap bodies before parsing (tests `test_sdk_body_limit_returns_413`, request guard 413) |
| GHSA-84m7-p3x7-pcfv (stateful session accumulation) | Only in stateful mode | Not affected: `stateless_http=True`; test asserts no server instances are retained |
| GHSA-w4fh-qvv9-3v23 (token audience not checked) | Only with a shared authorization server | Not affected: tokens are server-local registry hashes, never issued by an authorization server shared with other services |

Decision: stay on `mcp==1.29.0`. Upgrading to 1.30.0 (the latest 1.x) is
blocked in the shared lockfile because the dev dependency `semgrep` (latest
1.189.0) pins `mcp==1.29.0`; resolving 1.30.0 downgrades semgrep to 1.79.0.
Revisit when semgrep relaxes the pin. Enabling stateful mode, SSE, or OAuth
would reopen these advisories and requires the upgrade first.

## 9. Residual risks and unverified items

Confirmed facts are in §4. The following are not yet observed:

- OBSERVED (Task 1, SDK 1.29.0): inside a replaced low-level `CallToolRequest`
  handler in stateless mode, both `get_access_token()` and
  `remote_mcp._mcp_server.request_context.request.user.access_token` return
  the verified token; the composed process lifespan starts once and stops
  once across multiple clients; no server instances are retained.
- OpenCode `auto` probe handling against SDK 1.29 — mitigated by requiring
  `legacy`; may be recorded in Task 9.
- OpenCode 2.4.2 and Claude Code live behavior — Task 9, Owner-gated.
- Image size, CPU-only torch resolution, base digest, model revision,
  offline container start, container credential rotation — Task 7, NOT_RUN
  until a build is approved.
- Backup/restore on a live instance — Task 6 test.

Residual risks:

- Replacing the low-level `CallToolRequest` handler relies on
  `FastMCP._mcp_server.request_handlers`, a private attribute in SDK 1.29;
  pinned by the SDK range and covered by Task 1/3 tests.
- Static tokens have no audience binding beyond this server; leakage risk is
  bounded by single-project scope, expiry and file-based revocation.
- Same-project principals can archive each other's near-duplicates via
  deduplication (intended sharing semantics, documented).
- Timed-out saves have unknown outcome; retries are not guaranteed
  idempotent.
- Forced termination may leave partial pipeline artifacts (§6.5).
- Single process, single SQLite writer: no horizontal scaling.

## 10. Calls made without Owner input (please check)

1. Separate `context-store-remote` entry point instead of a flag on `context-store`.
2. JSON credential registry with SHA-256 hashes, reloaded on file change.
3. Optional `project` argument kept on remote tools for skill compatibility;
   mismatches rejected.
4. Health endpoints unauthenticated on the same port.
5. Remote pilot profile enforced at startup (sqlite + inmemory + local-model only).
6. Default port 8765, concurrency 8, timeout 30s, body 256 KiB.
7. No registry publishing; source-commit build contract only.
8. Remote tool calls dispatched by a replaced low-level handler (§6.4).
9. Timed-out work is not cancelled and keeps its slot (§6.5).
10. Non-remote log records are reduced to logger/level/exception class (§6.5).
11. Credentials directory path `/run/chronos/credentials/registry.json`.

## 11. Implementation deltas (revision 3)

Rulings made during implementation. Each one keeps the approved
architecture and authorization boundary.

- Shutdown budget (S3): `REMOTE_SHUTDOWN_GRACE_SECONDS` defaults to 50 and is
  the total budget. uvicorn waits `REMOTE_REQUEST_TIMEOUT_SECONDS + 2`, the
  limiter drains for the remainder minus a 5-second dispose margin, and
  startup requires a total of at least the request timeout plus 8. Container
  `stop_grace_period` is 60s. A running embedding thread cannot be
  interrupted; dispose waits for it, bounded by the container kill.
- Registry (S2): permissions and owner are checked on every `refresh()`, not
  only when the content signature changes.
- Search failures (S6): `memory_search` gains a remote-only `strict` flag
  (`ChronosServer` → `Orchestrator` → `RetrievalPipeline`) that raises
  `SearchSourceError` instead of degrading. Stdio never passes it, so its call
  shape and behavior are unchanged. Zero results stay a success.
- `ChronosServer(settings=None)` accepts injected settings. The remote entry
  point builds `Settings(_env_file=None)` so a working-directory `.env` is
  never read.
- Ingestion guard rejections (`ContentRejected`) map to `invalid_arguments`
  without a reason. The fixed error-code list is unchanged.
- Log boundary: library loggers that own handlers with `propagate=False`
  (torch, transformers) are redirected through the root filter at install time
  and again after the runtime starts. Warnings are captured. The audit line
  adds `ts`, and the audit logger stays at INFO at any `LOG_LEVEL`.
- Success payloads (S5): `memory_save` returns the existing stdio JSON as §6.4
  requires. That JSON includes the caller's own stored memory and its
  embedding vector. A minimal remote save response is left to the Owner.
- Container: final-stage `WORKDIR /data`, because `LifecycleManager` writes a
  relative `.lifecycle.lock` and the root filesystem is read-only. A
  per-Dockerfile ignore file allow-lists the build context. The lockfile
  resolves CUDA-enabled torch, which makes the image 10.4 GB uncompressed; a
  CPU-only lock is left to the Owner.
- SDK (S1): stays on `mcp==1.29.0` (§8a).
- Concurrent saves (final review): the dispatcher serializes `memory_save`
  with a remote-only lock taken inside the limited task. Without it, two saves
  of different content race in the shared pipeline: one links graph edges to
  the other's committed memory before its graph node exists, the
  `memory_edges` foreign key fails, and the save rolls back as
  `internal_error`. Searches stay concurrent. The shared pipeline and stdio are
  unchanged; concurrent stdio tool calls keep the pre-existing race.
