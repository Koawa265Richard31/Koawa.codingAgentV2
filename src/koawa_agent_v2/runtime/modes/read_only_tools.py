"""``read_only`` 档的工具绑定：只暴露经过 ReadScope 校验的 ``read_file``。

模式层只负责两件事：把 :class:`ReadScope` 的读取范围判断转换成模型可见的稳定
错误结果，以及把单个 ``read_file`` 工具注册到工具层。它不构造 MCP、补丁、
测试、Git 或计划工具，也不读取配置；返回值是普通的
:class:`RepositoryToolRegistry`，由装配层在关闭执行面时调用 ``close()``。

依赖方向保持在工具层之下：本模块允许 import ``workspace.scope`` 与
``tools.repository``，但工具层（``tools/repository.py``）不得反向 import 本模块
或任何 ``runtime.*``。
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import TypeAlias

from ...disclosure import DisclosureMode, DisclosureRecipient
from ...execution.loop import ToolExecutionResult
from ...tools.errors import tool_error_result
from ...tools.repository import (
    RepositoryToolLimits,
    RepositoryToolRegistry,
    register_read_file_tool,
)
from ...tools.registry import ToolRegistry
from ...tools.workspace import WorkspacePathResolver
from ...workspace.scope import ReadScope, ScopeError

ReadPathGate: TypeAlias = Callable[[str], ToolExecutionResult | None]

__all__ = ["build_read_only_registry", "register_read_only_tools"]


class _RootScopeMismatch(ValueError, TypeError):
    """root/resolver 与 scope 不同源；配对错误同时按值/类型错误暴露。"""


def build_read_only_registry(
    root: str | Path,
    scope: ReadScope,
    *,
    limits: RepositoryToolLimits | None = None,
    disclosure_mode: DisclosureMode = DisclosureMode.FULL,
    recipient: DisclosureRecipient | None = None,
) -> RepositoryToolRegistry:
    """为 ``read_only`` 档构建只含 ``read_file`` 的 Registry。

    ``root`` 必须与 ``scope`` 绑定的 root 相同（按解析后的实际路径比较）；两者
    来自独立参数却指向不同目录时拒绝构建，避免 scope 批准 B 的路径却从 A 读
    正文。``scope`` 决定模型的可读范围；``limits`` 同时决定 provider schema
    边界和 resolver 的硬限额。构建失败时关闭已经打开的 resolver，避免泄漏
    root handle。
    """
    if not isinstance(scope, ReadScope):
        raise TypeError("scope must be ReadScope")
    limits = limits or RepositoryToolLimits()
    if not isinstance(limits, RepositoryToolLimits):
        raise TypeError("limits must be RepositoryToolLimits")
    resolver = WorkspacePathResolver(
        root,
        hard_max_read_bytes=limits.max_file_bytes,
        hard_max_directory_scan_entries=limits.max_directory_scan_entries,
    )
    try:
        _require_matching_root(resolver, scope)
        registry = RepositoryToolRegistry(resolver)
        register_read_file_tool(
            registry,
            resolver,
            limits=limits,
            path_gate=_scope_gate(scope),
            disclosure_mode=disclosure_mode,
            recipient=recipient,
        )
        return registry
    except BaseException:
        resolver.close()
        raise


def register_read_only_tools(
    registry: ToolRegistry,
    resolver: WorkspacePathResolver,
    *,
    scope: ReadScope,
    limits: RepositoryToolLimits | None = None,
    disclosure_mode: DisclosureMode = DisclosureMode.FULL,
    recipient: DisclosureRecipient | None = None,
) -> None:
    """给已经持有 resolver 的调用方注册 ``read_only`` 的 ``read_file``。

    ``resolver`` 绑定的根必须与 ``scope`` 同源，否则拒绝注册。
    """
    if not isinstance(scope, ReadScope):
        raise TypeError("scope must be ReadScope")
    if not isinstance(resolver, WorkspacePathResolver):
        raise TypeError("resolver must be WorkspacePathResolver")
    _require_matching_root(resolver, scope)
    register_read_file_tool(
        registry,
        resolver,
        limits=limits,
        path_gate=_scope_gate(scope),
        disclosure_mode=disclosure_mode,
        recipient=recipient,
    )


def _require_matching_root(
    resolver: WorkspacePathResolver, scope: ReadScope
) -> None:
    """resolver 与 scope 必须绑定同一个解析后的 root，否则拒绝读取面。

    两者来自独立参数；不核对时 scope 可能批准 B 的路径、resolver 却从 A 读正文。
    比较的是两边构造时已经 ``resolve(strict=True)`` 的结果，因此符号链接写法
    不会造成误判。
    """
    if resolver.root != scope.root:
        raise _RootScopeMismatch("root must match scope root")


def _scope_gate(scope: ReadScope) -> ReadPathGate:
    """把 ``ReadScope.check`` 转换成模型可见的稳定错误结果。

    错误结果只携带 :class:`ScopeError` 的稳定错误码，不回显路径、root 或文件
    内容；放行时返回 ``None``，由工具层继续做控制路径过滤和读取。
    """

    def gate(path: str) -> ToolExecutionResult | None:
        if not isinstance(path, str):
            # 正常调用总是已通过 schema decode 的字符串；这里保持 gate 自身
            # 不因异常类型泄漏底层正文。
            return tool_error_result("invalid_scope_path")
        try:
            scope.check(path)
        except ScopeError as error:
            return tool_error_result(error.code)
        return None

    return gate
