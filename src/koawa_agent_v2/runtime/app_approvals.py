"""P0 应用层：状态、审批与诊断命令。

审批决定仍只由 ``ApprovalService`` 持久化；subject 审批（读取/MCP 扩围与
沙箱交付）全部交给 ``runtime.modes.facade`` 落定并应用，本模块不解释
subject 类型或审批状态。
"""

from __future__ import annotations

from uuid import UUID, uuid4

from ..authorization.approval_service import (
    ApprovalError,
    ApprovalRecord,
    ApprovalStatus,
)
from ..disclosure import DisclosureMode
from ..errors import AgentError
from ..mcp.activation import McpActivationError
from ..sandbox.runtime import DockerSandboxDoctor
from .app_base import (
    CommandOutcome,
    _ActivationPendingError,
    _activation_document,
    _activation_pending_outcome,
    _check,
    _failure,
    _trace_diagnostics,
)
from .assembly import RuntimeAssemblyError
from .config import RuntimeConfigError, SandboxRunner, resolve_api_key
from .modes.facade import pending_subject_documents


class ApprovalCommands:
    """status / pending_approvals / resolve_approval / doctor。"""

    def status(self) -> CommandOutcome:
        try:
            turn_ids = _turn_id_events(self.assembled.store)
            payload = {
                "threads": len(_thread_id_events(self.assembled.store)),
                "turns": [
                    self._turn_document_with_projections(turn_id)
                    for turn_id in turn_ids
                ],
                "pending_approvals": self._pending_approval_documents(),
                "trace_diagnostics": _trace_diagnostics(
                    self.assembled.trace_sink,
                ),
            }
            return CommandOutcome(True, "ok", payload)
        except (RuntimeAssemblyError, AgentError) as exc:
            return _failure(exc)

    def pending_approvals(self) -> CommandOutcome:
        try:
            return CommandOutcome(
                True,
                "ok",
                {"pending_approvals": self._pending_approval_documents()},
            )
        except (RuntimeAssemblyError, AgentError) as exc:
            return _failure(exc)

    def _pending_approval_documents(self) -> list[dict]:
        # §8.5: the pending/approve/deny API lists D9 tool approvals,
        # mcp_process_start activation requests and durable typed-subject
        # approvals (read/MCP expansion and sandbox delivery).  Subject
        # approvals are read from ApprovalService, so they stay visible after
        # a restart without any mode object being assembled.
        documents = [
            _approval_document(item) for item in self._pending_approval_records()
        ]
        activation = self.assembled.activation
        if activation is not None:
            documents.extend(
                _activation_document(item)
                for item in activation.pending_requests()
            )
        documents.extend(pending_subject_documents(self.assembled.approvals))
        return documents

    def resolve_approval(
        self,
        request_id: str | UUID,
        approved: bool,
        *,
        expected_version: int | None = None,
        resume_after: bool = True,
    ) -> CommandOutcome:
        try:
            resolved_id = UUID(str(request_id))
            # Typed-subject approvals (delivery / read / MCP expansion) live in
            # the same durable ApprovalService records; the operator decision
            # is persisted before any mode applies it.
            subject = self.assembled.approvals.load_subject(resolved_id)
            if subject is not None:
                return self._resolve_subject_approval(
                    subject, approved, expected_version,
                )
            # mcp_process_start activation grant: writes ONLY the durable
            # grant; the operator re-issues the same semantic command (I6 §8.5).
            activation = self.assembled.activation
            activation_request = (
                None
                if activation is None
                else activation.get_activation(resolved_id)
            )
            if activation_request is not None:
                if expected_version is None:
                    return CommandOutcome(
                        False, "activation_expected_version_required", {},
                    )
                view = self.assembled.activation.resolve_activation(
                    resolved_id, approved, expected_version=expected_version,
                    approver_principal_id="operator",
                )
                document = _activation_document(view)
                if view.execution_profile == "host_trusted":
                    document["risk_note"] = (
                        "host_trusted MCP process runs with host-user permissions "
                        "and can bypass the MCP protocol to read files or reach "
                        "the network directly",
                    )
                return CommandOutcome(
                    approved, f"activation_{view.status}", document,
                )
            pending = next(
                item
                for item in self._pending_approval_records()
                if item.request_id == resolved_id
            )
            turn = self.assembled.runtime.get_turn(pending.turn_id)
            updated = self.assembled.approvals.resolve(
                pending,
                approved,
                expected_approval_version=pending.version,
                expected_turn_version=turn.version,
                interrupt_id=pending.interrupt_id,
                approver_principal_id="operator",
                command_id=uuid4(),
            )
            payload = {"approval": _approval_document(updated)}
            if resume_after:
                resumed = self.resume(pending.turn_id)
                payload["resume"] = resumed.payload
                if not resumed.ok:
                    return CommandOutcome(False, resumed.code, payload)
            return CommandOutcome(True, f"approval_{updated.status.value}", payload)
        except _ActivationPendingError as exc:
            return _activation_pending_outcome(exc)
        except StopIteration:
            return CommandOutcome(False, "approval_request_not_found", {})
        except (
            RuntimeAssemblyError, AgentError, ApprovalError,
            McpActivationError,
        ) as exc:
            return _failure(exc)
        except ValueError:
            return CommandOutcome(False, "invalid_approval_request_id", {})

    # ------------------------------------------------ typed subject approvals

    def _resolve_subject_approval(
        self,
        record,
        approved: bool,
        expected_version: int | None,
    ) -> CommandOutcome:
        """Resolve one typed-subject approval through the mode facade."""

        try:
            facade = self._mode_facade("mode_facade_unavailable")
            outcome = facade.resolve_subject(
                record,
                approved=approved,
                expected_version=expected_version,
            )
        except ApprovalError:
            raise
        except Exception as exc:
            if getattr(exc, "code", None) is None:
                raise
            return _failure(exc)
        return self._command_outcome(outcome)

    def _pending_approval_records(self) -> tuple[ApprovalRecord, ...]:
        records: dict[UUID, ApprovalRecord] = {}
        for event in _all_events(self.assembled.store):
            if event.event_type != "approval.requested.v1":
                continue
            subject_id = UUID(event.payload["subject_id"])
            record = self.assembled.approvals.load(subject_id)
            if record is not None and record.status is ApprovalStatus.PENDING:
                records[record.request_id] = record
        return tuple(
            records[key]
            for key in sorted(records, key=lambda value: str(value))
        )

    def doctor(self) -> CommandOutcome:
        checks: dict = {
            "repo": _check(self.config.repo.is_dir(), self.config.repo),
            "db": _check(
                self.assembled.store.database_path.exists(),
                self.assembled.store.database_path,
            ),
        }
        try:
            resolve_api_key(self.config.provider)
            checks["provider_key"] = _check(
                True, f"env:{self.config.provider.api_key_env}",
            )
        except RuntimeConfigError:
            checks["provider_key"] = _check(
                False, self.config.provider.api_key_env,
            )
        if self.config.sandbox.runner is SandboxRunner.DOCKER:
            try:
                doctor = DockerSandboxDoctor(
                    self.config.sandbox.docker_executable,
                ).check(self.config.sandbox.image_id or "")
                checks["docker"] = _check(
                    doctor.ready, doctor.error_code or "ready",
                )
            except Exception as exc:
                checks["docker"] = _check(
                    False, getattr(exc, "code", "docker_doctor_failed"),
                )
        else:
            checks["docker"] = _check(True, "host runner configured")
        if (
            not self.config.disclosure_mode_explicit
            and self.config.disclosure_mode is DisclosureMode.FULL
        ):
            checks["disclosure_mode"] = _check(True, "未设置,按 full")
        return CommandOutcome(
            all(item["ok"] for item in checks.values()), "doctor", checks,
        )


def _approval_document(record: ApprovalRecord) -> dict:
    return {
        "kind": "tool",
        "request_id": str(record.request_id),
        "turn_id": str(record.turn_id),
        "status": record.status.value,
        "tool_name": "",
        "action_digest": record.action_digest,
        "principal_id": record.principal_id,
        "policy_version": record.policy_version,
        "capability_scope": list(record.capability_scope),
        "expires_at": record.expires_at.isoformat(),
        "version": record.version,
    }


def _thread_id_events(store) -> list[UUID]:
    return [
        UUID(event.payload["thread_id"])
        for event in _all_events(store)
        if event.event_type == "thread.created.v1"
    ]


def _turn_id_events(store) -> list[UUID]:
    return [
        UUID(event.payload["turn_id"])
        for event in _all_events(store)
        if event.event_type == "turn.created.v1"
    ]


def _all_events(store):
    values = []
    cursor = 0
    while True:
        page = store.read_all(after_position=cursor, limit=500)
        values.extend(page)
        if len(page) < 500:
            return values
        cursor = page[-1].global_position
