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
        pytest.skip(f"NOT_RUN: Neo4j not reachable ({type(exc).__name__})")
