"""P0 应用层：turn 生命周期命令（run / chat / resume / cancel）。

档位上下文只经 ``runtime.modes.facade`` 的中性接口读取；本模块不解释档位
对象、交付状态或审批状态。
"""

from __future__ import annotations

from uuid import UUID

from ..agents.scheduler import child_turn_id
from ..control.event_store import StreamId
from ..control.models import TERMINAL_TURN_STATUSES, TurnStatus
from ..errors import AgentError
from ..execution.worker import TurnWorkerResult
from ..ledger.recovery import ToolRecoveryManager
from ..recovery import CheckpointStore, RecoveryCoordinator
from ..recovery.delivery import DeliveryRecoveryError
from .app_base import (
    CommandOutcome,
    EventSink,
    _ActivationPendingError,
    _activation_pending_outcome,
    _failure,
    _turn_document_from_state,
)
from .assembly import RuntimeAssemblyError
from .config import RuntimeConfigError
from .modes.model_context import test_profiles_instruction
from .session import SessionHistory, SessionHistoryError
from .truth import RuntimeTruthVerifier


class TurnCommands:
    """run / chat / resume / cancel 与执行结果投影。"""

    def _on_execution_plane_assembled(self, execution) -> None:
        """Register the command-independent parent continuation executor.

        A paused parent recovered in a fresh process has no command closure to
        resume through; wiring the executor here makes every assembled runtime
        able to finish it after a slot release.
        """

        delegation = getattr(execution, "delegation", None)
        register = getattr(delegation, "register_parent_executor", None)
        if callable(register):
            register(self._continue_parent_turn)

    def _continue_parent_turn(self, turn_id) -> None:
        """Execute a resumed parent Turn with the same worker settings as a
        new command (no per-command event sink or conversation state)."""

        resolved = UUID(str(turn_id))
        current = self.assembled.runtime.get_turn(resolved)
        if current.status is not TurnStatus.QUEUED:
            return
        execution = self._ensure_execution_plane()
        result = execution.resume_parent_turn(
            current.turn_id, chat=self._is_chat_turn(current),
        )
        if result is None or result.deferred:
            return
        try:
            turn = self.assembled.runtime.get_turn(current.turn_id)
        except Exception:
            turn = result.turn
        self._record_turn_conclusion(turn)
        self._publish_result_projections(turn)

    def _is_chat_turn(self, turn) -> bool:
        """Whether this Turn belongs to an interactive conversation."""

        if turn.turn_id in self._chat_turn_ids:
            return True
        try:
            thread = self.assembled.runtime.get_thread(turn.thread_id)
        except Exception:
            return False
        ref = getattr(thread, "workspace_ref", "")
        return isinstance(ref, str) and ref.startswith("chat-")

    def run(
        self,
        task: str,
        *,
        event_sink: EventSink | None = None,
    ) -> CommandOutcome:
        try:
            if not isinstance(task, str) or not task.strip():
                raise RuntimeAssemblyError("task_required")
            execution = self._ensure_execution_plane()
            thread = execution.runtime.create_thread(
                f"task-{self.config.repo.name}",
            )
            queued = execution.runtime.create_turn(
                thread.thread_id,
                task,
                expected_thread_version=thread.version,
                disclosure_mode=self.config.disclosure_mode,
                recipient=self.config.disclosure_recipient,
            )
            facade = getattr(execution, "mode_facade", None)
            if facade is not None and facade.uses_task_worker:
                # Mode-specific workspace facts are captured once before the
                # first model round, including any settled delivery approval.
                build_worker = lambda: execution.build_worker(
                    (*self._standing_context(), *facade.context()),
                    task_mode=True,
                    claim_gate=True,
                )
                result = self._run_worker(
                    execution, build_worker, queued.turn_id, queued.version,
                    event_sink,
                )
                return self._finalize_result(result)
            result = self._execute(
                queued.turn_id, queued.version, event_sink,
            )
            return self._truth_outcome(result)
        except _ActivationPendingError as exc:
            return _activation_pending_outcome(exc)
        except (RuntimeConfigError, RuntimeAssemblyError, AgentError) as exc:
            return _failure(exc)

    def chat(
        self,
        message: str,
        *,
        thread_id: str | UUID | None = None,
        history: SessionHistory | None = None,
        event_sink: EventSink | None = None,
    ) -> CommandOutcome:
        try:
            if not isinstance(message, str) or not message.strip():
                raise RuntimeAssemblyError("task_required")
            runtime = self.assembled.runtime
            if thread_id is None:
                thread = runtime.create_thread(
                    f"chat-{self.config.repo.name}",
                )
                resolved_thread = thread.thread_id
            else:
                resolved_thread = UUID(str(thread_id))
                thread = runtime.get_thread(resolved_thread)
            queued = runtime.create_turn(
                resolved_thread,
                message,
                expected_thread_version=thread.version,
                disclosure_mode=self.config.disclosure_mode,
                recipient=self.config.disclosure_recipient,
            )
            self._chat_turn_ids.add(queued.turn_id)
            execution = self._ensure_execution_plane()
            base_context = (
                history.context_items() if history is not None else ()
            )
            facade = getattr(execution, "mode_facade", None)
            initial_context = (
                *self._standing_context(),
                *base_context,
                *(() if facade is None else facade.context()),
            )
            build_worker = lambda: execution.build_worker(
                initial_context,
                task_mode=False,
                claim_gate=True,
            )
            result = self._run_worker(
                execution, build_worker, queued.turn_id, queued.version,
                event_sink,
            )
            return self._truth_outcome(result)
        except _ActivationPendingError as exc:
            return _activation_pending_outcome(exc)
        except (
            RuntimeConfigError,
            RuntimeAssemblyError,
            AgentError,
            SessionHistoryError,
        ) as exc:
            return _failure(exc)
        except ValueError:
            return CommandOutcome(False, "invalid_thread_id", {})

    def resume(
        self,
        turn_id: str | UUID,
        *,
        event_sink: EventSink | None = None,
    ) -> CommandOutcome:
        try:
            resolved = UUID(str(turn_id))
            current = self.assembled.runtime.get_turn(resolved)
            if current.status in TERMINAL_TURN_STATUSES:
                # WP-D/R1 residual: a terminal turn may still carry pending
                # projections (publication failed, possibly before a
                # restart).  resume is the recovery entry: backfill any
                # pending delivery decisions, republish idempotently and
                # expose the fresh status.
                payload = _turn_document_from_state(current)
                payload["delivery_backfill"] = self._backfill_terminal_delivery(
                    current,
                )
                payload["result_projections"] = self._publish_result_projections(
                    current
                )
                return CommandOutcome(
                    True, "turn_already_terminal", payload,
                )
            # #42: recover this thread's child Turns before resuming the
            # parent.  Planes without delegation (read_only) return empty.
            execution = self._ensure_execution_plane()
            execution.recover_child_turns(current.thread_id)
            # Recovery may have resumed a PAUSED waiting-for-child parent
            # Turn; re-read it so the execute fence uses the current version.
            current = self.assembled.runtime.get_turn(resolved)
            if current.status is TurnStatus.RUNNING:
                claimed = self._claim_stale(resolved)
                result = self._execute(
                    claimed.turn.turn_id, claimed.turn.version, event_sink,
                )
                return self._truth_outcome(result)
            result = self._execute(resolved, current.version, event_sink)
            return self._truth_outcome(result)
        except _ActivationPendingError as exc:
            return _activation_pending_outcome(exc)
        except DeliveryRecoveryError as exc:
            # Plan B SPEC-3: the turn is NOT terminalized - paused/pending
            # deliveries stay recoverable through this same entry.
            return CommandOutcome(
                False,
                exc.code,
                {"turn_id": str(turn_id), "detail": exc.detail},
            )
        except (RuntimeConfigError, RuntimeAssemblyError, AgentError) as exc:
            return _failure(exc)
        except (ValueError, AttributeError):
            return CommandOutcome(False, "invalid_turn_id", {})

    def cancel(self, turn_id: str | UUID) -> CommandOutcome:
        try:
            resolved = UUID(str(turn_id))
            current = self.assembled.runtime.get_turn(resolved)
            if current.status in TERMINAL_TURN_STATUSES:
                return CommandOutcome(
                    True, "turn_already_terminal",
                    _turn_document_from_state(current),
                )
            updated = self.assembled.runtime.cancel_turn(
                current.turn_id,
                "operator-cancel",
                expected_version=current.version,
            )
            return CommandOutcome(
                True, "turn_cancelled", _turn_document_from_state(updated),
            )
        except (RuntimeAssemblyError, AgentError) as exc:
            return _failure(exc)
        except ValueError:
            return CommandOutcome(False, "invalid_turn_id", {})

    def _backfill_terminal_delivery(self, turn) -> dict:
        """Best-effort delivery backfill for a terminal turn (recovery
        entry); state is surfaced, never swallowed."""

        try:
            from ..recovery.context import pending_delivery_calls
            from ..recovery.delivery import backfill_delivery_decisions

            store = self.assembled.store
            stream = StreamId("run-execution", turn.turn_id)
            events = []
            cursor = -1
            while True:
                page = store.read_stream(
                    stream, after_version=cursor, limit=500,
                )
                if not page:
                    break
                events.extend(page)
                cursor = page[-1].stream_version
                if len(page) < 500:
                    break
            state = pending_delivery_calls(events)
            if not state["pending"] and not state["legacy_test_facts"]:
                return {"backfilled": 0, "pending": 0}
            turn_page = store.read_stream(
                StreamId("turn", turn.turn_id), after_version=-1, limit=500,
            )
            if not turn_page:
                return {"backfilled": 0, "pending": len(state["pending"])}
            head = turn_page[-1]
            result = backfill_delivery_decisions(
                store,
                turn_id=turn.turn_id,
                thread_id=turn.thread_id,
                run_id=turn.current_run_id,
                events=events,
                turn_fence=(head.stream_version, head.event_type, None),
            )
            return result
        except DeliveryRecoveryError as exc:
            return {"error": exc.code, "reason": exc.reason, **exc.detail}

    def _finalize_result(self, result: TurnWorkerResult) -> CommandOutcome:
        if result.deferred:
            return self._truth_outcome(result)
        self._record_turn_conclusion(result.turn)
        self._publish_result_projections(result.turn)
        return self._truth_outcome(result)

    def _run_worker(
        self,
        execution,
        build_worker,
        turn_id: UUID,
        version: int,
        event_sink: EventSink | None,
    ) -> TurnWorkerResult:
        """Run a worker, driving waiting-child parents until they settle.

        A parent Turn that dispatches asynchronously returns PAUSED with its
        wait set already durable and its slot released.  Driving the queued
        children re-queues the same Turn; a fresh worker then resumes it from
        its durable execution facts.  Non-delegation pauses (operator/approval)
        are returned unchanged.
        """

        current_id = turn_id
        current_version = version
        while True:
            result = build_worker().execute(
                current_id, current_version, event_sink=event_sink,
            )
            turn = result.turn
            if turn.status is not TurnStatus.PAUSED:
                return result
            advance = getattr(execution, "advance_waiting_parent", None)
            if not callable(advance):
                return result
            status = advance(turn.turn_id)
            if status is not TurnStatus.QUEUED:
                if status is not None:
                    # The driver may already have resumed and finished the
                    # parent inline; return its latest Turn instead of the
                    # stale paused snapshot.
                    try:
                        latest = execution.runtime.get_turn(turn.turn_id)
                    except Exception:
                        latest = result.turn
                    if latest is not result.turn:
                        result = TurnWorkerResult(
                            latest, result.loop_result, result.deferred,
                        )
                return result
            queued = execution.runtime.get_turn(turn.turn_id)
            if queued.status is not TurnStatus.QUEUED:
                return result
            current_id = queued.turn_id
            current_version = queued.version

    def _execute(
        self,
        turn_id: UUID,
        version: int,
        event_sink: EventSink | None,
    ) -> TurnWorkerResult:
        execution = self._ensure_execution_plane()
        standing = self._standing_context()
        # Audit F16: chat/resume turns must keep the D22 anti-hallucination
        # claim gate the first chat turn already has (chat passes
        # claim_gate=True); the resume path used the default False.
        if self._is_chat_turn(self.assembled.runtime.get_turn(turn_id)):
            build_worker = lambda: execution.build_worker(
                standing, task_mode=False, claim_gate=True,
            )
        else:
            # A task turn gets the same factory and gates as the assembled
            # ``execution.worker`` plus the standing runtime facts.
            build_worker = lambda: execution.build_worker(
                standing, task_mode=True,
            )
        result = self._run_worker(
            execution, build_worker, turn_id, version, event_sink,
        )
        if not result.deferred:
            self._record_turn_conclusion(result.turn)
            self._publish_result_projections(result.turn)
        return result

    def _standing_context(self) -> tuple:
        """Runtime-owned facts the model needs before its first tool call.

        Today that is the list of registered test profiles: without it a model
        can only guess ``run_test_profile`` ids.  It is a developer instruction
        at the front of the context (stable prefix across chat turns); a
        resumed turn replays its recorded context instead.
        """

        instruction = test_profiles_instruction(self.config)
        return () if instruction is None else (instruction,)

    def _finalize_write_delivery(
        self, payload: dict, turn_id: UUID,
    ) -> None:
        """成功 Turn 的唯一交付收口：经中性门面整份写回候选（免审批）。

        本方法只认识门面的中性结果，不 import 具体模式模块，也不分支档位。
        """

        execution = self._execution_plane
        facade = (
            None if execution is None
            else getattr(execution, "mode_facade", None)
        )
        finalize = getattr(facade, "finalize_workspace_write", None)
        if not callable(finalize):
            return
        outcome = finalize(turn_id=turn_id)
        if outcome.code == "not_applicable":
            return
        payload["workspace_write"] = (
            dict(outcome.document) if outcome.ok else {"error": outcome.code}
        )

    def _waiting_for_child_outcome(self, turn) -> dict | None:
        """Outcome payload for a parent Turn parked on delegated children."""

        execution = self._execution_plane
        delegation = (
            None if execution is None
            else getattr(execution, "delegation", None)
        )
        if delegation is None:
            return None
        pause_reason = getattr(delegation, "pause_reason", None)
        if (
            not callable(pause_reason)
            or pause_reason(turn.turn_id) != "waiting_for_child"
        ):
            return None
        child_wait = getattr(delegation, "child_wait_document", None)
        if not callable(child_wait):
            return None
        wait = child_wait(turn.turn_id)
        if wait is None:
            return None
        children = []
        for entry in wait.get("entries", ()):
            try:
                child_turn = str(child_turn_id(UUID(str(entry["child_message_id"]))))
            except (KeyError, TypeError, ValueError):
                continue
            children.append({
                "child_agent_id": entry.get("child_agent_id"),
                "child_message_id": entry.get("child_message_id"),
                "child_turn_id": child_turn,
            })
        payload = _turn_document_from_state(turn)
        payload.update({
            "reason": "waiting_for_child",
            "wait_id": wait.get("wait_id"),
            "complete": bool(wait.get("complete")),
            "children": children,
        })
        return payload

    def _truth_outcome(self, result: TurnWorkerResult) -> CommandOutcome:
        if getattr(result, "deferred", False):
            # Capacity refused admission before any execution: surface the
            # explicit deferred state with the durable Turn identity instead
            # of returning an untouched QUEUED Turn as if the command ended.
            payload = _turn_document_from_state(result.turn)
            payload["deferred"] = True
            payload["reason"] = "slot_unavailable"
            return CommandOutcome(False, "turn_slot_unavailable", payload)
        truth = RuntimeTruthVerifier(
            self.assembled.runtime, self.assembled.store
        ).read(result.turn.turn_id)
        if truth.turn.status is TurnStatus.PAUSED:
            waiting = self._waiting_for_child_outcome(truth.turn)
            if waiting is not None:
                return CommandOutcome(
                    False, "turn_waiting_for_child", waiting,
                )
        completed = (
            truth.turn.status is TurnStatus.COMPLETED
            and not truth.ledger_uncertain
            and not truth.workspace_uncertain
        )
        payload = _turn_document_from_state(truth.turn)
        payload.update({
            "run_id": None if truth.run is None else str(truth.run.run_id),
            "run_status": None if truth.run is None else truth.run.status.value,
            "evidence_digest": (
                None if truth.completion_evidence is None
                else truth.completion_evidence.evidence_digest
            ),
            "ledger_uncertain": truth.ledger_uncertain,
            "workspace_uncertain": truth.workspace_uncertain,
            # WP-D/R1: projection publication state must ride every turn
            # outcome; a turn is never reported as fully closed while a
            # projection is pending or failed (or the scan errored).
            "result_projections": self._projection_publications.get(
                result.turn.turn_id,
            ) or {
                "published": 0,
                "failed": 0,
                "pending": [],
                "scan_error": None,
                "untrusted": 0,
                "unverified": 0,
                "revoked": 0,
            },
        })
        if completed:
            # 写入时机只在该 Turn 成功完成后；重复写回由写回账本幂等处理。
            self._finalize_write_delivery(payload, truth.turn.turn_id)
        return CommandOutcome(completed, truth.outcome_code, payload)

    def _claim_stale(self, turn_id: UUID):
        checkpoints = CheckpointStore(self.assembled.store)
        matches = [
            item
            for item in RecoveryCoordinator(
                self.assembled.runtime,
                checkpoints,
                owner_id=f"{self.config.owner_id}-resume",
                lease_seconds=self.config.lease_seconds,
            ).list_recoverable_turns()
            if item.turn_id == turn_id
        ]
        if not matches:
            raise RuntimeAssemblyError("turn_not_recoverable")
        return RecoveryCoordinator(
            self.assembled.runtime,
            checkpoints,
            owner_id=f"{self.config.owner_id}-resume",
            lease_seconds=self.config.lease_seconds,
            tool_recovery=ToolRecoveryManager(self.assembled.ledger),
        ).claim_stale(matches[0], force=True)
