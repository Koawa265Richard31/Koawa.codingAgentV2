"""任务级五维授权：路径、工具、网络目的地、远端操作与出站数据。

五个维度彼此独立且默认拒绝；构造时只接受显式声明，不做任何环境、会话或
父任务的继承。它是纯模型：不持久化、不触网、不跑测试，``as_dict`` 只输出
JSON 安全字段，绝不包含宿主绝对路径、环境或凭据。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Iterable

from .scope import ScopePath
from .task_grant_rules import (
    _MAX_GRANT_ITEMS,
    normalize_network_destinations,
    normalize_outbound_data,
    normalize_read_paths,
    normalize_remote_operations,
    normalize_task_id,
    normalize_tool_names,
    origin_url,
    require_same_task,
)
from .write_scope_model import TaskGrantError, WriteScope


class GrantDimension(StrEnum):
    """任务级授权的五个独立维度；扩围一次只能命中其中一个。"""

    PATHS = "paths"
    TOOLS = "tools"
    NETWORK_DESTINATIONS = "network_destinations"
    REMOTE_OPERATIONS = "remote_operations"
    OUTBOUND_DATA = "outbound_data"


# 维度短名只是调用便利，不改变任何授权语义。
_DIMENSION_ALIASES = MappingProxyType({
    "paths": GrantDimension.PATHS,
    "path": GrantDimension.PATHS,
    "tools": GrantDimension.TOOLS,
    "tool": GrantDimension.TOOLS,
    "network": GrantDimension.NETWORK_DESTINATIONS,
    "network_destination": GrantDimension.NETWORK_DESTINATIONS,
    "network_destinations": GrantDimension.NETWORK_DESTINATIONS,
    "remote": GrantDimension.REMOTE_OPERATIONS,
    "remote_operation": GrantDimension.REMOTE_OPERATIONS,
    "remote_operations": GrantDimension.REMOTE_OPERATIONS,
    "outbound": GrantDimension.OUTBOUND_DATA,
    "outbound_data": GrantDimension.OUTBOUND_DATA,
})


@dataclass(frozen=True, slots=True)
class PathGrant:
    """路径维度：读路径与写范围分立，读路径永远推导不出写权限。"""

    read_paths: tuple[str, ...] = ()
    write_scope: WriteScope | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.read_paths, tuple):
            raise TaskGrantError("invalid_task_grant_read_paths")
        object.__setattr__(
            self, "read_paths", normalize_read_paths(self.read_paths)
        )
        if self.write_scope is not None and not isinstance(
            self.write_scope, WriteScope
        ):
            raise TaskGrantError("invalid_task_grant_write_scope")

    @property
    def write_paths(self) -> tuple[str, ...]:
        """写范围已授权的相对路径；没有写范围时为空。"""
        if self.write_scope is None:
            return ()
        return tuple(entry.value for entry in self.write_scope.entries)

    def authorizes_write(self, path: str | ScopePath) -> bool:
        """写权限只由 :class:`WriteScope` 判定；没有写范围一律 False。"""
        if self.write_scope is None:
            return False
        try:
            return self.write_scope.contains(path)
        except (TypeError, ValueError):
            return False

    def as_dict(self) -> dict[str, Any]:
        """返回可直接 JSON 序列化的字段视图（只有相对路径）。"""
        return {
            "read_paths": list(self.read_paths),
            "write_paths": list(self.write_paths),
        }


@dataclass(frozen=True, slots=True)
class TaskGrant:
    """任务级五维授权；所有维度默认拒绝，扩围一次只改一个维度。"""

    task_id: str
    paths: PathGrant = field(default_factory=PathGrant)
    tools: tuple[str, ...] = ()
    network_destinations: tuple[str, ...] = ()
    remote_operations: tuple[tuple[str, str], ...] = ()
    outbound_data: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "task_id", normalize_task_id(self.task_id))
        if not isinstance(self.paths, PathGrant):
            raise TaskGrantError("invalid_task_grant_paths")
        if not isinstance(self.tools, tuple):
            raise TaskGrantError("invalid_task_grant_tools")
        if not isinstance(self.network_destinations, tuple):
            raise TaskGrantError("invalid_task_grant_network")
        if not isinstance(self.remote_operations, tuple):
            raise TaskGrantError("invalid_task_grant_remote_operations")
        if not isinstance(self.outbound_data, tuple):
            raise TaskGrantError("invalid_task_grant_outbound_data")
        object.__setattr__(self, "tools", normalize_tool_names(self.tools))
        object.__setattr__(
            self,
            "network_destinations",
            normalize_network_destinations(self.network_destinations),
        )
        object.__setattr__(
            self,
            "remote_operations",
            normalize_remote_operations(self.remote_operations),
        )
        object.__setattr__(
            self, "outbound_data", normalize_outbound_data(self.outbound_data)
        )

    def authorizes_tool(self, tool_name: str) -> bool:
        """内置或 MCP 工具名是否在本任务显式授予。"""
        return isinstance(tool_name, str) and tool_name in self.tools

    def authorizes_network(self, url: str) -> bool:
        """HTTPS 目标是否命中原产地白名单；非法 URL 一律 False。"""
        if not self.network_destinations or not isinstance(url, str):
            return False
        from ..authorization.policy import PolicyError, origin_from_url

        try:
            origin = origin_from_url(url)
        except (PolicyError, TypeError, ValueError):
            return False
        return origin_url(origin) in self.network_destinations

    def authorizes_remote(
        self, resource: str, action: str | None = None
    ) -> bool:
        """远端资源/动作是否已授予（``resource:action`` 或二元参数）。"""
        if not isinstance(resource, str):
            return False
        if action is None and ":" in resource:
            resource, action = resource.split(":", 1)
        if action is None:
            return any(item[0] == resource for item in self.remote_operations)
        return (
            isinstance(action, str)
            and (resource, action) in self.remote_operations
        )

    def allow_outbound(self, category: str) -> bool:
        """数据类别是否被允许发送给远端。"""
        return isinstance(category, str) and category in self.outbound_data

    def authorizes_write(self, path: str | ScopePath) -> bool:
        """写权限委托给 :class:`WriteScope`，读路径不产生写权限。"""
        return self.paths.authorizes_write(path)

    def with_expansion(
        self,
        dimension: GrantDimension | str,
        items: Iterable[object],
        *,
        task_id: object,
    ) -> "TaskGrant":
        """返回仅扩展一个维度的新授权；绑定其他任务的请求直接拒绝。"""
        require_same_task(task_id, self.task_id)
        resolved = _resolve_dimension(dimension)
        expanded = _expansion_items(items)
        if resolved is GrantDimension.PATHS:
            paths = PathGrant(
                read_paths=tuple(
                    sorted(set(self.paths.read_paths) | set(
                        normalize_read_paths(expanded)
                    ))
                ),
                write_scope=self.paths.write_scope,
            )
            return self._replace(paths=paths)
        if resolved is GrantDimension.TOOLS:
            tools = tuple(
                sorted(set(self.tools) | set(normalize_tool_names(expanded)))
            )
            return self._replace(tools=tools)
        if resolved is GrantDimension.NETWORK_DESTINATIONS:
            network = tuple(
                sorted(set(self.network_destinations) | set(
                    normalize_network_destinations(expanded)
                ))
            )
            return self._replace(network_destinations=network)
        if resolved is GrantDimension.REMOTE_OPERATIONS:
            remote = tuple(
                sorted(set(self.remote_operations) | set(
                    normalize_remote_operations(expanded)
                ))
            )
            return self._replace(remote_operations=remote)
        outbound = tuple(
            sorted(set(self.outbound_data) | set(
                normalize_outbound_data(expanded)
            ))
        )
        return self._replace(outbound_data=outbound)

    def _replace(self, **changes: object) -> "TaskGrant":
        values: dict[str, object] = {
            "task_id": self.task_id,
            "paths": self.paths,
            "tools": self.tools,
            "network_destinations": self.network_destinations,
            "remote_operations": self.remote_operations,
            "outbound_data": self.outbound_data,
        }
        values.update(changes)
        return TaskGrant(**values)  # type: ignore[arg-type]

    def as_dict(self) -> dict[str, Any]:
        """返回可直接 JSON 序列化的五维视图。"""
        return {
            "task_id": self.task_id,
            "paths": self.paths.as_dict(),
            "tools": list(self.tools),
            "network_destinations": list(self.network_destinations),
            "remote_operations": [
                {"resource": resource, "action": action}
                for resource, action in self.remote_operations
            ],
            "outbound_data": list(self.outbound_data),
        }


def _resolve_dimension(value: object) -> GrantDimension:
    if isinstance(value, GrantDimension):
        return value
    if isinstance(value, str):
        resolved = _DIMENSION_ALIASES.get(value)
        if resolved is not None:
            return resolved
        raise TaskGrantError("task_grant_dimension_unknown")
    raise TaskGrantError("invalid_task_grant_dimension")


def _expansion_items(items: object) -> tuple[object, ...]:
    if isinstance(items, (str, bytes, bytearray)):
        items = (items,)
    if isinstance(items, (PathGrant, WriteScope, TaskGrant)):
        raise TaskGrantError("invalid_task_grant_expansion")
    try:
        extracted = tuple(items)  # type: ignore[arg-type]
    except TypeError:
        raise TaskGrantError("invalid_task_grant_expansion") from None
    if len(extracted) > _MAX_GRANT_ITEMS:
        raise TaskGrantError("task_grant_too_large")
    return extracted


__all__ = [
    "GrantDimension",
    "PathGrant",
    "TaskGrant",
    "TaskGrantError",
]
