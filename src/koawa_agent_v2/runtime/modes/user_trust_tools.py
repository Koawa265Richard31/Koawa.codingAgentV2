"""把 user_trust 挂载授权适配成工具层 path gate。

工具注册由装配层负责；本模块只提供三个无状态 gate 工厂，让集成层把
:class:`UserTrustMode` 的读取/写入授权前置到任何 resolver 访问之前：

* :func:`read_gate` — ``read_file``，按文件校验；
* :func:`directory_gate` — ``list_files`` / ``search_text``，按目录校验；
* :func:`write_gate` — ``apply_patch``，只认挂载内写入。

gate 返回稳定错误结果或 ``None``；不读取正文、不回显宿主路径。扩围审批批准后
必须用返回的新 mode 重建 gate 与工具注册表，旧注册表不会自动扩权。
"""

from __future__ import annotations

from collections.abc import Callable

from ...execution.loop import ToolExecutionResult
from ...tools.errors import tool_error_result
from ...workspace.scope import ScopePathKind
from ...workspace.user_trust_mounts import UserTrustError
from .user_trust import UserTrustMode

PathGate = Callable[[str], ToolExecutionResult | None]


def read_gate(mode: UserTrustMode) -> PathGate:
    """``read_file`` 的挂载 gate：目标必须是挂载或已批准目标内的文件。"""
    return _read_gate(mode, ScopePathKind.FILE)


def directory_gate(mode: UserTrustMode) -> PathGate:
    """``list_files`` / ``search_text`` 的挂载 gate：目标必须是目录。"""
    return _read_gate(mode, ScopePathKind.DIRECTORY)


def write_gate(mode: UserTrustMode) -> PathGate:
    """``apply_patch`` 的挂载 gate：只授权挂载内写入，扩围不产生写权限。"""
    if not isinstance(mode, UserTrustMode):
        raise TypeError("mode must be UserTrustMode")

    def gate(path: str) -> ToolExecutionResult | None:
        try:
            mode.authorize_write(path)
        except UserTrustError as error:
            return tool_error_result(error.code)
        return None

    return gate


def _read_gate(mode: UserTrustMode, kind: ScopePathKind) -> PathGate:
    if not isinstance(mode, UserTrustMode):
        raise TypeError("mode must be UserTrustMode")

    def gate(path: str) -> ToolExecutionResult | None:
        try:
            mode.authorize_read(path, kind=kind)
        except UserTrustError as error:
            return tool_error_result(error.code)
        return None

    return gate


__all__ = ["PathGate", "directory_gate", "read_gate", "write_gate"]
