"""workspace_write 的声明式输入与五维授权规范化。

构造即校验，不产生文件系统或网络副作用；模式分派仍在装配层，本模块只在
被选中时由会话使用。
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Any

from ...errors import AgentError
from ...workspace.write_scope import PathGrant, TaskGrant, TaskGrantError

DEFAULT_TASK_ID: Final[str] = "workspace-write"
MAX_DECLARATION_CHARS: Final[int] = 4096
MAX_ENVIRONMENT_VALUE_CHARS: Final[int] = 4096
_ENVIRONMENT_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")

# 任务级授权模型的稳定错误码 → 本档位声明面的稳定错误码。映射只影响错误码
# 的命名空间，不改变任何授权语义；未列出的形状问题统一折叠为
# ``invalid_workspace_write_task_grant``。
_GRANT_ERROR_CODES = {
    "invalid_task_grant_id": "invalid_workspace_write_task_id",
    "invalid_task_grant_read_paths": "invalid_workspace_write_paths",
    "invalid_task_grant_write_scope": "invalid_workspace_write_write_scope",
    "invalid_task_grant_tools": "invalid_workspace_write_tools",
    "invalid_task_grant_network": "invalid_workspace_write_network_allowlist",
    "invalid_task_grant_remote_operations": "invalid_workspace_write_remote_operations",
    "invalid_task_grant_outbound_data": "invalid_workspace_write_outbound_data",
}


@dataclass(frozen=True, slots=True)
class WorkspaceWriteSpec:
    """本档位的声明式输入；构造即校验，不产生文件系统或网络副作用。"""

    repo_root: Path
    write_paths: tuple[str, ...]
    snapshot_paths: tuple[str, ...] = ()
    test_environment: tuple[tuple[str, str], ...] = ()
    network_allowlist: tuple[str, ...] = ()
    egress_proxy_available: bool = False
    tools: tuple[str, ...] = ()
    remote_operations: tuple[tuple[str, str], ...] = ()
    outbound_data: tuple[str, ...] = ()
    task_id: str = DEFAULT_TASK_ID

    def __post_init__(self) -> None:
        object.__setattr__(self, "repo_root", _declared_root(self.repo_root))
        object.__setattr__(
            self, "write_paths", _declared_texts(self.write_paths, "invalid_workspace_write_paths")
        )
        object.__setattr__(
            self, "snapshot_paths", _declared_texts(self.snapshot_paths, "invalid_workspace_write_paths")
        )
        object.__setattr__(self, "test_environment", _declared_environment(self.test_environment))
        object.__setattr__(
            self, "network_allowlist",
            _declared_texts(self.network_allowlist, "invalid_workspace_write_network_allowlist"),
        )
        if not isinstance(self.egress_proxy_available, bool):
            raise AgentError("invalid_workspace_write_egress_proxy")
        object.__setattr__(
            self, "tools", _declared_texts(self.tools, "invalid_workspace_write_tools")
        )
        object.__setattr__(
            self, "outbound_data",
            _declared_texts(self.outbound_data, "invalid_workspace_write_outbound_data"),
        )
        object.__setattr__(
            self, "remote_operations", _declared_remote_operations(self.remote_operations)
        )
        self._validate_task_grant()

    def _validate_task_grant(self) -> None:
        """用任务级授权模型校验并规范化五个维度；构造期不访问文件系统或网络。"""

        try:
            grant = TaskGrant(
                task_id=self.task_id,
                paths=PathGrant(read_paths=self.snapshot_paths or self.write_paths),
                tools=self.tools,
                network_destinations=self.network_allowlist,
                remote_operations=self.remote_operations,
                outbound_data=self.outbound_data,
            )
        except TaskGrantError as error:
            raise AgentError(
                _GRANT_ERROR_CODES.get(error.code, "invalid_workspace_write_task_grant")
            ) from None
        object.__setattr__(self, "task_id", grant.task_id)
        object.__setattr__(self, "tools", grant.tools)
        object.__setattr__(self, "network_allowlist", grant.network_destinations)
        object.__setattr__(self, "remote_operations", grant.remote_operations)
        object.__setattr__(self, "outbound_data", grant.outbound_data)

    @property
    def effective_snapshot_paths(self) -> tuple[str, ...]:
        """快照必须覆盖全部授权写路径；额外只读路径并入同一清单。"""

        return tuple(
            sorted(set(self.write_paths) | set(self.snapshot_paths))
        )


def declared_task_grant(spec: WorkspaceWriteSpec, write_scope: Any) -> TaskGrant:
    """把声明组装成任务级五维授权；写范围只来自显式 ``write_paths``。"""

    try:
        return TaskGrant(
            task_id=spec.task_id,
            paths=PathGrant(
                read_paths=spec.effective_snapshot_paths,
                write_scope=write_scope,
            ),
            tools=spec.tools,
            network_destinations=spec.network_allowlist,
            remote_operations=spec.remote_operations,
            outbound_data=spec.outbound_data,
        )
    except TaskGrantError as error:
        raise AgentError(
            _GRANT_ERROR_CODES.get(error.code, "invalid_workspace_write_task_grant")
        ) from None


def _declared_root(value: object) -> Path:
    if not isinstance(value, (str, os.PathLike)):
        raise AgentError("invalid_workspace_write_repo_root")
    try:
        return Path(value).resolve()
    except (OSError, RuntimeError, ValueError):
        raise AgentError("invalid_workspace_write_repo_root") from None


def _declared_texts(value: object, code: str) -> tuple[str, ...]:
    """只做声明检查：类型、长度与字面重复；路径合法性由写范围模型负责。"""

    if not isinstance(value, tuple):
        raise AgentError(code)
    seen: set[str] = set()
    for item in value:
        if (
            not isinstance(item, str)
            or not item
            or len(item) > MAX_DECLARATION_CHARS
            or any(ord(char) < 32 or ord(char) == 127 for char in item)
            or item in seen
        ):
            raise AgentError(code)
        seen.add(item)
    return value


def _declared_environment(value: object) -> tuple[tuple[str, str], ...]:
    """只接受显式 ``(name, value)`` 元组；Mapping、callable 与进程环境一律拒绝。"""

    if isinstance(value, Mapping) or callable(value) or not isinstance(value, tuple):
        raise AgentError("invalid_workspace_write_test_environment")
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, tuple) or len(item) != 2:
            raise AgentError("invalid_workspace_write_test_environment")
        name, text = item
        if not isinstance(name, str) or not _ENVIRONMENT_NAME.fullmatch(name):
            raise AgentError("invalid_workspace_write_test_environment")
        if not isinstance(text, str) or len(text) > MAX_ENVIRONMENT_VALUE_CHARS:
            raise AgentError("invalid_workspace_write_test_environment")
        if any(ord(char) < 32 or ord(char) == 127 for char in text):
            raise AgentError("invalid_workspace_write_test_environment")
        if name in seen:
            raise AgentError("invalid_workspace_write_test_environment")
        seen.add(name)
    return tuple(sorted(value))


def _declared_remote_operations(
    value: object,
) -> tuple[tuple[str, str], ...]:
    """只接受显式 ``(resource, action)`` 二元组声明，重复项稳定拒绝。"""

    if not isinstance(value, tuple):
        raise AgentError("invalid_workspace_write_remote_operations")
    seen: set[tuple[str, str]] = set()
    for item in value:
        if not isinstance(item, tuple) or len(item) != 2:
            raise AgentError("invalid_workspace_write_remote_operations")
        resource, action = item
        if not isinstance(resource, str) or not isinstance(action, str):
            raise AgentError("invalid_workspace_write_remote_operations")
        if (
            not resource
            or not action
            or len(resource) > MAX_DECLARATION_CHARS
            or len(action) > MAX_DECLARATION_CHARS
            or any(
                ord(char) < 32 or ord(char) == 127
                for char in resource + action
            )
            or item in seen
        ):
            raise AgentError("invalid_workspace_write_remote_operations")
        seen.add(item)
    return value


__all__ = [
    "DEFAULT_TASK_ID",
    "MAX_DECLARATION_CHARS",
    "MAX_ENVIRONMENT_VALUE_CHARS",
    "WorkspaceWriteSpec",
    "declared_task_grant",
]
