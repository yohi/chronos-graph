"""稼働中のオンラインバックアップと隔離ディレクトリでの復元 (spec §6.7)。"""

from __future__ import annotations

import json
import stat
from pathlib import Path

import pytest

from context_store.config import Settings
from context_store.remote.app import build_remote_app
from context_store.remote.backup import BackupError, backup_sqlite
from context_store.remote.credentials import CredentialRegistry
from context_store.remote.runtime import RemoteRuntime
from context_store.server import ChronosServer
from tests.unit.remote.conftest import (  # noqa: F401 - fixtures
    TOKENS,
    mock_embeddings,
    registry_path,
    remote_settings,
    run_asgi,
    sdk_client,
)

pytestmark = pytest.mark.usefixtures("mock_embeddings")
MARKER = "synthetic backup marker for restore check"


def app_for(settings: Settings) -> object:
    server = ChronosServer(settings=settings)
    registry = CredentialRegistry(Path(settings.remote_credentials_file))
    return build_remote_app(settings, RemoteRuntime(server, settings), registry)


async def search_contents(url: str, query: str) -> list[str]:
    async with sdk_client(url, TOKENS["cred-b"]) as session:
        result = await session.call_tool("memory_search", {"query": query})
    content = result.content[0]
    assert content.type == "text"
    return [r["content"] for r in json.loads(content.text)["results"]]


@pytest.mark.asyncio
async def test_backup_while_running_restores_in_isolated_dir(
    remote_settings: Settings,  # noqa: F811
    tmp_path: Path,
) -> None:
    restore_dir = tmp_path / "restore"
    restore_dir.mkdir()
    backup_path = restore_dir / "memories.db"
    original_db = Path(remote_settings.sqlite_db_path)

    async with run_asgi(app_for(remote_settings)) as base:
        async with sdk_client(f"{base}/mcp", TOKENS["cred-a"]) as session:
            saved = await session.call_tool("memory_save", {"content": MARKER})
            assert not saved.isError
        backup_sqlite(original_db, backup_path)  # サーバー稼働中に取得
        assert MARKER in await search_contents(f"{base}/mcp", MARKER)

    assert stat.S_IMODE(backup_path.stat().st_mode) == 0o600
    restored = remote_settings.model_copy(update={"sqlite_db_path": str(backup_path)})
    async with run_asgi(app_for(restored)) as base:
        assert MARKER in await search_contents(f"{base}/mcp", MARKER)


def test_backup_refuses_existing_destination(tmp_path: Path) -> None:
    import sqlite3

    src = tmp_path / "src.db"
    sqlite3.connect(src).close()
    dest = tmp_path / "dest.db"
    dest.write_bytes(b"keep me")
    with pytest.raises(BackupError):
        backup_sqlite(src, dest)
    assert dest.read_bytes() == b"keep me"


def test_backup_refuses_missing_source(tmp_path: Path) -> None:
    with pytest.raises(BackupError):
        backup_sqlite(tmp_path / "absent.db", tmp_path / "out.db")
    assert not (tmp_path / "out.db").exists()
