"""sandbox_write 交付门：准备审批请求、解释审批决定与宿主写回。

本模块是交付门的门面与编排：只做「快照差异 → 待审批请求 → 决定 → 写回」的
流程串接，不触授权、事件账本、Docker 或 runtime 装配：

- :func:`prepare` 由基线快照与候选快照算出 A/M/D 变更，校验路径、大小、
  回执与锁位置，生成确定性的待审批 :class:`WorkspaceDeliveryRequest`。
- :func:`resolve` 把一条持久审批记录产出的 :class:`ApprovalDecision` 变成
  :class:`DeliveryDecision`；拒绝永不写，裸布尔值不被接受。
- :func:`deliver` 在非阻塞交付锁下重新校验候选快照、目标身份与逐文件基线，
  只写变更文件，失败时用保存的基线字节回滚；回滚失败显式返回
  ``workspace_delivery_outcome_unknown``，不伪装成功。

实现已按职责拆到同级模块：值模型与纯校验在 ``delivery_models``，快照在有界
读取在 ``delivery_snapshot``，diff 头校验在 ``delivery_diff``，交付锁在
``delivery_lock``，写前复核/写回/回滚在 ``delivery_write``，小工具在
``delivery_support``。本模块保留原有公开名以兼容调用方。

边界：只依赖标准库、``..path_rules``、``..approval_decision``（纯值对象）与
同级 ``identity`` / ``snapshot`` / ``descriptor_lock``；不执行 git、不写宿主
``.git``、不启动 Docker、不持久化审批。宿主绝对路径只存在于
:class:`DeliveryPlan` 的内部字段（``repr=False``），不进入 payload 或异常正文；
payload 的 ``diff`` 只允许相对路径的差异头。
"""

from __future__ import annotations

import os
from collections.abc import Iterable

from ..approval_decision import ApprovalDecision, ApprovalSubjectKind
from .delivery_diff import _validated_diff
from .delivery_lock import _acquire_lock, _release_lock, _resolve_lock_path
from .delivery_models import (
    DeliveryChange,
    DeliveryDecision,
    DeliveryOutcome,
    DeliveryPlan,
    WorkspaceDeliveryError,
    WorkspaceDeliveryRequest,
    _MAX_DELIVERY_BYTES,
    _SHA256,
    _diff_snapshots,
    _normalize_snapshot,
    _require_ref,
)
from .delivery_snapshot import (
    capture_snapshot,
    host_identity_digest,
    _identity_digest,
    _required_bytes,
    _resolve_directory,
    _walk_path,
)
from .delivery_support import _request_id
from .delivery_write import _apply_writes, _verify_and_collect
from .snapshot import SnapshotEntry


def prepare(
    *,
    workspace_ref: str,
    host_identity_digest: str | None,
    base_snapshot_ref: str,
    base_snapshot: Iterable[SnapshotEntry],
    candidate_snapshot: Iterable[SnapshotEntry],
    diff_text: str | None,
    patch_digest: str,
    integration_receipt_ref: str,
    candidate_root: str | os.PathLike[str],
    target_root: str | os.PathLike[str],
    version: int = 0,
    lock_path: str | os.PathLike[str] | None = None,
) -> DeliveryPlan:
    """校验快照与根目录并生成待审批请求；本函数只读，不产生任何写入。

    计划始终绑定由 ``target_root`` 现场计算的身份摘要（:func:`host_identity_digest`）；
    调用方传入的 64 位十六进制摘要若是过期值则 fail fast 为
    ``workspace_delivery_target_mismatch``，``None``/空串或非摘要占位文本不参与
    绑定，避免调用方把批准挂在错误目录上。``lock_path`` 是接线用的可选参数：
    缺省为 ``candidate_root`` 父目录下的 ``delivery.lock``（即私有工作区，
    绝不在宿主 ``.git`` 内）；无论来源如何都必须在 ``target_root`` 之外且不含
    ``.git`` 组件，否则 ``workspace_delivery_lock_unsafe``。
    """

    reference = _require_ref(workspace_ref, "workspace_delivery_request_invalid")
    base_ref = _require_ref(base_snapshot_ref, "workspace_delivery_request_invalid")
    receipt = _require_ref(
        integration_receipt_ref, "workspace_delivery_receipt_required"
    )
    digest = _require_ref(patch_digest, "workspace_delivery_patch_invalid")
    if type(version) is not int or version < 0:
        raise WorkspaceDeliveryError("workspace_delivery_request_invalid")

    base_entries = _normalize_snapshot(base_snapshot)
    candidate_entries = _normalize_snapshot(candidate_snapshot)
    changes = _diff_snapshots(base_entries, candidate_entries)
    if not changes:
        raise WorkspaceDeliveryError("workspace_delivery_empty")

    candidate = _resolve_directory(candidate_root, "workspace_delivery_root_invalid")
    target = _resolve_directory(target_root, "workspace_delivery_root_invalid")
    if os.path.normcase(candidate) == os.path.normcase(target):
        raise WorkspaceDeliveryError("workspace_delivery_root_invalid")

    identity = _identity_digest(target)
    if host_identity_digest is not None and host_identity_digest != "":
        provided = _require_ref(
            host_identity_digest, "workspace_delivery_request_invalid"
        )
        if _SHA256.fullmatch(provided) is not None and provided != identity:
            raise WorkspaceDeliveryError("workspace_delivery_target_mismatch")

    for entry in base_entries:
        _walk_path(
            target, entry.path,
            missing_code="workspace_delivery_baseline_mismatch",
            link_code="workspace_delivery_symlink_forbidden",
        )
    for entry in candidate_entries:
        _walk_path(
            candidate, entry.path,
            missing_code="workspace_delivery_snapshot_invalid",
            link_code="workspace_delivery_symlink_forbidden",
        )

    base_index = {os.path.normcase(item.path): item for item in base_entries}
    candidate_index = {os.path.normcase(item.path): item for item in candidate_entries}
    if _required_bytes(changes, base_index, candidate_index) > _MAX_DELIVERY_BYTES:
        raise WorkspaceDeliveryError("workspace_delivery_too_large")

    diff = _validated_diff(diff_text)
    lock = _resolve_lock_path(lock_path, candidate, target, identity)
    request = WorkspaceDeliveryRequest(
        request_id=_request_id(reference, version, digest),
        version=version,
        workspace_ref=reference,
        base_snapshot_ref=base_ref,
        diff=diff,
        patch_digest=digest,
        integration_receipt_ref=receipt,
    )
    return DeliveryPlan(
        request=request,
        base_snapshot=base_entries,
        candidate_snapshot=candidate_entries,
        changes=changes,
        host_identity_digest=identity,
        candidate_root=candidate,
        target_root=target,
        lock_path=lock,
    )


def resolve(
    plan: DeliveryPlan, *, decision: ApprovalDecision, expected_version: int
) -> DeliveryDecision:
    """把持久审批决定变成下一版本的 :class:`DeliveryDecision`。

    决定必须来自 ``ApprovalService`` 且绑定到本计划的 ``request_id`` /
    ``version`` / ``patch_digest``；裸布尔值或别的交付请求的决定一律拒绝。
    拒绝只返回状态，不触碰宿主。
    """

    if not isinstance(plan, DeliveryPlan):
        raise WorkspaceDeliveryError("workspace_delivery_request_invalid")
    if (
        not isinstance(decision, ApprovalDecision)
        or decision.kind is not ApprovalSubjectKind.WORKSPACE_DELIVERY
    ):
        raise WorkspaceDeliveryError("workspace_delivery_request_invalid")
    if type(expected_version) is not int or expected_version < 0:
        raise WorkspaceDeliveryError("workspace_delivery_version_mismatch")
    if expected_version != plan.request.version:
        raise WorkspaceDeliveryError("workspace_delivery_version_mismatch")
    request = plan.request
    document = dict(decision.request)
    if (
        document.get("request_id") != str(request.request_id)
        or document.get("version") != request.version
        or document.get("patch_digest") != request.patch_digest
        or decision.request_id != request.request_id
    ):
        raise WorkspaceDeliveryError("workspace_delivery_version_mismatch")
    return DeliveryDecision(
        request_id=request.request_id,
        version=request.version + 1,
        status="approved" if decision.granted else "denied",
        patch_digest=request.patch_digest,
    )


def deliver(
    plan: DeliveryPlan,
    decision: DeliveryDecision,
    *,
    target_root: str | os.PathLike[str],
    expected_version: int,
    expected_patch_digest: str,
) -> DeliveryOutcome:
    """在交付锁下复核并写回变更；任何复核失败都不触碰目标文件。"""

    if not isinstance(plan, DeliveryPlan):
        raise WorkspaceDeliveryError("workspace_delivery_request_invalid")
    if not isinstance(decision, DeliveryDecision):
        raise WorkspaceDeliveryError("workspace_delivery_request_invalid")

    request = plan.request
    if decision.request_id != request.request_id or decision.status != "approved":
        raise WorkspaceDeliveryError("workspace_delivery_not_approved")
    if type(expected_version) is not int or expected_version < 0:
        raise WorkspaceDeliveryError("workspace_delivery_version_mismatch")
    # 与 resolve 对称：调用方断言的是“被决定的请求版本”，决定本身必须是
    # 该版本的下一版；任何偏移都视为 A 版批准被用于 B 版。
    if decision.version != request.version + 1 or expected_version != request.version:
        raise WorkspaceDeliveryError("workspace_delivery_version_mismatch")
    if (
        expected_patch_digest != request.patch_digest
        or decision.patch_digest != request.patch_digest
    ):
        raise WorkspaceDeliveryError("workspace_delivery_patch_mismatch")

    target = _resolve_directory(
        target_root, "workspace_delivery_target_mismatch"
    )
    if os.path.normcase(target) != os.path.normcase(plan.target_root):
        raise WorkspaceDeliveryError("workspace_delivery_target_mismatch")

    lock = _resolve_lock_path(
        plan.lock_path, plan.candidate_root, target, plan.host_identity_digest
    )
    descriptor = _acquire_lock(lock)
    try:
        try:
            current_candidate = capture_snapshot(plan.candidate_root)
        except WorkspaceDeliveryError as error:
            if error.code in {
                "workspace_delivery_root_invalid",
                "workspace_delivery_snapshot_invalid",
            }:
                raise WorkspaceDeliveryError(
                    "workspace_delivery_snapshot_changed"
                ) from None
            raise
        if current_candidate != plan.candidate_snapshot:
            raise WorkspaceDeliveryError("workspace_delivery_snapshot_changed")
        try:
            actual_identity = _identity_digest(target)
        except WorkspaceDeliveryError:
            raise WorkspaceDeliveryError(
                "workspace_delivery_target_mismatch"
            ) from None
        if actual_identity != plan.host_identity_digest:
            raise WorkspaceDeliveryError("workspace_delivery_target_mismatch")
        writes = _verify_and_collect(plan, target)
        _apply_writes(plan, target, writes)
    finally:
        _release_lock(descriptor)

    return DeliveryOutcome(
        status="applied",
        changed_paths=plan.change_paths,
        patch_digest=request.patch_digest,
    )


class SandboxDeliveryGate:
    """绑定宿主目标根与交付锁位置的薄适配器。

    只转发 :func:`prepare` / :func:`deliver`，不持久化审批、不解释模式策略。
    提供 ``candidate_root`` 时按私有工作区推导默认锁路径；只给 ``lock_path``
    时使用该路径。两者都省略时不固定锁位置，由 :func:`prepare` 从本次调用
    的 ``candidate_root`` 推导。锁路径仍须在目标之外且不含 ``.git`` 组件。
    """

    def __init__(
        self,
        *,
        target_root: str | os.PathLike[str],
        candidate_root: str | os.PathLike[str] | None = None,
        lock_path: str | os.PathLike[str] | None = None,
    ) -> None:
        self._target_root = _resolve_directory(
            target_root, "workspace_delivery_root_invalid"
        )
        self._candidate_root = (
            _resolve_directory(candidate_root, "workspace_delivery_root_invalid")
            if candidate_root is not None
            else None
        )
        identity = _identity_digest(self._target_root)
        if lock_path is not None:
            self._lock_path: str | None = _resolve_lock_path(
                lock_path,
                self._candidate_root or self._target_root,
                self._target_root,
                identity,
            )
        elif self._candidate_root is not None:
            self._lock_path = _resolve_lock_path(
                None, self._candidate_root, self._target_root, identity
            )
        else:
            self._lock_path = None

    @property
    def target_root(self) -> str:
        """宿主目标根（真实路径）。"""

        return self._target_root

    @property
    def lock_path(self) -> str | None:
        """本门固定的交付锁路径；未绑定候选根时为空。"""

        return self._lock_path

    def prepare(self, **arguments: object) -> DeliveryPlan:
        """用本门绑定的目标根与锁位置转发 :func:`prepare`。"""

        arguments.setdefault("target_root", self._target_root)
        if self._lock_path is not None:
            arguments.setdefault("lock_path", self._lock_path)
        return prepare(**arguments)  # type: ignore[arg-type]

    def deliver(
        self,
        plan: DeliveryPlan,
        decision: DeliveryDecision,
        *,
        expected_version: int,
        expected_patch_digest: str,
    ) -> DeliveryOutcome:
        """用本门绑定的目标根转发 :func:`deliver`。"""

        return deliver(
            plan,
            decision,
            target_root=self._target_root,
            expected_version=expected_version,
            expected_patch_digest=expected_patch_digest,
        )


__all__ = [
    "DeliveryChange",
    "DeliveryDecision",
    "DeliveryOutcome",
    "DeliveryPlan",
    "SandboxDeliveryGate",
    "SnapshotEntry",
    "WorkspaceDeliveryError",
    "WorkspaceDeliveryRequest",
    "capture_snapshot",
    "deliver",
    "host_identity_digest",
    "prepare",
    "resolve",
]
