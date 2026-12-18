"""#42 子 Turn 恢复的三类持久崩溃窗口案例与未决投影。

案例语义见 :mod:`.turn_recovery`；本模块只做等价提取，恢复从不执行子 Turn。
共享累加器原地追加，返回值是需回写的 record/terminal_state；严格保持原顺序、短路条件与异常传播。
"""

from __future__ import annotations

from uuid import UUID

from ..control.event_store import StreamId
from ..control.models import (
    AggregateNotFound,
    InvalidTransition,
    TURN_PAUSED,
    TurnStatus,
)
from .graph import AgentError, AgentState
from .messages import MessageRecord, MessageStatus
from .scheduler import (
    CHILD_OUTCOME_UNKNOWN_REASON,
    child_command_id,
    child_turn_id,
    ensure_agent_run,
    finish_child_turn,
    message_error_code,
    settle_agent_terminal,
)
from .turn_recovery_evidence import (
    _child_result_ready,
    _evidence_status,
    _verify,
)
from .turn_recovery_models import (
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


class RecoveryCasesMixin:
    """三案例恢复；宿主类提供 control/runtime/verifier/槽位账本。"""

    __slots__ = ()

    def _recover_recorded(
        self,
        agent_id: UUID,
        record,
        actions: list[str],
        acked: list[UUID],
        turn_ids: list[UUID],
    ) -> tuple[object, str | None]:
        """Case a/a2：结果已记录、已 ACK 但子 Turn 未收口。"""
        terminal_state: str | None = None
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

        # Case a2: crash before the Turn terminal leaves RUNNING/QUEUED with an
        # ACKED result; no execution is needed, the record is authoritative.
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
        return record, terminal_state

    def _recover_unresolved(
        self,
        agent_id: UUID,
        record,
        *,
        actions: list[str],
        acked: list[UUID],
        recorded: list[UUID],
        unresolved_ids: list[UUID],
        turn_ids: list[UUID],
    ) -> tuple[object, str | None]:
        """Case b：动作已发出、结果未持久化；未决 mailbox 保持 WAITING。"""
        terminal_state: str | None = None
        snapshot = self._control.mailbox.snapshot(agent_id)
        for message in snapshot.messages:
            if message.status is MessageStatus.RESULT_RECORDED:
                continue
            turn_id = child_turn_id(message.message_id)
            if message.status is MessageStatus.UNRESOLVED:
                unresolved_ids.append(message.message_id)
                turn_ids.append(turn_id)
                evidence = _verify(self._verifier, agent_id, message, turn_id)
                if _evidence_status(evidence) in ("completed", "failed"):
                    # No unauthenticated UNRESOLVED -> RESULT_RECORDED path.
                    actions.append(RECOVERY_ACTION_VERIFIED_REQUIRES_OPERATOR)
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
                # Persisted wait/re-queue is not uncertain; case c owns resume.
                continue
            if bound_turn is not None and bound_turn.is_terminal:
                continue
            evidence = _verify(self._verifier, agent_id, message, turn_id)
            status = _evidence_status(evidence)
            if status in ("completed", "failed"):
                if (
                    record.state is AgentState.RUNNING
                    and record.run_id is not None
                    and message.delivered_run_id == record.run_id
                ):
                    error_code = (
                        message_error_code(getattr(evidence, "error_code", None))
                        if status == "failed" else None
                    )
                    self._control.record_message_result(
                        agent_id,
                        message.message_id,
                        run_id=record.run_id,
                        expected_delivery_attempt=message.delivery_attempt,
                        outcome=(
                            None if status == "failed"
                            else getattr(evidence, "result", None)),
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
                # Verified outside current run: operator must attach it.
                actions.append(RECOVERY_ACTION_VERIFIED_REQUIRES_OPERATOR)
            else:
                actions.append(RECOVERY_ACTION_OUTCOME_UNKNOWN)
            self._mark_unknown(agent_id, record, message)
            unresolved_ids.append(message.message_id)
            turn_ids.append(turn_id)

        # A still-unresolved mailbox keeps the agent in WAITING, never RUNNING.
        if unresolved_ids:
            self._enter_waiting(agent_id, record)
        return record, terminal_state

    def _recover_waiting(
        self,
        agent_id: UUID,
        *,
        actions: list[str],
        resumed: list[UUID],
        deferred: list[UUID],
        turn_ids: list[UUID],
    ) -> None:
        """Case c：只剩等待中的 Turn，条件满足且有空槽才恢复。"""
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
                # Recovery only re-queues; ``_run_delivered_path`` re-acquires
                # the slot before it starts the resumed Turn.
                self._slot_ledger.release(turn.turn_id)
            if state.status is TurnStatus.QUEUED:
                resumed.append(turn.turn_id)
                actions.append(RECOVERY_ACTION_RESUMED)
            else:
                deferred.append(turn.turn_id)
                actions.append(RECOVERY_ACTION_DEFERRED)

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
