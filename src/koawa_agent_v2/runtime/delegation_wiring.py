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

from ..agents.graph import AgentError
from ..execution.loop import ToolExecutionContext, ToolExecutionResult
from ..tools.schema import ToolSpec
from .delegation import (
    DelegationArguments,
    DelegationTool,
    ThreadDelegationRuntime,
)

DISPATCH_CHILD_TASK_SPEC = ToolSpec(
    "dispatch_child_task",
    "把一项任务派给子 Agent，同步等它完成。mode 有两种。\n"
    "research（默认）是只读调研：子 Agent 只能用只读工具"
    "（list_files/read_file/search_text/repo_map/git_status/git_diff）读仓库并"
    "交回结论，它不能修改文件、运行测试或再派单，需要改动时由你自己做；"
    "paths 是建议它优先查看的路径。\n"
    "patch 是编码：子 Agent 在工作目录的一份隔离副本里用 "
    "list_files/search_text/read_file/apply_patch/run_test_profile 改代码并在"
    "副本上跑测试（不能再派单）。回合结束后它的改动被导成一份补丁交回给你，"
    "真实目录此时还没有变化——补丁已经试放验证过，把结果里的 patch_json 原样"
    "作为 patch_json 参数调用 apply_patch 即可落盘，不认可就不要调用。结果里的 "
    "tests 是它在副本上跑测试的证据，只说明它那一版副本；落盘后规定测试仍由"
    "你来跑。派单之后候选上有了别的写入的文件不会进补丁：结果里的 conflicts "
    "逐项列出 path、reason、operation 和子回合想改成的内容（content），你结合"
    "自己候选上的 git_diff 判断重叠后决定：抛弃、按当前内容构造补丁覆盖落盘，"
    "或基于更新后的候选重新派单。此时 paths 是允许它改动的"
    "范围（目录以 / 结尾，或完整的相对路径；留空 = 不限制），范围外的改动会让"
    "整份补丁被拒。\n"
    "task 写清要做什么、要什么形式的结论；tools 是允许它使用的工具子集，"
    "留空表示该模式下的全部；scopes 必须是父权限的子集。start 可选指定子回合"
    "副本的起点：commit 提交引用或本会话快照引用；省略保持当前父级工作目录。",
    DelegationArguments,
    {
        "type": "object",
        "properties": {
            # 上限与邮箱 body_ref 一致：更长的任务会被明确拒绝，而不是被截断。
            "task": {"type": "string", "minLength": 1, "maxLength": 2048},
            # 工具 schema 是 D3 子集,没有 enum:取值在 run_delegation 里校验,
            # 不认识的值以 delegation_mode_invalid 拒绝。
            "mode": {
                "type": "string",
                "minLength": 1,
                "maxLength": 16,
                "description": "research（默认，只读调研）或 patch（在隔离副本里改代码）。",
            },
            "paths": {
                "type": "array",
                "items": {"type": "string", "minLength": 1, "maxLength": 512},
                "maxItems": 64,
                "description": (
                    "research 下是建议优先查看的路径；patch 下是允许改动的"
                    "范围（目录以 / 结尾，或完整的相对路径）。"
                ),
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
            "start": {
                "type": "string",
                "maxLength": 512,
                "description": (
                    "可选起点（只对 mode=patch 有效）。省略或空串 = 派单那一刻"
                    "父级工作目录。\"commit:<ref>\"（或裸的 Git 引用）从指定"
                    "提交建立副本；\"snapshot:<id>\" 从本会话已捕获、含父级"
                    "未提交改动的快照建立副本。引用不可用、不是提交、快照已"
                    "回收或不属于本会话时派单被拒，不会启动子回合。"
                ),
            },
        },
        "required": ["task"],
        "additionalProperties": False,
    },
)


@dataclass(frozen=True, slots=True)
class CaptureWorkspaceSnapshotArguments:
    """``capture_workspace_snapshot`` 无参数。"""

    pass


CAPTURE_WORKSPACE_SNAPSHOT_SPEC = ToolSpec(
    "capture_workspace_snapshot",
    "把本会话父级当前工作目录(含未提交改动)捕获成一份工作区快照，供后续 "
    "dispatch_child_task 的 start 参数引用。无参数；返回的 start 字段形如 "
    "\"snapshot:<id>\"，其中 id 由本次调用生成并只属于本会话——把返回的 "
    "start 原样填进 dispatch_child_task 的 start 即可让编码子回合从这份快照"
    "(含你此刻未提交的改动)建立副本。子 Agent 不能捕获快照。",
    CaptureWorkspaceSnapshotArguments,
    {
        "type": "object",
        "properties": {},
        "required": [],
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


class _CaptureWorkspaceSnapshotTool:
    """``capture_workspace_snapshot`` 工具处理器:调用本会话运行时捕获快照。"""

    def __init__(self, delegation: ThreadDelegationRuntime) -> None:
        self._delegation = delegation

    def __call__(
        self,
        arguments: CaptureWorkspaceSnapshotArguments,
        *,
        context: ToolExecutionContext,
    ) -> ToolExecutionResult:
        try:
            start = self._delegation.capture_workspace_snapshot(
                turn_id=context.turn_id,
            )
        except AgentError as error:
            return ToolExecutionResult(
                json.dumps(
                    {"error": {"code": error.code}},
                    ensure_ascii=False, sort_keys=True,
                ),
                is_error=True,
            )
        return ToolExecutionResult(
            json.dumps({"start": start}, ensure_ascii=False, sort_keys=True)
        )


class _HolderCaptureSnapshotHandler:
    """注册期 handler:每次调用都从 holder 读取装配完成后的运行时。"""

    def __init__(self, holder: DelegationHolder) -> None:
        self._holder = holder

    def __call__(
        self,
        arguments: CaptureWorkspaceSnapshotArguments,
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
        return _CaptureWorkspaceSnapshotTool(delegation)(
            arguments, context=context,
        )


def delegation_registrar(holder: DelegationHolder):
    """返回 registry 构建期 registrar（必须在 seal 之前调用一次）。"""

    def register(registry) -> None:
        registry.register(
            DISPATCH_CHILD_TASK_SPEC,
            _HolderDelegationHandler(holder),
        )
        registry.register(
            CAPTURE_WORKSPACE_SNAPSHOT_SPEC,
            _HolderCaptureSnapshotHandler(holder),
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
    snapshot_root=None,
    disclosure_mode=None,
    recipient=None,
) -> ThreadDelegationRuntime:
    """构造线程级委派运行时；不签发 Agent、不产生任何事件。

    ``build_worker`` 与 ``child_workspace`` 只为装配层的调用点保留，都不转发：
    子回合的 worker 工厂由 ``attach(assembled)`` 按工具面从装配结果上派生
    （没 attach 时子回合以 ``delegation:worker_not_attached`` 失败闭合）。
    编码子回合的隔离副本同样在 attach 之后按需现拍，不走装配层那个旧的
    ``child_workspace`` provider。
    """

    if control is None:
        raise TypeError("control must be AgentControlPlane")
    del build_worker, child_workspace
    from ..disclosure import DEFAULT_DISCLOSURE_MODE

    return ThreadDelegationRuntime(
        control,
        runtime,
        client=client,
        provider=provider,
        model=model,
        max_in_flight=max_in_flight,
        snapshot_root=snapshot_root,
        disclosure_mode=(
            DEFAULT_DISCLOSURE_MODE
            if disclosure_mode is None
            else disclosure_mode
        ),
        recipient=recipient,
    )


__all__ = [
    "CAPTURE_WORKSPACE_SNAPSHOT_SPEC",
    "DISPATCH_CHILD_TASK_SPEC",
    "DelegationHolder",
    "build_delegation",
    "delegation_registrar",
]
