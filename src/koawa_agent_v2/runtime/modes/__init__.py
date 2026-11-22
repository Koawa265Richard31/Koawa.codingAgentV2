"""工作区权限档位的运行时模式层。

按档位分模块：``read_only`` 的入口识别、读取范围、目录清单与工具注册入口落在
``read_only``；``sandbox_write`` 的策略与装配入口落在 ``sandbox_write``；
``user_trust`` 的挂载/会话授权与 OS 边界门落在 ``user_trust``；``workspace_write``
的声明、会话与写回入口落在 ``workspace_write``。装配层按配置选择模式即可。

``read_only`` 只向下依赖工作区纯模型层与标准库，导入本包即可用；其余档位按需
加载，避免只想读文件时连带拉起 Agent、交付或工具实现。本包不 import 装配/应用
层，也不在模块导入时拉起工具或 Git 采集实现。
"""

from __future__ import annotations

from typing import Final

from .read_only import ReadOnlyMode, ReadOnlyModeError

__all__ = [
    "USER_TRUST_MODE",
    "ReadOnlyMode",
    "ReadOnlyModeError",
    "SandboxWriteMode",
    "SandboxWriteModeError",
    "UserTrustMode",
    "WorkspaceBinding",
    "WorkspaceWriteSession",
    "WorkspaceWriteSpec",
    "build_workspace_write_mode",
]

#: 非 read_only 档位的按需导出；导入本包本身不会触发这些模块。
_LAZY_EXPORTS: Final[dict[str, str]] = {
    "SandboxWriteMode": ".sandbox_write",
    "SandboxWriteModeError": ".sandbox_write",
    "WorkspaceBinding": ".sandbox_write",
    "USER_TRUST_MODE": ".user_trust",
    "UserTrustMode": ".user_trust",
    "WorkspaceWriteSession": ".workspace_write",
    "WorkspaceWriteSpec": ".workspace_write",
    "build_workspace_write_mode": ".workspace_write",
}


def __getattr__(name: str) -> object:
    """按需加载非 read_only 档位，保持包导入的依赖面最小。"""

    module_name = _LAZY_EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from importlib import import_module

    module = import_module(module_name, __name__)
    value = getattr(module, name)
    globals()[name] = value
    return value
