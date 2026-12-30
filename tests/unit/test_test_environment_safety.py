"""tests/safety.py(テスト環境の安全境界)の契約テスト。

架空の接続情報と mock client のみを使用し、実サービスへは接続しない。
"""

from __future__ import annotations

import asyncio
import errno
import os
import socket
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from tests import safety

FAKE_SECRET = "fake-secret-91bc"  # noqa: S105
PRODUCT_SECRET = "fake-product-secret-22de"  # noqa: S105

PG_ENV = {
    "TEST_DB_HOST": "127.0.0.1",
    "TEST_DB_PORT": "55432",
    "TEST_DB_NAME": "context_store_test",
    "TEST_DB_USER": "context_store_test",
    "TEST_DB_PASSWORD": FAKE_SECRET,
}
NEO4J_ENV = {
    "TEST_NEO4J_URI": "bolt://127.0.0.1:57687",
    "TEST_NEO4J_USER": "neo4j",
    "TEST_NEO4J_PASSWORD": FAKE_SECRET,
}
REDIS_ENV = {"TEST_REDIS_URL": f"redis://:{FAKE_SECRET}@127.0.0.1:56379/1"}

GOOD_IDENTITY: dict[str, Any] = {
    "database": "context_store_test",
    "marker": safety.DATABASE_MARKER,
    "same_role": True,
    "elevated": False,
    "owns_database": False,
    "reaches_other_databases": False,
}


def _capture(env: dict[str, str]) -> safety.TestEnvironment:
    return safety.capture_environment(dict(env))


# --- 資格情報の分離 ----------------------------------------------------------


@pytest.mark.parametrize("loader", [safety.postgres_target, safety.neo4j_target, safety.redis_url])
def test_product_environment_alone_is_never_used(loader: Any) -> None:
    env = _capture(
        {
            "POSTGRES_HOST": "127.0.0.1",
            "POSTGRES_PASSWORD": PRODUCT_SECRET,
            "PG_HOST": "127.0.0.1",
            "PG_PASSWORD": PRODUCT_SECRET,
            "NEO4J_URI": "bolt://127.0.0.1:7687",
            "NEO4J_PASSWORD": PRODUCT_SECRET,
            "REDIS_URL": "redis://127.0.0.1:6379/1",
            "SUPABASE_URL": "https://example.supabase.co",
            "SUPABASE_KEY": PRODUCT_SECRET,
        }
    )
    with pytest.raises(safety.TestBackendNotConfigured, match="NOT_RUN"):
        loader(env)


@pytest.mark.parametrize("missing", sorted(PG_ENV))
def test_partial_configuration_is_not_completed_from_defaults(missing: str) -> None:
    env = {k: v for k, v in PG_ENV.items() if k != missing}
    with pytest.raises(safety.TestBackendNotConfigured, match=missing):
        safety.postgres_target(_capture(env))


def test_scrub_removes_product_settings_and_test_secrets() -> None:
    env = {
        **PG_ENV,
        **REDIS_ENV,
        "POSTGRES_HOST": "db.production.invalid",
        "postgres_password": PRODUCT_SECRET,
        "PGSERVICE": "production",
        "PGPASSFILE": "/nonexistent",
        "DATABASE_URL": "postgresql://db.production.invalid/x",
        "NEO4J_URI": "neo4j+s://graph.production.invalid",
        "SUPABASE_KEY": PRODUCT_SECRET,
        "REDIS_URL": "rediss://cache.production.invalid",
        "OPENAI_API_KEY": PRODUCT_SECRET,
        "ENV_FILE": "/some/production.env",
        "PATH": "/usr/bin",
        "OPENSANDBOX": "1",
    }
    safety.scrub_environment(env)

    assert env == {
        "PATH": "/usr/bin",
        "OPENSANDBOX": "1",
        "ENV_FILE": "/dev/null",
        **{k: v for k, v in PG_ENV.items() if k != "TEST_DB_PASSWORD"},
    }


def test_scrub_covers_every_settings_field() -> None:
    from context_store.config import Settings

    env = {name.upper(): "x" for name in Settings.model_fields}
    safety.scrub_environment(env)
    assert set(env) == {"ENV_FILE"}


@pytest.mark.parametrize(
    ("loader", "test_env", "product_env"),
    [
        (safety.postgres_target, PG_ENV, {"POSTGRES_PASSWORD": FAKE_SECRET}),
        (
            safety.postgres_target,
            PG_ENV,
            {"DATABASE_URL": f"postgresql://u:{FAKE_SECRET}@db.production.invalid/x"},
        ),
        (safety.neo4j_target, NEO4J_ENV, {"NEO4J_PASSWORD": FAKE_SECRET}),
        (safety.neo4j_target, NEO4J_ENV, {"NEO4J_AUTH": f"neo4j/{FAKE_SECRET}"}),
        (
            safety.redis_url,
            REDIS_ENV,
            {"REDIS_URL": f"rediss://:{FAKE_SECRET}@cache.production.invalid"},
        ),
    ],
)
def test_product_credentials_cannot_be_reused_as_test_credentials(
    loader: Any, test_env: dict[str, str], product_env: dict[str, str]
) -> None:
    with pytest.raises(safety.UnsafeTestTargetError, match="BLOCKED"):
        loader(_capture({**test_env, **product_env}))


# --- 接続先の検証(client 生成前) ---------------------------------------------


@pytest.mark.parametrize("host", ["127.0.0.1", "::1", "localhost", "/tmp/pg-socket"])  # noqa: S108
def test_local_postgres_target_is_accepted(host: str) -> None:
    target = safety.postgres_target(_capture({**PG_ENV, "TEST_DB_HOST": host}))
    assert (target.host, target.port, target.database) == (host, 55432, "context_store_test")


@pytest.mark.parametrize(
    "override",
    [
        {"TEST_DB_HOST": "db.production.invalid"},
        {"TEST_DB_HOST": "192.0.2.10"},
        {"TEST_DB_HOST": "10.0.0.5"},
        {"TEST_DB_HOST": "0.0.0.0"},  # noqa: S104
        {"TEST_DB_HOST": "localhost,db.production.invalid"},
        {"TEST_DB_HOST": "localhost.production.invalid"},
        {"TEST_DB_HOST": "/tmp/x,db.production.invalid"},  # noqa: S108
        {"TEST_DB_HOST": "host.docker.internal"},
        {"TEST_DB_PORT": "not-a-port"},
        {"TEST_DB_PORT": "0"},
        {"TEST_DB_PORT": "70000"},
        {"TEST_DB_NAME": "context_store"},
        {"TEST_DB_NAME": "postgres"},
        {"TEST_DB_NAME": "x_test?host=db.production.invalid"},
    ],
)
def test_unverified_postgres_target_is_rejected(override: dict[str, str]) -> None:
    with pytest.raises(safety.UnsafeTestTargetError) as caught:
        safety.postgres_target(_capture({**PG_ENV, **override}))
    message = str(caught.value)
    assert message.startswith("BLOCKED")
    assert FAKE_SECRET not in message
    assert next(iter(override.values())) not in message


def test_sandbox_host_is_accepted_only_inside_sandbox() -> None:
    env = {**PG_ENV, "TEST_DB_HOST": "host.docker.internal", "OPENSANDBOX": "1"}
    assert safety.postgres_target(_capture(env)).host == "host.docker.internal"


@pytest.mark.parametrize(
    "uri",
    [
        "neo4j://127.0.0.1:7687",
        "neo4j+s://graph.production.invalid",
        "bolt+s://127.0.0.1:7687",
        "bolt://graph.production.invalid:7687",
        "bolt://user:pw@127.0.0.1:7687",
        "bolt://127.0.0.1:7687?x=y",
        "bolt://127.0.0.1",
        "bolt://[broken",
    ],
)
def test_unverified_neo4j_target_is_rejected(uri: str) -> None:
    with pytest.raises(safety.UnsafeTestTargetError) as caught:
        safety.neo4j_target(_capture({**NEO4J_ENV, "TEST_NEO4J_URI": uri}))
    assert uri not in str(caught.value)


@pytest.mark.parametrize(
    "url",
    [
        "rediss://127.0.0.1:6379/1",
        "redis://cache.production.invalid:6379/1",
        "redis://127.0.0.1:6379/0",
        "redis://127.0.0.1:6379",
        "redis://127.0.0.1:6379/1?host=cache.production.invalid",
        "redis://127.0.0.1/1",
        "unix:///tmp/redis.sock",
    ],
)
def test_unverified_redis_target_is_rejected(url: str) -> None:
    with pytest.raises(safety.UnsafeTestTargetError) as caught:
        safety.redis_url(_capture({"TEST_REDIS_URL": url}))
    assert url not in str(caught.value)


def test_local_neo4j_and_redis_targets_are_accepted() -> None:
    assert safety.neo4j_target(_capture(NEO4J_ENV)).uri == NEO4J_ENV["TEST_NEO4J_URI"]
    url = safety.redis_url(_capture(REDIS_ENV))
    assert url.get_secret_value() == REDIS_ENV["TEST_REDIS_URL"]


@pytest.mark.asyncio
async def test_rejected_targets_never_create_clients() -> None:
    bad = _capture(
        {
            **PG_ENV,
            "TEST_DB_HOST": "db.production.invalid",
            **NEO4J_ENV,
            "TEST_NEO4J_URI": "neo4j+s://graph.production.invalid",
            "TEST_REDIS_URL": "rediss://cache.production.invalid",
        }
    )
    with (
        patch("asyncpg.create_pool") as pool,
        patch("asyncpg.connect") as connect,
        patch("neo4j.AsyncGraphDatabase.driver") as driver,
        patch("redis.asyncio.from_url") as from_url,
        patch("socket.getaddrinfo") as dns,
    ):
        with pytest.raises(safety.UnsafeTestTargetError):
            await safety.open_postgres_pool(bad)
        with pytest.raises(safety.UnsafeTestTargetError):
            safety.open_neo4j_probe(bad)
        with pytest.raises(safety.UnsafeTestTargetError):
            safety.open_redis_probe(bad)
    for client in (pool, connect, driver, from_url, dns):
        client.assert_not_called()


# --- DB 内の識別・権限・破壊的処理 -------------------------------------------


def _connection(identity: dict[str, Any] | None) -> AsyncMock:
    conn = AsyncMock()
    conn.fetchrow.return_value = identity
    return conn


@pytest.mark.asyncio
async def test_truncate_runs_on_verified_disposable_database() -> None:
    conn = _connection(GOOD_IDENTITY)
    await safety.truncate_memories(conn)
    conn.execute.assert_awaited_once_with("TRUNCATE TABLE memories")


@pytest.mark.parametrize(
    "identity",
    [
        None,
        {**GOOD_IDENTITY, "database": "context_store"},
        {**GOOD_IDENTITY, "marker": None},
        {**GOOD_IDENTITY, "marker": "production"},
        {**GOOD_IDENTITY, "same_role": False},
        {**GOOD_IDENTITY, "elevated": True},
        {**GOOD_IDENTITY, "elevated": None},
        {**GOOD_IDENTITY, "owns_database": True},
        {**GOOD_IDENTITY, "reaches_other_databases": True},
    ],
)
@pytest.mark.asyncio
async def test_destructive_sql_is_rejected_before_execution(
    identity: dict[str, Any] | None,
) -> None:
    conn = _connection(identity)
    with pytest.raises(safety.UnsafeTestTargetError, match="BLOCKED"):
        await safety.truncate_memories(conn)
    conn.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_pool_verifies_every_connection() -> None:
    with patch("asyncpg.create_pool", new=AsyncMock()) as create_pool:
        await safety.open_postgres_pool(_capture(PG_ENV))
    assert create_pool.await_args is not None
    assert create_pool.await_args.kwargs["init"] is safety.verify_disposable_database
    assert create_pool.await_args.kwargs["password"] == FAKE_SECRET


@pytest.mark.asyncio
async def test_connection_failure_does_not_expose_credentials() -> None:
    error = OSError(f"cannot connect with {FAKE_SECRET}")
    with patch("asyncpg.create_pool", new=AsyncMock(side_effect=error)):
        with pytest.raises(safety.UnsafeTestTargetError) as caught:
            await safety.open_postgres_pool(_capture(PG_ENV))
    assert FAKE_SECRET not in str(caught.value)
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


def test_probes_expose_no_write_access() -> None:
    with (
        patch("neo4j.AsyncGraphDatabase.driver"),
        patch("redis.asyncio.from_url"),
    ):
        neo4j_probe = safety.open_neo4j_probe(_capture(NEO4J_ENV))
        redis_probe = safety.open_redis_probe(_capture(REDIS_ENV))
    assert {n for n in dir(neo4j_probe) if not n.startswith("_")} == {"aclose", "ping"}
    assert {n for n in dir(redis_probe) if not n.startswith("_")} == {"aclose", "ping"}


def test_representations_hide_credentials() -> None:
    env = _capture({**PG_ENV, **NEO4J_ENV, **REDIS_ENV, "POSTGRES_PASSWORD": PRODUCT_SECRET})
    text = repr([env, safety.postgres_target(env), safety.neo4j_target(env), safety.redis_url(env)])
    assert FAKE_SECRET not in text
    assert PRODUCT_SECRET not in text


# --- プロセスレベルの通信ガード -----------------------------------------------


@pytest.mark.parametrize(
    "address",
    [
        ("192.0.2.1", 443),
        ("10.0.0.5", 5432),
        ("127.0.0.1", 5432),
        ("localhost", 5432),
    ],
)
def test_socket_guard_blocks_before_connect(address: tuple[str, int]) -> None:
    with socket.socket() as sock:
        sock.settimeout(1)
        with pytest.raises(safety.TestNetworkBlockedError):
            sock.connect(address)
        with pytest.raises(safety.TestNetworkBlockedError):
            sock.connect_ex(address)


def test_socket_guard_blocks_ipv6_udp_and_postgres_unix_socket() -> None:
    with socket.socket(socket.AF_INET6) as sock, pytest.raises(safety.TestNetworkBlockedError):
        sock.connect(("2001:db8::1", 443))
    with (
        socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock,
        pytest.raises(safety.TestNetworkBlockedError),
    ):
        sock.sendto(b"x", ("192.0.2.1", 53))
    with socket.socket(socket.AF_UNIX) as sock, pytest.raises(safety.TestNetworkBlockedError):
        sock.connect("/nonexistent/.s.PGSQL.5432")


@pytest.mark.parametrize(
    ("family", "host"),
    [
        (socket.AF_INET, ""),
        (socket.AF_INET, "0.0.0.0"),  # noqa: S104 - verifies the intentional wildcard bind
        (socket.AF_INET6, "::"),
    ],
)
def test_socket_guard_allows_wildcard_bind(family: int, host: str) -> None:
    with socket.socket(family, socket.SOCK_STREAM) as sock:
        sock.bind((host, 0))


@pytest.mark.parametrize("operation", ["connect", "connect_ex", "sendto", "sendmsg", "bind"])
def test_socket_guard_rejects_hostname_before_resolution(operation: str) -> None:
    hostname = "unapproved.invalid"
    socket_type = socket.SOCK_DGRAM if operation.startswith("send") else socket.SOCK_STREAM
    with socket.socket(socket.AF_INET, socket_type) as sock:
        with pytest.raises(safety.TestNetworkBlockedError):
            if operation in {"connect", "connect_ex"}:
                getattr(sock, operation)((hostname, 5432))
            elif operation == "sendto":
                sock.sendto(b"x", (hostname, 53))
            elif operation == "sendmsg":
                sock.sendmsg([b"x"], [], 0, (hostname, 53))
            else:
                sock.bind((hostname, 0))


@pytest.mark.parametrize(
    ("family", "numeric_host"),
    [(socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")],
)
def test_direct_localhost_connection_uses_numeric_loopback(family: int, numeric_host: str) -> None:
    with socket.socket(family, socket.SOCK_STREAM) as server:
        server.bind((numeric_host, 0))
        server.listen()
        address = server.getsockname()

        with socket.socket(family, socket.SOCK_STREAM) as client:
            client.connect(("localhost", address[1]))
            assert client.getpeername()[0] == numeric_host
            connection, _ = server.accept()
            connection.close()


def test_approved_localhost_database_port_uses_numeric_destination(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
        server.bind(("127.0.0.1", 0))
        port = server.getsockname()[1]
        monkeypatch.setattr(safety, "_DATABASE_PORTS", frozenset({port}))
        monkeypatch.setattr(safety, "_approved_addresses", set())
        monkeypatch.setattr(safety, "_approved_names", set())
        monkeypatch.setattr(safety, "_approved_name_addresses", {})

        safety.approve_destination("localhost", port)
        server.listen()

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as client:
            client.connect(("localhost", port))
            assert client.getpeername()[0] == "127.0.0.1"
            connection, _ = server.accept()
            connection.close()


@pytest.mark.parametrize(
    ("family", "approved_address"),
    [(socket.AF_INET6, "127.0.0.1"), (socket.AF_INET, "::1")],
)
def test_localhost_database_port_fails_closed_without_family_match(
    monkeypatch: pytest.MonkeyPatch, family: int, approved_address: str
) -> None:
    port = 65002
    monkeypatch.setattr(safety, "_DATABASE_PORTS", frozenset({port}))
    monkeypatch.setattr(safety, "_approved_addresses", {(approved_address, port)})

    with pytest.raises(safety.TestNetworkBlockedError):
        safety._guard_socket_address(("localhost", port), family)


def test_localhost_database_port_allows_each_explicitly_approved_family(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    port = 65003
    monkeypatch.setattr(safety, "_DATABASE_PORTS", frozenset({port}))
    monkeypatch.setattr(
        safety,
        "_approved_addresses",
        {("127.0.0.1", port), ("::1", port)},
    )

    assert safety._guard_socket_address(("localhost", port), socket.AF_INET) == (
        "127.0.0.1",
        port,
    )
    assert safety._guard_socket_address(("localhost", port), socket.AF_INET6) == (
        "::1",
        port,
    )


def test_approved_sandbox_hostname_is_replaced_by_verified_numeric_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(safety, "_approved_addresses", set())
    monkeypatch.setattr(safety, "_approved_names", set())
    monkeypatch.setattr(safety, "_approved_name_addresses", {})
    answer = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 5435))]
    with patch("socket.getaddrinfo", return_value=answer):
        safety.approve_destination("host.docker.internal", 5435)

    assert safety._guard_socket_address(("host.docker.internal", 5435), socket.AF_INET) == (
        "127.0.0.1",
        5435,
    )


def test_dns_guard_blocks_external_names_without_revealing_them() -> None:
    for resolve in (
        lambda: socket.getaddrinfo("db.production.invalid", 5432),
        lambda: socket.gethostbyname("db.production.invalid"),
    ):
        with pytest.raises(safety.TestNetworkBlockedError) as caught:
            resolve()
        assert "production.invalid" not in str(caught.value)


@pytest.mark.asyncio
async def test_guard_covers_asyncio_connections() -> None:
    with pytest.raises(safety.TestNetworkBlockedError):
        await asyncio.open_connection("192.0.2.1", 443)
    with pytest.raises(safety.TestNetworkBlockedError):
        await asyncio.open_connection("db.production.invalid", 443)


def test_guard_allows_local_test_servers() -> None:
    with socket.create_server(("127.0.0.1", 0)) as server:
        with socket.create_connection(("localhost", server.getsockname()[1]), timeout=5):
            pass


def test_approved_ipv6_addresses_use_canonical_form(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(safety, "_approved_addresses", set())
    expanded = "0:0:0:0:0:0:0:1"

    safety.approve_destination(expanded, 55432)

    assert safety._may_connect((expanded, 55432))
    assert safety._may_connect(("::1", 55432))


def test_reverse_dns_apis_are_blocked_without_verifiable_no_lookup_flag() -> None:
    with pytest.raises(safety.TestNetworkBlockedError):
        socket.gethostbyaddr("127.0.0.1")
    with pytest.raises(safety.TestNetworkBlockedError):
        socket.getnameinfo(("127.0.0.1", 5432), 0)
    with pytest.raises(safety.TestNetworkBlockedError):
        socket.getnameinfo(("127.0.0.1", 5432), socket.NI_NUMERICHOST)


def test_identity_query_checks_connect_access_to_template_databases() -> None:
    assert "NOT o.datistemplate" not in safety._IDENTITY_QUERY
    script = Path(__file__).resolve().parents[2] / "docker/postgres/zz-apply-schema.sh"
    assert "REVOKE CONNECT ON DATABASE template1 FROM PUBLIC" in script.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_neo4j_connectivity_does_not_skip_network_guard() -> None:
    from tests.integration.test_neo4j_connection import test_neo4j_connectivity

    probe = AsyncMock()
    probe.ping.side_effect = safety.TestNetworkBlockedError("blocked")
    with pytest.raises(safety.TestNetworkBlockedError):
        await test_neo4j_connectivity(probe)


@pytest.mark.asyncio
async def test_redis_connectivity_does_not_skip_network_guard() -> None:
    from tests.integration.test_redis_connection import test_redis_connectivity

    probe = AsyncMock()
    probe.ping.side_effect = safety.TestNetworkBlockedError("blocked")
    with pytest.raises(safety.TestNetworkBlockedError):
        await test_redis_connectivity(probe)


@pytest.mark.asyncio
@pytest.mark.parametrize("families", [(socket.AF_INET,), (socket.AF_INET, socket.AF_INET6)])
async def test_redis_connectivity_skips_when_real_candidates_are_refused(
    monkeypatch: pytest.MonkeyPatch, families: tuple[int, ...]
) -> None:
    from tests.integration.test_redis_connection import test_redis_connectivity

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    answers = [
        (
            family,
            socket.SOCK_STREAM,
            socket.IPPROTO_TCP,
            "",
            ("127.0.0.1", port) if family == socket.AF_INET else ("::1", port, 0, 0),
        )
        for family in families
    ]
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: answers)
    attempted: list[tuple[str, int]] = []
    open_connection = asyncio.open_connection

    async def record_attempt(*args: Any, **kwargs: Any) -> Any:
        attempted.append((kwargs["host"], kwargs["family"]))
        return await open_connection(*args, **kwargs)

    monkeypatch.setattr(asyncio, "open_connection", record_attempt)
    env = _capture({"TEST_REDIS_URL": f"redis://localhost:{port}/1"})
    probe = safety.open_redis_probe(env)
    try:
        outcome = await _capture_connectivity_error(test_redis_connectivity, probe)
    finally:
        await probe.aclose()

    assert isinstance(outcome, pytest.skip.Exception)
    assert attempted == [(answer[4][0], answer[0]) for answer in answers]


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["redis", "neo4j"])
async def test_connectivity_blocks_guard_in_nested_exception_chain(backend: str) -> None:
    guard_error = safety.TestNetworkBlockedError("synthetic private address")
    middle = RuntimeError("synthetic credential")
    middle.__context__ = guard_error
    if backend == "redis":
        from redis.exceptions import ConnectionError as RedisConnectionError

        wrapped: BaseException = RedisConnectionError("synthetic private address and credential")
    else:
        wrapped = RuntimeError("synthetic private address and credential")
    wrapped.__cause__ = middle
    probe = AsyncMock()
    probe.ping.side_effect = wrapped

    if backend == "redis":
        from tests.integration.test_redis_connection import test_redis_connectivity

        check = test_redis_connectivity
    else:
        from tests.integration.test_neo4j_connection import test_neo4j_connectivity

        check = test_neo4j_connectivity

    outcome = await _capture_connectivity_error(check, probe)

    assert isinstance(outcome, safety.TestNetworkBlockedError)
    assert outcome.__suppress_context__
    assert "synthetic" not in str(outcome)


@pytest.mark.asyncio
async def test_redis_connectivity_blocks_guard_in_exception_group() -> None:
    from tests.integration.test_redis_connection import test_redis_connectivity

    probe = AsyncMock()
    probe.ping.side_effect = ExceptionGroup(
        "Redis connection candidates failed",
        [safety.TestNetworkBlockedError("synthetic private address")],
    )

    outcome = await _capture_connectivity_error(test_redis_connectivity, probe)

    assert isinstance(outcome, safety.TestNetworkBlockedError)
    assert outcome.__suppress_context__


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["redis", "neo4j"])
async def test_connectivity_skips_only_expected_failures(backend: str) -> None:
    if backend == "redis":
        from redis.exceptions import ConnectionError as RedisConnectionError
        from redis.exceptions import TimeoutError as RedisTimeoutError

        from tests.integration.test_redis_connection import test_redis_connectivity

        check = test_redis_connectivity
        redis_refused = RedisConnectionError("synthetic")
        redis_refused.__context__ = ConnectionRefusedError(errno.ECONNREFUSED, "synthetic")
        both_loopbacks_refused = RedisConnectionError("synthetic")
        both_loopbacks_refused.__context__ = ExceptionGroup(
            "all Redis loopback candidates were refused",
            [
                ConnectionRefusedError(errno.ECONNREFUSED, "127.0.0.1"),
                ConnectionRefusedError(errno.ECONNREFUSED, "::1"),
            ],
        )
        expected_errors = (
            redis_refused,
            both_loopbacks_refused,
            RedisTimeoutError("synthetic"),
            ConnectionRefusedError(errno.ECONNREFUSED, "synthetic"),
            TimeoutError("synthetic"),
        )
    else:
        from tests.integration.test_neo4j_connection import test_neo4j_connectivity

        check = test_neo4j_connectivity
        expected_errors = (
            ConnectionRefusedError(errno.ECONNREFUSED, "synthetic"),
            TimeoutError("synthetic"),
        )

    for error in expected_errors:
        probe = AsyncMock()
        probe.ping.side_effect = error
        outcome = await _capture_connectivity_error(check, probe)
        assert isinstance(outcome, pytest.skip.Exception)

    probe = AsyncMock()
    probe.ping.side_effect = ValueError("unexpected synthetic failure")
    outcome = await _capture_connectivity_error(check, probe)
    assert isinstance(outcome, RuntimeError)
    assert "synthetic" not in str(outcome)


@pytest.mark.asyncio
async def test_redis_connectivity_does_not_skip_when_a_candidate_fails_unexpectedly() -> None:
    from redis.exceptions import ConnectionError as RedisConnectionError

    from tests.integration.test_redis_connection import test_redis_connectivity

    error = RedisConnectionError("synthetic")
    error.__context__ = ExceptionGroup(
        "Redis connection candidates failed",
        [
            ConnectionRefusedError(errno.ECONNREFUSED, "127.0.0.1"),
            ValueError("unexpected candidate failure"),
        ],
    )
    probe = AsyncMock()
    probe.ping.side_effect = error

    outcome = await _capture_connectivity_error(test_redis_connectivity, probe)

    assert isinstance(outcome, RuntimeError)


@pytest.mark.asyncio
@pytest.mark.parametrize("cause", [None, ValueError("synthetic private detail")])
async def test_redis_connection_error_without_transport_cause_fails_safely(
    cause: BaseException | None,
) -> None:
    from redis.exceptions import ConnectionError as RedisConnectionError

    from tests.integration.test_redis_connection import test_redis_connectivity

    wrapped = RedisConnectionError("synthetic credential")
    if cause is not None:
        wrapped.__cause__ = cause
    probe = AsyncMock()
    probe.ping.side_effect = wrapped

    outcome = await _capture_connectivity_error(test_redis_connectivity, probe)

    assert isinstance(outcome, RuntimeError)
    assert "synthetic" not in str(outcome)


async def _capture_connectivity_error(check: Any, probe: AsyncMock) -> BaseException | None:
    try:
        await check(probe)
    except BaseException as exc:
        return exc
    return None


def test_guard_does_not_depend_on_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("OPENSANDBOX", "TEST_DB_HOST"):
        monkeypatch.setenv(name, "1")
    with socket.socket() as sock, pytest.raises(safety.TestNetworkBlockedError):
        sock.connect(("192.0.2.1", 443))


def test_sandbox_host_resolving_to_public_address_is_rejected() -> None:
    answer = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 5435))]
    with (
        patch("socket.getaddrinfo", return_value=answer),
        pytest.raises(safety.UnsafeTestTargetError),
    ):
        safety.approve_destination("host.docker.internal", 5435)


# --- OS レベルの隔離 ----------------------------------------------------------


@pytest.mark.parametrize("interfaces", [{"lo", "eth0"}, {"lo", "tailscale0"}, {"eth0"}, set()])
def test_missing_os_isolation_is_blocked(interfaces: set[str]) -> None:
    with (
        patch.object(safety, "active_interfaces", return_value=interfaces),
        pytest.raises(safety.UnsafeTestTargetError, match="BLOCKED"),
    ):
        safety.require_os_network_isolation()


def test_unverifiable_os_isolation_is_blocked() -> None:
    with (
        patch.object(safety, "active_interfaces", side_effect=OSError("unsupported")),
        pytest.raises(safety.UnsafeTestTargetError, match="BLOCKED"),
    ):
        safety.require_os_network_isolation()


def test_loopback_only_namespace_is_accepted() -> None:
    with patch.object(safety, "active_interfaces", return_value={"lo"}):
        safety.require_os_network_isolation()


def test_active_interfaces_reads_the_kernel_state() -> None:
    assert "lo" in safety.active_interfaces()


# --- 製品 Adapter を直接使った場合も本番へ届かない ----------------------------


@pytest.mark.asyncio
async def test_product_adapters_cannot_reach_external_backends() -> None:
    import asyncpg
    from neo4j import AsyncGraphDatabase
    from redis.asyncio import from_url

    from supabase import create_async_client

    with pytest.raises(safety.TestNetworkBlockedError):
        await asyncpg.connect(
            host="db.production.invalid", user="u", password=FAKE_SECRET, database="d"
        )

    async def neo4j() -> None:
        async with AsyncGraphDatabase.driver(
            "bolt://graph.production.invalid:7687",
            auth=("u", os.getenv("TEST_NEO4J_PASSWORD", "test-only")),
        ) as driver:
            await driver.verify_connectivity()

    async def redis() -> None:
        client = from_url("redis://cache.production.invalid:6379/0")
        try:
            await client.ping()
        finally:
            await client.aclose()

    async def supabase() -> None:
        client = await create_async_client("https://example.supabase.co", FAKE_SECRET)
        await client.table("memories").select("id").execute()

    for call in (neo4j, redis, supabase):
        with pytest.raises(Exception) as caught:  # noqa: PT011
            await call()
        assert _caused_by_guard(caught.value), call.__name__
        assert FAKE_SECRET not in str(caught.value)


def _caused_by_guard(error: BaseException | None) -> bool:
    seen: list[BaseException] = []
    while error is not None and error not in seen:
        if isinstance(error, safety.TestNetworkBlockedError):
            return True
        seen.append(error)
        error = error.__cause__ or error.__context__
    return False


# --- 構成の整合 --------------------------------------------------------------


def test_subprocesses_inherit_scrubbed_environment() -> None:
    names = subprocess.run(  # noqa: S603
        [sys.executable, "-c", "import os; print('\\n'.join(os.environ))"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    assert not [n for n in names if n.startswith(("POSTGRES_", "NEO4J_", "SUPABASE_", "PG"))]
    assert os.environ["ENV_FILE"] == "/dev/null"


def test_provisioning_script_writes_the_expected_marker() -> None:
    script = Path(__file__).resolve().parents[2] / "docker/postgres/zz-apply-schema.sh"
    assert safety.DATABASE_MARKER in script.read_text(encoding="utf-8")
