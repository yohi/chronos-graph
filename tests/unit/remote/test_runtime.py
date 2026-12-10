"""RemoteRuntime とプロセス lifespan のテスト (実 SQLite + モック埋め込み)。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from context_store.config import Settings
from context_store.remote.app import build_remote_app
from context_store.remote.credentials import CredentialRegistry
from context_store.remote.limits import shutdown_budget
from context_store.remote.runtime import RemoteRuntime, RuntimeState
from context_store.server import ChronosServer
from tests.unit.remote.conftest import TOKENS, run_asgi, sdk_client

pytestmark = pytest.mark.usefixtures("mock_embeddings")


def counted_server(settings: Settings) -> tuple[ChronosServer, dict[str, int]]:
    server = ChronosServer(settings=settings)
    counts = {"startup": 0, "shutdown": 0}
    orig_startup, orig_shutdown = server.startup, server.shutdown

    async def startup() -> None:
        counts["startup"] += 1
        await orig_startup()

    async def shutdown() -> None:
        counts["shutdown"] += 1
        await orig_shutdown()

    server.startup = startup  # type: ignore[method-assign]
    server.shutdown = shutdown  # type: ignore[method-assign]
    return server, counts


def make_app(settings: Settings, server: ChronosServer) -> tuple[Any, RemoteRuntime]:
    runtime = RemoteRuntime(server, settings)
    registry = CredentialRegistry(Path(settings.remote_credentials_file))
    return build_remote_app(settings, runtime, registry), runtime


@pytest.mark.asyncio
async def test_startup_once_and_dispose_once_per_process(remote_settings: Settings) -> None:
    server, counts = counted_server(remote_settings)
    app, runtime = make_app(remote_settings, server)
    async with run_asgi(app) as base:
        async with (
            sdk_client(f"{base}/mcp", TOKENS["cred-a"]) as a,
            sdk_client(f"{base}/mcp", TOKENS["cred-b"]) as b,
        ):
            for i in range(3):
                assert not (await a.call_tool("memory_save", {"content": f"m{i}"})).isError
                assert not (await b.call_tool("memory_search", {"query": f"m{i}"})).isError
        assert counts == {"startup": 1, "shutdown": 0}
        assert runtime.state is RuntimeState.READY
    assert counts == {"startup": 1, "shutdown": 1}
    assert runtime.state is RuntimeState.STOPPED


@pytest.mark.asyncio
async def test_runtime_survives_initialize_and_many_requests(remote_settings: Settings) -> None:
    server, _ = counted_server(remote_settings)
    app, runtime = make_app(remote_settings, server)
    async with run_asgi(app) as base:
        async with sdk_client(f"{base}/mcp", TOKENS["cred-a"]) as a:
            for i in range(10):
                assert not (await a.call_tool("memory_search", {"query": f"q{i}"})).isError
        assert runtime.state is RuntimeState.READY
        assert await runtime.health() is True


@pytest.mark.asyncio
async def test_concurrent_request_end_does_not_affect_other(remote_settings: Settings) -> None:
    server, _ = counted_server(remote_settings)
    app, _ = make_app(remote_settings, server)
    async with run_asgi(app) as base:
        async with sdk_client(f"{base}/mcp", TOKENS["cred-a"]) as a:
            await a.call_tool("memory_save", {"content": "shared fact"})

            async def short_session() -> None:
                async with sdk_client(f"{base}/mcp", TOKENS["cred-b"]) as b:
                    await b.call_tool("memory_search", {"query": "shared"})

            results = await asyncio.gather(
                short_session(), a.call_tool("memory_search", {"query": "shared fact"})
            )
            assert not results[1].isError


@pytest.mark.asyncio
async def test_startup_failure_cleans_up(remote_settings: Settings) -> None:
    server, counts = counted_server(remote_settings)
    orig = ChronosServer.startup

    async def failing(self: ChronosServer) -> None:
        await orig(self)
        raise RuntimeError("boom after orchestrator creation")

    server_startup = failing.__get__(server)
    server.startup = server_startup  # type: ignore[method-assign]
    app, runtime = make_app(remote_settings, server)
    with pytest.raises(RuntimeError):
        async with run_asgi(app):
            pass
    assert counts["shutdown"] == 1
    assert server.orchestrator is not None
    assert runtime.state is RuntimeState.FAILED


@pytest.mark.asyncio
async def test_probe_dimension_mismatch_fails_start(remote_settings: Settings) -> None:
    settings = remote_settings.model_copy(update={"embedding_dimension": 768})
    server, counts = counted_server(settings)
    app, runtime = make_app(settings, server)
    with pytest.raises(RuntimeError):
        async with run_asgi(app):
            pass
    assert counts["shutdown"] == 1
    assert runtime.state is RuntimeState.FAILED


@pytest.mark.asyncio
async def test_shutdown_drains_then_disposes(remote_settings: Settings) -> None:
    server, counts = counted_server(remote_settings)
    gate = asyncio.Event()
    orig_search = server.memory_search

    async def blocked(**kwargs: Any) -> str:
        await gate.wait()
        return await orig_search(**kwargs)

    server.memory_search = blocked  # type: ignore[method-assign]
    app, runtime = make_app(remote_settings, server)
    async with run_asgi(app) as base:
        async with sdk_client(f"{base}/mcp", TOKENS["cred-a"]) as a:
            pending = asyncio.create_task(a.call_tool("memory_search", {"query": "q"}))
            await asyncio.sleep(0.2)
            asyncio.get_running_loop().call_later(0.3, gate.set)
            result = await pending
    assert not result.isError
    assert counts["shutdown"] == 1
    assert runtime.state is RuntimeState.STOPPED


@pytest.mark.asyncio
async def test_shutdown_cancels_orphaned_work_after_drain_budget(
    remote_settings: Settings,
) -> None:
    settings = remote_settings.model_copy(
        update={"remote_request_timeout_seconds": 0.2, "remote_shutdown_grace_seconds": 8.2}
    )
    assert shutdown_budget(settings).drain == pytest.approx(1.0)
    server, counts = counted_server(settings)
    cancelled = asyncio.Event()

    async def never(**_: Any) -> str:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return "{}"

    server.memory_save = never  # type: ignore[method-assign]
    app, runtime = make_app(settings, server)
    async with run_asgi(app) as base:
        async with sdk_client(f"{base}/mcp", TOKENS["cred-a"]) as a:
            result = await a.call_tool("memory_save", {"content": "c"})
            assert result.content[0].text == "timeout"  # type: ignore[union-attr]
    assert cancelled.is_set()
    assert counts["shutdown"] == 1
    assert runtime.state is RuntimeState.STOPPED


@pytest.mark.asyncio
async def test_orphaned_work_finishing_within_drain_budget_completes_before_dispose(
    remote_settings: Settings,
) -> None:
    """タイムアウトして処理だけが残った状態で drain に入り、予算内に終われば完了させる。"""
    settings = remote_settings.model_copy(
        update={"remote_request_timeout_seconds": 0.2, "remote_shutdown_grace_seconds": 8.2}
    )
    assert shutdown_budget(settings).drain == pytest.approx(1.0)
    server, counts = counted_server(settings)
    gate = asyncio.Event()
    order: list[str] = []
    cancelled = asyncio.Event()

    async def slow_save(**_: Any) -> str:
        try:
            await gate.wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise
        order.append("work_done")
        return "{}"

    server.memory_save = slow_save  # type: ignore[method-assign]
    orig_shutdown = server.shutdown

    async def recording_shutdown() -> None:
        order.append("dispose")
        await orig_shutdown()

    server.shutdown = recording_shutdown  # type: ignore[method-assign]
    app, runtime = make_app(settings, server)
    orig_mark = runtime.mark_draining

    def mark_draining() -> None:
        orig_mark()
        # drain に入った後、drain 予算 (1.0s) 内に処理を完了させる。
        asyncio.get_running_loop().call_later(0.3, gate.set)

    runtime.mark_draining = mark_draining  # type: ignore[method-assign]
    async with run_asgi(app) as base:
        async with sdk_client(f"{base}/mcp", TOKENS["cred-a"]) as a:
            result = await a.call_tool("memory_save", {"content": "c"})
            assert result.content[0].text == "timeout"  # type: ignore[union-attr]
        assert not gate.is_set()  # 処理はまだ残っている
    assert not cancelled.is_set()
    assert order == ["work_done", "dispose"]
    assert counts["shutdown"] == 1
    assert runtime.state is RuntimeState.STOPPED


def test_shutdown_budget_defaults() -> None:
    settings = Settings(_env_file=None, openai_api_key="sk-test")  # type: ignore[call-arg]
    budget = shutdown_budget(settings)
    assert budget.uvicorn_graceful == 32
    assert budget.drain == 13
    assert budget.dispose_margin == 5
    assert budget.total == settings.remote_shutdown_grace_seconds == 50
