"""`sandbox_write` 私有根：宿主/私有根解析、overlap 拒绝、标记与复用。

私有副本必须与宿主互不包含；标记文件（``.git/koawa-candidate.json``）记录
状态、宿主身份、基线与快照，是「半初始化副本」与「完整有效候选」的唯一
判据。复用只在标记完整且基线复核通过时发生，绝不把未完成状态当有效候选。

边界：依赖标准库、``..path_rules`` 的路径/链接判定、同级 ``identity`` 的
宿主身份摘要、``snapshot`` 的标记快照解码、``sandbox_write_scope`` 的有界
读取、``sandbox_write_git`` 的 Git plumbing 与 ``sandbox_write_models`` 的值模型。
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import tempfile
import uuid
from pathlib import Path
from typing import Callable, Mapping
from uuid import NAMESPACE_URL

from ..path_rules import is_link_or_reparse, overlaps
from .identity import canonical_digest, host_identity_document
from .sandbox_write_git import _GitRunner, _verify_baseline
from .sandbox_write_models import (
    SandboxCandidate,
    SandboxWriteError,
    _GIT_DIRECTORY,
    _GIT_OBJECT_ID,
    _MARKER_BYTES_LIMIT,
    _MARKER_NAME,
    _MARKER_TEMP_NAME,
    _OPAQUE_REF,
    _SHA256_HEX,
)
from .sandbox_write_scope import _read_regular_file
from .sandbox_write_snapshot import _decode_snapshot, _snapshot_ref
from .sandbox_write_support import _canonical_json


def _resolve_host_root(value: str | os.PathLike[str]) -> Path:
    try:
        raw = os.fspath(value)
    except TypeError:
        raise SandboxWriteError("invalid_sandbox_host_root") from None
    if not isinstance(raw, str) or not raw:
        raise SandboxWriteError("invalid_sandbox_host_root")
    try:
        root = Path(raw).resolve(strict=True)
    except (OSError, ValueError, RuntimeError):
        raise SandboxWriteError("invalid_sandbox_host_root") from None
    if not root.is_dir():
        raise SandboxWriteError("invalid_sandbox_host_root")
    return root


def _resolve_private_root(host: Path, value: str | os.PathLike[str]) -> Path:
    try:
        raw = os.fspath(value)
    except TypeError:
        raise SandboxWriteError("sandbox_private_root_unsafe") from None
    if not isinstance(raw, str) or not raw:
        raise SandboxWriteError("sandbox_private_root_unsafe")
    probe = Path(raw)
    if not probe.is_absolute():
        raise SandboxWriteError("sandbox_private_root_unsafe")
    try:
        info = probe.lstat()
    except FileNotFoundError:
        info = None
    except OSError:
        raise SandboxWriteError("sandbox_private_root_unsafe") from None
    if info is not None and (
        is_link_or_reparse(info) or not stat.S_ISDIR(info.st_mode)
    ):
        raise SandboxWriteError("sandbox_private_root_unsafe")
    try:
        resolved = probe.resolve(strict=False)
    except (OSError, ValueError, RuntimeError):
        raise SandboxWriteError("sandbox_private_root_unsafe") from None
    if overlaps(os.fspath(host), os.fspath(resolved)):
        raise SandboxWriteError("sandbox_private_root_unsafe")
    return resolved


def _host_identity_digest(host: Path) -> str:
    try:
        info = host.stat()
    except OSError:
        raise SandboxWriteError("invalid_sandbox_host_root") from None
    return canonical_digest(host_identity_document(str(host), info))


def _workspace_ref(host_digest: str, snapshot_ref: str) -> str:
    return "sw_" + uuid.uuid5(
        NAMESPACE_URL,
        f"koawa-v2:sandbox-write:{host_digest}:{snapshot_ref}",
    ).hex


def _opaque_ref(value: object) -> str:
    if not isinstance(value, str) or _OPAQUE_REF.fullmatch(value) is None:
        raise SandboxWriteError("invalid_sandbox_workspace_ref")
    return value


def _safe_suffix(value: object) -> str:
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 64
        or any(char not in "abcdefghijklmnopqrstuvwxyz0123456789-_" for char in value)
    ):
        raise SandboxWriteError("invalid_sandbox_quarantine_suffix")
    return value


def _ensure_no_host_overlap(host: Path, root: Path) -> None:
    try:
        host_current = Path(host).resolve(strict=False)
        root_current = Path(root).resolve(strict=False)
    except (OSError, ValueError, RuntimeError):
        raise SandboxWriteError("sandbox_workspace_cleanup_failed") from None
    if overlaps(os.fspath(host_current), os.fspath(root_current)):
        raise SandboxWriteError("sandbox_workspace_cleanup_failed")


def _directory_empty(root: Path) -> bool:
    try:
        with os.scandir(root) as entries:
            return next(entries, None) is None
    except FileNotFoundError:
        return True
    except OSError:
        raise SandboxWriteError("sandbox_workspace_corrupt") from None


def _clear_private_root(host: Path, root: Path) -> None:
    _ensure_no_host_overlap(host, root)
    try:
        names = os.listdir(root)
    except OSError:
        raise SandboxWriteError("sandbox_workspace_cleanup_failed") from None
    for name in names:
        target = root / name
        try:
            info = target.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            raise SandboxWriteError("sandbox_workspace_cleanup_failed") from None
        try:
            if stat.S_ISDIR(info.st_mode) and not is_link_or_reparse(info):
                shutil.rmtree(target)
            elif stat.S_ISDIR(info.st_mode):
                # Junction or directory symlink: remove the link itself only.
                try:
                    os.rmdir(target)
                except OSError:
                    os.unlink(target)
            else:
                target.unlink()
        except FileNotFoundError:
            continue
        except OSError:
            raise SandboxWriteError("sandbox_workspace_cleanup_failed") from None


def _read_marker(root: Path) -> dict[str, object] | None:
    path = _marker_path(root)
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    except OSError:
        raise SandboxWriteError("sandbox_workspace_corrupt") from None
    if (
        is_link_or_reparse(info)
        or not stat.S_ISREG(info.st_mode)
        or info.st_size > _MARKER_BYTES_LIMIT
    ):
        raise SandboxWriteError("sandbox_workspace_corrupt")
    try:
        data, _ = _read_regular_file(
            path,
            link_code="sandbox_workspace_corrupt",
            io_code="sandbox_workspace_corrupt",
            changed_code="sandbox_workspace_corrupt",
        )
        document = json.loads(data.decode("utf-8", "strict"))
    except (UnicodeError, json.JSONDecodeError):
        raise SandboxWriteError("sandbox_workspace_corrupt") from None
    if not isinstance(document, dict):
        raise SandboxWriteError("sandbox_workspace_corrupt")
    return document


def _marker_path(root: Path) -> Path:
    return root / _GIT_DIRECTORY / _MARKER_NAME


def _write_marker(root: Path, document: Mapping[str, object]) -> None:
    temporary = root / _GIT_DIRECTORY / _MARKER_TEMP_NAME
    destination = _marker_path(root)
    data = _canonical_json(document).encode("utf-8")
    try:
        with open(temporary, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, destination)
        os.chmod(destination, 0o666)
    except OSError:
        raise SandboxWriteError("sandbox_write_failed") from None


def _reuse_ready(
    host: Path,
    private: Path,
    host_digest: str,
    git_binary: str,
    marker: Mapping[str, object],
    workspace_ref: str | None,
    *,
    git_run: Callable[..., bytes] | None = None,
) -> SandboxCandidate:
    try:
        snapshot = _decode_snapshot(marker.get("base_snapshot"))
        stored_ref = _opaque_ref(marker.get("workspace_ref"))
        baseline_ref = marker.get("baseline_ref")
        snapshot_ref = marker.get("base_snapshot_ref")
    except SandboxWriteError:
        raise SandboxWriteError("sandbox_workspace_corrupt") from None
    except (KeyError, TypeError, ValueError):
        raise SandboxWriteError("sandbox_workspace_corrupt") from None
    if (
        not isinstance(baseline_ref, str)
        or _GIT_OBJECT_ID.fullmatch(baseline_ref) is None
        or not isinstance(snapshot_ref, str)
        or _SHA256_HEX.fullmatch(snapshot_ref) is None
        or _snapshot_ref(snapshot) != snapshot_ref
    ):
        raise SandboxWriteError("sandbox_workspace_corrupt")
    if workspace_ref is not None and workspace_ref != stored_ref:
        raise SandboxWriteError("sandbox_workspace_corrupt")
    with tempfile.TemporaryDirectory(prefix="seccode-sandbox-git-") as home:
        runner = _GitRunner(git_binary, home, git_run)
        try:
            runner.run(
                private,
                ("rev-parse", "--verify", f"{baseline_ref}^{{commit}}"),
            )
        except SandboxWriteError:
            raise SandboxWriteError("sandbox_workspace_corrupt") from None
        _verify_baseline(runner, private, baseline_ref, snapshot)
    return SandboxCandidate(
        workspace_ref=stored_ref,
        candidate_root=private,
        host_identity_digest=host_digest,
        baseline_ref=baseline_ref,
        base_snapshot_ref=snapshot_ref,
        base_snapshot=snapshot,
        _host_root=host,
        _git_binary=git_binary,
        _git_run=git_run,
    )
