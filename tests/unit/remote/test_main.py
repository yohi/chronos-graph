"""context-store-remote エントリーポイントのテスト。"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from context_store.remote import __main__ as remote_main
from context_store.remote.credentials import hash_token
from tests.unit.remote.conftest import registry_document, write_registry

REPO_ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, registry_path: Path) -> dict[str, str]:
    model = tmp_path / "model"
    model.mkdir()
    for name in ("modules.json", "config.json"):
        (model / name).write_text("{}")
    (model / "chronos-model.json").write_text(
        json.dumps({"repo_id": "r", "revision": "rev1", "dimension": 768})
    )
    values = {
        "REMOTE_ENABLED": "true",
        "STORAGE_BACKEND": "sqlite",
        "SQLITE_DB_PATH": str(tmp_path / "db.sqlite"),
        "CACHE_BACKEND": "inmemory",
        "EMBEDDING_PROVIDER": "local-model",
        "LOCAL_MODEL_NAME": str(model),
        "EMBEDDING_DIMENSION": "768",
        "REMOTE_MODEL_REVISION": "rev1",
        "REMOTE_ALLOWED_HOSTS": "127.0.0.1:*",
        "REMOTE_CREDENTIALS_FILE": str(registry_path),
    }
    monkeypatch.delenv("HF_HUB_OFFLINE", raising=False)
    monkeypatch.delenv("TRANSFORMERS_OFFLINE", raising=False)
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    return values


@pytest.fixture(autouse=True)
def _no_global_log_install() -> Any:
    """serve 経路の root ロガー置き換えをテスト間に漏らさない。"""
    with patch.object(remote_main, "install_remote_logging") as installer:
        yield installer


def run_main(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, str, str]:
    code = remote_main.main(argv)
    out, err = capsys.readouterr()
    return code, out, err


def test_refuses_when_disabled(
    env: dict[str, str], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("REMOTE_ENABLED")
    with patch.object(remote_main, "_serve") as serve:
        code, _, err = run_main([], capsys)
    assert code == 2
    assert "REMOTE_ENABLED" in err
    serve.assert_not_called()


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("STORAGE_BACKEND", "postgres"),
        ("CACHE_BACKEND", "redis"),
        ("EMBEDDING_PROVIDER", "openai"),
        ("LOG_LEVEL", "DEBUG"),
        ("HF_HUB_OFFLINE", "0"),
        ("TRANSFORMERS_OFFLINE", "false"),
        ("REMOTE_ALLOWED_HOSTS", ""),
    ],
)
def test_refuses_invalid_configuration(
    env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    key: str,
    value: str,
) -> None:
    monkeypatch.setenv(key, value)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setenv("POSTGRES_PASSWORD", "x")
    with patch.object(remote_main, "_serve") as serve:
        code, _, err = run_main(["serve"], capsys)
    assert code == 2
    assert err.startswith("context-store-remote: ")
    serve.assert_not_called()


def test_refuses_invalid_registry(
    env: dict[str, str], registry_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_registry(registry_path, "{")
    with patch.object(remote_main, "_serve") as serve:
        code, _, err = run_main([], capsys)
    assert code == 2 and "malformed" in err
    serve.assert_not_called()


def test_refuses_single_file_mount(env: dict[str, str], capsys: pytest.CaptureFixture[str]) -> None:
    with (
        patch.object(remote_main, "is_mount_point", return_value=True),
        patch.object(remote_main, "_serve") as serve,
    ):
        code, _, err = run_main([], capsys)
    assert code == 2 and "directory mount" in err
    serve.assert_not_called()


def test_offline_enforced_before_serve(
    env: dict[str, str], capsys: pytest.CaptureFixture[str]
) -> None:
    seen: dict[str, Any] = {}

    def fake_serve(settings: Any) -> bool:
        seen["hf"] = os.environ.get("HF_HUB_OFFLINE")
        seen["tf"] = os.environ.get("TRANSFORMERS_OFFLINE")
        seen["port"] = settings.remote_port
        return True

    with patch.object(remote_main, "_serve", side_effect=fake_serve):
        code, _, _ = run_main([], capsys)
    assert code == 0
    assert seen == {"hf": "1", "tf": "1", "port": 8765}


def test_entry_module_imports_no_model_libraries() -> None:
    code = (
        "import context_store.remote.__main__, sys; "
        "print(any(m in sys.modules for m in "
        "('sentence_transformers', 'transformers', 'huggingface_hub', 'torch')))"
    )
    out = subprocess.run(  # noqa: S603
        [sys.executable, "-I", "-c", code],
        capture_output=True,
        text=True,
        check=True,
        cwd=REPO_ROOT,
        env={"PATH": os.environ.get("PATH", "")},
    ).stdout.strip()
    assert out == "False"


def test_uvicorn_config(env: dict[str, str]) -> None:
    from context_store.config import Settings

    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    with (
        patch("uvicorn.Server") as server_cls,
        patch("context_store.remote.app.build_remote_app", return_value=MagicMock()),
    ):
        remote_main._serve(settings)
    config = server_cls.call_args.args[0]
    assert config.proxy_headers is False
    assert config.server_header is False
    assert config.access_log is False
    assert config.timeout_graceful_shutdown == 32
    assert (config.host, config.port) == ("127.0.0.1", 8765)
    server_cls.return_value.run.assert_called_once()


@pytest.mark.parametrize(("started", "expected"), [(False, 2), (True, 0)])
def test_serve_exit_code_reflects_startup(
    env: dict[str, str], capsys: pytest.CaptureFixture[str], started: bool, expected: int
) -> None:
    """lifespan 起動失敗では Server.run() が正常に戻るため、started で判定する。"""
    with (
        patch("uvicorn.Server") as server_cls,
        patch("context_store.remote.app.build_remote_app", return_value=MagicMock()),
    ):
        server_cls.return_value.started = started
        code, _, err = run_main(["serve"], capsys)
    assert code == expected
    assert ("server failed to start" in err) is (not started)


def test_credential_generate_prints_token_and_hash_only(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    code, out, _ = run_main(["credential-generate"], capsys)
    assert code == 0
    lines = dict(line.split(": ", 1) for line in out.strip().splitlines())
    assert lines["token"].startswith("cgr_")
    assert lines["sha256"] == hash_token(lines["token"])
    assert list(tmp_path.iterdir()) == []


def test_credential_hash_reads_stdin(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO("cgr_example\n"))
    code, out, _ = run_main(["credential-hash"], capsys)
    assert code == 0 and out.strip() == hash_token("cgr_example")


def test_registry_document_fixture_is_valid() -> None:
    assert registry_document()["version"] == 1


def test_serve_installs_log_boundary_before_serve(
    env: dict[str, str], capsys: pytest.CaptureFixture[str]
) -> None:
    order: list[str] = []
    with (
        patch.object(
            remote_main, "install_remote_logging", side_effect=lambda level: order.append(level)
        ),
        patch.object(
            remote_main, "_check_registry", side_effect=lambda p: order.append("registry")
        ),
        patch.object(remote_main, "_serve", side_effect=lambda s: order.append("serve") or True),
    ):
        code, _, _ = run_main([], capsys)
    assert code == 0
    assert order == ["INFO", "registry", "serve"]


def test_backup_command_writes_consistent_copy(
    env: dict[str, str], capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    import sqlite3

    src = Path(env["SQLITE_DB_PATH"])
    with sqlite3.connect(src) as conn:
        conn.execute("CREATE TABLE t (v TEXT)")
        conn.execute("INSERT INTO t VALUES ('kept')")
    out = tmp_path / "backup.db"
    code, stdout, err = run_main(["backup", "--output", str(out)], capsys)
    assert code == 0, err
    with sqlite3.connect(out) as conn:
        assert conn.execute("SELECT v FROM t").fetchall() == [("kept",)]
    assert str(src) not in stdout + err


def test_backup_command_refuses_existing_output(
    env: dict[str, str], capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    import sqlite3

    sqlite3.connect(env["SQLITE_DB_PATH"]).close()
    out = tmp_path / "exists.db"
    out.write_bytes(b"keep")
    code, _, err = run_main(["backup", "--output", str(out)], capsys)
    assert code == 2
    assert "destination already exists" in err
    assert str(out) not in err
    assert out.read_bytes() == b"keep"


def test_backup_command_expands_home_in_source_path(
    env: dict[str, str],
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sqlite3

    home = tmp_path / "home"
    (home / ".context-store").mkdir(parents=True)
    with sqlite3.connect(home / ".context-store" / "memories.db") as conn:
        conn.execute("CREATE TABLE t (v TEXT)")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("SQLITE_DB_PATH", "~/.context-store/memories.db")
    out = tmp_path / "home-backup.db"
    code, _, err = run_main(["backup", "--output", str(out)], capsys)
    assert code == 0, err
    assert out.is_file()
