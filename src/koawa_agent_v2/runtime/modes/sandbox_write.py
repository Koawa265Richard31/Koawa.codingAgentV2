"""sandbox_write 档编排层：模式策略与装配入口，绝不直接写宿主文件。

本模块只做组合与策略：

- 用 :class:`~koawa_agent_v2.workspace.scope.ReadScope` 物化沙箱私有候选副本；
  副本、基线提交与清理由 :mod:`koawa_agent_v2.workspace.sandbox_write` 负责。
- 把补丁工具与测试运行器的根都绑定到同一个候选根；宿主根被显式拒绝，
  保证「读 / 打补丁 / 测试」针对同一候选。
- 交付审批由 :class:`ApprovalService` 的持久记录驱动；本模块只缓存未应用
  的请求文档/候选计划与其内容版本，并只接受持久记录产出的
  :class:`ApprovalDecision`，不再以裸 ``approved: bool`` 应用。请求文档的
  ``status`` 恒为常量 ``pending``，不承载审批生命周期；pending/denied/
  applied 等事实只来自 ApprovalService 记录（见
  :class:`~koawa_agent_v2.workspace.delivery_journal.DeliveryJournal`）。
  快照比较、交付锁与写回由
  :mod:`koawa_agent_v2.workspace.sandbox_delivery` 负责。本模块不复制审批
  服务本体，也不维护第二套决定状态机。
- 禁用 MCP，并且只向 F8 暴露父子派单所需的描述符；合并门仍在 F8，
  本模块不实现 merge、不复制源侧/父侧门。
- 交付准备的 lane 适配方法与交付门签名在
  :mod:`~koawa_agent_v2.runtime.modes.sandbox_write_lane`；稳定错误码与
  校验工具在 :mod:`~koawa_agent_v2.runtime.modes.sandbox_write_support`。
  两者都不反向依赖本模块。

``host_root`` 只用于身份与交付目标：它不会出现在任何返回 payload、绑定或
描述符里。所有失败都以带稳定错误码的 :class:`SandboxWriteModeError` 上报；
下层错误码原样保留，只把异常类型统一到模式边界。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Final

from ...approval_decision import ApprovalDecision, ApprovalSubjectKind
from ...errors import AgentError
from ...path_rules import overlaps
from ...workspace.sandbox_delivery import (
    DeliveryPlan,
    WorkspaceDeliveryError,
    deliver as _deliver_delivery,
)
from ...workspace.sandbox_write import (
    SandboxCandidate,
    SandboxWriteError,
    materialize_sandbox_candidate,
)
from ...workspace.scope import ReadScope
from .sandbox_write_lane import SandboxWriteLaneMixin, _discard_workspace

# 常量、稳定错误码与校验工具的唯一实现在 support 层；此处保留原有的模块级
# 名字，使 ``sandbox_write.<name>`` 的兼容面与拆分前一致。
from .sandbox_write_support import (
    _BINDING_INVALID,
    _BINDING_ROOT_MISMATCH,
    _CLEANUP_FAILED,
    _CONTRACT_INVALID,
    _DECISION_INVALID,
    _HOST_PATH_LEAKED,
    _HOST_ROOT_INVALID,
    _HOST_WRITE_FORBIDDEN,
    _KIND,
    _MCP_FORBIDDEN,
    _MODE,
    _MODE_DISCARDED,
    _MODE_REQUIRED,
    _NOT_PREPARED,
    _NO_CHANGES,
    _NO_CHANGE_CODES,
    _PAYLOAD_KEYS,
    _READ_SCOPE_REQUIRED,
    _RECEIPT_REQUIRED,
    _REQUEST_STATUS,
    _STATUS_APPLIED,
    _STATUS_DENIED,
    _TESTS_NOT_PASSED,
    _VERSION_MISMATCH,
    _MIN_LEAK_NEEDLE,
    _HEX64,
    _STABLE_CODE,
    SandboxWriteModeError,
    _candidate_of,
    _candidate_root,
    _content_key,
    _contains_path,
    _existing_directory,
    _first_value,
    _identity,
    _json_safe,
    _lower_code,
    _mode_name,
    _normalise_payload,
    _portable,
    _portable_path,
    _reject_host_path,
    _require_receipt,
    _resolved_path,
    _workspace_refs,
)
from .wiring import ModeWiring, WiringCall

__all__ = ["WIRING", "SandboxWriteMode", "SandboxWriteModeError", "WorkspaceBinding"]

#: 本档位的机器可校验装配事实：源符号 → 生产调用方。
WIRING: Final[ModeWiring] = ModeWiring(
    mode="sandbox_write",
    production_calls=(
        WiringCall(
            source_module="koawa_agent_v2.runtime.modes.sandbox_write",
            symbol="SandboxWriteMode",
            caller_module="koawa_agent_v2.runtime.assembly",
        ),
        WiringCall(
            source_module="koawa_agent_v2.runtime.modes.sandbox_write_lane",
            symbol="SandboxWriteLaneMixin.prepare_delivery",
            caller_module="koawa_agent_v2.runtime.modes.facade_delivery",
        ),
        WiringCall(
            source_module="koawa_agent_v2.runtime.modes.sandbox_write",
            symbol="SandboxWriteMode.resolve_delivery",
            caller_module="koawa_agent_v2.runtime.modes.facade_delivery",
        ),
        WiringCall(
            source_module="koawa_agent_v2.runtime.modes.sandbox_write",
            symbol="SandboxWriteMode.tool_binding",
            caller_module="koawa_agent_v2.runtime.assembly",
        ),
        WiringCall(
            source_module="koawa_agent_v2.runtime.modes.sandbox_write",
            symbol="SandboxWriteMode.test_binding",
            caller_module="koawa_agent_v2.runtime.assembly",
        ),
    ),
)


@dataclass(frozen=True, slots=True)
class WorkspaceBinding:
    """补丁工具/测试运行器的根绑定。

    两个入口的 ``workspace_root`` 都必须是候选根：候选不可写就意味着本轮
    编辑无处落地，宿主根则意味着越权写入。字段全部固定，任何把绑定改成
    宿主可写或允许 MCP 的尝试都会在构造时失败。
    """

    workspace_root: str | os.PathLike[str]
    read_only: bool = False
    network: str = "none"
    mcp_allowed: bool = False
    host_root_forbidden: bool = True

    def __post_init__(self) -> None:
        try:
            root = os.fspath(self.workspace_root)
        except TypeError:
            raise SandboxWriteModeError(_BINDING_INVALID) from None
        if not isinstance(root, str) or not root:
            raise SandboxWriteModeError(_BINDING_INVALID)
        if (
            self.read_only is not False
            or self.network != "none"
            or self.mcp_allowed is not False
            or self.host_root_forbidden is not True
        ):
            raise SandboxWriteModeError(_BINDING_INVALID)


class SandboxWriteMode(SandboxWriteLaneMixin):
    """sandbox_write 档的编排对象；一个任务一个实例。"""

    MODE = _MODE

    def __init__(
        self,
        *,
        host_root: Path,
        candidate_root: str | os.PathLike[str],
        workspace: SandboxCandidate,
    ) -> None:
        self._host_root = host_root
        self._candidate_root = candidate_root
        self._workspace = workspace
        self._workspace_ref, self._base_snapshot_ref, self._start_ref = _workspace_refs(
            workspace
        )
        self._version: int | None = None
        self._content_key: str | None = None
        self._plan: DeliveryPlan | None = None
        # 已准备但尚未应用的请求文档缓存。请求文档的 ``status`` 恒为
        # ``pending``（契约字段），不承载审批生命周期；持久生命周期只来自
        # ApprovalService 记录，这里不维护第二套状态机。
        self._request: dict[str, Any] | None = None
        self.delivery_request_id: str | None = None

    def __repr__(self) -> str:
        return (
            f"SandboxWriteMode(version={self._version!r}, "
            f"prepared={self._request is not None!r})"
        )

    @property
    def wiring(self) -> ModeWiring:
        """本档位的结构化装配声明；与模块级 :data:`WIRING` 是同一对象。"""
        return WIRING

    # ------------------------------------------------------------------ 装配

    @classmethod
    def activate(
        cls,
        *,
        host_root: str | os.PathLike[str],
        private_root: str | os.PathLike[str],
        read_scope: object,
        workspace: SandboxCandidate | None = None,
        git_binary: str | None = None,
        git_run: Callable[..., bytes] | None = None,
        mode: object | None = None,
    ) -> SandboxWriteMode:
        """物化候选副本并返回该档位的编排对象。

        ``mode`` 只接受 ``"sandbox_write"``（也接受 ``WorkspaceMode`` 这类带
        ``value`` 的枚举值）；其它档位一律 ``sandbox_write_mode_required``，
        避免装配层把别的档位接到本模块上。``workspace`` 是本档位物化出的候选
        （:class:`SandboxCandidate`），仅用于测试/复用已物化的副本；传入时跳过
        物化，但仍校验候选不是宿主。
        """

        if _mode_name(mode) != _MODE:
            raise SandboxWriteModeError(_MODE_REQUIRED)
        if not isinstance(read_scope, ReadScope):
            raise SandboxWriteModeError(_READ_SCOPE_REQUIRED)
        host = _existing_directory(host_root, _HOST_ROOT_INVALID)
        if workspace is None:
            try:
                workspace = materialize_sandbox_candidate(
                    host,
                    read_scope,
                    private_root,
                    git_binary=git_binary,
                    git_run=git_run,
                )
            except (SandboxWriteError, AgentError) as error:
                raise SandboxWriteModeError(_lower_code(error)) from None
        candidate = _existing_directory(_candidate_root(workspace), _CONTRACT_INVALID)
        if overlaps(os.fspath(host), os.fspath(candidate)):
            raise SandboxWriteModeError(_HOST_WRITE_FORBIDDEN)
        return cls(
            host_root=host,
            candidate_root=candidate,
            workspace=workspace,
        )

    @property
    def candidate_root(self) -> str | os.PathLike[str]:
        """沙箱候选根；工具/测试绑定都指向它。"""
        return self._candidate_root

    @property
    def baseline_ref(self) -> str:
        return self._workspace.baseline_ref

    # -------------------------------------------------------------- 工具绑定

    def tool_binding(self, root: object | None = None) -> WorkspaceBinding:
        """补丁工具的根绑定；默认候选根，宿主根被拒绝。"""
        return self._binding(root)

    def test_binding(self, root: object | None = None) -> WorkspaceBinding:
        """测试运行器的根绑定；与工具绑定同一候选根。"""
        return self._binding(root)

    def _binding(self, root: object | None) -> WorkspaceBinding:
        candidate = self._candidate_root
        if root is not None:
            target = _resolved_path(root, _BINDING_INVALID)
            if overlaps(os.fspath(self._host_root), os.fspath(target)):
                raise SandboxWriteModeError(_HOST_WRITE_FORBIDDEN)
            target_key = _portable_path(target)
            candidate_key = _portable_path(candidate)
            if (
                target_key is None
                or candidate_key is None
                or target_key != candidate_key
            ):
                raise SandboxWriteModeError(_BINDING_ROOT_MISMATCH)
        return WorkspaceBinding(workspace_root=candidate)

    # ------------------------------------------------------------------ MCP

    @property
    def mcp_allowed(self) -> bool:
        """sandbox_write 全程禁用 MCP。"""
        return False

    def activate_mcp(self, *_args: object, **_kwargs: object) -> None:
        """本档位不启动、不连接任何 MCP 服务。"""
        raise SandboxWriteModeError(_MCP_FORBIDDEN)

    def connect_mcp(self, *_args: object, **_kwargs: object) -> None:
        """本档位不提供宿主 MCP 代调用。"""
        raise SandboxWriteModeError(_MCP_FORBIDDEN)

    def mcp_servers(self) -> tuple[object, ...]:
        """已连接服务列表恒为空。"""
        return ()

    # -------------------------------------------------------------- 父子派单

    def delegation_descriptor(self) -> dict[str, Any]:
        """F8 派单描述符；父级采纳仍需既有 F8 合并门，本模块不做 merge。"""
        if self._workspace is None:
            raise SandboxWriteModeError(_MODE_DISCARDED)
        descriptor = {
            "mode": _MODE,
            "workspace_ref": _json_safe(self._workspace_ref),
            "base_snapshot_ref": _json_safe(self._base_snapshot_ref),
            "start_ref": _json_safe(self._start_ref),
            "mcp_allowed": False,
        }
        _reject_host_path(descriptor, self._host_root)
        return descriptor

    # ------------------------------------------------------------ 交付审批

    def resolve_delivery(
        self, *, decision: ApprovalDecision,
    ) -> dict[str, Any]:
        """按持久审批决定落定；返回可序列化状态。

        ``decision`` 必须来自 :class:`ApprovalService` 的持久记录，且
        request_id / version / patch_digest 与当前已准备计划一致；A 版批准
        不得用于 B 版。拒绝只返回 ``denied``，宿主不写；批准才调用交付门。
        返回文档的 ``status`` 是本次操作的交付结果，不是持久审批状态。
        """

        request = self._request
        if request is None or self._plan is None:
            raise SandboxWriteModeError(_NOT_PREPARED)
        if (
            not isinstance(decision, ApprovalDecision)
            or decision.kind is not ApprovalSubjectKind.WORKSPACE_DELIVERY
        ):
            raise SandboxWriteModeError(_DECISION_INVALID)
        document = dict(decision.request)
        if (
            _identity(decision.request_id) != request["request_id"]
            or document.get("request_id") != request["request_id"]
            or document.get("version") != request["version"]
            or document.get("patch_digest") != request["patch_digest"]
        ):
            raise SandboxWriteModeError(_VERSION_MISMATCH)
        delivery_decision = self._decision(decision, request["version"])
        if not decision.granted:
            return self._complete(
                _STATUS_DENIED, delivery_decision.version, request,
            )
        try:
            _deliver_delivery(
                self._plan,
                delivery_decision,
                target_root=self._host_root,
                expected_version=request["version"],
                expected_patch_digest=request["patch_digest"],
            )
        except (WorkspaceDeliveryError, AgentError) as error:
            raise SandboxWriteModeError(_lower_code(error)) from None
        return self._complete(
            _STATUS_APPLIED, delivery_decision.version, request,
        )

    # ---------------------------------------------------------------- 生命周期

    def discard(self) -> None:
        """清理沙箱私有副本；绝不触碰宿主目录。"""
        workspace = self._workspace
        if workspace is None:
            return
        try:
            _discard_workspace(workspace)
        except Exception:
            raise SandboxWriteModeError(_CLEANUP_FAILED) from None
        self._workspace = None
        self._plan = None
        self._request = None
        self._version = None
        self._content_key = None
        self.delivery_request_id = None
        self._workspace_ref = None
        self._base_snapshot_ref = None
        self._start_ref = None
