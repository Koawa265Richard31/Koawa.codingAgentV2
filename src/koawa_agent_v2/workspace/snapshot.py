"""工作区文件快照的统一纯模型单点。

交付门（``workspace.sandbox_delivery``）与沙箱候选（``workspace.sandbox_write``）
各自维护过 ``SnapshotEntry`` / ``SandboxSnapshotEntry`` 两个同形模型。本模块
提供唯一的 :class:`SnapshotEntry`：相对 POSIX 路径、sha256、字节数与规范权限
位，并吸收交付侧严格的路径/字段校验与候选侧的 ``to_document``。

只依赖标准库与纯模型层 ``path_rules`` / ``identity``；不访问文件系统。
校验失败抛 :class:`SnapshotError`，调用方翻译为各自 lane 的公开错误码。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Final

from ..path_rules import InvalidRelativePath, relative_parts
from .identity import canonical_mode

_SHA256: Final[re.Pattern[str]] = re.compile(r"[0-9a-f]{64}")
_STABLE_CODE: Final[re.Pattern[str]] = re.compile(r"[a-z][a-z0-9_]{0,63}")
_GIT_COMPONENT: Final[str] = ".git"


class SnapshotError(ValueError):
    """快照模型校验失败；只携带稳定错误码。"""

    def __init__(self, code: str) -> None:
        if not isinstance(code, str) or _STABLE_CODE.fullmatch(code) is None:
            raise ValueError("invalid snapshot error code")
        self.code = code
        super().__init__(code)

    def __str__(self) -> str:
        return self.code


def canonical_snapshot_path(value: object) -> str:
    """校验并返回规范的相对 POSIX 路径（不含 ``.git`` 组件）。"""
    if not isinstance(value, str):
        raise SnapshotError("snapshot_path_invalid")
    try:
        parts = relative_parts(value)
    except InvalidRelativePath:
        raise SnapshotError("snapshot_path_invalid") from None
    if not parts or "\\" in value or "/".join(parts) != value:
        raise SnapshotError("snapshot_path_invalid")
    if any(part.casefold() == _GIT_COMPONENT for part in parts):
        raise SnapshotError("snapshot_path_invalid")
    return value


@dataclass(frozen=True, slots=True)
class SnapshotEntry:
    """文件快照的一项：相对 POSIX 路径、内容摘要、字节数与规范权限位。

    ``mode`` 统一归一到 ``0o755`` / ``0o644``（存在可执行位即可执行），使交付
    与候选两侧独立扫描得到的快照可以直接比较。
    """

    path: str
    sha256: str
    size: int
    mode: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "path", canonical_snapshot_path(self.path))
        if not isinstance(self.sha256, str) or _SHA256.fullmatch(self.sha256) is None:
            raise SnapshotError("snapshot_entry_invalid")
        if type(self.size) is not int or self.size < 0:
            raise SnapshotError("snapshot_entry_invalid")
        if type(self.mode) is not int or self.mode < 0:
            raise SnapshotError("snapshot_entry_invalid")
        object.__setattr__(self, "mode", canonical_mode(self.mode))

    def to_document(self) -> dict[str, object]:
        """返回可直接 JSON 序列化的字段视图。"""
        return {
            "path": self.path,
            "sha256": self.sha256,
            "size": self.size,
            "mode": self.mode,
        }


__all__ = ["SnapshotEntry", "SnapshotError", "canonical_snapshot_path"]
