"""``context-store-remote`` entry point (Issue #386).

Only the standard library, configuration and credential helpers are imported
at module level. Anything that can load model libraries is imported lazily
after the offline environment has been enforced.
"""

from __future__ import annotations

import argparse
import asyncio
import math
import os
import sys
from pathlib import Path

from pydantic import ValidationError

from context_store.config import Settings
from context_store.remote.backup import BackupError, backup_sqlite
from context_store.remote.credentials import (
    CredentialRegistry,
    RegistryStatus,
    generate_token,
    hash_token,
    is_mount_point,
)
from context_store.remote.logging import install_remote_logging
from context_store.remote.startup_checks import (
    RemoteConfigError,
    enforce_offline_env,
    validate_remote_settings,
)

PROG = "context-store-remote"


def _fail(message: str) -> int:
    sys.stderr.write(f"{PROG}: {message}\n")
    return 2


def _serve(settings: Settings) -> bool:
    """Run the server; return False when it never finished starting up."""
    import uvicorn

    from context_store.remote.app import build_remote_app
    from context_store.remote.limits import shutdown_budget
    from context_store.remote.runtime import RemoteRuntime
    from context_store.server import ChronosServer

    runtime = RemoteRuntime(ChronosServer(settings=settings), settings)
    registry = CredentialRegistry(Path(settings.remote_credentials_file))
    app = build_remote_app(settings, runtime, registry)
    config = uvicorn.Config(
        app,
        host=settings.remote_host,
        port=settings.remote_port,
        lifespan="on",
        proxy_headers=False,
        server_header=False,
        access_log=False,
        log_config=None,
        timeout_graceful_shutdown=math.ceil(shutdown_budget(settings).uvicorn_graceful),
    )
    server = uvicorn.Server(config)
    server.run()
    # Server.run() returns normally when the lifespan startup fails (only
    # uvicorn.run() turns that into a non-zero exit), so check it here.
    return bool(server.started)


def _check_registry(path: Path) -> None:
    status = asyncio.run(CredentialRegistry(path).refresh())
    if status is not RegistryStatus.VALID:
        raise RemoteConfigError(f"credential registry is not valid ({status.value})")
    if is_mount_point(path):
        raise RemoteConfigError("credential registry must be inside a directory mount")


def _cmd_serve() -> int:
    try:
        enforce_offline_env(os.environ)
        settings = Settings(_env_file=None)  # type: ignore[call-arg]
        validate_remote_settings(settings)
        # The log boundary is in place before anything that may log is run or imported.
        install_remote_logging(settings.log_level)
        _check_registry(Path(settings.remote_credentials_file))
    except RemoteConfigError as e:
        return _fail(str(e))
    except ValidationError:
        return _fail("invalid configuration")
    if not _serve(settings):
        return _fail("server failed to start")
    return 0


def _cmd_backup(output: Path) -> int:
    try:
        settings = Settings(_env_file=None)  # type: ignore[call-arg]
        backup_sqlite(Path(settings.sqlite_db_path).expanduser(), output)
    except ValidationError:
        return _fail("invalid configuration")
    except BackupError as e:
        return _fail(str(e))
    sys.stdout.write("backup complete\n")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog=PROG, description="ChronosGraph remote MCP server")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("serve", help="run the remote MCP server (default)")
    sub.add_parser("credential-generate", help="print a new token and its SHA-256 once")
    sub.add_parser("credential-hash", help="read a token from stdin and print its SHA-256")
    backup = sub.add_parser("backup", help="write a consistent online copy of the SQLite database")
    backup.add_argument("--output", required=True, type=Path, help="new file to create")
    args = parser.parse_args(argv)

    if args.command == "credential-generate":
        token = generate_token()
        sys.stdout.write(f"token: {token}\nsha256: {hash_token(token)}\n")
        return 0
    if args.command == "backup":
        return _cmd_backup(args.output)
    if args.command == "credential-hash":
        sys.stdout.write(hash_token(sys.stdin.readline().strip()) + "\n")
        return 0
    return _cmd_serve()


if __name__ == "__main__":
    sys.exit(main())
