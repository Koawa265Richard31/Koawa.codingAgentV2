"""工作区宿主身份与规范文件元数据的单点实现。

沙箱候选物化（``workspace.sandbox_write``）与交付门
（``workspace.sandbox_delivery``）必须对同一个宿主目录得到逐字节相同的身份
摘要；``sandbox.runtime.resolve_workspace_mount`` 也用同一份 schema v1 文档
生成容器挂载摘要。本模块集中文档形状与哈希口径，避免多层各自手写后漂移。

只依赖标准库；除调用方传入的 ``os.stat`` 结果外不访问文件系统，也不回显
宿主绝对路径。
"""

from __future__ import annotations

import hashlib
import json
import os

SCHEMA_VERSION = 1


def host_identity_document(
    resolved_root: str, info: os.stat_result
) -> dict[str, object]:
    """schema v1 身份文档：规范路径 + 设备 + 文件标识。"""

    return {
        "schema_version": SCHEMA_VERSION,
        "canonical_path": os.path.normcase(resolved_root),
        "device": int(info.st_dev),
        "inode": int(info.st_ino),
    }


def canonical_digest(document: object) -> str:
    """对 JSON 文档做确定性编码后取 sha256。"""

    encoded = json.dumps(
        document,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def canonical_mode(mode: int) -> int:
    """只保留可执行位的规范模式：``0o755`` / ``0o644``。"""

    return 0o755 if mode & 0o111 else 0o644


__all__ = [
    "SCHEMA_VERSION",
    "canonical_digest",
    "canonical_mode",
    "host_identity_document",
]
