"""ASGI application factory for the remote MCP server."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Literal

from mcp import types
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.settings import AuthSettings
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import AnyHttpUrl, ValidationError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from context_store.config import Settings
from context_store.remote.credentials import (
    CredentialRegistry,
    RegistryStatus,
    RegistryTokenVerifier,
)
from context_store.remote.dispatch import RemoteToolDispatcher
from context_store.remote.limits import WorkLimiter, shutdown_budget
from context_store.remote.logging import enforce_log_boundary
from context_store.remote.runtime import RemoteRuntime

PARSE_ERROR = -32700
INVALID_REQUEST = -32600


def _jsonrpc_error(status: int, code: int, message: str) -> Response:
    body = {"jsonrpc": "2.0", "id": None, "error": {"code": code, "message": message}}
    return JSONResponse(body, status_code=status)


class RequestGuard:
    """Caps and pre-validates MCP POST bodies so SDK error text never echoes input."""

    def __init__(self, app: ASGIApp, path: str, max_body: int) -> None:
        self.app = app
        self.path = path
        self.max_body = max_body

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] != self.path or scope["method"] != "POST":
            await self.app(scope, receive, send)
            return
        chunks: list[bytes] = []
        size = 0
        more = True
        while more:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            chunk = message.get("body", b"")
            size += len(chunk)
            if size > self.max_body:
                await _jsonrpc_error(413, INVALID_REQUEST, "Request too large")(
                    scope, receive, send
                )
                return
            chunks.append(chunk)
            more = message.get("more_body", False)
        body = b"".join(chunks)
        try:
            data = json.loads(body)
        except (ValueError, UnicodeDecodeError):
            await _jsonrpc_error(400, PARSE_ERROR, "Invalid request")(scope, receive, send)
            return
        try:
            types.JSONRPCMessage.model_validate(data)
        except ValidationError:
            await _jsonrpc_error(400, INVALID_REQUEST, "Invalid request")(scope, receive, send)
            return

        replayed = False

        async def replay() -> Message:
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        await self.app(scope, replay, send)


def _register_tool_schemas(mcp: FastMCP) -> None:
    """Register the two remote tools so ``tools/list`` advertises their schemas.

    Calls never reach these functions: ``RemoteToolDispatcher`` replaces the
    low-level ``CallToolRequest`` handler.
    """

    @mcp.tool(structured_output=False)
    async def memory_save(
        content: str,
        source: Literal["conversation", "manual"] = "conversation",
        project: str | None = None,
        tags: list[str] | None = None,
        importance: float | None = None,
    ) -> str:
        """Save text as a memory in the project bound to your credential."""
        raise RuntimeError("dispatched by RemoteToolDispatcher")

    @mcp.tool(structured_output=False)
    async def memory_search(
        query: str,
        project: str | None = None,
        top_k: int = 10,
        max_tokens: int | None = None,
    ) -> str:
        """Search memories in the project bound to your credential."""
        raise RuntimeError("dispatched by RemoteToolDispatcher")


def build_remote_app(
    settings: Settings, runtime: RemoteRuntime, registry: CredentialRegistry
) -> Starlette:
    limiter = WorkLimiter(settings.remote_max_concurrent_requests)
    budget = shutdown_budget(settings)
    mcp = FastMCP(
        "chronos-graph",
        stateless_http=True,
        json_response=True,
        streamable_http_path=settings.remote_path,
        max_request_body_size=settings.remote_max_request_body_bytes,
        token_verifier=RegistryTokenVerifier(registry),
        auth=AuthSettings(
            issuer_url=AnyHttpUrl("http://localhost"),
            resource_server_url=None,
        ),
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=list(settings.remote_allowed_hosts),
            allowed_origins=list(settings.remote_allowed_origins),
        ),
    )
    _register_tool_schemas(mcp)
    dispatcher = RemoteToolDispatcher(runtime.server, limiter, settings, get_access_token)
    mcp._mcp_server.request_handlers[types.CallToolRequest] = dispatcher.handle

    async def healthz(_: Request) -> Response:
        return JSONResponse({"status": "ok"})

    async def readyz(_: Request) -> Response:
        registry_ok = await registry.refresh() is RegistryStatus.VALID
        if registry_ok and await runtime.health():
            return JSONResponse({"status": "ready"})
        return JSONResponse({"status": "not_ready"}, status_code=503)

    app = mcp.streamable_http_app()
    app.router.routes.append(Route("/healthz", healthz, methods=["GET"]))
    app.router.routes.append(Route("/readyz", readyz, methods=["GET"]))

    @asynccontextmanager
    async def process_lifespan(_: Starlette) -> AsyncIterator[None]:
        await runtime.start()
        # Model loading may attach library handlers that bypass the root filter.
        enforce_log_boundary()
        try:
            async with mcp.session_manager.run():
                runtime.mark_ready()
                yield
                runtime.mark_draining()
        finally:
            runtime.mark_draining()
            await limiter.drain(budget.drain)
            await runtime.stop()

    app.router.lifespan_context = process_lifespan
    app.add_middleware(
        RequestGuard, path=settings.remote_path, max_body=settings.remote_max_request_body_bytes
    )
    app.state.limiter = limiter
    app.state.runtime = runtime
    return app
