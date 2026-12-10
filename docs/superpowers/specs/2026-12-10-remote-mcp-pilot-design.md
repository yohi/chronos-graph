# Remote MCP Pilot (Issue #386) Design

Status: DRAFT for Human Owner Checkpoint. Not approved for implementation.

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
| Primary client | OpenCode V2 2.4.2. Two independent client sessions sharing memory is a mandatory acceptance criterion. |
| Secondary client | Claude Code: additional compatibility check, not mandatory. |
| Transport | Stateless Streamable HTTP is the first candidate; adopt after SDK/client verification (Task 1 gate). |
| Credential model | Principal, single project, tool scope, expiry, revocation per credential. |
| Remote tools | `memory_save`, `memory_search` only. |
| Project identity | Derived server-side from the credential; caller input can never widen it. |
| Dependencies | Stay on MCP SDK v1; no new runtime dependencies. |

## 3. Goals, non-goals, anti-goals

Goals

- Opt-in remote entry point, disabled by default and fail-closed.
- Authenticated, per-request project/tool authorization.
- Long-lived lifecycle: initialization, readiness, bounded concurrency,
  timeouts, graceful shutdown, sanitized logs, no unapproved egress.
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

- Any change to stdio behavior, tool signatures or configuration defaults.
- A stdio-to-HTTP relay or proxy.
- Cross-project disclosure or mutation through any reachable path.
- Silent acceptance of an ignored filter (e.g. `memory_type`, #377).
- Remote mode reaching Hugging Face, paid APIs or telemetry at runtime.
- Reintroducing `mcp_gateway/` or a generic policy gateway (ChronosGate #354).

## 4. Current state (inspected at 6eaf561)

- `context_store/__main__.py` calls `mcp.run()` (stdio only). `server.py`
  defines one global `FastMCP` with 8 tools and 2 resources around a shared
  `ChronosServer` instance; startup happens in the FastMCP lifespan and loads
  the embedding model through `_check_vector_dimension()`.
- #356 is already mitigated in code: `mcp[cli]>=1.0.0,<2.0.0`, locked at
  1.29.0. The issue remains open only for the long-term v2 migration.
- SDK 1.29.0 provides `FastMCP(stateless_http=, json_response=,
  token_verifier=, auth=, transport_security=, max_request_body_size=)`,
  `streamable_http_app()`, `custom_route`, `TokenVerifier`/`AccessToken`,
  `get_access_token()`, `TransportSecuritySettings`. Supported revisions:
  up to `2025-11-25` (`LATEST_PROTOCOL_VERSION`). `uvicorn` and `starlette`
  are already transitive dependencies of `mcp[cli]`.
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
- `memory_search(memory_type=...)` is accepted and ignored with a warning (#377).
  `memory_search_graph` has known semantic gaps (#378).
- Clients available locally: `opencode v2.4.2`, Claude Code `2.1.337`.
  OpenCode remote config supports `headers`, `oauth: false`, and
  `protocol: auto | legacy | 2026-07-28`; `auto` probes `server/discover`
  and falls back to legacy (per OpenCode docs, not yet observed).

## 5. Approaches considered

| Approach | Trade-off | Verdict |
| --- | --- | --- |
| A. Separate remote `FastMCP` instance in a new `context_store/remote/` package, sharing `ChronosServer`, with only the two remote tools | Stdio object untouched; remote surface is explicit by construction; small duplication of two tool wrappers | **Selected** |
| B. Add `--transport streamable-http` to the existing global `mcp` and hide tools by policy | One server object, but every existing tool/resource becomes reachable unless every path is filtered; easy to leak a new tool later | Rejected |
| C. Upgrade to MCP SDK v2 / FastMCP 4 for revision 2026-07-28 | Native newest protocol, but a major migration contradicts the Owner's dependency policy and enlarges risk | Deferred |

Session mode: stateless + JSON response is selected over stateful SSE
because each HTTP request is re-authenticated, revocation needs no session
invalidation, and restart semantics are trivial. Fallback, only if Task 1
shows OpenCode 2.4.2 cannot work statelessly: stateful mode with each
session bound to the creating credential id and re-checked per request.

## 6. Design

### 6.1 Entry point and opt-in

- New console script `context-store-remote = "context_store.remote.__main__:main"`.
  `context-store` (stdio) is not modified.
- The remote process refuses to start (exit code 2, sanitized message)
  unless all of the following hold:
  - `REMOTE_ENABLED=true`
  - `REMOTE_CREDENTIALS_FILE` points to a readable, valid file whose
    permissions are not group/world-writable
  - pilot profile: `STORAGE_BACKEND=sqlite`, `CACHE_BACKEND=inmemory`,
    `EMBEDDING_PROVIDER=local-model`
  - `REMOTE_ALLOWED_HOSTS` is non-empty
- Before importing embedding code, the entry point sets
  `HF_HUB_OFFLINE=1` and `TRANSFORMERS_OFFLINE=1` (it does not override
  explicit values), so a missing model fails startup instead of downloading.
- New optional extra `remote = ["context-store-mcp[embedding-local]"]`
  (composition only, no new packages).

### 6.2 Configuration (`Settings`, env prefix `""`, all new, all defaulted)

| Variable | Default | Meaning |
| --- | --- | --- |
| `REMOTE_ENABLED` | `false` | Master switch |
| `REMOTE_HOST` | `127.0.0.1` | Bind address (container sets `0.0.0.0` on a private network) |
| `REMOTE_PORT` | `8765` | Bind port |
| `REMOTE_PATH` | `/mcp` | Streamable HTTP endpoint |
| `REMOTE_CREDENTIALS_FILE` | `""` | Path to credential registry (mounted read-only) |
| `REMOTE_ALLOWED_HOSTS` | `[]` | Exact `Host` values accepted (DNS rebinding protection always on) |
| `REMOTE_ALLOWED_ORIGINS` | `[]` | Accepted `Origin` values; requests without `Origin` are allowed (non-browser clients), any other `Origin` is rejected |
| `REMOTE_MAX_CONCURRENT_REQUESTS` | `8` | In-flight MCP requests; excess gets HTTP 503 |
| `REMOTE_REQUEST_TIMEOUT_SECONDS` | `30` | Per tool call; exceeding returns a tool error |
| `REMOTE_MAX_REQUEST_BODY_BYTES` | `262144` | Passed to SDK `max_request_body_size` |
| `REMOTE_SHUTDOWN_GRACE_SECONDS` | `35` | uvicorn graceful shutdown timeout |

Existing settings keep their names and defaults.

### 6.3 Credential registry and token verification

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

Rules

- Tokens are random, at least 32 bytes, base64url, prefixed `cgr_`. A
  helper `context-store-remote credential-hash` reads a token from stdin and
  prints its SHA-256; `context-store-remote credential-generate` prints a
  new token and its hash once. Neither writes files. (Creating real
  credentials stays an operator action.)
- Validation at load: unique `id` and hash; `project` matches
  `^[a-z0-9][a-z0-9_-]{0,63}$`, equals `normalize_project_name(project)`,
  and is listed in `projects`; `tools` is a non-empty subset of the remote
  tool set; `expires_at` is timezone-aware. Any error rejects the whole file.
- `RegistryTokenVerifier.verify_token(token)` hashes the presented token,
  looks it up with `hmac.compare_digest` semantics, and returns `None` for
  unknown, revoked or expired credentials. It returns
  `AccessToken(token="<redacted>", client_id=id, subject=principal,
  scopes=tools, expires_at=epoch, claims={"project": project})`.
- Revocation and rotation: on every verification the verifier `stat`s the
  file and reloads it when `(mtime_ns, size, inode)` changes. A failed reload
  makes the verifier deny everything and flips readiness to not-ready until a
  valid file is present. Effect: revocation or expiry applies to the next
  HTTP request; in-flight requests finish within the request timeout. With
  stateless mode there are no server sessions to invalidate.
- `AuthSettings` is configured only because the SDK requires it with a
  verifier (`issuer_url` = first allowed host URL, `resource_server_url=None`,
  no required scopes); no OAuth metadata routes are mounted. The 401
  response carries `WWW-Authenticate: Bearer` without `resource_metadata`.
  Clients must set `oauth: false` (OpenCode) to avoid OAuth discovery.

### 6.4 Remote MCP surface and authorization

`build_remote_app(settings, server, verifier) -> Starlette` creates a
dedicated `FastMCP("chronos-graph", stateless_http=True,
json_response=True, token_verifier=verifier, auth=..., transport_security=
TransportSecuritySettings(enable_dns_rebinding_protection=True,
allowed_hosts=..., allowed_origins=...), max_request_body_size=...,
streamable_http_path=REMOTE_PATH, lifespan=...)` sharing the same
`ChronosServer` instance type as stdio.

Remote tools (names and core arguments match stdio for skill compatibility):

- `memory_save(content, source: "conversation" | "manual" = "conversation",
  project: str | None = None, tags: list[str] | None = None,
  importance: float | None = None)`
- `memory_search(query, project: str | None = None, top_k: int = 10,
  max_tokens: int | None = None)`. `memory_type` is not exposed (#377).

Per call, a single `authorize(tool_name, requested_project)` step:

1. Resolve the access token with `get_access_token()`; if absent, fail
   (defense in depth; the HTTP layer already returned 401).
2. Tool must be in the credential's `scopes`, else `ToolError("forbidden")`.
3. Effective project = credential project. If `requested_project` is given
   (after whitespace strip) and differs from it, including `"."` or paths,
   fail with `ToolError("project not authorized")`. The same message is used
   for unknown and out-of-scope projects. Nothing is written.
4. `top_k` is clamped to `1..50`.
5. Call `ChronosServer.memory_save/search` with the effective project,
   wrapped in `asyncio.timeout(REMOTE_REQUEST_TIMEOUT_SECONDS)`.

`tools/list` returns both tools to every credential; enforcement is at call
time. Errors returned to clients are fixed strings; internal exception text
is logged server-side only, without payloads.

### 6.5 HTTP surface, lifecycle, limits

- Routes: `POST/GET/DELETE {REMOTE_PATH}` (SDK, auth required),
  `GET /healthz` (liveness: process up, `{"status":"ok"}`), `GET /readyz`
  (readiness, `{"status":"ready"|"not_ready"}` with 200/503, no details).
  Health routes are unauthenticated and intended for the private network.
- Readiness is true only when: lifespan startup completed (storage
  migrated, vector dimension checked, embedding model loaded), the credential
  registry is valid, a cheap storage probe (`Orchestrator.health_check()`
  reading `get_vector_dimension()`, 2s timeout) succeeds, and the server is
  not draining.
- Concurrency: a pure ASGI middleware around the MCP route holds an
  `asyncio.Semaphore(REMOTE_MAX_CONCURRENT_REQUESTS)`; when no slot is free
  it responds 503 with `Retry-After: 1` immediately (no queue).
- Cancellation: in stateless JSON mode a separate `notifications/cancelled`
  POST cannot reach the running request. Supported cancellation is client
  disconnect plus the server-side timeout. A save that already passed the
  pipeline may still commit; repeated saves are absorbed by deduplication.
  Documented limitation.
- Shutdown: uvicorn on SIGTERM stops accepting, readiness reports
  `not_ready`, in-flight requests get up to `REMOTE_SHUTDOWN_GRACE_SECONDS`,
  then the lifespan disposes the orchestrator (WAL checkpoint). Container
  `stop_grace_period` must exceed that value.
- uvicorn runs with `proxy_headers=False`, `server_header=False`,
  `access_log=False`; forwarded headers are never trusted.
- Logging: a `remote.audit` logger writes one line per tool call with
  credential id, tool, decision, duration and result count. Content, query,
  tokens, tags and memory ids are not logged. Existing INFO-level log
  statements on the save/search path are audited and payload-bearing ones
  downgraded or redacted.
- Egress: runtime needs no outbound connections. Offline flags (6.1) cover
  the model; URL ingestion is not exposed. The deployment contract states
  "no egress" for Eternal to enforce at the network layer.

### 6.6 Runtime artifact

- `docker/remote/Dockerfile`: multi-stage; base `python:3.12-slim` pinned by
  digest; `uv sync --frozen --no-dev --extra remote`; CPU-only torch is a
  builder concern if the lockfile resolves CUDA wheels (record image size);
  build stage downloads the embedding model at a pinned `MODEL_REVISION`
  into `/opt/models/ruri-v3-310m`, and runtime sets
  `LOCAL_MODEL_NAME=/opt/models/ruri-v3-310m`, `EMBEDDING_DIMENSION=768`.
  Runtime user UID/GID `10001`; data volume `/data` (`SQLITE_DB_PATH=/data/memories.db`);
  credentials mounted read-only at `/run/secrets/chronos-credentials.json`;
  read-only root filesystem compatible (writable `/data`, `/tmp` tmpfs);
  `HEALTHCHECK` on `/readyz`; `ENTRYPOINT ["context-store-remote"]`.
- `docker/remote/compose.example.yml`: reference only (no secrets, loopback
  publish, resource limits `cpus`/`mem_limit`, `stop_grace_period: 45s`).
  Eternal owns real composition.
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
- Embedding identity: model path, revision and dimension 768 are recorded in
  the contract; `_check_vector_dimension()` already refuses mismatches.

### 6.8 Documentation

- `docs/remote-mcp.md`: the upstream deployment interface for Eternal,
  mapped field-by-field to Eternal SPEC §3.2 (identity, artifact, runtime,
  MCP interface, network, authorization, secrets, state, availability,
  observability, economics), client configuration examples (OpenCode with
  `protocol: "legacy"`, `oauth: false`, `headers.Authorization:
  "Bearer {env:CHRONOS_REMOTE_TOKEN}"`; Claude Code `--transport http
  --header`), failure modes and limitations.
- `SPEC.md` §7.1.1: replace "future" text with the remote mode summary and
  a link; §12 adds the new variables. `docs/configuration.md` gets the table.

## 7. MCP interface contract (for Eternal)

| Item | Value |
| --- | --- |
| Transport | Streamable HTTP, stateless, JSON responses, single endpoint `REMOTE_PATH` |
| Protocol revisions | `2025-11-25`, `2025-06-18`, `2025-03-26` (SDK 1.29 negotiation). Not `2026-07-28`. |
| Client setting | OpenCode: `protocol: "legacy"` required for determinism; `auto` is expected to fall back but is UNVERIFIED until Task 1 |
| Auth | `Authorization: Bearer cgr_…`; 401 for missing/unknown/revoked/expired |
| Host/Origin | Exact allow-lists; violations get HTTP 421/403 from the SDK |
| Tools | `memory_save`, `memory_search` |

## 8. Acceptance criteria mapping

| Issue criterion | Evidence produced by the plan |
| --- | --- |
| Implementation/SDK inspected; stdio preserved | §4; existing `test_server.py`/`test_main.py` unchanged and passing; new test asserts stdio tool set and `context-store` entry unchanged |
| Opt-in + transport/client/auth contract tested | startup refusal tests; SDK-client integration tests; Task 1 spike record |
| Authorized save/search; denials without mutation | integration tests for missing/invalid/revoked/expired token, disallowed tool, out-of-scope/unknown/`"."` project, bad Host/Origin; DB row counts unchanged |
| Two sessions share memory incl. after session end and restart | integration test with two credentials, two SDK client sessions, app restart over the same DB; manual OpenCode 2.4.2 run is NOT_RUN until Owner approves |
| Limits, readiness, dependency failure, cancellation, shutdown, sanitized logs | unit/integration tests for 503 saturation, timeout, readiness transitions (bad registry, storage failure), log capture assertions |
| Storage/embedding compatibility; backup/restore/rollback | backup/restore integration test with isolated copy; documented rollback rule |
| Immutable artifact / reproducible build | Dockerfile + documented build contract; local `docker build` evidence or NOT_RUN |
| Checks, NOT_RUN/UNKNOWN, residual risks recorded | verification record section in `docs/remote-mcp.md` |

## 9. Residual risks and open items

- OpenCode `auto` probe of `server/discover` against SDK 1.29: expected JSON-RPC
  "method not found" and fallback, UNVERIFIED. Mitigation: require `legacy`.
- `get_access_token()` visibility inside stateless tool tasks depends on
  context propagation through the SDK's task group; Task 1 verifies, with
  `ctx.request_context.request.user` as fallback.
- Live OpenCode/Claude Code sessions need a temporary client configuration;
  creating or editing agent config files is not authorized now, so these
  runs are NOT_RUN pending Owner approval.
- Image size and CPU-only torch resolution: UNKNOWN until first build.
- Static tokens have no audience binding beyond this server; leakage risk is
  bounded by single-project scope, expiry and file-based revocation.
- Same-project principals can archive each other's near-duplicates via
  deduplication (intended sharing semantics, documented).
- Single process, single SQLite writer: no horizontal scaling.

## 10. Calls made without Owner input (please check)

1. Separate `context-store-remote` entry point instead of a flag on `context-store`.
2. JSON credential registry with SHA-256 hashes, hot-reload on file change.
3. Optional `project` argument kept on remote tools for skill compatibility;
   mismatches rejected.
4. Health endpoints unauthenticated on the same port.
5. Remote pilot profile enforced at startup (sqlite + inmemory + local-model only).
6. Default port 8765, concurrency 8, timeout 30s, body 256 KiB.
7. No registry publishing; source-commit build contract only.
