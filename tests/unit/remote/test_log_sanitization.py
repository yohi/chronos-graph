"""リモートのログ境界・監査ログ・応答境界のテスト (spec §6.5, Owner 補足 S5)。

S5: 認可された memory_search の結果に記憶本文が含まれるのは正当な応答である。
本テストが禁止するのは、ログ・エラー応答・未認可応答への本文/トークンの漏洩。
"""

from __future__ import annotations

import io
import json
import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from context_store.config import Settings
from context_store.remote import logging as remote_logging
from context_store.remote.app import build_remote_app
from context_store.remote.credentials import CredentialRegistry
from context_store.remote.runtime import RemoteRuntime
from context_store.server import ChronosServer
from tests.unit.remote.conftest import TOKENS, run_asgi

pytestmark = pytest.mark.usefixtures("mock_embeddings")
SENTINEL = "SENTINEL-7f3a"
HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


def _logger_state() -> dict[str, tuple[list[logging.Handler], bool, int]]:
    loggers = [logging.getLogger()] + [
        lg for lg in logging.Logger.manager.loggerDict.values() if isinstance(lg, logging.Logger)
    ]
    return {lg.name: (list(lg.handlers), lg.propagate, lg.level) for lg in loggers}


def _restore(state: dict[str, tuple[list[logging.Handler], bool, int]]) -> None:
    for name, (handlers, propagate, level) in state.items():
        lg = logging.getLogger() if name == "root" else logging.getLogger(name)
        lg.handlers[:] = handlers
        lg.propagate = propagate
        lg.setLevel(level)


@pytest.fixture
def remote_logs() -> Iterator[io.StringIO]:
    """install_remote_logging の出力を捕捉し、終了時にロギング状態を復元する。"""
    state = _logger_state()
    stream = io.StringIO()
    remote_logging.install_remote_logging("INFO", stream=stream)
    try:
        yield stream
    finally:
        remote_logging.uninstall_for_tests()
        logging.captureWarnings(False)
        _restore(state)


def build(settings: Settings) -> tuple[Any, ChronosServer]:
    server = ChronosServer(settings=settings)
    runtime = RemoteRuntime(server, settings)
    registry = CredentialRegistry(Path(settings.remote_credentials_file))
    return build_remote_app(settings, runtime, registry), server


def tool_call(name: str, arguments: Any) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }


def auth(token: str = TOKENS["cred-a"]) -> dict[str, str]:
    return {**HEADERS, "Authorization": f"Bearer {token}"}


async def _success(client: httpx.AsyncClient, url: str, _: ChronosServer) -> list[str]:
    save = await client.post(
        url,
        json=tool_call("memory_save", {"content": f"fact {SENTINEL}", "tags": [SENTINEL]}),
        headers=auth(),
    )
    search = await client.post(
        url, json=tool_call("memory_search", {"query": f"fact {SENTINEL}"}), headers=auth()
    )
    # S5: 認可済みの呼び出し元への成功応答 (検索結果・spec §6.4 の既存保存 JSON) に
    # 本人の記憶本文が含まれるのは正当であり漏洩ではない。トークンは含まれない。
    assert SENTINEL in search.text
    assert TOKENS["cred-a"] not in save.text + search.text
    return []


async def _save_fails(client: httpx.AsyncClient, url: str, server: ChronosServer) -> list[str]:
    assert server.orchestrator is not None
    server.orchestrator._storage.save_memory = AsyncMock(  # type: ignore[method-assign]
        side_effect=RuntimeError(f"db failure {SENTINEL}")
    )
    resp = await client.post(
        url, json=tool_call("memory_save", {"content": f"fact {SENTINEL}"}), headers=auth()
    )
    assert "internal_error" in resp.text
    return [resp.text]


async def _search_fails(client: httpx.AsyncClient, url: str, server: ChronosServer) -> list[str]:
    assert server.orchestrator is not None
    server.orchestrator._storage.vector_search = AsyncMock(  # type: ignore[method-assign]
        side_effect=RuntimeError(f"db failure {SENTINEL}")
    )
    resp = await client.post(
        url, json=tool_call("memory_search", {"query": SENTINEL}), headers=auth()
    )
    assert "internal_error" in resp.text
    return [resp.text]


async def _invalid_arguments(client: httpx.AsyncClient, url: str, _: ChronosServer) -> list[str]:
    resp = await client.post(
        url, json=tool_call("memory_search", {"query": "q", "top_k": SENTINEL}), headers=auth()
    )
    assert "invalid_arguments" in resp.text
    return [resp.text]


async def _malformed_body(client: httpx.AsyncClient, url: str, _: ChronosServer) -> list[str]:
    resp = await client.post(url, content=f"not json {SENTINEL}", headers=auth())
    assert resp.status_code == 400
    return [resp.text]


async def _sdk_validation(client: httpx.AsyncClient, url: str, _: ChronosServer) -> list[str]:
    resp = await client.post(url, json=tool_call("memory_save", SENTINEL), headers=auth())
    return [resp.text]


async def _unauthorized(client: httpx.AsyncClient, url: str, _: ChronosServer) -> list[str]:
    resp = await client.post(
        url,
        json=tool_call("memory_save", {"content": SENTINEL}),
        headers=auth(f"cgr_{SENTINEL}"),
    )
    assert resp.status_code == 401
    return [resp.text]


async def _project_denied(client: httpx.AsyncClient, url: str, _: ChronosServer) -> list[str]:
    resp = await client.post(
        url,
        json=tool_call("memory_save", {"content": SENTINEL, "project": "pilot-denied"}),
        headers=auth(),
    )
    assert "project_not_authorized" in resp.text
    return [resp.text]


SCENARIOS = {
    "success": _success,
    "save-fails": _save_fails,
    "search-fails": _search_fails,
    "invalid-arguments": _invalid_arguments,
    "malformed-body": _malformed_body,
    "sdk-validation": _sdk_validation,
    "unauthorized": _unauthorized,
    "project-denied": _project_denied,
}


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", list(SCENARIOS))
async def test_sentinel_never_leaks(
    remote_settings: Settings, remote_logs: io.StringIO, scenario: str
) -> None:
    app, server = build(remote_settings.model_copy(update={"log_level": "INFO"}))
    async with run_asgi(app) as base, httpx.AsyncClient() as client:
        bodies = await SCENARIOS[scenario](client, f"{base}/mcp", server)
    logs = remote_logs.getvalue()
    for text in [*bodies, logs]:
        assert SENTINEL not in text
        assert TOKENS["cred-a"] not in text


def _emit(name: str, level: int, msg: str, *args: object, exc: bool = False) -> None:
    logger = logging.getLogger(name)
    if exc:
        try:
            raise RuntimeError(f"boom {SENTINEL}")
        except RuntimeError:
            logger.log(level, msg, *args, exc_info=True)
    else:
        logger.log(level, msg, *args)


def test_non_remote_records_are_reduced(remote_logs: io.StringIO) -> None:
    _emit(
        "context_store.ingestion.pipeline",
        logging.WARNING,
        "memory %s failed",
        "mem-1234",
        exc=True,
    )
    _emit("mcp.server", logging.INFO, "request %s", SENTINEL)
    lines = remote_logs.getvalue().splitlines()
    assert lines == ["context_store.ingestion.pipeline WARNING RuntimeError"]


def test_library_handlers_routed_through_boundary(remote_logs: io.StringIO) -> None:
    library = logging.getLogger("thirdparty.with.own.handler")
    own = io.StringIO()
    library.addHandler(logging.StreamHandler(own))
    library.propagate = False
    remote_logging.enforce_log_boundary()
    library.warning("tokenizer saw %s", SENTINEL)
    assert own.getvalue() == ""
    assert remote_logs.getvalue().splitlines() == ["thirdparty.with.own.handler WARNING -"]


def _audit_records(logs: str) -> list[dict[str, Any]]:
    prefix = "context_store.remote.audit INFO "
    return [
        json.loads(line[len(prefix) :]) for line in logs.splitlines() if line.startswith(prefix)
    ]


@pytest.mark.asyncio
async def test_audit_fields_kept(remote_settings: Settings, remote_logs: io.StringIO) -> None:
    app, _ = build(remote_settings.model_copy(update={"log_level": "INFO"}))
    async with run_asgi(app) as base, httpx.AsyncClient() as client:
        await client.post(
            f"{base}/mcp", json=tool_call("memory_save", {"content": "audit probe"}), headers=auth()
        )
        await client.post(
            f"{base}/mcp",
            json=tool_call("memory_search", {"query": "q", "project": "pilot-denied"}),
            headers=auth(),
        )
    allowed, denied = _audit_records(remote_logs.getvalue())
    assert set(allowed) == {"ts", *remote_logging.AUDIT_FIELDS}
    assert allowed["decision"] == "allowed"
    assert allowed["credential_id"] == "cred-a"
    assert allowed["principal"] == "principal-cred-a"
    assert allowed["tool"] == "memory_save"
    assert allowed["saved_count"] == 1
    assert allowed["result_count"] is None
    assert isinstance(allowed["duration_ms"], int)
    assert denied["decision"] == "project_not_authorized"
    assert denied["tool"] == "memory_search"
    assert denied["saved_count"] is None and denied["result_count"] is None


def test_audit_rejects_unknown_field() -> None:
    with pytest.raises(ValueError, match="content"):
        remote_logging.audit(content="x")


def test_stdio_logging_unchanged() -> None:
    before = _logger_state()
    import context_store.server  # noqa: F401
    from context_store.logger import get_logger

    get_logger("context_store.stdio_probe")
    after = _logger_state()
    root_before, root_after = before["root"], after["root"]
    assert root_after[0] == root_before[0]
    assert all(
        not isinstance(f, remote_logging.RemoteLogFilter) for f in logging.getLogger().filters
    )
    for handler in logging.getLogger().handlers:
        assert all(not isinstance(f, remote_logging.RemoteLogFilter) for f in handler.filters)


@pytest.mark.asyncio
async def test_boundary_reapplied_after_runtime_start(
    remote_settings: Settings, remote_logs: io.StringIO
) -> None:
    """モデル読込中に作られた独自ハンドラ付きロガーも起動完了時に境界へ戻す。"""
    own = io.StringIO()
    app, server = build(remote_settings)
    original_startup = server.startup

    async def startup_creating_library_logger() -> None:
        await original_startup()
        lib = logging.getLogger("thirdparty.loaded.during.startup")
        lib.addHandler(logging.StreamHandler(own))
        lib.propagate = False

    server.startup = startup_creating_library_logger  # type: ignore[method-assign]
    async with run_asgi(app):
        logging.getLogger("thirdparty.loaded.during.startup").warning("x %s", SENTINEL)
    assert own.getvalue() == ""
    assert "thirdparty.loaded.during.startup WARNING -" in remote_logs.getvalue()
