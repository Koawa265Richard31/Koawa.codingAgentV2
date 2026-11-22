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
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol
from uuid import UUID

from ..control.event_store import StreamId
from ..control.models import (
    AggregateNotFound,
    InvalidTransition,
    TURN_PAUSED,
    TurnStatus,
)
from .control import AgentControlPlane
from .graph import AgentError, AgentState
from .messages import MessageKind, MessageRecord, MessageStatus
from .scheduler import (
    CHILD_OUTCOME_UNKNOWN_REASON,
    SlotLedger,
    child_command_id,
    child_turn_id,
    ensure_agent_run,
    finish_child_turn,
    message_error_code,
    settle_agent_terminal,
)
from .turn_slots import TurnSlotPool

if TYPE_CHECKING:  # pragma: no cover - typing only
    from ..control.runtime import ThreadRuntime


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


class ChildTurnRecovery:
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

    # ------------------------------------------------------------------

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

        # --- Case a: result recorded, ACK not yet committed -----------------
        snapshot = self._control.mailbox.snapshot(agent_id)
        result_recorded = [
            message
            for message in snapshot.messages
            if message.status is MessageStatus.RESULT_RECORDED
        ]
        if result_recorded:
            try:
                record = ensure_agent_run(
                    self._control,
                    agent_id,
                    record,
                    lease_seconds=self._lease_seconds,
                )
            except AgentError as error:
                if error.code != "message_outcome_unresolved":
                    raise
                actions.append("result_recorded_blocked")
                result_recorded = []
            if result_recorded:
                run_id = record.run_id
                if run_id is None:
                    raise AgentError("agent_attempt_state_invalid")
                for message in result_recorded:
                    self._control.ack_message(
                        agent_id, message.message_id, run_id=run_id
                    )
                    acked.append(message.message_id)
                    turn_ids.append(child_turn_id(message.message_id))
                actions.append(RECOVERY_ACTION_ACK_RECORDED)
                snapshot = self._control.mailbox.snapshot(agent_id)
                if not snapshot.unfinished():
                    terminal_state = settle_agent_terminal(
                        self._control,
                        agent_id,
                        record,
                        snapshot,
                        cancelled=False,
                    )
                    actions.append(
                        RECOVERY_ACTION_TERMINAL + "_" + terminal_state
                    )
                for message in result_recorded:
                    finish_child_turn(
                        self._runtime,
                        child_turn_id(message.message_id),
                        failed=message.result_is_error,
                        error_code=message.result_error_code,
                        summary=message.result_summary,
                    )
                record = self._control.graph.load(agent_id)
                if record is None:
                    raise AgentError("agent_missing")

        # --- Case a2: ACK/terminal committed, child Turn not terminalized ---
        # The delivery order is record -> ACK -> terminal -> complete/fail
        # Turn, so a crash after the agent terminal but before the Turn
        # terminal leaves a RUNNING Turn with an ACKED result.  No execution is
        # needed: the recorded result is authoritative.
        snapshot = self._control.mailbox.snapshot(agent_id)
        for message in snapshot.messages:
            if (
                message.status is not MessageStatus.ACKED
                or message.result_ref is None
            ):
                continue
            turn_id = child_turn_id(message.message_id)
            if turn_id not in turn_ids:
                turn_ids.append(turn_id)
            try:
                turn = self._runtime.get_turn(turn_id)
            except AggregateNotFound:
                continue
            if turn.is_terminal or turn.status not in (
                TurnStatus.RUNNING,
                TurnStatus.QUEUED,
            ):
                continue
            finish_child_turn(
                self._runtime,
                child_turn_id(message.message_id),
                failed=message.result_is_error,
                error_code=message.result_error_code,
                summary=message.result_summary,
            )
            actions.append(RECOVERY_ACTION_TURN_TERMINALIZED)

        # --- Case b: action sent, result not persisted ----------------------
        snapshot = self._control.mailbox.snapshot(agent_id)
        for message in snapshot.messages:
            if message.status is MessageStatus.RESULT_RECORDED:
                continue
            turn_id = child_turn_id(message.message_id)
            if message.status is MessageStatus.UNRESOLVED:
                unresolved_ids.append(message.message_id)
                turn_ids.append(turn_id)
                evidence = self._verify(agent_id, message, turn_id)
                if _evidence_status(evidence) in ("completed", "failed"):
                    # The mailbox has no unauthenticated UNRESOLVED ->
                    # RESULT_RECORDED transition (operator requeue authority is
                    # required), so leave the evidence for the operator path.
                    actions.append(
                        RECOVERY_ACTION_VERIFIED_REQUIRES_OPERATOR
                    )
                else:
                    actions.append(RECOVERY_ACTION_OUTCOME_UNKNOWN)
                continue
            if message.status is not MessageStatus.DELIVERED:
                continue
            try:
                bound_turn = self._runtime.get_turn(turn_id)
            except AggregateNotFound:
                bound_turn = None
            if bound_turn is not None and bound_turn.status in (
                TurnStatus.QUEUED,
                TurnStatus.PAUSED,
                TurnStatus.WAITING_FOR_APPROVAL,
                TurnStatus.WAITING_FOR_INPUT,
            ):
                # A persisted wait (or an already re-queued Turn) is not an
                # uncertain action; case c owns resume, execution owns QUEUED.
                continue
            if bound_turn is not None and bound_turn.is_terminal:
                continue
            evidence = self._verify(agent_id, message, turn_id)
            status = _evidence_status(evidence)
            if status in ("completed", "failed"):
                if (
                    record.state is AgentState.RUNNING
                    and record.run_id is not None
                    and message.delivered_run_id == record.run_id
                ):
                    error_code = (
                        message_error_code(
                            getattr(evidence, "error_code", None)
                        )
                        if status == "failed"
                        else None
                    )
                    self._control.record_message_result(
                        agent_id,
                        message.message_id,
                        run_id=record.run_id,
                        expected_delivery_attempt=message.delivery_attempt,
                        outcome=(
                            None
                            if status == "failed"
                            else getattr(evidence, "result", None)
                        ),
                        error_code=error_code,
                    )
                    self._control.ack_message(
                        agent_id,
                        message.message_id,
                        run_id=record.run_id,
                    )
                    recorded.append(message.message_id)
                    acked.append(message.message_id)
                    turn_ids.append(turn_id)
                    actions.append(RECOVERY_ACTION_VERIFIED_RECORDED)
                    snapshot = self._control.mailbox.snapshot(agent_id)
                    if not snapshot.unfinished():
                        terminal_state = settle_agent_terminal(
                            self._control,
                            agent_id,
                            record,
                            snapshot,
                            cancelled=False,
                        )
                        actions.append(
                            RECOVERY_ACTION_TERMINAL + "_" + terminal_state
                        )
                    finish_child_turn(
                        self._runtime,
                        child_turn_id(message.message_id),
                        failed=status == "failed",
                        error_code=error_code,
                        summary=getattr(evidence, "result", None),
                    )
                    record = self._control.graph.load(agent_id)
                    if record is None:
                        raise AgentError("agent_missing")
                    continue
                # Verified outside the current run: no unauthenticated way to
                # attach the result to an abandoned delivery.
                actions.append(
                    RECOVERY_ACTION_VERIFIED_REQUIRES_OPERATOR
                )
            else:
                actions.append(RECOVERY_ACTION_OUTCOME_UNKNOWN)
            self._mark_unknown(agent_id, record, message)
            unresolved_ids.append(message.message_id)
            turn_ids.append(turn_id)

        # A still-unresolved mailbox keeps the agent in WAITING, never RUNNING.
        if unresolved_ids:
            self._enter_waiting(agent_id, record)

        # --- Case c: only a waiting Turn remains ----------------------------
        snapshot = self._control.mailbox.snapshot(agent_id)
        record = self._control.graph.load(agent_id)
        if record is None:
            raise AgentError("agent_missing")
        child_result_ready = _child_result_ready(snapshot.messages)
        for message in snapshot.messages:
            if message.status not in (
                MessageStatus.DELIVERED,
                MessageStatus.QUEUED,
            ):
                continue
            turn_id = child_turn_id(message.message_id)
            if turn_id not in turn_ids:
                turn_ids.append(turn_id)
            try:
                turn = self._runtime.get_turn(turn_id)
            except AggregateNotFound:
                continue
            if turn.is_terminal:
                continue
            if turn.status is TurnStatus.WAITING_FOR_APPROVAL:
                # ApprovalService is the only settlement path.
                deferred.append(turn.turn_id)
                actions.append(RECOVERY_ACTION_APPROVAL_PENDING)
                continue
            if turn.status is TurnStatus.WAITING_FOR_INPUT:
                deferred.append(turn.turn_id)
                actions.append(RECOVERY_ACTION_INPUT_PENDING)
                continue
            if turn.status is TurnStatus.QUEUED:
                actions.append(RECOVERY_ACTION_READY_TO_RUN)
                continue
            if turn.status is not TurnStatus.PAUSED:
                # RUNNING: an execution may still be in flight here.
                continue
            if turn.pending_interrupt is not None:
                deferred.append(turn.turn_id)
                actions.append(RECOVERY_ACTION_DEFERRED)
                continue
            if self._pause_reason(turn.turn_id) != "waiting_for_child":
                # An operator pause must not be cleared by child recovery.
                deferred.append(turn.turn_id)
                actions.append(RECOVERY_ACTION_DEFERRED)
                continue
            if record.state is not AgentState.RUNNING:
                deferred.append(turn.turn_id)
                actions.append(RECOVERY_ACTION_DEFERRED)
                continue
            if not child_result_ready:
                deferred.append(turn.turn_id)
                actions.append(RECOVERY_ACTION_DEFERRED)
                continue
            if not self._slot_ledger.acquire(turn.turn_id):
                deferred.append(turn.turn_id)
                actions.append(RECOVERY_ACTION_DEFERRED)
                continue
            try:
                state = self._runtime.request_resume(
                    turn.turn_id,
                    turn.version,
                    command_id=child_command_id(
                        "child-recovery-resume", turn.turn_id, turn.version
                    ),
                )
            except (InvalidTransition, AgentError):
                # An uncertain run outcome or a concurrent transition must be
                # resolved elsewhere; the Turn stays waiting and untouched.
                deferred.append(turn.turn_id)
                actions.append(RECOVERY_ACTION_DEFERRED)
                continue
            finally:
                # Recovery only re-queues; ``_run_delivered_path`` acquires
                # the slot again before it starts the resumed Turn.
                self._slot_ledger.release(turn.turn_id)
            if state.status is TurnStatus.QUEUED:
                resumed.append(turn.turn_id)
                actions.append(RECOVERY_ACTION_RESUMED)
            else:
                deferred.append(turn.turn_id)
                actions.append(RECOVERY_ACTION_DEFERRED)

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

    # ------------------------------------------------------------------

    def _mark_unknown(self, agent_id: UUID, record, message: MessageRecord) -> None:
        if (
            record.state is AgentState.RUNNING
            and record.run_id is not None
            and message.delivered_run_id is not None
            and not message.legacy_delivery
        ):
            try:
                self._control.mark_message_unresolved(
                    agent_id,
                    message.message_id,
                    abandoned_run_id=message.delivered_run_id,
                    takeover_run_id=record.run_id,
                    expected_delivery_attempt=message.delivery_attempt,
                    reason=CHILD_OUTCOME_UNKNOWN_REASON,
                )
            except AgentError:
                # A concurrent resolver already moved the message; keep the
                # durable projection as the truth.
                pass

    def _enter_waiting(self, agent_id: UUID, record) -> None:
        if record.state is not AgentState.RUNNING or record.run_id is None:
            return
        try:
            self._control.enter_waiting_for_resolution(
                agent_id,
                run_id=record.run_id,
                attempt=record.attempt,
            )
        except AgentError:
            pass

    def _verify(
        self, agent_id: UUID, message: MessageRecord, turn_id: UUID
    ):
        if self._verifier is None:
            return None
        return self._verifier.verify(
            agent_id=agent_id,
            message_id=message.message_id,
            delivery_attempt=message.delivery_attempt,
            turn_id=turn_id,
        )

    def _pause_reason(self, turn_id: UUID) -> str | None:
        """Read the last persisted pause reason without re-implementing replay."""

        reason: str | None = None
        cursor = -1
        while True:
            page = self._control.event_store.read_stream(
                StreamId("turn", turn_id),
                after_version=cursor,
                limit=500,
            )
            for event in page:
                if event.event_type == TURN_PAUSED:
                    value = event.payload.get("reason")
                    reason = value if isinstance(value, str) else None
            if len(page) < 500:
                return reason
            cursor = page[-1].stream_version


# ---------------------------------------------------------------------------
# module helpers
# ---------------------------------------------------------------------------


def _evidence_status(evidence) -> str | None:
    if evidence is None:
        return None
    status = getattr(evidence, "status", None)
    if status in ("completed", "failed", "unknown", None):
        return status
    return "unknown"


def _child_result_ready(messages) -> bool:
    """True when at least one child RESULT is queued/settled for this agent."""

    return any(
        message.kind is MessageKind.RESULT
        and message.status
        in (
            MessageStatus.QUEUED,
            MessageStatus.RESULT_RECORDED,
            MessageStatus.ACKED,
        )
        for message in messages
    )


def _dedupe(values):
    seen = set()
    ordered = []
    for value in values:
        if value in seen:
            continue
        seen.add(value)
        ordered.append(value)
    return ordered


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
