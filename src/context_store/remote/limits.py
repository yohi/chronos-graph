"""Slot-bounded work limiter and shutdown time budget for the remote runtime."""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from dataclasses import dataclass
from typing import Any

from context_store.config import Settings

DISPOSE_MARGIN_SECONDS = 5.0
UVICORN_MARGIN_SECONDS = 2.0
MIN_DRAIN_SECONDS = 1.0


class BusyError(Exception):
    """No work slot is free."""


class WorkTimeoutError(Exception):
    """The response deadline passed; the work itself keeps running."""


@dataclass(frozen=True)
class ShutdownBudget:
    uvicorn_graceful: float
    drain: float
    dispose_margin: float

    @property
    def total(self) -> float:
        return self.uvicorn_graceful + self.drain + self.dispose_margin


def shutdown_budget(settings: Settings) -> ShutdownBudget:
    """Split ``REMOTE_SHUTDOWN_GRACE_SECONDS`` into uvicorn wait, drain and dispose margin."""
    uvicorn_graceful = settings.remote_request_timeout_seconds + UVICORN_MARGIN_SECONDS
    drain = settings.remote_shutdown_grace_seconds - uvicorn_graceful - DISPOSE_MARGIN_SECONDS
    return ShutdownBudget(uvicorn_graceful, max(drain, 0.0), DISPOSE_MARGIN_SECONDS)


def minimum_shutdown_grace(settings: Settings) -> float:
    return (
        settings.remote_request_timeout_seconds
        + UVICORN_MARGIN_SECONDS
        + MIN_DRAIN_SECONDS
        + DISPOSE_MARGIN_SECONDS
    )


class WorkLimiter:
    """Runs work as tasks that hold a slot until they finish, even after a timeout."""

    def __init__(self, max_slots: int) -> None:
        self._max_slots = max_slots
        self._tasks: set[asyncio.Task[str]] = set()

    @property
    def in_flight(self) -> int:
        return len(self._tasks)

    async def run(self, coro: Coroutine[Any, Any, str], timeout: float) -> str:
        if len(self._tasks) >= self._max_slots:
            coro.close()
            raise BusyError
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._release)
        try:
            return await asyncio.wait_for(asyncio.shield(task), timeout)
        except TimeoutError:
            raise WorkTimeoutError from None

    def _release(self, task: asyncio.Task[str]) -> None:
        self._tasks.discard(task)
        if not task.cancelled():
            task.exception()  # mark retrieved; callers report errors themselves

    async def drain(self, timeout: float) -> int:
        """Wait up to ``timeout`` for running work, then cancel the rest."""
        if not self._tasks:
            return 0
        _, pending = await asyncio.wait(set(self._tasks), timeout=timeout)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        return len(pending)
