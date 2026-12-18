"""交付门的纯值模型：稳定错误码、限额常量与不可变数据对象。

本模块是交付垂直切片的基座层：只做不可变数据与纯校验（快照差异、patch 绑定
摘要、引用字符检查），不做任何文件 I/O、不持锁、不写宿主。``DeliveryPlan``
在 ``__post_init__`` 里用同模块的纯差异函数复核 ``changes`` 与 ``patch_digest``
是否与两份快照同源，因此上层 ``delivery_snapshot`` / ``delivery_write`` 可以
单向 import 本模块。

边界：只依赖标准库、同级 ``identity`` 的规范摘要与 ``snapshot`` 的快照模型；
宿主绝对路径只允许出现在 :class:`DeliveryPlan` 的 ``repr=False`` 字段里。
"""

from __future__ import annotations

import os
import re
import stat
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Final
from uuid import UUID

from .identity import canonical_digest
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


# ---------------------------------------------------------------------------
# 纯校验与快照差异（无 I/O）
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
