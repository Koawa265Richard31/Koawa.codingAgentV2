"""`sandbox_write` 档的私有候选物化入口与兼容再导出。

本模块是 workspace 领域层的门面：只保留 :func:`materialize_sandbox_candidate`
的编排（解析根 → 枚举范围 → 复制并建立基线 → 写标记），其余实现按职责拆到
同级模块：

- ``sandbox_write_models``：常量、稳定错误码、变更/差异/候选值模型。
- ``sandbox_write_scope``：``ReadScope`` 枚举、源大小检查与有界读取。
- ``sandbox_write_snapshot``：候选快照扫描、标记解码、差异渲染与 patch 摘要。
- ``sandbox_write_root``：宿主/私有根解析、overlap 拒绝、标记与复用/清理。
- ``sandbox_write_git``：私有 Git plumbing、基线构建与复核。
- ``sandbox_write_support``：路径/目录/限额/哈希/JSON 小工具。

宿主目录只读，绝不 ``git init``、绝不写入、绝不刷新索引；私有副本的 Git
命令全部走 plumbing，``.gitignore``/``.gitattributes``/``core.autocrlf`` 与
宿主全局配置都不会改写基线字节。所有错误码稳定、蛇形、内容无关。

兼容面：本模块保留原有 ``__all__``（含 ``SnapshotEntry``）并再导出拆分前
存在的私有助手名（例如测试会替换的 ``_read_regular_file``），调用方零改动。
"""

from __future__ import annotations

import os
import tempfile
from typing import Callable

from .identity import canonical_mode as _canonical_mode
from .sandbox_write_git import (
    _GitRunner,
    _baseline_tree_blobs,
    _build_baseline,
    _git_environment,
    _init_private_repository,
    _read_git_blobs,
    _resolve_git,
    _verify_baseline,
)
from .sandbox_write_models import (
    MAX_DIFF_BYTES,
    MAX_FILE_BYTES,
    MAX_SCOPE_FILES,
    MAX_TOTAL_BYTES,
    SandboxCandidate,
    SandboxChange,
    SandboxDiff,
    SandboxWriteError,
)
from .sandbox_write_root import (
    _clear_private_root,
    _directory_empty,
    _ensure_no_host_overlap,
    _host_identity_digest,
    _marker_path,
    _opaque_ref,
    _read_marker,
    _resolve_host_root,
    _resolve_private_root,
    _reuse_ready,
    _safe_suffix,
    _workspace_ref,
    _write_marker,
)
from .sandbox_write_scope import (
    _enumerate_scope,
    _read_regular_file,
    _source_size,
)
from .sandbox_write_snapshot import (
    _decode_snapshot,
    _is_binary,
    _patch_digest,
    _render_change,
    _scan_tree,
    _snapshot_ref,
)
from .sandbox_write_support import (
    _canonical_json,
    _chmod_directories,
    _chmod_private_git,
    _ensure_directory,
    _parts,
    _positive_limit,
    _sha256,
)
from .scope import ReadScope
from .snapshot import SnapshotEntry


def materialize_sandbox_candidate(
    host_root: str | os.PathLike[str],
    scope: ReadScope,
    private_root: str | os.PathLike[str],
    *,
    workspace_ref: str | None = None,
    max_files: int = MAX_SCOPE_FILES,
    max_total_bytes: int = MAX_TOTAL_BYTES,
    max_file_bytes: int = MAX_FILE_BYTES,
    git_binary: str | None = None,
    git_run: Callable[..., bytes] | None = None,
) -> SandboxCandidate:
    """把 ``scope`` 的可读普通文件复制到私有副本并建立精确字节基线。

    重复调用同一 ``private_root`` 时，完整有效的候选按原样返回（幂等）；
    半初始化或元数据损坏的副本返回 ``sandbox_workspace_corrupt``，不会把
    未完成状态当成有效候选。
    """

    if not isinstance(scope, ReadScope):
        raise TypeError("scope must be ReadScope")
    host = _resolve_host_root(host_root)
    private = _resolve_private_root(host, private_root)
    file_limit = _positive_limit(max_files, "invalid_sandbox_write_limit")
    total_limit = _positive_limit(max_total_bytes, "invalid_sandbox_write_limit")
    file_size_limit = _positive_limit(max_file_bytes, "invalid_sandbox_write_limit")
    git = _resolve_git(git_binary) if git_run is None else ""
    host_digest = _host_identity_digest(host)

    entries = _enumerate_scope(scope)
    if len(entries) > file_limit:
        raise SandboxWriteError("sandbox_scope_file_count_exceeded")
    sizes: list[int] = []
    total = 0
    for parts, _relative in entries:
        size = _source_size(host, parts, file_size_limit)
        total += size
        if total > total_limit:
            raise SandboxWriteError("sandbox_scope_bytes_exceeded")
        sizes.append(size)

    marker = _read_marker(private)
    if marker is not None:
        stored_host = marker.get("host_identity_digest")
        if stored_host != host_digest:
            raise SandboxWriteError("sandbox_workspace_corrupt")
        state = marker.get("state")
        if state == "ready":
            return _reuse_ready(
                host,
                private,
                host_digest,
                git,
                marker,
                workspace_ref,
                git_run=git_run,
            )
        if state != "initializing":
            raise SandboxWriteError("sandbox_workspace_corrupt")
        _clear_private_root(host, private)
    elif not _directory_empty(private):
        raise SandboxWriteError("sandbox_workspace_corrupt")

    _ensure_directory(private)
    with tempfile.TemporaryDirectory(prefix="seccode-sandbox-git-") as home:
        runner = _GitRunner(git, home, git_run)
        _init_private_repository(runner, private)
        _write_marker(
            private,
            {
                "schema_version": 1,
                "state": "initializing",
                "host_identity_digest": host_digest,
            },
        )
        copied: list[SnapshotEntry] = []
        for (parts, relative), expected_size in zip(entries, sizes):
            source = host.joinpath(*parts)
            data, info = _read_regular_file(
                source,
                link_code="sandbox_input_link_forbidden",
                io_code="sandbox_input_unreadable",
                changed_code="sandbox_input_changed",
            )
            if len(data) > file_size_limit:
                raise SandboxWriteError("sandbox_input_too_large")
            if len(data) != expected_size:
                raise SandboxWriteError("sandbox_input_changed")
            digest = _sha256(data)
            destination = private.joinpath(*parts)
            _ensure_directory(destination.parent)
            try:
                with open(destination, "wb") as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
            except OSError:
                raise SandboxWriteError("sandbox_write_failed") from None
            after, _ = _read_regular_file(
                source,
                link_code="sandbox_input_link_forbidden",
                io_code="sandbox_input_unreadable",
                changed_code="sandbox_input_changed",
            )
            copied_bytes, _ = _read_regular_file(
                destination,
                link_code="sandbox_write_failed",
                io_code="sandbox_write_failed",
                changed_code="sandbox_write_failed",
            )
            if _sha256(after) != digest or _sha256(copied_bytes) != digest:
                raise SandboxWriteError("sandbox_input_changed")
            mode = _canonical_mode(info.st_mode)
            try:
                os.chmod(destination, 0o666 if mode == 0o644 else 0o777)
            except OSError:
                raise SandboxWriteError("sandbox_write_failed") from None
            copied.append(
                SnapshotEntry(relative, digest, len(data), mode)
            )

        copied.sort(key=lambda entry: entry.path)
        snapshot = tuple(copied)
        _chmod_directories(private)
        snapshot_ref = _snapshot_ref(snapshot)
        baseline_ref = _build_baseline(runner, private, snapshot)
        _verify_baseline(runner, private, baseline_ref, snapshot)
    if git_run is None:
        _chmod_private_git(private)
    current = _scan_tree(private)
    if current != snapshot:
        raise SandboxWriteError("sandbox_input_changed")
    resolved_ref = (
        _workspace_ref(host_digest, snapshot_ref)
        if workspace_ref is None
        else _opaque_ref(workspace_ref)
    )
    candidate = SandboxCandidate(
        workspace_ref=resolved_ref,
        candidate_root=private,
        host_identity_digest=host_digest,
        baseline_ref=baseline_ref,
        base_snapshot_ref=snapshot_ref,
        base_snapshot=snapshot,
        _host_root=host,
        _git_binary=git,
        _git_run=git_run,
    )
    _write_marker(
        private,
        {
            "schema_version": 1,
            "state": "ready",
            "workspace_ref": resolved_ref,
            "host_identity_digest": host_digest,
            "baseline_ref": baseline_ref,
            "base_snapshot_ref": snapshot_ref,
            "base_snapshot": [entry.to_document() for entry in snapshot],
        },
    )
    return candidate


__all__ = [
    "MAX_DIFF_BYTES",
    "MAX_FILE_BYTES",
    "MAX_SCOPE_FILES",
    "MAX_TOTAL_BYTES",
    "SandboxCandidate",
    "SandboxChange",
    "SandboxDiff",
    "SnapshotEntry",
    "SandboxWriteError",
    "materialize_sandbox_candidate",
]
