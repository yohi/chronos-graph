"""Credential Registry と TokenVerifier のテスト。"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from context_store.remote.credentials import (
    REMOTE_TOOLS,
    CredentialRegistry,
    RegistryStatus,
    RegistryTokenVerifier,
    generate_token,
    hash_token,
    is_mount_point,
)

NOW = datetime(2026, 12, 10, tzinfo=UTC)
TOKEN_A = "cgr_token-a"
TOKEN_B = "cgr_token-b"


def cred(cid: str, token: str, project: str = "pilot-synthetic", **kw: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": cid,
        "principal": f"p-{cid}",
        "token_sha256": hash_token(token),
        "project": project,
        "tools": ["memory_save", "memory_search"],
        "expires_at": "2027-03-31T00:00:00Z",
        "revoked": False,
    }
    base.update(kw)
    return base


def registry_doc(*creds: dict[str, Any], **kw: Any) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "version": 1,
        "projects": ["pilot-synthetic", "pilot-denied"],
        "credentials": list(creds) or [cred("cred-a", TOKEN_A)],
    }
    doc.update(kw)
    return doc


def write_atomic(path: Path, doc: dict[str, Any] | str, mode: int = 0o440) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(doc if isinstance(doc, str) else json.dumps(doc))
    os.chmod(tmp, mode)
    os.replace(tmp, path)


@pytest.fixture
def reg_path(tmp_path: Path) -> Path:
    d = tmp_path / "creds"
    d.mkdir(mode=0o750)
    p = d / "registry.json"
    write_atomic(p, registry_doc())
    return p


def make_registry(path: Path) -> CredentialRegistry:
    return CredentialRegistry(path, runtime_uid=os.getuid())


def test_remote_tools() -> None:
    assert REMOTE_TOOLS == frozenset({"memory_save", "memory_search"})


@pytest.mark.asyncio
async def test_valid_token_returns_scoped_access_token(reg_path: Path) -> None:
    verifier = RegistryTokenVerifier(make_registry(reg_path), clock=lambda: NOW)
    token = await verifier.verify_token(TOKEN_A)
    assert token is not None
    assert token.token == "<redacted>"
    assert token.client_id == "cred-a"
    assert token.subject == "p-cred-a"
    assert token.scopes == ["memory_save", "memory_search"]
    assert token.claims == {"project": "pilot-synthetic"}
    assert token.expires_at == int(datetime(2027, 3, 31, tzinfo=UTC).timestamp())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("token", "override"),
    [
        ("cgr_unknown", {}),
        (TOKEN_A, {"revoked": True}),
        (TOKEN_A, {"expires_at": "2026-12-09T00:00:00Z"}),
    ],
    ids=["unknown", "revoked", "expired"],
)
async def test_unknown_revoked_expired_return_none(
    reg_path: Path, token: str, override: dict[str, Any]
) -> None:
    write_atomic(reg_path, registry_doc(cred("cred-a", TOKEN_A, **override)))
    verifier = RegistryTokenVerifier(make_registry(reg_path), clock=lambda: NOW)
    assert await verifier.verify_token(token) is None


def _dup_id() -> dict[str, Any]:
    return registry_doc(cred("cred-a", TOKEN_A), cred("cred-a", TOKEN_B))


def _dup_hash() -> dict[str, Any]:
    return registry_doc(cred("cred-a", TOKEN_A), cred("cred-b", TOKEN_A))


SCHEMA_CASES: dict[str, dict[str, Any]] = {
    "dup_id": _dup_id(),
    "dup_hash": _dup_hash(),
    "unlisted_project": registry_doc(cred("cred-a", TOKEN_A, project="other")),
    "upper_project": registry_doc(cred("cred-a", TOKEN_A, project="Pilot"), projects=["Pilot"]),
    "path_project": registry_doc(cred("cred-a", TOKEN_A, project="a/b"), projects=["a/b"]),
    "dot_project": registry_doc(cred("cred-a", TOKEN_A, project="."), projects=["."]),
    "unknown_tool": registry_doc(cred("cred-a", TOKEN_A, tools=["memory_delete"])),
    "empty_tools": registry_doc(cred("cred-a", TOKEN_A, tools=[])),
    "naive_expiry": registry_doc(cred("cred-a", TOKEN_A, expires_at="2027-03-31T00:00:00")),
    "bad_version": registry_doc(version=2),
    "missing_field": registry_doc({"id": "x"}),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("case", sorted(SCHEMA_CASES))
async def test_invalid_schema(reg_path: Path, case: str) -> None:
    registry = make_registry(reg_path)
    assert await registry.refresh() is RegistryStatus.VALID
    write_atomic(reg_path, SCHEMA_CASES[case])
    assert await registry.refresh() is RegistryStatus.INVALID_SCHEMA
    assert registry.lookup(TOKEN_A, NOW) is None


@pytest.mark.asyncio
async def test_missing_unreadable_malformed(reg_path: Path) -> None:
    registry = make_registry(reg_path)
    assert await registry.refresh() is RegistryStatus.VALID
    write_atomic(reg_path, "{")
    assert await registry.refresh() is RegistryStatus.MALFORMED
    assert registry.lookup(TOKEN_A, NOW) is None
    reg_path.unlink()
    assert await registry.refresh() is RegistryStatus.MISSING
    assert registry.lookup(TOKEN_A, NOW) is None
    write_atomic(reg_path, registry_doc(), mode=0o000)
    if os.access(reg_path, os.R_OK):  # root では読めてしまう
        pytest.skip("running as a user that bypasses file permissions")
    assert await registry.refresh() is RegistryStatus.UNREADABLE
    assert registry.lookup(TOKEN_A, NOW) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["file", "dir"])
async def test_insecure_permissions(reg_path: Path, target: str) -> None:
    registry = make_registry(reg_path)
    assert await registry.refresh() is RegistryStatus.VALID
    os.chmod(
        reg_path if target == "file" else reg_path.parent, 0o666 if target == "file" else 0o777
    )
    assert await registry.refresh() is RegistryStatus.INSECURE_PERMISSIONS
    assert registry.lookup(TOKEN_A, NOW) is None


@pytest.mark.asyncio
async def test_permission_change_detected_without_content_change(reg_path: Path) -> None:
    """S2: chmod は mtime/size を変えないため、内容キャッシュに依存せず毎回検査する。"""
    registry = make_registry(reg_path)
    assert await registry.refresh() is RegistryStatus.VALID
    # Deliberately insecure mode: the test proves such a registry is rejected.
    os.chmod(reg_path, 0o662)  # noqa: S103  # nosemgrep: python.lang.security.audit.insecure-file-permissions.insecure-file-permissions
    assert await registry.refresh() is RegistryStatus.INSECURE_PERMISSIONS
    os.chmod(reg_path, 0o440)
    assert await registry.refresh() is RegistryStatus.VALID
    assert registry.lookup(TOKEN_A, NOW) is not None


@pytest.mark.asyncio
async def test_wrong_owner_is_insecure(reg_path: Path) -> None:
    registry = CredentialRegistry(reg_path, runtime_uid=os.getuid() + 12345)
    if os.getuid() == 0:
        pytest.skip("root-owned files are always accepted")
    assert await registry.refresh() is RegistryStatus.INSECURE_PERMISSIONS


@pytest.mark.asyncio
async def test_status_logs_contain_only_code(
    reg_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    doc = _dup_hash()
    write_atomic(reg_path, doc)
    await make_registry(reg_path).refresh()
    text = caplog.text
    assert hash_token(TOKEN_A) not in text
    assert "cred-a" not in text
    assert "invalid_schema" in text


@pytest.mark.asyncio
async def test_revocation_applies_on_next_refresh(reg_path: Path) -> None:
    verifier = RegistryTokenVerifier(make_registry(reg_path), clock=lambda: NOW)
    assert await verifier.verify_token(TOKEN_A) is not None
    write_atomic(reg_path, registry_doc(cred("cred-a", TOKEN_A, revoked=True)))
    assert await verifier.verify_token(TOKEN_A) is None


@pytest.mark.asyncio
async def test_atomic_replace_is_reloaded(reg_path: Path) -> None:
    registry = make_registry(reg_path)
    await registry.refresh()
    assert registry.lookup(TOKEN_B, NOW) is None
    write_atomic(reg_path, registry_doc(cred("cred-b", TOKEN_B)))
    assert await registry.refresh() is RegistryStatus.VALID
    assert registry.lookup(TOKEN_B, NOW) is not None
    assert registry.lookup(TOKEN_A, NOW) is None


@pytest.mark.asyncio
async def test_invalid_then_recovered(reg_path: Path) -> None:
    verifier = RegistryTokenVerifier(make_registry(reg_path), clock=lambda: NOW)
    write_atomic(reg_path, "{")
    assert await verifier.verify_token(TOKEN_A) is None
    write_atomic(reg_path, registry_doc())
    assert await verifier.verify_token(TOKEN_A) is not None


@pytest.mark.asyncio
async def test_concurrent_refresh_never_exposes_partial_state(reg_path: Path) -> None:
    registry = make_registry(reg_path)
    await registry.refresh()
    docs = [registry_doc(cred("cred-a", TOKEN_A)), registry_doc(cred("cred-b", TOKEN_B))]
    observed: list[frozenset[str]] = []

    async def reader() -> None:
        for _ in range(20):
            await registry.refresh()
            ids = frozenset(
                c.id for t in (TOKEN_A, TOKEN_B) if (c := registry.lookup(t, NOW)) is not None
            )
            observed.append(ids)
            await asyncio.sleep(0)

    async def writer() -> None:
        for i in range(10):
            write_atomic(reg_path, docs[i % 2])
            await asyncio.sleep(0)

    await asyncio.gather(writer(), *(reader() for _ in range(5)))
    assert set(observed) <= {frozenset({"cred-a"}), frozenset({"cred-b"})}


def test_is_mount_point(tmp_path: Path) -> None:
    target = tmp_path / "creds" / "registry.json"
    info = tmp_path / "mountinfo"
    info.write_text(
        f"36 35 98:0 /x {target} ro,noatime master:1 - ext4 /dev/root ro\n"
        f"37 35 98:0 /y {tmp_path / 'other'} rw - ext4 /dev/root rw\n"
    )
    assert is_mount_point(target, info) is True
    assert is_mount_point(target.parent, info) is False


def test_is_mount_point_decodes_octal_escapes(tmp_path: Path) -> None:
    target = tmp_path / "with space" / "registry.json"
    escaped = str(target).replace(" ", "\\040")
    info = tmp_path / "mountinfo"
    info.write_text(f"36 35 98:0 /x {escaped} ro - ext4 /dev/root ro\n")
    assert is_mount_point(target, info) is True


def test_generate_and_hash_roundtrip() -> None:
    token = generate_token()
    assert token.startswith("cgr_")
    assert len(token) >= 4 + 43
    digest = hash_token(token)
    assert len(digest) == 64
    assert digest == hash_token(token)
    assert generate_token() != token


def test_lookup_respects_expiry_clock(reg_path: Path) -> None:
    registry = make_registry(reg_path)
    asyncio.run(registry.refresh())
    assert registry.lookup(TOKEN_A, NOW) is not None
    assert (
        registry.lookup(TOKEN_A, datetime(2027, 3, 31, tzinfo=UTC) + timedelta(seconds=1)) is None
    )


@pytest.mark.asyncio
async def test_unreadable_after_cached_valid_fails_closed(reg_path: Path) -> None:
    """chmod は署名 (ino, mtime, size) を変えないが、読めなくなれば UNREADABLE にする。"""
    registry = make_registry(reg_path)
    assert await registry.refresh() is RegistryStatus.VALID
    os.chmod(reg_path, 0o000)
    try:
        if os.access(reg_path, os.R_OK):  # root では読めてしまう
            pytest.skip("running as a user that bypasses file permissions")
        assert await registry.refresh() is RegistryStatus.UNREADABLE
        assert registry.lookup(TOKEN_A, NOW) is None
    finally:
        os.chmod(reg_path, 0o440)
    assert await registry.refresh() is RegistryStatus.VALID
    assert registry.lookup(TOKEN_A, NOW) is not None


@pytest.mark.asyncio
async def test_permissions_checked_on_the_opened_file(
    reg_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """パスの stat と open の間で差し替えられても、検査するのは実際に読むファイル。"""
    registry = make_registry(reg_path)
    insecure = reg_path.with_name("insecure.json")
    insecure.write_text(json.dumps(registry_doc(cred("cred-b", TOKEN_B))))
    # Deliberately insecure mode: the test proves such a registry is rejected.
    os.chmod(insecure, 0o666)  # noqa: S103  # nosemgrep: python.lang.security.audit.insecure-file-permissions.insecure-file-permissions
    real_open = os.open

    def swapping_open(path: Any, flags: int, *args: Any) -> int:
        if Path(path) == reg_path:
            os.replace(insecure, reg_path)
        return real_open(path, flags, *args)

    monkeypatch.setattr(os, "open", swapping_open)
    assert await registry.refresh() is RegistryStatus.INSECURE_PERMISSIONS
    assert registry.lookup(TOKEN_B, NOW) is None


@pytest.mark.asyncio
async def test_non_regular_file_is_unreadable(reg_path: Path) -> None:
    reg_path.unlink()
    os.mkfifo(reg_path, 0o440)
    assert await make_registry(reg_path).refresh() is RegistryStatus.UNREADABLE
