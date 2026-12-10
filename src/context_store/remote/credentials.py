"""File-backed credential registry and Bearer token verifier.

The registry file holds SHA-256 hashes of static scoped tokens. A single
``CredentialRegistry.refresh()`` path is shared by startup, authentication and
readiness so that all three always observe the same state.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import stat
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from mcp.server.auth.provider import AccessToken

from context_store.utils.project_normalizer import normalize_project_name

logger = logging.getLogger(__name__)

REMOTE_TOOLS: frozenset[str] = frozenset({"memory_save", "memory_search"})
PROJECT_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_HASH_PATTERN = re.compile(r"^[0-9a-f]{64}$")
REDACTED_TOKEN = "<redacted>"  # noqa: S105 - placeholder, never a real token
_REQUIRED_FIELDS = frozenset(
    {"id", "principal", "token_sha256", "project", "tools", "expires_at", "revoked"}
)


class RegistryStatus(StrEnum):
    VALID = "valid"
    MISSING = "missing"
    UNREADABLE = "unreadable"
    INSECURE_PERMISSIONS = "insecure_permissions"
    MALFORMED = "malformed"
    INVALID_SCHEMA = "invalid_schema"


@dataclass(frozen=True)
class Credential:
    id: str
    principal: str
    token_sha256: str
    project: str
    tools: frozenset[str]
    expires_at: datetime
    revoked: bool


class _SchemaError(Exception):
    """Raised for registry content errors; the message is never logged."""


def hash_token(token: str) -> str:
    """Return the hex SHA-256 digest of a token."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def generate_token() -> str:
    """Return a new random static token (32 random bytes, base64url)."""
    return "cgr_" + secrets.token_urlsafe(32)


def utcnow() -> datetime:
    return datetime.now(UTC)


def is_mount_point(path: Path, mountinfo: Path = Path("/proc/self/mountinfo")) -> bool:
    """Return True when ``path`` itself is a mount point (e.g. a single-file bind mount)."""
    try:
        lines = mountinfo.read_text().splitlines()
    except OSError:
        return False
    target = os.path.abspath(path)
    for line in lines:
        fields = line.split()
        if len(fields) < 5:
            continue
        mount_point = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), fields[4])
        if mount_point == target:
            return True
    return False


def _parse_credential(raw: Any, projects: frozenset[str]) -> Credential:
    if not isinstance(raw, dict) or set(raw) != _REQUIRED_FIELDS:
        raise _SchemaError("credential fields")
    cid, principal, digest = raw["id"], raw["principal"], raw["token_sha256"]
    project, tools, expires, revoked = (
        raw["project"],
        raw["tools"],
        raw["expires_at"],
        raw["revoked"],
    )
    if not (isinstance(cid, str) and cid and isinstance(principal, str) and principal):
        raise _SchemaError("id/principal")
    if not (isinstance(digest, str) and _HASH_PATTERN.match(digest)):
        raise _SchemaError("hash")
    if not (
        isinstance(project, str)
        and PROJECT_PATTERN.match(project)
        and normalize_project_name(project) == project
        and project in projects
    ):
        raise _SchemaError("project")
    if not (
        isinstance(tools, list)
        and tools
        and all(isinstance(t, str) for t in tools)
        and set(tools) <= REMOTE_TOOLS
    ):
        raise _SchemaError("tools")
    if not isinstance(revoked, bool) or not isinstance(expires, str):
        raise _SchemaError("revoked/expires_at")
    try:
        expires_at = datetime.fromisoformat(expires)
    except ValueError as e:
        raise _SchemaError("expires_at") from e
    if expires_at.tzinfo is None:
        raise _SchemaError("expires_at timezone")
    return Credential(cid, principal, digest, project, frozenset(tools), expires_at, revoked)


def _parse_registry(text: str) -> dict[str, Credential]:
    doc = json.loads(text)  # json.JSONDecodeError -> MALFORMED
    if not isinstance(doc, dict) or doc.get("version") != 1:
        raise _SchemaError("version")
    projects_raw, creds_raw = doc.get("projects"), doc.get("credentials")
    if not isinstance(projects_raw, list) or not isinstance(creds_raw, list):
        raise _SchemaError("structure")
    projects = frozenset(p for p in projects_raw if isinstance(p, str))
    by_hash: dict[str, Credential] = {}
    ids: set[str] = set()
    for raw in creds_raw:
        credential = _parse_credential(raw, projects)
        if credential.id in ids or credential.token_sha256 in by_hash:
            raise _SchemaError("duplicate")
        ids.add(credential.id)
        by_hash[credential.token_sha256] = credential
    return by_hash


class CredentialRegistry:
    """Single source of truth for the credential registry state."""

    def __init__(self, path: Path, runtime_uid: int | None = None) -> None:
        self._path = path
        self._runtime_uid = os.getuid() if runtime_uid is None else runtime_uid
        self._lock = asyncio.Lock()
        self._signature: tuple[int, int, int] | None = None
        self._content_status = RegistryStatus.MISSING
        self._snapshot: dict[str, Credential] = {}
        self._status = RegistryStatus.MISSING

    @property
    def status(self) -> RegistryStatus:
        return self._status

    def _permissions_ok(self, st: os.stat_result) -> bool:
        if st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            return False
        if st.st_uid not in (0, self._runtime_uid):
            return False
        try:
            dir_st = os.stat(self._path.parent)
        except OSError:
            return False
        return not dir_st.st_mode & stat.S_IWOTH

    async def refresh(self) -> RegistryStatus:
        """Re-validate permissions every call and reload content when it changed."""
        async with self._lock:
            status = self._refresh_locked()
            if status is not self._status:
                # Only the fixed RegistryStatus code is logged, never registry content.
                logger.warning("registry status changed: %s", status.value)
            self._status = status
            return status

    def _refresh_locked(self) -> RegistryStatus:
        # The file is opened on every call so that a registry that became
        # unreadable fails closed even when its content signature is unchanged
        # (chmod does not change mtime/size). Permissions, owner and the
        # signature all come from fstat() of the opened file, so the checked
        # file is the file that is read even across an atomic rename.
        try:
            fd = os.open(self._path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
        except FileNotFoundError:
            self._invalidate(RegistryStatus.MISSING)
            return RegistryStatus.MISSING
        except OSError:
            self._invalidate(RegistryStatus.UNREADABLE)
            return RegistryStatus.UNREADABLE
        with open(fd, "rb", closefd=True) as fh:
            try:
                before = os.fstat(fh.fileno())
            except OSError:
                self._invalidate(RegistryStatus.UNREADABLE)
                return RegistryStatus.UNREADABLE
            if not stat.S_ISREG(before.st_mode):
                self._invalidate(RegistryStatus.UNREADABLE)
                return RegistryStatus.UNREADABLE
            # Permissions and owner are checked on every call.
            if not self._permissions_ok(before):
                return RegistryStatus.INSECURE_PERMISSIONS
            signature = (before.st_ino, before.st_mtime_ns, before.st_size)
            if signature == self._signature:
                return self._content_status
            try:
                data = fh.read()
                after = os.fstat(fh.fileno())
            except OSError:
                self._invalidate(RegistryStatus.UNREADABLE)
                return RegistryStatus.UNREADABLE
        if (before.st_mtime_ns, before.st_size) != (after.st_mtime_ns, after.st_size):
            # Torn read: leave the signature unset so the next call retries.
            self._invalidate(RegistryStatus.MALFORMED)
            return RegistryStatus.MALFORMED
        try:
            snapshot = _parse_registry(data.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            self._invalidate(RegistryStatus.MALFORMED, signature)
            return RegistryStatus.MALFORMED
        except _SchemaError:
            self._invalidate(RegistryStatus.INVALID_SCHEMA, signature)
            return RegistryStatus.INVALID_SCHEMA
        self._snapshot = snapshot  # single reference assignment
        self._signature = signature
        self._content_status = RegistryStatus.VALID
        return RegistryStatus.VALID

    def _invalidate(
        self, status: RegistryStatus, signature: tuple[int, int, int] | None = None
    ) -> None:
        self._snapshot = {}
        self._signature = signature
        self._content_status = status

    def lookup(self, token: str, now: datetime) -> Credential | None:
        """Return the credential for ``token`` if the registry is VALID and it is usable."""
        if self._status is not RegistryStatus.VALID:
            return None
        digest = hash_token(token)
        snapshot = self._snapshot
        match: Credential | None = None
        for stored, credential in snapshot.items():
            if hmac.compare_digest(stored, digest):
                match = credential
        if match is None or match.revoked or match.expires_at <= now:
            return None
        return match


class RegistryTokenVerifier:
    """MCP SDK ``TokenVerifier`` backed by a ``CredentialRegistry``."""

    def __init__(
        self, registry: CredentialRegistry, clock: Callable[[], datetime] = utcnow
    ) -> None:
        self._registry = registry
        self._clock = clock

    async def verify_token(self, token: str) -> AccessToken | None:
        await self._registry.refresh()
        credential = self._registry.lookup(token, self._clock())
        if credential is None:
            return None
        return AccessToken(
            token=REDACTED_TOKEN,
            client_id=credential.id,
            subject=credential.principal,
            scopes=sorted(credential.tools),
            expires_at=int(credential.expires_at.timestamp()),
            claims={"project": credential.project},
        )
