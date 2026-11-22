"""`sandbox_write` 档的私有候选物化、基线与差异。

本模块属于 workspace 领域层，只依赖标准库、共享路径词法规则、同级身份摘要 /
快照模型、``ReadScope`` 和有界子进程工具。它把宿主可读范围内的当前字节物化到
私有副本，在副本内执行 ``git init`` 并建立精确字节基线；宿主目录只读，绝不
``git init``、绝不写入、绝不刷新索引。

私有副本的 Git 命令全部走 plumbing（``hash-object --no-filters``、
``update-index --index-info``、``write-tree``、``commit-tree``），因此
``.gitignore``、``.gitattributes``、``core.autocrlf`` 和宿主全局配置都不会
改写基线字节。所有错误码稳定、蛇形、内容无关，正文不回显宿主绝对路径、
文件内容或环境信息。
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Sequence
from uuid import NAMESPACE_URL

from ..errors import AgentError
from ..path_rules import (
    InvalidRelativePath,
    is_link_or_reparse,
    is_within,
    overlaps,
    relative_parts,
)
from .identity import (
    canonical_digest,
    canonical_mode as _canonical_mode,
    host_identity_document,
)
from .scope import ReadScope
from .snapshot import SnapshotEntry, SnapshotError
from .subprocesses import run_bounded


MAX_SCOPE_FILES = 10_000
MAX_TOTAL_BYTES = 64 * 1024 * 1024
MAX_FILE_BYTES = 16 * 1024 * 1024
MAX_DIFF_BYTES = 1_000_000

_GIT_OUTPUT_LIMIT = MAX_TOTAL_BYTES + 16 * 1024 * 1024
_GIT_TIMEOUT_SECONDS = 120.0
_MARKER_BYTES_LIMIT = 8 * 1024 * 1024
_MARKER_NAME = "koawa-candidate.json"
_MARKER_TEMP_NAME = _MARKER_NAME + ".tmp"
_GIT_DIRECTORY = ".git"
_BASELINE_BRANCH = "koawa-baseline"
_BASELINE_MESSAGE = "koawa sandbox baseline"
_FIXED_GIT_DATE = "2000-01-01T00:00:00+0000"

_STABLE_CODE = re.compile(r"[a-z][a-z0-9_]{0,95}\Z")
_OPAQUE_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
_SHA256_HEX = re.compile(r"[0-9a-f]{64}")
_GIT_OBJECT_ID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


class SandboxWriteError(RuntimeError):
    """稳定、内容无关的沙箱候选错误；正文只含错误码。"""

    def __init__(self, code: str) -> None:
        if not isinstance(code, str) or _STABLE_CODE.fullmatch(code) is None:
            raise ValueError("invalid sandbox write error code")
        self.code = code
        super().__init__(code)

    def __str__(self) -> str:
        return self.code


@dataclass(frozen=True, slots=True)
class SandboxChange:
    """一处相对基线的变更；新增/删除侧缺失字段为 ``None``。"""

    path: str
    kind: str
    base_sha256: str | None
    candidate_sha256: str | None
    base_mode: int | None
    candidate_mode: int | None
    base_size: int | None
    candidate_size: int | None

    def to_document(self) -> dict[str, object]:
        return {
            "path": self.path,
            "kind": self.kind,
            "base_sha256": self.base_sha256,
            "candidate_sha256": self.candidate_sha256,
            "base_mode": self.base_mode,
            "candidate_mode": self.candidate_mode,
            "base_size": self.base_size,
            "candidate_size": self.candidate_size,
        }

    def digest_document(self) -> dict[str, object]:
        """`patch_digest` 使用的字段视图（不重复纳入尺寸）。"""

        return {
            "path": self.path,
            "kind": self.kind,
            "base_sha256": self.base_sha256,
            "candidate_sha256": self.candidate_sha256,
            "base_mode": self.base_mode,
            "candidate_mode": self.candidate_mode,
        }


@dataclass(frozen=True, slots=True)
class SandboxDiff:
    """一次候选差异；``empty=True`` 表示没有变化，不是错误。"""

    changes: tuple[SandboxChange, ...]
    diff: str
    patch_digest: str
    empty: bool


@dataclass(frozen=True, slots=True, repr=False)
class SandboxCandidate:
    """一个已物化、已建立基线的私有候选副本。"""

    workspace_ref: str
    candidate_root: Path
    host_identity_digest: str
    baseline_ref: str
    base_snapshot_ref: str
    base_snapshot: tuple[SnapshotEntry, ...]
    _host_root: Path
    _git_binary: str

    def snapshot(self) -> tuple[SnapshotEntry, ...]:
        """重新扫描候选文件；不读取宿主，也不修改任何文件。"""

        return _scan_tree(self.candidate_root)

    def diff(self, max_bytes: int = MAX_DIFF_BYTES) -> SandboxDiff:
        """相对基线生成 changes 与 unified diff；不依赖宿主 Git。"""

        limit = _positive_limit(max_bytes, "invalid_sandbox_diff_limit")
        base = {entry.path: entry for entry in self.base_snapshot}
        current = {entry.path: entry for entry in self.snapshot()}
        changes: list[SandboxChange] = []
        for path in sorted(set(base) | set(current)):
            base_entry = base.get(path)
            current_entry = current.get(path)
            if base_entry is None:
                kind = "added"
            elif current_entry is None:
                kind = "deleted"
            elif (
                base_entry.sha256,
                base_entry.size,
                base_entry.mode,
            ) == (
                current_entry.sha256,
                current_entry.size,
                current_entry.mode,
            ):
                continue
            else:
                kind = "modified"
            changes.append(
                SandboxChange(
                    path=path,
                    kind=kind,
                    base_sha256=(
                        None if base_entry is None else base_entry.sha256
                    ),
                    candidate_sha256=(
                        None if current_entry is None else current_entry.sha256
                    ),
                    base_mode=(
                        None if base_entry is None else base_entry.mode
                    ),
                    candidate_mode=(
                        None if current_entry is None else current_entry.mode
                    ),
                    base_size=(
                        None if base_entry is None else base_entry.size
                    ),
                    candidate_size=(
                        None if current_entry is None else current_entry.size
                    ),
                )
            )
        if not changes:
            return SandboxDiff((), "", _patch_digest((), ""), True)
        base_contents = self._baseline_contents(changes)
        parts: list[str] = []
        total = 0
        for change in changes:
            candidate_bytes = (
                b""
                if change.kind == "deleted"
                else _read_regular_file(
                    self.candidate_root.joinpath(*_parts(change.path)),
                    link_code="sandbox_workspace_corrupt",
                    io_code="sandbox_workspace_corrupt",
                    changed_code="sandbox_workspace_corrupt",
                )[0]
            )
            if change.kind in ("modified", "deleted"):
                expected = base.get(change.path)
                base_bytes = base_contents.get(change.path, b"")
                if (
                    not isinstance(expected, SnapshotEntry)
                    or _sha256(base_bytes) != expected.sha256
                    or len(base_bytes) != expected.size
                ):
                    raise SandboxWriteError("sandbox_workspace_corrupt")
            else:
                base_bytes = b""
            if change.kind in ("modified", "added"):
                expected = current.get(change.path)
                if (
                    not isinstance(expected, SnapshotEntry)
                    or _sha256(candidate_bytes) != expected.sha256
                    or len(candidate_bytes) != expected.size
                ):
                    raise SandboxWriteError("sandbox_workspace_corrupt")
            text = _render_change(change, base_bytes, candidate_bytes)
            total += len(text.encode("utf-8"))
            if total > limit:
                raise SandboxWriteError("sandbox_diff_too_large")
            parts.append(text)
        diff_text = "".join(parts)
        resolved = tuple(changes)
        return SandboxDiff(
            resolved, diff_text, _patch_digest(resolved, diff_text), False
        )

    def discard(self) -> None:
        """删除私有副本；清理失败则重命名隔离并报稳定错误。"""

        _ensure_no_host_overlap(self._host_root, self.candidate_root)
        try:
            shutil.rmtree(self.candidate_root)
            return
        except FileNotFoundError:
            return
        except OSError:
            try:
                self.quarantine()
            except SandboxWriteError:
                pass
            raise SandboxWriteError("sandbox_workspace_cleanup_failed") from None

    def quarantine(self, *, suffix: str | None = None) -> Path:
        """把私有副本重命名隔离，绝不删除宿主内容。"""

        _ensure_no_host_overlap(self._host_root, self.candidate_root)
        marker = uuid.uuid4().hex[:8] if suffix is None else _safe_suffix(suffix)
        target = self.candidate_root.with_name(
            f"{self.candidate_root.name}.quarantined-{marker}"
        )
        try:
            os.replace(self.candidate_root, target)
        except OSError:
            raise SandboxWriteError("sandbox_workspace_cleanup_failed") from None
        return target

    def _baseline_contents(
        self, changes: Sequence[SandboxChange]
    ) -> dict[str, bytes]:
        needed = [change.path for change in changes if change.kind != "added"]
        if not needed:
            return {}
        with tempfile.TemporaryDirectory(prefix="koawa-sandbox-diff-") as home:
            git = _GitRunner(self._git_binary, home)
            blobs = _baseline_tree_blobs(
                git, self.candidate_root, self.baseline_ref
            )
            object_ids: list[str] = []
            for path in needed:
                object_id = blobs.get(path)
                if object_id is None:
                    raise SandboxWriteError("sandbox_workspace_corrupt")
                object_ids.append(object_id)
            contents = _read_git_blobs(git, self.candidate_root, object_ids)
        return {
            path: contents[object_id]
            for path, object_id in zip(needed, object_ids)
        }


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
    git = _resolve_git(git_binary)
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
            )
        if state != "initializing":
            raise SandboxWriteError("sandbox_workspace_corrupt")
        _clear_private_root(host, private)
    elif not _directory_empty(private):
        raise SandboxWriteError("sandbox_workspace_corrupt")

    _ensure_directory(private)
    with tempfile.TemporaryDirectory(prefix="koawa-sandbox-git-") as home:
        runner = _GitRunner(git, home)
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


# ---------------------------------------------------------------------------
# Scope enumeration and source copying
# ---------------------------------------------------------------------------


def _enumerate_scope(scope: ReadScope) -> list[tuple[tuple[str, ...], str]]:
    try:
        readable = scope.readable_files()
    except Exception as error:  # ScopeError is translated without importing it.
        code = getattr(error, "code", None)
        if code == "scope_file_limit_exceeded":
            raise SandboxWriteError(
                "sandbox_scope_file_count_exceeded"
            ) from None
        if isinstance(code, str) and code.startswith("scope_"):
            raise SandboxWriteError("sandbox_scope_unreadable") from None
        raise
    entries: dict[str, tuple[tuple[str, ...], str]] = {}
    for item in readable:
        value = getattr(item, "value", None)
        if not isinstance(value, str) or not value:
            raise SandboxWriteError("sandbox_workspace_corrupt")
        try:
            parts = relative_parts(value)
        except InvalidRelativePath:
            raise SandboxWriteError("sandbox_scope_path_forbidden") from None
        if not parts:
            continue
        relative = "/".join(parts)
        if any(part.casefold() == _GIT_DIRECTORY for part in parts):
            raise SandboxWriteError("sandbox_scope_path_forbidden")
        entries[relative] = (parts, relative)
    return [entries[key] for key in sorted(entries)]


def _source_size(
    host: Path, parts: Sequence[str], file_limit: int
) -> int:
    current = host
    for index, part in enumerate(parts):
        current = current / part
        try:
            info = current.lstat()
        except OSError:
            raise SandboxWriteError("sandbox_input_unreadable") from None
        if is_link_or_reparse(info):
            raise SandboxWriteError("sandbox_input_link_forbidden") from None
        if index < len(parts) - 1:
            if not stat.S_ISDIR(info.st_mode):
                raise SandboxWriteError("sandbox_input_unreadable") from None
        elif not stat.S_ISREG(info.st_mode):
            raise SandboxWriteError("sandbox_input_link_forbidden") from None
    try:
        resolved = current.resolve(strict=True)
    except OSError:
        raise SandboxWriteError("sandbox_scope_path_forbidden") from None
    if not is_within(os.fspath(resolved), os.fspath(host)):
        raise SandboxWriteError("sandbox_scope_path_forbidden")
    if info.st_size > file_limit:
        raise SandboxWriteError("sandbox_input_too_large")
    return int(info.st_size)


def _read_regular_file(
    path: Path,
    *,
    link_code: str,
    io_code: str,
    changed_code: str,
) -> tuple[bytes, os.stat_result]:
    """读取普通文件，拒绝链接/重解析点，并检测读取期间的身份变化。"""

    try:
        before = path.lstat()
    except OSError:
        raise SandboxWriteError(io_code) from None
    if is_link_or_reparse(before) or not stat.S_ISREG(before.st_mode):
        raise SandboxWriteError(link_code) from None
    flags = (
        os.O_RDONLY
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )
    try:
        descriptor = os.open(path, flags)
    except OSError:
        raise SandboxWriteError(io_code) from None
    try:
        opened = os.fstat(descriptor)
        if not stat.S_ISREG(opened.st_mode):
            raise SandboxWriteError(link_code)
        if (before.st_dev, before.st_ino) != (opened.st_dev, opened.st_ino):
            raise SandboxWriteError(changed_code)
        chunks: list[bytes] = []
        while True:
            chunk = os.read(descriptor, 1 << 20)
            if not chunk:
                break
            chunks.append(chunk)
        final = os.fstat(descriptor)
    except SandboxWriteError:
        raise
    except OSError:
        raise SandboxWriteError(io_code) from None
    finally:
        os.close(descriptor)
    try:
        after = path.lstat()
    except OSError:
        raise SandboxWriteError(changed_code) from None
    if is_link_or_reparse(after) or not stat.S_ISREG(after.st_mode):
        raise SandboxWriteError(changed_code) from None
    identity = lambda info: (  # noqa: E731 - local one-liner
        info.st_dev,
        info.st_ino,
        info.st_size,
        info.st_mtime_ns,
    )
    if identity(opened) != identity(final) or identity(final) != identity(after):
        raise SandboxWriteError(changed_code)
    data = b"".join(chunks)
    if len(data) != final.st_size:
        raise SandboxWriteError(changed_code)
    return data, final


# ---------------------------------------------------------------------------
# Private root, marker, and cleanup
# ---------------------------------------------------------------------------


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
    with tempfile.TemporaryDirectory(prefix="koawa-sandbox-git-") as home:
        runner = _GitRunner(git_binary, home)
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
    )


def _decode_snapshot(value: object) -> tuple[SnapshotEntry, ...]:
    """反序列化标记文件中的快照；非法路径/字段统一为候选损坏。"""

    if not isinstance(value, list):
        raise SandboxWriteError("sandbox_workspace_corrupt")
    entries: dict[str, SnapshotEntry] = {}
    for item in value:
        if not isinstance(item, dict):
            raise SandboxWriteError("sandbox_workspace_corrupt")
        path = item.get("path")
        digest = item.get("sha256")
        size = item.get("size")
        mode = item.get("mode")
        if (
            not isinstance(digest, str)
            or _SHA256_HEX.fullmatch(digest) is None
            or not isinstance(size, int)
            or isinstance(size, bool)
            or size < 0
            or mode not in (0o644, 0o755)
        ):
            raise SandboxWriteError("sandbox_workspace_corrupt")
        try:
            entry = SnapshotEntry(path, digest, size, mode)
        except SnapshotError:
            raise SandboxWriteError("sandbox_workspace_corrupt") from None
        if entry.path in entries:
            raise SandboxWriteError("sandbox_workspace_corrupt")
        entries[entry.path] = entry
    return tuple(entries[key] for key in sorted(entries))


def _snapshot_ref(snapshot: Sequence[SnapshotEntry]) -> str:
    return canonical_digest([entry.to_document() for entry in snapshot])


# ---------------------------------------------------------------------------
# Candidate scanning and diff rendering
# ---------------------------------------------------------------------------


def _scan_tree(root: Path) -> tuple[SnapshotEntry, ...]:
    entries: list[SnapshotEntry] = []
    pending: list[tuple[str, ...]] = [()]
    while pending:
        parts = pending.pop()
        directory = root.joinpath(*parts) if parts else root
        try:
            with os.scandir(directory) as iterator:
                children = list(iterator)
        except OSError:
            raise SandboxWriteError("sandbox_workspace_corrupt") from None
        for item in children:
            if item.name.casefold() == _GIT_DIRECTORY:
                continue
            child_parts = (*parts, item.name)
            try:
                info = item.stat(follow_symlinks=False)
            except OSError:
                raise SandboxWriteError("sandbox_workspace_corrupt") from None
            if is_link_or_reparse(info):
                raise SandboxWriteError("sandbox_workspace_corrupt")
            if stat.S_ISDIR(info.st_mode):
                pending.append(child_parts)
            elif stat.S_ISREG(info.st_mode):
                data, opened = _read_regular_file(
                    directory / item.name,
                    link_code="sandbox_workspace_corrupt",
                    io_code="sandbox_workspace_corrupt",
                    changed_code="sandbox_workspace_corrupt",
                )
                try:
                    entry = SnapshotEntry(
                        path="/".join(child_parts),
                        sha256=_sha256(data),
                        size=len(data),
                        mode=_canonical_mode(opened.st_mode),
                    )
                except SnapshotError:
                    raise SandboxWriteError("sandbox_workspace_corrupt") from None
                entries.append(entry)
            else:
                raise SandboxWriteError("sandbox_workspace_corrupt")
    entries.sort(key=lambda entry: entry.path)
    return tuple(entries)


def _render_change(
    change: SandboxChange, base_bytes: bytes, candidate_bytes: bytes
) -> str:
    if _is_binary(base_bytes) or _is_binary(candidate_bytes):
        return (
            f"Binary files a/{change.path} and b/{change.path} differ\n"
        )
    base_lines = base_bytes.decode("utf-8").splitlines(keepends=True)
    candidate_lines = candidate_bytes.decode("utf-8").splitlines(keepends=True)
    lines = list(
        difflib.unified_diff(
            base_lines,
            candidate_lines,
            fromfile=f"a/{change.path}",
            tofile=f"b/{change.path}",
            lineterm="",
        )
    )
    if not lines:
        return ""
    output: list[str] = []
    for line in lines:
        output.append(line)
        if not line.endswith(("\n", "\r")):
            output.append("\n")
    return "".join(output)


def _is_binary(data: bytes) -> bool:
    if b"\x00" in data:
        return True
    try:
        data.decode("utf-8", "strict")
    except UnicodeError:
        return True
    return False


def _patch_digest(changes: Sequence[SandboxChange], diff_text: str) -> str:
    document = {
        "schema_version": 1,
        "changes": [change.digest_document() for change in changes],
        "diff": diff_text,
    }
    return canonical_digest(document)


# ---------------------------------------------------------------------------
# Private Git plumbing
# ---------------------------------------------------------------------------


class _GitRunner:
    """Run Git only inside the private candidate with a fixed environment."""

    def __init__(self, executable: str, home: str) -> None:
        self.executable = executable
        self.home = home

    def run(
        self,
        root: Path,
        arguments: Sequence[str],
        *,
        input_bytes: bytes | None = None,
    ) -> bytes:
        environment = _git_environment(self.executable, self.home)
        argv = (
            self.executable,
            "-c",
            "core.autocrlf=false",
            "-c",
            "core.safecrlf=false",
            "-c",
            "core.hooksPath=",
            "-c",
            "core.attributesFile=",
            "-c",
            "core.excludesFile=",
            "-c",
            "commit.gpgsign=false",
            *arguments,
        )
        try:
            result = run_bounded(
                argv,
                cwd=root,
                environment=environment,
                timeout=_GIT_TIMEOUT_SECONDS,
                output_limit=_GIT_OUTPUT_LIMIT,
                failure_code="sandbox_git_failed",
                output_limit_code="sandbox_git_output_limit",
                input_bytes=input_bytes,
            )
        except AgentError as error:
            code = getattr(error, "code", "")
            raise SandboxWriteError(
                "sandbox_git_output_limit"
                if code == "sandbox_git_output_limit"
                else "sandbox_git_failed"
            ) from None
        if result.returncode != 0:
            raise SandboxWriteError("sandbox_git_failed")
        return result.stdout


def _resolve_git(git_binary: str | None) -> str:
    candidate = git_binary or shutil.which("git")
    if not candidate:
        raise SandboxWriteError("sandbox_git_unavailable")
    try:
        resolved = Path(candidate).resolve(strict=True)
    except (OSError, ValueError, RuntimeError):
        raise SandboxWriteError("sandbox_git_unavailable") from None
    if not resolved.is_file():
        raise SandboxWriteError("sandbox_git_unavailable")
    return str(resolved)


def _git_environment(git_binary: str, home: str) -> dict[str, str]:
    environment = {
        "PATH": str(Path(git_binary).parent),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_SYSTEM": os.devnull,
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_TEMPLATE_DIR": home,
        "HOME": home,
        "USERPROFILE": home,
        "XDG_CONFIG_HOME": home,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ASKPASS": "",
        "GIT_PAGER": "cat",
        "GIT_EXTERNAL_DIFF": "",
        "LC_ALL": "C",
        "GIT_AUTHOR_NAME": "Koawa Sandbox",
        "GIT_AUTHOR_EMAIL": "sandbox@koawa.invalid",
        "GIT_AUTHOR_DATE": _FIXED_GIT_DATE,
        "GIT_COMMITTER_NAME": "Koawa Sandbox",
        "GIT_COMMITTER_EMAIL": "sandbox@koawa.invalid",
        "GIT_COMMITTER_DATE": _FIXED_GIT_DATE,
    }
    for name in ("SYSTEMROOT", "WINDIR", "COMSPEC", "TEMP", "TMP"):
        value = os.environ.get(name)
        if value:
            environment[name] = value
    return environment


def _init_private_repository(git: _GitRunner, root: Path) -> None:
    """Initialize Git only inside the private candidate copy."""

    git.run(root, ("init", "--quiet", "."))
    dot_git = root / _GIT_DIRECTORY
    try:
        info = dot_git.lstat()
    except OSError:
        raise SandboxWriteError("sandbox_workspace_corrupt") from None
    if is_link_or_reparse(info) or not stat.S_ISDIR(info.st_mode):
        raise SandboxWriteError("sandbox_workspace_corrupt")


def _build_baseline(
    git: _GitRunner,
    root: Path,
    snapshot: Sequence[SnapshotEntry],
) -> str:
    blob_ids: dict[str, str] = {}
    if snapshot:
        request = "".join(entry.path + "\n" for entry in snapshot).encode("utf-8")
        output = git.run(
            root,
            ("hash-object", "-w", "--no-filters", "--stdin-paths"),
            input_bytes=request,
        )
        try:
            identifiers = output.decode("ascii", "strict").split()
        except UnicodeError:
            raise SandboxWriteError("sandbox_workspace_corrupt") from None
        if len(identifiers) != len(snapshot):
            raise SandboxWriteError("sandbox_workspace_corrupt")
        for entry, identifier in zip(snapshot, identifiers):
            if _GIT_OBJECT_ID.fullmatch(identifier) is None:
                raise SandboxWriteError("sandbox_workspace_corrupt")
            blob_ids[entry.path] = identifier
        index = "".join(
            f"{'100755' if entry.mode == 0o755 else '100644'} "
            f"{blob_ids[entry.path]}\t{entry.path}\n"
            for entry in snapshot
        ).encode("utf-8")
        git.run(root, ("update-index", "--index-info"), input_bytes=index)
    try:
        tree = git.run(root, ("write-tree",)).decode("ascii", "strict").strip()
    except UnicodeError:
        raise SandboxWriteError("sandbox_workspace_corrupt") from None
    if _GIT_OBJECT_ID.fullmatch(tree) is None:
        raise SandboxWriteError("sandbox_workspace_corrupt")
    try:
        commit = git.run(
            root,
            ("commit-tree", tree, "-m", _BASELINE_MESSAGE),
        ).decode("ascii", "strict").strip()
    except UnicodeError:
        raise SandboxWriteError("sandbox_workspace_corrupt") from None
    if _GIT_OBJECT_ID.fullmatch(commit) is None:
        raise SandboxWriteError("sandbox_workspace_corrupt")
    git.run(
        root,
        ("update-ref", f"refs/heads/{_BASELINE_BRANCH}", commit),
    )
    git.run(
        root,
        ("symbolic-ref", "HEAD", f"refs/heads/{_BASELINE_BRANCH}"),
    )
    return commit


def _verify_baseline(
    git: _GitRunner,
    root: Path,
    baseline_ref: str,
    snapshot: Sequence[SnapshotEntry],
) -> None:
    raw = git.run(
        root, ("ls-tree", "-r", "-z", baseline_ref)
    )
    records: list[tuple[str, str, str, str]] = []
    for record in raw.split(b"\x00"):
        if not record:
            continue
        try:
            metadata, path_bytes = record.split(b"\t", 1)
            mode, kind, object_id = metadata.split(b" ")
            path = path_bytes.decode("utf-8", "strict")
            mode_text = mode.decode("ascii", "strict")
            kind_text = kind.decode("ascii", "strict")
            identifier = object_id.decode("ascii", "strict")
        except (ValueError, UnicodeError):
            raise SandboxWriteError("sandbox_workspace_corrupt") from None
        records.append((path, mode_text, kind_text, identifier))
    expected = {entry.path: entry for entry in snapshot}
    if len(records) != len(expected):
        raise SandboxWriteError("sandbox_workspace_corrupt")
    blob_by_path: dict[str, str] = {}
    for path, mode_text, kind_text, identifier in records:
        entry = expected.get(path)
        if (
            entry is None
            or kind_text != "blob"
            or _GIT_OBJECT_ID.fullmatch(identifier) is None
            or mode_text
            != ("100755" if entry.mode == 0o755 else "100644")
        ):
            raise SandboxWriteError("sandbox_workspace_corrupt")
        blob_by_path[path] = identifier
    object_ids = [blob_by_path[entry.path] for entry in snapshot]
    contents = _read_git_blobs(git, root, object_ids)
    for entry, identifier in zip(snapshot, object_ids):
        data = contents[identifier]
        if len(data) != entry.size or _sha256(data) != entry.sha256:
            raise SandboxWriteError("sandbox_workspace_corrupt")


def _baseline_tree_blobs(
    git: _GitRunner, root: Path, baseline_ref: str
) -> dict[str, str]:
    raw = git.run(root, ("ls-tree", "-r", "-z", baseline_ref))
    blobs: dict[str, str] = {}
    for record in raw.split(b"\x00"):
        if not record:
            continue
        try:
            metadata, path_bytes = record.split(b"\t", 1)
            _mode, kind, object_id = metadata.split(b" ")
            path = path_bytes.decode("utf-8", "strict")
            identifier = object_id.decode("ascii", "strict")
        except (ValueError, UnicodeError):
            raise SandboxWriteError("sandbox_workspace_corrupt") from None
        if kind != b"blob" or _GIT_OBJECT_ID.fullmatch(identifier) is None:
            raise SandboxWriteError("sandbox_workspace_corrupt")
        blobs[path] = identifier
    return blobs


def _read_git_blobs(
    git: _GitRunner, root: Path, object_ids: Sequence[str]
) -> dict[str, bytes]:
    if not object_ids:
        return {}
    request = "".join(identifier + "\n" for identifier in object_ids).encode(
        "ascii"
    )
    raw = git.run(root, ("cat-file", "--batch"), input_bytes=request)
    contents: dict[str, bytes] = {}
    offset = 0
    for identifier in object_ids:
        newline = raw.find(b"\n", offset)
        if newline < 0:
            raise SandboxWriteError("sandbox_workspace_corrupt")
        header = raw[offset:newline].split(b" ")
        if len(header) != 3:
            raise SandboxWriteError("sandbox_workspace_corrupt")
        _object, kind, size_text = header
        try:
            size = int(size_text)
        except ValueError:
            raise SandboxWriteError("sandbox_workspace_corrupt") from None
        if kind != b"blob" or size < 0:
            raise SandboxWriteError("sandbox_workspace_corrupt")
        start = newline + 1
        end = start + size
        if end >= len(raw) or raw[end : end + 1] != b"\n":
            raise SandboxWriteError("sandbox_workspace_corrupt")
        contents[identifier] = raw[start:end]
        offset = end + 1
    if offset != len(raw):
        raise SandboxWriteError("sandbox_workspace_corrupt")
    return contents


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _parts(path: str) -> tuple[str, ...]:
    return tuple(path.split("/"))


def _ensure_directory(path: Path) -> None:
    try:
        path.mkdir(parents=True, exist_ok=True)
        os.chmod(path, 0o777)
    except OSError:
        raise SandboxWriteError("sandbox_write_failed") from None


def _chmod_directories(root: Path) -> None:
    """Make the private copy's directories writable by container user 65532."""

    try:
        os.chmod(root, 0o777)
        for directory, _names, _files in os.walk(root):
            if Path(directory).name == _GIT_DIRECTORY:
                continue
            os.chmod(directory, 0o777)
    except OSError:
        raise SandboxWriteError("sandbox_write_failed") from None


def _chmod_private_git(root: Path) -> None:
    """Private Git metadata is writable only inside the isolated copy."""

    dot_git = root / _GIT_DIRECTORY
    try:
        for directory, _names, files in os.walk(dot_git):
            os.chmod(directory, 0o777)
            for name in files:
                os.chmod(Path(directory) / name, 0o666)
    except OSError:
        raise SandboxWriteError("sandbox_write_failed") from None


def _positive_limit(value: object, code: str) -> int:
    if (
        not isinstance(value, int)
        or isinstance(value, bool)
        or value <= 0
    ):
        raise SandboxWriteError(code)
    return value


def _sha256(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _canonical_json(value: object) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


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
