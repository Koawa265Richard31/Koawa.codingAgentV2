"""交付门的小工具：请求 ID 推导、文件模式规范化与静默清理。

``_require_ref`` / ``_check_limit`` 是值模型的纯校验，定义在
``delivery_models``（基座层）以避免反向依赖；这里原样再导出，保持「小工具
集中在一处」的调用习惯。本模块不做 I/O 决策、不解释审批状态。

边界：只依赖标准库与 ``delivery_models``。
"""

from __future__ import annotations

import json
import os
import stat
from uuid import NAMESPACE_URL, UUID, uuid5

from .delivery_models import (  # noqa: F401 - re-exported on purpose
    _check_limit,
    _require_ref,
)

__all__ = [
    "_check_limit",
    "_discard_temps",
    "_file_mode",
    "_request_id",
    "_require_ref",
    "_unlink_quietly",
]


def _request_id(workspace_ref: str, version: int, patch_digest: str) -> UUID:
    document = json.dumps(
        {
            "workspace_ref": workspace_ref,
            "version": version,
            "patch_digest": patch_digest,
        },
        ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        allow_nan=False,
    )
    return uuid5(NAMESPACE_URL, "koawa-v2:workspace-delivery:" + document)


def _file_mode(value: int) -> int:
    mode = stat.S_IMODE(value) & 0o7777
    return mode or 0o644


def _discard_temps(paths: list[str]) -> None:
    for path in paths:
        _unlink_quietly(path)


def _unlink_quietly(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass
