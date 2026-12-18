"""typed-subject 审批记录：持久状态模型与 ``subject-approval`` 事件回放。

本模块只负责「记录 + 回放」：把一条 ``subject-approval`` 流重建为不可变的
:class:`SubjectApprovalRecord`，并定义请求/决定/结果三种事件词汇对应的稳定
状态。它不读时钟、不写事件库、不做审批编排，因此可以与
:class:`~koawa_agent_v2.authorization.approval_service.ApprovalService` 分
文件维护，保持各自单一职责。

唯一持久状态机仍归 :class:`ApprovalService`：终态（denied / applied /
outcome_unknown / failed / stale）不可复活，回放遇到非法迁移一律报
``EventStoreError``，绝不悄悄修正历史。
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any
from uuid import UUID

from ..approval_decision import ApprovalDecision, ApprovalSubjectKind, thaw_json
from ..control.event_store import EventStoreError, StreamId
from .approval_errors import ApprovalError

__all__ = [
    "SubjectApprovalRecord",
    "SubjectApprovalStatus",
    "rebuild_subject",
    "replace_subject",
    "subject_approval_stream",
    "subject_document",
    "subject_kind",
    "subject_outcome_status",
]


class SubjectApprovalStatus(StrEnum):
    """Lifecycle of a non-Turn approval (expansion / delivery request)."""

    PENDING = "pending"
    GRANTED = "granted"
    DENIED = "denied"
    APPLIED = "applied"
    OUTCOME_UNKNOWN = "outcome_unknown"
    FAILED = "failed"
    STALE = "stale"


@dataclass(frozen=True, slots=True, repr=False)
class SubjectApprovalRecord:
    """Durable typed-subject approval record (no Turn / execution identity).

    The same stream stores the request, the operator decision and the
    post-decision outcome, so delivery and expansion callers never need a
    second persistent state machine.  ``request`` is the exact JSON-safe
    request document the decision is bound to.
    """

    kind: ApprovalSubjectKind
    subject_id: UUID
    request_id: UUID
    request: Mapping[str, Any]
    status: SubjectApprovalStatus
    version: int
    expires_at: datetime
    approver_principal_id: str | None = None
    outcome: Mapping[str, Any] | None = None

    def __repr__(self) -> str:
        return (
            f"SubjectApprovalRecord(kind={self.kind.value!r}, "
            f"request_id={self.request_id}, status={self.status.value!r}, "
            f"version={self.version})"
        )

    def decision(self) -> ApprovalDecision:
        """Return the settled decision; only granted/denied records qualify."""

        if self.status is SubjectApprovalStatus.GRANTED:
            granted = True
        elif self.status is SubjectApprovalStatus.DENIED:
            granted = False
        else:
            raise ApprovalError("approval_not_decided")
        return ApprovalDecision(
            self.kind,
            self.subject_id,
            self.request_id,
            self.version,
            granted,
            self.request,
        )


def subject_approval_stream(request_id: UUID) -> StreamId:
    """一条 typed-subject 审批流的稳定身份（按 ``request_id``）。"""

    return StreamId("subject-approval", request_id)


def subject_kind(value: object) -> ApprovalSubjectKind:
    """把持久化/调用方传入的 subject 类型收敛到枚举。"""

    if isinstance(value, ApprovalSubjectKind):
        return value
    try:
        return ApprovalSubjectKind(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        raise ApprovalError("approval_subject_invalid") from None


def subject_document(value: object) -> dict[str, Any]:
    """冻结一份 JSON 安全的请求/结果文档。"""

    if not isinstance(value, Mapping):
        raise ApprovalError("approval_request_invalid")
    try:
        return json.loads(_json(thaw_json(dict(value))))
    except (TypeError, ValueError):
        raise ApprovalError("approval_request_invalid") from None


def subject_outcome_status(value: object) -> SubjectApprovalStatus:
    """只接受审批后的四种终态。"""

    mapping = {
        "applied": SubjectApprovalStatus.APPLIED,
        "outcome_unknown": SubjectApprovalStatus.OUTCOME_UNKNOWN,
        "failed": SubjectApprovalStatus.FAILED,
        "stale": SubjectApprovalStatus.STALE,
    }
    status = mapping.get(value) if isinstance(value, str) else None
    if status is None:
        raise ApprovalError("approval_outcome_invalid")
    return status


def rebuild_subject(
    request_id: UUID, events: tuple,
) -> SubjectApprovalRecord:
    """按事件迁移重建一条 typed-subject 审批记录。

    非法顺序、身份不符、终态复活都抛 ``EventStoreError``；回放不执行任何
    时钟判断，过期只会在 :meth:`ApprovalService.resolve_subject` 落定时发生。
    """

    state: SubjectApprovalRecord | None = None
    for event in events:
        payload = event.payload
        if event.event_type == "approval.subject-requested.v1":
            if state is not None:
                raise EventStoreError("invalid subject approval request order")
            if str(payload.get("request_id")) != str(request_id):
                raise EventStoreError("subject approval identity mismatch")
            state = SubjectApprovalRecord(
                subject_kind(payload.get("kind")),
                UUID(str(payload["subject_id"])),
                request_id,
                subject_document(payload.get("request")),
                SubjectApprovalStatus.PENDING,
                event.stream_version,
                datetime.fromisoformat(payload["expires_at"]),
            )
            continue
        if state is None or event.stream_version != state.version + 1:
            raise EventStoreError("invalid subject approval event order")
        if (
            str(payload.get("request_id")) != str(state.request_id)
            or str(payload.get("subject_id")) != str(state.subject_id)
        ):
            raise EventStoreError("subject approval identity mismatch")
        if event.event_type == "approval.subject-granted.v1":
            if state.status is not SubjectApprovalStatus.PENDING:
                raise EventStoreError("invalid subject grant transition")
            state = replace_subject(
                state,
                status=SubjectApprovalStatus.GRANTED,
                version=event.stream_version,
                approver_principal_id=payload.get("approver_principal_id"),
            )
        elif event.event_type in (
            "approval.subject-denied.v1", "approval.subject-expired.v1",
        ):
            if state.status is not SubjectApprovalStatus.PENDING:
                raise EventStoreError("invalid subject denial transition")
            state = replace_subject(
                state,
                status=SubjectApprovalStatus.DENIED,
                version=event.stream_version,
                approver_principal_id=payload.get("approver_principal_id"),
            )
        elif event.event_type == "approval.subject-outcome.v1":
            if state.status is not SubjectApprovalStatus.GRANTED:
                raise EventStoreError("invalid subject outcome transition")
            state = replace_subject(
                state,
                status=subject_outcome_status(payload.get("status")),
                version=event.stream_version,
                outcome=subject_document(payload.get("outcome")),
            )
        else:
            raise EventStoreError("unknown subject approval event")
    if state is None:
        raise EventStoreError("empty subject approval stream")
    return state


def replace_subject(
    record: SubjectApprovalRecord, **changes: Any,
) -> SubjectApprovalRecord:
    """返回替换了指定字段的不可变记录副本。"""

    values = {
        name: getattr(record, name)
        for name in record.__dataclass_fields__
    }
    values.update(changes)
    return SubjectApprovalRecord(**values)


def _json(value: Mapping[str, Any]) -> str:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True,
        separators=(",", ":"), allow_nan=False,
    )
