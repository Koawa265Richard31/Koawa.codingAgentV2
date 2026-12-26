"""D11 attempt runner: durable result, no blind retry, minimal LeaseKeeper.

I2 (section 4.6/4.7) scheduler order: start/takeover/resume with an immediate
keeper, ACK only for RESULT_RECORDED, UNRESOLVED -> WAITING, then minimum
sequence QUEUED; provider outcome is persisted as RESULT_RECORDED and the
agent terminal follows the recorded facts instead of hard-coded completion.

#42 adds the child-Turn scheduling face on top of the same mailbox/Turn
primitives: one message maps to one deterministic Thread/Turn, a Runtime-level
slot pool gates admission, suspended Turns persist PAUSED/WAITING before their
slot is released, and resume re-queues the same Turn only when a slot is
available.  ``run_attempt`` keeps its exact D11 behaviour; ``run_turn`` /
``run_ready`` are the pluggable path used by the parent/child runtime.
"""

from __future__ import annotations

import logging
import re
import threading
from dataclasses import dataclass
from typing import TYPE_CHECKING, Callable, Protocol
from uuid import NAMESPACE_URL, UUID, uuid5

from ..telemetry.faults import FaultPoint, adapt_fault_callback
from ..control.models import (
    AggregateNotFound,
    InvalidTransition,
    TurnState,
    TurnStatus,
)

from .control import (
    AgentControlPlane,
    NO_FAULTS,
    FaultInjector,
    terminal_result_identity,
)
from .graph import (
    AgentError,
    AgentRecord,
    AgentState,
    TERMINAL_AGENT_STATES,
)
from .messages import (
    MessageKind,
    MessageRecord,
    MessageStatus,
    summarize_outcome,
)
from .turn_slots import TurnSlotPool
from ..disclosure import (
    DEFAULT_DISCLOSURE_MODE,
    DisclosureMode,
    DisclosureRecipient,
)

if TYPE_CHECKING:  # pragma: no cover - typing only, keeps import graph small
    from ..control.runtime import ThreadRuntime


D11_READ_ONLY_TOOLS = frozenset({"read_file", "list_files", "search_text"})

# Stable child-turn scheduling identities (section #42).  One mailbox message
# maps to exactly one child Thread + Turn so a redelivery reconstructs the same
# aggregate instead of creating a second Turn.
CHILD_THREAD_NAMESPACE = "koawa-v2:child-thread:"
CHILD_TURN_NAMESPACE = "koawa-v2:child-turn:"

TURN_RUN_DEFERRED = "deferred"
TURN_RUN_IDLE = "idle"
TURN_RUN_ACKED = "acked"
TURN_RUN_COMPLETED = "completed"
TURN_RUN_FAILED = "failed"
TURN_RUN_CANCELLED = "cancelled"
TURN_RUN_WAITING = "waiting"
TURN_RUN_APPROVAL = "approval"
TURN_RUN_OUTCOME_UNKNOWN = "outcome_unknown"

CHILD_OUTCOME_STATUSES = frozenset(
    {"completed", "failed", "waiting", "approval", "outcome_unknown"}
)

# One stable reason string for every child action whose outcome could not be
# proven; the mailbox/agent projections and recovery all spell it identically.
CHILD_OUTCOME_UNKNOWN_REASON = "child_outcome_unknown"

#: Workspace reference of every child Thread: ``agent:<child agent id>``.
#: Public so the delegation runtime can recognise a child Turn without copying
#: the convention; identity is still confirmed through the bound message.
CHILD_THREAD_WORKSPACE_PREFIX = "agent:"
_MESSAGE_ERROR_CODE = re.compile(r"[a-z][a-z0-9_]{0,127}")
_logger = logging.getLogger(__name__)


def child_thread_id(message_id: UUID) -> UUID:
    """Deterministic child Thread identity derived from the mailbox message."""

    return uuid5(NAMESPACE_URL, CHILD_THREAD_NAMESPACE + str(message_id))


def child_turn_id(message_id: UUID) -> UUID:
    """Deterministic child Turn identity derived from the mailbox message."""

    return uuid5(NAMESPACE_URL, CHILD_TURN_NAMESPACE + str(message_id))


def child_command_id(*parts: object) -> UUID:
    return uuid5(
        NAMESPACE_URL,
        "koawa-v2:child-command:" + ":".join(str(part) for part in parts),
    )


def _last_message_id(snapshot) -> UUID | None:
    return snapshot.messages[-1].message_id if snapshot.messages else None


def _approval_request_id(value: UUID | str | None) -> UUID:
    """Require a durable approval id: child approvals never become legacy bools."""

    if value is None:
        raise AgentError("child_approval_request_required")
    try:
        return UUID(str(value))
    except (ValueError, TypeError, AttributeError):
        raise AgentError("child_approval_request_invalid") from None


def message_error_code(code: str | None, default: str = "child_turn_failed") -> str:
    """Map an arbitrary stable failure into the mailbox result-code grammar."""

    if not isinstance(code, str) or not code:
        return default
    candidate = code.lower()
    if not _MESSAGE_ERROR_CODE.fullmatch(candidate):
        candidate = re.sub(r"[^a-z0-9_]", "_", candidate)
        if not candidate or not candidate[0].isalpha():
            candidate = "e_" + candidate
        candidate = candidate[:128]
    if not _MESSAGE_ERROR_CODE.fullmatch(candidate):
        return default
    return candidate


def ensure_agent_run(
    control: AgentControlPlane,
    agent_id: UUID,
    record: AgentRecord,
    *,
    lease_seconds: int,
) -> AgentRecord:
    """Return a live run or start the single allowed attempt transition.

    Shared by the scheduler and child-Turn recovery so both use exactly the
    same fencing/state rules; neither may start an attempt from a terminal
    agent.
    """

    if record.state is AgentState.RUNNING and record.run_id is not None:
        return record
    if record.state in (
        AgentState.CREATED,
        AgentState.ORPHANED,
        AgentState.WAITING,
    ):
        return control.start_attempt(
            agent_id,
            expected_version=record.version,
            lease_seconds=lease_seconds,
        )
    raise AgentError("agent_attempt_state_invalid")


def first_result_error_code(messages) -> str | None:
    """First ACKed error result in mailbox order (D11 terminal precedence)."""

    for message in messages:
        if (
            message.status is MessageStatus.ACKED
            and message.result_is_error
            and message.result_error_code is not None
        ):
            return message.result_error_code
    return None


def settle_agent_terminal(
    control: AgentControlPlane,
    agent_id: UUID,
    record: AgentRecord,
    snapshot,
    *,
    cancelled: bool,
) -> str:
    """Atomically terminalize an agent from its durable mailbox projection.

    Returns one of ``TURN_RUN_COMPLETED``/``TURN_RUN_FAILED``/
    ``TURN_RUN_CANCELLED``.  The caller remains responsible for terminalizing
    any bound child Turn and stopping its keeper; the parent RESULT enqueue is
    part of ``control.terminal``.
    """

    run_id = record.run_id
    if run_id is None:
        raise AgentError("agent_attempt_state_invalid")
    error_code = first_result_error_code(snapshot.messages)
    if error_code is not None:
        state = AgentState.FAILED
        reason: str | None = error_code
        result_state = TURN_RUN_FAILED
    elif (
        cancelled
        or any(message.cancel_requested for message in snapshot.messages)
        or any(
            message.status is MessageStatus.CANCELLED
            for message in snapshot.messages
        )
    ):
        state = AgentState.CANCELLED
        reason = "cancelled"
        result_state = TURN_RUN_CANCELLED
    else:
        state = AgentState.COMPLETED
        reason = None
        result_state = TURN_RUN_COMPLETED
    result_ref, result_digest = terminal_result_identity(
        agent_id, run_id, state, reason, snapshot.messages
    )
    current = control.graph.load(agent_id)
    if current is None:
        raise AgentError("agent_missing")
    control.terminal(
        agent_id,
        run_id=run_id,
        expected_attempt=current.attempt,
        state=state,
        reason=reason,
        result_ref=result_ref,
        result_digest=result_digest,
        source_message_ids=tuple(
            message.message_id
            for message in snapshot.messages
            if message.status is MessageStatus.ACKED
        ),
    )
    return result_state


class SlotLedger:
    """Per-scheduler/recovery bookkeeping over one shared TurnSlotPool.

    The pool is the only capacity authority; this object only remembers which
    opaque lease token this owner still holds so release cannot free another
    owner's slot.  ``pool=None`` preserves the legacy no-limit behaviour.
    """

    def __init__(self, pool: TurnSlotPool | None = None) -> None:
        self._pool = pool
        self._tokens: dict[str, object] = {}

    def acquire(self, turn_id: UUID | str) -> bool:
        if self._pool is None:
            return True
        key = str(turn_id)
        if key in self._tokens:
            return True
        token = self._pool.try_acquire(key)
        if token is None or token is False:
            return False
        self._tokens[key] = token
        return True

    def release(self, turn_id: UUID | str) -> None:
        key = str(turn_id)
        token = self._tokens.pop(key, None)
        if token is not None and self._pool is not None:
            self._pool.release(key)

    def holds(self, turn_id: UUID | str) -> bool:
        return str(turn_id) in self._tokens

    def keys(self) -> tuple[str, ...]:
        return tuple(self._tokens)

    def release_all(self) -> None:
        # Teardown frees process-local leases; it must not wake durable
        # waiting parents into acquiring capacity while the scheduler closes.
        for key in tuple(self._tokens):
            if (
                self._tokens.pop(key, None) is not None
                and self._pool is not None
            ):
                self._pool.release(key, notify=False)


def finish_child_turn(
    runtime: "ThreadRuntime",
    turn_id: UUID,
    *,
    failed: bool,
    error_code: str | None = None,
    summary: str | None = None,
) -> TurnState | None:
    """Terminalize one child Turn from an already recorded mailbox result.

    QUEUED turns are started first so ``complete_turn``/``fail_turn`` keep the
    normal worker fencing rules (RUNNING + current_run_id).  Turns that do not
    exist (legacy D11 runs never created a runtime Turn) and turns in a
    wait/terminal state are left untouched; the caller reports them.
    """

    try:
        turn = runtime.get_turn(turn_id)
    except AggregateNotFound:
        return None
    if turn.is_terminal:
        return turn
    if turn.status is TurnStatus.QUEUED:
        turn = runtime.start_turn(
            turn.turn_id,
            turn.version,
            command_id=child_command_id(
                "child-turn-start", turn.turn_id, turn.version
            ),
        )
    if turn.status is not TurnStatus.RUNNING or turn.current_run_id is None:
        return None
    if failed:
        return runtime.fail_turn(
            turn.turn_id,
            message_error_code(error_code),
            expected_version=turn.version,
            run_id=turn.current_run_id,
            command_id=child_command_id(
                "child-turn-fail", turn.turn_id, turn.version
            ),
        )
    return runtime.complete_turn(
        turn.turn_id,
        summarize_outcome(summary or "completed"),
        expected_version=turn.version,
        run_id=turn.current_run_id,
        command_id=child_command_id(
            "child-turn-complete", turn.turn_id, turn.version
        ),
    )


@dataclass(frozen=True, slots=True)
class TurnRunResult:
    """Outcome of one ``run_turn``/``resume_turn`` scheduling step.

    ``state`` is one of the stable TURN_RUN_* values.  ``slot_held`` reports
    that the Turn executed under a TurnSlotPool lease during this call; the
    lease itself is released before the call returns (terminal settlement or
    persisted wait state), so a False value on ``deferred`` also means the
    message stayed QUEUED with no control-plane side effects.
    """

    state: str
    message_id: UUID | None = None
    turn_id: UUID | None = None
    slot_held: bool = False
    error_code: str | None = None


@dataclass(frozen=True, slots=True)
class ChildTurnRequest:
    """Immutable task handed to one pluggable child-turn executor."""

    message_id: UUID
    child_agent_id: UUID
    parent_agent_id: UUID | None
    thread_id: UUID
    turn_id: UUID
    task_ref: str


@dataclass(frozen=True, slots=True)
class ChildTurnOutcome:
    """Normalized executor outcome; never contains provider objects."""

    status: str
    result: str | None = None
    error_code: str | None = None
    wait_ref: str | None = None

    def __post_init__(self) -> None:
        if self.status not in CHILD_OUTCOME_STATUSES:
            raise ValueError(f"invalid child turn outcome status {self.status!r}")


class ChildTurnExecutor(Protocol):
    """Pluggable execution adapter; TurnWorker wiring is tracked by #36.

    An adapter that starts the Turn itself exposes ``starts_turn = True``.  The
    scheduler then hands the bound Turn over still QUEUED and never starts it:
    both sides starting it is a double start (``cannot start a turn in
    running``).  The real ``TurnWorker`` must own the start - it writes the
    execution seed and lease that Turn recovery replays from - while the
    provider path keeps the scheduler-owned start.
    """

    starts_turn: bool

    def execute(self, request: ChildTurnRequest) -> ChildTurnOutcome: ...


class ProviderChildTurnExecutor:
    """Default adapter: the existing provider.run path, same allowlist."""

    starts_turn = False

    def __init__(
        self,
        provider,
        *,
        tool_allowlist: frozenset[str] = D11_READ_ONLY_TOOLS,
    ) -> None:
        self._provider = provider
        self._tool_allowlist = tool_allowlist

    def execute(self, request: ChildTurnRequest) -> ChildTurnOutcome:
        try:
            outcome = self._provider.run(
                request.task_ref, tool_allowlist=self._tool_allowlist
            )
        except AgentError as error:
            return ChildTurnOutcome(status="failed", error_code=error.code)
        return ChildTurnOutcome(status="completed", result=outcome)


@dataclass(frozen=True, slots=True)
class AgentRunResult:
    state: AgentState
    summary: str
    result_refs: tuple[str, ...] = ()


class ScriptedAgentProvider:
    """Deterministic provider for D11 tests and examples (no real model)."""

    def __init__(self, script: dict[str, str]) -> None:
        self.script = dict(script)
        self.calls: list[str] = []
        self.tools_seen: list[str] = []

    def run(self, task: str, *, tool_allowlist: frozenset[str]) -> str:
        self.calls.append(task)
        outcome = self.script.get(task, "ok")
        if outcome.startswith("raise:"):
            raise AgentError(outcome[len("raise:"):])
        if outcome.startswith("tool:"):
            tool = outcome[len("tool:"):]
            self.tools_seen.append(tool)
            if tool not in tool_allowlist:
                raise AgentError("d11_write_forbidden")
        return outcome


class WaitStrategy(Protocol):
    """Blocking wait used by the keeper heartbeat loop.

    wait(timeout) returns True when stop was requested. Tests inject a manual
    strategy plus a fake clock so heartbeats are deterministic (no sleeps).
    """

    def wait(self, timeout: float) -> bool: ...

    def request_stop(self) -> None: ...


class DefaultWaitStrategy:
    """Bounded wait on a stop event; returns as soon as stop is requested."""

    def __init__(self) -> None:
        self._stop = threading.Event()

    def request_stop(self) -> None:
        self._stop.set()

    def wait(self, timeout: float) -> bool:
        return self._stop.wait(timeout)


class AgentLeaseKeeper:
    """Minimal DB-clock LeaseKeeper for one agent run (I2).

    The thread only stores the control port, agent/run/attempt and stable
    configuration; it never holds provider, runtime or message bodies. On a
    lost lease or run change it records the stable error code and stops.
    """

    def __init__(
        self,
        control: AgentControlPlane,
        *,
        agent_id: UUID,
        run_id: UUID,
        attempt: int,
        lease_seconds: int = 30,
        heartbeat_interval_seconds: float | None = None,
        max_cas_retries: int = 3,
        join_timeout_seconds: float = 5.0,
        wait_strategy: WaitStrategy | None = None,
        faults: FaultInjector = NO_FAULTS,
        fault_port=None,
    ) -> None:
        if not isinstance(lease_seconds, int) or isinstance(lease_seconds, bool):
            raise ValueError("lease_seconds must be an integer")
        if not 3 <= lease_seconds <= 3600:
            raise ValueError("lease_seconds must be within 3..3600")
        if heartbeat_interval_seconds is None:
            heartbeat_interval_seconds = lease_seconds / 3
        if (
            not isinstance(heartbeat_interval_seconds, float)
            and not isinstance(heartbeat_interval_seconds, int)
        ):
            raise ValueError("heartbeat_interval_seconds must be numeric")
        if (
            not 0.1 <= float(heartbeat_interval_seconds) <= lease_seconds / 2
        ):
            raise ValueError(
                "heartbeat_interval_seconds must be within 0.1..lease/2"
            )
        if not 0.1 <= join_timeout_seconds <= 30.0:
            raise ValueError("join_timeout_seconds must be within 0.1..30")
        if not isinstance(max_cas_retries, int) or max_cas_retries < 1:
            raise ValueError("max_cas_retries must be a positive integer")
        if not callable(faults):
            raise TypeError("faults must be callable")
        self._control = control
        self._agent_id = agent_id
        self._run_id = run_id
        self._attempt = attempt
        self._lease_seconds = lease_seconds
        self._heartbeat_interval_seconds = float(heartbeat_interval_seconds)
        self._max_cas_retries = max_cas_retries
        self._join_timeout_seconds = join_timeout_seconds
        self._faults = adapt_fault_callback(faults, fault_port)
        self._wait: WaitStrategy = wait_strategy or DefaultWaitStrategy()
        self._failed_event = threading.Event()
        self._failed_code: str | None = None
        self._started = False
        self._thread = threading.Thread(
            target=self._run,
            name=f"koawa-agent-lease-{agent_id}-{attempt}",
            daemon=False,
        )

    def start(self) -> None:
        if self._started:
            raise RuntimeError("keeper already started")
        self._started = True
        self._thread.start()

    def stop(self, *, assert_owned: bool = True) -> None:
        if self._started:
            try:
                self._wait.request_stop()
                self._thread.join(self._join_timeout_seconds)
                if self._thread.is_alive():
                    raise AgentError("agent_lease_keeper_failed")
            finally:
                self._started = False
        if assert_owned:
            if self._failed_code is not None:
                raise AgentError(self._failed_code)
            self.assert_owned()

    def assert_owned(self) -> None:
        record = self._control.graph.load(self._agent_id)
        if record is None:
            raise AgentError("agent_missing")
        if (
            record.state is not AgentState.RUNNING
            or record.run_id != self._run_id
            or record.attempt != self._attempt
        ):
            raise AgentError("agent_lease_lost")
        if (
            record.lease_expires_at is not None
            and record.lease_expires_at <= self._control.now()
        ):
            raise AgentError("agent_lease_lost")

    def _run(self) -> None:
        beat = 0
        while True:
            try:
                if self._wait.wait(self._heartbeat_interval_seconds):
                    return
            except Exception:
                return
            if self._failed_event.is_set():
                return
            beat += 1
            try:
                self._control.heartbeat(
                    self._agent_id,
                    run_id=self._run_id,
                    attempt=self._attempt,
                    lease_seconds=self._lease_seconds,
                    max_cas_retries=self._max_cas_retries,
                    beat_number=beat,
                )
            except AgentError as error:
                self._failed_code = error.code
                self._failed_event.set()
                return
            except Exception:
                self._failed_code = "agent_lease_keeper_failed"
                self._failed_event.set()
                return


class AgentScheduler:
    """Run one durable attempt: fence, deliver, execute, record, terminal."""

    def __init__(
        self,
        control: AgentControlPlane,
        *,
        provider,
        tool_allowlist: frozenset[str] = D11_READ_ONLY_TOOLS,
        lease_seconds: int = 30,
        faults: FaultInjector = NO_FAULTS,
        fault_port=None,
        keeper_wait_strategy: WaitStrategy | None = None,
        runtime: "ThreadRuntime | None" = None,
        slots: TurnSlotPool | None = None,
        turn_executor: ChildTurnExecutor | None = None,
        verifier=None,
        disclosure_mode: DisclosureMode = DEFAULT_DISCLOSURE_MODE,
        recipient: DisclosureRecipient | None = None,
        on_child_settled: Callable[[UUID], object] | None = None,
    ) -> None:
        if not isinstance(lease_seconds, int) or lease_seconds < 1:
            raise ValueError("lease_seconds must be a positive integer")
        if not callable(faults):
            raise TypeError("faults must be callable")
        if not isinstance(disclosure_mode, DisclosureMode):
            raise TypeError("disclosure_mode must be DisclosureMode")
        if recipient is not None and not isinstance(recipient, DisclosureRecipient):
            raise TypeError("recipient must be DisclosureRecipient or None")
        if on_child_settled is not None and not callable(on_child_settled):
            raise TypeError("on_child_settled must be callable or None")
        self._control = control
        self._provider = provider
        self._tool_allowlist = tool_allowlist
        self._lease_seconds = lease_seconds
        self._faults = adapt_fault_callback(faults, fault_port)
        self._keeper_wait_strategy = keeper_wait_strategy
        # #42 optional child-turn scheduling dependencies.  All are keyword
        # only and default to None so every existing run_attempt caller keeps
        # its exact construction path and semantics.
        self._runtime = runtime
        self._turn_executor = (
            ProviderChildTurnExecutor(
                provider, tool_allowlist=tool_allowlist
            )
            if turn_executor is None
            else turn_executor
        )
        # Duck-typed adapters and test stubs predate the flag: no attribute
        # means the scheduler starts the Turn, exactly as before.
        self._executor_starts_turn = bool(
            getattr(self._turn_executor, "starts_turn", False)
        )
        self._verifier = verifier
        # Child turns inherit the runtime's configured disclosure mode and
        # recipient; a missing value would mark full-configuration children
        # as restricted-origin history.
        self._disclosure_mode = disclosure_mode
        self._recipient = recipient
        # Slots are keyed by str(turn_id); the ledger only keeps the token for
        # idempotent release.  Keeper threads are retained across suspend so a
        # waiting Turn keeps its existing agent run alive without a new attempt.
        self._slot_ledger = SlotLedger(slots)
        # #51 parent notification hook: invoked after a child Turn reaches a
        # terminal result (and its slot has been released), never before the
        # durable settlement.  Failures are best-effort: the wait set is
        # durable, so the eventual recovery pass can still resume the parent.
        self._on_child_settled = on_child_settled
        self._keepers: dict[UUID, AgentLeaseKeeper] = {}
        self._keeper_identity: dict[UUID, tuple[UUID, int]] = {}

    def run_attempt(self, agent_id: UUID) -> AgentRunResult:
        record = self._control.graph.load(agent_id)
        if record is None:
            raise AgentError("agent_missing")
        if record.state not in (
            AgentState.CREATED,
            AgentState.ORPHANED,
            AgentState.WAITING,
        ):
            raise AgentError("agent_attempt_state_invalid")
        running = self._control.start_attempt(
            agent_id,
            expected_version=record.version,
            lease_seconds=self._lease_seconds,
        )
        if running.run_id is None:
            raise AgentError("agent_attempt_state_invalid")
        run_id = running.run_id
        attempt = running.attempt
        keeper = AgentLeaseKeeper(
            self._control,
            agent_id=agent_id,
            run_id=run_id,
            attempt=attempt,
            lease_seconds=self._lease_seconds,
            wait_strategy=self._keeper_wait_strategy,
            faults=self._faults,
        )
        keeper.start()
        cancelled = False
        try:
            while True:
                snapshot = self._control.mailbox.snapshot(agent_id)
                # 1. RESULT_RECORDED first: only ack, never call the provider.
                for message in snapshot.messages:
                    if message.status is MessageStatus.RESULT_RECORDED:
                        if message.cancel_requested:
                            cancelled = True
                        self._control.ack_message(
                            agent_id, message.message_id, run_id=run_id
                        )
                snapshot = self._control.mailbox.snapshot(agent_id)
                # 2. Bare DELIVERED of a foreign run: fail closed, never guess.
                for message in snapshot.messages:
                    if (
                        message.status is MessageStatus.DELIVERED
                        and message.delivered_run_id != run_id
                    ):
                        raise AgentError("message_outcome_unresolved")
                # 3. UNRESOLVED remains: stop the keeper and wait.
                unresolved = [
                    message
                    for message in snapshot.messages
                    if message.status is MessageStatus.UNRESOLVED
                ]
                if unresolved:
                    keeper.stop(assert_owned=True)
                    self._control.enter_waiting_for_resolution(
                        agent_id, run_id=run_id, attempt=attempt
                    )
                    return AgentRunResult(
                        AgentState.WAITING, "waiting_for_resolution"
                    )
                # 4. Minimum sequence QUEUED.
                queued = [
                    message
                    for message in snapshot.messages
                    if message.status is MessageStatus.QUEUED
                ]
                if not queued:
                    if snapshot.unfinished():
                        raise AgentError("message_outcome_unresolved")
                    keeper.stop(assert_owned=True)
                    return self._terminate(
                        agent_id,
                        run_id,
                        snapshot,
                        cancelled=cancelled,
                    )
                message = min(queued, key=lambda item: item.sequence)
                if message.kind is MessageKind.CANCEL:
                    cancelled = self._process_cancel(
                        agent_id, run_id, message, keeper
                    ) or cancelled
                    continue
                terminal = self._process_task(agent_id, run_id, message, keeper)
                if terminal is not None:
                    return terminal
        except AgentError as error:
            self._stop_keeper_safely(keeper)
            return AgentRunResult(AgentState.ORPHANED, error.code)
        finally:
            self._stop_keeper_safely(keeper)

    # ------------------------------------------------------------------
    # #42 child Turn admission, execution, suspension and resume
    # ------------------------------------------------------------------

    def run_turn(self, agent_id: UUID) -> TurnRunResult:
        """Process exactly one mailbox message, then notify a waiting parent.

        Ordering is deliberate and mirrors the D11 mailbox invariants:

        1. RESULT_RECORDED -> ACK only (never execute, never take a slot).
        2. An existing DELIVERED message -> continue/verify the bound Turn.
        3. UNRESOLVED -> persist the wait, never re-execute blindly.
        4. QUEUED -> new TASK/CANCEL; only a new TASK takes a slot and only
           after the slot is granted are run/Turn/delivery side effects made.

        A terminal child result notifies the durable parent watchers only after
        the Turn's slot has been released, so a waiting parent can re-acquire
        the same slot immediately.
        """

        result = self._run_turn(agent_id)
        if result.state in (
            TURN_RUN_COMPLETED,
            TURN_RUN_FAILED,
            TURN_RUN_CANCELLED,
        ):
            self._notify_settled(agent_id)
        return result

    def _run_turn(self, agent_id: UUID) -> TurnRunResult:
        self._require_runtime()
        record = self._control.graph.load(agent_id)
        if record is None:
            raise AgentError("agent_missing")
        snapshot = self._control.mailbox.snapshot(agent_id)
        if record.state in TERMINAL_AGENT_STATES:
            if snapshot.unfinished():
                raise AgentError("agent_attempt_state_invalid")
            return TurnRunResult(TURN_RUN_IDLE, _last_message_id(snapshot))

        recorded = [
            message
            for message in snapshot.messages
            if message.status is MessageStatus.RESULT_RECORDED
        ]
        if recorded:
            return self._run_recorded_path(agent_id, record, recorded)

        delivered = [
            message
            for message in snapshot.messages
            if message.status is MessageStatus.DELIVERED
        ]
        if delivered:
            return self._run_delivered_path(
                agent_id,
                record,
                min(delivered, key=lambda item: item.sequence),
            )

        unresolved = [
            message
            for message in snapshot.messages
            if message.status is MessageStatus.UNRESOLVED
        ]
        if unresolved:
            return self._run_unresolved_path(agent_id, record, unresolved)

        queued = [
            message
            for message in snapshot.messages
            if message.status is MessageStatus.QUEUED
        ]
        if not queued:
            return TurnRunResult(TURN_RUN_IDLE)
        message = min(queued, key=lambda item: item.sequence)
        if message.kind is MessageKind.CANCEL:
            return self._run_cancel_path(agent_id, record, message)
        return self._run_task_path(agent_id, record, message)

    def run_ready(self, agent_id: UUID) -> tuple[TurnRunResult, ...]:
        """Drain one agent while capacity is available and it is not waiting."""

        results: list[TurnRunResult] = []
        while True:
            result = self.run_turn(agent_id)
            results.append(result)
            if result.state in (
                TURN_RUN_DEFERRED,
                TURN_RUN_IDLE,
                TURN_RUN_WAITING,
                TURN_RUN_APPROVAL,
                TURN_RUN_OUTCOME_UNKNOWN,
            ):
                break
            record = self._control.graph.load(agent_id)
            if record is None or record.state in TERMINAL_AGENT_STATES:
                break
        return tuple(results)

    def suspend_turn(
        self,
        turn_id: UUID,
        *,
        kind: str = "child",
        reason: str = "waiting_for_child",
        approval_request_id: UUID | str | None = None,
    ) -> TurnState:
        """Persist a wait state, then release the Turn slot.

        ``kind="approval"`` requires a durable ``approval_request_id``; the
        default ``None`` is rejected instead of creating a legacy boolean wait
        that could bypass ApprovalService.  The wait must be durable before
        capacity is returned; a crash between the two leaves the Turn waiting
        with the slot still accounted to this process, which fails closed on
        restart.  The agent run's outstanding AgentLeaseKeeper is intentionally
        left running: the same run/attempt resumes later without starting a
        second attempt.
        """

        runtime = self._require_runtime()
        if kind not in ("child", "approval"):
            raise ValueError("kind must be 'child' or 'approval'")
        turn = runtime.get_turn(turn_id)
        if kind == "child":
            if turn.status is TurnStatus.PAUSED:
                self._release_slot(turn.turn_id)
                return turn
            if turn.status not in (TurnStatus.QUEUED, TurnStatus.RUNNING):
                raise AgentError("child_turn_suspend_invalid")
            state = runtime.pause_turn(
                turn.turn_id,
                turn.version,
                reason,
                run_id=(
                    turn.current_run_id
                    if turn.status is TurnStatus.RUNNING
                    else None
                ),
                command_id=child_command_id(
                    "child-turn-pause", turn.turn_id, turn.version
                ),
            )
            if state.status is not TurnStatus.PAUSED:
                raise AgentError("child_turn_wait_not_persisted")
        else:
            if turn.status is TurnStatus.WAITING_FOR_APPROVAL:
                self._release_slot(turn.turn_id)
                return turn
            if (
                turn.status is not TurnStatus.RUNNING
                or turn.current_run_id is None
            ):
                raise AgentError("child_turn_suspend_invalid")
            # A durable approval wait must carry an ApprovalService request id;
            # the public default (None) must not create a legacy boolean wait.
            request_id = _approval_request_id(approval_request_id)
            state = runtime.wait_for_approval(
                turn.turn_id,
                reason,
                expected_version=turn.version,
                run_id=turn.current_run_id,
                approval_request_id=request_id,
                command_id=child_command_id(
                    "child-turn-approval", turn.turn_id, turn.version
                ),
            )
            if state.status is not TurnStatus.WAITING_FOR_APPROVAL:
                raise AgentError("child_turn_wait_not_persisted")
        self._release_slot(turn.turn_id)
        return state

    def resume_turn(self, turn_id: UUID) -> TurnState | None:
        """Re-queue a waiting Turn only when a slot is available.

        Returns None (turn untouched, no request_resume) when the pool is
        exhausted; otherwise keeps the slot held for the following
        ``run_turn`` and returns the QUEUED TurnState.  Durable approvals
        still fail inside ``request_resume`` so ApprovalService remains the
        only settlement path.
        """

        runtime = self._require_runtime()
        turn = runtime.get_turn(turn_id)
        if turn.status is TurnStatus.QUEUED:
            return turn
        if turn.status not in (
            TurnStatus.PAUSED,
            TurnStatus.WAITING_FOR_APPROVAL,
            TurnStatus.WAITING_FOR_INPUT,
        ):
            raise AgentError("child_turn_resume_invalid")
        if not self._acquire_slot(turn.turn_id):
            return None
        try:
            state = runtime.request_resume(
                turn.turn_id,
                turn.version,
                command_id=child_command_id(
                    "child-turn-resume", turn.turn_id, turn.version
                ),
            )
        except BaseException:
            self._release_slot(turn.turn_id)
            raise
        if state.status is not TurnStatus.QUEUED:
            self._release_slot(turn.turn_id)
            raise AgentError("child_turn_resume_not_queued")
        return state

    def _notify_settled(self, agent_id: UUID) -> None:
        notifier = self._on_child_settled
        if notifier is None:
            return
        try:
            notifier(agent_id)
        except Exception as exc:  # noqa: BLE001 - settlement is already durable
            _logger.warning("child-settled notification failed: %r", exc)

    def close(self) -> None:
        """Stop retained lease keepers and drop process-local slot leases."""

        for agent_id in tuple(self._keepers):
            self._stop_keeper(agent_id)
        self._slot_ledger.release_all()

    # -- message paths -------------------------------------------------

    def _run_recorded_path(
        self,
        agent_id: UUID,
        record,
        messages,
    ) -> TurnRunResult:
        try:
            record = self._ensure_agent_run(agent_id, record)
        except AgentError as error:
            if error.code == "message_outcome_unresolved":
                return TurnRunResult(
                    TURN_RUN_WAITING,
                    messages[0].message_id,
                    child_turn_id(messages[0].message_id),
                )
            raise
        run_id = record.run_id
        if run_id is None:
            raise AgentError("agent_attempt_state_invalid")
        self._ensure_keeper(record)
        for message in messages:
            self._control.ack_message(
                agent_id, message.message_id, run_id=run_id
            )
        snapshot = self._control.mailbox.snapshot(agent_id)
        state = TURN_RUN_ACKED
        if not snapshot.unfinished():
            state = self._settle_agent(
                agent_id, record, snapshot, cancelled=False
            )
            self._stop_keeper(agent_id)
        for message in messages:
            finish_child_turn(
                self._require_runtime(),
                child_turn_id(message.message_id),
                failed=message.result_is_error,
                error_code=message.result_error_code,
                summary=message.result_summary,
            )
        return TurnRunResult(
            state,
            messages[-1].message_id,
            child_turn_id(messages[-1].message_id),
        )

    def _run_unresolved_path(
        self,
        agent_id: UUID,
        record,
        messages,
    ) -> TurnRunResult:
        message = messages[0]
        if record.state is AgentState.RUNNING and record.run_id is not None:
            try:
                self._ensure_keeper(record)
                self._control.enter_waiting_for_resolution(
                    agent_id,
                    run_id=record.run_id,
                    attempt=record.attempt,
                )
            except AgentError:
                # Already waiting or fenced by a concurrent winner: the
                # mailbox projection is authoritative and stays UNRESOLVED.
                pass
            finally:
                self._stop_keeper(agent_id)
        return TurnRunResult(
            TURN_RUN_WAITING,
            message.message_id,
            child_turn_id(message.message_id),
        )

    def _run_cancel_path(self, agent_id: UUID, record, message) -> TurnRunResult:
        record = self._ensure_agent_run(agent_id, record)
        run_id = record.run_id
        if run_id is None:
            raise AgentError("agent_attempt_state_invalid")
        self._ensure_keeper(record)
        delivered = self._control.deliver_message(
            agent_id,
            message.message_id,
            run_id=run_id,
            lease_seconds=self._lease_seconds,
        )
        self._control.record_message_result(
            agent_id,
            message.message_id,
            run_id=run_id,
            expected_delivery_attempt=delivered.delivery_attempt,
            outcome="cancelled",
        )
        self._control.ack_message(
            agent_id, message.message_id, run_id=run_id
        )
        snapshot = self._control.mailbox.snapshot(agent_id)
        state = TURN_RUN_CANCELLED
        if not snapshot.unfinished():
            state = self._settle_agent(
                agent_id, record, snapshot, cancelled=True
            )
            self._stop_keeper(agent_id)
        return TurnRunResult(
            state, message.message_id, child_turn_id(message.message_id)
        )

    def _run_task_path(self, agent_id: UUID, record, message) -> TurnRunResult:
        # Capacity transfer point: derive identity, then acquire.  A refused
        # slot must leave the message QUEUED with zero control-plane writes.
        turn_id = child_turn_id(message.message_id)
        if not self._acquire_slot(turn_id):
            return TurnRunResult(TURN_RUN_DEFERRED, message.message_id, turn_id)
        slot_held = self._holds_slot(turn_id)
        try:
            record = self._ensure_agent_run(agent_id, record)
            if record.run_id is None:
                raise AgentError("agent_attempt_state_invalid")
            self._ensure_keeper(record)
            thread_id, turn = self._bind_turn(agent_id, message)
            waiting = self._turn_wait_state(turn)
            if waiting is not None:
                return TurnRunResult(
                    waiting, message.message_id, turn.turn_id, slot_held
                )
            turn = self._hand_over_turn(turn)
            delivered = self._control.deliver_message(
                agent_id,
                message.message_id,
                run_id=record.run_id,
                lease_seconds=self._lease_seconds,
            )
            return self._execute_bound_turn(
                agent_id, record, delivered, turn, slot_held=slot_held
            )
        finally:
            self._release_slot(turn_id)

    def _run_delivered_path(self, agent_id: UUID, record, message) -> TurnRunResult:
        turn_id = child_turn_id(message.message_id)
        try:
            record = self._ensure_agent_run(agent_id, record)
        except AgentError as error:
            if error.code == "message_outcome_unresolved":
                return TurnRunResult(
                    TURN_RUN_WAITING, message.message_id, turn_id
                )
            raise
        if record.run_id is None:
            raise AgentError("agent_attempt_state_invalid")
        self._ensure_keeper(record)
        snapshot = self._control.mailbox.snapshot(agent_id)
        current = next(
            (
                item
                for item in snapshot.messages
                if item.message_id == message.message_id
            ),
            None,
        )
        if current is None:
            raise AgentError("message_missing")
        if current.status is MessageStatus.UNRESOLVED:
            return self._run_unresolved_path(agent_id, record, [current])
        if current.status is not MessageStatus.DELIVERED:
            return TurnRunResult(TURN_RUN_IDLE, current.message_id, turn_id)
        if current.delivered_run_id != record.run_id:
            return self._uncertain_delivery(agent_id, record, current, turn_id)
        try:
            turn = self._runtime.get_turn(turn_id)
        except AggregateNotFound:
            turn = None
        if turn is None:
            # A delivery with no run_turn-created Turn came from an older or
            # different execution path; recreating it would risk a blind
            # second execution, so route it through verification instead.
            return self._uncertain_execution(
                agent_id, record, current, None, turn_id
            )
        waiting = self._turn_wait_state(turn)
        if waiting is not None:
            return TurnRunResult(
                waiting,
                current.message_id,
                turn.turn_id,
                self._holds_slot(turn_id),
            )
        if turn.status is TurnStatus.QUEUED:
            # A resumed Turn: request_resume put it back in QUEUED. The slot
            # granted by resume_turn may still be held, or was released after
            # a recovery re-queue; acquire (idempotently) before executing.
            if not self._acquire_slot(turn_id):
                return TurnRunResult(
                    TURN_RUN_DEFERRED, current.message_id, turn.turn_id
                )
            slot_held = self._holds_slot(turn_id)
            try:
                turn = self._hand_over_turn(turn)
                return self._execute_bound_turn(
                    agent_id,
                    record,
                    current,
                    turn,
                    slot_held=slot_held,
                )
            finally:
                self._release_slot(turn_id)
        if turn.status is TurnStatus.RUNNING:
            # The delivery was interrupted mid-execution: verify, never blindly
            # execute it a second time.
            return self._uncertain_execution(
                agent_id, record, current, turn, turn.turn_id
            )
        if turn.is_terminal:
            return TurnRunResult(TURN_RUN_IDLE, current.message_id, turn.turn_id)
        raise AgentError("child_turn_state_invalid")

    def _mark_outcome_unknown(
        self,
        agent_id: UUID,
        record,
        message: MessageRecord,
        *,
        abandoned_run_id: UUID,
        takeover_run_id: UUID,
    ) -> None:
        """Persist an explicit unknown outcome and park the agent in WAITING.

        Shared by every uncertainty path so the mailbox reason, waiting state
        and keeper shutdown can never drift between delivery/execution paths.
        """

        try:
            self._control.mark_message_unresolved(
                agent_id,
                message.message_id,
                abandoned_run_id=abandoned_run_id,
                takeover_run_id=takeover_run_id,
                expected_delivery_attempt=message.delivery_attempt,
                reason=CHILD_OUTCOME_UNKNOWN_REASON,
            )
            self._control.enter_waiting_for_resolution(
                agent_id,
                run_id=takeover_run_id,
                attempt=record.attempt,
            )
        except AgentError:
            # A concurrent resolver already moved the message; keep the
            # durable projection as the truth.
            pass
        finally:
            self._stop_keeper(agent_id)

    def _uncertain_delivery(
        self,
        agent_id: UUID,
        record,
        message: MessageRecord,
        turn_id: UUID,
    ) -> TurnRunResult:
        """A DELIVERED message owned by an abandoned run must not re-execute."""

        if (
            record.state is AgentState.RUNNING
            and record.run_id is not None
            and message.delivered_run_id is not None
            and not message.legacy_delivery
        ):
            self._mark_outcome_unknown(
                agent_id,
                record,
                message,
                abandoned_run_id=message.delivered_run_id,
                takeover_run_id=record.run_id,
            )
        return TurnRunResult(TURN_RUN_OUTCOME_UNKNOWN, message.message_id, turn_id)

    def _uncertain_execution(
        self,
        agent_id: UUID,
        record,
        message: MessageRecord,
        turn: TurnState | None,
        turn_id: UUID,
    ) -> TurnRunResult:
        evidence = None
        if self._verifier is not None:
            evidence = self._verifier.verify(
                agent_id=agent_id,
                message_id=message.message_id,
                delivery_attempt=message.delivery_attempt,
                turn_id=turn_id,
            )
        status = getattr(evidence, "status", None) if evidence is not None else None
        if status == "completed":
            outcome = ChildTurnOutcome(
                status="completed",
                result=getattr(evidence, "result", None),
            )
            return self._apply_outcome(
                agent_id,
                record,
                message,
                turn,
                outcome,
                slot_held=self._holds_slot(turn_id),
                turn_id=turn_id,
            )
        if status == "failed":
            outcome = ChildTurnOutcome(
                status="failed",
                error_code=getattr(evidence, "error_code", None),
            )
            return self._apply_outcome(
                agent_id,
                record,
                message,
                turn,
                outcome,
                slot_held=self._holds_slot(turn_id),
                turn_id=turn_id,
            )
        run_id = record.run_id
        if run_id is not None:
            self._mark_outcome_unknown(
                agent_id,
                record,
                message,
                abandoned_run_id=run_id,
                takeover_run_id=run_id,
            )
        return TurnRunResult(
            TURN_RUN_OUTCOME_UNKNOWN,
            message.message_id,
            turn_id,
            self._holds_slot(turn_id),
        )

    def _execute_bound_turn(
        self,
        agent_id: UUID,
        record,
        delivered: MessageRecord,
        turn: TurnState,
        *,
        slot_held: bool,
    ) -> TurnRunResult:
        request = ChildTurnRequest(
            message_id=delivered.message_id,
            child_agent_id=agent_id,
            parent_agent_id=record.parent_agent_id,
            thread_id=turn.thread_id,
            turn_id=turn.turn_id,
            task_ref=delivered.body_ref or delivered.idempotency_key,
        )
        self._fault(
            FaultPoint.D11_PROVIDER_ENTERED,
            self._facts(agent_id, delivered, delivered),
        )
        try:
            try:
                outcome = self._turn_executor.execute(request)
            except AgentError as error:
                outcome = ChildTurnOutcome(
                    status="failed", error_code=error.code
                )
        finally:
            self._fault(
                FaultPoint.D11_PROVIDER_RETURNED,
                self._facts(agent_id, delivered, delivered),
            )
        return self._apply_outcome(
            agent_id,
            record,
            delivered,
            turn,
            outcome,
            slot_held=slot_held,
        )

    def _apply_outcome(
        self,
        agent_id: UUID,
        record,
        message: MessageRecord,
        turn: TurnState | None,
        outcome: ChildTurnOutcome,
        *,
        slot_held: bool,
        turn_id: UUID | None = None,
    ) -> TurnRunResult:
        resolved_turn_id = (
            turn.turn_id if turn is not None else turn_id
        )
        if resolved_turn_id is None:
            raise AgentError("child_turn_state_invalid")
        try:
            if outcome.status == "completed":
                return self._settle_message(
                    agent_id,
                    record,
                    message,
                    turn,
                    result=outcome.result,
                    error_code=None,
                    state=TURN_RUN_COMPLETED,
                    slot_held=slot_held,
                    turn_id=resolved_turn_id,
                )
            if outcome.status == "failed":
                return self._settle_message(
                    agent_id,
                    record,
                    message,
                    turn,
                    result=None,
                    error_code=message_error_code(outcome.error_code),
                    state=TURN_RUN_FAILED,
                    slot_held=slot_held,
                    turn_id=resolved_turn_id,
                )
            if outcome.status == "waiting":
                if turn is None:
                    raise AgentError("child_turn_state_invalid")
                self.suspend_turn(
                    turn.turn_id,
                    kind="child",
                    reason="waiting_for_child",
                )
                return TurnRunResult(
                    TURN_RUN_WAITING,
                    message.message_id,
                    turn.turn_id,
                    slot_held,
                )
            if outcome.status == "approval":
                if turn is None:
                    raise AgentError("child_turn_state_invalid")
                approval_request_id = _approval_request_id(outcome.wait_ref)
                self.suspend_turn(
                    turn.turn_id,
                    kind="approval",
                    reason="waiting_for_approval",
                    approval_request_id=approval_request_id,
                )
                return TurnRunResult(
                    TURN_RUN_APPROVAL,
                    message.message_id,
                    turn.turn_id,
                    slot_held,
                )
            # outcome_unknown: persist the uncertainty explicitly.  The Turn
            # stays RUNNING so a later operator/ledger resolution can reuse it;
            # the message becomes UNRESOLVED and the agent waits.
            run_id = record.run_id
            if run_id is not None:
                self._mark_outcome_unknown(
                    agent_id,
                    record,
                    message,
                    abandoned_run_id=run_id,
                    takeover_run_id=run_id,
                )
            return TurnRunResult(
                TURN_RUN_OUTCOME_UNKNOWN,
                message.message_id,
                resolved_turn_id,
                slot_held,
            )
        finally:
            # Terminal settlement and persisted wait states both end the slot
            # lease.  Keeping this in one place also frees capacity when an
            # outcome handler raises unexpectedly.
            self._release_slot(resolved_turn_id)

    def _settle_message(
        self,
        agent_id: UUID,
        record,
        message: MessageRecord,
        turn: TurnState | None,
        *,
        result: str | None,
        error_code: str | None,
        state: str,
        slot_held: bool,
        turn_id: UUID,
    ) -> TurnRunResult:
        run_id = record.run_id
        if run_id is None:
            raise AgentError("agent_attempt_state_invalid")
        # Delivery, record, ack and terminal are the existing D11 order; the
        # parent RESULT enqueue stays inside control.terminal.
        self._control.record_message_result(
            agent_id,
            message.message_id,
            run_id=run_id,
            expected_delivery_attempt=message.delivery_attempt,
            outcome=result,
            error_code=error_code,
        )
        self._control.ack_message(
            agent_id, message.message_id, run_id=run_id
        )
        snapshot = self._control.mailbox.snapshot(agent_id)
        if not snapshot.unfinished():
            state = self._settle_agent(
                agent_id, record, snapshot, cancelled=False
            )
            self._stop_keeper(agent_id)
        if turn is not None:
            finish_child_turn(
                self._require_runtime(),
                turn.turn_id,
                failed=error_code is not None,
                error_code=error_code,
                summary=result,
            )
        return TurnRunResult(
            state, message.message_id, turn_id, slot_held, error_code
        )

    def _settle_agent(self, agent_id: UUID, record, snapshot, *, cancelled: bool) -> str:
        return settle_agent_terminal(
            self._control,
            agent_id,
            record,
            snapshot,
            cancelled=cancelled,
        )

    # -- binding / turn helpers ----------------------------------------

    def _bind_turn(self, agent_id: UUID, message: MessageRecord):
        """Create or reconstruct the deterministic child Thread/Turn pair."""

        runtime = self._require_runtime()
        thread_id = child_thread_id(message.message_id)
        turn_id = child_turn_id(message.message_id)
        task = message.body_ref or message.idempotency_key
        try:
            turn = runtime.get_turn(turn_id)
        except AggregateNotFound:
            turn = None
        if turn is not None:
            if turn.thread_id != thread_id or turn.user_input != task:
                raise AgentError("child_turn_identity_conflict")
            return thread_id, turn
        try:
            thread = runtime.get_thread(thread_id)
        except AggregateNotFound:
            thread = runtime.create_thread(
                CHILD_THREAD_WORKSPACE_PREFIX + str(agent_id),
                thread_id=thread_id,
                command_id=child_command_id("child-thread", message.message_id),
            )
        try:
            turn = runtime.create_turn(
                thread_id,
                task,
                expected_thread_version=thread.version,
                turn_id=turn_id,
                command_id=child_command_id("child-turn", message.message_id),
                disclosure_mode=self._disclosure_mode,
                recipient=self._recipient,
            )
        except InvalidTransition:
            turn = runtime.get_turn(turn_id)
            if turn.thread_id != thread_id or turn.user_input != task:
                raise AgentError("child_turn_identity_conflict") from None
        return thread_id, turn

    def _hand_over_turn(self, turn: TurnState) -> TurnState:
        """Give the bound Turn to the executor, started unless it starts it.

        Only one side may start a Turn.  Executors that flagged
        ``starts_turn`` receive it QUEUED and start it with their own seed and
        lease; every other adapter gets the scheduler-owned start.
        """

        if self._executor_starts_turn:
            return turn
        return self._start_bound_turn(turn)

    def _start_bound_turn(self, turn: TurnState) -> TurnState:
        if turn.status is TurnStatus.RUNNING:
            return turn
        if turn.status is not TurnStatus.QUEUED:
            raise AgentError("child_turn_state_invalid")
        return self._require_runtime().start_turn(
            turn.turn_id,
            turn.version,
            command_id=child_command_id(
                "child-turn-start", turn.turn_id, turn.version
            ),
        )

    @staticmethod
    def _turn_wait_state(turn: TurnState) -> str | None:
        if turn.status is TurnStatus.WAITING_FOR_APPROVAL:
            return TURN_RUN_APPROVAL
        if turn.status in (
            TurnStatus.PAUSED,
            TurnStatus.WAITING_FOR_INPUT,
        ):
            return TURN_RUN_WAITING
        return None

    # -- agent run / keeper / slot helpers -----------------------------

    def _ensure_agent_run(self, agent_id: UUID, record):
        return ensure_agent_run(
            self._control,
            agent_id,
            record,
            lease_seconds=self._lease_seconds,
        )

    def _ensure_keeper(self, record) -> None:
        if record.run_id is None:
            return
        identity = (record.run_id, record.attempt)
        if self._keeper_identity.get(record.agent_id) == identity:
            return
        self._stop_keeper(record.agent_id)
        keeper = AgentLeaseKeeper(
            self._control,
            agent_id=record.agent_id,
            run_id=record.run_id,
            attempt=record.attempt,
            lease_seconds=self._lease_seconds,
            wait_strategy=self._keeper_wait_strategy,
            faults=self._faults,
        )
        keeper.start()
        self._keepers[record.agent_id] = keeper
        self._keeper_identity[record.agent_id] = identity

    def _stop_keeper(self, agent_id: UUID) -> None:
        keeper = self._keepers.pop(agent_id, None)
        self._keeper_identity.pop(agent_id, None)
        if keeper is not None:
            self._stop_keeper_safely(keeper)

    def acquire_turn_slot(self, turn_id: UUID | str) -> bool:
        """Shared slot entry point for a session/parent TurnWorker (#51)."""

        return self._slot_ledger.acquire(turn_id)

    def release_turn_slot(self, turn_id: UUID | str) -> None:
        self._slot_ledger.release(turn_id)

    def _acquire_slot(self, turn_id: UUID) -> bool:
        return self._slot_ledger.acquire(turn_id)

    def _release_slot(self, turn_id: UUID | str) -> None:
        self._slot_ledger.release(turn_id)

    def _holds_slot(self, turn_id: UUID) -> bool:
        return self._slot_ledger.holds(turn_id)

    def _require_runtime(self) -> "ThreadRuntime":
        if self._runtime is None:
            raise AgentError("child_runtime_required")
        return self._runtime

    # ------------------------------------------------------------------

    def _process_task(
        self,
        agent_id: UUID,
        run_id: UUID,
        message: MessageRecord,
        keeper: AgentLeaseKeeper,
    ) -> AgentRunResult | None:
        delivered = self._control.deliver_message(
            agent_id,
            message.message_id,
            run_id=run_id,
            lease_seconds=self._lease_seconds,
        )
        delivery_attempt = delivered.delivery_attempt
        self._fault(
            FaultPoint.D11_PROVIDER_ENTERED,
            self._facts(agent_id, message, delivered),
        )
        try:
            task = message.body_ref or message.idempotency_key
            outcome = self._provider.run(
                task, tool_allowlist=self._tool_allowlist
            )
        except AgentError as error:
            self._fault(
                FaultPoint.D11_PROVIDER_RETURNED,
                self._facts(agent_id, message, delivered),
            )
            self._control.record_message_result(
                agent_id,
                message.message_id,
                run_id=run_id,
                expected_delivery_attempt=delivery_attempt,
                outcome=None,
                error_code=error.code,
            )
            self._control.ack_message(
                agent_id, message.message_id, run_id=run_id
            )
            keeper.stop(assert_owned=True)
            snapshot = self._control.mailbox.snapshot(agent_id)
            attempt = self._control.graph.load(agent_id).attempt
            result_ref, result_digest = terminal_result_identity(
                agent_id,
                run_id,
                AgentState.FAILED,
                error.code,
                snapshot.messages,
            )
            self._control.terminal(
                agent_id,
                run_id=run_id,
                expected_attempt=attempt,
                state=AgentState.FAILED,
                reason=error.code,
                result_ref=result_ref,
                result_digest=result_digest,
                source_message_ids=tuple(
                    item.message_id
                    for item in snapshot.messages
                    if item.status is MessageStatus.ACKED
                ),
            )
            return AgentRunResult(
                AgentState.FAILED, error.code, (result_ref,)
            )
        self._fault(
            FaultPoint.D11_PROVIDER_RETURNED,
            self._facts(agent_id, message, delivered),
        )
        keeper.assert_owned()
        self._control.record_message_result(
            agent_id,
            message.message_id,
            run_id=run_id,
            expected_delivery_attempt=delivery_attempt,
            outcome=outcome,
        )
        self._control.ack_message(
            agent_id, message.message_id, run_id=run_id
        )
        return None

    def _process_cancel(
        self,
        agent_id: UUID,
        run_id: UUID,
        message: MessageRecord,
        keeper: AgentLeaseKeeper,
    ) -> bool:
        delivered = self._control.deliver_message(
            agent_id,
            message.message_id,
            run_id=run_id,
            lease_seconds=self._lease_seconds,
        )
        delivery_attempt = delivered.delivery_attempt
        self._control.record_message_result(
            agent_id,
            message.message_id,
            run_id=run_id,
            expected_delivery_attempt=delivery_attempt,
            outcome="cancelled",
        )
        self._control.ack_message(
            agent_id, message.message_id, run_id=run_id
        )
        return True

    def _terminate(
        self,
        agent_id: UUID,
        run_id: UUID,
        snapshot,
        *,
        cancelled: bool,
    ) -> AgentRunResult:
        messages = snapshot.messages
        error_code = first_result_error_code(messages)
        if error_code is not None:
            return self._terminal(
                agent_id, run_id, AgentState.FAILED, error_code, messages
            )
        cancel_intent = cancelled or any(
            message.cancel_requested for message in messages
        ) or any(
            message.status is MessageStatus.CANCELLED for message in messages
        )
        if cancel_intent:
            return self._terminal(
                agent_id, run_id, AgentState.CANCELLED, "cancelled", messages
            )
        return self._terminal(
            agent_id, run_id, AgentState.COMPLETED, None, messages
        )

    def _terminal(
        self,
        agent_id: UUID,
        run_id: UUID,
        state: AgentState,
        reason: str | None,
        messages,
    ) -> AgentRunResult:
        """Compute the exact aggregate identity and call the atomic terminal."""
        result_ref, result_digest = terminal_result_identity(
            agent_id, run_id, state, reason, messages
        )
        source_message_ids = tuple(
            message.message_id
            for message in messages
            if message.status is MessageStatus.ACKED
        )
        attempt = self._control.graph.load(agent_id).attempt
        self._control.terminal(
            agent_id,
            run_id=run_id,
            expected_attempt=attempt,
            state=state,
            reason=reason,
            result_ref=result_ref,
            result_digest=result_digest,
            source_message_ids=source_message_ids,
        )
        return AgentRunResult(
            state,
            reason or "completed",
            (result_ref,),
        )

    @staticmethod
    def _completion_outcome(messages) -> str | None:
        acked = [
            message
            for message in messages
            if message.status is MessageStatus.ACKED
            and message.result_digest is not None
        ]
        if not acked:
            return "no_messages"
        last = max(acked, key=lambda item: item.sequence)
        return "result:" + last.result_digest

    @staticmethod
    def _facts(
        agent_id: UUID, message: MessageRecord, delivered: MessageRecord
    ) -> dict[str, object]:
        return {
            "agent_id": str(agent_id),
            "message_id": str(message.message_id),
            "attempt": delivered.delivered_agent_attempt or 0,
            "delivery_attempt": delivered.delivery_attempt,
        }

    def _fault(self, point: str, facts: dict[str, object]) -> None:
        self._faults(point, facts)

    @staticmethod
    def _stop_keeper_safely(keeper: AgentLeaseKeeper) -> None:
        try:
            keeper.stop(assert_owned=False)
        except AgentError:
            pass
