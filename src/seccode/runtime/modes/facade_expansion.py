"""读取与 MCP 扩围的档位运行时端口。

门面把档位对象与刷新回调托管在这里：本模块负责幂等持久化扩围请求、按持久
决定应用扩围，并把状态映射成中性结果。它不 import 装配层或应用层，也不在
模块导入时拉起工具或 Git 实现。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any

from ...authorization.approval_service import (
    ApprovalService,
    SubjectApprovalRecord,
    SubjectApprovalStatus,
)
from ...errors import AgentError
from .facade_documents import (
    KIND_MCP,
    KIND_READ,
    ModeOutcome,
    covered_outcome,
    inner_decision,
    load_subject,
    mcp_document,
    mcp_status_outcome,
    read_document,
    read_request_outcome,
    read_status_outcome,
    request_id_for,
    resolve_subject_outcome,
)

__all__ = ["ExpansionModes"]


class ExpansionModes:
    """读取/MCP 扩围端口：持有档位对象与刷新回调。"""

    __slots__ = (
        "approvals",
        "read_only",
        "user_trust",
        "refresh_read_only",
        "refresh_user_trust",
    )

    def __init__(
        self,
        *,
        approvals: ApprovalService,
        read_only: object | None = None,
        user_trust: object | None = None,
        refresh_read_only: Callable[[object], object] | None = None,
        refresh_user_trust: Callable[[object], object] | None = None,
    ) -> None:
        if not isinstance(approvals, ApprovalService):
            raise TypeError("approvals must be ApprovalService")
        self.approvals = approvals
        self.read_only = read_only
        self.user_trust = user_trust
        self.refresh_read_only = refresh_read_only
        self.refresh_user_trust = refresh_user_trust

    # ---------------------------------------------------------- read expansion

    def request_read(
        self, path: str, kind: str, purpose: str,
    ) -> ModeOutcome:
        """幂等持久化一条待处理读取扩围审批。"""

        label, request = self._read_request(path, kind, purpose)
        if request is None:
            return covered_outcome(label, "read_expansion")
        document = dict(request.as_dict())
        details = {"mode": label, "request": document}
        request_id = request_id_for(KIND_READ, details)
        record = self.approvals.request_subject(
            kind=KIND_READ,
            subject_id=request_id,
            request_id=request_id,
            request=details,
        )
        if record.status is SubjectApprovalStatus.GRANTED:
            self._apply_read(record)
        return read_request_outcome(read_document(record))

    def resolve_read(
        self,
        path: str,
        kind: str,
        purpose: str,
        *,
        granted: bool,
        expected_version: int | None = None,
    ) -> ModeOutcome:
        """先幂等准备请求，再落定持久审批并应用类型化决定。"""

        pending = self.request_read(path, kind, purpose)
        document = pending.document
        status = document.get("status")
        if status == "covered":
            return pending
        if status in ("approved", "denied"):
            if (status == "approved") is not granted:
                return ModeOutcome(
                    False, "approval_already_resolved", document,
                )
            return read_status_outcome(document)
        version = (
            document.get("version")
            if expected_version is None
            else expected_version
        )
        record = load_subject(
            self.approvals, document.get("request_id"), KIND_READ,
            "read_expansion",
        )
        return resolve_subject_outcome(
            self.approvals,
            record,
            approved=granted,
            expected_version=version,
            apply=self.apply_record,
        )

    def resolve_read_record(
        self,
        record: SubjectApprovalRecord,
        *,
        approved: bool,
        expected_version: int | None,
    ) -> ModeOutcome:
        """落定并应用一条已载入的读取扩围审批。"""

        return resolve_subject_outcome(
            self.approvals,
            record,
            approved=approved,
            expected_version=expected_version,
            apply=self.apply_record,
        )

    def _read_request(
        self, path: str, kind: str, purpose: str,
    ) -> tuple[str, object | None]:
        if self.read_only is not None:
            return "read_only", self.read_only.request_expansion(
                path, kind, purpose,
            )
        if self.user_trust is not None:
            return "user_trust", self.user_trust.request_read_expansion(
                path, kind, purpose,
            )
        raise AgentError("read_expansion_unavailable")

    # ----------------------------------------------------------- mcp expansion

    def request_mcp(
        self,
        *,
        server_id: str,
        destinations: Sequence[str] = (),
        operations: Sequence[str] = (),
        data_kinds: Sequence[str] = (),
    ) -> ModeOutcome:
        """幂等持久化一条待处理 MCP 授权扩围。"""

        if self.user_trust is None:
            raise AgentError("user_trust_mode_required")
        document = self._mcp_request(
            server_id, destinations, operations, data_kinds,
        )
        request_id = request_id_for(KIND_MCP, {"request": document})
        record = self.approvals.request_subject(
            kind=KIND_MCP,
            subject_id=request_id,
            request_id=request_id,
            request={"request": document},
        )
        if record.status is SubjectApprovalStatus.GRANTED:
            self._apply_mcp(record)
        return mcp_status_outcome(mcp_document(record))

    def resolve_mcp(
        self,
        *,
        server_id: str,
        destinations: Sequence[str] = (),
        operations: Sequence[str] = (),
        data_kinds: Sequence[str] = (),
        granted: bool,
        expected_version: int | None = None,
    ) -> ModeOutcome:
        """先幂等准备 MCP 请求，再落定持久审批并应用类型化决定。"""

        pending = self.request_mcp(
            server_id=server_id,
            destinations=destinations,
            operations=operations,
            data_kinds=data_kinds,
        )
        document = pending.document
        status = document.get("status")
        if status in ("approved", "denied"):
            if (status == "approved") is not granted:
                return ModeOutcome(
                    False, "approval_already_resolved", document,
                )
            return mcp_status_outcome(document)
        version = (
            document.get("version")
            if expected_version is None
            else expected_version
        )
        record = load_subject(
            self.approvals, document.get("request_id"), KIND_MCP,
            "mcp_expansion",
        )
        return resolve_subject_outcome(
            self.approvals,
            record,
            approved=granted,
            expected_version=version,
            apply=self.apply_record,
        )

    def resolve_mcp_record(
        self,
        record: SubjectApprovalRecord,
        *,
        approved: bool,
        expected_version: int | None,
    ) -> ModeOutcome:
        """落定并应用一条已载入的 MCP 扩围审批。"""

        return resolve_subject_outcome(
            self.approvals,
            record,
            approved=approved,
            expected_version=expected_version,
            apply=self.apply_record,
        )

    @staticmethod
    def _mcp_request(
        server_id: str,
        destinations: Sequence[str],
        operations: Sequence[str],
        data_kinds: Sequence[str],
    ) -> dict[str, Any]:
        from ...workspace.user_trust_session import McpExpansionRequest

        return McpExpansionRequest(
            server_id,
            tuple(destinations),
            tuple(operations),
            tuple(data_kinds),
        ).as_dict()

    # ------------------------------------------------------------------ apply

    def apply_record(
        self, record: SubjectApprovalRecord,
    ) -> Mapping[str, Any]:
        """把一条已落定的读取/MCP 审批应用到当前档位。"""

        if record.kind is KIND_READ:
            if record.status is SubjectApprovalStatus.GRANTED:
                self._apply_read(record)
            return read_document(record)
        if record.kind is KIND_MCP:
            if record.status is SubjectApprovalStatus.GRANTED:
                self._apply_mcp(record)
            return mcp_document(record)
        raise AgentError("approval_subject_invalid")

    def _apply_read(self, record: SubjectApprovalRecord) -> None:
        details = dict(record.request)
        label = details.get("mode")
        document = details.get("request")
        if not isinstance(document, Mapping):
            raise AgentError("read_expansion_request_invalid")
        decision = inner_decision(record, document)
        if label == "read_only":
            mode = self.read_only
            if mode is None:
                raise AgentError("read_expansion_unavailable")
            from .read_only import apply_read_expansion

            updated = apply_read_expansion(mode, document, decision)
            if updated is not mode:
                self.read_only = updated
                if self.refresh_read_only is not None:
                    self.refresh_read_only(updated)
            return
        if label == "user_trust":
            mode = self.user_trust
            if mode is None:
                raise AgentError("read_expansion_unavailable")
            from .user_trust import apply_read_expansion

            updated = apply_read_expansion(mode, document, decision)
            if updated is not mode:
                self.user_trust = updated
                if self.refresh_user_trust is not None:
                    self.refresh_user_trust(updated)
            return
        raise AgentError("read_expansion_unavailable")

    def _apply_mcp(self, record: SubjectApprovalRecord) -> None:
        mode = self.user_trust
        if mode is None:
            raise AgentError("user_trust_mode_unavailable")
        details = dict(record.request)
        document = details.get("request")
        if not isinstance(document, Mapping):
            raise AgentError("mcp_expansion_request_invalid")
        from .user_trust import apply_mcp_expansion

        updated = apply_mcp_expansion(
            mode, document, inner_decision(record, document),
        )
        if updated is not mode:
            self.user_trust = updated
            if self.refresh_user_trust is not None:
                self.refresh_user_trust(updated)
