"""sandbox_write 交付门：文件快照比较、审批决定与宿主写回。

本模块只做纯文件快照与交付门，不触授权、事件账本、Docker 或 runtime 装配：

- :func:`capture_snapshot` 是候选/基线快照的唯一扫描口径：只收录普通文件，
  跳过 ``.git`` 组件与链接/reparse point，路径一律为相对 POSIX 路径。
- :func:`prepare` 由基线快照与候选快照算出 A/M/D 变更，校验路径、大小、
  回执与锁位置，生成确定性的待审批 :class:`WorkspaceDeliveryRequest`。
- :func:`resolve` 把一条持久审批记录产出的 :class:`ApprovalDecision` 变成
  :class:`DeliveryDecision`；拒绝永不写，裸布尔值不被接受。
- :func:`deliver` 在非阻塞交付锁下重新校验候选快照、目标身份与逐文件基线，
  只写变更文件，失败时用保存的基线字节回滚；回滚失败显式返回
  ``workspace_delivery_outcome_unknown``，不伪装成功。

边界：只依赖标准库、``..path_rules``、``..approval_decision``（纯值对象）与同级
``identity`` / ``snapshot`` / ``descriptor_lock``；不执行 git、不写宿主 ``.git``、
不启动 Docker、不持久化审批。宿主绝对路径只存在于
:class:`DeliveryPlan` 的内部字段（``repr=False``），不进入 payload 或异常正文；
payload 的 ``diff`` 只允许相对路径的差异头。
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import shlex
import stat
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import PurePath, PureWindowsPath
from typing import Final
from uuid import NAMESPACE_URL, UUID, uuid5

from ..approval_decision import ApprovalDecision, ApprovalSubjectKind
from ..path_rules import is_link_or_reparse, is_within
from .descriptor_lock import lock_descriptor, unlock_descriptor
from .identity import canonical_digest, host_identity_document
from .snapshot import SnapshotEntry, SnapshotError, canonical_snapshot_path

_STABLE_CODE: Final[re.Pattern[str]] = re.compile(r"[a-z][a-z0-9_]{0,95}\Z")
_SHA256: Final[re.Pattern[str]] = re.compile(r"[0-9a-f]{64}")
_CHANGE_KINDS: Final[frozenset[str]] = frozenset({"added", "modified", "deleted"})
_WRITE_KINDS: Final[frozenset[str]] = frozenset({"added", "modified"})
_STATUSES: Final[frozenset[str]] = frozenset({"approved", "denied"})
#: 请求文档的常量状态。它不是审批生命周期：pending/denied/applied/... 的唯一
#: 事实来源是 ApprovalService 记录（见 workspace.delivery_journal）。
_REQUEST_STATUS_PENDING: Final[str] = "pending"

_MAX_REF_CHARS: Final[int] = 2048
_MAX_DIFF_BYTES: Final[int] = 8 * 1024 * 1024
_MAX_FILE_BYTES: Final[int] = 64 * 1024 * 1024
_MAX_SNAPSHOT_BYTES: Final[int] = 2 * 1024 * 1024 * 1024
_MAX_DELIVERY_BYTES: Final[int] = 128 * 1024 * 1024
_MAX_ENTRIES: Final[int] = 100_000
_CHUNK_BYTES: Final[int] = 1024 * 1024
_GIT_COMPONENT: Final[str] = ".git"
_LOCK_NAME: Final[str] = "delivery.lock"
_TEMP_PREFIX: Final[str] = ".koawa-delivery-"


class WorkspaceDeliveryError(RuntimeError):
    """稳定、内容无关的交付错误；正文只含错误码，不含宿主路径或文件内容。"""

    def __init__(self, code: str) -> None:
        if not isinstance(code, str) or _STABLE_CODE.fullmatch(code) is None:
            raise ValueError("invalid workspace delivery error code")
        self.code = code
        super().__init__(code)

    def __str__(self) -> str:
        return self.code


@dataclass(frozen=True, slots=True)
class DeliveryChange:
    """一份待交付变更；``mode`` 对 added/modified 取候选值，对 deleted 取基线值。"""

    path: str
    kind: str
    base_sha256: str | None
    candidate_sha256: str | None
    mode: int

    def __post_init__(self) -> None:
        try:
            path = canonical_snapshot_path(self.path)
        except SnapshotError:
            raise WorkspaceDeliveryError("workspace_delivery_path_invalid") from None
        object.__setattr__(self, "path", path)
        if self.kind not in _CHANGE_KINDS:
            raise WorkspaceDeliveryError("workspace_delivery_request_invalid")
        for digest in (self.base_sha256, self.candidate_sha256):
            if digest is not None and (
                not isinstance(digest, str) or _SHA256.fullmatch(digest) is None
            ):
                raise WorkspaceDeliveryError("workspace_delivery_snapshot_invalid")
        if self.kind == "added" and (
            self.base_sha256 is not None or self.candidate_sha256 is None
        ):
            raise WorkspaceDeliveryError("workspace_delivery_snapshot_invalid")
        if self.kind == "deleted" and (
            self.base_sha256 is None or self.candidate_sha256 is not None
        ):
            raise WorkspaceDeliveryError("workspace_delivery_snapshot_invalid")
        if self.kind == "modified" and (
            self.base_sha256 is None or self.candidate_sha256 is None
        ):
            raise WorkspaceDeliveryError("workspace_delivery_snapshot_invalid")
        if type(self.mode) is not int or self.mode < 0:
            raise WorkspaceDeliveryError("workspace_delivery_snapshot_invalid")


@dataclass(frozen=True, slots=True)
class WorkspaceDeliveryRequest:
    """待审批的结构化交付请求；:meth:`as_payload` 恰好返回 9 个 JSON 字段。

    ``status`` 是请求文档的**常量**字段（恒为 ``pending``），只为满足既有
    payload 形状；任何审批生命周期判断（pending/denied/applied/
    outcome_unknown/stale/failed）都必须读 :class:`ApprovalService` 记录或
    :class:`~koawa_agent_v2.workspace.delivery_journal.DeliveryJournal`，
    不得读取本字段。
    """

    request_id: UUID
    version: int
    workspace_ref: str
    base_snapshot_ref: str
    diff: str
    patch_digest: str
    integration_receipt_ref: str
    kind: str = "workspace_delivery"
    status: str = _REQUEST_STATUS_PENDING

    def __post_init__(self) -> None:
        if self.kind != "workspace_delivery" or self.status != _REQUEST_STATUS_PENDING:
            raise WorkspaceDeliveryError("workspace_delivery_request_invalid")
        if not isinstance(self.request_id, UUID):
            raise WorkspaceDeliveryError("workspace_delivery_request_invalid")
        if type(self.version) is not int or self.version < 0:
            raise WorkspaceDeliveryError("workspace_delivery_request_invalid")
        _require_ref(self.workspace_ref, "workspace_delivery_request_invalid")
        _require_ref(self.base_snapshot_ref, "workspace_delivery_request_invalid")
        _require_ref(self.integration_receipt_ref, "workspace_delivery_receipt_required")
        _require_ref(self.patch_digest, "workspace_delivery_patch_invalid")
        if _SHA256.fullmatch(self.patch_digest) is None:
            raise WorkspaceDeliveryError("workspace_delivery_patch_invalid")
        if not isinstance(self.diff, str):
            raise WorkspaceDeliveryError("workspace_delivery_diff_invalid")

    def as_payload(self) -> dict[str, object]:
        """返回可直接 JSON 序列化的待审批视图，不含宿主绝对路径。"""

        return {
            "kind": self.kind,
            "request_id": str(self.request_id),
            "version": self.version,
            "status": self.status,
            "workspace_ref": self.workspace_ref,
            "base_snapshot_ref": self.base_snapshot_ref,
            "diff": self.diff,
            "patch_digest": self.patch_digest,
            "integration_receipt_ref": self.integration_receipt_ref,
        }


@dataclass(frozen=True, slots=True)
class DeliveryPlan:
    """内部交付计划；``candidate_root``/``target_root``/``lock_path`` 不回显。"""

    request: WorkspaceDeliveryRequest
    base_snapshot: tuple[SnapshotEntry, ...]
    candidate_snapshot: tuple[SnapshotEntry, ...]
    changes: tuple[DeliveryChange, ...]
    host_identity_digest: str
    candidate_root: str = field(repr=False)
    target_root: str = field(repr=False)
    lock_path: str = field(repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.request, WorkspaceDeliveryRequest):
            raise WorkspaceDeliveryError("workspace_delivery_request_invalid")
        _require_ref(self.host_identity_digest, "workspace_delivery_request_invalid")
        base = _normalize_plan_snapshot(self.base_snapshot)
        candidate = _normalize_plan_snapshot(self.candidate_snapshot)
        object.__setattr__(self, "base_snapshot", base)
        object.__setattr__(self, "candidate_snapshot", candidate)
        expected = _diff_snapshots(base, candidate)
        provided = tuple(
            sorted(self.changes, key=lambda item: os.path.normcase(item.path))
        )
        if len(provided) != len(expected) or any(
            left != right for left, right in zip(provided, expected)
        ):
            raise WorkspaceDeliveryError("workspace_delivery_snapshot_invalid")
        object.__setattr__(self, "changes", provided)
        if len({os.path.normcase(item.path) for item in provided}) != len(provided):
            raise WorkspaceDeliveryError("workspace_delivery_duplicate_path")
        # 审批 payload 里的 diff/digest 必须与本次快照差异同源：否则可以拿
        # A 版 diff 给 B 版候选背书（批准 A、写回 B）。
        if provided and not self.request.diff.strip():
            raise WorkspaceDeliveryError("workspace_delivery_empty_diff")
        if self.request.patch_digest != _patch_binding_digest(
            provided, base, candidate, self.request.diff
        ):
            raise WorkspaceDeliveryError("workspace_delivery_patch_mismatch")
        for attribute in ("candidate_root", "target_root", "lock_path"):
            value = getattr(self, attribute)
            if not isinstance(value, str) or not os.path.isabs(value):
                raise WorkspaceDeliveryError("workspace_delivery_request_invalid")

    @property
    def change_paths(self) -> tuple[str, ...]:
        """按路径排序的变更清单。"""

        return tuple(item.path for item in self.changes)


@dataclass(frozen=True, slots=True)
class DeliveryDecision:
    """一次审批决定；版本是请求版本 + 1，拒绝时也不产生写路径。

    这是单次交付调用的不可变决定视图，**不是**持久审批生命周期；唯一持久
    状态在 ``ApprovalService`` 记录中。
    """

    request_id: UUID
    version: int
    status: str
    patch_digest: str

    def __post_init__(self) -> None:
        if not isinstance(self.request_id, UUID):
            raise WorkspaceDeliveryError("workspace_delivery_request_invalid")
        if type(self.version) is not int or self.version < 0:
            raise WorkspaceDeliveryError("workspace_delivery_version_mismatch")
        if self.status not in _STATUSES:
            raise WorkspaceDeliveryError("workspace_delivery_request_invalid")
        _require_ref(self.patch_digest, "workspace_delivery_patch_invalid")

    def as_payload(self) -> dict[str, object]:
        """返回可直接 JSON 序列化的决定视图。"""

        return {
            "request_id": str(self.request_id),
            "version": self.version,
            "status": self.status,
            "patch_digest": self.patch_digest,
        }


@dataclass(frozen=True, slots=True)
class DeliveryOutcome:
    """成功写回后的可持久化结果；失败路径以稳定错误码表达。"""

    status: str
    changed_paths: tuple[str, ...]
    patch_digest: str

    def __post_init__(self) -> None:
        if self.status != "applied":
            raise WorkspaceDeliveryError("workspace_delivery_request_invalid")
        paths = tuple(self.changed_paths)
        if any(not isinstance(item, str) for item in paths):
            raise WorkspaceDeliveryError("workspace_delivery_request_invalid")
        object.__setattr__(self, "changed_paths", paths)
        _require_ref(self.patch_digest, "workspace_delivery_patch_invalid")

    def as_payload(self) -> dict[str, object]:
        """返回可直接 JSON 序列化的结果视图。"""

        return {
            "status": self.status,
            "changed_paths": list(self.changed_paths),
            "patch_digest": self.patch_digest,
        }


def host_identity_digest(root: str | os.PathLike[str]) -> str:
    """目标目录的宿主身份：真实路径 + 设备 + 文件标识的规范摘要（schema v1）。

    普通文件夹没有 git 身份，交付锁与写前复核都绑定这个摘要；目录被替换或
    重建后摘要变化，A 版批准不能用于新的目录。摘要与 sandbox 候选副本的
    ``host_identity_digest`` 同口径，可直接互传。
    """

    return _identity_digest(_resolve_directory(root, "workspace_delivery_root_invalid"))


def capture_snapshot(
    root: str | os.PathLike[str],
    *,
    max_entries: int = _MAX_ENTRIES,
    max_total_bytes: int = _MAX_SNAPSHOT_BYTES,
) -> tuple[SnapshotEntry, ...]:
    """扫描 ``root`` 下的普通文件，返回按路径排序的快照。

    跳过任意层级的 ``.git`` 组件与链接/reparse point；无法用相对 POSIX 路径
    表达的文件名（非法 UTF-8、DOS 保留名等）不进入快照。超过条目/字节上限
    抛 ``workspace_delivery_too_large``。调用方拿到的结果必须原样交给
    :func:`prepare`，``deliver`` 会用同一口径复核候选目录。
    """

    _check_limit(max_entries, "workspace_delivery_request_invalid")
    _check_limit(max_total_bytes, "workspace_delivery_request_invalid")
    resolved = _resolve_directory(root, "workspace_delivery_root_invalid")
    entries: list[SnapshotEntry] = []
    total = 0
    pending: list[tuple[str, str]] = [(resolved, "")]
    while pending:
        directory, relative = pending.pop()
        try:
            with os.scandir(directory) as iterator:
                children = sorted(iterator, key=lambda item: item.name)
        except OSError:
            raise WorkspaceDeliveryError("workspace_delivery_snapshot_invalid") from None
        for child in children:
            name = child.name
            if name.casefold() == _GIT_COMPONENT:
                continue
            child_relative = name if not relative else f"{relative}/{name}"
            try:
                info = child.stat(follow_symlinks=False)
            except OSError:
                raise WorkspaceDeliveryError("workspace_delivery_snapshot_invalid") from None
            if is_link_or_reparse(info):
                continue
            if stat.S_ISDIR(info.st_mode):
                pending.append((child.path, child_relative))
                continue
            if not stat.S_ISREG(info.st_mode):
                continue
            try:
                path = canonical_snapshot_path(child_relative)
            except SnapshotError:
                continue
            if info.st_size > _MAX_FILE_BYTES:
                raise WorkspaceDeliveryError("workspace_delivery_too_large")
            if len(entries) + 1 > max_entries:
                raise WorkspaceDeliveryError("workspace_delivery_too_large")
            digest, size = _hash_file(child.path)
            total += size
            if total > max_total_bytes:
                raise WorkspaceDeliveryError("workspace_delivery_too_large")
            entries.append(
                SnapshotEntry(path, digest, size, stat.S_IMODE(info.st_mode))
            )
    entries.sort(key=lambda item: item.path)
    return tuple(entries)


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


# ---------------------------------------------------------------------------
# 快照与路径
# ---------------------------------------------------------------------------


def _normalize_snapshot(
    value: Iterable[SnapshotEntry],
) -> tuple[SnapshotEntry, ...]:
    if isinstance(value, (str, bytes, bytearray)) or not isinstance(value, Iterable):
        raise WorkspaceDeliveryError("workspace_delivery_snapshot_invalid")
    try:
        items = list(value)
    except TypeError:
        raise WorkspaceDeliveryError("workspace_delivery_snapshot_invalid") from None
    if len(items) > _MAX_ENTRIES:
        raise WorkspaceDeliveryError("workspace_delivery_too_large")
    result: dict[str, SnapshotEntry] = {}
    total = 0
    for item in items:
        if not isinstance(item, SnapshotEntry):
            raise WorkspaceDeliveryError("workspace_delivery_snapshot_invalid")
        key = os.path.normcase(item.path)
        if key in result:
            raise WorkspaceDeliveryError("workspace_delivery_duplicate_path")
        if item.size > _MAX_FILE_BYTES:
            raise WorkspaceDeliveryError("workspace_delivery_too_large")
        total += item.size
        if total > _MAX_SNAPSHOT_BYTES:
            raise WorkspaceDeliveryError("workspace_delivery_too_large")
        result[key] = item
    # 与 capture_snapshot 的排序口径一致（按原始 path），否则 Windows 上大小写
    # 混合的文件名会让「计划快照」与「重新扫描」仅因顺序不同而判为已变化。
    return tuple(result[key] for key in sorted(result, key=lambda key: result[key].path))


def _normalize_plan_snapshot(
    value: Iterable[SnapshotEntry],
) -> tuple[SnapshotEntry, ...]:
    return _normalize_snapshot(value)


def _patch_binding_digest(
    changes: tuple[DeliveryChange, ...],
    base: tuple[SnapshotEntry, ...],
    candidate: tuple[SnapshotEntry, ...],
    diff_text: str,
) -> str:
    """重建 ``sandbox_write._patch_digest`` 的 canonical 文档并取摘要。

    字段与 ``SandboxChange.digest_document`` 一致，变更按原始 POSIX path 排序，
    与候选侧生成 ``patch_digest`` 的顺序相同。这样交付门可以把审批 payload 中
    的 diff/digest 绑定到本次 ``base_snapshot``→``candidate_snapshot`` 的差异，
    而不是只比较两段自洽文本。
    """

    base_index = {os.path.normcase(item.path): item for item in base}
    candidate_index = {os.path.normcase(item.path): item for item in candidate}
    documents: list[dict[str, object]] = []
    for change in sorted(changes, key=lambda item: item.path):
        key = os.path.normcase(change.path)
        before = base_index.get(key)
        after = candidate_index.get(key)
        documents.append(
            {
                "path": change.path,
                "kind": change.kind,
                "base_sha256": change.base_sha256,
                "candidate_sha256": change.candidate_sha256,
                "base_mode": None if before is None else stat.S_IMODE(before.mode),
                "candidate_mode": (
                    None if after is None else stat.S_IMODE(after.mode)
                ),
            }
        )
    return canonical_digest(
        {"schema_version": 1, "changes": documents, "diff": diff_text}
    )


def _diff_snapshots(
    base: tuple[SnapshotEntry, ...], candidate: tuple[SnapshotEntry, ...]
) -> tuple[DeliveryChange, ...]:
    base_index = {os.path.normcase(item.path): item for item in base}
    candidate_index = {os.path.normcase(item.path): item for item in candidate}
    changes: list[DeliveryChange] = []
    for key in sorted(set(base_index) | set(candidate_index)):
        before = base_index.get(key)
        after = candidate_index.get(key)
        if before is None and after is not None:
            changes.append(
                DeliveryChange(
                    after.path, "added", None, after.sha256,
                    stat.S_IMODE(after.mode),
                )
            )
        elif before is not None and after is None:
            changes.append(
                DeliveryChange(
                    before.path, "deleted", before.sha256, None,
                    stat.S_IMODE(before.mode),
                )
            )
        elif before is not None and after is not None:
            if before.sha256 != after.sha256 or (
                stat.S_IMODE(before.mode) != stat.S_IMODE(after.mode)
            ):
                changes.append(
                    DeliveryChange(
                        after.path, "modified", before.sha256, after.sha256,
                        stat.S_IMODE(after.mode),
                    )
                )
    return tuple(changes)


def _required_bytes(
    changes: tuple[DeliveryChange, ...],
    base_index: dict[str, SnapshotEntry],
    candidate_index: dict[str, SnapshotEntry],
) -> int:
    required = 0
    for change in changes:
        key = os.path.normcase(change.path)
        if change.kind in _WRITE_KINDS:
            required += candidate_index[key].size
        if change.kind != "added":
            required += base_index[key].size
    return required


def _resolve_directory(
    root: str | os.PathLike[str], code: str
) -> str:
    try:
        raw = os.fspath(root)
    except TypeError:
        raise WorkspaceDeliveryError(code) from None
    if not isinstance(raw, str) or not raw or "\x00" in raw:
        raise WorkspaceDeliveryError(code)
    try:
        absolute = os.path.abspath(raw)
        info = os.lstat(absolute)
    except (OSError, ValueError):
        raise WorkspaceDeliveryError(code) from None
    if is_link_or_reparse(info) or not stat.S_ISDIR(info.st_mode):
        raise WorkspaceDeliveryError(code)
    try:
        resolved = os.path.realpath(absolute, strict=True)
        resolved_info = os.lstat(resolved)
    except (OSError, ValueError):
        raise WorkspaceDeliveryError(code) from None
    if is_link_or_reparse(resolved_info) or not stat.S_ISDIR(resolved_info.st_mode):
        raise WorkspaceDeliveryError(code)
    return resolved


def _identity_digest(resolved_root: str) -> str:
    """与沙箱候选副本、容器挂载摘要相同的宿主身份（schema v1）。"""

    try:
        info = os.stat(resolved_root)
    except OSError:
        raise WorkspaceDeliveryError("workspace_delivery_root_invalid") from None
    if not stat.S_ISDIR(info.st_mode):
        raise WorkspaceDeliveryError("workspace_delivery_root_invalid")
    return canonical_digest(host_identity_document(resolved_root, info))


def _request_id(workspace_ref: str, version: int, patch_digest: str) -> UUID:
    document = json.dumps(
        {
            "workspace_ref": workspace_ref,
            "version": version,
            "patch_digest": patch_digest,
        },
        ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        allow_nan=False,
    )
    return uuid5(NAMESPACE_URL, "koawa-v2:workspace-delivery:" + document)


def _walk_path(
    root: str,
    relative: str,
    *,
    missing_code: str,
    link_code: str,
    allow_missing_final: bool = False,
) -> tuple[str, os.stat_result | None]:
    """在 ``root`` 下逐组件 lstat；链接/reparse 一律按 ``link_code`` 拒绝。"""

    parts = relative.split("/")
    current = root
    info: os.stat_result | None = None
    for index, part in enumerate(parts):
        current = os.path.join(current, part)
        try:
            info = os.lstat(current)
        except FileNotFoundError:
            if allow_missing_final and index == len(parts) - 1:
                return current, None
            raise WorkspaceDeliveryError(missing_code) from None
        except OSError:
            raise WorkspaceDeliveryError(missing_code) from None
        if is_link_or_reparse(info):
            raise WorkspaceDeliveryError(link_code) from None
        if index < len(parts) - 1:
            if not stat.S_ISDIR(info.st_mode):
                raise WorkspaceDeliveryError(missing_code) from None
        elif not stat.S_ISREG(info.st_mode):
            raise WorkspaceDeliveryError(missing_code) from None
    return current, info


def _target_path(root: str, relative: str) -> str:
    return os.path.join(root, *relative.split("/"))


def _sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _hash_file(path: str) -> tuple[str, int]:
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
    no_follow = getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags | no_follow)
    except OSError:
        raise WorkspaceDeliveryError("workspace_delivery_snapshot_invalid") from None
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise WorkspaceDeliveryError("workspace_delivery_snapshot_invalid")
        digest = hashlib.sha256()
        size = 0
        while True:
            chunk = os.read(descriptor, _CHUNK_BYTES)
            if not chunk:
                break
            size += len(chunk)
            if size > _MAX_FILE_BYTES:
                raise WorkspaceDeliveryError("workspace_delivery_too_large")
            digest.update(chunk)
        return digest.hexdigest(), size
    except OSError:
        raise WorkspaceDeliveryError("workspace_delivery_snapshot_invalid") from None
    finally:
        os.close(descriptor)


def _read_expected(path: str, size: int, sha256: str, code: str) -> bytes:
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
    no_follow = getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags | no_follow)
    except OSError:
        raise WorkspaceDeliveryError(code) from None
    try:
        try:
            info = os.fstat(descriptor)
        except OSError:
            raise WorkspaceDeliveryError(code) from None
        if not stat.S_ISREG(info.st_mode) or info.st_size != size:
            raise WorkspaceDeliveryError(code)
        chunks: list[bytes] = []
        remaining = size
        while remaining > 0:
            chunk = os.read(descriptor, min(_CHUNK_BYTES, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        if remaining != 0:
            raise WorkspaceDeliveryError(code)
        if os.read(descriptor, 1):
            raise WorkspaceDeliveryError(code)
        data = b"".join(chunks)
        if _sha256_bytes(data) != sha256:
            raise WorkspaceDeliveryError(code)
        return data
    except OSError:
        raise WorkspaceDeliveryError(code) from None
    finally:
        os.close(descriptor)


def _read_bounded(path: str, limit: int) -> bytes:
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
    no_follow = getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags | no_follow)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise OSError(errno.EINVAL, "not a regular file")
        chunks: list[bytes] = []
        remaining = limit
        while remaining > 0:
            chunk = os.read(descriptor, min(_CHUNK_BYTES, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        if os.read(descriptor, 1):
            raise OSError(errno.EFBIG, "file grew beyond limit")
        return b"".join(chunks)
    finally:
        os.close(descriptor)


# ---------------------------------------------------------------------------
# diff 校验
# ---------------------------------------------------------------------------


def _validated_diff(diff_text: str | None) -> str:
    if diff_text is None:
        return ""
    if not isinstance(diff_text, str):
        raise WorkspaceDeliveryError("workspace_delivery_diff_invalid")
    try:
        encoded = diff_text.encode("utf-8", "strict")
    except UnicodeEncodeError:
        raise WorkspaceDeliveryError("workspace_delivery_diff_invalid") from None
    if b"\x00" in encoded:
        raise WorkspaceDeliveryError("workspace_delivery_diff_invalid")
    if len(encoded) > _MAX_DIFF_BYTES:
        raise WorkspaceDeliveryError("workspace_delivery_too_large")
    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            for token in _diff_arguments(line[len("diff --git "):]):
                _check_diff_path(token)
        elif line.startswith("--- ") or line.startswith("+++ "):
            _check_diff_path(line[4:].split("\t", 1)[0].strip())
        elif line.startswith(("rename from ", "rename to ", "copy from ", "copy to ")):
            _check_diff_path(line.split(" ", 2)[2].strip())
        elif line.startswith("Binary files "):
            body = line[len("Binary files "):]
            for piece in body.split(" and "):
                token = piece[:-len(" differ")] if piece.endswith(" differ") else piece
                _check_diff_path(token.strip())
    return diff_text


def _diff_arguments(value: str) -> list[str]:
    try:
        return shlex.split(value, posix=True)
    except ValueError:
        return value.split()


def _check_diff_path(token: str) -> None:
    if not token:
        raise WorkspaceDeliveryError("workspace_delivery_diff_invalid")
    if token in {"/dev/null", "dev/null"}:
        return
    if token.startswith('"') and token.endswith('"') and len(token) >= 2:
        token = token[1:-1]
    for prefix in ("a/", "b/"):
        if token.startswith(prefix):
            token = token[2:]
            break
    if not token:
        raise WorkspaceDeliveryError("workspace_delivery_diff_invalid")
    if token.startswith(("/", "\\")) or PureWindowsPath(token).drive:
        raise WorkspaceDeliveryError("workspace_delivery_diff_invalid")
    if any(part == ".." for part in re.split(r"[\\/]+", token)):
        raise WorkspaceDeliveryError("workspace_delivery_diff_invalid")


# ---------------------------------------------------------------------------
# 交付锁
# ---------------------------------------------------------------------------


def _resolve_lock_path(
    lock_path: str | os.PathLike[str] | None,
    candidate_root: str,
    target_root: str,
    identity: str,
) -> str:
    if lock_path is None:
        lock_path = os.path.join(os.path.dirname(candidate_root), _LOCK_NAME)
    try:
        raw = os.fspath(lock_path)
    except TypeError:
        raise WorkspaceDeliveryError("workspace_delivery_lock_unsafe") from None
    if not isinstance(raw, str) or not raw or "\x00" in raw:
        raise WorkspaceDeliveryError("workspace_delivery_lock_unsafe")
    path = os.path.abspath(raw)
    if not _lock_location_safe(path, candidate_root, target_root):
        raise WorkspaceDeliveryError("workspace_delivery_lock_unsafe")
    return path


def _lock_location_safe(path: str, candidate_root: str, target_root: str) -> bool:
    name = os.path.basename(path)
    if name in {"", ".", ".."}:
        return False
    if _has_git_component(path):
        return False
    parent = os.path.dirname(path)
    try:
        real_parent = os.path.realpath(parent, strict=True)
    except (OSError, ValueError):
        real_parent = os.path.abspath(parent)
    resolved = os.path.join(real_parent, name)
    if _has_git_component(resolved):
        return False
    if is_within(resolved, candidate_root) or is_within(resolved, target_root):
        return False
    try:
        info = os.lstat(resolved)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return not is_link_or_reparse(info) and stat.S_ISREG(info.st_mode)


def _has_git_component(path: str) -> bool:
    try:
        parts = PurePath(path).parts
    except (TypeError, ValueError):
        return True
    return any(
        part.rstrip(" .").casefold() == _GIT_COMPONENT for part in parts
    )


def _prepare_lock_directory(path: str) -> None:
    parent = os.path.dirname(path)
    if not parent:
        raise WorkspaceDeliveryError("workspace_delivery_lock_unsafe")
    try:
        info = os.lstat(parent)
    except FileNotFoundError:
        try:
            os.makedirs(parent, mode=0o700, exist_ok=True)
            info = os.lstat(parent)
        except OSError:
            raise WorkspaceDeliveryError(
                "workspace_delivery_lock_unsafe"
            ) from None
    except OSError:
        raise WorkspaceDeliveryError("workspace_delivery_lock_unsafe") from None
    if is_link_or_reparse(info) or not stat.S_ISDIR(info.st_mode):
        raise WorkspaceDeliveryError("workspace_delivery_lock_unsafe")


def _acquire_lock(path: str) -> int:
    _prepare_lock_directory(path)
    try:
        existing = os.lstat(path)
    except FileNotFoundError:
        existing = None
    except OSError:
        raise WorkspaceDeliveryError("workspace_delivery_lock_unsafe") from None
    if existing is not None and (
        is_link_or_reparse(existing) or not stat.S_ISREG(existing.st_mode)
    ):
        raise WorkspaceDeliveryError("workspace_delivery_lock_unsafe")
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_BINARY", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags, 0o600)
    except OSError as error:
        if getattr(error, "errno", None) == errno.ELOOP:
            raise WorkspaceDeliveryError("workspace_delivery_lock_unsafe") from None
        raise WorkspaceDeliveryError("workspace_delivery_locked") from None
    try:
        lock_descriptor(descriptor)
    except OSError:
        os.close(descriptor)
        raise WorkspaceDeliveryError("workspace_delivery_locked") from None
    return descriptor


def _release_lock(descriptor: int) -> None:
    try:
        unlock_descriptor(descriptor)
    except OSError:
        pass
    finally:
        os.close(descriptor)


# ---------------------------------------------------------------------------
# 写前复核与写回
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _PreparedWrites:
    candidate_data: dict[str, bytes]
    base_data: dict[str, bytes]
    base_modes: dict[str, int]


def _verify_and_collect(plan: DeliveryPlan, target: str) -> _PreparedWrites:
    """逐文件复核基线并预读候选字节；任何不一致都在首次写之前抛出。"""

    base_index = {os.path.normcase(item.path): item for item in plan.base_snapshot}
    candidate_index = {
        os.path.normcase(item.path): item for item in plan.candidate_snapshot
    }
    if _required_bytes(plan.changes, base_index, candidate_index) > _MAX_DELIVERY_BYTES:
        raise WorkspaceDeliveryError("workspace_delivery_too_large")

    candidate_data: dict[str, bytes] = {}
    base_data: dict[str, bytes] = {}
    base_modes: dict[str, int] = {}
    for change in plan.changes:
        key = os.path.normcase(change.path)
        target_path, info = _walk_path(
            target, change.path,
            missing_code="workspace_delivery_baseline_mismatch",
            link_code="workspace_delivery_baseline_mismatch",
            allow_missing_final=change.kind == "added",
        )
        if change.kind == "added":
            if info is not None:
                raise WorkspaceDeliveryError("workspace_delivery_baseline_mismatch")
        else:
            if info is None:
                raise WorkspaceDeliveryError("workspace_delivery_baseline_mismatch")
            base_entry = base_index[key]
            base_data[change.path] = _read_expected(
                target_path, base_entry.size, base_entry.sha256,
                "workspace_delivery_baseline_mismatch",
            )
            base_modes[change.path] = stat.S_IMODE(info.st_mode)
        if change.kind in _WRITE_KINDS:
            candidate_entry = candidate_index[key]
            candidate_path, _ = _walk_path(
                plan.candidate_root, change.path,
                missing_code="workspace_delivery_snapshot_changed",
                link_code="workspace_delivery_snapshot_changed",
            )
            candidate_data[change.path] = _read_expected(
                candidate_path, candidate_entry.size, candidate_entry.sha256,
                "workspace_delivery_snapshot_changed",
            )
    return _PreparedWrites(candidate_data, base_data, base_modes)


def _apply_writes(
    plan: DeliveryPlan, target: str, writes: _PreparedWrites
) -> None:
    temps: list[str] = []
    committed: list[DeliveryChange] = []
    mutated = False
    try:
        staged: list[tuple[DeliveryChange, str]] = []
        for change in plan.changes:
            if change.kind == "deleted":
                continue
            target_path = _target_path(target, change.path)
            mode = _file_mode(
                writes.base_modes.get(change.path, stat.S_IMODE(change.mode))
            )
            temp_path = _write_temp_file(
                os.path.dirname(target_path), writes.candidate_data[change.path], mode
            )
            temps.append(temp_path)
            staged.append((change, temp_path))
        for change, temp_path in staged:
            os.replace(temp_path, _target_path(target, change.path))
            temps.remove(temp_path)
            committed.append(change)
            mutated = True
        for change in plan.changes:
            if change.kind != "deleted":
                continue
            os.remove(_target_path(target, change.path))
            committed.append(change)
            mutated = True
        _verify_written(plan, target)
    except Exception:
        _discard_temps(temps)
        if not mutated:
            raise WorkspaceDeliveryError(
                "workspace_delivery_write_failed"
            ) from None
        if _rollback(committed, target, writes):
            raise WorkspaceDeliveryError(
                "workspace_delivery_write_failed"
            ) from None
        raise WorkspaceDeliveryError(
            "workspace_delivery_outcome_unknown"
        ) from None
    finally:
        _discard_temps(temps)


def _write_temp_file(parent: str, data: bytes, mode: int) -> str:
    descriptor, temp_path = tempfile.mkstemp(
        prefix=_TEMP_PREFIX, suffix=".tmp", dir=parent
    )
    try:
        view = memoryview(data)
        while view:
            written = os.write(descriptor, view)
            if written <= 0:
                raise OSError(errno.EIO, "short write")
            view = view[written:]
        os.fsync(descriptor)
    except Exception:
        try:
            os.close(descriptor)
        except OSError:
            pass
        _unlink_quietly(temp_path)
        raise
    os.close(descriptor)
    try:
        os.chmod(temp_path, mode)
    except OSError:
        _unlink_quietly(temp_path)
        raise
    return temp_path


def _verify_written(plan: DeliveryPlan, target: str) -> None:
    candidate_index = {
        os.path.normcase(item.path): item for item in plan.candidate_snapshot
    }
    for change in plan.changes:
        target_path = _target_path(target, change.path)
        if change.kind == "deleted":
            if os.path.lexists(target_path):
                raise WorkspaceDeliveryError("workspace_delivery_snapshot_changed")
            continue
        entry = candidate_index[os.path.normcase(change.path)]
        try:
            info = os.lstat(target_path)
        except OSError:
            raise WorkspaceDeliveryError(
                "workspace_delivery_snapshot_changed"
            ) from None
        if is_link_or_reparse(info) or not stat.S_ISREG(info.st_mode):
            raise WorkspaceDeliveryError("workspace_delivery_snapshot_changed")
        try:
            data = _read_bounded(target_path, entry.size + 1)
        except OSError:
            raise WorkspaceDeliveryError(
                "workspace_delivery_snapshot_changed"
            ) from None
        if len(data) != entry.size or _sha256_bytes(data) != entry.sha256:
            raise WorkspaceDeliveryError("workspace_delivery_snapshot_changed")


def _rollback(
    committed: list[DeliveryChange], target: str, writes: _PreparedWrites
) -> bool:
    succeeded = True
    for change in reversed(committed):
        try:
            target_path = _target_path(target, change.path)
            if change.kind == "added":
                try:
                    info = os.lstat(target_path)
                except FileNotFoundError:
                    continue
                except OSError:
                    succeeded = False
                    continue
                if is_link_or_reparse(info) or not stat.S_ISREG(info.st_mode):
                    succeeded = False
                    continue
                current = _read_bounded(target_path, _MAX_FILE_BYTES)
                if current != writes.candidate_data.get(change.path):
                    succeeded = False
                    continue
                os.remove(target_path)
                continue
            data = writes.base_data[change.path]
            mode = _file_mode(writes.base_modes[change.path])
            temp_path = _write_temp_file(os.path.dirname(target_path), data, mode)
            try:
                os.replace(temp_path, target_path)
            except OSError:
                _unlink_quietly(temp_path)
                raise
        except Exception:
            succeeded = False
    return succeeded


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------


def _require_ref(value: object, code: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise WorkspaceDeliveryError(code)
    if len(value) > _MAX_REF_CHARS:
        raise WorkspaceDeliveryError(code)
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise WorkspaceDeliveryError(code)
    return value


def _check_limit(value: int, code: str) -> int:
    if type(value) is not int or value < 1:
        raise WorkspaceDeliveryError(code)
    return value


def _file_mode(value: int) -> int:
    mode = stat.S_IMODE(value) & 0o7777
    return mode or 0o644


def _discard_temps(paths: list[str]) -> None:
    for path in paths:
        _unlink_quietly(path)


def _unlink_quietly(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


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
