"""运行时模式门面的交付半边。

所有持久化都经过 :class:`ApprovalService`；本模块只把一份已准备的沙箱请求
变成待处理 subject 审批，并通过 ``SandboxWriteMode.resolve_delivery`` 应用已
落定记录。它不拥有事件流、状态机或事件词汇。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from uuid import UUID

from ...authorization.approval_service import (
    ApprovalService,
    SubjectApprovalRecord,
    SubjectApprovalStatus,
)
from ...errors import AgentError
from ...workspace.delivery_journal import DeliveryJournal
from .facade_documents import KIND_DELIVERY

__all__ = ["apply_delivery", "model_delivery_status", "prepare_delivery"]

_STALE_DELIVERY_CODES = frozenset({
    "sandbox_write_delivery_not_prepared",
    "sandbox_write_delivery_version_mismatch",
    "workspace_delivery_snapshot_changed",
})


def prepare_delivery(
    approvals: ApprovalService,
    mode: object | None,
    *,
    integration_receipt_ref: object,
    test_passed: bool,
) -> dict[str, Any]:
    """准备模式请求并持久化其待处理审批。"""

    if mode is None:
        raise AgentError("sandbox_write_mode_required")
    payload = mode.prepare_delivery(
        integration_receipt_ref=integration_receipt_ref,
        test_passed=test_passed,
    )
    request_id = UUID(str(payload["request_id"]))
    record = approvals.request_subject(
        kind=KIND_DELIVERY,
        subject_id=request_id,
        request_id=request_id,
        request=payload,
    )
    if record.status is SubjectApprovalStatus.GRANTED:
        return apply_delivery(approvals, mode, record)
    return DeliveryJournal(approvals).document(record)


def model_delivery_status(
    approvals: ApprovalService,
    mode: object,
) -> dict[str, Any] | None:
    """Project the current session's delivery request without its diff or paths."""
    request_id = mode.delivery_request_id
    if request_id is None:
        return None
    record = DeliveryJournal(approvals).record(request_id)
    if record is None:
        return None
    status = record.status
    patch_digest = record.request["patch_digest"]
    current_digest = mode.current_patch_digest()
    if status is SubjectApprovalStatus.PENDING:
        approval, writeback = "pending", "not_applied"
    elif status is SubjectApprovalStatus.DENIED:
        approval, writeback = "denied", "not_applied"
    else:
        approval = "approved"
        # A grant without a durable writeback receipt does not establish
        # whether an interrupted writeback reached the host.
        writeback = "unconfirmed" if status is SubjectApprovalStatus.GRANTED else status.value
    return {
        "request_id": str(record.request_id),
        "approval_version": record.version,
        "patch_digest": patch_digest,
        "approval_status": approval,
        "writeback_status": writeback,
        "current_candidate_matches": (
            None if current_digest is None else current_digest == patch_digest
        ),
    }


def apply_delivery(
    approvals: ApprovalService,
    mode: object | None,
    record: SubjectApprovalRecord,
) -> dict[str, Any]:
    """通过沙箱模式应用一条已落定交付审批。"""

    if mode is None:
        raise AgentError("sandbox_write_mode_required")
    decision = record.decision()
    try:
        outcome = mode.resolve_delivery(decision=decision)
    except Exception as error:
        code = getattr(error, "code", "workspace_delivery_failed")
        if code == "workspace_delivery_outcome_unknown":
            _record_best_effort(
                approvals, record, "outcome_unknown",
                {"kind": "workspace_delivery",
                 "request_id": str(record.request_id),
                 "status": "outcome_unknown", "error": code},
            )
        elif code in _STALE_DELIVERY_CODES or "mismatch" in code:
            _record_best_effort(
                approvals, record, "stale",
                {"kind": "workspace_delivery",
                 "request_id": str(record.request_id),
                 "status": "stale", "error": code},
            )
        raise
    if not decision.granted:
        document = DeliveryJournal(approvals).document(record)
        document.update(outcome)
        return document
    status = outcome.get("status")
    if status == "applied":
        settled = _record_outcome(approvals, record, "applied", outcome)
    else:
        settled = _record_outcome(
            approvals, record, "failed", {**outcome, "status": "failed"},
        )
    document = DeliveryJournal(approvals).document(settled)
    document.update(outcome)
    return document


def _record_outcome(
    approvals: ApprovalService,
    record: SubjectApprovalRecord,
    status: str,
    outcome: Mapping[str, Any],
) -> SubjectApprovalRecord:
    try:
        return approvals.record_subject_outcome(
            record.request_id,
            expected_version=record.version,
            status=status,
            outcome=outcome,
        )
    except Exception:
        raise AgentError("workspace_delivery_journal_failed") from None


def _record_best_effort(
    approvals: ApprovalService,
    record: SubjectApprovalRecord,
    status: str,
    outcome: Mapping[str, Any],
) -> None:
    try:
        _record_outcome(approvals, record, status, outcome)
    except AgentError:
        pass
