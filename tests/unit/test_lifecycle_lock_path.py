"""The lifecycle cleanup lock belongs next to the data, not in the working directory."""

from pathlib import Path
from unittest.mock import patch

import pytest
from pydantic import SecretStr

from context_store.config import Settings
from context_store.orchestrator import _lifecycle_lock_path, create_orchestrator
from tests.conftest import make_mock_embedding_provider


def _settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "storage_backend": "sqlite",
        "embedding_provider": "openai",
        "openai_api_key": SecretStr("test-key"),
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_cleanup_locks_next_to_the_database_not_in_the_working_directory(
    tmp_path: Path, monkeypatch
) -> None:
    workdir = tmp_path / "project"
    workdir.mkdir()
    monkeypatch.chdir(workdir)
    db_path = tmp_path / "data" / "memories.db"
    db_path.parent.mkdir()

    with patch(
        "context_store.embedding.create_embedding_provider",
        return_value=make_mock_embedding_provider(dim=16),
    ):
        orchestrator = await create_orchestrator(_settings(sqlite_db_path=str(db_path)))
    try:
        await orchestrator._lifecycle_manager.run_cleanup()
    finally:
        await orchestrator.dispose()

    assert list(workdir.iterdir()) == []
    assert (db_path.parent / "memories.db.lifecycle.lock").exists()


def test_backends_without_a_database_file_lock_in_the_data_directory(tmp_path: Path) -> None:
    settings = _settings(
        storage_backend="postgres",
        postgres_password=SecretStr("test-password"),
        sqlite_db_path=str(tmp_path / "memories.db"),
    )

    assert _lifecycle_lock_path(settings) == str(tmp_path / "lifecycle.lock")


def test_in_memory_database_locks_in_the_default_data_directory() -> None:
    settings = _settings(sqlite_db_path=":memory:")

    assert _lifecycle_lock_path(settings) == str(
        Path("~/.context-store/lifecycle.lock").expanduser()
    )
