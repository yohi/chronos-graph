"""RemoteToolDispatcher / authorize / WorkLimiter のテスト。"""

from __future__ import annotations

import asyncio
import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from mcp import types
from mcp.server.auth.provider import AccessToken

from context_store.config import Settings
from context_store.ingestion.guard import ContentRejected
from context_store.remote.dispatch import AuthorizationDenied, RemoteToolDispatcher, authorize
from context_store.remote.limits import BusyError, WorkLimiter, WorkTimeoutError

PROJECT = "pilot-synthetic"


def token(scopes: list[str] | None = None) -> AccessToken:
    return AccessToken(
        token="<redacted>",  # noqa: S106
        client_id="cred-a",
        subject="principal-a",
        scopes=scopes if scopes is not None else ["memory_save", "memory_search"],
        claims={"project": PROJECT},
    )


def make_server() -> MagicMock:
    server = MagicMock()
    server.memory_save = AsyncMock(return_value=json.dumps({"saved": 1, "results": ["id"]}))
    server.memory_search = AsyncMock(return_value=json.dumps({"results": [], "total_count": 0}))
    return server


def make_dispatcher(
    server: MagicMock | None = None,
    tok: AccessToken | None = None,
    max_slots: int = 4,
    timeout: float = 5,
    no_token: bool = False,
) -> tuple[RemoteToolDispatcher, MagicMock]:
    server = server or make_server()
    settings = Settings(  # type: ignore[call-arg]
        _env_file=None, openai_api_key="sk-test", remote_request_timeout_seconds=timeout
    )
    tok = None if no_token else (tok or token())
    dispatcher = RemoteToolDispatcher(server, WorkLimiter(max_slots), settings, lambda: tok)
    return dispatcher, server


def call(name: str, arguments: dict[str, Any]) -> types.CallToolRequest:
    return types.CallToolRequest(
        method="tools/call", params=types.CallToolRequestParams(name=name, arguments=arguments)
    )


def text_of(result: types.ServerResult) -> tuple[bool, str]:
    root = result.root
    assert isinstance(root, types.CallToolResult)
    content = root.content[0]
    assert isinstance(content, types.TextContent)
    return bool(root.isError), content.text


VALID = {
    "memory_save": {"content": "hello", "source": "manual", "tags": ["a-b"], "importance": 0.5},
    "memory_search": {"query": "hello", "top_k": 5, "max_tokens": 100},
}


# --- authorize ---------------------------------------------------------------


def test_effective_project_from_token_when_omitted() -> None:
    assert authorize("memory_save", None, token()) == PROJECT


@pytest.mark.parametrize("requested", [PROJECT, f"  {PROJECT} "])
def test_same_project_allowed(requested: str) -> None:
    assert authorize("memory_search", requested, token()) == PROJECT


@pytest.mark.parametrize(
    "requested", ["pilot-denied", "unknown", ".", "/home/x/pilot-synthetic", "Pilot-Synthetic", ""]
)
def test_project_variants_rejected(requested: str) -> None:
    with pytest.raises(AuthorizationDenied) as exc:
        authorize("memory_save", requested, token())
    assert exc.value.code == "project_not_authorized"


def test_tool_not_in_scope_forbidden() -> None:
    with pytest.raises(AuthorizationDenied) as exc:
        authorize("memory_save", None, token(["memory_search"]))
    assert exc.value.code == "forbidden"


def test_missing_token_forbidden() -> None:
    with pytest.raises(AuthorizationDenied) as exc:
        authorize("memory_save", None, None)
    assert exc.value.code == "forbidden"


def test_token_without_project_claim_forbidden() -> None:
    tok = token()
    tok.claims = {}
    with pytest.raises(AuthorizationDenied) as exc:
        authorize("memory_save", None, tok)
    assert exc.value.code == "forbidden"


# --- dispatcher --------------------------------------------------------------


@pytest.mark.asyncio
async def test_valid_save_uses_bound_project() -> None:
    dispatcher, server = make_dispatcher()
    is_error, text = text_of(await dispatcher.handle(call("memory_save", VALID["memory_save"])))
    assert not is_error and json.loads(text)["saved"] == 1
    server.memory_save.assert_awaited_once_with(
        content="hello", source="manual", project=PROJECT, tags=["a-b"], importance=0.5
    )


@pytest.mark.asyncio
async def test_valid_search_is_strict_and_bound() -> None:
    dispatcher, server = make_dispatcher()
    is_error, _ = text_of(await dispatcher.handle(call("memory_search", VALID["memory_search"])))
    assert not is_error
    server.memory_search.assert_awaited_once_with(
        query="hello", project=PROJECT, memory_type=None, top_k=5, max_tokens=100, strict=True
    )


@pytest.mark.asyncio
async def test_search_zero_results_is_success() -> None:
    dispatcher, _ = make_dispatcher()
    is_error, text = text_of(await dispatcher.handle(call("memory_search", {"query": "none"})))
    assert not is_error and json.loads(text)["results"] == []


@pytest.mark.asyncio
async def test_unknown_tool() -> None:
    dispatcher, _ = make_dispatcher()
    assert text_of(await dispatcher.handle(call("memory_delete", {"memory_id": "x"}))) == (
        True,
        "unknown_tool",
    )


REJECTED_ARGS = [
    ("memory_search", {"query": "q", "memory_type": "semantic"}),
    ("memory_search", {"query": "q", "foo": 1}),
    ("memory_save", {"content": "c", "foo": 1}),
    ("memory_save", {"content": "c", "source": "url"}),
    ("memory_save", {"content": "c", "source": 1}),
    ("memory_search", {"query": "q", "top_k": 0}),
    ("memory_search", {"query": "q", "top_k": 51}),
    ("memory_search", {"query": "q", "top_k": "5"}),
    ("memory_save", {"content": "c", "tags": ["bad tag"]}),
    ("memory_save", {"content": "c", "tags": ["x" * 51]}),
    ("memory_save", {"content": "c", "importance": 1.5}),
    ("memory_search", {"query": "q", "max_tokens": 0}),
    ("memory_save", {}),
    ("memory_save", {"content": ""}),
    ("memory_search", {"query": "q", "project": 5}),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("tool", "args"), REJECTED_ARGS)
async def test_invalid_arguments_rejected_without_side_effects(
    tool: str, args: dict[str, Any]
) -> None:
    dispatcher, server = make_dispatcher()
    assert text_of(await dispatcher.handle(call(tool, args))) == (True, "invalid_arguments")
    server.memory_save.assert_not_awaited()
    server.memory_search.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["memory_save", "memory_search"])
async def test_valid_arguments_accepted(tool: str) -> None:
    dispatcher, _ = make_dispatcher()
    assert text_of(await dispatcher.handle(call(tool, VALID[tool])))[0] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kwargs", "tool", "args", "code"),
    [
        ({"tok": token(["memory_search"])}, "memory_save", {"content": "c"}, "forbidden"),
        ({"no_token": True}, "memory_search", {"query": "q"}, "forbidden"),
        ({}, "memory_save", {"content": "c", "project": "pilot-denied"}, "project_not_authorized"),
        ({}, "memory_search", {"query": "q", "project": "."}, "project_not_authorized"),
    ],
)
async def test_denied_calls_have_no_side_effects(
    kwargs: dict[str, Any], tool: str, args: dict[str, Any], code: str
) -> None:
    dispatcher, server = make_dispatcher(**kwargs)
    assert text_of(await dispatcher.handle(call(tool, args))) == (True, code)
    server.memory_save.assert_not_awaited()
    server.memory_search.assert_not_awaited()


@pytest.mark.asyncio
async def test_internal_exception_returns_internal_error() -> None:
    server = make_server()
    server.memory_search.side_effect = RuntimeError("secret-detail")
    dispatcher, _ = make_dispatcher(server)
    is_error, text = text_of(await dispatcher.handle(call("memory_search", {"query": "q"})))
    assert (is_error, text) == (True, "internal_error")


@pytest.mark.asyncio
async def test_guard_rejection_is_invalid_arguments_without_reason() -> None:
    server = make_server()
    server.memory_save.side_effect = ContentRejected("content contains personal information")
    dispatcher, _ = make_dispatcher(server)
    is_error, text = text_of(await dispatcher.handle(call("memory_save", {"content": "c"})))
    assert (is_error, text) == (True, "invalid_arguments")


@pytest.mark.asyncio
async def test_busy_when_no_slot() -> None:
    gate = asyncio.Event()
    server = make_server()

    async def blocked(**_: Any) -> str:
        await gate.wait()
        return "{}"

    server.memory_search.side_effect = blocked
    dispatcher, _ = make_dispatcher(server, max_slots=1)
    first = asyncio.create_task(dispatcher.handle(call("memory_search", {"query": "q"})))
    await asyncio.sleep(0.05)
    assert text_of(await dispatcher.handle(call("memory_search", {"query": "q"}))) == (True, "busy")
    gate.set()
    assert text_of(await first)[0] is False


@pytest.mark.asyncio
async def test_timeout_returns_timeout() -> None:
    server = make_server()

    async def slow(**_: Any) -> str:
        await asyncio.sleep(1)
        return "{}"

    server.memory_search.side_effect = slow
    dispatcher, _ = make_dispatcher(server, timeout=0.1)
    assert text_of(await dispatcher.handle(call("memory_search", {"query": "q"}))) == (
        True,
        "timeout",
    )


@pytest.mark.asyncio
async def test_timed_out_work_keeps_slot() -> None:
    gate = asyncio.Event()
    finished = asyncio.Event()
    server = make_server()

    async def slow(**_: Any) -> str:
        await gate.wait()
        finished.set()
        return "{}"

    server.memory_save.side_effect = slow
    dispatcher, _ = make_dispatcher(server, max_slots=1, timeout=0.1)
    first = await dispatcher.handle(call("memory_save", {"content": "c"}))
    assert text_of(first) == (True, "timeout")
    assert text_of(await dispatcher.handle(call("memory_search", {"query": "q"}))) == (True, "busy")
    gate.set()
    await asyncio.wait_for(finished.wait(), 1)
    await asyncio.sleep(0)
    assert text_of(await dispatcher.handle(call("memory_search", {"query": "q"})))[0] is False


# --- WorkLimiter ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_limiter_busy_closes_coroutine() -> None:
    limiter = WorkLimiter(1)
    gate = asyncio.Event()

    async def wait() -> str:
        await gate.wait()
        return "ok"

    task = asyncio.create_task(limiter.run(wait(), timeout=5))
    await asyncio.sleep(0.01)
    extra = wait()
    with pytest.raises(BusyError):
        await limiter.run(extra, timeout=5)
    assert extra.cr_frame is None  # closed, never awaited warning avoided
    gate.set()
    assert await task == "ok"
    assert limiter.in_flight == 0


@pytest.mark.asyncio
async def test_limiter_drain_waits_then_cancels() -> None:
    limiter = WorkLimiter(2)
    done = asyncio.Event()

    async def short() -> str:
        await asyncio.sleep(0.05)
        done.set()
        return "ok"

    async def forever() -> str:
        await asyncio.Event().wait()
        return "never"

    for coro in (short(), forever()):
        with pytest.raises(WorkTimeoutError):
            await limiter.run(coro, timeout=0.01)
    cancelled = await limiter.drain(0.3)
    assert done.is_set()
    assert cancelled == 1
    assert limiter.in_flight == 0


def _concurrency_probe() -> tuple[MagicMock, dict[str, int]]:
    """memory_save / memory_search の同時実行数を記録するサーバーモック。"""
    state = {"save_now": 0, "save_max": 0, "search_during_save": 0}
    server = make_server()

    async def save(**_: Any) -> str:
        state["save_now"] += 1
        state["save_max"] = max(state["save_max"], state["save_now"])
        await asyncio.sleep(0.05)
        state["save_now"] -= 1
        return json.dumps({"saved": 1, "results": []})

    async def search(**_: Any) -> str:
        if state["save_now"]:
            state["search_during_save"] += 1
        return json.dumps({"results": []})

    server.memory_save.side_effect = save
    server.memory_search.side_effect = search
    return server, state


@pytest.mark.asyncio
async def test_saves_are_serialized_but_search_is_not_blocked() -> None:
    """同時保存のグラフエッジ外部キー競合を避けるため、保存は 1 本ずつ実行する。"""
    server, state = _concurrency_probe()
    dispatcher, _ = make_dispatcher(server, max_slots=8)
    calls = [dispatcher.handle(call("memory_save", {"content": f"c{i}"})) for i in range(4)]
    calls.append(dispatcher.handle(call("memory_search", {"query": "q"})))
    results = await asyncio.gather(*calls)
    assert all(not text_of(r)[0] for r in results)
    assert state["save_max"] == 1
    assert state["search_during_save"] == 1
