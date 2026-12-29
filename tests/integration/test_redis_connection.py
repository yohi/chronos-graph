"""Minimal connectivity test for Redis."""

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError

from tests import safety

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_redis_connectivity(redis_probe):
    try:
        await redis_probe.ping()
    except safety.TestNetworkBlockedError:
        raise
    except Exception as exc:
        if safety.is_network_guard_error(exc):
            raise safety.TestNetworkBlockedError(
                "BLOCKED: Redis connection was rejected by the test network guard"
            ) from None
        if (
            isinstance(exc, RedisTimeoutError)
            or (isinstance(exc, RedisConnectionError) and safety.is_connection_failure(exc))
            or isinstance(exc, (ConnectionRefusedError, TimeoutError))
        ):
            pytest.skip(f"NOT_RUN: Redis not reachable ({type(exc).__name__})")
        raise RuntimeError(f"FAIL: Redis probe raised unexpected {type(exc).__name__}") from None
