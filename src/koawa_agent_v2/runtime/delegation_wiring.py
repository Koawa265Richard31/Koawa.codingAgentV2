"""委派执行面的装配接线：seal 前注册工具，装配尾部回填运行时。

``dispatch_child_task`` 必须在 registry seal（第一次 ``definitions()`` 或
``AgentLoop`` 构造）之前注册，而 ``ThreadDelegationRuntime`` 依赖装配完成后
才存在的 model client 与 worker 工厂。因此 handler 通过 holder 惰性解析：
装配期只注册一个读 holder 的 handler，装配尾部 ``attach(assembled)`` 后再把
运行时放进 holder。零新事件、零第二套状态机、零模式分支。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field

from ..execution.loop import ToolExecutionContext, ToolExecutionResult
from ..tools.schema import ToolSpec
from .delegation import (
    DelegationArguments,
    DelegationTool,
    ThreadDelegationRuntime,
)

DISPATCH_CHILD_TASK_SPEC = ToolSpec(
    "dispatch_child_task",
    "把一项只读调研派给子 Agent，同步等它完成。子 Agent 只能用只读工具"
    "（list_files/read_file/search_text/repo_map/git_status/git_diff）读仓库并"
    "交回结论：它不能修改文件、运行测试或再派单，需要改动时由你自己做。"
    "task 写清要查什么、要什么形式的结论；paths 是建议它优先查看的路径；"
    "tools 是允许它使用的只读工具子集，留空表示全部；scopes 必须是父权限的"
    "子集。",
    DelegationArguments,
    {
        "type": "object",
        "properties": {
            # 上限与邮箱 body_ref 一致：更长的任务会被明确拒绝，而不是被截断。
            "task": {"type": "string", "minLength": 1, "maxLength": 2048},
            "paths": {
                "type": "array",
                "items": {"type": "string", "minLength": 1, "maxLength": 512},
                "maxItems": 64,
            },
            "tools": {
                "type": "array",
                "items": {"type": "string", "minLength": 1, "maxLength": 128},
                "maxItems": 64,
            },
            "scopes": {
                "type": "array",
                "items": {"type": "string", "minLength": 1, "maxLength": 128},
                "maxItems": 16,
            },
        },
        "required": ["task"],
        "additionalProperties": False,
    },
)


@dataclass(frozen=True, slots=True)
class DelegationHolder:
    """单槽 holder：注册期创建，装配尾部回填唯一的委派运行时。"""

    _runtime: list = field(default_factory=list)

    @property
    def attached(self) -> bool:
        return bool(self._runtime)

    def attach(self, delegation: ThreadDelegationRuntime) -> None:
        if self._runtime:
            raise RuntimeError("delegation_holder_already_attached")
        self._runtime.append(delegation)

    def resolve(self) -> ThreadDelegationRuntime | None:
        return self._runtime[0] if self._runtime else None


class _HolderDelegationHandler:
    """注册期 handler：每次调用都从 holder 读取装配完成后的运行时。"""

    def __init__(self, holder: DelegationHolder) -> None:
        self._holder = holder

    def __call__(
        self,
        arguments: DelegationArguments,
        *,
        context: ToolExecutionContext,
    ) -> ToolExecutionResult:
        delegation = self._holder.resolve()
        if delegation is None:
            return ToolExecutionResult(
                json.dumps(
                    {"error": {"code": "delegation_unavailable"}},
                    ensure_ascii=False,
                    sort_keys=True,
                ),
                is_error=True,
            )
        return DelegationTool(delegation)(arguments, context=context)


def delegation_registrar(holder: DelegationHolder):
    """返回 registry 构建期 registrar（必须在 seal 之前调用一次）。"""

    def register(registry) -> None:
        registry.register(
            DISPATCH_CHILD_TASK_SPEC,
            _HolderDelegationHandler(holder),
        )

    return register


def build_delegation(
    control,
    runtime,
    *,
    client,
    provider: str,
    model: str,
    max_in_flight: int | None,
    build_worker=None,
    child_workspace=None,
) -> ThreadDelegationRuntime:
    """构造线程级委派运行时；不签发 Agent、不产生任何事件。

    ``build_worker`` 与 ``child_workspace`` 只为装配层的调用点保留，都不转发：
    子回合的 worker 工厂由 ``attach(assembled)`` 按只读工具面从装配结果上派生
    （没 attach 时子回合以 ``delegation:worker_not_attached`` 失败闭合）；v1
    的子回合是只读调研，与父回合读同一棵树，不准备子工作区。
    """

    if control is None:
        raise TypeError("control must be AgentControlPlane")
    del build_worker, child_workspace
    return ThreadDelegationRuntime(
        control,
        runtime,
        client=client,
        provider=provider,
        model=model,
        max_in_flight=max_in_flight,
    )


__all__ = [
    "DISPATCH_CHILD_TASK_SPEC",
    "DelegationHolder",
    "build_delegation",
    "delegation_registrar",
]
