# Remote MCP Pilot (`context-store-remote`)

This document describes the remote MCP pilot (Issue #386). It is the upstream
deployment interface that Eternal consumes. The stdio server
(`context-store`) is unchanged and remains the default. This is the canonical
remote protocol, deployment and operations reference.

First supported release: [v3.3.0](https://github.com/yohi/chronos-graph/releases/tag/v3.3.0)
(source commit `96758af056d6b37f8f0c301dcb0e22644057ac8d`; implementation merge
`47f35682c73708de85bf5e6c3814442b47ccd8f7`). Section 12 records the original
pilot evidence, not a new run for each release. Eternal must separately select
and admit the actual artifact and environment.

- Design: [Remote MCP pilot design](superpowers/specs/2026-12-10-remote-mcp-pilot-design.md)
- Plan: [Remote MCP pilot plan](superpowers/plans/2026-12-10-remote-mcp-pilot.md)
- Configuration: [Configuration Reference §14](configuration.md#14-remote-mcp-context-store-remote-only)

## 1. Stage model and current state

The stages are independent. Passing one never implies the next.

| Stage | Scope | State |
| --- | --- | --- |
| A. SDK Compatibility Gate | SDK 1.29.0, stateless Streamable HTTP, Bearer auth, auth context in tools, process-owned lifespan | PASSED (automated, Python SDK client) |
| B. Application Integration | Save/search, project binding, denial matrix, restart, limits, sanitization, backup | PASSED (automated) |
| C. Actual Client Acceptance | OpenCode 2.4.2, two independent sessions, shared memory across session end and restart | PASSED (OpenCode 2.4.2, container artifact, 2026-12-10). Claude Code check NOT_RUN. |
| D. Eternal Deployment Admission | Exact artifact, environment, credentials, exposure, real evidence | Out of scope. Separate Owner approval. |

## 2. Deployment interface (Eternal SPEC §3.2 mapping)

| Eternal field | ChronosGraph remote contract |
| --- | --- |
| Identity | Service `chronos-remote`, entry point `context-store-remote`, source `yohi/chronos-graph` |
| Artifact | `docker/remote/Dockerfile` built from a full source commit with the pinned base digest, `uv.lock` and `MODEL_REVISION`. No registry publishing in the pilot. |
| Runtime | One process, one writer per SQLite file. UID/GID `10001:10001`. Read-only root filesystem compatible (writable `/data`, tmpfs `/tmp`). |
| MCP interface | Streamable HTTP, stateless, JSON responses, endpoint `REMOTE_PATH` (default `/mcp`). Tools `memory_save`, `memory_search`. See §4. |
| Network | Listens on `REMOTE_PORT` (8765). Private network only. Health routes `GET /healthz` and `GET /readyz` are unauthenticated. No runtime egress is needed; enforce "no egress" at the network layer. |
| Authorization | Static scoped Bearer credentials. Each credential has a principal, one project, allowed tools, expiry and a revocation flag. The project is decided by the server. |
| Secrets | Only SHA-256 hashes are stored, in `registry.json` inside a read-only directory mount at `/run/chronos/credentials`. Raw tokens live only with clients. |
| State | `/data/memories.db` (SQLite WAL). Online backup command; restore by file placement (§9). Forward-only migrations. |
| Availability | `/readyz` is 200 only when the runtime is ready, the registry is `VALID` and storage answers an uncached query. Graceful shutdown budget `REMOTE_SHUTDOWN_GRACE_SECONDS` (50). Container `stop_grace_period` 60s. |
| Observability | Logs on stderr. Non-remote logs are dropped below WARNING and reduced to `<logger> <LEVEL> <exception class>` at WARNING or above. Audit log `context_store.remote.audit` holds one JSON line per tool call. |
| Economics | CPU-only inference with a local 768-dimension model (`cl-nagoya/ruri-v3-310m`). No external API calls or billing. The image is large because the lockfile resolves CUDA-enabled torch wheels (§11). |

Pinned build inputs:

| Input | Value |
| --- | --- |
| Base image | `python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016` |
| Embedding model | `cl-nagoya/ruri-v3-310m` revision `18b60fb8c2b9df296fb4212bb7d23ef94e579cd3` (Apache-2.0), dimension 768 |
| MCP SDK | `mcp==1.29.0` (see design §8a for the advisory review) |

## 3. Build and run

```bash
docker build -f docker/remote/Dockerfile \
  --build-arg MODEL_REVISION=18b60fb8c2b9df296fb4212bb7d23ef94e579cd3 \
  -t chronos-remote:pilot .
```

The build fails if `MODEL_REVISION` is empty. The model is downloaded only at
build time. At runtime `HF_HUB_OFFLINE=1` and `TRANSFORMERS_OFFLINE=1` are
forced, and startup refuses a model whose `chronos-model.json` does not match
`REMOTE_MODEL_REVISION` and `EMBEDDING_DIMENSION`.

[`docker/remote/compose.example.yml`](../docker/remote/compose.example.yml) is
a reference composition (loopback publish, read-only root, resource limits). It
is not a deployment.

Startup refuses to run (exit code 2, message names only the failed check) when:

- `REMOTE_ENABLED` is not `true`;
- `LOG_LEVEL=DEBUG`;
- the backend is not SQLite, in-memory cache and a local model;
- `REMOTE_ALLOWED_HOSTS` is empty;
- the grace period is shorter than the request timeout plus 8 seconds;
- the model manifest does not match;
- the registry is not `VALID`;
- the registry file is itself a mount point.

## 4. MCP interface contract

| Item | Value |
| --- | --- |
| Transport | Streamable HTTP, stateless, JSON responses, single endpoint |
| Protocol revisions | `2025-11-25`, `2025-06-18`, `2025-03-26` (SDK 1.29 negotiation). Not `2026-07-28`. |
| Auth | `Authorization: Bearer cgr_…`. HTTP 401 for missing, unknown, revoked or expired tokens, or when the registry is not `VALID`. |
| Host / Origin | Exact allow-lists. A disallowed `Host` gets 421 and a disallowed `Origin` gets 403. |
| Body limit | `REMOTE_MAX_REQUEST_BODY_BYTES`. Larger bodies get 413 with a fixed JSON-RPC error. |
| Malformed requests | HTTP 400 with JSON-RPC `-32700`/`-32600` and the fixed message `Invalid request`. Input is never echoed. |
| Tools | `memory_save(content, source?, project?, tags?, importance?)` and `memory_search(query, project?, top_k?, max_tokens?)`. Unknown arguments are rejected. `source` is `conversation` or `manual`. |
| Project | Optional. When given, it must equal the credential's project after trimming; otherwise `project_not_authorized`. |
| Success payload | The same JSON as the stdio tools. `memory_search` returns an empty `results` list when nothing matches; storage, embedding or graph connection failures return `internal_error` instead. When the SQLite graph traversal exceeds `GRAPH_TRAVERSAL_TIMEOUT_SECONDS`, the search still succeeds with the graph results found so far (possibly none). The response does not say that the traversal was cut short. |

Tool error codes (returned as `isError: true` with the code as the only text):

| Code | Meaning | Client action |
| --- | --- | --- |
| `unknown_tool` | Tool name is not one of the two remote tools | Fix the client |
| `invalid_arguments` | Arguments failed validation, or the ingestion guard refused the content (credential-like strings, personal data, opt-out markers). The reason is never returned. | Fix the input; do not retry unchanged |
| `forbidden` | The credential does not allow this tool | Use a credential with the tool |
| `project_not_authorized` | The requested project differs from the credential's project | Omit `project` or use the bound one |
| `busy` | All `REMOTE_MAX_CONCURRENT_REQUESTS` slots are in use | Retry later with backoff |
| `timeout` | The deadline passed; the work keeps running in the background | See §6. Outcome unknown. |
| `internal_error` | Storage, embedding or another server-side failure | Retry later; check readiness |

## 5. Client configuration

OpenCode 2.4.2. Use the `mcp.servers` form. With the older flat `mcp.<name>`
form, OpenCode 2.4.2 migrates the entry into `mcp.servers` and silently drops
`protocol` (observed in Task 9). `oauth: false` is required. `protocol:
"legacy"` is recommended; `"auto"` also worked in Task 9 because it falls back
to legacy.

```json
{
  "mcp": {
    "servers": {
      "chronos-remote": {
        "type": "remote",
        "url": "http://127.0.0.1:8765/mcp",
        "oauth": false,
        "protocol": "legacy",
        "headers": { "Authorization": "Bearer {env:CHRONOS_REMOTE_TOKEN}" }
      }
    }
  }
}
```

Check the effective configuration with `opencode debug config`.

Claude Code (not verified in the pilot, see §12). Quote the header with
single quotes so that the shell passes `${CHRONOS_REMOTE_TOKEN}` through
unexpanded. Claude Code documents expanding `${VAR}` in `headers` of a
project-scoped `.mcp.json`, which is what `--scope project` writes:

```bash
claude mcp add --transport http --scope project chronos-remote \
  http://127.0.0.1:8765/mcp \
  --header 'Authorization: Bearer ${CHRONOS_REMOTE_TOKEN}'
```

With double quotes, the shell expands the variable and the raw token is
stored in the Claude Code configuration file. Claude Code does not expand
its own credential variables (for example `ANTHROPIC_API_KEY`) toward a
remote server, so use a dedicated name such as `CHRONOS_REMOTE_TOKEN`.

Keep the token in the environment or a credential store, never in a
configuration file.

## 6. Timeouts, cancellation and shutdown

- A `timeout` on `memory_save` means "outcome unknown": the memory may or may
  not be committed. Retrying is not idempotent. Deduplication is
  similarity-based, so a retry may or may not merge with the first attempt.
- Timed-out work keeps its slot until it finishes, so it still counts against
  the concurrency limit.
- `memory_save` calls run one at a time; searches run concurrently. Concurrent
  saves of different content otherwise race in the shared ingestion pipeline
  (graph edges to a memory whose graph node does not exist yet). Waiting saves
  hold their slot, and the wait counts toward the request timeout.
- Client disconnects and MCP `notifications/cancelled` do not cancel accepted
  work.
- Shutdown budget (`REMOTE_SHUTDOWN_GRACE_SECONDS`, default 50):
  - uvicorn waits up to `REMOTE_REQUEST_TIMEOUT_SECONDS + 2` (32) for open
    responses;
  - remaining limiter tasks then drain for up to the rest of the budget minus
    a 5-second dispose margin (13);
  - any work still running after that is cancelled;
  - the orchestrator is disposed (WAL checkpoint).
- Work finished within the budget is complete. Work cancelled after it, or
  killed by SIGKILL/OOM, may leave a memory without some graph edges or
  vectors, because the pipeline uses compensation rather than one transaction.
  SQLite transactions themselves stay atomic. A running embedding thread
  cannot be interrupted, so set the container `stop_grace_period` (60s) above
  the budget.

## 7. Credential lifecycle and rotation

- Generate a token and its hash with `context-store-remote credential-generate`.
  It prints both once and writes no files. Give the token to the client and
  put only the hash in the registry. `credential-hash` hashes a token read
  from stdin.
- Mount the credentials directory read-only at `/run/chronos/credentials`.
  Mounting the single file `registry.json` is unsupported: a bind-mounted file
  does not follow host-side renames, so rotation would be silently ignored.
  Startup refuses a registry that is itself a mount point.
- Permissions: the file must not be group- or world-writable and must be owned
  by root or the runtime UID `10001`. The directory must not be world-writable.
  `0440` with group `10001` is recommended.
- Rotate on the host by writing a temporary file in the same directory, then
  `fsync`, then `rename` over `registry.json`. The next request uses the new
  content: revocation and expiry apply to the next HTTP request without a
  restart. In-flight work finishes normally.
- Any invalid registry (missing, unreadable, insecure, malformed, schema
  error) makes every token fail with 401 and `/readyz` return 503 until a
  valid file is in place again. The last valid snapshot is never used.

## 8. Failure modes

| Condition | Effect |
| --- | --- |
| Registry not `VALID` | Every MCP request gets 401; `/readyz` returns 503 |
| Storage unavailable | `/readyz` returns 503; tool calls return `internal_error` |
| Saturation | Tool calls return `busy` |
| Slow call | Tool call returns `timeout`; the work continues |
| Startup check failure | Exit code 2 with the failed check named |
| Startup failure after the checks (for example in the process lifespan) | Exit code 2 with `server failed to start` |
| Model or dimension mismatch at startup | Startup fails and the process exits |

## 9. Backup, restore and rollback

- Backup while running:
  `context-store-remote backup --output /path/new-file.db`. The command uses
  the SQLite online backup API on a separate read-only connection, refuses an
  existing destination, and creates the file with mode `0600`.
- Restore:
  1. Stop the service.
  2. Place the backup as `/data/memories.db` in an isolated volume.
  3. Make the database file and the volume root owned by the runtime UID/GID
     `10001:10001`, with the volume root writable by that user (SQLite creates
     `-wal` and `-shm` files next to the database). A backup copied on the
     host keeps the host user as owner and mode `0600`, so the service cannot
     open it otherwise. For example, on the host:
     `chown 10001:10001 <volume>/memories.db <volume>` and
     `chmod 0600 <volume>/memories.db`. A new named volume mounted at `/data`
     inherits the image's `10001:10001` ownership, but a host bind mount does
     not.
  4. Start the service and verify a synthetic memory via `memory_search`.
- Rollback: migrations are forward-only. Roll back the image only when the
  stored schema version is the same in both artifacts. Otherwise restore the
  pre-upgrade backup together with the previous artifact.
- Run one writer process per database file. Network filesystems are not
  supported.

## 10. Logging and audit

- The remote process installs one root handler with `RemoteLogFilter`. Library
  loggers that attach their own handlers (for example torch) are redirected
  through it at startup and again after the model loads.
- Audit fields: `ts`, `credential_id`, `principal`, `tool`, `decision`
  (`allowed` or the error code), `duration_ms`, `result_count` (search) and
  `saved_count` (save). Tokens, content, queries, tags, memory IDs and
  exception text are never logged.
- Successful responses to an authorized caller contain that caller's own
  data, for example search results and the saved memory. That is not a leak.
  Error responses, unauthorized responses and logs never contain request
  content or tokens.

## 11. Limitations

- Single project per credential; no multi-tenant isolation claim.
- No OAuth, dynamic client registration or protected resource metadata.
- No stateful sessions, server-initiated messages or resumability.
- Only `memory_save` and `memory_search` are exposed.
- The `memory_save` success payload repeats the stdio JSON, including the
  stored memory and its embedding vector. A minimal remote save response is a
  possible follow-up.
- The lockfile resolves CUDA-enabled torch wheels, which makes the image
  large. A CPU-only lock is a possible follow-up.
- Library loggers created after startup could bypass the log boundary until
  the next restart.

## 12. Verification record

Result values: `OBSERVED`, `NOT_RUN`, `UNKNOWN`, `FAILED`.

| Check | Stage | Result | Evidence |
| --- | --- | --- | --- |
| Per-request SDK lifespan; composed process lifespan runs once; double start refused | A | OBSERVED | `tests/unit/remote/test_sdk_contract.py` |
| Auth context visible in the replaced tool handler (both access paths) | A | OBSERVED | `tests/unit/remote/test_sdk_contract.py` |
| No session ID issued and no server instances retained (stateless) | A | OBSERVED | `tests/unit/remote/test_sdk_contract.py` |
| Registry states, permissions on every refresh, torn-read detection | B | OBSERVED | `tests/unit/remote/test_credentials.py` |
| Strict argument validation and authorization matrix | B | OBSERVED | `tests/unit/remote/test_dispatch.py` |
| Readiness, Host 421, Origin 403, request guard 400/413 | B | OBSERVED | `tests/unit/remote/test_app.py` |
| Two clients share memory across session end and restart | B | OBSERVED | `tests/integration/test_remote_mcp.py` |
| Denial matrix leaves rows, other project's content, archive, access records and edges unchanged | B | OBSERVED | `tests/integration/test_remote_mcp.py` |
| Lifecycle cleanup does not cross projects | B | OBSERVED | `tests/integration/test_remote_mcp.py` |
| Revocation by atomic replace applies to the next request | B | OBSERVED | `tests/integration/test_remote_mcp.py` |
| Eight concurrent saves from two clients | B | OBSERVED | `tests/integration/test_remote_mcp.py` |
| Zero results distinguished from storage failure; stdio unchanged | B | OBSERVED | `tests/unit/test_retrieval_pipeline.py`, `tests/unit/remote/test_app.py`, `tests/unit/test_server.py` |
| Sentinel and token absent from logs, error and unauthorized responses | B | OBSERVED | `tests/unit/remote/test_log_sanitization.py` |
| Online backup while running and restore in an isolated directory | B | OBSERVED | `tests/integration/test_remote_backup.py` |
| Fail-closed startup checks and offline enforcement | B | OBSERVED | `tests/unit/remote/test_startup_checks.py`, `tests/unit/remote/test_main.py` |
| Container static contract | B | OBSERVED | `tests/unit/remote/test_container_contract.py` |
| Build fails without `MODEL_REVISION` | B | OBSERVED | Local `docker build` without the argument stops at the revision check |
| Image builds with pinned inputs; size recorded | B | OBSERVED | Local build 2026-12-10: 10.4 GB uncompressed, 3.5 GB content (CUDA-enabled torch from `uv.lock`) |
| `--network none` start, `/readyz` 200, save by A and search by B | B | OBSERVED | Container run with a synthetic registry on a read-only root filesystem |
| Revocation by atomic rename on the credentials directory without restart | B | OBSERVED | Revoked token got 401; the other token got 200; restart count 0 |
| Backup command inside the running container | B | OBSERVED | `backup complete`, file mode `0600` |
| Graceful stop and persistence across restart and image rebuild | B | OBSERVED | `docker stop` exit 0; marker found after restart and after rebuild |
| Container logs contain no tokens or memory content | B | OBSERVED | Search of `docker logs` for both tokens and the marker found nothing |
| Startup lifecycle cleanup works on a read-only root | B | OBSERVED | First run found `.lifecycle.lock` failing with cwd `/`; fixed with `WORKDIR /data`, then no error |
| OpenCode 2.4.2 session A saves; both sessions end; server restarts; independent session B (other credential) retrieves the marker | C | OBSERVED | Isolated OpenCode homes, `protocol: "legacy"`, free model, synthetic data; audit lines `opencode-a` save allowed, `opencode-b` search allowed with 1 result |
| OpenCode `protocol: "auto"` | C | OBSERVED | Fell back to legacy and retrieved the marker |
| OpenCode flat `mcp.<name>` form keeps `protocol` | C | FAILED | OpenCode migrates it into `mcp.servers` and drops `protocol`; use the `mcp.servers` form (§5) |
| Claude Code check | C | NOT_RUN | Optional. It would require changing an existing agent configuration, which this approval prohibits |
| Eternal deployment admission | D | NOT_RUN | Out of scope |
