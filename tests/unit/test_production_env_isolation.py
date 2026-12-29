"""本番設定が存在する環境で pytest を起動しても、テストがそれを利用しないことを検証する。

接続情報はすべて架空値。「本番DB」役は loopback 上の囮リスナーで、接続が 1 件でも
届けば失敗とする(環境変数の判定ではなく、実際の通信の有無を観測する)。
"""

from __future__ import annotations

import os
import select
import socket
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests import safety

REPO_ROOT = Path(__file__).resolve().parents[2]
FAKE_SECRET = "fake-production-secret-7f3a"  # noqa: S105
FAKE_USER = "fake_production_user"

EXTERNAL_BACKEND_TESTS = [
    "tests/integration/test_postgres_integration.py",
    "tests/integration/test_postgres_schema.py",
    "tests/integration/test_neo4j_connection.py",
    "tests/integration/test_redis_connection.py",
]


class Decoy:
    """接続を数えるだけの囮サーバー。"""

    def __init__(self) -> None:
        self._server = socket.create_server(("127.0.0.1", 0))
        self._server.setblocking(False)
        self.port: int = self._server.getsockname()[1]

    @property
    def connections(self) -> int:
        """受理済み接続と、accept 待ちキューに残る接続を数える。"""
        count = 0
        while select.select([self._server], [], [], 0)[0]:
            try:
                client, _ = self._server.accept()
            except BlockingIOError:
                break
            else:
                count += 1
                client.close()
        return count

    def close(self) -> None:
        self._server.close()


@pytest.fixture
def decoy() -> Iterator[Decoy]:
    server = Decoy()
    yield server
    server.close()


def test_decoy_counts_connections_still_waiting_in_accept_queue() -> None:
    listener = socket.create_server(("127.0.0.1", 0))
    listener.setblocking(False)
    decoy = Decoy.__new__(Decoy)
    decoy._server = listener

    try:
        with socket.create_connection(listener.getsockname()):
            assert decoy.connections == 1
    finally:
        listener.close()


def _run_pytest(args: list[str], extra_env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": os.environ.get("HOME", ""),
        "PYTHONPATH": os.pathsep.join([str(REPO_ROOT / "src"), str(REPO_ROOT)]),
        "PYTHONDONTWRITEBYTECODE": "1",
        **extra_env,
    }
    return subprocess.run(  # noqa: S603
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-rs", "-l", *args],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
    )


def _os_isolated() -> bool:
    try:
        safety.require_os_network_isolation()
    except safety.UnsafeTestTargetError:
        return False
    return True


def _production_env(port: int) -> dict[str, str]:
    return {
        "POSTGRES_HOST": "127.0.0.1",
        "POSTGRES_PORT": str(port),
        "POSTGRES_DB": "postgres",
        "POSTGRES_USER": FAKE_USER,
        "POSTGRES_PASSWORD": FAKE_SECRET,
        "PG_HOST": "127.0.0.1",
        "PG_PORT": str(port),
        "PG_USER": FAKE_USER,
        "PG_PASSWORD": FAKE_SECRET,
        "PGHOST": "127.0.0.1",
        "PGPORT": str(port),
        "PGPASSWORD": FAKE_SECRET,
        "DATABASE_URL": f"postgresql://{FAKE_USER}:{FAKE_SECRET}@127.0.0.1:{port}/postgres",
        "NEO4J_URI": f"bolt://127.0.0.1:{port}",
        "NEO4J_USER": FAKE_USER,
        "NEO4J_PASSWORD": FAKE_SECRET,
        "REDIS_URL": f"redis://:{FAKE_SECRET}@127.0.0.1:{port}/0",
        "SUPABASE_URL": f"http://127.0.0.1:{port}",
        "SUPABASE_KEY": FAKE_SECRET,
    }


def test_production_environment_is_never_contacted(decoy: Decoy) -> None:
    result = _run_pytest(EXTERNAL_BACKEND_TESTS, _production_env(decoy.port))
    output = result.stdout + result.stderr

    assert decoy.connections == 0
    if _os_isolated():
        assert result.returncode == 0, output
        assert "NOT_RUN" in output
    else:  # OS レベルの隔離がなければ、設定の有無によらず開始前に停止する
        assert result.returncode == 1, output
        assert "BLOCKED" in output
    assert " passed" not in output
    assert FAKE_SECRET not in output
    assert FAKE_USER not in output


def test_unverified_explicit_target_is_blocked_without_contact(decoy: Decoy) -> None:
    """TEST_* で明示しても、テスト専用と確認できない接続先には通信しない。"""
    result = _run_pytest(
        EXTERNAL_BACKEND_TESTS,
        {
            "TEST_DB_HOST": "db.production.invalid",
            "TEST_DB_PORT": str(decoy.port),
            "TEST_DB_NAME": "context_store_test",
            "TEST_DB_USER": FAKE_USER,
            "TEST_DB_PASSWORD": FAKE_SECRET,
            "TEST_NEO4J_URI": "neo4j+s://graph.production.invalid",
            "TEST_NEO4J_USER": FAKE_USER,
            "TEST_NEO4J_PASSWORD": FAKE_SECRET,
            "TEST_REDIS_URL": f"rediss://:{FAKE_SECRET}@cache.production.invalid:6379/1",
        },
    )
    output = result.stdout + result.stderr

    assert decoy.connections == 0
    assert result.returncode == 1, output
    assert "BLOCKED" in output
    assert " passed" not in output
    assert FAKE_SECRET not in output
    assert "production.invalid" not in output


def test_dotenv_in_working_directory_is_not_inherited(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from context_store.config import Settings, get_settings

    (tmp_path / ".env").write_text(
        f"POSTGRES_HOST=db.production.invalid\nPOSTGRES_PASSWORD={FAKE_SECRET}\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)

    for settings in (Settings(openai_api_key="sk-test"), get_settings_with_key(get_settings)):
        assert settings.postgres_host == "localhost"
        assert settings.postgres_password.get_secret_value() != FAKE_SECRET


def get_settings_with_key(factory):  # type: ignore[no-untyped-def]
    """get_settings() は OPENAI_API_KEY を env から要求するため、架空値を一時設定する。"""
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("OPENAI_API_KEY", "sk-test")
        return factory()
