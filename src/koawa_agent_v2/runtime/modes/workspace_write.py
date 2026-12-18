"""工作区写档位的模式入口：会话与构造入口。

本模块是薄编排层：声明/授权规范化在 ``workspace_write_spec``，写范围模型、
基线快照、候选 worktree、写回门与出口白名单分别由
``workspace.write_scope`` / ``workspace.write_worktrees`` / ``workspace.write_back``
与 ``security.egress_allowlist`` 实现；这里只按会话生命周期把它们组合起来。

* :class:`WorkspaceWriteSpec` 是纯声明（由 ``workspace_write_spec`` 提供），
  本模块 re-export 保持既有导入路径。
* :class:`WorkspaceWriteSession` 记住每个 ``(agent_id, run_id)`` 的候选 worktree
  与基线写范围摘要；写回时补齐基线摘要并交给写回引擎。
* :func:`build_workspace_write_mode` 是唯一构造入口；模式分派留在装配层，本模块
  只在被选中时构造。错误码稳定、内容无关，不回显宿主绝对路径。

装配契约（integration lane 必须实现，见 :data:`WIRING_REQUIREMENTS`）：每个 agent
的 resolver、补丁/读取工具注册表与测试 runner 都以 ``prepare_root`` /
``prepare_child`` 返回的候选路径为根；``apply_patch`` 只把补丁交给
:meth:`WorkspaceWriteSession.write_back`，不直接写宿主；``config.repo`` 仅作为
基线捕获与写回目标。
"""

from __future__ import annotations

import os
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Final
from uuid import UUID

from ...authorization.policy import PolicyEngine, PolicyRule
from ...errors import AgentError
from ...path_rules import is_within
from ...security.egress_allowlist import EgressAllowlist
from ...workspace.effects import WorkspaceEffectStore
from ...workspace.store import AgentWorkspaceStore
from ...workspace.worktree import WorktreeManager
from ...workspace.write_back import (
    WriteBackEngine,
    WriteBackRequest,
    WriteBackResult,
)
from ...workspace.write_scope import (
    TaskGrant,
    WriteScope,
    write_scope_digest,
    write_scope_tree_digest,
)
from ...workspace.write_worktrees import WorkspaceBaseline, WorkspaceWriteWorktrees
from .wiring import ModeWiring, WiringCall
from .workspace_write_spec import WorkspaceWriteSpec, declared_task_grant

DEFAULT_OWNER_ID: Final[str] = "workspace-write"

#: 本档位交给 integration lane 的装配需求；模式模块本身不实现装配。
WIRING_REQUIREMENTS: Final[str] = (
    "(1) 选中本档位后，按 agent 调用 prepare_root/prepare_child 取得候选 worktree；"
    "该 agent 的 WorkspacePathResolver、补丁/读取工具注册表与测试 runner 必须全部"
    "以候选路径为根重建，不得沿用 config.repo 的宿主根。"
    "(2) apply_patch 不得直接写宿主：补丁必须构造 WriteBackRequest 交给 "
    "session.write_back，由三条件门决定是否整份写回宿主 repo。"
    "(3) 测试在断网容器内针对同一候选执行；回执必须绑定基线摘要（会话准备值）与 "
    "tested_scope_digest=session.scope_digest(candidate)，写回前候选与宿主基线"
    "不得更换。"
    "(4) config.repo 仅作为基线捕获与写回目标，不得作为写代理的工具或测试根；"
    "MCP 与网络按 TaskGrant 五维授权。"
)

#: 本档位的机器可校验装配事实：源符号 → 生产调用方。
WIRING: Final[ModeWiring] = ModeWiring(
    mode="workspace_write",
    production_calls=(
        WiringCall(
            source_module="koawa_agent_v2.runtime.modes.workspace_write",
            symbol="build_workspace_write_mode",
            caller_module="koawa_agent_v2.runtime.assembly",
        ),
        WiringCall(
            source_module="koawa_agent_v2.runtime.modes.workspace_write",
            symbol="WorkspaceWriteSession.prepare_root",
            caller_module="koawa_agent_v2.runtime.assembly",
        ),
        WiringCall(
            source_module="koawa_agent_v2.runtime.modes.workspace_write",
            symbol="WorkspaceWriteSession.prepare_child",
            caller_module="koawa_agent_v2.runtime.modes.workspace_write_delivery",
        ),
        WiringCall(
            source_module="koawa_agent_v2.runtime.modes.workspace_write",
            symbol="WorkspaceWriteSession.write_back",
            caller_module="koawa_agent_v2.runtime.modes.workspace_write_delivery",
        ),
        WiringCall(
            source_module="koawa_agent_v2.runtime.modes.workspace_write",
            symbol="WorkspaceWriteSession.egress_policy",
            caller_module="koawa_agent_v2.runtime.modes.workspace_write_delivery",
        ),
        WiringCall(
            source_module="koawa_agent_v2.runtime.modes.facade",
            symbol="ModeRuntimeFacade.finalize_workspace_write",
            caller_module="koawa_agent_v2.runtime.app_turns",
        ),
    ),
)

__all__ = [
    "DEFAULT_OWNER_ID",
    "WIRING",
    "WIRING_REQUIREMENTS",
    "PreparedWorkspace",
    "WorkspaceWriteSession",
    "WorkspaceWriteSpec",
    "build_workspace_write_mode",
]


@dataclass(frozen=True, slots=True)
class PreparedWorkspace:
    """一条已准备的候选记录：路径、基线与基线写范围摘要。

    交付接线（``workspace_write_delivery``）只读消费本模型；候选 worktree
    与基线的创建仍只发生在 :class:`WorkspaceWriteSession`。
    """

    path: Path
    baseline: WorkspaceBaseline
    baseline_scope_digest: str


class WorkspaceWriteSession:
    """一次工作区写任务的模式会话；协作者由 :func:`build_workspace_write_mode` 注入。"""

    def __init__(
        self,
        *,
        spec: WorkspaceWriteSpec,
        write_scope: WriteScope,
        worktrees: WorkspaceWriteWorktrees,
        engine: WriteBackEngine,
        egress: EgressAllowlist,
        grant: TaskGrant | None = None,
        store: AgentWorkspaceStore | None = None,
        effects: WorkspaceEffectStore | None = None,
        worktree_manager: WorktreeManager | None = None,
        git_binary: str | None = None,
    ) -> None:
        if not isinstance(spec, WorkspaceWriteSpec):
            raise TypeError("spec must be WorkspaceWriteSpec")
        if git_binary is not None and (
            not isinstance(git_binary, str) or not git_binary
        ):
            raise AgentError("invalid_workspace_write_git_binary")
        self.spec = spec
        self.write_scope = write_scope
        self.git_binary = git_binary
        self.grant = (
            declared_task_grant(spec, write_scope) if grant is None else grant
        )
        if not isinstance(self.grant, TaskGrant):
            raise TypeError("grant must be TaskGrant or None")
        self.worktrees = worktrees
        self.engine = engine
        self.egress = egress
        self.store = store
        self.effects = effects
        self.worktree_manager = worktree_manager
        self._prepared: dict[tuple[UUID, UUID], PreparedWorkspace] = {}
        self._root_identity: tuple[UUID, UUID] | None = None
        self._closed = False

    @property
    def test_environment(self) -> tuple[tuple[str, str], ...]:
        """宿主按声明提供的测试环境变量；只读，不读取进程环境。"""

        return self.spec.test_environment

    @property
    def offline(self) -> bool:
        """测试仍在断网容器内执行：本会话从不把测试切到宿主网络。"""

        return True

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def wiring(self) -> ModeWiring:
        """本档位的结构化装配声明；与模块级 :data:`WIRING` 是同一对象。"""
        return WIRING

    def prepare_root(self, *, agent_id: object, run_id: object) -> Path:
        """为根 Agent 采集基线并创建候选 worktree。"""

        self._require_open()
        agent, run = _identity(agent_id), _identity(run_id)
        baseline = self.worktrees.capture_baseline(
            authorized_paths=self.spec.effective_snapshot_paths,
            scope_digest=self._baseline_scope_digest,
        )
        path = Path(
            self.worktrees.create_root(agent_id=agent, run_id=run, baseline=baseline)
        )
        digest = baseline.baseline_scope_digest
        if not isinstance(digest, str):
            raise AgentError("workspace_snapshot_failed")
        self._prepared[(agent, run)] = PreparedWorkspace(path, baseline, digest)
        self._root_identity = (agent, run)
        return path

    def prepared(
        self, agent_id: object, run_id: object
    ) -> PreparedWorkspace | None:
        """按 ``(agent_id, run_id)`` 只读查询已准备的候选；未准备返回 None。"""

        return self._prepared.get((_identity(agent_id), _identity(run_id)))

    def root_identity(self) -> tuple[UUID, UUID] | None:
        """根 Agent 的 ``(agent_id, run_id)``；供中性门面在交付时定位候选。"""

        return self._root_identity

    def prepare_child(
        self,
        *,
        parent_agent_id: object,
        agent_id: object,
        run_id: object,
        parent_baseline_commit: str | None = None,
    ) -> Path:
        """以父级基线创建写子 Agent 的独立候选 worktree。"""

        self._require_open()
        parent_id = _identity(parent_agent_id)
        parent = self._prepared_for(parent_id)
        if parent is None:
            raise AgentError("workspace_write_parent_baseline_missing")
        agent, run = _identity(agent_id), _identity(run_id)
        baseline = self.worktrees.derive_child_baseline(
            parent.baseline, base_commit=_baseline_commit(parent_baseline_commit)
        )
        path = Path(
            self.worktrees.create_child(
                parent_agent_id=parent_id,
                agent_id=agent,
                run_id=run,
                baseline=baseline,
            )
        )
        self._prepared[(agent, run)] = PreparedWorkspace(
            path, baseline, parent.baseline_scope_digest
        )
        return path

    def scope_digest(self, root: str | os.PathLike[str]) -> str:
        """候选与宿主取同一写范围摘要；摘要只由声明路径决定。"""

        return write_scope_digest(
            Path(root), self.write_scope, git_binary=self.git_binary
        )

    def _baseline_scope_digest(self, commit: str) -> str:
        """把基线摘要绑定到 ``capture_baseline`` 生成的 tree。"""

        return write_scope_tree_digest(
            self.spec.repo_root,
            self.write_scope,
            commit,
            git_binary=self.git_binary,
        )

    def write_back(self, request: WriteBackRequest) -> WriteBackResult:
        """补齐请求的基线摘要后交给写回引擎；未准备的来源直接拒绝。"""

        self._require_open()
        if not isinstance(request, WriteBackRequest):
            raise TypeError("request must be WriteBackRequest")
        if self.grant.paths.write_scope is None:
            raise AgentError("workspace_write_scope_missing")
        prepared = self._prepared.get(
            (_identity(request.source_agent_id), _identity(request.run_id))
        )
        if prepared is None:
            raise AgentError("workspace_write_baseline_missing")
        if request.baseline_scope_digest != prepared.baseline_scope_digest:
            raise AgentError("workspace_write_scope_digest_mismatch")
        return self.engine.apply(
            replace(request, baseline_scope_digest=prepared.baseline_scope_digest)
        )

    def egress_policy(self, rules: Sequence[PolicyRule] = ()) -> PolicyEngine:
        """按声明的白名单与调用方授予的规则构造策略引擎。"""

        return self.egress.build_policy(tuple(rules))

    def close(self) -> None:
        """幂等关闭写回引擎持有的解析器。"""

        if self._closed:
            return
        self._closed = True
        self.engine.close()

    def _prepared_for(self, agent: UUID) -> PreparedWorkspace | None:
        matches = [
            entry for (owner, _), entry in self._prepared.items() if owner == agent
        ]
        if not matches:
            return None
        if len(matches) > 1:
            raise AgentError("workspace_write_parent_baseline_ambiguous")
        return matches[0]

    def _require_open(self) -> None:
        if self._closed:
            raise AgentError("workspace_write_session_closed")


def build_workspace_write_mode(
    spec: WorkspaceWriteSpec,
    *,
    event_store: object,
    managed_root: str | os.PathLike[str],
    owner_id: str = DEFAULT_OWNER_ID,
    git_binary: str | None = None,
) -> WorkspaceWriteSession:
    """构造本档位会话；只在装配层选中该模式时调用。"""

    if not isinstance(spec, WorkspaceWriteSpec):
        raise TypeError("spec must be WorkspaceWriteSpec")
    root = _managed_root(managed_root, spec.repo_root)
    effects = WorkspaceEffectStore(event_store)
    store = AgentWorkspaceStore(event_store, managed_root=root)
    manager = WorktreeManager(
        store,
        repo_root=spec.repo_root,
        git_binary=git_binary,
        effect_store=effects,
    )
    scope = WriteScope.create(spec.repo_root, spec.write_paths)
    grant = declared_task_grant(spec, scope)
    worktrees = WorkspaceWriteWorktrees(manager, owner_id=owner_id)
    engine = WriteBackEngine(
        spec.repo_root,
        scope,
        effects,
        manager.repository_identity_digest,
        owner_id=owner_id,
        git_binary=git_binary,
    )
    egress = EgressAllowlist.from_declaration(
        grant.network_destinations, proxy_available=spec.egress_proxy_available
    )
    return WorkspaceWriteSession(
        spec=spec,
        write_scope=scope,
        worktrees=worktrees,
        engine=engine,
        egress=egress,
        grant=grant,
        store=store,
        effects=effects,
        worktree_manager=manager,
        git_binary=git_binary,
    )


def _managed_root(value: object, repo_root: Path) -> Path:
    try:
        root = Path(value).resolve()
    except (TypeError, OSError, RuntimeError, ValueError):
        raise AgentError("workspace_write_managed_root_invalid") from None
    if not root.is_dir() or is_within(os.fspath(root), os.fspath(repo_root)):
        raise AgentError("workspace_write_managed_root_invalid")
    return root


def _baseline_commit(value: object) -> str | None:
    if value is None:
        return None
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 128
        or any(ord(char) < 33 or ord(char) == 127 for char in value)
    ):
        raise AgentError("invalid_workspace_write_parent_baseline")
    return value


def _identity(value: object) -> UUID:
    if isinstance(value, UUID):
        return value
    if isinstance(value, str):
        try:
            return UUID(value)
        except ValueError:
            pass
    raise AgentError("invalid_workspace_write_identity")
