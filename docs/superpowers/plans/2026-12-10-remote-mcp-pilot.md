# Remote MCP Pilot (Issue #386) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add an opt-in, Bearer-authenticated, stateless Streamable HTTP entry point (`context-store-remote`) exposing only `memory_save`/`memory_search` scoped to a credential-bound project, plus a reproducible container build contract and the Eternal deployment interface, without changing stdio.

**Architecture:** A new `context_store/remote/` package builds a dedicated `FastMCP` instance (SDK 1.29, `stateless_http=True`, `json_response=True`) that shares `ChronosServer` with stdio. A file-backed `RegistryTokenVerifier` maps token hashes to principal/project/tools/expiry/revocation; an `authorize()` step derives the project server-side on every call. uvicorn serves the Starlette app with health/readiness routes and a concurrency guard.

**Tech Stack:** Python 3.12, `mcp[cli]` 1.29 (FastMCP, Streamable HTTP, auth), Starlette, uvicorn, pydantic-settings, SQLite + sqlite-vec, pytest/pytest-asyncio, Docker.

**Spec:** `docs/superpowers/specs/2026-12-10-remote-mcp-pilot-design.md`

## Global Constraints

- Run all Python through `uv`; verification: `uv run pytest tests/unit/ -v`, `uv run ruff check src/ tests/`, `uv run ruff format src/ tests/`, `uv run mypy src/`.
- No new runtime dependencies; stay on `mcp[cli]>=1.0.0,<2.0.0`. New extra `remote = ["context-store-mcp[embedding-local]"]` only.
- `context-store` (stdio), its tools, resources and existing settings defaults must not change.
- Remote tools: `memory_save`, `memory_search` only. `memory_type` is not exposed remotely.
- Project = credential project; caller `project` may only equal it; pattern `^[a-z0-9][a-z0-9_-]{0,63}$`.
- Defaults: `REMOTE_ENABLED=false`, `REMOTE_HOST=127.0.0.1`, `REMOTE_PORT=8765`, `REMOTE_PATH=/mcp`, `REMOTE_MAX_CONCURRENT_REQUESTS=8`, `REMOTE_REQUEST_TIMEOUT_SECONDS=30`, `REMOTE_MAX_REQUEST_BODY_BYTES=262144`, `REMOTE_SHUTDOWN_GRACE_SECONDS=35`.
- Remote pilot profile: `STORAGE_BACKEND=sqlite`, `CACHE_BACKEND=inmemory`, `EMBEDDING_PROVIDER=local-model`; runtime sets `HF_HUB_OFFLINE=1`, `TRANSFORMERS_OFFLINE=1` unless already set.
- Never log tokens, content, queries, tags or memory ids from the remote path. Client-facing errors are fixed strings.
- No I/O inside DB transaction locks; no raw DDL; no new AI-agent config files (do not create OpenCode/Claude config to test clients — those runs are Owner-gated).
- Do not reintroduce `mcp_gateway/`; do not depend on ChronosGate.
- Commits only if the Owner approves execution; never on `master`.

## Review Focus

- Token whose credential is revoked while the client keeps connecting → next request gets 401 (Task 2 `test_revocation_applies_on_next_verify`, Task 5 `test_revoked_token_rejected_after_file_change`).
- Corrupt or half-written credentials file during rotation → deny all and readiness 503, recover when file is fixed (Task 2 `test_invalid_reload_denies_all_then_recovers`, Task 3 `test_readyz_not_ready_when_registry_invalid`).
- Caller passes `project="."`, a path, or different casing (`Pilot-Synthetic`) → rejected, no write (Task 3 `test_project_variants_rejected`).
- Burst of requests above the limit → immediate 503 with `Retry-After`, others unaffected (Task 3 `test_concurrency_limit_returns_503`).
- Embedding model missing in the image → startup fails, no download attempt (Task 4 `test_offline_env_set_before_import`, Task 7 manual check).

---

### Task 1: SDK/transport gate (stateless + auth context + discover probe)

Purpose: prove the design assumptions on SDK 1.29 before building on them. Tests stay as regression tests.

**Files:**

- Create: `tests/unit/remote/__init__.py`, `tests/unit/remote/test_sdk_contract.py`
- Create: `tests/unit/remote/conftest.py` (shared helper `run_asgi(app) -> AsyncContextManager[str]` that starts `uvicorn.Server` on `127.0.0.1:0` in a task, yields the base URL, and shuts down; used by Tasks 3 and 5)

**Interfaces:**

- Produces: `run_asgi(app: Starlette) -> AsyncContextManager[str]` fixture helper; recorded findings in the spec §9 (update the two UNVERIFIED lines to OBSERVED/FAILED).

- [ ] **Step 1: Write tests against a throwaway FastMCP built inside the test** (`stateless_http=True`, `json_response=True`, static `TokenVerifier` returning `AccessToken(client_id="c1", scopes=["t"], claims={"project": "p"})`, one tool `whoami` returning `get_access_token().client_id`):
  - `test_stateless_tool_sees_access_token`: via `streamablehttp_client(url, headers={"Authorization": "Bearer good"})` + `ClientSession`, `call_tool("whoami")` text == `"c1"`.
  - `test_missing_token_is_401`: raw `httpx.post(url, json=initialize_payload)` without header → status 401 and `WWW-Authenticate` starts with `Bearer`.
  - `test_server_discover_returns_jsonrpc_error_not_5xx`: POST `{"jsonrpc":"2.0","id":1,"method":"server/discover"}` with valid token and headers `Accept: application/json, text/event-stream` → status < 500 and body contains `"error"` with code `-32601` (or record actual behavior).
  - `test_two_independent_clients_no_session_id`: two client sessions succeed; response has no `mcp-session-id` header.
- [ ] **Step 2: Run** `uv run pytest tests/unit/remote/test_sdk_contract.py -v`. Expected: PASS. If `test_stateless_tool_sees_access_token` fails, switch the design to read `ctx.request_context.request.user.access_token` (Context injection) and note it in the spec; if discover returns 5xx or no error, keep `protocol: "legacy"` mandatory (already the contract) and record it.
- [ ] **Step 3: Gate decision.** If stateless fails with SDK client entirely, stop and report to Owner (fallback = stateful bound sessions, spec §5). Otherwise update spec §9 lines with observed results.
- [ ] **Step 4: Commit** `test(remote): SDK 1.29 のステートレス HTTP と認証コンテキストを検証`

### Task 2: Settings, credential registry, token verifier, credential CLI helpers

**Files:**

- Modify: `src/context_store/config.py` (add the `REMOTE_*` fields from spec §6.2 after the dashboard block)
- Create: `src/context_store/remote/__init__.py`, `src/context_store/remote/credentials.py`
- Test: `tests/unit/remote/test_credentials.py`, `tests/unit/test_config.py` (append)

**Interfaces:**

- Produces:
  - `REMOTE_TOOLS: frozenset[str] = frozenset({"memory_save", "memory_search"})`
  - `@dataclass(frozen=True) class Credential: id: str; principal: str; token_sha256: str; project: str; tools: frozenset[str]; expires_at: datetime; revoked: bool`
  - `class CredentialRegistryError(Exception)`
  - `def load_registry(path: Path) -> dict[str, Credential]` (keyed by hash; raises `CredentialRegistryError` with sanitized message)
  - `class RegistryTokenVerifier(TokenVerifier): __init__(self, path: Path, clock: Callable[[], datetime] = utcnow); async verify_token(self, token: str) -> AccessToken | None; @property healthy -> bool`
  - `def hash_token(token: str) -> str` (sha256 hex), `def generate_token() -> str` (`"cgr_" + secrets.token_urlsafe(32)`)
  - `AccessToken` fields: `token="<redacted>"`, `client_id=cred.id`, `subject=cred.principal`, `scopes=sorted(tools)`, `expires_at=int(epoch)`, `claims={"project": cred.project}`

- [ ] **Step 1: Write failing tests** (fixture writes a registry JSON per spec §6.3 to `tmp_path`, mode 0600):
  - `test_remote_settings_defaults`: `Settings()` has `remote_enabled is False`, `remote_port == 8765`, `remote_path == "/mcp"`, `remote_max_concurrent_requests == 8`, `remote_request_timeout_seconds == 30`, `remote_max_request_body_bytes == 262144`, `remote_allowed_hosts == []`.
  - `test_valid_token_returns_scoped_access_token`: claims project `"pilot-synthetic"`, `client_id == "cred-opencode-a"`, `token == "<redacted>"`.
  - `test_unknown_revoked_expired_return_none` (parametrized).
  - `test_registry_rejects` parametrized: duplicate id, duplicate hash, project not in `projects`, project `"Pilot"` / `"a/b"` / `"."`, unknown tool `"memory_delete"`, empty tools, naive `expires_at`, unknown `version` → `CredentialRegistryError`; message does not contain any `token_sha256` value.
  - `test_registry_rejects_group_or_world_writable_file` (mode 0666).
  - `test_revocation_applies_on_next_verify`: verify OK; rewrite file with `revoked: true`; next verify → `None`.
  - `test_invalid_reload_denies_all_then_recovers`: overwrite with `{` → verify `None`, `healthy is False`; restore valid → verify OK, `healthy is True`.
  - `test_generate_and_hash_roundtrip`: `generate_token().startswith("cgr_")`, `len(hash_token(t)) == 64`.
- [ ] **Step 2: Run** `uv run pytest tests/unit/remote/test_credentials.py tests/unit/test_config.py -v` → FAIL (module missing).
- [ ] **Step 3: Implement** `credentials.py`. Reload when `(st_mtime_ns, st_size, st_ino)` changes, checked on each `verify_token`; lookup by computing `hash_token(token)` then `hmac.compare_digest` against the stored hash; expiry compared with `clock()`.
- [ ] **Step 4: Run** the same command → PASS; plus `uv run mypy src/`.
- [ ] **Step 5: Commit** `feat(remote): スコープ付き Bearer Token のクレデンシャルレジストリを追加`

### Task 3: Remote FastMCP app (tools, authorization, timeout, health, concurrency)

**Files:**

- Create: `src/context_store/remote/authz.py`, `src/context_store/remote/app.py`
- Modify: `src/context_store/orchestrator.py` (add `async def health_check(self, timeout: float = 2.0) -> bool` calling `self._storage.get_vector_dimension()` under `asyncio.timeout`, returning `False` on any exception)
- Test: `tests/unit/remote/test_authz.py`, `tests/unit/remote/test_app.py`, `tests/unit/test_orchestrator.py` (append health_check tests)

**Interfaces:**

- Consumes: `RegistryTokenVerifier`, `REMOTE_TOOLS` (Task 2); `ChronosServer.memory_save(content, source, project, tags, importance) -> str`, `ChronosServer.memory_search(query, project, memory_type, top_k, max_tokens) -> str`, `ChronosServer.initialize_for_test(orch)`; `run_asgi` (Task 1).
- Produces:
  - `class AuthorizationDenied(Exception)`; `def authorize(tool: str, requested_project: str | None, token: AccessToken | None) -> str` (returns effective project; raises with message `"forbidden"` or `"project not authorized"`)
  - `def build_remote_app(settings: Settings, server: ChronosServer, verifier: RegistryTokenVerifier) -> Starlette`
  - `class ReadinessState: started: bool; draining: bool` attached as `app.state.readiness`
  - Audit logger name `"context_store.remote.audit"`

- [ ] **Step 1: Write failing `test_authz.py`**:
  - `test_effective_project_from_token_when_omitted` → `"pilot-synthetic"`.
  - `test_same_project_allowed` (`"pilot-synthetic"`, `"  pilot-synthetic "`).
  - `test_project_variants_rejected` parametrized `"pilot-denied"`, `"unknown"`, `"."`, `"/home/x/pilot-synthetic"`, `"Pilot-Synthetic"` → `AuthorizationDenied("project not authorized")`.
  - `test_tool_not_in_scope_forbidden`; `test_missing_token_forbidden`.
- [ ] **Step 2: Write failing `test_app.py`** using a real SQLite orchestrator with `make_mock_embedding_provider(dim=16)` patched as in `tests/integration/test_e2e.py:55-69`, injected via `server.initialize_for_test`, app served with `run_asgi`, `REMOTE_ALLOWED_HOSTS=["127.0.0.1:*"]`:
  - `test_list_tools_exposes_only_two`: names == `{"memory_save", "memory_search"}`; `memory_search` input schema has no `memory_type`; `memory_save.source` enum == `["conversation", "manual"]`.
  - `test_save_then_search_same_project`: saved memory found; stored row `project == "pilot-synthetic"` even when `project` omitted.
  - `test_denied_calls_do_not_mutate` parametrized (out-of-scope project, tool not in scope via a save-less credential): `isError is True`, text == fixed message, `memory_stats(project=None)` total unchanged.
  - `test_search_never_returns_other_project`: seed a memory in `pilot-denied` directly via orchestrator with identical text; remote search returns only `pilot-synthetic` rows.
  - `test_top_k_clamped`: `top_k=1000` returns ≤ 50 results without error.
  - `test_tool_timeout_returns_error`: patch `ChronosServer.memory_search` to sleep beyond `remote_request_timeout_seconds=0.2` → `isError`, text `"timeout"`.
  - `test_concurrency_limit_returns_503`: limit 1, block one call on an `asyncio.Event`, second raw POST → 503 with `Retry-After: 1`.
  - `test_healthz_ok`; `test_readyz_ready_after_startup`; `test_readyz_not_ready_when_registry_invalid`; `test_readyz_not_ready_when_storage_probe_fails` (patch `health_check` → False); `test_readyz_not_ready_when_draining`.
  - `test_bad_host_and_origin_rejected`: `Host: evil.example` → 421; `Origin: https://evil.example` → 403.
  - `test_audit_log_has_no_payload` (caplog): log records for a save contain credential id and tool, and contain neither the content string, the query, nor the token.
- [ ] **Step 3: Run** `uv run pytest tests/unit/remote -v` → FAIL.
- [ ] **Step 4: Implement** `authz.py` and `app.py`: FastMCP per spec §6.4 (`AuthSettings(issuer_url=..., resource_server_url=None)`); tools call `authorize()` then the `ChronosServer` method inside `asyncio.timeout`; map `AuthorizationDenied`/`TimeoutError`/other exceptions to `ToolError` with `"forbidden"`, `"project not authorized"`, `"timeout"`, `"internal error"`; `/healthz` and `/readyz` via `custom_route`; concurrency guard as pure ASGI middleware wrapping only `REMOTE_PATH`; lifespan calls `server.startup()` only when not already initialized, sets `readiness.started`, and on exit sets `draining` then disposes the orchestrator.
- [ ] **Step 5: Run** `uv run pytest tests/unit/remote tests/unit/test_orchestrator.py -v` → PASS; `uv run mypy src/`.
- [ ] **Step 6: Commit** `feat(remote): memory_save/memory_search のみを公開するリモート MCP アプリを追加`

### Task 4: Entry point, opt-in validation, offline runtime, packaging

**Files:**

- Create: `src/context_store/remote/__main__.py`
- Modify: `pyproject.toml` (`[project.scripts] context-store-remote = "context_store.remote.__main__:main"`; extra `remote`); regenerate `uv.lock` with `uv lock` (must show no new packages)
- Test: `tests/unit/remote/test_main.py`, `tests/unit/test_server.py` (append stdio guard)

**Interfaces:**

- Consumes: `build_remote_app`, `RegistryTokenVerifier`, `generate_token`, `hash_token`.
- Produces: `def main(argv: list[str] | None = None) -> int` with subcommands `serve` (default), `credential-generate`, `credential-hash`, `backup` (implemented in Task 6); `def validate_remote_settings(settings: Settings) -> None` raising `RemoteConfigError`.

- [ ] **Step 1: Write failing tests**:
  - `test_refuses_when_disabled`: `REMOTE_ENABLED` unset → `main([])` returns 2, stderr mentions `REMOTE_ENABLED`, no uvicorn started (patch `uvicorn.Server`).
  - `test_refuses_non_pilot_profile` parametrized `STORAGE_BACKEND=postgres`, `CACHE_BACKEND=redis`, `EMBEDDING_PROVIDER=openai` → 2.
  - `test_refuses_missing_credentials_or_hosts`.
  - `test_offline_env_set_before_import`: after `main` validation path, `os.environ["HF_HUB_OFFLINE"] == "1"`; pre-set `HF_HUB_OFFLINE=0` is preserved.
  - `test_uvicorn_config`: captured `uvicorn.Config` has `proxy_headers is False`, `server_header is False`, `access_log is False`, `timeout_graceful_shutdown == 35`, host/port from settings.
  - `test_credential_generate_prints_token_and_hash_only` (no files created in cwd); `test_credential_hash_reads_stdin`.
  - `test_stdio_surface_unchanged` (in `test_server.py`): stdio `mcp` tool names == the 8 existing names and resources == `{"memory://stats", "memory://projects"}`; `context_store.__main__.main` still calls `mcp.run()` with no transport argument.
- [ ] **Step 2: Run** `uv run pytest tests/unit/remote/test_main.py tests/unit/test_server.py -v` → FAIL.
- [ ] **Step 3: Implement** `__main__.py` (argparse; set offline env with `os.environ.setdefault` before importing `context_store.server`; validate; build verifier and app; run `uvicorn.Server(uvicorn.Config(...))`).
- [ ] **Step 4: Run** tests → PASS; `uv lock --check` passes; `git diff uv.lock` shows only metadata for the new extra.
- [ ] **Step 5: Commit** `feat(remote): context-store-remote エントリーポイントと opt-in 検証を追加`

### Task 5: End-to-end sharing, restart and denial matrix (SDK client)

**Files:**

- Create: `tests/integration/test_remote_mcp.py`

**Interfaces:**

- Consumes: `build_remote_app`, `RegistryTokenVerifier`, `run_asgi`, `streamablehttp_client`.

- [ ] **Step 1: Write tests** (registry with `cred-a`, `cred-b` → `pilot-synthetic`; `cred-x` → `pilot-denied`; `cred-ro` tools `["memory_search"]`; one revoked; one expired; SQLite file in `tmp_path`, mock embeddings):
  - `test_two_sessions_share_memory_across_session_end_and_restart`: session A saves unique marker `"synthetic-marker-<uuid>"`, closes; session B searches → found; dispose app/orchestrator, build a new app over the same DB file, session B' searches → found.
  - `test_out_of_scope_principal_cannot_see_marker`: `cred-x` search → marker absent.
  - `test_denial_matrix` parametrized: no header, `Bearer wrong`, revoked, expired → HTTP 401; `cred-ro` save → tool error `"forbidden"`; `cred-a` with `project="pilot-denied"` → `"project not authorized"`; each asserts total row count unchanged.
  - `test_revoked_token_rejected_after_file_change`: `cred-a` works; rewrite registry with `cred-a` revoked; next request 401.
  - `test_concurrent_saves_from_two_clients`: 10 concurrent saves split across A/B succeed; row count == 10 (dedup disabled by unique contents).
- [ ] **Step 2: Run** `uv run pytest tests/integration/test_remote_mcp.py -v` → PASS (fix production code in the owning module if not).
- [ ] **Step 3: Commit** `test(remote): 2 クライアント共有・再起動・拒否マトリクスの統合テストを追加`

### Task 6: Log sanitization audit and consistent backup

**Files:**

- Modify: log statements found by the audit on the save/search path (`src/context_store/ingestion/pipeline.py`, `src/context_store/retrieval/pipeline.py`, `src/context_store/orchestrator.py`, `src/context_store/server.py`) — only downgrade payload-bearing INFO+ lines to DEBUG or remove the payload
- Create: `src/context_store/remote/backup.py`
- Modify: `src/context_store/remote/__main__.py` (wire `backup --output PATH`)
- Test: `tests/unit/remote/test_log_sanitization.py`, `tests/integration/test_remote_backup.py`

**Interfaces:**

- Produces: `def backup_sqlite(src_path: Path, dest_path: Path) -> None` (Python `sqlite3` online backup API from a read-only `file:...?mode=ro` URI connection; refuses existing `dest_path`; `chmod 0600`).

- [ ] **Step 1: Write failing tests**:
  - `test_save_and_search_emit_no_payload_at_info`: caplog at INFO over a full `orchestrator.save` + `search` with marker content/query → no record message contains the marker.
  - `test_backup_while_running_restores_in_isolated_dir`: save marker via remote app, run `backup_sqlite` while app is live, start a second app on the copy in a different `tmp_path` dir → search finds marker; original DB unaffected.
  - `test_backup_refuses_existing_destination`.
- [ ] **Step 2: Run** `uv run pytest tests/unit/remote/test_log_sanitization.py tests/integration/test_remote_backup.py -v` → FAIL.
- [ ] **Step 3: Implement** backup and the log changes (verify sqlite-vec tables are copied; load the extension on the read connection only if required by the backup API — it is not for page copy).
- [ ] **Step 4: Run** → PASS; full `uv run pytest tests/unit/ -v` still PASS.
- [ ] **Step 5: Commit** `feat(remote): ログのペイロード除去とオンラインバックアップを追加`

### Task 7: Container build contract

**Files:**

- Create: `docker/remote/Dockerfile`, `docker/remote/compose.example.yml`, `docker/remote/download_model.py`
- Test: `tests/unit/remote/test_container_contract.py` (static checks)

**Interfaces:**

- Consumes: `context-store-remote` entry point; spec §6.6 values.

- [ ] **Step 1: Write failing static tests**: Dockerfile `FROM python:3.12-slim@sha256:` (digest pinned) in every stage; contains `uv sync --frozen --no-dev --extra remote`; `ARG MODEL_REVISION` with no default-less use (build fails if empty); `USER 10001:10001`; `ENV HF_HUB_OFFLINE=1`, `LOCAL_MODEL_NAME=/opt/models/ruri-v3-310m`, `EMBEDDING_DIMENSION=768`, `SQLITE_DB_PATH=/data/memories.db`, `REMOTE_CREDENTIALS_FILE=/run/secrets/chronos-credentials.json`; `HEALTHCHECK` hits `/readyz`; `ENTRYPOINT ["context-store-remote"]`. Compose example: no literal secrets, port published on `127.0.0.1` only, `read_only: true`, `tmpfs: /tmp`, `stop_grace_period: 45s`, `mem_limit`/`cpus` set, credentials mounted `:ro`.
- [ ] **Step 2: Run** `uv run pytest tests/unit/remote/test_container_contract.py -v` → FAIL.
- [ ] **Step 3: Implement** files. `download_model.py` uses `huggingface_hub.snapshot_download(repo_id="cl-nagoya/ruri-v3-310m", revision=MODEL_REVISION, local_dir=...)` at build stage only. Choose the revision hash from the model repo at implementation time and record it in `docs/remote-mcp.md`.
- [ ] **Step 4: Run** static tests → PASS. If Docker is available and Owner allows the model download: `docker build -f docker/remote/Dockerfile --build-arg MODEL_REVISION=<sha> -t chronos-graph-remote:dev .`, then `docker run --rm --network none` with a fixture registry and verify `/readyz` becomes 200 and image size; otherwise mark NOT_RUN.
- [ ] **Step 5: Commit** `build(remote): リモート Pilot 用コンテナビルド契約を追加`

### Task 8: Deployment interface docs and verification record

**Files:**

- Create: `docs/remote-mcp.md`
- Modify: `SPEC.md` §7.1.1 and §12, `docs/configuration.md`, `README.md` (one-line link only)
- Test: `npx markdownlint-cli2 docs/remote-mcp.md SPEC.md docs/configuration.md` (or the repo's configured markdown lint)

- [ ] **Step 1: Write `docs/remote-mcp.md`** with sections mapped to Eternal SPEC §3.2 fields (spec §6.8 and §7), client examples (OpenCode 2.4.2: `type: "remote"`, `url`, `oauth: false`, `protocol: "legacy"`, `headers: {"Authorization": "Bearer {env:CHRONOS_REMOTE_TOKEN}"}`; Claude Code: `claude mcp add --transport http chronos-remote <url> --header "Authorization: Bearer $CHRONOS_REMOTE_TOKEN"`), credential lifecycle (generate, hash, add, revoke by `revoked: true`, effect on next request), failure modes table (bad registry → deny all + 503 ready, storage down → 503 ready + tool `"internal error"`, saturation → 503, timeout → `"timeout"`), backup/restore/rollback rules, limitations (no OAuth, no 2026-07-28, no cancel notification, single writer, same-project dedup), and a **Verification record** table with columns Check / Result (`OBSERVED` / `NOT_RUN` / `UNKNOWN` / `FAILED`) / Evidence, prefilled from Tasks 1–7 and listing OpenCode 2.4.2 two-session live run and Claude Code check as NOT_RUN (Owner-gated).
- [ ] **Step 2: Update SPEC/config/README** per spec §6.8 without altering stdio descriptions.
- [ ] **Step 3: Run** markdown lint and the full verification set from Global Constraints → all PASS.
- [ ] **Step 4: Commit** `docs(remote): Eternal 向けリモート MCP デプロイ契約を追加`

### Task 9 (Owner-gated, not automatic): Live client verification

Run only after explicit Owner approval of temporary client configuration and a local run.

- [ ] **Step 1:** Start `context-store-remote` locally on `127.0.0.1` with a synthetic registry and fresh DB.
- [ ] **Step 2:** Two independent OpenCode 2.4.2 sessions: A saves marker, both exit, server restarts, B retrieves marker. Repeat once with `protocol: "auto"` to record fallback behavior.
- [ ] **Step 3:** Optional Claude Code 2.1.x check with the same server.
- [ ] **Step 4:** Update the Verification record in `docs/remote-mcp.md`; remove temporary client configuration and credentials.
