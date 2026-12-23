"""`sandbox_write` 的值模型与稳定错误：常量、变更/差异/候选对象。

本模块是 sandbox_write 垂直切片的基座层：只放不可变数据、稳定错误码与
候选对象的公开行为签名。候选对象的扫描/差异/清理实现落在同级模块
（``sandbox_write_snapshot`` / ``sandbox_write_scope`` / ``sandbox_write_git``
/ ``sandbox_write_root``），方法内延迟导入以避免基座与上层形成模块级循环。

边界：只依赖标准库与同级 ``snapshot`` 的快照模型；不触授权、事件账本、Docker。
"""

from __future__ import annotations

import os
import re
import shutil
import tempfile
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Sequence

from .snapshot import SnapshotEntry, SnapshotError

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
_BASELINE_BRANCH = "seccode-baseline"
_BASELINE_MESSAGE = "seccode sandbox baseline"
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
    _git_run: Callable[..., bytes] | None = field(default=None, repr=False, compare=False)

    def snapshot(self) -> tuple[SnapshotEntry, ...]:
        """重新扫描候选文件；不读取宿主，也不修改任何文件。"""

        from .sandbox_write_snapshot import _scan_tree

        return _scan_tree(self.candidate_root)

    def diff(self, max_bytes: int = MAX_DIFF_BYTES) -> SandboxDiff:
        """相对基线生成 changes 与 unified diff；不依赖宿主 Git。"""

        from .sandbox_write_scope import _read_regular_file
        from .sandbox_write_snapshot import _patch_digest, _render_change
        from .sandbox_write_support import _parts, _positive_limit, _sha256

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

        from .sandbox_write_root import _ensure_no_host_overlap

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

        from .sandbox_write_root import _ensure_no_host_overlap, _safe_suffix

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
        from .sandbox_write_git import (
            _GitRunner,
            _baseline_tree_blobs,
            _read_git_blobs,
        )

        needed = [change.path for change in changes if change.kind != "added"]
        if not needed:
            return {}
        with tempfile.TemporaryDirectory(prefix="seccode-sandbox-diff-") as home:
            git = _GitRunner(self._git_binary, home, self._git_run)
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
