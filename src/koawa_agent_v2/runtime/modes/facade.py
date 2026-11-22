"""工作区档位的中性运行时门面。

``app.py`` 只调用本接口；具体档位对象的选择仍留在 config 解析与 assembly
分派。每条扩围/交付决定都先由 :class:`ApprovalService` 持久化，再通过
:class:`ApprovalDecision` 类型化值应用；因此操作者的布尔值不会直接交给模式，
运行时也不保留第二套审批状态机。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any
from uuid import UUID

from ...approval_decision import ApprovalSubjectKind
from ...authorization.approval_service import (
    ApprovalError,
    ApprovalService,
    SubjectApprovalRecord,
    SubjectApprovalStatus,
)
from ...errors import AgentError
from ...model.protocol import InstructionMessage, InstructionRole
from .facade_delivery import (
    apply_delivery,
    model_delivery_status,
    prepare_delivery as prepare_delivery_document,
)
from .facade_documents import (
    KIND_DELIVERY,
    KIND_MCP,
    KIND_READ,
    inner_decision,
    mcp_document,
    pending_subject_documents,
    read_document,
    request_id_for,
    subject_document,
)
from .model_context import delivery_instruction

__all__ = [
    "ModeRuntimeFacade",
    "build_mode_facade",
    "pending_subject_documents",
    "subject_document",
]

class ModeRuntimeFacade:
    """``runtime.app`` 唯一允许接触的档位感知对象。"""

    __slots__ = (
        "approvals",
        "read_only_mode",
        "user_trust_mode",
        "sandbox_write_mode",
        "_refresh_read_only",
        "_refresh_user_trust",
    )

    def __init__(
        self,
        *,
        approvals: ApprovalService,
        read_only_mode: object | None = None,
        user_trust_mode: object | None = None,
        sandbox_write_mode: object | None = None,
        refresh_read_only: Callable[[object], object] | None = None,
        refresh_user_trust: Callable[[object], object] | None = None,
    ) -> None:
        if not isinstance(approvals, ApprovalService):
            raise TypeError("approvals must be ApprovalService")
        self.approvals = approvals
        self.read_only_mode = read_only_mode
        self.user_trust_mode = user_trust_mode
        self.sandbox_write_mode = sandbox_write_mode
        self._refresh_read_only = refresh_read_only
        self._refresh_user_trust = refresh_user_trust

    # ------------------------------------------------------------- run context

    @property
    def uses_task_worker(self) -> bool:
        """Use a fresh context for modes with per-turn workspace facts."""
        return self.read_only_mode is not None or self.sandbox_write_mode is not None

    def context(self) -> tuple[InstructionMessage, ...]:
        """Project current workspace facts before the next user turn."""
        sandbox = self.sandbox_write_mode
        if sandbox is not None:
            delivery = model_delivery_status(self.approvals, sandbox)
            if delivery is None:
                return ()
            return (delivery_instruction(delivery),)
        mode = self.read_only_mode
        if mode is None:
            return ()
        try:
            catalog = mode.render_catalog()
            summary = mode.collect_git_status()
            status = summary.render()
        except Exception:
            return ()
        text = (
            "read_only workspace context (collected once at question start)\n\n"
            f"{catalog}\n{status}"
        )
        if not text.strip():
            return ()
        return (InstructionMessage(InstructionRole.DEVELOPER, text),)

    # ---------------------------------------------------------- read expansion

    def request_read_expansion(
        self, path: str, kind: str, purpose: str,
    ) -> dict[str, Any]:
        """幂等持久化一条待处理读取扩围审批。"""

        label, request = self._read_request(path, kind, purpose)
        if request is None:
            return {
                "kind": "read_expansion",
                "mode": label,
                "status": "covered",
            }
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
        return read_document(record)

    def resolve_read_expansion(
        self, request_id: object, expected_version: int, granted: bool,
    ) -> dict[str, Any]:
        """落定持久审批并应用类型化决定。"""

        record = self._load_subject(request_id, KIND_READ, "read_expansion")
        record = self._resolve_or_reuse(record, granted, expected_version)
        if record.status is SubjectApprovalStatus.GRANTED:
            self._apply_read(record)
        return read_document(record)

    #: 与工作单接口名兼容的中性门面别名。
    request_expansion = request_read_expansion
    resolve_expansion = resolve_read_expansion

    def _read_request(
        self, path: str, kind: str, purpose: str,
    ) -> tuple[str, object | None]:
        if self.read_only_mode is not None:
            return "read_only", self.read_only_mode.request_expansion(
                path, kind, purpose,
            )
        if self.user_trust_mode is not None:
            return "user_trust", self.user_trust_mode.request_read_expansion(
                path, kind, purpose,
            )
        raise AgentError("read_expansion_unavailable")

    def _apply_read(self, record: SubjectApprovalRecord) -> None:
        details = dict(record.request)
        label = details.get("mode")
        document = details.get("request")
        if not isinstance(document, Mapping):
            raise AgentError("read_expansion_request_invalid")
        decision = inner_decision(record, document)
        if label == "read_only":
            mode = self.read_only_mode
            if mode is None:
                raise AgentError("read_expansion_unavailable")
            from .read_only import apply_read_expansion

            updated = apply_read_expansion(mode, document, decision)
            if updated is not mode:
                self.read_only_mode = updated
                if self._refresh_read_only is not None:
                    self._refresh_read_only(updated)
            return
        if label == "user_trust":
            mode = self.user_trust_mode
            if mode is None:
                raise AgentError("read_expansion_unavailable")
            from .user_trust import apply_read_expansion

            updated = apply_read_expansion(mode, document, decision)
            if updated is not mode:
                self.user_trust_mode = updated
                if self._refresh_user_trust is not None:
                    self._refresh_user_trust(updated)
            return
        raise AgentError("read_expansion_unavailable")

    # ----------------------------------------------------------- mcp expansion

    def request_mcp_expansion(
        self,
        *,
        server_id: str,
        destinations: Sequence[str] = (),
        operations: Sequence[str] = (),
        data_kinds: Sequence[str] = (),
    ) -> dict[str, Any]:
        """幂等持久化一条待处理 MCP 授权扩围。"""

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
        return mcp_document(record)

    #: 与工作单接口名兼容的 MCP 扩围别名。
    mcp_expansion = request_mcp_expansion

    def resolve_mcp_expansion(
        self,
        *,
        server_id: str,
        destinations: Sequence[str],
        operations: Sequence[str],
        data_kinds: Sequence[str],
        expected_version: int,
        granted: bool,
    ) -> dict[str, Any]:
        """落定持久 MCP 审批并应用类型化决定。"""

        document = self._mcp_request(
            server_id, destinations, operations, data_kinds,
        )
        request_id = request_id_for(KIND_MCP, {"request": document})
        record = self._load_subject(
            request_id, KIND_MCP, "mcp_expansion",
        )
        record = self._resolve_or_reuse(record, granted, expected_version)
        if record.status is SubjectApprovalStatus.GRANTED:
            self._apply_mcp(record)
        return mcp_document(record)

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

    def _apply_mcp(self, record: SubjectApprovalRecord) -> None:
        mode = self.user_trust_mode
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
            self.user_trust_mode = updated
            if self._refresh_user_trust is not None:
                self._refresh_user_trust(updated)

    # -------------------------------------------------------------- delivery

    def prepare_delivery(
        self, *, integration_receipt_ref: object, test_passed: bool,
    ) -> dict[str, Any]:
        """准备模式请求并持久化其待处理审批。"""

        return prepare_delivery_document(
            self.approvals,
            self.sandbox_write_mode,
            integration_receipt_ref=integration_receipt_ref,
            test_passed=test_passed,
        )

    def resolve_delivery(
        self, record: SubjectApprovalRecord,
    ) -> dict[str, Any]:
        """与工作单接口名兼容的交付审批应用别名。"""

        return apply_delivery(
            self.approvals, self.sandbox_write_mode, record,
        )

    def apply_subject(
        self, record: SubjectApprovalRecord,
    ) -> dict[str, Any]:
        """把一条已落定持久审批应用到对应工作区档位。"""

        if record.kind is KIND_DELIVERY:
            return apply_delivery(
                self.approvals, self.sandbox_write_mode, record,
            )
        if record.kind is KIND_READ:
            if record.status is SubjectApprovalStatus.GRANTED:
                self._apply_read(record)
            return read_document(record)
        if record.kind is KIND_MCP:
            if record.status is SubjectApprovalStatus.GRANTED:
                self._apply_mcp(record)
            return mcp_document(record)
        raise AgentError("approval_subject_invalid")

    # -------------------------------------------------------------- approvals

    def _load_subject(
        self, request_id: object, kind: ApprovalSubjectKind, code: str,
    ) -> SubjectApprovalRecord:
        try:
            resolved = UUID(str(request_id))
        except (TypeError, ValueError):
            raise AgentError(code) from None
        record = self.approvals.load_subject(resolved)
        if record is None or record.kind is not kind:
            raise AgentError(code)
        return record

    def _resolve_or_reuse(
        self, record: SubjectApprovalRecord, granted: bool,
        expected_version: int,
    ) -> SubjectApprovalRecord:
        if record.status is SubjectApprovalStatus.PENDING:
            return self.approvals.resolve_subject(
                record.request_id,
                granted,
                expected_version=expected_version,
                approver_principal_id="operator",
            )
        if record.version != expected_version:
            raise ApprovalError("approval_version_stale")
        if record.status is SubjectApprovalStatus.GRANTED and granted:
            return record
        if record.status is SubjectApprovalStatus.DENIED and not granted:
            return record
        raise ApprovalError("approval_already_resolved")


def build_mode_facade(
    assembled: object,
    *,
    refresh_read_only: Callable[[object], object] | None = None,
    refresh_user_trust: Callable[[object], object] | None = None,
) -> ModeRuntimeFacade:
    """从已完成的执行面构建门面（assembly 分派点）。"""

    return ModeRuntimeFacade(
        approvals=assembled.approvals,
        read_only_mode=getattr(assembled, "read_only_mode", None),
        user_trust_mode=getattr(assembled, "user_trust_mode", None),
        sandbox_write_mode=getattr(assembled, "sandbox_write_mode", None),
        refresh_read_only=refresh_read_only,
        refresh_user_trust=refresh_user_trust,
    )
