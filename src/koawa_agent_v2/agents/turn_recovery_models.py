"""#42 子 Turn 恢复的纯值模型：证据、核验协议与恢复报告。

``status`` 为 ``completed``/``failed``/``unknown``/``None``；对象只承载数据，
绝不携带工具客户端或隐藏状态。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

RECOVERY_ACTION_ACK_RECORDED = "ack_result_recorded"
RECOVERY_ACTION_TERMINAL = "terminal"
RECOVERY_ACTION_VERIFIED_RECORDED = "verified_result_recorded"
RECOVERY_ACTION_OUTCOME_UNKNOWN = "outcome_unknown"
RECOVERY_ACTION_VERIFIED_REQUIRES_OPERATOR = "verified_requires_operator"
RECOVERY_ACTION_TURN_TERMINALIZED = "turn_terminalized_from_acked_result"
RECOVERY_ACTION_APPROVAL_PENDING = "approval_pending"
RECOVERY_ACTION_INPUT_PENDING = "input_pending"
RECOVERY_ACTION_READY_TO_RUN = "ready_to_run"
RECOVERY_ACTION_RESUMED = "resumed_turn"
RECOVERY_ACTION_DEFERRED = "deferred_turn"


@dataclass(frozen=True, slots=True)
class OutcomeEvidence:
    """External evidence for one already-sent action.

    ``status`` is ``completed``/``failed``/``unknown``/``None``.  The object is
    intentionally data-only; it never carries tool clients or hidden state.
    """

    status: str | None = None
    result: str | None = None
    error_code: str | None = None


class OutcomeVerifier(Protocol):
    """Structural verifier adapter supplied by execution/ledger wiring."""

    def verify(
        self,
        *,
        agent_id: UUID,
        message_id: UUID,
        delivery_attempt: int,
        turn_id: UUID | None = None,
    ) -> OutcomeEvidence: ...


@dataclass(frozen=True, slots=True)
class RecoveryReport:
    """Deterministic summary of one agent recovery pass."""

    agent_id: UUID
    actions: tuple[str, ...] = ()
    acked_message_ids: tuple[UUID, ...] = ()
    recorded_message_ids: tuple[UUID, ...] = ()
    unresolved_message_ids: tuple[UUID, ...] = ()
    resumed_turn_ids: tuple[UUID, ...] = ()
    deferred_turn_ids: tuple[UUID, ...] = ()
    turn_ids: tuple[UUID, ...] = ()
    terminal_state: str | None = None

    @property
    def changed(self) -> bool:
        return bool(
            self.acked_message_ids
            or self.recorded_message_ids
            or self.unresolved_message_ids
            or self.resumed_turn_ids
            or self.terminal_state
        )
