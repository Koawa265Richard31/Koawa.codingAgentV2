"""工作区权限档位的纯词法枚举：stdlib-only 的叶子模块。

档位词汇由档位语义层使用，装配层（``runtime.config``）只负责把配置字符串
解析成这里的取值。它是一个不依赖任何运行时子系统的叶子：模式层与配置层都
可以向下引用，避免 ``runtime.modes.*`` 反向 import 装配层。

``None`` 表示“未配置”，不是第五种档位。
"""

from __future__ import annotations

from enum import StrEnum

__all__ = ["WorkspaceMode"]


class WorkspaceMode(StrEnum):
    """工作区权限档位：四值、无别名。"""

    READ_ONLY = "read_only"
    SANDBOX_WRITE = "sandbox_write"
    WORKSPACE_WRITE = "workspace_write"
    USER_TRUST = "user_trust"
