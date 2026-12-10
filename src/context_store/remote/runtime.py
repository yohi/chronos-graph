"""Process-owned runtime for the remote MCP server.

``RemoteRuntime`` owns the ``ChronosServer`` (and therefore the Orchestrator)
for the whole process. The SDK's per-request lifespan owns nothing.
"""

from __future__ import annotations

import logging
from enum import StrEnum

from context_store.config import Settings
from context_store.server import ChronosServer

logger = logging.getLogger(__name__)


class RuntimeState(StrEnum):
    STARTING = "starting"
    READY = "ready"
    DRAINING = "draining"
    STOPPED = "stopped"
    FAILED = "failed"


class RemoteRuntimeStartError(RuntimeError):
    """Startup failed; the message is a fixed, sanitized description."""


class RemoteRuntime:
    def __init__(self, server: ChronosServer, settings: Settings) -> None:
        self._server = server
        self._settings = settings
        self.state = RuntimeState.STARTING

    @property
    def server(self) -> ChronosServer:
        return self._server

    async def start(self) -> None:
        """Initialize storage and model, then verify the real embedding dimension."""
        try:
            await self._server.startup()
            orchestrator = self._server.orchestrator
            if orchestrator is None:
                raise RemoteRuntimeStartError("orchestrator not initialized")
            dimension = await orchestrator.probe_embedding_dimension()
            if dimension != self._settings.embedding_dimension:
                raise RemoteRuntimeStartError("embedding dimension mismatch")
        except Exception:
            self.state = RuntimeState.FAILED
            logger.error("remote runtime start failed")
            await self._server.shutdown()
            raise

    def mark_ready(self) -> None:
        self.state = RuntimeState.READY

    def mark_draining(self) -> None:
        if self.state is RuntimeState.READY:
            self.state = RuntimeState.DRAINING

    async def stop(self) -> None:
        """Dispose the orchestrator exactly once (idempotent)."""
        await self._server.shutdown()
        if self.state is not RuntimeState.FAILED:
            self.state = RuntimeState.STOPPED

    async def health(self) -> bool:
        orchestrator = self._server.orchestrator
        if self.state is not RuntimeState.READY or orchestrator is None:
            return False
        return await orchestrator.health_check()
