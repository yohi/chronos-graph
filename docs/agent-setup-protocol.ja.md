# セットアップ案内（日本語）

[English canonical Agent Setup Protocol](agent-setup-protocol.md)

> [!NOTE]
> この文書は人間向けの導入案内です。AIエージェントの規範的な実行手順は
> [英語のAgent Setup Protocol](agent-setup-protocol.md) を唯一の正本とします。
> エージェントには英語正本を読ませてください。

## 動作モード

| 利用方法 | 意味 | 参照先 |
| --- | --- | --- |
| Local stdio（配布Package） | `--source remote` と `uvx` によるローカル起動 | [英語正本](agent-setup-protocol.md) |
| Local stdio（Checkout） | `--source local` による起動 | [英語正本](agent-setup-protocol.md) |
| Managed Remote MCP | 承認済みの認証付きStreamable HTTP Serverへ接続 | [Remote MCP](remote-mcp.md#5-client-configuration) |
| 開発環境 | リポジトリ開発用環境 | [AGENTS.md](../AGENTS.md) |

`--source remote` はパッケージ取得元の指定であり、HTTP接続ではありません。
Managed Remoteは保存・検索の限定Pilotです。Eternalによるデプロイは別途承認が必要です。
pre-execution安全評価Hookは [ChronosGate](https://github.com/yohi/chronos-gate) の責務です。

## Local stdioの導入

実行コマンド、承認要件、パラメータ、検証手順は
[Agent Setup Protocol](agent-setup-protocol.md) に従ってください。
dry-runとproduction、Storage、Embedding、Graph、Cache、取り込み方式、対象Agent
（Claude Code / Codex / OpenCode）を選択します。
配布PackageではReleaseの完全なCommit SHAとソースアーカイブのチェックサムを確認します。
`scripts/bootstrap.sh` は既存の設定・Agent資産同期経路であり、RemoteのHTTP Installerではありません。

selectiveは必要な知識のみ保存する方式です。allはターン終了Hookと互換Gatewayを使用します
（Gateway URLは `MCP_GATEWAY_URL`）。Managed Remote Pilotはall-mode取り込みの対象外です。

設定は [Configuration Reference](https://raw.githubusercontent.com/yohi/chronos-graph/master/docs/configuration.md)、
次元不一致時は [Migration Guide](https://raw.githubusercontent.com/yohi/chronos-graph/master/docs/migration.md) を参照してください。

## Managed Remoteへの接続

承認済みPrivate Endpointには [Remote MCPクライアント設定](remote-mcp.md#5-client-configuration) を使用します。
OpenCodeの検証済み設定形式、Credentialの管理、ProjectとToolの制限は同文書を参照してください。
秘密値はチャットや設定ファイルに直接貼り付けないでください。
Agent設定変更やテスト記憶の送信には所有者の承認が必要です。

## 導入の完了

Local stdioは英語正本Phase 7に従い、資産同期、MCP初期化、取り込み方式ごとの検証を行います。
Managed Remoteは認可済み合成データの接続確認と実環境のDeployment Admissionを区別します。
未実行の検証を成功として扱わないでください。
