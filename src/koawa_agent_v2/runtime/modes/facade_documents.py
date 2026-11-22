"""持久 subject 审批的操作者可见文档。

与模式门面分开，保持各自单一职责且体积可控：门面负责应用决定，本模块负责
渲染审批记录，并把记录中的决定绑定到内层扩围请求文档。
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5

from ...approval_decision import ApprovalDecision, ApprovalSubjectKind
from ...authorization.approval_service import (
    ApprovalService,
    SubjectApprovalRecord,
    SubjectApprovalStatus,
)
from ...errors import AgentError
from ...workspace.delivery_journal import DeliveryJournal

__all__ = [
    "KIND_DELIVERY",
    "KIND_MCP",
    "KIND_READ",
    "inner_decision",
    "mcp_document",
    "pending_subject_documents",
    "read_document",
    "request_id_for",
    "subject_document",
]

KIND_READ = ApprovalSubjectKind.READ_EXPANSION
KIND_MCP = ApprovalSubjectKind.MCP_EXPANSION
KIND_DELIVERY = ApprovalSubjectKind.WORKSPACE_DELIVERY


def pending_subject_documents(
    approvals: ApprovalService,
) -> list[dict[str, Any]]:
    """操作者界面的待处理交付/扩围审批。"""

    return [
        subject_document(record, approvals)
        for record in approvals.pending_subjects()
    ]


def subject_document(
    record: SubjectApprovalRecord, approvals: ApprovalService,
) -> dict[str, Any]:
    """按操作者可见形状渲染一条 subject 审批。"""

    if record.kind is KIND_DELIVERY:
        return DeliveryJournal(approvals).document(record)
    if record.kind is KIND_READ:
        return read_document(record)
    if record.kind is KIND_MCP:
        return mcp_document(record)
    raise AgentError("approval_subject_invalid")


def read_document(record: SubjectApprovalRecord) -> dict[str, Any]:
    """读取扩围文档（档位标签属于持久请求的一部分）。"""

    details = dict(record.request)
    return {
        "kind": "read_expansion",
        "mode": str(details.get("mode", "")),
        "request_id": str(record.request_id),
        "status": _status_label(record),
        "request": dict(details.get("request") or {}),
        "version": record.version,
        "expires_at": record.expires_at.isoformat(),
    }


def mcp_document(record: SubjectApprovalRecord) -> dict[str, Any]:
    """MCP 扩围文档。"""

    details = dict(record.request)
    return {
        "kind": "mcp_expansion",
        "request_id": str(record.request_id),
        "status": _status_label(record),
        "request": dict(details.get("request") or {}),
        "version": record.version,
        "expires_at": record.expires_at.isoformat(),
    }


def inner_decision(
    record: SubjectApprovalRecord, document: Mapping[str, Any],
) -> ApprovalDecision:
    """把持久决定绑定到内层扩围请求文档。

    审批记录把请求包成 ``{"mode": ..., "request": ...}`` 或
    ``{"request": ...}``，重启恢复时据此知道应用到哪里；纯模型只校验内层
    请求文档。
    """

    base = record.decision()
    return ApprovalDecision(
        base.kind,
        base.subject_id,
        base.request_id,
        base.version,
        base.granted,
        document,
    )


def request_id_for(
    kind: ApprovalSubjectKind, details: Mapping[str, Any],
) -> UUID:
    """为幂等的模式请求生成确定性审批 request_id。"""

    encoded = json.dumps(
        dict(details), ensure_ascii=False, sort_keys=True,
        separators=(",", ":"), allow_nan=False,
    )
    return uuid5(
        NAMESPACE_URL, f"koawa-mode-approval:{kind.value}:{encoded}",
    )


def _status_label(record: SubjectApprovalRecord) -> str:
    if record.status is SubjectApprovalStatus.GRANTED:
        return "approved"
    return record.status.value
