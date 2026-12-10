# Agent Setup Protocol

This English document is the canonical agent-facing setup procedure. The
[Japanese setup guide](agent-setup-protocol.ja.md) is a human-facing overview.

## Choose the transport first

The bootstrap phases below configure **local stdio**. The existing flag
`--source remote` means a released package launched locally with `uvx`, not
HTTP. `--source local` means a local checkout. Neither flag deploys a remote service.

For an already deployed managed remote endpoint, use the
[Remote MCP client contract](remote-mcp.md#5-client-configuration).
Confirm the approved private endpoint, client, credential-bound project and
allowed tools. Obtain explicit approval before changing configuration,
installing agent assets or sending synthetic test data. Never collect raw
tokens in chat or create ad-hoc client config files; use the existing
configuration ownership mechanism, or hand instructions to the Owner if that
mechanism cannot support the connection. Do not run bootstrap as an HTTP
installer or deploy Eternal here. Remote exposes only scoped save/search,
not all-mode hooks, `session_flush`, URL ingestion or administrative tools.
Verify MCP initialization and a scope-appropriate synthetic smoke test; do not
treat a connection test as deployment admission or assume timed-out saves failed.

For local stdio, continue with the mandatory protocol below.

> [!CAUTION]
> **Mandatory instruction for AI agents:**
> If you are an AI agent (Claude Code, Gemini CLI, Cursor, etc.), you MUST follow this protocol before taking any action with side effects (installing software, creating or modifying files, running commands).
>
> The actual setup is performed mechanically through `scripts/bootstrap.sh`. AI agents are strictly forbidden from creating configuration files or hook scripts from scratch, in order to avoid configuration drift.
>
> Your role is to ask the user for the required settings, then pass the answers as arguments to `scripts/bootstrap.sh`.
>
> Even if `.env` or configuration files already exist, start again from Phase 1 unless you are certain they were created through this protocol.
<!-- alert boundary -->

> [!IMPORTANT]
> **Strict ask constraint:**
> When executing any **BLOCKING STEP** in this protocol, do not rely on plain chat interaction. Use `ask_question` or an equivalent tool so the user explicitly selects or agrees in the UI.

---

## Setup Phases

### Phase 1: Determine the goal and execution mode (BLOCKING STEP)

Before calling any tool that makes changes, ask the user:

1. **Setup target:**
   - `mcp` — configure the long-term-memory MCP server.
   - If the user wants a pre-execution safety-evaluation hook, stop and point them to the separate [ChronosGate](https://github.com/yohi/chronos-gate) repository instead.
2. **Execution mode:**
   - `production` — actually build or change the environment.
   - `dry-run` — only simulate and explain; make no changes.

---

### Phase 2: Confirm detailed settings (BLOCKING STEP)

#### Case A: Long-term-memory MCP

Use `ask_question` (or equivalent) to collect the following choices at once.

*(Note: ChronosGraph's long-term-memory MCP setup does not include an LLM evaluator. Safety evaluation is handled by ChronosGate.)*

1. **Local stdio package source / launch method:**
   - `remote` (recommended): run the released package with `uvx` without cloning it for the server. Bootstrap still requires a local checkout or an extracted release tarball containing `scripts/bootstrap.sh` and `agent-assets/`.
   - `local`: run directly inside a local clone of this repository.
2. **Ingestion mode:**
   - `all`: automatically save the full conversation log at the end of each agent turn. Requires a hook script.
   - `selective` (recommended): the agent saves only important information via the `memory_save` tool. No hook script is required.
3. **Storage backend:**
   - `sqlite` (recommended): zero-config, lightweight.
   - `postgres`: production backend with pgvector.
   - `supabase`: production backend through the Supabase Data API.
4. **Graph relationships:**
   - enabled: SQLite uses an internal graph; PostgreSQL and Supabase use an external Neo4j. Supabase graph mode also requires `async_outbox`.
   - disabled (recommended): fast, simple, lightweight setup.
5. **Cache:**
   - `inmemory` (recommended): managed in process memory.
   - `redis`: external Redis cache server.
6. **Embedding provider:**
   - `local-model` (recommended): local model such as `cl-nagoya/ruri-v3-310m`.
   - `openai`: OpenAI Embedding API.
   - `litellm`: model accessed through LiteLLM.
   - `custom-api`: your own custom API.

Additional inputs:

- **When PostgreSQL is selected:** confirm that pgvector is enabled.
- **When `local-model` is selected:** ask for the local model name (default: `cl-nagoya/ruri-v3-310m`).
- **When `openai`, `litellm`, or `custom-api` is selected:** ask for the embedding model name (e.g. `text-embedding-3-small`).
- **When `litellm` is selected:** ask for the LiteLLM base URL.
- **When `custom-api` is selected:** ask for the custom embedding API endpoint.

For the complete required-variable list, read the [Configuration Reference](https://raw.githubusercontent.com/yohi/chronos-graph/master/docs/configuration.md).

#### Case B: Safety-evaluation hook

ChronosGraph itself does not set up safety-evaluation hooks. If the user asks for one, point them to the ChronosGate repository and do **not** run `scripts/bootstrap.sh`.

---

### Phase 3: Collect parameters (BLOCKING STEP)

Based on the answers above, use input tools to collect any required parameters.

> **Security note:** When a URL contains a password, ask the user to enter the password part as a placeholder such as `[YOUR-PASSWORD]`. Set the real password directly in `.env` in Phase 6.

#### Case A: Long-term-memory MCP

- **PostgreSQL host:** e.g. `localhost` or the deployed database hostname.
- **PostgreSQL port:** e.g. `5432`.
- **PostgreSQL database name:** e.g. `context_store`.
- **PostgreSQL user:** e.g. `context_store`.
- **Supabase project URL:** e.g. `https://your-project.supabase.co` (enter the API key in Phase 6).
- **Neo4j connection URI:** e.g. `neo4j+s://[YOUR-USER]:[YOUR-PASSWORD]@host`.
- **Redis connection URL:** e.g. `redis://default:[YOUR-PASSWORD]@host:port`.
- **LiteLLM base URL:** required when `litellm` is selected.
- **Custom embedding API endpoint:** required when `custom-api` is selected.
- **Gateway URL:** required for `all` mode; ChronosGraph does not install the gateway.
  Set it as `MCP_GATEWAY_URL` and verify it before registering the hook.

Do not pass the PostgreSQL password to `scripts/bootstrap.sh`; enter it in `.env`
in Phase 6.

#### Case B: Safety-evaluation hook

Defer to the ChronosGate instructions. Do **not** write `CHRONOS_EVALUATOR_*` settings into ChronosGraph's `.env` from this protocol.

---

### Phase 4: Select target AI agents (BLOCKING STEP)

Use `ask_question` (or equivalent) to let the user select one or more of `claudecode`, `codex`, or `opencode`. Empty selection is invalid.

Even in `--non-interactive` mode, do not implicitly select an agent. Pass the explicit selection to `--agents` as a single CSV value.

---

### Phase 5: Run `scripts/bootstrap.sh`

Invoke `scripts/bootstrap.sh` with the collected parameters. Do not edit or create files directly; let the script do all the work.
Before a `production` run, use a structured Ask immediately before invoking
the script to confirm that synchronization may update the selected Agent's
machine-global instruction/Skill paths. If the user does not approve those
paths, run `dry-run` only or stop.

`--agents` must be a single CSV value. The bootstrap script canonicalizes the value before it starts side effects and installs or synchronizes the Skills and instructions for both ingestion modes.

`--source=local|remote` declares whether the MCP server will use the local
checkout or a released package. It does not download or extract bootstrap files,
and it does not select `uvx` by itself. The SSOT for Agent assets is always
`agent-assets/` in the checkout used to run bootstrap. Use `--mcp-method` and
`--uv-from` to select the release package launch command, not an HTTP endpoint.

For `remote`, use the full commit SHA published for the release rather than a
mutable tag. Obtain the checksum asset published with that release, verify the
archive before extracting it, and then run bootstrap from the verified checkout.
For example:

```bash
RELEASE_TAG="v<version>"
RELEASE_COMMIT_SHA="<full-40-character-commit-sha>"
RELEASE_TARBALL_NAME="chronos-graph-${RELEASE_COMMIT_SHA}.tar.gz"
RELEASE_TARBALL_URL="https://github.com/yohi/chronos-graph/archive/${RELEASE_COMMIT_SHA}.tar.gz"
RELEASE_CHECKSUM_URL="https://github.com/yohi/chronos-graph/releases/download/${RELEASE_TAG}/${RELEASE_TARBALL_NAME}.sha256"
curl -fL "$RELEASE_TARBALL_URL" -o "$RELEASE_TARBALL_NAME"
curl -fL "$RELEASE_CHECKSUM_URL" -o "$RELEASE_TARBALL_NAME.sha256"
if command -v sha256sum >/dev/null 2>&1; then
  sha256sum -c "$RELEASE_TARBALL_NAME.sha256"
elif command -v shasum >/dev/null 2>&1; then
  shasum -a 256 -c "$RELEASE_TARBALL_NAME.sha256"
else
  printf '%s\n' "sha256sum or shasum is required to verify the release archive" >&2
  exit 1
fi
tar -xzf "$RELEASE_TARBALL_NAME"
cd <extracted-checkout>

./scripts/bootstrap.sh \
  --type mcp \
  --mode production \
  --backend postgres \
  --embedding local-model \
  --cache inmemory \
  --graph false \
  --source remote \
  --mcp-method uvx \
  --uv-from "$RELEASE_TARBALL_URL" \
  --ingestion-mode selective \
  --agents <comma_separated_agents> \
  --db-host <db_host> \
  --db-port <db_port> \
  --db-name <db_name> \
  --db-user <db_user>
```

Use the corresponding collected values for other backends and modes. Complete
Phase 6 in the `.env` inside this extracted checkout. When Supabase is selected,
write the collected project URL as `SUPABASE_URL` in `.env`; `bootstrap.sh` only
enables the Supabase configuration and does not write this URL. If required
credentials are not already present, bootstrap skips MCP configuration and the
local connection check instead of failing before Phase 6. After entering the
values, generate `mcp_config.json` with `scripts/generate_config.py` using the
same backend, embedding, graph, cache, method, and immutable `--uv-from`
arguments, or provide those values through the client's environment.
`generate_config.py` reads the URL and credentials from `.env`.

If `opencode` is selected in `all` mode, confirm before running that the user's `~/.npmrc` already has the `@yohi` GitHub Packages registry mapping and a credential source with read access. The agent must not create, update, or save `.npmrc` or tokens.

#### Example command

```bash
./scripts/bootstrap.sh \
  --type <type> \
  --mode <mode> \
  --backend <backend> \
  --embedding <embedding> \
  --cache <cache> \
  --graph <graph> \
  --source <source> \
  --ingestion-mode <ingestion-mode> \
  --agents <comma_separated_agents> \
  [--db-host <db_host>] [--db-port <db_port>] [--db-name <db_name>] [--db-user <db_user>] \
  [--neo4j-uri <neo4j_uri>] [--neo4j-user <neo4j_user>] \
  [--redis-url <redis_url>] \
  [--embedding-model <embedding_model>] \
  [--litellm-api-base <litellm_api_base>] \
  [--custom-api-endpoint <custom_api_endpoint>]
```

For a local checkout, use `--mcp-method uv` so the generated MCP configuration
uses the checkout's uv environment. For `all` mode with Claude Code or Codex,
register the generated `scripts/chronos-turn-hook.sh` (or `.cmd` on Windows)
as the client's turn-end/Stop hook. OpenCode uses the plugin configuration
managed by the synchronization step and still requires the documented
GitHub Packages credential prerequisite.

---

### Phase 6: Enter secrets

This phase applies only when the execution mode is `production`.

- **production:** Ask the user to open the `.env` created in the checkout used
  in Phase 5, set the collected Supabase URL as `SUPABASE_URL` when applicable,
  and replace placeholders such as `[YOUR-PASSWORD]` with real passwords and
  API keys (e.g. `OPENAI_API_KEY`, `SUPABASE_KEY`). Wait for confirmation before
  proceeding. Never paste secret values into chat or command arguments. The
  generated `mcp_config.json` may contain secrets after regeneration; protect
  it as a secret-bearing file and remove it after registering the client when
  the client can receive values through its environment instead.
- **dry-run:** Do not open or edit `.env`, and do not collect or enter secrets.
  Proceed directly to Phase 7.

---

### Phase 7: Verify the synchronization result

Verification depends on the selected execution mode:

- **dry-run:** Verify only the synchronization plan, bundle digest, and
  diagnostics. Do not require a transaction commit, installed instructions or
  Skills, preservation checks, or hook artifacts; dry-run does not create them.
  Use an already available checkout. Do not download or extract a release
  archive, install dependencies, edit `.env`, register a client, or modify
  global Agent files during dry-run.
- **production:** After successful synchronization, verify the transaction
  commit, installed instructions for the selected Agents, both Skills for each
  selected Agent, digest match, preservation of out-of-marker instructions,
  preservation of other Skills, allowed legacy warnings, and hook-artifact
  success for `all` mode. Register or explicitly hand off the generated MCP
  configuration, reload the client, and perform an MCP initialization. In
  `selective` mode, run a `memory_search`/`memory_save` smoke test. In `all`
  mode, do not call `memory_save` or `session_flush` directly; verify the
  configured gateway is reachable and that a real turn-end event reaches the
  gateway, then use the resulting stored memory for the read-side check.
  Otherwise report setup as incomplete.

For dimension mismatches, read the [Migration Guide](https://raw.githubusercontent.com/yohi/chronos-graph/master/docs/migration.md)
and preserve the old vectors until re-embedding and validation are complete.

If `all` mode is rejected because an old Save prompt is detected as a preflight collision, ask the user to delete the detected old Save prompt manually and re-run bootstrap. The rejection happens before writes and hook setup, and bootstrap does not automatically delete old or duplicated prompts.

If `selective` mode is used, or if an old Recall prompt is detected in `all` mode, confirm the warning and re-run after manual deletion if needed.
