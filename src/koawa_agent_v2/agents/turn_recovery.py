"""#42 child Turn recovery across the three durable crash windows.

Recovery never executes a child Turn and never invents a second Turn identity.
It only projects the durable mailbox/Turn facts onto the existing D11 commands:

a) ``RESULT_RECORDED`` without ACK  -> ACK + terminal + parent RESULT, and
   terminalize the bound child Turn from the already recorded result.
b) action sent but no result persisted (``DELIVERED``/``UNRESOLVED`` without a
   result) -> ask the injected OutcomeVerifier first.  ``completed``/``failed``
   may be settled when the message is still owned by the current run; an
   ``unknown``/missing verdict keeps the message ``UNRESOLVED`` and the agent
   ``WAITING`` with an explicit "outcome unknown" instead of re-executing.
c) only a waiting Turn remains -> read ``PAUSED``/``WAITING_FOR_APPROVAL`` and
   resume the same Turn only when the wait condition is met and a slot is
   available.  Durable approvals stay with ApprovalService.

The module deliberately imports only agents control/graph/messages/scheduler
plus turn_slots and control.runtime/event_store types; it never imports
execution, ledger, recovery or workspace packages.  The scheduler itself must
not import this module (recovery -> scheduler is the only direction).

案例实现见 :mod:`.turn_recovery_cases`，证据核验见
:mod:`.turn_recovery_evidence`，值模型见 :mod:`.turn_recovery_models`。
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import UUID

from .control import AgentControlPlane
from .graph import AgentError
from .scheduler import SlotLedger
from .turn_recovery_cases import RecoveryCasesMixin
from .turn_recovery_evidence import _dedupe
from .turn_recovery_models import (
    OutcomeEvidence,
    OutcomeVerifier,
    RecoveryReport,
    RECOVERY_ACTION_ACK_RECORDED,
    RECOVERY_ACTION_APPROVAL_PENDING,
    RECOVERY_ACTION_DEFERRED,
    RECOVERY_ACTION_INPUT_PENDING,
    RECOVERY_ACTION_OUTCOME_UNKNOWN,
    RECOVERY_ACTION_READY_TO_RUN,
    RECOVERY_ACTION_RESUMED,
    RECOVERY_ACTION_TERMINAL,
    RECOVERY_ACTION_TURN_TERMINALIZED,
    RECOVERY_ACTION_VERIFIED_RECORDED,
    RECOVERY_ACTION_VERIFIED_REQUIRES_OPERATOR,
)
from .turn_slots import TurnSlotPool

if TYPE_CHECKING:  # pragma: no cover - typing only
    from ..control.runtime import ThreadRuntime


class ChildTurnRecovery(RecoveryCasesMixin):
    """Recover one child agent without calling any executor/provider."""

    def __init__(
        self,
        control: AgentControlPlane,
        runtime: "ThreadRuntime",
        verifier: OutcomeVerifier | None = None,
        *,
        slots: TurnSlotPool | None = None,
        lease_seconds: int = 30,
    ) -> None:
        if not callable(getattr(runtime, "get_turn", None)):
            raise TypeError("runtime must implement ThreadRuntime.get_turn")
        if not isinstance(lease_seconds, int) or lease_seconds < 1:
            raise ValueError("lease_seconds must be a positive integer")
        self._control = control
        self._runtime = runtime
        self._verifier = verifier
        # Recovery only needs the pool to honour the "resume only when a slot
        # is available" rule; execution remains the scheduler's job.  The
        # ledger keeps recovery's lease bookkeeping identical to the scheduler.
        self._lease_seconds = lease_seconds
        self._slot_ledger = SlotLedger(slots)

    def recover(self, agent_id: UUID) -> RecoveryReport:
        record = self._control.graph.load(agent_id)
        if record is None:
            raise AgentError("agent_missing")

        actions: list[str] = []
        acked: list[UUID] = []
        recorded: list[UUID] = []
        unresolved_ids: list[UUID] = []
        resumed: list[UUID] = []
        deferred: list[UUID] = []
        turn_ids: list[UUID] = []
        terminal_state: str | None = None

        record, state = self._recover_recorded(
            agent_id, record, actions, acked, turn_ids
        )
        if state is not None:
            terminal_state = state
        record, state = self._recover_unresolved(
            agent_id,
            record,
            actions=actions,
            acked=acked,
            recorded=recorded,
            unresolved_ids=unresolved_ids,
            turn_ids=turn_ids,
        )
        if state is not None:
            terminal_state = state
        self._recover_waiting(
            agent_id,
            actions=actions,
            resumed=resumed,
            deferred=deferred,
            turn_ids=turn_ids,
        )

        return RecoveryReport(
            agent_id=agent_id,
            actions=tuple(_dedupe(actions)),
            acked_message_ids=tuple(_dedupe(acked)),
            recorded_message_ids=tuple(_dedupe(recorded)),
            unresolved_message_ids=tuple(_dedupe(unresolved_ids)),
            resumed_turn_ids=tuple(_dedupe(resumed)),
            deferred_turn_ids=tuple(_dedupe(deferred)),
            turn_ids=tuple(_dedupe(turn_ids)),
            terminal_state=terminal_state,
        )


__all__ = [
    "ChildTurnRecovery",
    "OutcomeEvidence",
    "OutcomeVerifier",
    "RecoveryReport",
    "RECOVERY_ACTION_ACK_RECORDED",
    "RECOVERY_ACTION_APPROVAL_PENDING",
    "RECOVERY_ACTION_DEFERRED",
    "RECOVERY_ACTION_INPUT_PENDING",
    "RECOVERY_ACTION_OUTCOME_UNKNOWN",
    "RECOVERY_ACTION_READY_TO_RUN",
    "RECOVERY_ACTION_RESUMED",
    "RECOVERY_ACTION_TERMINAL",
    "RECOVERY_ACTION_TURN_TERMINALIZED",
    "RECOVERY_ACTION_VERIFIED_RECORDED",
    "RECOVERY_ACTION_VERIFIED_REQUIRES_OPERATOR",
]
