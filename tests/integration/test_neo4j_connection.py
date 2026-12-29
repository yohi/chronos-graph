"""Minimal connectivity test for Neo4j."""

import pytest

from tests import safety

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_neo4j_connectivity(neo4j_probe):
    try:
        await neo4j_probe.ping()
    except safety.TestNetworkBlockedError:
        raise
    except Exception as exc:
        if safety.is_network_guard_error(exc):
            raise safety.TestNetworkBlockedError(
                "BLOCKED: Neo4j connection was rejected by the test network guard"
            ) from None
        if safety.is_connection_failure(exc):
            pytest.skip(f"NOT_RUN: Neo4j not reachable ({type(exc).__name__})")
        raise RuntimeError(f"FAIL: Neo4j probe raised unexpected {type(exc).__name__}") from None
