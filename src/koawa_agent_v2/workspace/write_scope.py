"""工作区写范围与任务级授权的稳定公开入口。

实现按职责拆分：

* :mod:`koawa_agent_v2.workspace.write_scope_model` — ``WriteScope`` 路径模型；
* :mod:`koawa_agent_v2.workspace.task_grant` — 五维 ``TaskGrant``；
* :mod:`koawa_agent_v2.workspace.write_digest` — 写范围摘要。

本模块只做 re-export，保持既有 ``workspace.write_scope`` 导入路径稳定。
"""

from __future__ import annotations

from .task_grant import GrantDimension, PathGrant, TaskGrant
from .write_digest import write_scope_digest, write_scope_tree_digest
from .write_scope_model import (
    TaskGrantError,
    WriteScope,
    WriteScopeError,
)

__all__ = [
    "GrantDimension",
    "PathGrant",
    "TaskGrant",
    "TaskGrantError",
    "WriteScope",
    "WriteScopeError",
    "write_scope_digest",
    "write_scope_tree_digest",
]
