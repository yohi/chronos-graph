# ChronosGraph

[日本語](README.ja.md)

> MCP-based long-term memory system for AI agents using temporal knowledge graphs.

---

[![CI](https://github.com/yohi/chronos-graph/actions/workflows/ci.yml/badge.svg)](https://github.com/yohi/chronos-graph/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/yohi/chronos-graph)](https://github.com/yohi/chronos-graph/releases/latest)
[![Python](https://img.shields.io/badge/python-3.12%2B-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

ChronosGraph gives AI agents (Claude Code, Gemini CLI, Cursor, etc.)
persistent, session-spanning long-term memory through a
[Model Context Protocol](https://modelcontextprotocol.io/) (MCP) server.

Information is stored as a temporal, multi-layer graph rather than as isolated
vectors, tracking how memories evolve across **episodic** (experiences),
**semantic** (facts), and **procedural** (workflows) layers. A decay model and
importance scoring keep storage from growing indefinitely while preserving
useful knowledge.

> [!IMPORTANT]
> v3.3.0 introduces an opt-in authenticated Remote MCP pilot (`context-store-remote`) alongside the default local stdio server (`context-store`).
> Remote is a bounded private save/search service, not a general multi-tenant or production deployment guarantee.
> See [Remote MCP](docs/remote-mcp.md) for constraints and evidence; existing stdio filter limitations are in [SPEC.md](SPEC.md) §7.

---

## Get Started

| I want to... | Start here |
| --- | --- |
| Use ChronosGraph as an MCP memory server | [Quick Start](#quick-start) |
| Host or connect to a remote MCP service | [Remote MCP](docs/remote-mcp.md) |
| Configure an AI agent to use it | [Agent Setup Protocol](docs/agent-setup-protocol.md) or [AGENTS.md](AGENTS.md) |
| Set up the repo for local development | [Development](#development) |
| See all configuration options | [Configuration Reference](docs/configuration.md) |
| Migrate from an older version | [Migration Guide](docs/migration.md) |
| Troubleshoot errors | [Troubleshooting guides](docs/troubleshooting/) |

---

## Quick Start

The fastest way to run ChronosGraph is with `uvx`, without cloning the
repository. Tagged releases are published through
[release-please](https://github.com/googleapis/release-please) and can be
installed directly from a GitHub tarball.

### Claude Desktop (release tarball)

Add the following block to
`~/Library/Application Support/Claude/claude_desktop_config.json` (macOS) or
`%APPDATA%\Claude\claude_desktop_config.json` (Windows). Use the full commit
SHA published for the release and verify its archive checksum as described in
the setup protocol.

```json
{
  "mcpServers": {
    "chronos-graph": {
      "command": "uvx",
      "args": [
        "--from",
        "context-store-mcp[all] @ https://github.com/yohi/chronos-graph/archive/<full-commit-sha>.tar.gz",
        "context-store"
      ],
      "env": {
        "STORAGE_BACKEND": "sqlite",
        "GRAPH_ENABLED": "true",
        "CACHE_BACKEND": "inmemory"
      }
    }
  }
}
```

For a production setup, replace `<full-commit-sha>` with the full commit SHA
published for the release and verify the corresponding source archive checksum
before registering the configuration. See the [Agent Setup Protocol](docs/agent-setup-protocol.md).

Reload the client and verify MCP initialization, then save and retrieve a synthetic
test memory as shown in [Usage](#usage). Initial local-model use may require a
model download. This launches local stdio, not a managed HTTP endpoint.
Claude Desktop does not expand `${VAR}` in JSON; see [Configuration](docs/configuration.md)
for secret handling.

---

## Features

- **Hybrid search** — vector + keyword + graph results merged with reciprocal
  rank fusion (when graph is enabled).
- **Multi-layer memory** — episodic / semantic / procedural layers.
- **Temporal decay** — exponential decay scores keep old memories tidy
  (explicit `memory_prune` currently runs only on the SQLite backend).
- **Deduplication** — append-only replacement with `SUPERSEDES` graph edges to
  track evolution.
- **Lightweight mode** — SQLite + `sqlite-vec` with zero external services.
- **Scalable backends** — PostgreSQL + Neo4j + Redis, plus Supabase Data API
  over HTTPS (Supabase + Neo4j Aura require `async_outbox` mode).
- **Adaptive-memory extension points** — `ActionLogger`, `RewardSignal`, `PolicyHook`; no learned policy claim.
- **Dashboard Web UI** — React + FastAPI dashboard with Cytoscape.js graph
  visualization and real-time log streaming.
- **ChronosGate integration** — pre-execution safety evaluation is provided by
  the separate [ChronosGate](https://github.com/yohi/chronos-gate) repository.

---

## How It Works

The memory engine classifies, chunks and embeds saved content, then fuses vector,
keyword and optional graph results for retrieval. Both transports reuse the
engine but expose different contracts.

| Mode | Entry point | Scope |
| --- | --- | --- |
| Local stdio | `context-store` | Local tools/resources and configurable backends |
| Managed remote pilot | `context-store-remote` | Credential-scoped save/search, SQLite, in-memory cache and offline local model |

Remote project identity is credential-bound, not the local project normalization
contract. See [SPEC.md](SPEC.md) and [Remote MCP](docs/remote-mcp.md).

## Agent Setup

Delegate automated setup to the [canonical Agent Setup Protocol](docs/agent-setup-protocol.md).
It distinguishes local package installation from connecting to an existing remote endpoint.

```text
Set up https://github.com/yohi/chronos-graph for my AI agent.
Follow https://raw.githubusercontent.com/yohi/chronos-graph/master/docs/agent-setup-protocol.md.
```

## Usage

In selective mode, use authorized, non-sensitive synthetic data. These are illustrative tool arguments. For remote, omit `project` or supply the exact credential-bound project.

```json
{
  "tool": "memory_save",
  "params": {
    "content": "Synthetic example: run unit tests before changing the API.",
    "project": "my-project",
    "tags": ["preference"]
  }
}
```

```json
{
  "tool": "memory_search",
  "params": {
    "query": "What is the API change convention?",
    "project": "my-project",
    "top_k": 5
  }
}
```

The exact request/response schemas and error semantics are defined in
[SPEC.md](SPEC.md).

---

## Configuration

The most important variables are:

- `STORAGE_BACKEND` — `sqlite`, `postgres`, or `supabase`.
- `GRAPH_ENABLED` — `true` or `false`.
- `CACHE_BACKEND` — `inmemory` or `redis`.
- `EMBEDDING_PROVIDER` — `local-model`, `openai`, `litellm`, or `custom-api`.
- `EMBEDDING_DIMENSION` — must match the storage schema (default `768`).
- `CHRONOS_INGESTION_MODE` — `selective` (agent-driven tool calls) or `all`
  (turn-end auto-save via hook).

For the complete reference, defaults, required values, and security notes,
see [docs/configuration.md](docs/configuration.md). For model-specific
guidance, see [docs/embedding-models.md](docs/embedding-models.md).

---

## Documentation

- [Agent Setup Protocol](docs/agent-setup-protocol.md) — install and configure
  ChronosGraph as a long-term-memory MCP server for an AI agent.
- [AGENTS.md](AGENTS.md) — canonical repository-specific instructions for AI
  coding agents working on this repo.
- [Configuration Reference](docs/configuration.md) — complete environment-variable
  catalog.
- [Migration Guide](docs/migration.md) — version migration procedures.
- [Embedding Models Guide](docs/embedding-models.md) — choosing and switching
  embedding models.
- [Troubleshooting](docs/troubleshooting/) — operational problem solving.
- [SPEC.md](SPEC.md) — normative technical specification.
- [Roadmap #384](https://github.com/yohi/chronos-graph/issues/384) / [Changelog](CHANGELOG.md)
- [Remote MCP Pilot](docs/remote-mcp.md) — opt-in authenticated remote MCP
  (`context-store-remote`) and its deployment contract.

---

## Development

Run all Python commands through `uv`.

```bash
# Install dependencies
uv sync --all-extras

# Tests
uv run pytest tests/unit/ -v
# Integration tests run only in a loopback-only network namespace (SPEC.md §18.6)
unshare -rn sh -c 'ip link set lo up && uv run --no-sync pytest tests/integration/ -v'

# Lint / format
uv run ruff check src/ tests/
uv run ruff format --check src/ tests/

# Type check
uv run mypy src/
```

Frontend (in `frontend/`):

```bash
pnpm install
pnpm run lint
pnpm run test:unit
```

For isolated test/static-analysis sandboxes, see [SPEC.md §18](SPEC.md).

To delegate development setup:

```text
Set up https://github.com/yohi/chronos-graph for local development.
Follow https://raw.githubusercontent.com/yohi/chronos-graph/master/AGENTS.md.
```

---

## Migration

The default embedding dimension changed from **1024** to **768**. Upgrading from
an older schema without re-embedding or updating the storage column will raise a
`ConfigurationError` on startup. See [docs/migration.md](docs/migration.md) for
the re-embedding script and schema-update SQL.

---

## License

MIT License — [LICENSE](LICENSE)
