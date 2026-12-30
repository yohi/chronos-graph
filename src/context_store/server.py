"""MCP Server (FastMCP) - ChronosGraph の MCP エントリーポイント。

FastMCP を使用して 7 ツールと 2 リソースを公開する。
Orchestrator は初回ツール呼び出し時に遅延初期化する(MCPハンドシェイク時は
重いモジュールをロードしない)。
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

from mcp.server.fastmcp import FastMCP

from context_store.utils.project_normalizer import normalize_project_name

if TYPE_CHECKING:
    from context_store.config import Settings
    from context_store.orchestrator import Orchestrator

logger = logging.getLogger(__name__)


@asynccontextmanager
async def _server_lifespan(_: FastMCP) -> AsyncIterator[None]:
    await _server.startup()
    try:
        yield
    finally:
        if _server._orchestrator is not None:
            await _server._orchestrator.dispose()


# FastMCP インスタンス(グローバル)
mcp: FastMCP = FastMCP("chronos-graph", lifespan=_server_lifespan)

# ---------------------------------------------------------------------------
# ChronosServer クラス(状態管理 + ビジネスロジック)
# ---------------------------------------------------------------------------


class ChronosServer:
    """ChronosGraph MCP サーバーの状態と操作を管理するクラス。

    遅延初期化パターンを採用し、MCPハンドシェイク時には重いモジュールを
    ロードしない。

    Note:
        _url_semaphore は asyncio.Semaphore によるプロセスレベルの制限です。
        MCPサーバーが複数プロセスで起動された場合、この Semaphore はプロセス単位
        での制限となり、システム全体の真の制限にはなりません。
    """

    def __init__(self, settings: "Settings | None" = None) -> None:
        self._injected_settings = settings
        self._disposed: bool = False
        self._orchestrator: "Orchestrator | None" = None
        self._init_lock: asyncio.Lock = asyncio.Lock()
        self._initialized: bool = False
        self._settings: "Settings | None" = None
        # URLフェッチ用 asyncio.Semaphore はプロセスレベルの制限です。
        # MCPサーバーが複数プロセスで起動された場合、この Semaphore はプロセス単位
        # での制限となり、システム全体の真の制限にはなりません。
        self._url_semaphore: asyncio.Semaphore | None = None

    async def _do_initialize(self) -> None:
        """Orchestrator を実際に初期化する。"""
        from context_store.config import get_settings
        from context_store.orchestrator import create_orchestrator

        self._settings = self._injected_settings or get_settings()
        self._orchestrator = await create_orchestrator(self._settings)

    async def startup(self) -> None:
        """MCP サーバー起動前に Orchestrator とストレージを初期化する。"""
        await self._ensure_initialized()

    async def _ensure_initialized(self) -> None:
        """Orchestrator を遅延初期化する(二重初期化を防ぐ)。

        asyncio.Lock を使用して複数の同時非同期呼び出し時でも
        デッドロック・重複初期化を防ぐ。
        """
        async with self._init_lock:
            if not self._initialized:
                await self._do_initialize()

                if self._orchestrator is None:
                    raise RuntimeError("Orchestrator not initialized")

                if self._url_semaphore is None:
                    # 指摘に基づき、Orchestrator が提供する公開プロパティを再利用する
                    self._url_semaphore = asyncio.Semaphore(
                        self._orchestrator.url_fetch_concurrency
                    )
                    logger.warning(
                        "現在のURLフェッチ制限はプロセススコープです。マルチプロセス実行時は制限を超過する可能性があります。",
                    )

                # ライフサイクルマネージャーを開始
                try:
                    await self._orchestrator.start_lifecycle()
                    self._initialized = True
                except Exception as e:
                    logger.error(f"Failed to start lifecycle manager: {e}")
                    raise

    @property
    def orchestrator(self) -> "Orchestrator | None":
        """初期化済みの Orchestrator (未初期化なら None)。"""
        return self._orchestrator

    async def shutdown(self) -> None:
        """Orchestrator を一度だけ破棄する (部分初期化後も安全、冪等)。"""
        if self._disposed or self._orchestrator is None:
            return
        self._disposed = True
        await self._orchestrator.dispose()

    async def initialize_for_test(self, orchestrator: Orchestrator) -> None:
        """テスト用に Orchestrator を直接注入して初期化する。

        Args:
            orchestrator: 使用する Orchestrator インスタンス。
        """
        async with self._init_lock:
            if self._initialized:
                return

            self._orchestrator = orchestrator
            self._url_semaphore = asyncio.Semaphore(self._orchestrator.url_fetch_concurrency)
            # ライフサイクルマネージャーを開始
            try:
                await self._orchestrator.start_lifecycle()
                self._initialized = True
            except Exception as e:
                logger.error(f"Failed to start lifecycle manager for test: {e}")
                raise

    # ---------------------------------------------------------------------------
    # ツールハンドラ
    # ---------------------------------------------------------------------------

    async def session_flush(
        self,
        conversation_log: str,
        session_id: str | None = None,
        project: str | None = None,
        tags: list[str] | None = None,
    ) -> str:
        """会話ログをバックグラウンドでバッチ保存する。

        Args:
            conversation_log: 会話ログ全文 (User: .../Assistant: ... 形式)。
                最大長は settings.session_flush_max_log_length で制御される。
            session_id: セッション識別子(省略可、自動生成)。
            project: プロジェクト名。
            tags: タグのリスト。

        Returns:
            処理結果の JSON 文字列。
        """
        await self._ensure_initialized()
        if self._orchestrator is None:
            raise RuntimeError("Orchestrator not initialized")

        result = await self._orchestrator.session_flush(
            conversation_log=conversation_log,
            session_id=session_id,
            project=project,
            tags=tags,
        )
        return json.dumps(result)

    async def memory_save(
        self,
        content: str,
        source: str = "conversation",
        project: str | None = None,
        tags: list[str] | None = None,
        importance: float | None = None,
    ) -> str:
        """テキストコンテンツを記憶として保存する。

        Args:
            content: 保存するテキスト。
            source: ソース種別("conversation", "manual", "url")。デフォルト "conversation"。
            project: プロジェクト名。
            tags: タグのリスト。
            importance: 重要度スコア(0.0〜1.0)。

        Returns:
            保存結果の JSON 文字列。
        """
        await self._ensure_initialized()
        if self._orchestrator is None:
            raise RuntimeError("Orchestrator not initialized")

        from context_store.models.memory import SourceType

        try:
            source_type = SourceType(source)
        except ValueError:
            logger.warning(
                "無効なソース種別が指定されました: %r。'conversation' を使用します。", source
            )
            source_type = SourceType.CONVERSATION

        effective_tags: list[str] = tags if tags is not None else []
        metadata: dict[str, list[str] | str | float] = {
            "tags": effective_tags,
        }
        if project is not None:
            metadata["project"] = project
        if importance is not None:
            metadata["importance"] = importance

        results = await self._orchestrator.save(
            content,
            source_type=source_type,
            metadata=metadata,
        )
        return json.dumps({"saved": len(results), "results": [str(r) for r in results]})

    async def memory_save_url(
        self,
        url: str,
        project: str | None = None,
        tags: list[str] | None = None,
    ) -> str:
        """URL からコンテンツを取得して記憶として保存する。

        Note:
            asyncio.Semaphore によりプロセスレベルで URL 取得の並行数を制限する。
            MCPサーバーが複数プロセスで起動された場合は制限を超過する可能性がある。

        Args:
            url: 取得する URL。
            project: プロジェクト名。
            tags: タグのリスト。

        Returns:
            保存結果の JSON 文字列。
        """
        await self._ensure_initialized()
        if self._orchestrator is None:
            raise RuntimeError("Orchestrator not initialized")
        if self._url_semaphore is None:
            raise RuntimeError("URL semaphore not initialized")

        effective_tags: list[str] = tags if tags is not None else []
        metadata: dict[str, list[str] | str] = {"tags": effective_tags}
        if project is not None:
            metadata["project"] = project

        async with self._url_semaphore:
            results = await self._orchestrator.save_url(url, metadata=metadata)

        return json.dumps({"saved": len(results), "results": [str(r) for r in results]})

    async def memory_search(
        self,
        query: str,
        project: str | None = None,
        memory_type: str | None = None,
        top_k: int = 10,
        max_tokens: int | None = None,
        strict: bool = False,
    ) -> str:
        """コンテキストを検索する。

        Args:
            query: 検索クエリ。
            project: プロジェクトフィルタ。
            memory_type: 記憶種別フィルタ("episodic", "semantic", "procedural")。
            top_k: 返す最大件数。
            max_tokens: 最大トークン数。
            strict: True の場合、検索ソースの障害を例外として伝える (リモート用)。

        Returns:
            検索結果の JSON 文字列。
        """
        await self._ensure_initialized()
        if self._orchestrator is None:
            raise RuntimeError("Orchestrator not initialized")

        # strict はリモート専用。stdio の呼び出し形を変えないため True のときだけ渡す。
        extra: dict[str, bool] = {"strict": True} if strict else {}
        result = await self._orchestrator.search(
            query,
            project=project,
            memory_type=memory_type,
            top_k=top_k,
            max_tokens=max_tokens,
            **extra,
        )
        return json.dumps(result, default=str)

    async def memory_search_graph(
        self,
        query: str,
        edge_types: list[str] | None = None,
        depth: int = 2,
        project: str | None = None,
    ) -> str:
        """グラフトラバーサル検索を実行する。

        Args:
            query: 起点となるクエリ。
            edge_types: 辿るエッジ種別(省略または空で全種別)。
            depth: 論理深さの上限(1 以上)。
            project: 探索範囲とするプロジェクト(必須)。

        Returns:
            グラフ検索結果の JSON 文字列。
        """
        await self._ensure_initialized()
        if self._orchestrator is None:
            raise RuntimeError("Orchestrator not initialized")

        result = await self._orchestrator.search_graph(
            query,
            edge_types=edge_types,
            depth=depth,
            project=project,
        )
        return json.dumps(result, default=str)

    async def memory_delete(self, memory_id: str) -> str:
        """記憶を削除する。

        Args:
            memory_id: 削除する記憶の ID。

        Returns:
            削除結果の JSON 文字列。
        """
        await self._ensure_initialized()
        if self._orchestrator is None:
            raise RuntimeError("Orchestrator not initialized")

        deleted = await self._orchestrator.delete(memory_id)
        return json.dumps({"deleted": deleted, "memory_id": memory_id})

    async def memory_prune(
        self,
        older_than_days: int = 90,
        dry_run: bool = True,
    ) -> str:
        """古い記憶を削除する。

        Args:
            older_than_days: この日数より古い記憶を削除対象とする。
            dry_run: True の場合は削除せず対象件数のみを返す(デフォルト True)。

        Returns:
            削除結果の JSON 文字列。
        """
        await self._ensure_initialized()
        if self._orchestrator is None:
            raise RuntimeError("Orchestrator not initialized")

        count = await self._orchestrator.prune(
            older_than_days=older_than_days,
            dry_run=dry_run,
        )
        return json.dumps(
            {
                "count": count,
                "dry_run": dry_run,
                "older_than_days": older_than_days,
            }
        )

    async def memory_stats(self, project: str | None = None) -> str:
        """ストレージの統計情報を返す。

        Args:
            project: プロジェクトフィルタ(None の場合は全体)。

        Returns:
            統計情報の JSON 文字列。
        """
        await self._ensure_initialized()
        if self._orchestrator is None:
            raise RuntimeError("Orchestrator not initialized")

        result = await self._orchestrator.stats(project=project)
        return json.dumps(result, default=str)

    async def memory_list_projects(self) -> str:
        """プロジェクト一覧を返す。"""
        await self._ensure_initialized()
        if self._orchestrator is None:
            raise RuntimeError("Orchestrator not initialized")

        projects = await self._orchestrator.list_projects()
        return json.dumps({"projects": projects})


# ---------------------------------------------------------------------------
# グローバルサーバーインスタンス
# ---------------------------------------------------------------------------

_server = ChronosServer()


# ---------------------------------------------------------------------------
# FastMCP ツール登録
# ---------------------------------------------------------------------------


@mcp.tool()
async def session_flush(
    conversation_log: str,
    session_id: str | None = None,
    project: str | None = None,
    tags: list[str] | None = None,
) -> str:
    """会話ログをバックグラウンドでバッチ保存する。

    Args:
        conversation_log: 会話ログ全文 (User: .../Assistant: ... 形式)。
            最大長は settings.session_flush_max_log_length で制御される。
            超過時はバリデーションエラーを返す。
        session_id: セッション識別子(省略可、自動生成)。
        project: プロジェクト名。
        tags: タグのリスト。
    """
    normalized_project = normalize_project_name(project)
    return await _server.session_flush(
        conversation_log=conversation_log,
        session_id=session_id,
        project=normalized_project,
        tags=tags,
    )


@mcp.tool()
async def memory_save(
    content: str,
    source: str = "conversation",
    project: str | None = None,
    tags: list[str] | None = None,
    importance: float | None = None,
) -> str:
    """テキストコンテンツを記憶として保存する。

    Args:
        content: 保存するテキスト。
        source: ソース種別("conversation", "manual", "url")。デフォルト "conversation"。
        project: プロジェクト名。
        tags: タグのリスト。
        importance: 重要度スコア(0.0〜1.0)。
    """
    normalized_project = normalize_project_name(project)
    return await _server.memory_save(
        content=content,
        source=source,
        project=normalized_project,
        tags=tags,
        importance=importance,
    )


@mcp.tool()
async def memory_save_url(
    url: str,
    project: str | None = None,
    tags: list[str] | None = None,
) -> str:
    """URL からコンテンツを取得して記憶として保存する。

    Args:
        url: 取得する URL。
        project: プロジェクト名。
        tags: タグのリスト。
    """
    normalized_project = normalize_project_name(project)
    return await _server.memory_save_url(url=url, project=normalized_project, tags=tags)


@mcp.tool()
async def memory_search(
    query: str,
    project: str | None = None,
    memory_type: str | None = None,
    top_k: int = 10,
    max_tokens: int | None = None,
) -> str:
    """コンテキストを検索する。

    Args:
        query: 検索クエリ。
        project: プロジェクトフィルタ。
        memory_type: 記憶種別フィルタ("episodic", "semantic", "procedural")。
            省略時は全種別。それ以外の値はエラー。
        top_k: 返す最大件数。
        max_tokens: 最大トークン数。
    """
    normalized_project = normalize_project_name(project)
    return await _server.memory_search(
        query=query,
        project=normalized_project,
        memory_type=memory_type,
        top_k=top_k,
        max_tokens=max_tokens,
    )


@mcp.tool()
async def memory_search_graph(
    query: str,
    edge_types: list[str] | None = None,
    depth: int = 2,
    project: str | None = None,
) -> str:
    """グラフトラバーサル検索を実行する。

    Args:
        query: 起点となるクエリ。
        edge_types: 辿るエッジ種別(省略または空で全種別)。未知の種別はエラー。
        depth: 論理深さの上限(1 以上、GRAPH_MAX_LOGICAL_DEPTH 以下)。
        project: 探索範囲とするプロジェクト(必須)。
    """
    normalized_project = normalize_project_name(project)
    return await _server.memory_search_graph(
        query=query,
        edge_types=edge_types,
        depth=depth,
        project=normalized_project,
    )


@mcp.tool()
async def memory_delete(memory_id: str) -> str:
    """記憶を削除する。

    Args:
        memory_id: 削除する記憶の ID。
    """
    return await _server.memory_delete(memory_id=memory_id)


@mcp.tool()
async def memory_prune(
    older_than_days: int = 90,
    dry_run: bool = True,
) -> str:
    """古い記憶を削除する。

    Args:
        older_than_days: この日数より古い記憶を削除対象とする。
        dry_run: True の場合は削除せず対象件数のみを返す(デフォルト True)。
    """
    return await _server.memory_prune(
        older_than_days=older_than_days,
        dry_run=dry_run,
    )


@mcp.tool()
async def memory_stats(project: str | None = None) -> str:
    """ストレージの統計情報を返す。

    Args:
        project: プロジェクトフィルタ(None の場合は全体)。
    """
    normalized_project = normalize_project_name(project)
    return await _server.memory_stats(project=normalized_project)


# ---------------------------------------------------------------------------
# FastMCP リソース登録
# ---------------------------------------------------------------------------


@mcp.resource("memory://stats")
async def stats_resource() -> str:
    """記憶ストレージの統計情報リソース。"""
    return await _server.memory_stats()


@mcp.resource("memory://projects")
async def projects_resource() -> str:
    """プロジェクト一覧リソース。"""
    return await _server.memory_list_projects()


__all__ = ["ChronosServer", "mcp"]
