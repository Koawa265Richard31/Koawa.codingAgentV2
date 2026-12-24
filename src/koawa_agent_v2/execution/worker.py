"""把 D2 ``AgentLoop`` 接到 D1 durable Thread/Turn 生命周期。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from .loop import (
    AgentLoop,
    AgentLoopCancelled,
    AgentLoopApprovalWaiting,
    AgentLoopDelegationWaiting,
    AgentLoopError,
    AgentLoopRecoveryBlocked,
    AgentLoopResult,
    CancellationToken,
    ModelEventSink,
)
from ..control.event_store import StreamId, WrongExpectedVersion
from ..disclosure import (
    FILE_CONTENT_WITHHELD_NOTICE,
    ContentClass,
    DisclosureContent,
    DisclosureMode,
    DisclosurePurpose,
    DisclosureRecipient,
    DisclosureSource,
    decide_disclosure,
    decide_file_disclosure,
)
from ..model.protocol import (
    AssistantMessage,
    AssistantTextItem,
    InstructionMessage,
    ModelCallRef,
    ModelContextItem,
    ModelError,
    ModelStreamFailure,
    PublicReasoningSummaryItem,
    ReasoningSummaryEcho,
    StreamFailureKind,
    ToolCallEcho,
    ToolCallItem,
    ToolResultMessage,
    UserMessage,
)
from ..control.models import TurnState, TurnStatus
from ..recovery import (
    CheckpointError,
    CheckpointStore,
    DurableExecutionRecorder,
    LeaseConflict,
    LeaseKeeper,
    RunPhase,
    context_document,
    context_from_document,
    execution_seed,
    reconstruct_execution,
    resume_document,
)
from ..recovery.execution import (
    ExecutionSeedDTO,
    resolve_seed_semantics,
    validate_execution_segments,
)
from ..recovery.context import ReconstructionError
from ..control.runtime import ThreadRuntime


class ContextUnavailable(Exception):
    """续跑需要 D6 CheckpointStore，但当前 Worker 未配置或阶段不安全。"""

    def __init__(self) -> None:
        self.code = "durable_context_unavailable"
        super().__init__(self.code)


_HISTORY_WITHHELD = (
    "[session-history-withheld] 该历史回合在当前披露模式下不可复用。"
)
_ASSISTANT_WITHHELD = (
    "[assistant-output-withheld] 该历史回复在当前披露模式下不可复用。"
)
_REASONING_WITHHELD = (
    "[reasoning-summary-withheld] 该历史推理摘要在当前披露模式下不可复用。"
)
_TOOL_RESULT_WITHHELD = (
    "[tool-result-withheld] 该工具结果在当前披露模式下不可复用。"
)


def recheck_recovered_context(
    context: Sequence[ModelContextItem],
    *,
    current_mode: DisclosureMode,
    produced_mode: DisclosureMode | None,
    recipient: DisclosureRecipient | None = None,
    turn_id: UUID | None = None,
) -> tuple[ModelContextItem, ...]:
    """Recheck checkpoint-recovered context against the current disclosure mode.

    Runtime-owned instructions and this Turn's direct user input are assembled
    directly.  Every other recovered item is derived history/tool content and
    is checked with the recorded producing mode intersected with the current
    mode; when the body is not allowed the item keeps its identity (call refs,
    ids, error flag) and carries a fixed withheld marker instead of the body.
    """

    if not isinstance(current_mode, DisclosureMode):
        raise TypeError("current_mode must be DisclosureMode")
    if produced_mode is not None and not isinstance(produced_mode, DisclosureMode):
        raise TypeError("produced_mode must be DisclosureMode or None")
    if recipient is not None and not isinstance(recipient, DisclosureRecipient):
        raise TypeError("recipient must be DisclosureRecipient or None")

    decision = decide_disclosure(
        current_mode,
        content=DisclosureContent(
            ContentClass.DERIVED_CONTENT,
            DisclosureSource.HISTORY,
            authorized=True,
        ),
        purpose=DisclosurePurpose.HISTORY_REUSE,
        recipient=recipient,
        produced_mode=produced_mode,
    )
    def recheck_project_note(item: UserMessage) -> UserMessage:
        note = decide_file_disclosure(
            current_mode,
            path="AGENTS.md",
            content=item.content,
            purpose=DisclosurePurpose.CONTEXT_ASSEMBLY,
            recipient=recipient,
            source=DisclosureSource.REPOSITORY,
        )
        body = note.content if note.allowed_body else FILE_CONTENT_WITHHELD_NOTICE
        if not body.strip():
            body = FILE_CONTENT_WITHHELD_NOTICE
        return UserMessage(item.input_id, body, item.source_interrupt_id)

    if decision.allowed_body:
        return tuple(
            recheck_project_note(item)
            if isinstance(item, UserMessage)
            and item.input_id == "project:agents-md"
            else item
            for item in context
        )

    direct_ids: set[str] = set()
    if turn_id is not None:
        direct_ids.add(f"turn:{turn_id}:original")
    # Runtime-authored fixed state assembled directly (never reduced to a
    # generic history marker by a mode switch).
    runtime_fixed_ids = frozenset({
        "session:plan",
        "session:journal-reminder",
    })
    checked: list[ModelContextItem] = []
    for item in context:
        if isinstance(item, InstructionMessage):
            checked.append(item)
        elif isinstance(item, UserMessage):
            if item.input_id == "project:agents-md":
                checked.append(recheck_project_note(item))
            elif item.input_id in runtime_fixed_ids:
                checked.append(item)
            elif item.input_id in direct_ids or (
                turn_id is not None
                and item.input_id.startswith(f"turn:{turn_id}:resume:")
            ):
                checked.append(item)
            else:
                checked.append(
                    UserMessage(
                        item.input_id,
                        _HISTORY_WITHHELD,
                        item.source_interrupt_id,
                    )
                )
        elif isinstance(item, AssistantMessage):
            checked.append(
                AssistantMessage(
                    item.source_provider,
                    item.model_turn_id,
                    AssistantTextItem(
                        item.item.canonical_index,
                        item.item.item_id,
                        _ASSISTANT_WITHHELD,
                    ),
                )
            )
        elif isinstance(item, ReasoningSummaryEcho):
            checked.append(
                ReasoningSummaryEcho(
                    item.source_provider,
                    item.model_turn_id,
                    PublicReasoningSummaryItem(
                        item.item.canonical_index,
                        item.item.item_id,
                        _REASONING_WITHHELD,
                    ),
                )
            )
        elif isinstance(item, ToolCallEcho):
            call = item.item
            checked.append(
                ToolCallEcho(
                    item.source_provider,
                    ModelCallRef(item.call_ref.model_turn_id, item.call_ref.call_id),
                    ToolCallItem(
                        call.canonical_index,
                        call.item_id,
                        call.call_id,
                        call.name,
                        "{}",
                    ),
                )
            )
        elif isinstance(item, ToolResultMessage):
            checked.append(
                ToolResultMessage(
                    ModelCallRef(
                        item.call_ref.model_turn_id,
                        item.call_ref.call_id,
                    ),
                    _TOOL_RESULT_WITHHELD,
                    item.is_error,
                )
            )
        else:  # pragma: no cover - protocol type alias is exhaustive.
            raise TypeError("unsupported context item")
    return tuple(checked)


@dataclass(frozen=True, slots=True, repr=False)
class TurnWorkerResult:
    """D1 终态和可选 D2 进程内结果的组合。

    ``deferred`` 表示共享名额在启动前拒绝了本次执行(零写入、Turn 仍为
    QUEUED),调用方不得把它当作已结束的结果。
    """

    turn: TurnState
    loop_result: AgentLoopResult | None
    deferred: bool = False

    def __repr__(self) -> str:
        return (
            f"TurnWorkerResult(turn_id={self.turn.turn_id}, "
            f"status={self.turn.status.value!r}, "
            f"deferred={self.deferred!r}, "
            f"loop_result_present={self.loop_result is not None})"
        )


class TurnWorker:
    """以 D1 run_id 作为 fence，安全完成或失败一个 D2 Agent Loop。"""

    def __init__(
        self,
        runtime: ThreadRuntime,
        loop: AgentLoop,
        *,
        provider: str,
        model: str,
        instructions: Sequence[InstructionMessage] = (),
        initial_context: Sequence[ModelContextItem] = (),
        max_output_tokens: int = 4096,
        checkpoint_store: CheckpointStore | None = None,
        owner_id: str | None = None,
        lease_seconds: int = 30,
        tool_definitions: Sequence[object] = (),  # noqa: F821
        # Production assembly passes RuntimeConfig.disclosure_mode; the
        # legacy default keeps direct callers/tests on full behaviour.
        disclosure_mode: DisclosureMode = DisclosureMode.FULL,
        recipient: DisclosureRecipient | None = None,
        slot_gate=None,
    ) -> None:
        if not isinstance(runtime, ThreadRuntime):
            raise TypeError("runtime must be ThreadRuntime")
        if not isinstance(loop, AgentLoop):
            raise TypeError("loop must be AgentLoop")
        if not isinstance(disclosure_mode, DisclosureMode):
            raise TypeError("disclosure_mode must be DisclosureMode")
        if recipient is not None and not isinstance(recipient, DisclosureRecipient):
            raise TypeError("recipient must be DisclosureRecipient or None")
        if not isinstance(provider, str) or not provider.strip():
            raise ValueError("provider must be non-empty")
        if not isinstance(model, str) or not model.strip():
            raise ValueError("model must be non-empty")
        if (
            not isinstance(max_output_tokens, int)
            or isinstance(max_output_tokens, bool)
            or max_output_tokens <= 0
        ):
            raise ValueError("max_output_tokens must be positive")
        if not isinstance(lease_seconds, int) or isinstance(lease_seconds, bool) or lease_seconds < 1:
            raise ValueError("lease_seconds must be a positive integer")
        if owner_id is not None and (not isinstance(owner_id, str) or not owner_id.strip()):
            raise ValueError("owner_id must be non-empty text or None")
        copied_instructions = tuple(instructions)
        if not all(isinstance(item, InstructionMessage) for item in copied_instructions):
            raise TypeError("instructions contains an invalid item")
        copied_context = tuple(initial_context)
        if not all(isinstance(item, ModelContextItem) for item in copied_context):
            raise TypeError("initial_context contains an invalid item")
        if (
            checkpoint_store is not None
            and loop.has_tools
            and not loop.durable_tool_execution
        ):
            raise ValueError("durable tool ledger required")
        if slot_gate is not None and (
            not callable(getattr(slot_gate, "acquire_turn_slot", None))
            or not callable(getattr(slot_gate, "release_turn_slot", None))
        ):
            raise TypeError("slot_gate must implement acquire/release_turn_slot")
        self._slot_gate = slot_gate
        self._runtime = runtime
        self._loop = loop
        self._provider = provider
        self._model = model
        self._instructions = copied_instructions
        self._initial_context = copied_context
        self._max_output_tokens = max_output_tokens
        self._checkpoint_store = checkpoint_store
        self._owner_id = owner_id or f"turn-worker-{uuid4()}"
        self._lease_seconds = lease_seconds
        self._disclosure_mode = disclosure_mode
        self._recipient = recipient
        copied_tools = tuple(tool_definitions)
        self._tool_definitions = copied_tools

    def execute(
        self,
        turn_id: UUID | str,
        expected_version: int,
        *,
        cancellation: CancellationToken | None = None,
        event_sink: ModelEventSink | None = None,
    ) -> TurnWorkerResult:
        """从 QUEUED 启动新 Run，并用同一 fence 提交最终状态。"""
        resolved_turn_id = _as_uuid(turn_id, "turn_id")
        expected_version = _expected_version(expected_version)
        queued = self._runtime.get_turn(resolved_turn_id)
        if queued.version != expected_version:
            raise WrongExpectedVersion(
                StreamId("turn", resolved_turn_id),
                expected_version,
                queued.version,
            )
        token = cancellation or CancellationToken()
        if token.cancelled:
            return self._execute_leased(
                resolved_turn_id,
                expected_version,
                cancellation=token,
                event_sink=event_sink,
            )
        if self._slot_gate is None:
            return self._execute_leased(
                resolved_turn_id,
                expected_version,
                cancellation=token,
                event_sink=event_sink,
            )
        # Parent/session Turns draw from the same Runtime slot pool as child
        # Turns.  A refused admission leaves the Turn QUEUED with no writes
        # and marks the result deferred so the caller reports an explicit
        # state instead of treating the untouched Turn as finished.
        if not self._slot_gate.acquire_turn_slot(resolved_turn_id):
            return TurnWorkerResult(queued, None, deferred=True)
        try:
            return self._execute_leased(
                resolved_turn_id,
                expected_version,
                cancellation=token,
                event_sink=event_sink,
            )
        finally:
            # Waiting (persisted PAUSED) and terminal states both committed
            # before this release; a crash in between fails closed.
            self._slot_gate.release_turn_slot(resolved_turn_id)

    def _execute_leased(
        self,
        resolved_turn_id: UUID,
        expected_version: int,
        *,
        cancellation: CancellationToken,
        event_sink: ModelEventSink | None,
    ) -> TurnWorkerResult:
        resolved_execution_id = uuid4()
        token = cancellation
        queued = self._runtime.get_turn(resolved_turn_id)
        if queued.version != expected_version:
            raise WrongExpectedVersion(
                StreamId("turn", resolved_turn_id),
                expected_version,
                queued.version,
            )

        if token.cancelled:
            cancelled = self._runtime.cancel_turn(
                resolved_turn_id,
                "d2:agent_loop_cancelled",
                expected_version=expected_version,
                command_id=_command_id(resolved_execution_id, "cancel-before-start"),
            )
            return TurnWorkerResult(cancelled, None)

        resume = None
        resume_calls = ()
        execution_facts = ()
        if queued.attempt != 0 or queued.last_resume_response is not None:
            if self._checkpoint_store is None:
                raise ContextUnavailable()
            execution_facts = _read_execution(self._checkpoint_store, queued.turn_id)
            if execution_facts:
                # Plan B (spec v4 SPEC-3): a committed test fact without a
                # delivery decision is delivery_pending - backfill runs
                # BEFORE any context is rebuilt, so the original receipt can
                # never ride a recovered request.  Legacy-protocol facts,
                # corrupt decisions and unresolvable lookups surface as
                # distinct explicit states (never as quiet receipt replay).
                refreshed = _backfill_delivery(self._checkpoint_store, queued)
                if refreshed is not None:
                    execution_facts = refreshed
                # I4: forged second seeds, missing seeds and foreign-run facts
                # must fail closed as ContextUnavailable before any provider
                # call (contract §6.4).
                try:
                    validate_execution_segments(execution_facts)
                    resume = reconstruct_execution(execution_facts)
                except ReconstructionError as exc:
                    raise ContextUnavailable() from exc
                if (
                    resume.phase.value
                    in ("tool_in_progress", "blocked_uncertain_side_effect")
                    and not self._loop.durable_tool_execution
                ):
                    raise ContextUnavailable()
                context = tuple(context_from_document(item) for item in resume.context)
                resume_calls = tuple(item for item in (context_from_document(doc) for doc in resume.pending_tool_calls) if hasattr(item, "call_ref"))
            else:
                # A legacy direct Runtime start can die before constructing its
                # recorder. No D6 model/tool fact exists, so restart from the
                # configured instructions plus the durable original input.
                context = (
                    *self._instructions,
                    UserMessage(
                        input_id=f"turn:{queued.turn_id}:original",
                        content=queued.user_input,
                    ),
                )
        else:
            # Fresh turn: configured instructions, then any conversational
            # history (interactive chat), then the new user input.
            context = (
                *self._instructions,
                *self._initial_context,
                UserMessage(
                    input_id=f"turn:{queued.turn_id}:original",
                    content=queued.user_input,
                ),
            )

        resume_phase = RunPhase.READY_FOR_MODEL if resume is None else resume.phase
        if queued.last_resume_response is not None:
            if queued.last_resume_version is None:
                raise ContextUnavailable()
            response_input_id = (
                f"turn:{queued.turn_id}:resume:{queued.last_resume_version}"
            )
            if not any(
                isinstance(item, UserMessage) and item.input_id == response_input_id
                for item in context
            ):
                response_text = (
                    queued.last_resume_response
                    if isinstance(queued.last_resume_response, str)
                    else (
                        "Approval response: approved."
                        if queued.last_resume_response
                        else "Approval response: denied."
                    )
                )
                context = (
                    *context,
                    UserMessage(
                        input_id=response_input_id,
                        content=response_text,
                        source_interrupt_id=(
                            str(queued.last_resume_interrupt_id)
                            if queued.last_resume_interrupt_id is not None
                            else f"resume:{queued.last_resume_version}"
                        ),
                    ),
                )
            # A fresh operator/user response must be observed by the model before
            # any older pending tool call can be considered again.
            resume_phase = RunPhase.READY_FOR_MODEL
            resume_calls = ()

        # The durable projection stays the truth (the reducer verifies an
        # unchanged subsequent seed); the model-facing request context is
        # rechecked against the current disclosure mode and recipient.
        request_context = recheck_recovered_context(
            context,
            current_mode=self._disclosure_mode,
            produced_mode=(
                getattr(queued, "disclosure_mode", None)
                if resume is not None
                else self._disclosure_mode
            ),
            recipient=self._recipient,
            turn_id=queued.turn_id,
        )

        # I4: the request semantics pinned by the latest seed win over any
        # later RuntimeConfig change (contract §6.4).
        pinned = resolve_seed_semantics(execution_facts) if execution_facts else {}
        resolved_provider = pinned.get("provider") or self._provider
        resolved_model = pinned.get("model") or self._model
        pinned_max = pinned.get("max_output_tokens")
        resolved_max_output_tokens = (
            self._max_output_tokens if pinned_max is None else int(pinned_max)
        )

        execution_version = (
            execution_facts[-1].stream_version if execution_facts else -1
        )
        seed: ExecutionSeedDTO | None = None
        if self._checkpoint_store is not None:
            resume_block = None
            if queued.last_resume_response is not None:
                # A resume seed references the typed Turn resume event that
                # requeued the turn and appends exactly one canonical item.
                resume_block = self._build_resume_block(queued, context)
            seed = execution_seed(
                context,
                model_round=0 if resume is None else resume.model_round,
                tool_count=0 if resume is None else resume.tool_count,
                output_chars=0 if resume is None else resume.output_chars,
                input_tokens=0 if resume is None else resume.input_tokens,
                output_tokens=0 if resume is None else resume.output_tokens,
                phase=resume_phase,
                pending_calls=(
                    ()
                    if queued.last_resume_response is not None or resume is None
                    else resume.pending_tool_calls
                ),
                final_text=None if resume is None else resume.final_text,
                provider=resolved_provider,
                model=resolved_model,
                max_output_tokens=resolved_max_output_tokens,
                tool_definitions=self._tool_definitions,
                resume=resume_block,
            )

        running = self._runtime.start_turn(
            resolved_turn_id,
            expected_version,
            command_id=_command_id(resolved_execution_id, "start"),
            execution_seed=seed,
            execution_expected_version=(
                execution_version if seed is not None else None
            ),
            lease_owner_id=self._owner_id if seed is not None else None,
            lease_seconds=self._lease_seconds if seed is not None else None,
        )
        if running.current_run_id is None:
            raise RuntimeError("started turn is missing run_id")
        recorder = None
        keeper = None
        if self._checkpoint_store is not None:
            store = self._checkpoint_store.event_store
            recorder = DurableExecutionRecorder(
                store,
                self._checkpoint_store,
                thread_id=running.thread_id,
                turn_id=running.turn_id,
                run_id=running.current_run_id,
                turn_version=running.version,
                initial_context=context,
                model_round=0 if resume is None else resume.model_round,
                tool_count=0 if resume is None else resume.tool_count,
                output_chars=0 if resume is None else resume.output_chars,
                input_tokens=0 if resume is None else resume.input_tokens,
                output_tokens=0 if resume is None else resume.output_tokens,
                pending_calls=(
                    ()
                    if queued.last_resume_response is not None or resume is None
                    else resume.pending_tool_calls
                ),
                phase=resume_phase,
                provider=resolved_provider,
                model=resolved_model,
                max_output_tokens=resolved_max_output_tokens,
                tool_definitions=self._tool_definitions,
                attempt=running.attempt,
            )

            def heartbeater() -> None:
                # Typed lease renewal: read the fresh Turn version and append
                # turn.recovery-lease-heartbeated.v1 for this run.
                current = self._runtime.get_turn(running.turn_id)
                if (
                    current.version < running.version
                    or current.current_run_id != running.current_run_id
                ):
                    raise _LeaseOwnershipLost()
                self._runtime.heartbeat_recovery_run(
                    running.turn_id,
                    expected_version=current.version,
                    run_id=running.current_run_id,
                    claim_token=None,
                    lease_seconds=self._lease_seconds,
                    command_id=_command_id(
                        resolved_execution_id, "heartbeat"
                    ),
                    owner_id=self._owner_id,
                )

            keeper = LeaseKeeper(
                heartbeater,
                ttl_seconds=self._lease_seconds,
            )
            keeper.start()

        def finish_durable() -> None:
            if keeper is not None: keeper.stop()
            # Audit F12: release this run's compaction sink on every planned
            # exit path; the raise paths below clear it explicitly.
            if recorder is not None: self._loop.clear_compaction_sink()
            self._loop.clear_context_recheck()
            # The recoverable/lease projection is cleaned by the terminal typed
            # event projector; there is no raw-SQL cleanup in recovery.

        def assert_run_ownership() -> None:
            """在下一次外部副作用前确认 D1 Run 仍归本 Worker。"""
            if keeper is not None: keeper.assert_owned()
            current = self._runtime.get_turn(running.turn_id)
            # Typed lease heartbeats advance the Turn stream above the start
            # version; regressions, run changes and terminal states still fence.
            if (
                current.version < running.version
                or current.status is not TurnStatus.RUNNING
                or current.current_run_id != running.current_run_id
            ):
                raise WrongExpectedVersion(
                    StreamId("turn", running.turn_id),
                    running.version,
                    current.version,
                )

        # Audit F12: hand this run's durable recorder to the loop as the
        # in-run compaction sink (the loop only compacts when memory budgets
        # are configured AND a sink is bound).
        if recorder is not None:
            self._loop.bind_compaction_sink(recorder)
        if tuple(request_context) != tuple(context):
            produced_mode = (
                getattr(queued, "disclosure_mode", None)
                if resume is not None
                else self._disclosure_mode
            )

            def _recheck_after_sync(items):
                return recheck_recovered_context(
                    items,
                    current_mode=self._disclosure_mode,
                    produced_mode=produced_mode,
                    recipient=self._recipient,
                    turn_id=queued.turn_id,
                )

            self._loop.bind_context_recheck(_recheck_after_sync)
        try:
            if resume is not None and resume.phase.value == "ready_to_finalize" and resume.final_text:
                loop_result = AgentLoopResult(resume.final_text, context, (), resume.model_round, resume.tool_count)
            else:
                loop_result = self._loop.run(
                    run_id=running.current_run_id,
                    turn_id=running.turn_id,
                    turn_version=running.version,
                    input_items=request_context,
                    provider=resolved_provider,
                    model=resolved_model,
                    max_output_tokens=resolved_max_output_tokens,
                    cancellation=token,
                    event_sink=event_sink,
                    ownership_guard=assert_run_ownership,
                    durable_sink=recorder,
                    initial_model_rounds=0 if resume is None else resume.model_round,
                    initial_tool_calls=0 if resume is None else resume.tool_count,
                    initial_output_chars=0 if resume is None else resume.output_chars,
                    resume_tool_calls=resume_calls,
                )
        except AgentLoopDelegationWaiting:
            if keeper is not None:
                keeper.stop()
            current = self._runtime.get_turn(running.turn_id)
            paused = self._runtime.pause_turn(
                current.turn_id,
                current.version,
                "waiting_for_child",
                run_id=running.current_run_id,
                command_id=_command_id(
                    resolved_execution_id, "pause-delegation"
                ),
            )
            if paused.status is not TurnStatus.PAUSED:
                raise RuntimeError("delegation wait did not persist the Turn state")
            # The wait set was persisted by the dispatch handler before this
            # exception; PAUSED is now durable too, and only now does the
            # outer finally release the Turn slot.
            finish_durable()
            return TurnWorkerResult(paused, None)
        except AgentLoopApprovalWaiting:
            if keeper is not None:
                keeper.stop()
            waiting = self._runtime.get_turn(running.turn_id)
            if waiting.status is not TurnStatus.WAITING_FOR_APPROVAL:
                raise RuntimeError("approval wait did not persist the Turn state")
            finish_durable()
            return TurnWorkerResult(waiting, None)
        except AgentLoopRecoveryBlocked:
            if keeper is not None:
                keeper.stop()
            if recorder is not None:
                self._loop.clear_compaction_sink()
            self._loop.clear_context_recheck()
            raise
        except AgentLoopCancelled:
            cancelled = self._runtime.cancel_turn(
                running.turn_id,
                "d2:agent_loop_cancelled",
                expected_version=running.version,
                command_id=_command_id(resolved_execution_id, "cancel-running"),
            )
            finish_durable(); return TurnWorkerResult(cancelled, None)
        except ModelStreamFailure as exc:
            if exc.kind is StreamFailureKind.CANCELLED:
                cancelled = self._runtime.cancel_turn(
                    running.turn_id,
                    f"d2:{exc.code}",
                    expected_version=running.version,
                    command_id=_command_id(resolved_execution_id, "cancel-provider"),
                )
                finish_durable(); return TurnWorkerResult(cancelled, None)
            failed = self._runtime.fail_turn(
                running.turn_id,
                f"d2:{exc.code}",
                expected_version=running.version,
                run_id=running.current_run_id,
                command_id=_command_id(resolved_execution_id, "fail-stream"),
            )
            finish_durable(); return TurnWorkerResult(failed, None)
        except (AgentLoopError, ModelError) as exc:
            failed = self._runtime.fail_turn(
                running.turn_id,
                f"d2:{exc.code}",
                expected_version=running.version,
                run_id=running.current_run_id,
                command_id=_command_id(resolved_execution_id, "fail"),
            )
            finish_durable(); return TurnWorkerResult(failed, None)
        except CheckpointError as exc:
            # Audit F21: compaction fact failures raised CheckpointError,
            # which escaped fail_turn and left the Turn RUNNING forever -
            # blocking the whole thread with a bare runtime_error and no
            # user recovery. Terminalize honestly instead; the execution
            # log keeps the failure facts for operator inspection.
            failed = self._runtime.fail_turn(
                running.turn_id,
                "d2:checkpoint_error",
                expected_version=running.version,
                run_id=running.current_run_id,
                command_id=_command_id(resolved_execution_id, "fail-checkpoint"),
            )
            finish_durable(); return TurnWorkerResult(failed, None)
        except BaseException:
            if keeper is not None: keeper.stop()
            if recorder is not None: self._loop.clear_compaction_sink()
            self._loop.clear_context_recheck()
            try:
                current = self._runtime.get_turn(running.turn_id)
                # Terminal events already clean the projection through the
                # typed-event projector; there is no raw-SQL cleanup here.
            except Exception:
                pass
            raise

        try:
            evidence_ref = self._runtime.record_completion_evidence(
                running.turn_id,
                run_id=running.current_run_id,
                final_text=loop_result.final_text,
                command_id=_command_id(resolved_execution_id, "completion-evidence"),
            )
            completed = self._runtime.complete_turn(
                running.turn_id,
                loop_result.final_text,
                expected_version=running.version,
                run_id=running.current_run_id,
                evidence_ref=evidence_ref,
                command_id=_command_id(resolved_execution_id, "complete"),
            )
        except BaseException:
            if keeper is not None: keeper.stop()
            if recorder is not None: self._loop.clear_compaction_sink()
            self._loop.clear_context_recheck()
            raise
        finish_durable()
        return TurnWorkerResult(completed, loop_result)

    def _build_resume_block(
        self,
        queued: TurnState,
        context: Sequence[ModelContextItem],
    ) -> dict:
        """Build the v2 seed resume block for a typed resume response."""
        if queued.last_resume_version is None:
            raise ContextUnavailable("resume version missing")
        response_input_id = f"turn:{queued.turn_id}:resume:{queued.last_resume_version}"
        response_item = None
        for item in context:
            if isinstance(item, UserMessage) and item.input_id == response_input_id:
                response_item = context_document(item)
                break
        if response_item is None:
            raise ContextUnavailable("resume response item missing")
        page = self._checkpoint_store.event_store.read_stream(
            StreamId("turn", queued.turn_id),
            after_version=queued.last_resume_version - 1,
            limit=1,
        )
        if not page:
            raise ContextUnavailable("resume turn event missing")
        turn_event = page[0]
        return resume_document(
            turn_event.event_id,
            turn_event.event_type,
            response_item,
        )


class _LeaseOwnershipLost(LeaseConflict):
    """The typed heartbeat saw a fenced run; the worker must stop."""


def _command_id(execution_id: UUID, slot: str) -> UUID:
    """为一次 Worker invocation 的 D1 状态命令派生稳定 ID。"""
    return uuid5(
        NAMESPACE_URL,
        f"koawa-agent-v2:{execution_id}:turn-worker:{slot}",
    )


def _as_uuid(value: UUID | str, name: str) -> UUID:
    try:
        return value if isinstance(value, UUID) else UUID(value)
    except (TypeError, ValueError, AttributeError) as exc:
        raise ValueError(f"{name} must be UUID") from exc


def _expected_version(value: int) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ValueError("expected_version must be an integer >= 0")
    return value


def _backfill_delivery(checkpoint_store: CheckpointStore, queued):
    """Plan B SPEC-3: decide pending deliveries before context rebuild.

    Returns the REFRESHED fact stream when decisions were written (the
    caller's seed version and reconstruction must see them), None when
    there was nothing pending.  Raises the delivery recovery errors
    (paused / protocol mismatch / corruption) that the app maps to
    explicit non-terminal outcomes - the turn stays recoverable.
    """

    from ..recovery.context import pending_delivery_calls
    from ..recovery.delivery import backfill_delivery_decisions

    events = _read_execution(checkpoint_store, queued.turn_id)
    state = pending_delivery_calls(events)
    if not state["pending"] and not state["legacy_test_facts"]:
        return None
    store = checkpoint_store.event_store
    turn_page = store.read_stream(
        StreamId("turn", queued.turn_id), after_version=-1, limit=500,
    )
    if not turn_page:
        raise ContextUnavailable()
    head = turn_page[-1]
    backfill_delivery_decisions(
        store,
        turn_id=queued.turn_id,
        thread_id=queued.thread_id,
        run_id=queued.current_run_id,
        events=events,
        # Verify-before-write: an exact turn-head fence; the caller holds
        # the recovery claim/lease that authorizes this transition.
        turn_fence=(head.stream_version, head.event_type, None),
    )
    return _read_execution(checkpoint_store, queued.turn_id)


def _read_execution(store: CheckpointStore, turn_id: UUID) -> tuple:
    stream = StreamId("run-execution", turn_id); cursor = -1; values = []
    while True:
        page = store.event_store.read_stream(stream, after_version=cursor, limit=500)
        values.extend(page)
        if len(page) < 500: return tuple(values)
        cursor = page[-1].stream_version
