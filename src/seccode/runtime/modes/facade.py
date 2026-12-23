"""工作区档位的中性运行时门面。

``app.py`` 只调用本接口；具体档位对象的选择仍留在 config 解析与 assembly
分派。每条扩围/交付决定都先由 :class:`ApprovalService` 持久化，再通过
:class:`ApprovalDecision` 类型化值应用；因此操作者的布尔值不会直接交给模式，
运行时也不保留第二套审批状态机。所有方法返回档位无关的
:class:`ModeOutcome`，调用方不再解释档位或审批状态。
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from ...authorization.approval_service import (
    ApprovalService,
    SubjectApprovalRecord,
)
from ...errors import AgentError
from ...model.protocol import InstructionMessage, InstructionRole
from ...workspace.write_back import WriteBackError
from . import workspace_write_delivery
from .facade_delivery import (
    apply_delivery,
    model_delivery_status,
    prepare_delivery as prepare_delivery_document,
    resolve_delivery_record,
)
from .facade_documents import (
    KIND_DELIVERY,
    KIND_MCP,
    KIND_READ,
    ModeOutcome,
    pending_subject_documents,
    subject_document,
)
from .facade_expansion import ExpansionModes
from .model_context import delivery_instruction

__all__ = [
    "ModeOutcome",
    "ModeRuntimeFacade",
    "build_mode_facade",
    "pending_subject_documents",
    "subject_document",
    "tool_surface_root",
]


class ModeRuntimeFacade:
    """``runtime.app`` 唯一允许接触的档位感知对象。"""

    __slots__ = (
        "approvals", "sandbox_write_mode", "workspace_write", "_expansion",
    )

    def __init__(
        self,
        *,
        approvals: ApprovalService,
        read_only_mode: object | None = None,
        user_trust_mode: object | None = None,
        sandbox_write_mode: object | None = None,
        workspace_write: object | None = None,
        refresh_read_only: Callable[[object], object] | None = None,
        refresh_user_trust: Callable[[object], object] | None = None,
    ) -> None:
        if not isinstance(approvals, ApprovalService):
            raise TypeError("approvals must be ApprovalService")
        self.approvals = approvals
        self.sandbox_write_mode = sandbox_write_mode
        self.workspace_write = workspace_write
        self._expansion = ExpansionModes(
            approvals=approvals,
            read_only=read_only_mode,
            user_trust=user_trust_mode,
            refresh_read_only=refresh_read_only,
            refresh_user_trust=refresh_user_trust,
        )

    # ------------------------------------------------------------- run context

    @property
    def uses_task_worker(self) -> bool:
        """Use a fresh context for modes with per-turn workspace facts."""
        return (
            self._expansion.read_only is not None
            or self.sandbox_write_mode is not None
            or self.workspace_write is not None
        )

    def context(self) -> tuple[InstructionMessage, ...]:
        """Project current workspace facts before the next user turn."""
        sandbox = self.sandbox_write_mode
        if sandbox is not None:
            delivery = model_delivery_status(self.approvals, sandbox)
            if delivery is None:
                return ()
            return (delivery_instruction(delivery),)
        mode = self._expansion.read_only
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

    # ------------------------------------------------------------ expansions

    def request_expansion(
        self, path: str, kind: str, purpose: str,
    ) -> ModeOutcome:
        """幂等持久化一条待处理读取扩围审批。"""

        return self._expansion.request_read(path, kind, purpose)

    def resolve_expansion(
        self,
        path: str,
        kind: str,
        purpose: str,
        *,
        granted: bool,
        expected_version: int | None = None,
    ) -> ModeOutcome:
        """准备并落定一条读取扩围审批。"""

        return self._expansion.resolve_read(
            path, kind, purpose,
            granted=granted,
            expected_version=expected_version,
        )

    def mcp_expansion(
        self,
        *,
        server_id: str,
        destinations: Sequence[str] = (),
        operations: Sequence[str] = (),
        data_kinds: Sequence[str] = (),
    ) -> ModeOutcome:
        """幂等持久化一条待处理 MCP 授权扩围。"""

        return self._expansion.request_mcp(
            server_id=server_id,
            destinations=destinations,
            operations=operations,
            data_kinds=data_kinds,
        )

    def resolve_mcp_expansion(
        self,
        *,
        server_id: str,
        destinations: Sequence[str] = (),
        operations: Sequence[str] = (),
        data_kinds: Sequence[str] = (),
        granted: bool,
        expected_version: int | None = None,
    ) -> ModeOutcome:
        """准备并落定一条 MCP 授权扩围审批。"""

        return self._expansion.resolve_mcp(
            server_id=server_id,
            destinations=destinations,
            operations=operations,
            data_kinds=data_kinds,
            granted=granted,
            expected_version=expected_version,
        )

    # -------------------------------------------------------------- delivery

    def prepare_delivery(
        self, *, integration_receipt_ref: object, test_passed: bool,
    ) -> ModeOutcome:
        """准备模式请求并持久化其待处理审批。"""

        return prepare_delivery_document(
            self.approvals,
            self.sandbox_write_mode,
            integration_receipt_ref=integration_receipt_ref,
            test_passed=test_passed,
        )

    def resolve_delivery(
        self,
        record: SubjectApprovalRecord,
        *,
        approved: bool,
        expected_version: int | None = None,
    ) -> ModeOutcome:
        """落定并应用一条交付 subject 审批。"""

        return resolve_delivery_record(
            self.approvals,
            self.sandbox_write_mode,
            record,
            approved=approved,
            expected_version=expected_version,
        )

    # --------------------------------------------- workspace write delivery

    def finalize_workspace_write(
        self,
        *,
        turn_id: object,
        agent_id: object | None = None,
        run_id: object | None = None,
    ) -> ModeOutcome:
        """把成功 Turn 的候选整份写回宿主；未选中该档时返回 not_applicable。

        写回是免审批的：三条件门只在 ``WriteBackEngine`` 内判定，本方法不写
        审批记录。失败只暴露稳定错误码。
        """

        mode = self.workspace_write
        if mode is None:
            return ModeOutcome(True, "not_applicable", {"applied": False})
        if agent_id is None or run_id is None:
            resolve_identity = getattr(mode, "root_identity", None)
            identity = (
                resolve_identity() if callable(resolve_identity) else None
            )
            if identity is None:
                return ModeOutcome(
                    False, "workspace_write_candidate_missing",
                    {"applied": False},
                )
            agent_id, run_id = identity
        try:
            document = workspace_write_delivery.finalize(
                mode,
                turn_id=turn_id,
                agent_id=agent_id,
                run_id=run_id,
            )
        except (AgentError, WriteBackError) as error:
            return ModeOutcome(False, error.code, {"applied": False})
        if not document.get("applied"):
            return ModeOutcome(True, "workspace_write_no_changes", document)
        code = (
            "workspace_write_replayed"
            if document.get("replayed")
            else "workspace_write_applied"
        )
        return ModeOutcome(True, code, document)

    # ------------------------------------------------------- subject dispatch

    def resolve_subject(
        self,
        record: SubjectApprovalRecord,
        *,
        approved: bool,
        expected_version: int | None = None,
    ) -> ModeOutcome:
        """把一条已载入的 subject 审批落定并应用到对应档位。"""

        if record.kind is KIND_DELIVERY:
            return self.resolve_delivery(
                record,
                approved=approved,
                expected_version=expected_version,
            )
        if record.kind is KIND_READ:
            return self._expansion.resolve_read_record(
                record,
                approved=approved,
                expected_version=expected_version,
            )
        if record.kind is KIND_MCP:
            return self._expansion.resolve_mcp_record(
                record,
                approved=approved,
                expected_version=expected_version,
            )
        raise AgentError("approval_subject_invalid")

    def apply_subject(
        self, record: SubjectApprovalRecord,
    ) -> dict[str, Any]:
        """把一条已落定持久审批应用到对应工作区档位（文档视图）。"""

        if record.kind is KIND_DELIVERY:
            return apply_delivery(
                self.approvals, self.sandbox_write_mode, record,
            )
        return dict(self._expansion.apply_record(record))

    # ------------------------------------------------------ compat aliases

    request_read_expansion = request_expansion
    resolve_read_expansion = resolve_expansion
    request_mcp_expansion = mcp_expansion


def tool_surface_root(assembled: object) -> Path | None:
    """父回合工具面读写的那个目录；没有写工具面的档位返回 ``None``。

    被委派的编码子回合要给这个目录拍快照。各档位的目录不同——默认档与
    user_trust 是配置里的仓库，workspace_write 是候选 worktree，
    sandbox_write 是私有副本，read_only 没有写工具面。档位相关的判断只在
    这里做，委派层只拿结果。
    """

    sandbox = getattr(assembled, "sandbox_write_mode", None)
    if sandbox is not None:
        return Path(sandbox.tool_binding().workspace_root)
    candidate = getattr(assembled, "workspace_write_candidate", None)
    if candidate is not None:
        return Path(candidate)
    if getattr(assembled, "read_only_mode", None) is not None:
        return None
    return Path(assembled.config.repo)


def host_tests_need_os_boundary(assembled: object) -> bool:
    """在副本上跑测试的宿主运行器要不要套 user_trust 那道 OS 文件边界。

    与父级运行器的包装保持一致:父级在这一档拒跑,子回合在副本上同样拒跑。
    """

    return getattr(assembled, "user_trust_mode", None) is not None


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
        workspace_write=getattr(assembled, "workspace_write_session", None),
        refresh_read_only=refresh_read_only,
        refresh_user_trust=refresh_user_trust,
    )
