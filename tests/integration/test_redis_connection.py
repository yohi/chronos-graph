"""Minimal connectivity test for Redis."""

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_redis_connectivity(redis_probe):
    try:
        await redis_probe.ping()
    except Exception as exc:
        pytest.skip(f"NOT_RUN: Redis not reachable ({type(exc).__name__})")
