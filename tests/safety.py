"""テスト環境の安全境界。

テストが本番の資格情報・データベースへ到達しないことを、独立した 3 層で強制する。

integration テストは、さらに OS レベルの隔離(loopback 以外の経路がないこと)を開始条件とする。
監査フックは Python の外側の通信を止められず、単独では隔離の保証にならないため。

1. 資格情報: ``TEST_*`` だけを読み、製品用の環境変数と ``.env`` は pytest 起動直後に無効化する。
2. 通信: 標準 socket API の wrapper で C resolver 前に宛先を検証し、監査フックでも拒否する。
3. DB: 管理者が付けた使い捨てマーカーと、低権限ロールの両方を確認できた接続だけを使う。

例外メッセージには変数名と理由だけを載せ、接続先や資格情報の値は載せない。
"""

from __future__ import annotations

import asyncio
import errno
import fcntl
import functools
import ipaddress
import os
import re
import socket
import struct
import sys
from collections.abc import Callable, Mapping, MutableMapping
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import SplitResult, unquote, urlsplit

from pydantic import SecretStr

# docker/postgres/zz-apply-schema.sh が管理者権限で COMMENT ON DATABASE として付与する。
DATABASE_MARKER = "chronos-graph:disposable-test-database:v1"

SANDBOX_HOST = "host.docker.internal"
_TEST_DATABASE_NAME = re.compile(r"[a-z0-9_]+_test")
_SOCKET_DIRECTORY = re.compile(r"/[A-Za-z0-9._/-]+")

_TEST_SECRETS = frozenset({"TEST_DB_PASSWORD", "TEST_NEO4J_PASSWORD", "TEST_REDIS_URL"})
_PRODUCT_PREFIXES = ("POSTGRES_", "PG", "NEO4J_", "REDIS_", "SUPABASE_", "DATABASE_URL")

# loopback でも本番へのトンネルがあり得るため、既知の DB ポートは明示的な許可を必要とする。
_DATABASE_PORTS = frozenset({5432, 5433, 5434, 5435, 6379, 6380, 6543, 7473, 7474, 7687, 54322})


class TestBackendNotConfigured(Exception):
    """テスト専用の接続設定がないため、検証を実行できない(NOT_RUN)。"""

    __test__ = False


class UnsafeTestTargetError(Exception):
    """テスト専用と確認できない接続先のため拒否した(BLOCKED)。"""


class TestNetworkBlockedError(RuntimeError):
    """許可していない宛先への通信を、送信前に拒否した。"""

    __test__ = False


def exception_chain_contains(
    exc: BaseException, expected: type[BaseException] | tuple[type[BaseException], ...]
) -> bool:
    pending = [exc]
    visited: set[int] = set()
    while pending:
        current = pending.pop()
        if id(current) in visited:
            continue
        visited.add(id(current))
        if isinstance(current, expected):
            return True
        if isinstance(current, BaseExceptionGroup):
            pending.extend(current.exceptions)
        if current.__cause__ is not None:
            pending.append(current.__cause__)
        if current.__context__ is not None:
            pending.append(current.__context__)
    return False


def is_network_guard_error(exc: BaseException) -> bool:
    """Return whether an exception or its explicit/implicit chain is guard-derived."""
    return exception_chain_contains(exc, TestNetworkBlockedError)


def is_connection_failure(exc: BaseException) -> bool:
    """Recognize transport failures, requiring every grouped attempt to have failed."""
    pending = [exc]
    visited: set[int] = set()
    network_errnos = {
        errno.ECONNREFUSED,
        errno.ETIMEDOUT,
        errno.EHOSTUNREACH,
        errno.ENETUNREACH,
        errno.ECONNRESET,
    }
    while pending:
        current = pending.pop()
        if id(current) in visited:
            continue
        visited.add(id(current))
        if isinstance(current, BaseExceptionGroup):
            return bool(current.exceptions) and all(
                is_connection_failure(error) for error in current.exceptions
            )
        if isinstance(current, TimeoutError):
            return True
        if isinstance(current, OSError) and current.errno in network_errnos:
            return True
        if current.__cause__ is not None:
            pending.append(current.__cause__)
        if current.__context__ is not None:
            pending.append(current.__context__)
    return False


# --- 資格情報の分離 ----------------------------------------------------------


@dataclass(frozen=True)
class TestEnvironment:
    """起動時に取り込んだ ``TEST_*`` 設定。"""

    __test__ = False

    values: Mapping[str, SecretStr]
    reused_credentials: frozenset[str]
    in_sandbox: bool

    def require(self, *names: str) -> None:
        missing = [name for name in names if name not in self.values]
        if missing:
            raise TestBackendNotConfigured(
                f"NOT_RUN: dedicated test settings are missing: {', '.join(missing)}"
            )
        reused = [name for name in names if name in self.reused_credentials]
        if reused:
            raise UnsafeTestTargetError(
                f"BLOCKED: {', '.join(reused)} reuses a credential of the normal environment"
            )

    def get(self, name: str) -> str:
        return self.values[name].get_secret_value()


def _is_product_setting(name: str) -> bool:
    from context_store.config import Settings

    upper = name.upper()
    return upper.startswith(_PRODUCT_PREFIXES) or upper.lower() in Settings.model_fields


def _password_in_url(value: str) -> str | None:
    try:
        password = urlsplit(value).password
    except ValueError:
        return None
    return unquote(password) if password else None


def capture_environment(environ: Mapping[str, str]) -> TestEnvironment:
    """``TEST_*`` を取り込む。製品用の資格情報は使い回しの検出にのみ用い、保持しない。"""
    product_secrets: set[str] = set()
    for name, value in environ.items():
        if value and _is_product_setting(name):
            if name.upper().endswith(("PASSWORD", "KEY")):
                product_secrets.add(value)
            elif name.upper() == "NEO4J_AUTH" and "/" in value:
                _, password = value.split("/", maxsplit=1)
                if password:
                    product_secrets.add(password)
            elif url_password := _password_in_url(value):
                product_secrets.add(url_password)

    values = {k: SecretStr(v) for k, v in environ.items() if k.startswith("TEST_") and v}
    reused = {
        name
        for name in _TEST_SECRETS & values.keys()
        if {
            values[name].get_secret_value(),
            _password_in_url(values[name].get_secret_value()),
        }
        & product_secrets
    }
    return TestEnvironment(values, frozenset(reused), environ.get("OPENSANDBOX") == "1")


def scrub_environment(environ: MutableMapping[str, str]) -> None:
    """製品用の設定とテスト用の秘密値を取り除く(subprocess にも継承させない)。"""
    for name in list(environ):
        if name in _TEST_SECRETS or _is_product_setting(name):
            del environ[name]
    environ["ENV_FILE"] = os.devnull


# --- 接続先の検証 ------------------------------------------------------------


def _without_inner_frames[T](
    loader: Callable[[TestEnvironment], T],
) -> Callable[[TestEnvironment], T]:
    """拒否例外を作り直し、解析途中の値を持つフレームを traceback から切り離す。

    ``pytest --showlocals`` は各フレームのローカル変数を表示するため、伏字の型だけでは
    URL の解析結果などに含まれる資格情報を隠せない。
    """

    @functools.wraps(loader)
    def wrapper(env: TestEnvironment) -> T:
        rejection: Exception
        try:
            return loader(env)
        except (TestBackendNotConfigured, UnsafeTestTargetError) as exc:
            rejection = type(exc)(str(exc))
        raise rejection

    return wrapper


@dataclass(frozen=True)
class PostgresTarget:
    host: str = field(repr=False)
    port: int
    database: str
    user: str = field(repr=False)
    password: SecretStr


@dataclass(frozen=True)
class Neo4jTarget:
    uri: str = field(repr=False)
    host: str = field(repr=False)
    port: int
    user: str = field(repr=False)
    password: SecretStr


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _check_host(host: str | None, env: TestEnvironment, name: str) -> str:
    if host and (_is_loopback(host) or (host == SANDBOX_HOST and env.in_sandbox)):
        return host
    raise UnsafeTestTargetError(f"BLOCKED: {name} is not a local test host")


@_without_inner_frames
def postgres_target(env: TestEnvironment) -> PostgresTarget:
    env.require("TEST_DB_HOST", "TEST_DB_PORT", "TEST_DB_NAME", "TEST_DB_USER", "TEST_DB_PASSWORD")
    host = env.get("TEST_DB_HOST")
    if not _SOCKET_DIRECTORY.fullmatch(host):
        _check_host(host, env, "TEST_DB_HOST")
    port = env.get("TEST_DB_PORT")
    if not re.fullmatch(r"[0-9]{1,5}", port) or not 0 < int(port) < 65536:
        raise UnsafeTestTargetError("BLOCKED: TEST_DB_PORT is not a valid port")
    if not _TEST_DATABASE_NAME.fullmatch(env.get("TEST_DB_NAME")):
        raise UnsafeTestTargetError("BLOCKED: TEST_DB_NAME is not a dedicated *_test database")
    return PostgresTarget(
        host,
        int(port),
        env.get("TEST_DB_NAME"),
        env.get("TEST_DB_USER"),
        env.values["TEST_DB_PASSWORD"],
    )


def _parse_url(env: TestEnvironment, name: str, scheme: str) -> tuple[SplitResult, str, int]:
    """scheme・host・port・query を検証する。元の値は例外にも context にも残さない。"""
    parts: SplitResult | None = None
    port: int | None = None
    try:
        parts = urlsplit(env.get(name))
        port = parts.port
    except ValueError:
        pass
    if parts is None or not port or parts.scheme != scheme or parts.query or parts.fragment:
        raise UnsafeTestTargetError(f"BLOCKED: {name} must be a plain {scheme}://host:port URL")
    return parts, _check_host(parts.hostname, env, name), port


@_without_inner_frames
def neo4j_target(env: TestEnvironment) -> Neo4jTarget:
    """routing(neo4j://)は別ホストへ誘導され得るため、直接接続の bolt:// だけを許可する。"""
    env.require("TEST_NEO4J_URI", "TEST_NEO4J_USER", "TEST_NEO4J_PASSWORD")
    parts, host, port = _parse_url(env, "TEST_NEO4J_URI", "bolt")
    if parts.path or "@" in parts.netloc:
        raise UnsafeTestTargetError("BLOCKED: TEST_NEO4J_URI must not contain userinfo or a path")
    return Neo4jTarget(
        env.get("TEST_NEO4J_URI"),
        host,
        port,
        env.get("TEST_NEO4J_USER"),
        env.values["TEST_NEO4J_PASSWORD"],
    )


@_without_inner_frames
def redis_url(env: TestEnvironment) -> SecretStr:
    env.require("TEST_REDIS_URL")
    parts, _, _ = _parse_url(env, "TEST_REDIS_URL", "redis")
    if not re.fullmatch(r"/[1-9][0-9]?", parts.path):
        raise UnsafeTestTargetError("BLOCKED: TEST_REDIS_URL must select a non-default database")
    return env.values["TEST_REDIS_URL"]


# --- 通信ガード --------------------------------------------------------------

_approved_names: set[str] = set()
_approved_name_addresses: dict[str, set[str]] = {}
_approved_addresses: set[tuple[str, int]] = set()
_approved_sockets: set[str] = set()
_Socket = socket.socket


def approve_destination(host: str, port: int) -> None:
    """検証済みのテスト DB だけを、IP アドレスとポートの組で許可する。"""
    if host.startswith("/"):
        _approved_sockets.add(str(PurePosixPath(host) / f".s.PGSQL.{port}"))
        return
    if _is_loopback(host):
        addresses = {"127.0.0.1", "::1"} if host == "localhost" else {host}
    else:
        _approved_names.add(host)
        addresses = {str(info[4][0]) for info in socket.getaddrinfo(host, port)}
        if not addresses or any(ipaddress.ip_address(a).is_global for a in addresses):
            _approved_names.discard(host)
            _approved_name_addresses.pop(host, None)
            raise UnsafeTestTargetError("BLOCKED: the sandbox host resolved to a public address")
        _approved_name_addresses[host] = addresses
    _approved_addresses.update((_normalize_ip(address), port) for address in addresses)


def _normalize_ip(address: str) -> str:
    ip = ipaddress.ip_address(address)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return str(ip)


def _may_connect(address: Any) -> bool:
    if address is None:  # 接続済み socket への送信
        return True
    if isinstance(address, str | bytes):
        path = PurePosixPath(os.fsdecode(address))
        return not path.name.startswith(".s.PGSQL.") or str(path) in _approved_sockets
    if not isinstance(address, tuple) or len(address) < 2 or not isinstance(address[0], str):
        return False
    host, port = address[0], address[1]
    if host == "localhost":
        host = "127.0.0.1"
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:  # connect() 内部で名前解決される宛先
        return False
    normalized_ip = _normalize_ip(host)
    return (normalized_ip, port) in _approved_addresses or (
        ip.is_loopback and port not in _DATABASE_PORTS
    )


def _may_resolve(host: Any) -> bool:
    if not host:
        return True
    name = os.fsdecode(host) if isinstance(host, bytes | bytearray) else str(host)
    if name == "localhost" or name in _approved_names:
        return True
    try:  # 数値アドレスの解決は通信を伴わない。接続時に改めて検証する。
        ipaddress.ip_address(name.partition("%")[0])
    except ValueError:
        return False
    return True


def _audit(event: str, args: tuple[Any, ...]) -> None:
    if not event.startswith("socket."):
        return
    if event in ("socket.connect", "socket.sendto", "socket.sendmsg"):
        allowed = _may_connect(args[1])
    elif event in ("socket.getaddrinfo", "socket.gethostbyname"):
        allowed = _may_resolve(args[0])
    elif event == "socket.gethostbyaddr":
        # A numeric address may still trigger a reverse DNS query.
        allowed = False
    elif event == "socket.getnameinfo":
        # CPython's audit event omits flags, so a no-lookup mode cannot be verified.
        allowed = False
    else:
        return
    if not allowed:
        raise TestNetworkBlockedError(
            f"BLOCKED: {event} to a destination that is not an approved test host"
        )


def _guard_socket_address(address: Any, family: int) -> Any:
    """検証済みの数値宛先だけを、C 層の socket API に渡す。"""
    if isinstance(address, tuple) and len(address) >= 2 and isinstance(address[0], str):
        host, port = address[:2]
        candidates: set[str] = set()
        if host == "localhost":
            candidates = {"::1"} if family == socket.AF_INET6 else {"127.0.0.1"}
        elif host in _approved_name_addresses:
            candidates = _approved_name_addresses[host]
        if candidates:
            candidates = {
                candidate
                for candidate in candidates
                if ipaddress.ip_address(candidate).version
                == (6 if family == socket.AF_INET6 else 4)
                and _may_connect((candidate, port))
            }
            if not candidates:
                raise TestNetworkBlockedError(
                    "BLOCKED: hostname has no approved address for this socket family"
                )
            address = (sorted(candidates)[0], *address[1:])
    if not _may_connect(address):
        raise TestNetworkBlockedError("BLOCKED: socket destination is not an approved test host")
    return address


def _guard_bind_address(address: Any, family: int) -> Any:
    """Allow wildcard/numeric bind addresses without relaxing outbound checks."""
    if isinstance(address, tuple) and len(address) >= 2 and isinstance(address[0], str):
        host = address[0]
        if host in ("", "0.0.0.0", "::"):  # noqa: S104 - wildcard bind is intentional here
            return address
        if host == "localhost":
            host = "::1" if family == socket.AF_INET6 else "127.0.0.1"
            address = (host, *address[1:])
        else:
            try:
                ipaddress.ip_address(host)
            except ValueError as exc:
                raise TestNetworkBlockedError(
                    "BLOCKED: socket bind hostname is not an approved numeric address"
                ) from exc
        return address
    return _guard_socket_address(address, family)


class _GuardedSocket(_Socket):
    """Validate address arguments before CPython's C resolver is entered."""

    def connect(self, address: Any) -> None:
        return super().connect(_guard_socket_address(address, self.family))

    def connect_ex(self, address: Any) -> int:
        return super().connect_ex(_guard_socket_address(address, self.family))

    def bind(self, address: Any) -> None:
        return super().bind(_guard_bind_address(address, self.family))

    def sendto(self, data: Any, *args: Any) -> int:
        if len(args) == 1:
            args = (_guard_socket_address(args[0], self.family),)
        elif len(args) == 2:
            args = (args[0], _guard_socket_address(args[1], self.family))
        return super().sendto(data, *args)

    def sendmsg(
        self,
        buffers: Any,
        ancdata: Any = (),
        flags: int = 0,
        address: Any = None,
    ) -> int:
        if address is not None:
            address = _guard_socket_address(address, self.family)
        return super().sendmsg(buffers, ancdata, flags, address)


# --- OS レベルの隔離 ----------------------------------------------------------

_SIOCGIFFLAGS = 0x8913
_IFF_UP = 0x1


def active_interfaces() -> set[str]:
    """現在の network namespace で有効な interface をカーネルから取得する(通信しない)。"""
    active = set()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        for _, name in socket.if_nameindex():
            request = struct.pack("16sH14x", name.encode(), 0)
            flags = struct.unpack("16sH14x", fcntl.ioctl(sock, _SIOCGIFFLAGS, request))[1]
            if flags & _IFF_UP:
                active.add(name)
    return active


def require_os_network_isolation() -> None:
    """loopback だけの namespace で動いていることを要求する。

    環境変数による自己申告ではなくカーネルの状態で判定する。この条件が成り立てば、
    subprocess やネイティブ拡張を含むどの経路からも外部へ IP 通信できない。
    """
    try:
        isolated = active_interfaces() == {"lo"}
    except OSError:
        isolated = False
    if not isolated:
        raise UnsafeTestTargetError(
            "BLOCKED: integration tests require a loopback-only network namespace (SPEC.md §18.6)"
        )


# --- 起動処理 ----------------------------------------------------------------

_active: TestEnvironment | None = None


def activate() -> None:
    """安全境界を有効化する。確立できなければ例外を送出し、テストを開始させない。"""
    global _active
    if _active is not None:
        return

    # uvloop は Python の socket を経由せず監査できない。asyncio 標準 loop へ戻す。
    if "uvloop" in sys.modules:
        raise RuntimeError("uvloop was loaded before the test safety boundary")
    sys.modules["uvloop"] = None  # type: ignore[assignment]

    sys.addaudithook(_audit)
    setattr(socket, "socket", _GuardedSocket)  # noqa: B010
    setattr(socket, "SocketType", _GuardedSocket)  # noqa: B010
    try:
        sys.audit("socket.connect", None, ("192.0.2.1", 9))
    except TestNetworkBlockedError:
        pass
    else:
        raise RuntimeError("the test network guard could not be installed")

    environment = capture_environment(os.environ)
    scrub_environment(os.environ)

    from context_store.config import Settings

    Settings.model_config["env_file"] = None
    _active = environment


def active_environment() -> TestEnvironment:
    if _active is None:
        raise RuntimeError("the test safety boundary is not active")
    return _active


# --- 検証済みの接続だけを返す入口 ---------------------------------------------

_IDENTITY_QUERY = """
SELECT current_database()::text AS database,
       shobj_description(d.oid, 'pg_database') AS marker,
       session_user = current_user AS same_role,
       EXISTS (
           SELECT 1 FROM pg_roles r
           WHERE pg_has_role(current_user, r.oid, 'MEMBER')
             AND (r.rolsuper OR r.rolcreaterole OR r.rolcreatedb OR r.rolreplication
                  OR r.rolbypassrls OR starts_with(r.rolname::text, 'pg_'))
       ) AS elevated,
       pg_has_role(current_user, d.datdba, 'MEMBER') AS owns_database,
       EXISTS (
           SELECT 1 FROM pg_database o
           WHERE o.oid <> d.oid AND o.datallowconn
             AND has_database_privilege(o.oid, 'CONNECT')
       ) AS reaches_other_databases
FROM pg_database d
WHERE d.datname = current_database()
"""


async def verify_disposable_database(conn: Any) -> None:
    """読取りだけで、使い捨てテスト DB かつ低権限ロールであることを確認する。

    マーカーは DB 所有者しか付けられない。テスト用ロールが所有者でないことも確認するため、
    テスト側の処理でマーカーを自作して通過することはできない。
    """
    row = await conn.fetchrow(_IDENTITY_QUERY)
    verified = (
        row is not None
        and _TEST_DATABASE_NAME.fullmatch(row["database"]) is not None
        and row["marker"] == DATABASE_MARKER
        and row["same_role"] is True
        and row["elevated"] is False
        and row["owns_database"] is False
        and row["reaches_other_databases"] is False
    )
    if not verified:
        raise UnsafeTestTargetError(
            "BLOCKED: the database is not a marked disposable test database "
            "accessed by a restricted test role"
        )


async def truncate_memories(conn: Any) -> None:
    """唯一の破壊的 Fixture 処理。同じ接続で識別を確認した直後にだけ実行する。"""
    await verify_disposable_database(conn)
    await conn.execute("TRUNCATE TABLE memories")


async def open_postgres_pool(env: TestEnvironment) -> Any:
    import asyncpg

    target = postgres_target(env)
    approve_destination(target.host, target.port)
    # ドライバの例外は接続情報を含み得るため、型名だけを残して連鎖を断つ。
    try:
        return await asyncpg.create_pool(
            host=target.host,
            port=target.port,
            database=target.database,
            user=target.user,
            password=target.password.get_secret_value(),
            min_size=1,
            max_size=5,
            init=verify_disposable_database,
        )
    except UnsafeTestTargetError as exc:
        reason = str(exc)
    except Exception as exc:  # noqa: BLE001
        reason = f"BLOCKED: the test PostgreSQL connection failed ({type(exc).__name__})"
    raise UnsafeTestTargetError(reason)


class ConnectivityProbe:
    """疎通確認だけを公開する。識別できない Neo4j / Redis へ書き込む手段を渡さない。"""

    def __init__(self, ping: Any, close: Any) -> None:
        self._ping = ping
        self._close = close

    async def ping(self) -> None:
        await self._ping()

    async def aclose(self) -> None:
        await self._close()


def open_neo4j_probe(env: TestEnvironment) -> ConnectivityProbe:
    from neo4j import AsyncGraphDatabase

    target = neo4j_target(env)
    approve_destination(target.host, target.port)
    driver = AsyncGraphDatabase.driver(
        target.uri, auth=(target.user, target.password.get_secret_value())
    )
    return ConnectivityProbe(driver.verify_connectivity, driver.close)


def open_redis_probe(env: TestEnvironment) -> ConnectivityProbe:
    import redis.asyncio as redis_asyncio
    from redis.asyncio.connection import Connection as RedisAsyncConnection

    url = redis_url(env)
    _, host, port = _parse_url(env, "TEST_REDIS_URL", "redis")
    approve_destination(host, port)

    class CandidateConnection(RedisAsyncConnection):
        async def _connect(self) -> None:
            candidates = await asyncio.get_running_loop().getaddrinfo(
                self.host,
                self.port,
                type=socket.SOCK_STREAM,
            )
            failures: list[Exception] = []
            for family, _, _, _, address in candidates:
                try:
                    async with asyncio.timeout(self.socket_connect_timeout):
                        reader, writer = await asyncio.open_connection(
                            host=address[0],
                            port=address[1],
                            family=family,
                        )
                except Exception as exc:
                    failures.append(exc)
                    continue

                self._reader = reader
                self._writer = writer
                sock = writer.transport.get_extra_info("socket")
                if sock:
                    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                return
            if not failures:
                raise RuntimeError("Redis resolver returned no connection candidates")
            raise ExceptionGroup("Redis connection candidates failed", failures)

    client = redis_asyncio.from_url(
        url.get_secret_value(),
        connection_class=CandidateConnection,
    )
    return ConnectivityProbe(client.ping, client.aclose)
