"""
Integration test fixtures.

接続設定は ``TEST_*`` からのみ取得する(tests/safety.py、SPEC.md §18.6)。
未設定なら NOT_RUN として skip し、テスト専用と確認できない接続先は BLOCKED で失敗させる。
"""

from __future__ import annotations

import logging

import pytest
import pytest_asyncio

from tests import safety


@pytest.fixture(scope="session", autouse=True)
def _require_os_network_isolation() -> None:
    """OS レベルの隔離を確認できなければ、最初の integration テストより前に停止する。"""
    safety.require_os_network_isolation()


@pytest_asyncio.fixture
async def postgres_pool():
    """使い捨てテスト DB と確認できた接続だけを払い出す asyncpg pool。"""
    try:
        pool = await safety.open_postgres_pool(safety.active_environment())
    except safety.TestBackendNotConfigured as exc:
        pytest.skip(str(exc))
    yield pool
    await pool.close()


@pytest_asyncio.fixture
async def db_session(postgres_pool):
    """Per-test transactional connection that is always rolled back."""
    conn = await postgres_pool.acquire()
    tx = conn.transaction()
    await tx.start()
    yield conn
    await tx.rollback()
    await postgres_pool.release(conn)


async def _close(probe: safety.ConnectivityProbe, name: str) -> None:
    try:
        await probe.aclose()
    except Exception as exc:  # noqa: BLE001
        logging.warning("%s client close failed during teardown: %s", name, type(exc).__name__)


@pytest_asyncio.fixture
async def neo4j_probe():
    """Neo4j の疎通確認だけができる probe。"""
    try:
        probe = safety.open_neo4j_probe(safety.active_environment())
    except safety.TestBackendNotConfigured as exc:
        pytest.skip(str(exc))
    yield probe
    await _close(probe, "Neo4j")


@pytest_asyncio.fixture
async def redis_probe():
    """Redis の疎通確認だけができる probe。"""
    try:
        probe = safety.open_redis_probe(safety.active_environment())
    except safety.TestBackendNotConfigured as exc:
        pytest.skip(str(exc))
    yield probe
    await _close(probe, "Redis")
