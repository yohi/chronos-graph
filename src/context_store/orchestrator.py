"""Orchestrator - ChronosGraph MCP システムのメインファサード。

Settings から各アダプター・パイプラインを束ね、外部への操作インターフェースを提供する。
RL 拡張フックを受け取り、None の場合は NoOp 実装を使用する。
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, cast

from context_store.config import Settings
from context_store.extensions.noop import NoOpActionLogger, NoOpPolicyHook, NoOpRewardSignal
from context_store.models.graph import EDGE_TYPES, GraphQuery
from context_store.models.memory import MemoryType, SourceType
from context_store.models.search import SearchStrategy
from context_store.storage.protocols import MemoryFilters
from context_store.utils.project_normalizer import normalize_project_name

if TYPE_CHECKING:
    from context_store.embedding.protocols import EmbeddingProvider
    from context_store.extensions.protocols import ActionLogger, PolicyHook, RewardSignal
    from context_store.ingestion.batch_processor import BatchProcessor
    from context_store.ingestion.pipeline import IngestionPipeline, IngestionResult
    from context_store.ingestion.task_registry import TaskRegistry
    from context_store.lifecycle.manager import LifecycleManager
    from context_store.retrieval.pipeline import RetrievalPipeline, RetrievalResponse
    from context_store.storage.protocols import CacheAdapter, GraphAdapter, StorageAdapter
    from context_store.sync.outbox_worker import OutboxWorker


logger = logging.getLogger(__name__)


# memory_search_graph が返す最大件数 (公開 API に件数の引数はない)
GRAPH_SEARCH_RESULT_LIMIT = 10


class ConfigurationError(Exception):
    """設定エラー。ベクトル次元の不一致などを示す。"""


class Orchestrator:
    """ChronosGraph MCP システムのメインファサード。

    各アダプター・パイプラインを束ね、操作を委譲する。

    Args:
        storage: ストレージアダプター。
        graph: グラフアダプター(None の場合はグラフ機能無効)。
        cache: キャッシュアダプター。
        embedding_provider: 埋め込みプロバイダー。
        ingestion_pipeline: 取り込みパイプライン。
        retrieval_pipeline: 検索パイプライン。
        lifecycle_manager: ライフサイクルマネージャー。
        task_registry: タスクレジストリ。
        batch_processor: バッチ処理ラッパー。
        action_logger: RL 拡張: アクションロガー(None の場合は NoOp)。
        reward_signal: RL 拡張: 報酬シグナル(None の場合は NoOp)。
        policy_hook: RL 拡張: 検索戦略フック(None の場合は NoOp)。
        settings: アプリケーション設定。
    """

    def __init__(
        self,
        storage: "StorageAdapter",
        graph: "GraphAdapter | None",
        cache: "CacheAdapter",
        embedding_provider: "EmbeddingProvider",
        ingestion_pipeline: "IngestionPipeline",
        retrieval_pipeline: "RetrievalPipeline",
        lifecycle_manager: "LifecycleManager",
        task_registry: "TaskRegistry",
        action_logger: "ActionLogger | None" = None,
        reward_signal: "RewardSignal | None" = None,
        policy_hook: "PolicyHook | None" = None,
        settings: "Settings | None" = None,
        batch_processor: "BatchProcessor | None" = None,
        outbox_worker: "OutboxWorker | None" = None,
    ) -> None:
        self._storage = storage
        self._graph = graph
        self._cache = cache
        self._embedding_provider = embedding_provider
        self._ingestion_pipeline = ingestion_pipeline
        self._retrieval_pipeline = retrieval_pipeline
        self._lifecycle_manager = lifecycle_manager
        self._task_registry = task_registry
        self._batch_processor = batch_processor
        self._settings = settings
        self._flush_lock = asyncio.Lock()
        self._outbox_worker = outbox_worker
        self._outbox_worker_task: asyncio.Task[Any] | None = None

        # RL 拡張フック(None の場合は NoOp)
        self.action_logger: "ActionLogger" = (
            action_logger if action_logger is not None else NoOpActionLogger()
        )
        self.reward_signal: "RewardSignal" = (
            reward_signal if reward_signal is not None else NoOpRewardSignal()
        )
        self.policy_hook: "PolicyHook" = (
            policy_hook if policy_hook is not None else NoOpPolicyHook()
        )

    async def _check_vector_dimension(self) -> None:
        """ストレージに保存されたベクトル次元と現在の次元を比較する。

        - stored_dim が None の場合は初回起動として警告ログを出して続行する。
        - stored_dim != current_dim の場合は ConfigurationError を raise する。
        """
        stored_dim = await self._storage.get_vector_dimension()
        current_dim = self._embedding_provider.dimension

        if stored_dim is None:
            logger.warning(
                "ベクトル次元が不明です（stored_dim=None）。"
                "初回起動の場合は正常です。現在の dimension=%d を使用します。",
                current_dim,
            )
            return

        if stored_dim != current_dim:
            raise ConfigurationError(
                f"ベクトル次元の不一致が検出されました: ストレージ内の次元={stored_dim}, "
                f"現在の embedding provider の次元={current_dim}。\n"
                "このまま起動すると既存のベクトルデータと互換性がなくなります。\n\n"
                "リカバリ手順:\n"
                "1. モデルを変更した場合: 'uv run python scripts/migrate_dimension.py' "
                "を実行して再埋め込みを行ってください。\n"
                "2. スキーマが古い場合 (PostgreSQL/Supabase): docs/migration.md の該当する"
                "移行手順に従ってください。既存の embedding を embedding_old に保持し、"
                "新しい次元のカラムへ再埋め込みし、全件検証後に切り替えてください。\n"
                "3. 設定ミスの場合: .env の EMBEDDING_DIMENSION をストレージと一致するように"
                "修正してください。\n"
                "4. 別環境として開始する場合:\n"
                "   SQLite: SQLITE_DB_PATH 環境変数を新しいパスに変更してください。\n"
                "   PostgreSQL: 別の DB 名（POSTGRES_DB）を指定してください。\n"
                "5. 全データを初期化する場合:\n"
                "   SQLite: DB ファイルを手動で削除してください。\n"
                "   PostgreSQL: スキーマを再構築してください（DROP SCHEMA public CASCADE など）。"
            )

    # ---------------------------------------------------------------------------
    # 操作の委譲
    # ---------------------------------------------------------------------------

    async def session_flush(
        self,
        conversation_log: str,
        session_id: str | None = None,
        project: str | None = None,
        tags: list[str] | None = None,
    ) -> dict[str, Any]:
        """会話ログをバックグラウンドでバッチ保存する (Fire-and-forget)。

        Args:
            conversation_log: 会話ログ全文。
            session_id: セッション ID (None の場合は自動生成)。
            project: プロジェクト名。
            tags: タグのリスト。

        Returns:
            status=accepted の dict、またはエラー dict。
        """
        # 入力バリデーション
        if not conversation_log:
            return {"error": "conversation_log must not be empty"}

        if self._settings:
            max_log_length = self._settings.session_flush_max_log_length
        else:
            max_log_length = Settings.model_fields["session_flush_max_log_length"].default

        if len(conversation_log) > max_log_length:
            return {
                "error": f"conversation_log exceeds maximum length of {max_log_length} characters"
            }

        if self._task_registry is None or self._batch_processor is None:
            return {"error": "Batch processing is not configured"}

        effective_session_id = session_id or str(uuid.uuid4())

        async def _flush_wrapper() -> None:
            """バックグラウンドでバッチ処理を実行する。"""
            if self._batch_processor is None:
                # ロジック上ここには来ないはずだが、防御的にチェック
                return

            try:
                await self._batch_processor.process(
                    conversation_log,
                    session_id=effective_session_id,
                    project=normalize_project_name(project),
                    tags=tags,
                )
            except Exception as e:
                logger.error("Failed to process session flush for %s: %s", effective_session_id, e)

        async with self._flush_lock:
            # 同時実行数チェック
            if self._settings:
                max_jobs = self._settings.batch_max_concurrent_jobs
            else:
                max_jobs = Settings.model_fields["batch_max_concurrent_jobs"].default

            if len(self._task_registry) >= max_jobs:
                return {"error": "Too many concurrent jobs"}

            # チャンク数推定
            estimated_chunks = await self._batch_processor.estimate_chunks(conversation_log)

            # バックグラウンドタスク作成
            task = asyncio.create_task(
                _flush_wrapper(),
                name=f"session_flush:{effective_session_id}",
            )
            self._task_registry.register(task)

        return {"status": "accepted", "estimated_chunks": estimated_chunks}

    async def save(
        self,
        content: str,
        source_type: SourceType = SourceType.MANUAL,
        metadata: dict[str, Any] | None = None,
    ) -> list["IngestionResult"]:
        """テキストコンテンツを保存する。

        Args:
            content: 保存するテキスト。
            source_type: ソース種別。
            metadata: 付加メタデータ。

        Returns:
            IngestionResult のリスト。
        """
        if metadata is not None and "project" in metadata:
            metadata["project"] = normalize_project_name(metadata["project"])

        results = await self._ingestion_pipeline.ingest(
            content, source_type=source_type, metadata=metadata
        )
        await self._lifecycle_manager.on_memory_saved()
        return results

    async def save_url(
        self,
        url: str,
        metadata: dict[str, Any] | None = None,
    ) -> list["IngestionResult"]:
        """URL からコンテンツを取得して保存する。

        Args:
            url: 取得する URL。
            metadata: 付加メタデータ。

        Returns:
            IngestionResult のリスト。
        """
        if metadata is not None and "project" in metadata:
            metadata["project"] = normalize_project_name(metadata["project"])

        results = await self._ingestion_pipeline.ingest(
            url, source_type=SourceType.URL, metadata=metadata
        )
        await self._lifecycle_manager.on_memory_saved()
        return results

    async def search(
        self,
        query: str,
        project: str | None = None,
        memory_type: str | None = None,
        top_k: int = 10,
        max_tokens: int | None = None,
        strict: bool = False,
    ) -> RetrievalResponse:
        """コンテキストを検索する。

        PolicyHook.adjust_strategy() を通して検索戦略を調整してから
        RetrievalPipeline.search() に委譲する。

        Args:
            query: 検索クエリ。
            project: プロジェクトフィルタ。
            memory_type: 記憶種別フィルタ("episodic", "semantic", "procedural")。
                None の場合は全種別を対象とする。
            top_k: 返す最大件数。
            max_tokens: 最大トークン数。
            strict: True の場合、検索ソースの障害を空結果にせず例外として伝える。

        Returns:
            検索結果の dict。

        Raises:
            ValueError: memory_type が未知の値の場合。
        """
        normalized_project = normalize_project_name(project)
        if project is not None and normalized_project is None:
            raise ValueError("project is required for memory_search")

        if memory_type is not None:
            try:
                memory_type = MemoryType(memory_type).value
            except ValueError:
                allowed = ", ".join(t.value for t in MemoryType)
                raise ValueError(
                    f"Invalid memory_type: {memory_type!r}. Must be one of: {allowed}"
                ) from None

        base_strategy = SearchStrategy()
        adjusted_strategy = await self.policy_hook.adjust_strategy(query, base_strategy)

        result = await self._retrieval_pipeline.search(
            query,
            project=normalized_project,
            top_k=top_k,
            max_tokens=max_tokens,
            strategy=adjusted_strategy,
            strict=strict,
            memory_type=memory_type,
        )
        return result

    async def search_graph(
        self,
        query: str,
        edge_types: list[str] | None = None,
        depth: int = 2,
        project: str | None = None,
    ) -> RetrievalResponse:
        """クエリに近い記憶を起点に、グラフを有界探索する。

        Args:
            query: 起点となるクエリ(ベクトル検索で起点ノードを特定)。
            edge_types: 辿るエッジ種別(None または空リストで全種別)。
            depth: 論理深さの上限(1 以上 graph_max_logical_depth 以下)。
            project: 探索範囲とするプロジェクト(必須)。

        Returns:
            グラフ検索結果の dict。graph.status が探索の結末を示す。

        Raises:
            ValueError: project がない、または edge_types / depth が不正な場合。
            RuntimeError: グラフが無効な場合、または起点の検索に失敗した場合。
        """
        normalized_project = normalize_project_name(project)
        if normalized_project is None:
            raise ValueError("project is required for memory_search_graph")
        graph_query = self._validate_graph_query(edge_types, depth)

        if self._graph is None:
            raise RuntimeError("グラフ機能が無効です。graph_enabled=true を設定してください。")

        return await self._retrieval_pipeline.search(
            query,
            project=normalized_project,
            top_k=GRAPH_SEARCH_RESULT_LIMIT,
            graph_query=graph_query,
        )

    def _validate_graph_query(self, edge_types: list[str] | None, depth: int) -> GraphQuery:
        if edge_types is not None and not isinstance(edge_types, list):
            raise ValueError("edge_types must be a list of edge type names")
        requested = list(dict.fromkeys(edge_types or []))
        unknown = [t for t in requested if t not in EDGE_TYPES]
        if unknown:
            raise ValueError(
                f"Invalid edge_types: {unknown!r}. Must be one of: {', '.join(sorted(EDGE_TYPES))}"
            )

        max_depth: int = (
            self._settings.graph_max_logical_depth
            if self._settings
            else Settings.model_fields["graph_max_logical_depth"].default
        )
        # bool は int の部分型なので明示的に除外する
        if type(depth) is not int or not 1 <= depth <= max_depth:
            raise ValueError(f"Invalid depth: {depth!r}. Must be an integer from 1 to {max_depth}")
        return GraphQuery(edge_types=requested, depth=depth)

    async def delete(self, memory_id: str) -> bool:
        """記憶を削除する。

        StorageAdapter.delete_memory()、GraphAdapter.delete_node()、
        CacheAdapter.invalidate() を順に呼び出す。

        Args:
            memory_id: 削除する記憶の ID。

        Returns:
            削除成功時は True。
        """
        deleted = await self._storage.delete_memory(memory_id)
        try:
            if self._graph is not None:
                await self._graph.delete_node(memory_id)
        except Exception as e:
            logger.error("Failed to delete node from graph for memory %s: %s", memory_id, e)
        finally:
            await self._cache.invalidate(memory_id)
        return deleted

    async def prune(
        self,
        older_than_days: int = 90,
        dry_run: bool = False,
    ) -> int:
        """古い記憶を削除する。

        SQLite バックエンド以外(Postgres, Redis, In-Memory等)では
        ライフサイクル状態ストアが永続化されないため、クリーンアップをスキップする。

        Args:
            older_than_days: この日数より古い記憶を削除対象とする。
            dry_run: True の場合は削除せず対象件数のみを返す。

        Returns:
            削除した(または削除対象の)件数。
        """
        if self._settings is None:
            raise RuntimeError("Orchestrator settings must be initialized before running prune.")

        if self._settings.storage_backend != "sqlite":
            logger.warning(
                "Lifecycle cleanup is only supported for 'sqlite' backend in this version. "
                "Skipping prune for backend: %s",
                self._settings.storage_backend,
            )
            return 0

        # lifecycle_manager.run_cleanup() は削除またはアーカイブされた件数 (int) を返す。
        count: int = await self._lifecycle_manager.run_cleanup(
            older_than_days=older_than_days, dry_run=dry_run
        )
        return count

    async def stats(self, project: str | None = None) -> dict[str, Any]:
        """ストレージの統計情報を返す。

        Args:
            project: プロジェクトフィルタ(None の場合は全体)。

        Returns:
            統計情報の dict。
        """
        normalized_project = normalize_project_name(project)
        active_count = await self._storage.count_by_filter(
            MemoryFilters(project=normalized_project, archived=None)
        )
        archived_count = await self._storage.count_by_filter(
            MemoryFilters(project=normalized_project, archived=True)
        )
        return {
            "active_count": active_count,
            "archived_count": archived_count,
            "total_count": active_count + archived_count,
            "project": normalized_project,
        }

    async def list_projects(self) -> list[str]:
        """プロジェクト一覧を返す。"""
        return await self._storage.list_projects()

    async def health_check(self, timeout: float = 2.0) -> bool:
        """ストレージが応答するかを確認する (リモート readiness 用)。

        キャッシュを使わない ``ping()`` を持つアダプター (SQLite) では毎回 DB へ
        問い合わせる。空の DB は正常として扱う。
        """
        # インスタンス属性ではなく型で判定する (モックの自動属性を誤検出しないため)。
        ping = getattr(type(self._storage), "ping", None)
        try:
            async with asyncio.timeout(timeout):
                if callable(ping):
                    await ping(self._storage)
                else:
                    await self._storage.get_vector_dimension()
        except Exception:
            return False
        return True

    async def probe_embedding_dimension(self) -> int:
        """固定文字列を埋め込み、実際の出力次元を返す (DB ロック外で実行)。"""
        vector = await self._embedding_provider.embed("chronos remote readiness probe")
        return len(vector)

    @property
    def url_fetch_concurrency(self) -> int:
        """URL フェッチの同時実行数を返す。"""
        if self._settings is None:
            return 1
        return self._settings.url_fetch_concurrency

    async def start_lifecycle(self) -> None:
        """ライフサイクルマネージャーを開始する。"""
        await self._lifecycle_manager.start()
        if self._outbox_worker is not None:
            self._outbox_worker_task = asyncio.create_task(
                self._outbox_worker.run(), name="outbox-worker"
            )

    async def dispose(self) -> None:
        """全アダプターのリソースを解放する。"""
        # 0. OutboxWorker の停止
        if self._outbox_worker is not None and self._outbox_worker_task is not None:
            await self._outbox_worker.stop()
            try:
                await asyncio.wait_for(self._outbox_worker_task, timeout=10.0)
            except asyncio.TimeoutError:
                logger.warning("Outbox worker stop timed out, cancelling.")
                self._outbox_worker_task.cancel()
                try:
                    await self._outbox_worker_task
                except (asyncio.CancelledError, Exception):  # noqa: S110
                    pass
            except (asyncio.CancelledError, Exception) as exc:
                logger.warning(
                    "Outbox worker stopped with exception or cancellation: %s",
                    exc,
                    exc_info=True,
                )
                self._outbox_worker_task.cancel()
                try:
                    await self._outbox_worker_task
                except (asyncio.CancelledError, Exception):  # noqa: S110
                    pass

        # 1. ライフサイクルマネージャーのシャットダウン
        try:
            await self._lifecycle_manager.graceful_shutdown()
        except Exception as exc:
            logger.warning("Graceful shutdown incomplete: %s", exc, exc_info=True)

        # 2. バックグラウンドタスクのキャンセル
        if self._task_registry is not None:
            if self._settings:
                timeout = self._settings.batch_cancel_timeout
            else:
                timeout = Settings.model_fields["batch_cancel_timeout"].default

            try:
                await self._task_registry.cancel_all(timeout=timeout)
            except Exception as exc:
                logger.warning("Task cancellation failed: %s", exc, exc_info=True)

        # 3. 各アダプターの解放 (個別に try-finally)
        try:
            await self._storage.dispose()
        except Exception as exc:
            logger.error("Failed to dispose storage: %s", exc, exc_info=True)

        try:
            if self._graph is not None:
                await self._graph.dispose()
        except Exception as exc:
            logger.error("Failed to dispose graph: %s", exc, exc_info=True)

        try:
            await self._cache.dispose()
        except Exception as exc:
            logger.error("Failed to dispose cache: %s", exc, exc_info=True)

        # 4. Ingestion pipeline (which disposes url_adapter and embedding_provider)
        try:
            dispose = getattr(self._ingestion_pipeline, "dispose", None)
            if callable(dispose):
                result = dispose()
                if inspect.isawaitable(result):
                    await result
        except Exception as exc:
            logger.error("Failed to dispose ingestion pipeline: %s", exc, exc_info=True)


# ---------------------------------------------------------------------------
# ファクトリ関数
# ---------------------------------------------------------------------------


def _lifecycle_lock_path(settings: Settings) -> str:
    """Return where the lifecycle cleanup lock lives (never the working directory).

    A SQLite database gets its own lock next to it. Other backends and in-memory
    databases have no file, so they share one lock in the data directory.
    """
    db_path = settings.sqlite_db_path
    if db_path == ":memory:":
        db_path = str(Settings.model_fields["sqlite_db_path"].default)
    elif settings.storage_backend == "sqlite":
        return f"{Path(db_path).expanduser()}.lifecycle.lock"
    return str(Path(db_path).expanduser().parent / "lifecycle.lock")


async def create_orchestrator(
    settings: "Settings",
    action_logger: "ActionLogger | None" = None,
    reward_signal: "RewardSignal | None" = None,
    policy_hook: "PolicyHook | None" = None,
) -> Orchestrator:
    """Settings から Orchestrator を組み立てて返す。

    ベクトル次元フェイルファストチェックも実行する。

    Args:
        settings: アプリケーション設定。
        action_logger: RL 拡張: アクションロガー。
        reward_signal: RL 拡張: 報酬シグナル。
        policy_hook: RL 拡張: 検索戦略フック。

    Returns:
        初期化済み Orchestrator。

    Raises:
        ConfigurationError: ベクトル次元が不一致の場合。
    """
    from context_store.embedding import create_embedding_provider
    from context_store.ingestion.pipeline import IngestionPipeline
    from context_store.ingestion.task_registry import TaskRegistry
    from context_store.lifecycle.archiver import Archiver
    from context_store.lifecycle.consolidator import Consolidator
    from context_store.lifecycle.decay_scorer import DecayScorer
    from context_store.lifecycle.manager import (
        InMemoryLifecycleStateStore,
        LifecycleManager,
        SQLiteLifecycleStateStore,
    )
    from context_store.lifecycle.purger import Purger
    from context_store.retrieval.pipeline import RetrievalPipeline
    from context_store.storage.factory import create_storage_with_outbox

    # アダプター生成
    storage, graph, cache, outbox_worker = await create_storage_with_outbox(settings)

    try:
        # 埋め込みプロバイダー生成
        embedding_provider = create_embedding_provider(settings)

        # IngestionPipeline 組み立て
        ingestion_pipeline = IngestionPipeline(
            storage=storage,
            graph=graph,
            embedding_provider=embedding_provider,
            settings=settings,
            graph_sync_mode=settings.graph_sync_mode,
        )

        retrieval_pipeline = await RetrievalPipeline.create_from_parts(
            storage=storage,
            graph=graph,
            embedding_provider=embedding_provider,
            settings=settings,
        )

        # LifecycleManager 組み立て
        if settings.storage_backend == "sqlite":
            import os

            db_path = os.path.expanduser(settings.sqlite_db_path)
            state_store: InMemoryLifecycleStateStore | SQLiteLifecycleStateStore
            if db_path == ":memory:":
                state_store = InMemoryLifecycleStateStore()
            else:
                state_store = SQLiteLifecycleStateStore(
                    db_path=db_path,
                    stale_lock_timeout_seconds=settings.stale_lock_timeout_seconds,
                )
        else:
            state_store = InMemoryLifecycleStateStore()

        decay_scorer = DecayScorer(settings=settings)
        archiver = Archiver(storage=storage, scorer=decay_scorer)
        consolidator = Consolidator(
            storage=storage,
            graph=graph,
            embedding_provider=embedding_provider,
            dedup_threshold=settings.dedup_threshold,
            consolidation_threshold=settings.consolidation_threshold,
        )
        purger = Purger(
            storage=storage,
            graph=graph,
            retention_days=settings.purge_retention_days,
        )
        task_registry = TaskRegistry()
        lifecycle_manager = LifecycleManager(
            state_store=state_store,
            archiver=archiver,
            purger=purger,
            consolidator=consolidator,
            decay_scorer=decay_scorer,
            storage=storage,
            task_registry=task_registry,
            settings=settings,
            lock_path=_lifecycle_lock_path(settings),
        )

        # BatchProcessor 組み立て(task_registry は LifecycleManager と共有)
        from context_store.ingestion.batch_processor import BatchProcessor

        batch_processor = BatchProcessor(
            ingestion_pipeline=ingestion_pipeline,
            lifecycle_manager=lifecycle_manager,
            settings=settings,
        )
        # Orchestrator 生成・初期化
        orchestrator = Orchestrator(
            storage=storage,
            graph=graph,
            cache=cache,
            embedding_provider=embedding_provider,
            ingestion_pipeline=ingestion_pipeline,
            retrieval_pipeline=retrieval_pipeline,
            lifecycle_manager=lifecycle_manager,
            task_registry=task_registry,
            batch_processor=batch_processor,
            outbox_worker=outbox_worker,
            action_logger=action_logger,
            reward_signal=reward_signal,
            policy_hook=policy_hook,
            settings=settings,
        )

        # モデルの事前ロード(もし start メソッドがあれば非同期で事前ロードする)
        start_method = getattr(embedding_provider, "start", None)
        if callable(start_method):
            result = cast(Callable[[], Any], start_method)()
            if inspect.isawaitable(result):
                await result

        # フェイルファストチェック
        await orchestrator._check_vector_dimension()

        return orchestrator

    except Exception as orig_exc:
        # 初期化失敗時は全アダプターのリソースをベストエフォートで解放して再送
        try:
            await storage.dispose()
        except Exception as exc:
            logger.error("Failed to dispose storage during cleanup: %s", exc, exc_info=True)

        if graph is not None:
            try:
                await graph.dispose()
            except Exception as exc:
                logger.error("Failed to dispose graph during cleanup: %s", exc, exc_info=True)

        try:
            await cache.dispose()
        except Exception as exc:
            logger.error("Failed to dispose cache during cleanup: %s", exc, exc_info=True)

        provider = locals().get("embedding_provider")
        if provider is not None:
            try:
                close = getattr(provider, "close", None)
                if callable(close):
                    result = close()
                    if inspect.isawaitable(result):
                        await result
            except Exception as exc:
                logger.error(
                    "Failed to close embedding provider during cleanup: %s",
                    exc,
                    exc_info=True,
                )

        raise orig_exc


__all__ = ["ConfigurationError", "Orchestrator", "create_orchestrator"]
