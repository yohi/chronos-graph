"""The lifecycle cleanup lock belongs next to the data, not in the working directory."""

from pathlib import Path
from unittest.mock import patch

import filelock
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


async def _assert_cleanup_locks(db_path: Path, workdir: Path, expected_lock: Path) -> None:
    """Run a real cleanup and inspect the lock while it is held.

    Some platforms delete the lock file on release, so nothing about the file
    can be checked afterwards.
    """
    with patch(
        "context_store.embedding.create_embedding_provider",
        return_value=make_mock_embedding_provider(dim=16),
    ):
        orchestrator = await create_orchestrator(_settings(sqlite_db_path=str(db_path)))
    try:
        manager = orchestrator._lifecycle_manager
        run_inner = manager._run_cleanup_inner
        inspected = []

        async def inspect_while_held(*args, **kwargs):
            assert list(workdir.iterdir()) == [], "lock created in the working directory"
            contender = filelock.FileLock(str(expected_lock))
            with pytest.raises(filelock.Timeout):
                contender.acquire(timeout=0)
            inspected.append(True)
            return await run_inner(*args, **kwargs)

        manager._run_cleanup_inner = inspect_while_held
        await manager.run_cleanup()
        assert inspected, "cleanup never ran under the lock"
    finally:
        await orchestrator.dispose()


def _prepare(tmp_path: Path, monkeypatch) -> tuple[Path, Path]:
    workdir = tmp_path / "project"
    workdir.mkdir()
    monkeypatch.chdir(workdir)
    db_path = tmp_path / "data" / "memories.db"
    db_path.parent.mkdir()
    return db_path, workdir


@pytest.mark.asyncio
async def test_cleanup_locks_next_to_the_database_not_in_the_working_directory(
    tmp_path: Path, monkeypatch
) -> None:
    db_path, workdir = _prepare(tmp_path, monkeypatch)

    await _assert_cleanup_locks(db_path, workdir, Path(f"{db_path}.lifecycle.lock"))


@pytest.mark.parametrize(
    ("wrong_lock_path", "failure"),
    [
        (".lifecycle.lock", AssertionError),  # relative to the working directory
        ("../data/other.lock", pytest.fail.Exception),  # beside the database, wrong name
    ],
)
@pytest.mark.asyncio
async def test_lock_path_check_rejects_a_wrong_path(
    tmp_path: Path, monkeypatch, wrong_lock_path: str, failure: type[BaseException]
) -> None:
    db_path, workdir = _prepare(tmp_path, monkeypatch)

    with patch("context_store.orchestrator._lifecycle_lock_path", return_value=wrong_lock_path):
        with pytest.raises(failure):
            await _assert_cleanup_locks(db_path, workdir, Path(f"{db_path}.lifecycle.lock"))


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
