"""`sandbox_write` 候选快照：扫描、标记解码、差异渲染与 patch 摘要。

``_scan_tree`` 是候选副本的唯一扫描口径：跳过任意层级 ``.git``，拒绝链接/
reparse point，只收录普通文件。差异文本对二进制文件输出 ``Binary files``，
文本按 unified diff 渲染；``_patch_digest`` 与交付门的绑定摘要同源。

边界：只依赖标准库、``difflib``、``..path_rules`` 的链接判定、同级
``identity`` 的规范摘要/模式、``snapshot`` 的模型、``sandbox_write_scope``
的有界读取与 ``sandbox_write_support`` 的小工具。
"""

from __future__ import annotations

import difflib
import os
import stat
from pathlib import Path
from typing import Sequence

from ..path_rules import is_link_or_reparse
from .identity import canonical_digest, canonical_mode as _canonical_mode
from .sandbox_write_models import (
    SandboxChange,
    SandboxWriteError,
    _GIT_DIRECTORY,
    _SHA256_HEX,
)
from .sandbox_write_scope import _read_regular_file
from .sandbox_write_support import _sha256
from .snapshot import SnapshotEntry, SnapshotError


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
