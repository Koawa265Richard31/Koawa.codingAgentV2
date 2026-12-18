"""sandbox_write 交付在 D9 持久 subject 审批上的只读视图。

本模块刻意不拥有任何事件流、状态机或事件词汇。唯一的持久记录在
:class:`ApprovalService` 中；交付调用方在这里读取它，并把审批状态翻译回既有
的交付 payload 视图。因此重启后看到的是同一份 pending / 已决定 / 结果事实，
不需要重放任何私有日志。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from uuid import UUID

from ..approval_decision import ApprovalSubjectKind
from ..authorization.approval_service import (
    ApprovalService,
    SubjectApprovalRecord,
    SubjectApprovalStatus,
)

__all__ = ["DeliveryJournal"]

_STATUS_VIEW: dict[SubjectApprovalStatus, str] = {
    SubjectApprovalStatus.PENDING: "pending",
    # 已批准但尚未写回：仍可重试，从操作者视角仍是待处理。
    SubjectApprovalStatus.GRANTED: "pending",
    SubjectApprovalStatus.DENIED: "denied",
    SubjectApprovalStatus.APPLIED: "applied",
    SubjectApprovalStatus.OUTCOME_UNKNOWN: "outcome_unknown",
    SubjectApprovalStatus.FAILED: "failed",
    SubjectApprovalStatus.STALE: "stale",
}


class DeliveryJournal:
    """``ApprovalService`` 记录之上的只读交付投影。"""

    def __init__(self, approvals: ApprovalService) -> None:
        if not isinstance(approvals, ApprovalService):
            raise TypeError("approvals must be ApprovalService")
        self._approvals = approvals

    def record(self, request_id: object) -> SubjectApprovalRecord | None:
        """若 ``request_id`` 是交付审批则返回其记录，否则 ``None``。"""

        try:
            resolved = UUID(str(request_id))
        except (TypeError, ValueError):
            return None
        record = self._approvals.load_subject(resolved)
        if record is None or record.kind is not ApprovalSubjectKind.WORKSPACE_DELIVERY:
            return None
        return record

    def pending(self) -> SubjectApprovalRecord | None:
        """仍在等待操作者决定的第一条交付审批。"""

        for record in self._approvals.pending_subjects():
            if record.kind is ApprovalSubjectKind.WORKSPACE_DELIVERY:
                return record
        return None

    def document(self, record: SubjectApprovalRecord) -> dict[str, Any]:
        """渲染既有 9 字段交付 payload，并附上审批视图。"""

        if record.kind is not ApprovalSubjectKind.WORKSPACE_DELIVERY:
            raise TypeError("record is not a workspace delivery approval")
        document = _payload(record.request)
        document["status"] = _STATUS_VIEW.get(record.status, "failed")
        document["approval_version"] = record.version
        document["expires_at"] = record.expires_at.isoformat()
        return document

    def state(self, request_id: object) -> dict[str, Any] | None:
        """返回某个请求的交付视图；未知请求返回 ``None``。"""

        record = self.record(request_id)
        return None if record is None else self.document(record)

    def pending_document(self) -> dict[str, Any] | None:
        """返回第一条待处理交付文档（如有）。"""

        record = self.pending()
        return None if record is None else self.document(record)


def _payload(value: object) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise TypeError("delivery approval request must be a mapping")
    return dict(value)
