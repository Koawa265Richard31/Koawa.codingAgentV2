"""持久 subject 审批的操作者文档与档位无关结果。

与模式门面分开，保持各自单一职责且体积可控：门面负责应用决定，本模块负责
渲染审批记录、把记录中的决定绑定到内层扩围请求文档，并把审批/交付状态映射
成 :class:`ModeOutcome`。本模块不拥有事件流，也不保存第二套审批状态机。
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5

from ...approval_decision import ApprovalDecision, ApprovalSubjectKind
from ...authorization.approval_service import (
    ApprovalError,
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
    "ModeOutcome",
    "STALE_DELIVERY_CODES",
    "covered_outcome",
    "delivery_request_outcome",
    "inner_decision",
    "is_stale_delivery_code",
    "load_subject",
    "mcp_document",
    "mcp_status_outcome",
    "pending_subject_documents",
    "read_document",
    "read_request_outcome",
    "read_status_outcome",
    "request_id_for",
    "resolve_subject_outcome",
    "stale_document",
    "subject_document",
]

KIND_READ = ApprovalSubjectKind.READ_EXPANSION
KIND_MCP = ApprovalSubjectKind.MCP_EXPANSION
KIND_DELIVERY = ApprovalSubjectKind.WORKSPACE_DELIVERY

#: 交付应用失败中代表“请求已过期/候选已变”的稳定错误码。
STALE_DELIVERY_CODES = frozenset({
    "sandbox_write_delivery_not_prepared",
    "sandbox_write_delivery_version_mismatch",
    "workspace_delivery_snapshot_changed",
})


def is_stale_delivery_code(code: object) -> bool:
    """交付应用失败码是否表示请求已过期/候选已变。"""
    return isinstance(code, str) and (
        code in STALE_DELIVERY_CODES or "mismatch" in code
    )


@dataclass(frozen=True, slots=True)
class ModeOutcome:
    """一条档位决定的档位无关结果。

    ``code`` 是稳定、内容无关的错误/结果码；``document`` 是操作者可见的
    中性文档。应用层只把本值转成命令结果，不再解释档位或审批状态。
    """

    ok: bool
    code: str
    document: Mapping[str, Any]

    def __post_init__(self) -> None:
        if type(self.ok) is not bool:
            raise ValueError("mode outcome ok must be bool")
        if not isinstance(self.code, str) or not self.code:
            raise ValueError("mode outcome code must be non-empty text")
        if not isinstance(self.document, Mapping):
            raise ValueError("mode outcome document must be a mapping")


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


def stale_document(
    record: SubjectApprovalRecord, approvals: ApprovalService,
) -> dict[str, Any]:
    """把一条过期/不可应用的审批渲染成显式 stale 文档。"""

    document = subject_document(record, approvals)
    document["status"] = "stale"
    document["approval_version"] = record.version
    return document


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


def covered_outcome(label: str, kind: str) -> ModeOutcome:
    """扩围请求已被现有范围覆盖时的结果。"""

    return ModeOutcome(
        True,
        "expansion_not_required",
        {"kind": kind, "mode": label, "status": "covered"},
    )


def read_status_outcome(document: Mapping[str, Any]) -> ModeOutcome:
    """读取扩围文档的状态码。"""

    code = (
        "expansion_approved"
        if document.get("status") == "approved"
        else "expansion_denied"
    )
    return ModeOutcome(True, code, document)


def read_request_outcome(document: Mapping[str, Any]) -> ModeOutcome:
    """读取扩围请求文档的状态码（pending 不得被读成 denied）。"""

    status = document.get("status")
    if status == "approved":
        code = "expansion_approved"
    elif status == "denied":
        code = "expansion_denied"
    else:
        code = "expansion_pending"
    return ModeOutcome(True, code, document)


def mcp_status_outcome(document: Mapping[str, Any]) -> ModeOutcome:
    """MCP 扩围文档的状态码。"""

    status = document.get("status")
    if status == "approved":
        code = "mcp_expansion_approved"
    elif status == "denied":
        code = "mcp_expansion_denied"
    else:
        code = "mcp_expansion_pending"
    return ModeOutcome(True, code, document)


def delivery_request_outcome(document: Mapping[str, Any]) -> ModeOutcome:
    """交付准备文档的状态码。"""

    if document.get("status") == "pending":
        return ModeOutcome(True, "delivery_requested", document)
    return _delivery_resolution_outcome(document)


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


def load_subject(
    approvals: ApprovalService,
    request_id: object,
    kind: ApprovalSubjectKind,
    code: str,
) -> SubjectApprovalRecord:
    """按 request_id 载入一条确切的 subject 审批记录。"""

    try:
        resolved = UUID(str(request_id))
    except (TypeError, ValueError):
        raise AgentError(code) from None
    record = approvals.load_subject(resolved)
    if record is None or record.kind is not kind:
        raise AgentError(code)
    return record


def resolve_subject_outcome(
    approvals: ApprovalService,
    record: SubjectApprovalRecord,
    *,
    approved: bool,
    expected_version: int | None,
    apply: Callable[[SubjectApprovalRecord], Mapping[str, Any]],
) -> ModeOutcome:
    """落定一条已载入的 subject 审批、应用结果并映射为中性结果。

    版本核对、状态迁移与错误码选择都集中在这里；调用方只需提供“把已落定
    记录应用到当前档位”的具名操作。持久决定仍只由 ``ApprovalService`` 写。
    """

    delivery = record.kind is KIND_DELIVERY
    if expected_version is None:
        if delivery:
            return ModeOutcome(
                False,
                "delivery_expected_version_required",
                subject_document(record, approvals),
            )
        expected_version = record.version
    if (
        delivery
        and expected_version != record.version
        and expected_version == record.request.get("version")
    ):
        # 交付文档版本与审批流版本是两个计数器；两者都能选中同一条记录。
        expected_version = record.version
    stale_code = (
        "workspace_delivery_stale" if delivery else "approval_version_stale"
    )
    if record.status is SubjectApprovalStatus.PENDING:
        try:
            record = approvals.resolve_subject(
                record.request_id,
                approved,
                expected_version=expected_version,
                approver_principal_id="operator",
            )
        except ApprovalError as exc:
            if delivery and exc.code in {
                "approval_version_stale",
                "approval_already_resolved",
            }:
                return ModeOutcome(
                    False,
                    "workspace_delivery_stale",
                    stale_document(record, approvals),
                )
            raise
    else:
        if record.version != expected_version:
            return ModeOutcome(
                False, stale_code, subject_document(record, approvals),
            )
        if record.status is SubjectApprovalStatus.GRANTED:
            if not approved:
                return ModeOutcome(
                    False,
                    "approval_already_resolved",
                    subject_document(record, approvals),
                )
        elif record.status is SubjectApprovalStatus.DENIED:
            if approved:
                return ModeOutcome(
                    False,
                    "approval_already_resolved",
                    subject_document(record, approvals),
                )
        elif record.status is SubjectApprovalStatus.OUTCOME_UNKNOWN:
            return ModeOutcome(
                False,
                "workspace_delivery_outcome_unknown"
                if delivery
                else "approval_already_resolved",
                subject_document(record, approvals),
            )
        else:
            return ModeOutcome(
                False,
                stale_code if delivery else "approval_already_resolved",
                subject_document(record, approvals),
            )
    try:
        document = apply(record)
    except ApprovalError:
        raise
    except Exception as exc:
        code = getattr(exc, "code", None)
        if code is None:
            raise
        if delivery and is_stale_delivery_code(code):
            return ModeOutcome(
                False,
                "workspace_delivery_stale",
                stale_document(record, approvals),
            )
        raise
    return _subject_document_outcome(record.kind, document)


def _subject_document_outcome(
    kind: ApprovalSubjectKind, document: Mapping[str, Any],
) -> ModeOutcome:
    if kind is KIND_DELIVERY:
        return _delivery_resolution_outcome(document)
    if kind is KIND_READ:
        return read_status_outcome(document)
    if kind is KIND_MCP:
        return mcp_status_outcome(document)
    raise AgentError("approval_subject_invalid")


def _delivery_resolution_outcome(
    document: Mapping[str, Any],
) -> ModeOutcome:
    """交付结果文档的唯一状态映射（准备与落定共用）。"""

    status = document.get("status")
    if status == "applied":
        return ModeOutcome(True, "delivery_applied", document)
    if status == "denied":
        return ModeOutcome(True, "delivery_denied", document)
    if status == "outcome_unknown":
        return ModeOutcome(
            False, "workspace_delivery_outcome_unknown", document,
        )
    return ModeOutcome(False, "workspace_delivery_stale", document)


def _status_label(record: SubjectApprovalRecord) -> str:
    if record.status is SubjectApprovalStatus.GRANTED:
        return "approved"
    return record.status.value
