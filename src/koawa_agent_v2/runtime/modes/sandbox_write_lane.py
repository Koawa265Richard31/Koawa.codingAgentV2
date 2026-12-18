"""sandbox_write 的 lane 交付适配：把候选计划接到交付门与持久审批决定上。

本模块是 runtime 模式层与 workspace 两兄弟模块之间唯一的接缝：lane 1/2 的
具体签名只在这里出现，集成时改这里，不动策略层的装配/绑定/生命周期代码。

职责边界：

- 只做「已准备请求文档」的生成、内容幂等、按持久决定落定与本地缓存释放；
- 交付计划由 :func:`_build_plan` 交给
  :func:`koawa_agent_v2.workspace.sandbox_delivery.prepare`，交付锁/写回由
  :func:`koawa_agent_v2.workspace.sandbox_delivery.resolve` 与调用方负责；
  本模块不复制计划、锁或快照逻辑。
- 不解释审批生命周期：``ApprovalDecision`` 是唯一决定入口，本模块只校验它与
  当前已准备计划的 request_id/version/patch_digest 一致。
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ...approval_decision import ApprovalDecision
from ...errors import AgentError
from ...workspace.sandbox_delivery import (
    DeliveryDecision,
    DeliveryPlan,
    WorkspaceDeliveryError,
    WorkspaceDeliveryRequest,
    prepare as _prepare_delivery,
    resolve as _resolve_delivery,
)
from ...workspace.sandbox_write import SandboxCandidate, SandboxDiff, SandboxWriteError
from .sandbox_write_support import (
    _CONTRACT_INVALID,
    _MODE_DISCARDED,
    _NO_CHANGES,
    _NO_CHANGE_CODES,
    _NOT_PREPARED,
    _TESTS_NOT_PASSED,
    SandboxWriteModeError,
    _content_key,
    _lower_code,
    _normalise_payload,
    _reject_host_path,
    _require_receipt,
)


class SandboxWriteLaneMixin:
    """交付审批的 lane 适配方法；由 :class:`SandboxWriteMode` 继承。

    这些方法读写的实例字段（候选、计划、请求文档与内容版本）由策略层的
    ``__init__`` 建立，本 mixin 不负责装配，也不持有自己的状态机。
    """

    # ------------------------------------------------------------ 交付审批

    def prepare_delivery(
        self,
        *,
        integration_receipt_ref: object,
        test_passed: bool,
    ) -> dict[str, Any]:
        """生成结构化待审批请求；不写宿主。

        ``version`` 由本模式维护：首次为 ``0``；内容变化时 ``+2`` 并取得新
        ``request_id``。当前请求文档尚未应用且内容相同时幂等返回同一
        payload；已应用（无论批准或拒绝）后缓存清空，下一次准备取得新版本。
        审批生命周期（pending/denied/applied/...）只由
        :class:`ApprovalService` 记录决定，本模式不解释 ``status``。
        """

        if test_passed is not True:
            raise SandboxWriteModeError(_TESTS_NOT_PASSED)
        if self._workspace is None:
            raise SandboxWriteModeError(_MODE_DISCARDED)
        receipt = _require_receipt(integration_receipt_ref)
        provisional = 0 if self._version is None else self._version + 2
        payload, plan, _ = self._prepare(provisional, receipt)
        key = _content_key(payload)
        if self._request is not None and self._content_key == key:
            # 同一份候选内容重复准备：沿用既有请求文档与版本，不消耗新版本。
            return dict(self._request)
        self._version = payload["version"]
        self._content_key = key
        self._plan = plan
        self._request = payload
        self.delivery_request_id = payload["request_id"]
        return dict(payload)

    def current_patch_digest(self) -> str | None:
        """Return the candidate digest, or None when it cannot be read."""
        if self._workspace is None:
            return None
        try:
            return self._workspace.diff().patch_digest
        except (SandboxWriteError, AgentError):
            return None

    def pending_delivery(self) -> dict[str, Any]:
        """返回当前已准备但尚未应用的请求文档。

        这只是本模式缓存的请求文档（``status`` 恒为常量 ``pending``），
        不是审批生命周期事实；审批状态必须从 :class:`ApprovalService` 记录
        读取。决定一旦应用，缓存即清空，再次调用报错。
        """
        if self._request is None:
            raise SandboxWriteModeError(_NOT_PREPARED)
        return dict(self._request)

    def _prepare(
        self, version: int, receipt: str
    ) -> tuple[dict[str, Any], DeliveryPlan, WorkspaceDeliveryRequest]:
        candidate = self._workspace
        try:
            diff = candidate.diff()
        except (SandboxWriteError, AgentError) as error:
            raise SandboxWriteModeError(_lower_code(error)) from None
        if diff.empty or not diff.diff.strip():
            raise SandboxWriteModeError(_NO_CHANGES)
        try:
            plan = _build_plan(
                candidate,
                host_root=self._host_root,
                receipt=receipt,
                version=version,
                diff=diff,
            )
        except (WorkspaceDeliveryError, SandboxWriteError, AgentError) as error:
            code = _lower_code(error)
            if code in _NO_CHANGE_CODES:
                raise SandboxWriteModeError(_NO_CHANGES) from None
            raise SandboxWriteModeError(code) from None
        payload = _normalise_payload(plan.request, version=version)
        identity = {key: value for key, value in payload.items() if key != "diff"}
        _reject_host_path(identity, self._host_root)
        return payload, plan, plan.request

    def _decision(
        self, decision: ApprovalDecision, version: int,
    ) -> DeliveryDecision:
        try:
            return _resolve_delivery(
                self._plan, decision=decision, expected_version=version,
            )
        except (WorkspaceDeliveryError, AgentError) as error:
            raise SandboxWriteModeError(_lower_code(error)) from None

    def _complete(
        self, outcome: str, version: int, request: Mapping[str, Any],
    ) -> dict[str, Any]:
        """渲染一次交付结果并释放本地候选计划。

        ``outcome``（applied/denied）是本次调用的交付结果，不是持久审批
        状态；持久生命周期仍由 :class:`ApprovalService` 记录承载。释放后
        再次 ``resolve_delivery`` 会得到 ``sandbox_write_delivery_not_prepared``，
        与既有一次性语义一致。
        """

        document = dict(request)
        document["status"] = outcome
        document["version"] = version
        self._version = version
        self._request = None
        self._plan = None
        return document


# ======================================================================= 适配层
# lane 1/2 的具体函数签名只在这里出现；策略层只调用它们，不复制实现。


def _build_plan(
    candidate: SandboxCandidate,
    *,
    host_root: Path,
    receipt: str,
    version: int,
    diff: SandboxDiff,
) -> DeliveryPlan:
    """lane-2 契约：由基线快照与候选快照生成待审批交付计划（只读）。"""

    return _prepare_delivery(
        workspace_ref=candidate.workspace_ref,
        host_identity_digest=candidate.host_identity_digest,
        base_snapshot_ref=candidate.base_snapshot_ref,
        base_snapshot=candidate.base_snapshot,
        candidate_snapshot=candidate.snapshot(),
        diff_text=diff.diff,
        patch_digest=diff.patch_digest,
        integration_receipt_ref=receipt,
        candidate_root=candidate.candidate_root,
        target_root=host_root,
        version=version,
    )


def _discard_workspace(workspace: object) -> None:
    """lane-1 契约：清理私有副本；绝不触碰宿主。"""

    action = getattr(workspace, "discard", None)
    if not callable(action):
        raise SandboxWriteModeError(_CONTRACT_INVALID)
    action()
