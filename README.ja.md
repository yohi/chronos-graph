# ChronosGraph

[English](README.md)

> MCP-based long-term memory system for AI agents using temporal knowledge graphs.

---

[![CI](https://github.com/yohi/chronos-graph/actions/workflows/ci.yml/badge.svg)](https://github.com/yohi/chronos-graph/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/yohi/chronos-graph)](https://github.com/yohi/chronos-graph/releases/latest)
[![Python](https://img.shields.io/badge/python-3.12%2B-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

> [!NOTE]
> このドキュメントは [英語版](README.md) の日本語訳です。内容に相違がある場合は英語版が正規の情報源です。

ChronosGraph は、AIエージェント（Claude Code / Gemini CLI / Cursor 等）に
[Model Context Protocol](https://modelcontextprotocol.io/) (MCP) サーバーとして、
セッションを跨いだ永続的な長期記憶を提供します。

情報は孤立したベクトルではなく、時間軸を伴う多層グラフとして保存されます。
これにより、**エピソード記憶**（経験）、**セマンティック記憶**（事実）、
**手続き記憶**（ワークフロー）の各層を追跡できます。
減衰モデルと重要度スコアにより、記憶の肥大化を防ぎながら有用な知識を保持します。

> [!IMPORTANT]
> v3.3.0から、既定のLocal stdio（`context-store`）に加え、明示的に有効化するRemote MCP Pilot（`context-store-remote`）を提供します。
> Remoteは認証付きの限定的な保存・検索サービスです。本番デプロイや汎用マルチテナントを保証しません。
> 詳細は [Remote MCP](docs/remote-mcp.md) を参照してください。stdioの未実装フィルタ等は [SPEC.md](SPEC.md) §7 に記載しています。

---

## はじめ方

| したいこと | 参照先 |
| --- | --- |
| MCP 長期記憶サーバーとして使う | [Quick Start](#quick-start) |
| Remote MCPをホスティング・接続する | [Remote MCP](docs/remote-mcp.md) |
| AIエージェントに設定させる | [Agent Setup Protocol](docs/agent-setup-protocol.ja.md) または [AGENTS.md](AGENTS.md) |
| ローカル開発環境を整える | [Development](#development) |
| 設定項目をすべて確認する | [Configuration Reference](docs/configuration.md) |
| 古いバージョンから移行する | [Migration Guide](docs/migration.md) |
| トラブルを解決する | [Troubleshooting guides](docs/troubleshooting/) |

---

## Quick Start

リポジトリをクローンせず、`uvx` で即座に実行するのが最も簡単です。
タグ付きリリースは [release-please](https://github.com/googleapis/release-please) によって作成され、
GitHub tarball から直接インストールできます。

### Claude Desktop（リリース tarball 版）

`~/Library/Application Support/Claude/claude_desktop_config.json`（macOS）または
`%APPDATA%\Claude\claude_desktop_config.json`（Windows）に以下を追加します。
リリースで公開された full commit SHA を使用し、セットアップ手順に従って
source archive の checksum を検証してください。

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

本番環境では `<full-commit-sha>` をリリースで公開された full commit SHA に置き換え、
対応する source archive の checksum を設定登録前に検証してください。詳細は
[AIエージェント向け自動セットアップ](docs/agent-setup-protocol.ja.md) を参照してください。

クライアントを再読み込みし、MCP初期化を確認してください。[使い方](#使い方) の合成データの保存・検索を試すことが最初の成功条件です。
初回のLocal Model利用ではモデル取得が必要な場合があります。この例はLocal stdioであり、Managed RemoteへのHTTP接続ではありません。
Claude DesktopはJSON内の `${VAR}` を展開しません。秘密情報の扱いは [設定](docs/configuration.md) を参照してください。

---

## 特徴

- **ハイブリッド検索** — ベクトル検索 + キーワード検索 + グラフ結果を RRF で融合
  （グラフ有効時）
- **多層記憶モデル** — エピソード / セマンティック / 手続き の3層
- **時間的減衰** — 指数関数的減衰スコアで古い記憶を整理
  （明示的な `memory_prune` は現行実装では SQLite バックエンドのみ実行）
- **重複排除** — Append-only 置換 + SUPERSEDES グラフエッジで変遷を追跡
- **ライトウェイトモード** — SQLite + sqlite-vec でゼロ設定で起動
- **スケーラブル** — PostgreSQL + Neo4j + Redis への切り替え対応、
  Supabase Data API による HTTPS 経由のアクセス
  （Supabase + Neo4j Aura は `async_outbox` モードにより解禁）
- **適応型記憶の拡張ポイント** — ActionLogger / RewardSignal / PolicyHook。学習済みPolicyの実装を意味しない。
- **Dashboard Web UI** — React + FastAPI のダッシュボード、
  Cytoscape.js によるグラフ可視化とリアルタイムログストリーミング
- **ChronosGate 連携** — ツール実行前の安全評価は独立リポジトリ
  [ChronosGate](https://github.com/yohi/chronos-gate) として提供

---

## 仕組み

保存時に記憶を分類・チャンク化・埋め込みし、検索時はベクトル・キーワード・任意のグラフ結果を融合します。
両Transportは同じ記憶エンジンを再利用しますが、公開契約は異なります。

| Mode | Entry point | Scope |
| --- | --- | --- |
| Local stdio | `context-store` | ローカルTool/Resource、設定可能なBackend |
| Managed Remote Pilot | `context-store-remote` | Credentialで認可された保存・検索、SQLite、インメモリCache、オフラインLocal Model |

RemoteのProjectはCredentialに紐付くため、stdioのProject正規化を適用しません。
技術仕様は [SPEC.md](SPEC.md)、Remote契約は [Remote MCP](docs/remote-mcp.md) を参照してください。

## Agent Setup

導入は [日本語セットアップ案内](docs/agent-setup-protocol.ja.md) を参照し、AIエージェントには英語正本を読ませてください。

```text
Set up https://github.com/yohi/chronos-graph for my AI agent.
Follow https://raw.githubusercontent.com/yohi/chronos-graph/master/docs/agent-setup-protocol.md.
```

## 使い方

selectiveモードで、認可済みの非機密な合成データを保存・検索するTool引数の例です。Remoteでは `project` を省略するかCredentialに紐付く正確なProjectを指定します。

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

正確なリクエスト / レスポンススキーマとエラー意味論は [SPEC.md](SPEC.md) で定義されています。

---

## 設定

特に重要な変数は以下の通りです:

- `STORAGE_BACKEND` — `sqlite`、`postgres`、`supabase`
- `GRAPH_ENABLED` — `true` または `false`
- `CACHE_BACKEND` — `inmemory` または `redis`
- `EMBEDDING_PROVIDER` — `local-model`、`openai`、`litellm`、`custom-api`
- `EMBEDDING_DIMENSION` — ストレージスキーマと一致させる必要があります（デフォルト `768`）
- `CHRONOS_INGESTION_MODE` — `selective`（エージェント主導のツール呼び出し）または
  `all`（フックによるターン終了自動保存）

完全な設定リファレンス、デフォルト値、必須項目、セキュリティ上の注意については
[docs/configuration.md](docs/configuration.md) を参照してください。
モデル固有のガイドは [docs/embedding-models.ja.md](docs/embedding-models.ja.md) を参照してください。

---

## ドキュメント

- [Agent Setup Protocol](docs/agent-setup-protocol.ja.md) — AIエージェント向け長期記憶 MCP の
  インストール・設定手順
- [AGENTS.md](AGENTS.md) — 本リポジトリで作業する AI コーディングエージェント向けの
  正規指示書
- [Configuration Reference](docs/configuration.md) — 環境変数の完全な一覧
- [Migration Guide](docs/migration.md) — バージョン間の移行手順
- [Embedding Models Guide](docs/embedding-models.ja.md) — 埋め込みモデルの選定・切り替えガイド
- [Troubleshooting](docs/troubleshooting/) — 運用上の問題解決
- [SPEC.md](SPEC.md) — 正規の技術仕様書
- [Roadmap #384](https://github.com/yohi/chronos-graph/issues/384) / [Changelog](CHANGELOG.md)
- [Remote MCP](docs/remote-mcp.md) — 認証付きRemote MCPとEternal向け契約

---

## Development

Python コマンドはすべて `uv` を通して実行してください。

```bash
# 依存関係のインストール
uv sync --all-extras

# テスト
uv run pytest tests/unit/ -v
# 結合テストは loopback のみの network namespace でだけ実行できます（SPEC.md §18.6）
unshare -rn sh -c 'ip link set lo up && uv run --no-sync pytest tests/integration/ -v'

# Lint / format
uv run ruff check src/ tests/
uv run ruff format --check src/ tests/

# 型チェック
uv run mypy src/
```

フロントエンド (`frontend/`):

```bash
pnpm install
pnpm run lint
pnpm run test:unit
```

隔離されたテスト・静的解析サンドボックスについては [SPEC.md §18](SPEC.md) を参照してください。

開発環境のセットアップを委譲する場合:

```text
Set up https://github.com/yohi/chronos-graph for local development.
Follow https://raw.githubusercontent.com/yohi/chronos-graph/master/AGENTS.md.
```

---

## マイグレーション

デフォルトの埋め込み次元数が **1024** から **768** に変更されました。
古いスキーマから再埋め込みまたはストレージカラムの更新を行わずにアップグレードすると、
起動時に `ConfigurationError` が発生します。
再埋め込みスクリプトとスキーマ更新 SQL については
[docs/migration.md](docs/migration.md) を参照してください。

---

## ライセンス

MIT License — [LICENSE](LICENSE)
