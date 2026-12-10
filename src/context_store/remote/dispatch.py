"""Strict tool dispatch for the remote MCP server.

The dispatcher replaces FastMCP's low-level ``CallToolRequest`` handler so that
raw arguments are validated before anything can drop them, authorization is
derived from the verified token, and clients only ever receive fixed error
codes.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable
from typing import Annotated, Literal

from mcp import types
from mcp.server.auth.provider import AccessToken
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from context_store.config import Settings
from context_store.ingestion.guard import ContentRejected
from context_store.remote.limits import BusyError, WorkLimiter, WorkTimeoutError
from context_store.remote.logging import audit
from context_store.server import ChronosServer

ERROR_CODES = (
    "unknown_tool",
    "invalid_arguments",
    "forbidden",
    "project_not_authorized",
    "busy",
    "timeout",
    "internal_error",
)

Tag = Annotated[str, StringConstraints(max_length=50, pattern=r"^[a-zA-Z0-9_-]+$")]


class MemorySaveArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    content: str = Field(min_length=1)
    source: Literal["conversation", "manual"] = "conversation"
    project: str | None = None
    tags: list[Tag] | None = None
    importance: float | None = Field(default=None, ge=0.0, le=1.0)


class MemorySearchArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    query: str = Field(min_length=1)
    project: str | None = None
    top_k: int = Field(default=10, ge=1, le=50)
    max_tokens: int | None = Field(default=None, ge=1)


ARG_MODELS: dict[str, type[MemorySaveArgs] | type[MemorySearchArgs]] = {
    "memory_save": MemorySaveArgs,
    "memory_search": MemorySearchArgs,
}


class AuthorizationDenied(Exception):
    def __init__(self, code: Literal["forbidden", "project_not_authorized"]) -> None:
        super().__init__(code)
        self.code = code


def authorize(tool: str, requested_project: str | None, token: AccessToken | None) -> str:
    """Return the effective project for ``tool`` or raise ``AuthorizationDenied``."""
    if token is None or tool not in token.scopes:
        raise AuthorizationDenied("forbidden")
    bound = (token.claims or {}).get("project")
    if not isinstance(bound, str) or not bound:
        raise AuthorizationDenied("forbidden")
    if requested_project is not None and requested_project.strip() != bound:
        raise AuthorizationDenied("project_not_authorized")
    return bound


def _counts(tool: str, payload: str) -> dict[str, int | None]:
    """Extract only the counts from a successful payload for the audit line."""
    try:
        data = json.loads(payload)
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    if tool == "memory_save" and isinstance(data.get("saved"), int):
        return {"saved_count": data["saved"]}
    if tool == "memory_search" and isinstance(data.get("results"), list):
        return {"result_count": len(data["results"])}
    return {}


def _result(text: str, is_error: bool) -> types.ServerResult:
    return types.ServerResult(
        types.CallToolResult(content=[types.TextContent(type="text", text=text)], isError=is_error)
    )


class RemoteToolDispatcher:
    def __init__(
        self,
        server: ChronosServer,
        limiter: WorkLimiter,
        settings: Settings,
        token_getter: Callable[[], AccessToken | None],
    ) -> None:
        self._server = server
        self._limiter = limiter
        self._timeout = settings.remote_request_timeout_seconds
        self._token_getter = token_getter
        # Saves run one at a time. Concurrent saves of different content race in
        # the shared ingestion pipeline: one save's GraphLinker can target another
        # save's committed memory before its graph node exists, failing the
        # memory_edges foreign key and rolling the save back. Searches stay
        # concurrent. The lock is taken inside the limited task, so a timed-out
        # save keeps both its slot and its place until it finishes.
        self._save_lock = asyncio.Lock()

    async def handle(self, req: types.CallToolRequest) -> types.ServerResult:
        started = time.monotonic()
        token = self._token_getter()
        name = req.params.name
        payload, error = await self._dispatch(name, dict(req.params.arguments or {}), token)
        audit(
            credential_id=token.client_id if token is not None else None,
            principal=token.subject if token is not None else None,
            tool=name if name in ARG_MODELS else None,
            decision=error or "allowed",
            duration_ms=int((time.monotonic() - started) * 1000),
            **_counts(name, payload) if error is None else {},
        )
        return _result(error, True) if error is not None else _result(payload, False)

    async def _serialized_save(self, args: MemorySaveArgs, project: str) -> str:
        # The server call is created under the lock, so a save refused as busy
        # (coroutine closed before it starts) never leaves an unawaited call.
        async with self._save_lock:
            return await self._server.memory_save(
                content=args.content,
                source=args.source,
                project=project,
                tags=args.tags,
                importance=args.importance,
            )

    async def _dispatch(
        self, name: str, arguments: dict[str, object], token: AccessToken | None
    ) -> tuple[str, str | None]:
        """Return ``(payload, None)`` on success or ``("", error_code)``."""
        model = ARG_MODELS.get(name)
        if model is None:
            return "", "unknown_tool"
        try:
            args = model.model_validate(arguments)
        except ValidationError:
            return "", "invalid_arguments"
        try:
            project = authorize(name, args.project, token)
        except AuthorizationDenied as denied:
            return "", denied.code
        if isinstance(args, MemorySaveArgs):
            work = self._serialized_save(args, project)
        else:
            work = self._server.memory_search(
                query=args.query,
                project=project,
                memory_type=None,
                top_k=args.top_k,
                max_tokens=args.max_tokens,
                strict=True,
            )
        try:
            return await self._limiter.run(work, self._timeout), None
        except BusyError:
            return "", "busy"
        except WorkTimeoutError:
            return "", "timeout"
        except ContentRejected:
            # Ingestion guard refused the content; the reason is never echoed.
            return "", "invalid_arguments"
        except Exception:
            return "", "internal_error"
