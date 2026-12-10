"""Stage A: MCP SDK 1.29.0 の互換性ゲート。

設計が依存する SDK の挙動を使い捨てサーバで検証する。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest
from mcp import types
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings
from mcp.server.fastmcp import FastMCP
from starlette.applications import Starlette

from tests.unit.remote.conftest import run_asgi, sdk_client

TOKEN = "good"
INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "t", "version": "0"},
    },
}
HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
AUTH_HEADERS = {**HEADERS, "Authorization": f"Bearer {TOKEN}"}


class StaticVerifier:
    async def verify_token(self, token: str) -> AccessToken | None:
        if token != TOKEN:
            return None
        return AccessToken(token=token, client_id="c1", scopes=["t"], claims={"project": "p"})


def make_mcp(**kwargs: Any) -> FastMCP:
    mcp = FastMCP(
        "t",
        stateless_http=True,
        json_response=True,
        token_verifier=StaticVerifier(),
        auth=AuthSettings(issuer_url="http://127.0.0.1", resource_server_url=None),  # type: ignore[arg-type]
        **kwargs,
    )

    @mcp.tool(structured_output=False)
    async def echo(text: str) -> str:
        return text

    return mcp


def compose(mcp: FastMCP, counters: dict[str, int]) -> Starlette:
    app = mcp.streamable_http_app()

    @asynccontextmanager
    async def process_lifespan(_: Starlette) -> AsyncIterator[None]:
        counters["start"] += 1
        async with mcp.session_manager.run():
            yield
        counters["stop"] += 1

    app.router.lifespan_context = process_lifespan
    return app


@pytest.mark.asyncio
async def test_fastmcp_lifespan_runs_per_request() -> None:
    calls = {"n": 0}

    @asynccontextmanager
    async def lifespan(_: FastMCP) -> AsyncIterator[None]:
        calls["n"] += 1
        yield

    mcp = make_mcp(lifespan=lifespan)
    async with run_asgi(mcp.streamable_http_app()) as base:
        async with sdk_client(f"{base}/mcp", TOKEN) as s:
            await s.call_tool("echo", {"text": "a"})
            await s.call_tool("echo", {"text": "b"})
    assert calls["n"] >= 2


@pytest.mark.asyncio
async def test_composed_process_lifespan_runs_once() -> None:
    counters = {"start": 0, "stop": 0}
    mcp = make_mcp()
    async with run_asgi(compose(mcp, counters)) as base:
        async with sdk_client(f"{base}/mcp", TOKEN) as a, sdk_client(f"{base}/mcp", TOKEN) as b:
            results = [await a.call_tool("echo", {"text": str(i)}) for i in range(3)]
            results += [await b.call_tool("echo", {"text": str(i)}) for i in range(2)]
        assert counters == {"start": 1, "stop": 0}
    assert counters == {"start": 1, "stop": 1}
    assert all(not r.isError for r in results)


@pytest.mark.asyncio
async def test_session_manager_double_start_raises() -> None:
    mcp = make_mcp()
    mcp.streamable_http_app()
    async with mcp.session_manager.run():
        with pytest.raises(RuntimeError):
            async with mcp.session_manager.run():
                pass


@pytest.mark.asyncio
async def test_replaced_call_tool_handler_receives_raw_arguments() -> None:
    mcp = make_mcp()
    invoked = {"tool": False}

    @mcp.tool(structured_output=False)
    async def memory_search(query: str) -> str:
        invoked["tool"] = True
        return query

    seen: dict[str, Any] = {}

    async def handler(req: types.CallToolRequest) -> types.ServerResult:
        seen.update(req.params.arguments or {})
        return types.ServerResult(
            types.CallToolResult(content=[types.TextContent(type="text", text="ok")], isError=False)
        )

    mcp._mcp_server.request_handlers[types.CallToolRequest] = handler
    async with run_asgi(compose(mcp, {"start": 0, "stop": 0})) as base:
        async with sdk_client(f"{base}/mcp", TOKEN) as s:
            await s.call_tool("memory_search", {"query": "x", "memory_type": "semantic"})
    assert seen == {"query": "x", "memory_type": "semantic"}
    assert invoked["tool"] is False


@pytest.mark.asyncio
async def test_replaced_handler_sees_access_token() -> None:
    mcp = make_mcp()
    observed: dict[str, str | None] = {}

    async def handler(req: types.CallToolRequest) -> types.ServerResult:
        token = get_access_token()
        observed["primary"] = token.client_id if token else None
        request = mcp._mcp_server.request_context.request
        user = getattr(request, "user", None)
        fallback = getattr(user, "access_token", None)
        observed["fallback"] = fallback.client_id if fallback else None
        return types.ServerResult(
            types.CallToolResult(content=[types.TextContent(type="text", text="ok")], isError=False)
        )

    mcp._mcp_server.request_handlers[types.CallToolRequest] = handler
    async with run_asgi(compose(mcp, {"start": 0, "stop": 0})) as base:
        async with sdk_client(f"{base}/mcp", TOKEN) as s:
            await s.call_tool("echo", {"text": "a"})
    assert observed["primary"] == "c1"
    assert observed["fallback"] == "c1"


@pytest.mark.asyncio
async def test_missing_token_is_401() -> None:
    mcp = make_mcp()
    async with run_asgi(compose(mcp, {"start": 0, "stop": 0})) as base:
        async with httpx.AsyncClient() as client:
            resp = await client.post(f"{base}/mcp", json=INITIALIZE, headers=HEADERS)
    assert resp.status_code == 401
    assert resp.headers["www-authenticate"].startswith("Bearer")


@pytest.mark.asyncio
async def test_two_independent_clients_no_session_id() -> None:
    mcp = make_mcp()
    async with run_asgi(compose(mcp, {"start": 0, "stop": 0})) as base:
        async with httpx.AsyncClient() as client:
            resp = await client.post(f"{base}/mcp", json=INITIALIZE, headers=AUTH_HEADERS)
        assert resp.status_code == 200
        assert "mcp-session-id" not in resp.headers
        async with sdk_client(f"{base}/mcp", TOKEN) as a, sdk_client(f"{base}/mcp", TOKEN) as b:
            ra = await a.call_tool("echo", {"text": "a"})
            rb = await b.call_tool("echo", {"text": "b"})
        # GHSA-84m7-p3x7-pcfv 緩和: ステートレスではサーバがセッションを保持しない
        assert mcp.session_manager._server_instances == {}
    assert not ra.isError and not rb.isError


@pytest.mark.asyncio
async def test_sdk_body_limit_returns_413() -> None:
    """GHSA-fmmv-w9g8-j3gc 緩和: Streamable HTTP の本文上限が解析前に適用される。"""
    mcp = make_mcp(max_request_body_size=1024)
    async with run_asgi(compose(mcp, {"start": 0, "stop": 0})) as base:
        async with httpx.AsyncClient() as client:
            body = {**INITIALIZE, "params": {**INITIALIZE["params"], "pad": "x" * 4096}}  # type: ignore[dict-item]
            resp = await client.post(f"{base}/mcp", json=body, headers=AUTH_HEADERS)
    assert resp.status_code == 413
