# Remote MCP Pilot (Issue #386) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add an opt-in, Bearer-authenticated, stateless Streamable HTTP entry point (`context-store-remote`) exposing only `memory_save`/`memory_search` scoped to a credential-bound project, plus a reproducible container build contract and the Eternal deployment interface, without changing stdio.

**Architecture:** A new `context_store/remote/` package builds a dedicated `FastMCP` instance (SDK 1.29.0, `stateless_http=True`, `json_response=True`, no FastMCP lifespan). A process-owned `RemoteRuntime` holds the `ChronosServer`/`Orchestrator` through a composed Starlette lifespan that also starts the SDK session manager once. Tool calls go through a replacement low-level `CallToolRequest` handler (`RemoteToolDispatcher`) that strictly validates raw arguments, authorizes against a file-backed `CredentialRegistry`, and runs work under a slot-bounded `WorkLimiter`. A request guard and a remote log filter enforce the sanitization boundary.

**Tech Stack:** Python 3.12, `mcp[cli]` 1.29.0 (FastMCP, Streamable HTTP, auth), Starlette, uvicorn, pydantic / pydantic-settings, SQLite + sqlite-vec, pytest/pytest-asyncio, Docker.

**Spec:** `docs/superpowers/specs/2026-12-10-remote-mcp-pilot-design.md` (revision 2)

## Global Constraints

- Run all Python through `uv`. Shared commands used by every task:
  - RED/GREEN: `uv run pytest <task test paths> -v`
  - Gate before commit: `uv run pytest tests/unit/ -v`, `uv run ruff check src/ tests/`, `uv run ruff format src/ tests/`, `uv run mypy src/`
- No new runtime dependencies; `mcp[cli]>=1.0.0,<2.0.0`, baseline 1.29.0. New extra `remote = ["context-store-mcp[embedding-local]"]` only.
- `context-store` (stdio), its tools, resources, lifespan, logging and existing settings defaults must not change.
- Remote tools: `memory_save`, `memory_search`. Unknown arguments are rejected, never dropped.
- Tool error texts (exact): `unknown_tool`, `invalid_arguments`, `forbidden`, `project_not_authorized`, `busy`, `timeout`, `internal_error`.
- Project = credential project; caller `project` may only equal it; pattern `^[a-z0-9][a-z0-9_-]{0,63}$`.
- Defaults: `REMOTE_ENABLED=false`, `REMOTE_HOST=127.0.0.1`, `REMOTE_PORT=8765`, `REMOTE_PATH=/mcp`, `REMOTE_MAX_CONCURRENT_REQUESTS=8`, `REMOTE_REQUEST_TIMEOUT_SECONDS=30`, `REMOTE_MAX_REQUEST_BODY_BYTES=262144`, `REMOTE_SHUTDOWN_GRACE_SECONDS=50` (spec §11), `REMOTE_MODEL_REVISION=""`.
- Remote pilot profile: `STORAGE_BACKEND=sqlite`, `CACHE_BACKEND=inmemory`, `EMBEDDING_PROVIDER=local-model`, `LOG_LEVEL` not `DEBUG`. `HF_HUB_OFFLINE`/`TRANSFORMERS_OFFLINE` unset → set `"1"`; `"1"` accepted; any other value → refuse start.
- Credentials: directory mount `/run/chronos/credentials/`, file `registry.json`, runtime UID/GID `10001:10001`; single-file mount unsupported.
- Never log or return tokens, content, queries, tags, memory ids or raw exception text from the remote path.
- Stage rules (spec §2.1): Task 1 failure stops Tasks 2–8 and returns to the Owner; Task 1 success is not OpenCode compatibility; no automatic switch to stateful mode; Task 9 needs separate Owner approval; pilot final acceptance requires Task 9; Eternal admission is out of scope.
- No I/O inside DB transaction locks; no raw DDL; no new AI-agent config files; do not reintroduce `mcp_gateway/` or depend on ChronosGate.
- Commits only if the Owner approves execution; never on `master`. Function bodies are left to the implementer; this plan fixes signatures, files, tests and values.

## Review Focus

- Credential revoked while the client keeps connecting → next request 401 (Task 2 `test_revocation_applies_on_next_refresh`, Task 5 `test_revoked_token_rejected_after_atomic_replace`).
- Registry corrupted or deleted while no requests arrive → `/readyz` 503 without any auth call, recovery after fix (Task 3 `test_readyz_tracks_registry_without_auth_calls`).
- Caller passes `project="."`, a path or different casing → `project_not_authorized`, no write (Task 3 `test_project_variants_rejected`).
- Slow embedding makes calls time out repeatedly → slots stay held until work ends, further calls get `busy`, nothing accumulates (Task 3 `test_timed_out_work_keeps_slot`).
- Malformed input carrying a sentinel string → sentinel appears in no response and no log line (Task 6 `test_sentinel_never_leaks`).

---

### Task 1: SDK Compatibility Gate (Stage A)

Purpose: prove the SDK 1.29.0 mechanisms the design depends on, using throwaway servers built inside the tests. Tests remain as regression tests. Passing this task is Stage A only.

**Files:**

- Create: `tests/unit/remote/__init__.py`, `tests/unit/remote/conftest.py`, `tests/unit/remote/test_sdk_contract.py`

**Interfaces:**

- Produces: `run_asgi(app: Starlette) -> AsyncContextManager[str]` (starts `uvicorn.Server` on `127.0.0.1:0` in a task with lifespan enabled, yields base URL, triggers graceful shutdown on exit); `sdk_client(url: str, token: str | None) -> AsyncContextManager[ClientSession]` (wraps `streamablehttp_client` + `ClientSession.initialize()`). Used by Tasks 3, 5, 6.

- [ ] **Step 1: Write tests** with a throwaway `FastMCP(stateless_http=True, json_response=True, token_verifier=<static verifier>, auth=AuthSettings(issuer_url="http://127.0.0.1", resource_server_url=None))`:
  - `test_fastmcp_lifespan_runs_per_request`: a FastMCP `lifespan` counter increments once per `tools/call` (≥ 2 after two calls) — documents why the runtime must not live there.
  - `test_composed_process_lifespan_runs_once`: replace `app.router.lifespan_context` with a context that increments `start`/`stop` counters around `async with mcp.session_manager.run()`; after 5 calls from 2 clients and server exit: `start == 1`, `stop == 1`, all calls succeed.
  - `test_session_manager_double_start_raises`: calling `session_manager.run()` a second time raises `RuntimeError`.
  - `test_replaced_call_tool_handler_receives_raw_arguments`: replace `mcp._mcp_server.request_handlers[types.CallToolRequest]`; call with `{"query": "x", "memory_type": "semantic"}`; the handler observes both keys; FastMCP's tool function is not invoked.
  - `test_replaced_handler_sees_access_token`: inside the replaced handler `get_access_token().client_id == "c1"`; if `None`, assert the fallback `mcp._mcp_server.request_context.request.user.access_token.client_id == "c1"` and record which path works.
  - `test_missing_token_is_401`: raw POST without header → 401, `WWW-Authenticate` starts with `Bearer`.
  - `test_two_independent_clients_no_session_id`: two sessions succeed; responses carry no `mcp-session-id`.
- [ ] **Step 2: Run** RED/GREEN on `tests/unit/remote/test_sdk_contract.py`. Expected: PASS (these exercise SDK behavior, so failures are findings, not missing code).
- [ ] **Step 3: Gate decision.** Any failure of the composition, handler replacement or auth-context tests (both paths) → stop, record FAILED in spec §9, report to Owner. Otherwise update spec §9 to OBSERVED with the working auth-context path.
- [ ] **Step 4: Commit** `test(remote): SDK 1.29.0 の互換性ゲートを追加`

### Task 2: Settings, credential registry, verifier, credential helpers

**Files:**

- Modify: `src/context_store/config.py` (add the `REMOTE_*` fields of spec §6.2 after the dashboard block)
- Create: `src/context_store/remote/__init__.py`, `src/context_store/remote/credentials.py`
- Test: `tests/unit/remote/test_credentials.py`, `tests/unit/test_config.py` (append)

**Interfaces:**

- Produces:
  - `REMOTE_TOOLS: frozenset[str] = frozenset({"memory_save", "memory_search"})`
  - `@dataclass(frozen=True) class Credential: id: str; principal: str; token_sha256: str; project: str; tools: frozenset[str]; expires_at: datetime; revoked: bool`
  - `class RegistryStatus(StrEnum): VALID, MISSING, UNREADABLE, INSECURE_PERMISSIONS, MALFORMED, INVALID_SCHEMA`
  - `class CredentialRegistry: __init__(self, path: Path, runtime_uid: int | None = None); async refresh(self) -> RegistryStatus; def lookup(self, token: str, now: datetime) -> Credential | None` (returns `None` unless the last status is `VALID`)
  - `class RegistryTokenVerifier(TokenVerifier): __init__(self, registry: CredentialRegistry, clock: Callable[[], datetime] = utcnow); async verify_token(self, token: str) -> AccessToken | None` (calls `refresh()` first)
  - `def is_mount_point(path: Path, mountinfo: Path = Path("/proc/self/mountinfo")) -> bool`
  - `def hash_token(token: str) -> str`, `def generate_token() -> str` (`"cgr_" + secrets.token_urlsafe(32)`)
  - `AccessToken`: `token="<redacted>"`, `client_id=cred.id`, `subject=cred.principal`, `scopes=sorted(tools)`, `expires_at=int(epoch)`, `claims={"project": cred.project}`

- [ ] **Step 1: Write failing tests** (fixture writes a spec §6.3 registry to `tmp_path/creds/registry.json`, mode 0440):
  - `test_remote_settings_defaults`: values from Global Constraints, `remote_allowed_hosts == []`, `remote_model_revision == ""`.
  - `test_valid_token_returns_scoped_access_token`.
  - `test_unknown_revoked_expired_return_none` (parametrized).
  - `test_status_codes` parametrized: file absent → `MISSING`; mode 0000 → `UNREADABLE`; mode 0666 or parent dir 0777 → `INSECURE_PERMISSIONS`; `{` → `MALFORMED`; duplicate id / duplicate hash / project not listed / project `"Pilot"`, `"a/b"`, `"."` / tool `"memory_delete"` / empty tools / naive `expires_at` / `version: 2` → `INVALID_SCHEMA`. For every non-VALID status `lookup()` returns `None` for a previously valid token.
  - `test_status_logs_contain_only_code` (caplog): no `token_sha256` value or file content in records.
  - `test_revocation_applies_on_next_refresh`.
  - `test_atomic_replace_is_reloaded`: write `registry.json.tmp`, `os.replace` over the file (new inode) → next `refresh()` sees the new content.
  - `test_invalid_then_recovered`: corrupt → `MALFORMED` and all lookups `None`; restore valid → `VALID` and lookup works.
  - `test_concurrent_refresh_never_exposes_partial_state`: 50 concurrent `refresh()` + `lookup()` while the file is atomically replaced 10 times; every lookup result is either the old or the new credential set, never an exception.
  - `test_is_mount_point` with a fixture mountinfo listing the file path → `True`; directory only → `False`.
  - `test_generate_and_hash_roundtrip`.
- [ ] **Step 2: Run** RED on `tests/unit/remote/test_credentials.py tests/unit/test_config.py` → FAIL (module missing).
- [ ] **Step 3: Implement** per spec §6.3 (signature `(st_ino, st_mtime_ns, st_size)`; one descriptor with `fstat` before/after read; snapshot published by a single assignment under `asyncio.Lock`; `hmac.compare_digest` on hashes).
- [ ] **Step 4: Run** GREEN → PASS; gate commands.
- [ ] **Step 5: Commit** `feat(remote): クレデンシャルレジストリと単一状態の検証を追加`

### Task 3: Remote runtime, dispatcher, limits, health and request guard

**Files:**

- Create: `src/context_store/remote/runtime.py`, `src/context_store/remote/dispatch.py`, `src/context_store/remote/limits.py`, `src/context_store/remote/app.py`
- Modify: `src/context_store/server.py` (add `async def shutdown(self) -> None` to `ChronosServer`; nothing else), `src/context_store/orchestrator.py` (add `async def health_check(self, timeout: float = 2.0) -> bool` and `async def probe_embedding_dimension(self) -> int`)
- Test: `tests/unit/remote/test_runtime.py`, `tests/unit/remote/test_dispatch.py`, `tests/unit/remote/test_app.py`, `tests/unit/test_orchestrator.py` and `tests/unit/test_server.py` (append)

**Interfaces:**

- Consumes: `CredentialRegistry`, `RegistryTokenVerifier`, `REMOTE_TOOLS` (Task 2); `run_asgi`, `sdk_client` (Task 1); existing `ChronosServer.startup()`, `memory_save(content, source, project, tags, importance) -> str`, `memory_search(query, project, memory_type, top_k, max_tokens) -> str`, `initialize_for_test(orch)`.
- Produces:
  - `ChronosServer.shutdown() -> None`: disposes the orchestrator at most once, safe after partial initialization.
  - `Orchestrator.health_check(timeout) -> bool` (reads `get_vector_dimension()`; `False` on any exception or timeout); `Orchestrator.probe_embedding_dimension() -> int` (length of the embedding of a fixed probe string; not inside any DB lock).
  - `class RuntimeState(StrEnum): STARTING, READY, DRAINING, STOPPED, FAILED`
  - `class RemoteRuntime: __init__(self, server: ChronosServer, settings: Settings); state: RuntimeState; async start(self) -> None; async stop(self) -> None` (idempotent; `start` checks `probe_embedding_dimension() == settings.embedding_dimension`)
  - `class WorkLimiter: __init__(self, max_slots: int); async run(self, coro: Coroutine[Any, Any, str], timeout: float) -> str` (raises `BusyError` / `WorkTimeoutError`; timed-out tasks are shielded and keep the slot); `async drain(self, deadline: float) -> int` (returns cancelled count)
  - `class MemorySaveArgs(BaseModel)`, `class MemorySearchArgs(BaseModel)` with `ConfigDict(extra="forbid", strict=True)` per spec §6.4
  - `class AuthorizationDenied(Exception)` with `.code in {"forbidden", "project_not_authorized"}`; `def authorize(tool: str, requested_project: str | None, token: AccessToken | None) -> str`
  - `class RemoteToolDispatcher: __init__(self, server: ChronosServer, limiter: WorkLimiter, settings: Settings, token_getter: Callable[[], AccessToken | None]); async handle(self, req: types.CallToolRequest) -> types.ServerResult`
  - `class RequestGuard` (pure ASGI, wraps `REMOTE_PATH`)
  - `def build_remote_app(settings: Settings, runtime: RemoteRuntime, registry: CredentialRegistry) -> Starlette` (FastMCP without lifespan; registers the two tools for `tools/list`; replaces the `CallToolRequest` handler with `dispatcher.handle`; sets `app.router.lifespan_context` to the composed process lifespan of spec §6.5; adds `/healthz`, `/readyz`, `RequestGuard`)

Test harness: real SQLite orchestrator with `make_mock_embedding_provider(dim=16)` patched as in `tests/integration/test_e2e.py:55-69`, `embedding_dimension=16`, `REMOTE_ALLOWED_HOSTS=["127.0.0.1:*"]`.

- [ ] **Step 1: Write failing `test_runtime.py`** (runtime + app served by `run_asgi`, `ChronosServer.startup`/`shutdown` wrapped with counters):
  - `test_startup_once_and_dispose_once_per_process`: 6 calls from 2 clients → `startup == 1`, `shutdown == 1` after exit.
  - `test_runtime_survives_initialize_and_many_requests`: after `initialize` and 10 sequential calls, state `READY` and orchestrator not disposed.
  - `test_concurrent_request_end_does_not_affect_other`: two concurrent searches, one client closes early; the other returns a result.
  - `test_startup_failure_cleans_up`: `startup` raises after orchestrator creation → `shutdown` called once, state `FAILED`, app start raises.
  - `test_probe_dimension_mismatch_fails_start`: `embedding_dimension=768` with a 16-dim provider → start fails, `shutdown` called.
  - `test_shutdown_drains_then_disposes`: a call blocked on an event; begin server shutdown; state `DRAINING`; release event; the call completes; then `shutdown` called once and state `STOPPED`.
  - `test_shutdown_cancels_after_grace`: grace 0.2s, blocked call never released → `drain` returns 1, `shutdown` still called once.
  - `test_stdio_lifespan_unchanged` (in `test_server.py`): `context_store.server.mcp.settings.lifespan is _server_lifespan`.
- [ ] **Step 2: Write failing `test_dispatch.py`** (dispatcher called directly with constructed `types.CallToolRequest`):
  - `test_effective_project_from_token_when_omitted` / `test_same_project_allowed` (`"pilot-synthetic"`, `"  pilot-synthetic "`).
  - `test_project_variants_rejected` parametrized `"pilot-denied"`, `"unknown"`, `"."`, `"/home/x/pilot-synthetic"`, `"Pilot-Synthetic"` → text `project_not_authorized`.
  - `test_unknown_arguments_rejected` parametrized `{"memory_type": "semantic"}`, `{"foo": 1}` added to valid args → `invalid_arguments`.
  - `test_invalid_values_rejected` parametrized `source="url"`, `source=1`, `top_k=0`, `top_k=51`, `top_k="5"`, `tags=["bad tag"]`, `max_tokens=0`, missing `content` → `invalid_arguments`.
  - `test_valid_arguments_accepted` for both tools.
  - `test_tool_not_in_scope_forbidden`; `test_missing_token_forbidden`; `test_unknown_tool`.
  - `test_rejected_calls_have_no_side_effects`: for every rejection above, `ChronosServer.memory_save`/`memory_search` mocks are not awaited.
  - `test_internal_exception_returns_internal_error`: server raises `RuntimeError("secret-detail")` → text `internal_error`, `"secret-detail"` not in result.
  - `test_busy_when_no_slot`: limiter `max_slots=1`, one call blocked → second returns `busy` immediately.
  - `test_timeout_returns_timeout`: timeout 0.2s, slow server call → `timeout`.
  - `test_timed_out_work_keeps_slot`: `max_slots=1`, first call times out but its work is still running → second call `busy`; after the work finishes → third call succeeds; work was not cancelled (completion flag set).
- [ ] **Step 3: Write failing `test_app.py`** (served via `run_asgi`, SDK clients):
  - `test_list_tools_exposes_only_two`: names `{"memory_save", "memory_search"}`; `memory_search` schema has no `memory_type`; `memory_save.source` enum `["conversation", "manual"]`.
  - `test_save_then_search_same_project`: stored row `project == "pilot-synthetic"` when `project` omitted.
  - `test_search_never_returns_other_project`: identical text seeded in `pilot-denied` directly via the orchestrator is never returned.
  - `test_rejected_search_does_not_touch_access_records`: seed a memory, read `access_count`/`last_accessed_at` via `storage.get_memory`, send `memory_search` with `memory_type` → `invalid_arguments`; values unchanged.
  - `test_healthz_ok`; `test_readyz_ready_after_startup`; `test_readyz_tracks_registry_without_auth_calls`: corrupt registry, no MCP calls, `/readyz` → 503; delete file → 503 and a valid token gets 401; restore → 200 and token works; `test_readyz_not_ready_when_storage_probe_fails`.
  - `test_bad_host_and_origin_rejected`: `Host: evil.example` and `Origin: https://evil.example` are rejected (assert status ≥ 400 and no tool executed; record exact SDK status codes).
  - `test_request_guard_fixed_errors`: body `{"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": 5}` containing sentinel elsewhere and non-JSON body → 400 with message `"Invalid request"`, codes `-32600` / `-32700`, sentinel absent; body > 262144 bytes → 413.
- [ ] **Step 4: Run** RED on `tests/unit/remote tests/unit/test_orchestrator.py tests/unit/test_server.py` → FAIL.
- [ ] **Step 5: Implement** per spec §6.4–§6.5. Token access in the dispatcher uses the path recorded by Task 1. Process lifespan order: `runtime.start()` → `session_manager.run()` → READY → DRAINING → `limiter.drain()` → `runtime.stop()`.
- [ ] **Step 6: Run** GREEN → PASS; gate commands.
- [ ] **Step 7: Commit** `feat(remote): プロセス所有ランタイムと厳格なツールディスパッチを追加`

### Task 4: Entry point, opt-in validation, offline runtime, packaging

**Files:**

- Create: `src/context_store/remote/__main__.py`, `src/context_store/remote/startup_checks.py`
- Modify: `pyproject.toml` (`[project.scripts] context-store-remote = "context_store.remote.__main__:main"`; extra `remote`); `uv lock` (must add no packages)
- Test: `tests/unit/remote/test_main.py`, `tests/unit/remote/test_startup_checks.py`, `tests/unit/test_server.py` (append)

**Interfaces:**

- Consumes: `build_remote_app`, `RemoteRuntime`, `CredentialRegistry`, `is_mount_point`, `generate_token`, `hash_token`.
- Produces:
  - `class RemoteConfigError(Exception)` (message names only the failed check)
  - `def enforce_offline_env(environ: MutableMapping[str, str]) -> None`
  - `def validate_remote_settings(settings: Settings) -> None` (profile, `LOG_LEVEL`, hosts, model directory and manifest per spec §6.1)
  - `def main(argv: list[str] | None = None) -> int` with subcommands `serve` (default), `credential-generate`, `credential-hash`, `backup` (wired in Task 6)

- [ ] **Step 1: Write failing tests**:
  - `test_refuses_when_disabled`: returns 2, stderr mentions `REMOTE_ENABLED`, `uvicorn.Server` not constructed.
  - `test_offline_env_rules` parametrized: unset → both become `"1"`; `"1"` accepted; `HF_HUB_OFFLINE` in `"0"`, `"false"`, `""` → `RemoteConfigError`; same for `TRANSFORMERS_OFFLINE`.
  - `test_entry_module_imports_no_model_libraries`: `uv run python -I -c "import context_store.remote.__main__, sys; print(any(m in sys.modules for m in ('sentence_transformers','transformers','huggingface_hub')))"` in a subprocess prints `False`.
  - `test_offline_enforced_before_runtime_import`: patch the lazy runtime import; assert env already `"1"` when it is called.
  - `test_refuses_non_pilot_profile` parametrized `STORAGE_BACKEND=postgres`, `CACHE_BACKEND=redis`, `EMBEDDING_PROVIDER=openai`, `LOG_LEVEL=DEBUG` → 2.
  - `test_model_checks` parametrized: `LOCAL_MODEL_NAME="cl-nagoya/ruri-v3-310m"` (hub id), relative path, missing dir, dir without `modules.json`, without `config.json`, without `chronos-model.json`, manifest revision ≠ `REMOTE_MODEL_REVISION`, manifest dimension ≠ `EMBEDDING_DIMENSION` → 2; complete fixture dir → passes.
  - `test_refuses_invalid_registry_or_single_file_mount`: registry `MALFORMED` → 2; `is_mount_point` patched `True` → 2.
  - `test_refuses_missing_hosts`.
  - `test_uvicorn_config`: `proxy_headers is False`, `server_header is False`, `access_log is False`, `timeout_graceful_shutdown == 35`, host/port from settings.
  - `test_credential_generate_prints_token_and_hash_only` (no files created); `test_credential_hash_reads_stdin`.
  - `test_stdio_surface_unchanged` (in `test_server.py`): stdio tool names equal the existing 8, resources `{"memory://stats", "memory://projects"}`, `context_store.__main__.main` calls `mcp.run()` without a transport argument.
- [ ] **Step 2: Run** RED on `tests/unit/remote/test_main.py tests/unit/remote/test_startup_checks.py tests/unit/test_server.py` → FAIL.
- [ ] **Step 3: Implement**: `main` order is argparse → `enforce_offline_env(os.environ)` → load settings → `validate_remote_settings` → `registry.refresh()` must be VALID and not a mount point → lazy import of runtime/app → `uvicorn.Server(uvicorn.Config(...)).run()`.
- [ ] **Step 4: Run** GREEN → PASS; `uv lock --check` passes and `git diff uv.lock` shows only the new extra; gate commands.
- [ ] **Step 5: Commit** `feat(remote): context-store-remote エントリーポイントとオフライン強制を追加`

### Task 5: Application Integration (Stage B) — sharing, restart, denial matrix

**Files:**

- Create: `tests/integration/test_remote_mcp.py`

**Interfaces:**

- Consumes: `build_remote_app`, `RemoteRuntime`, `CredentialRegistry`, `run_asgi`, `sdk_client`.

- [ ] **Step 1: Write tests** (registry: `cred-a`, `cred-b` → `pilot-synthetic`; `cred-x` → `pilot-denied`; `cred-ro` tools `["memory_search"]`; one revoked; one expired; SQLite file in `tmp_path`; mock embeddings):
  - `test_two_sessions_share_memory_across_session_end_and_restart`: A saves `"synthetic-marker-<uuid>"` and closes; B finds it; stop the app (runtime disposed), start a new app over the same DB file; B' finds it.
  - `test_out_of_scope_principal_cannot_see_marker`.
  - `test_denial_matrix` parametrized: no header, `Bearer wrong`, revoked, expired → 401; `cred-ro` save → `forbidden`; `cred-a` with `project="pilot-denied"` → `project_not_authorized`; `cred-a` search with `memory_type` → `invalid_arguments`; `cred-a` save with `source="url"` → `invalid_arguments`. Each asserts total row count unchanged.
  - `test_revoked_token_rejected_after_atomic_replace`: `cred-a` works; atomically replace the registry with `cred-a` revoked; next request 401.
  - `test_concurrent_saves_from_two_clients`: 8 concurrent unique saves split across A/B (equal to the slot limit) succeed; row count 8.
- [ ] **Step 2: Run** RED/GREEN on `tests/integration/test_remote_mcp.py` → PASS (fix production code in the owning task's module if not).
- [ ] **Step 3: Commit** `test(remote): 2 クライアント共有・再起動・拒否マトリクスの統合テストを追加`

### Task 6: Remote log boundary, audit log and consistent backup

**Files:**

- Create: `src/context_store/remote/logging.py`, `src/context_store/remote/backup.py`
- Modify: `src/context_store/remote/__main__.py` (install the filter before the lazy import; wire `backup --output PATH`), `src/context_store/remote/dispatch.py` (emit audit records)
- Test: `tests/unit/remote/test_log_sanitization.py`, `tests/integration/test_remote_backup.py`

**Interfaces:**

- Produces:
  - `class RemoteLogFilter(logging.Filter)`; `def install_remote_logging(level: str) -> None` (one root handler with the filter, per spec §6.5)
  - `AUDIT_FIELDS = ("credential_id", "principal", "tool", "decision", "duration_ms", "result_count", "saved_count")`; `def audit(**fields: object) -> None` (rejects keys outside `AUDIT_FIELDS`)
  - `def backup_sqlite(src_path: Path, dest_path: Path) -> None` (online backup API from a `file:...?mode=ro` URI connection; refuses an existing destination; `chmod 0600`)

- [ ] **Step 1: Write failing tests** (sentinel `"SENTINEL-7f3a"` embedded in content, query, tags and a malformed argument; caplog with `install_remote_logging("INFO")`):
  - `test_sentinel_never_leaks` parametrized over: successful save + search; save failing inside the pipeline (storage patched to raise with the sentinel in the message); search failing similarly; `invalid_arguments` call whose bad value is the sentinel; malformed JSON-RPC body (request guard); a request that fails SDK request validation (`shared/session.py` path, e.g. `params.arguments` as a string) — assert the sentinel and the token are absent from every HTTP response body and every formatted log line.
  - `test_non_remote_records_are_reduced`: a `context_store.ingestion.pipeline` WARNING with memory id and exception → formatted output equals `"context_store.ingestion.pipeline WARNING RuntimeError"`; an INFO record from `mcp.server` is dropped.
  - `test_audit_fields_kept`: an allowed save produces one audit record with exactly `AUDIT_FIELDS` keys present (non-applicable as `null`) and `decision == "allowed"`; a denied call has `decision == "project_not_authorized"`.
  - `test_audit_rejects_unknown_field`.
  - `test_stdio_logging_unchanged`: importing `context_store.server` and running `context_store.logger` setup without `install_remote_logging` leaves root handlers/filters as before.
  - `test_backup_while_running_restores_in_isolated_dir`: save marker via the remote app, `backup_sqlite` while live, start a second app on the copy in another `tmp_path` dir → marker found; original unaffected.
  - `test_backup_refuses_existing_destination`.
- [ ] **Step 2: Run** RED on `tests/unit/remote/test_log_sanitization.py tests/integration/test_remote_backup.py` → FAIL.
- [ ] **Step 3: Implement** per spec §6.5 and §6.7. Do not edit stdio-shared log statements; the boundary is the filter.
- [ ] **Step 4: Run** GREEN → PASS; full gate commands.
- [ ] **Step 5: Commit** `feat(remote): リモート用ログ境界・監査ログ・オンラインバックアップを追加`

### Task 7: Container build contract

**Files:**

- Create: `docker/remote/Dockerfile`, `docker/remote/compose.example.yml`, `docker/remote/download_model.py`
- Test: `tests/unit/remote/test_container_contract.py` (static checks)

**Interfaces:**

- Consumes: `context-store-remote`; spec §6.1, §6.3, §6.6 values.

- [ ] **Step 1: Write failing static tests**: every `FROM` is `python:3.12-slim@sha256:`; `uv sync --frozen --no-dev --extra remote`; `ARG MODEL_REVISION` and a build step failing when it is empty; `download_model.py` writes `chronos-model.json` with `repo_id`, `revision`, `dimension: 768`; `USER 10001:10001`; `ENV` contains `HF_HUB_OFFLINE=1`, `TRANSFORMERS_OFFLINE=1`, `LOCAL_MODEL_NAME=/opt/models/ruri-v3-310m`, `EMBEDDING_DIMENSION=768`, `REMOTE_MODEL_REVISION`, `SQLITE_DB_PATH=/data/memories.db`, `REMOTE_CREDENTIALS_FILE=/run/chronos/credentials/registry.json`; `HEALTHCHECK` targets `/readyz`; `ENTRYPOINT ["context-store-remote"]`. Compose example: no literal secrets; port published on `127.0.0.1` only; `read_only: true`; `tmpfs: /tmp`; `stop_grace_period: 60s` (spec §11); `mem_limit` and `cpus`; credentials mounted as the directory `/run/chronos/credentials` with `:ro` (a mount whose target ends in `registry.json` fails the test).
- [ ] **Step 2: Run** RED on `tests/unit/remote/test_container_contract.py` → FAIL.
- [ ] **Step 3: Implement** the files. `download_model.py` calls `huggingface_hub.snapshot_download(repo_id="cl-nagoya/ruri-v3-310m", revision=MODEL_REVISION, local_dir=...)` at build stage only; choose the revision hash at implementation time and record it in `docs/remote-mcp.md`.
- [ ] **Step 4: Run** GREEN → PASS.
- [ ] **Step 5: Container verification (requires separate Owner approval for build and model download; otherwise record NOT_RUN):** build with `--build-arg MODEL_REVISION=<sha>`; `docker run --network none` with a fixture registry directory → `/readyz` 200; record image size; rotate the registry on the host by atomic rename and confirm a revoked token gets 401 without restart.
- [ ] **Step 6: Commit** `build(remote): リモート Pilot 用コンテナビルド契約を追加`

### Task 8: Deployment interface docs and verification record

**Files:**

- Create: `docs/remote-mcp.md`
- Modify: `SPEC.md` §7.1.1 and §12, `docs/configuration.md`, `README.md` (one-line link only)
- Test: `npx markdownlint-cli2 docs/remote-mcp.md SPEC.md docs/configuration.md`

- [ ] **Step 1: Write `docs/remote-mcp.md`** per spec §6.8 and §7: Eternal §3.2 field mapping; stage model A–D with current state of each; client examples (OpenCode 2.4.2: `type: "remote"`, `url`, `oauth: false`, `protocol: "legacy"`, `headers: {"Authorization": "Bearer {env:CHRONOS_REMOTE_TOKEN}"}`; Claude Code: `claude mcp add --transport http chronos-remote <url> --header "Authorization: Bearer $CHRONOS_REMOTE_TOKEN"`); credential lifecycle and rotation (directory mount, temp file + `fsync` + rename, permissions, single-file mount unsupported); error-code table; timeout = outcome unknown, retries not idempotent; shutdown guarantee scope and forced-termination constraints; failure modes (registry not VALID → 401 + 503, storage down → 503 + `internal_error`, saturation → `busy`); backup/restore/rollback; limitations; **Verification record** with columns Check / Stage / Result (`OBSERVED`, `NOT_RUN`, `UNKNOWN`, `FAILED`) / Evidence, prefilled from Tasks 1–7, with Task 9 items and container items NOT_RUN unless executed.
- [ ] **Step 2: Update SPEC/config/README** per spec §6.8 without altering stdio descriptions.
- [ ] **Step 3: Run** markdown lint and the full gate commands → PASS.
- [ ] **Step 4: Commit** `docs(remote): Eternal 向けリモート MCP デプロイ契約を追加`

### Task 9 (Owner-gated, Stage C): Actual client acceptance

Run only after explicit Owner approval of temporary client configuration and a local run. Pilot final acceptance requires this task.

- [ ] **Step 1:** Start `context-store-remote` locally on `127.0.0.1` with a synthetic registry and fresh DB.
- [ ] **Step 2:** Two independent OpenCode 2.4.2 sessions with `protocol: "legacy"`, `oauth: false`, Bearer header: A saves a marker, both exit, server restarts, B retrieves the marker. Optionally repeat once with `protocol: "auto"` to record fallback behavior.
- [ ] **Step 3:** Optional Claude Code 2.1.x check against the same server.
- [ ] **Step 4:** Record results in the verification record. If OpenCode fails, record FAILED and return the approach decision to the Owner; do not switch to stateful mode.
- [ ] **Step 5:** Remove temporary client configuration and credentials.
