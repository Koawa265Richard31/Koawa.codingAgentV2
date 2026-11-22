"""任务级授权的声明规范化规则。

只做词法/类型检查，不读取文件系统、不触网、不持久化；类与错误类型在
``task_grant`` / ``write_scope_model``。任何失败都抛 ``TaskGrantError``。
"""

from __future__ import annotations

from uuid import UUID

from ..authorization.policy import Origin, PolicyError, origin_from_url
from ..patterns import (
    DATA_CATEGORY_PATTERN,
    REMOTE_PART_PATTERN,
    TASK_ID_PATTERN,
    TOOL_NAME_PATTERN,
)
from .scope import ScopeError, ScopePath
from .write_scope_model import TaskGrantError

# 授权词法边界的唯一来源在 ``koawa_agent_v2.patterns``；这里 re-export 保持
# 既有 ``workspace.task_grant_rules`` 导入路径不变，不允许再复制正则字面量。
_MAX_GRANT_ITEMS = 1024


def normalize_task_id(value: object) -> str:
    if isinstance(value, UUID):
        value = str(value)
    if not isinstance(value, str) or not TASK_ID_PATTERN.fullmatch(value):
        raise TaskGrantError("invalid_task_grant_id")
    return value


def require_same_task(value: object, expected: str) -> None:
    try:
        candidate = normalize_task_id(value)
    except TaskGrantError:
        raise TaskGrantError("task_grant_task_mismatch") from None
    if candidate != expected:
        raise TaskGrantError("task_grant_task_mismatch")


def normalize_read_paths(values: tuple[object, ...]) -> tuple[str, ...]:
    if len(values) > _MAX_GRANT_ITEMS:
        raise TaskGrantError("task_grant_too_large")
    normalized: set[str] = set()
    for value in values:
        if isinstance(value, ScopePath):
            normalized.add(value.value)
            continue
        try:
            normalized.add(ScopePath(value).value)  # type: ignore[arg-type]
        except ScopeError:
            raise TaskGrantError("invalid_task_grant_read_paths") from None
    return tuple(sorted(normalized))


def normalize_tool_names(values: tuple[object, ...]) -> tuple[str, ...]:
    if len(values) > _MAX_GRANT_ITEMS:
        raise TaskGrantError("task_grant_too_large")
    normalized: set[str] = set()
    for value in values:
        if not isinstance(value, str) or not TOOL_NAME_PATTERN.fullmatch(value):
            raise TaskGrantError("invalid_task_grant_tools")
        normalized.add(value)
    return tuple(sorted(normalized))


def normalize_network_destinations(
    values: tuple[object, ...],
) -> tuple[str, ...]:
    if len(values) > _MAX_GRANT_ITEMS:
        raise TaskGrantError("task_grant_too_large")
    normalized: set[str] = set()
    for value in values:
        if not isinstance(value, str):
            raise TaskGrantError("invalid_task_grant_network")
        try:
            normalized.add(origin_url(origin_from_url(value)))
        except (PolicyError, TypeError, ValueError):
            raise TaskGrantError("invalid_task_grant_network") from None
    return tuple(sorted(normalized))


def normalize_remote_operations(
    values: tuple[object, ...],
) -> tuple[tuple[str, str], ...]:
    if len(values) > _MAX_GRANT_ITEMS:
        raise TaskGrantError("task_grant_too_large")
    normalized: set[tuple[str, str]] = set()
    for value in values:
        if isinstance(value, str):
            if ":" not in value:
                raise TaskGrantError("invalid_task_grant_remote_operations")
            resource, action = value.split(":", 1)
        elif isinstance(value, (tuple, list)) and len(value) == 2:
            resource, action = value
        else:
            raise TaskGrantError("invalid_task_grant_remote_operations")
        if not (
            isinstance(resource, str)
            and isinstance(action, str)
            and REMOTE_PART_PATTERN.fullmatch(resource)
            and REMOTE_PART_PATTERN.fullmatch(action)
        ):
            raise TaskGrantError("invalid_task_grant_remote_operations")
        normalized.add((resource, action))
    return tuple(sorted(normalized))


def normalize_outbound_data(values: tuple[object, ...]) -> tuple[str, ...]:
    if len(values) > _MAX_GRANT_ITEMS:
        raise TaskGrantError("task_grant_too_large")
    normalized: set[str] = set()
    for value in values:
        if not isinstance(value, str) or not DATA_CATEGORY_PATTERN.fullmatch(
            value
        ):
            raise TaskGrantError("invalid_task_grant_outbound_data")
        normalized.add(value)
    return tuple(sorted(normalized))


def origin_url(origin: Origin) -> str:
    return f"https://{origin.authority}"


__all__ = [
    "DATA_CATEGORY_PATTERN",
    "REMOTE_PART_PATTERN",
    "TASK_ID_PATTERN",
    "TOOL_NAME_PATTERN",
    "normalize_network_destinations",
    "normalize_outbound_data",
    "normalize_read_paths",
    "normalize_remote_operations",
    "normalize_task_id",
    "normalize_tool_names",
    "origin_url",
    "require_same_task",
]
