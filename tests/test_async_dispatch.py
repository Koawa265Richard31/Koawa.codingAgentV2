"""#51 async dispatch, limited execution slots, durable wait sets and recovery.

Four requirements are exercised through the scheduling/delegation surface
only (no network, no real model, no sleeps):

1. ``dispatch_delegation`` validates and returns an enqueued receipt with the
   mailbox message reference immediately; replaying the same call reuses the
   spawned child and the registered message.
2. A parent Turn persists its wait set before PAUSED and before releasing its
   execution slot; the child can then acquire that slot and a settled result
   re-queues the same parent Turn.
3. A settled child notifies the waiting parent immediately; multiple ready
   results are ordered by the persisted delivery time and then mailbox
   sequence.
4. The parent records the full child set and is only synthesised/resumed once
   every child in that set reached a final state; crashing after the result was
   recorded but before ACK recovers by ACK only and never re-executes the
   child.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID, uuid4

from koawa_agent_v2.agents.control import AgentBudgetLimits, AgentControlPlane
from koawa_agent_v2.agents.graph import AgentError, AgentState
from koawa_agent_v2.agents.messages import MessageKind, MessageStatus
from koawa_agent_v2.agents.scheduler import ChildTurnOutcome, ChildTurnRequest
from koawa_agent_v2.agents.turn_wait import (
    WAIT_READY,
    WAIT_REGISTERED,
    WAIT_RESUMED,
)
from koawa_agent_v2.control.event_store import StreamId
from koawa_agent_v2.control.models import TURN_PAUSED, TurnStatus
from koawa_agent_v2.control.runtime import ThreadRuntime
from koawa_agent_v2.control.sqlite_store import SqliteEventStore
from koawa_agent_v2.model.protocol import ModelCallRef
from koawa_agent_v2.runtime.delegation import (
    DelegationArguments,
    DelegationTool,
    ThreadDelegationRuntime,
)
from koawa_agent_v2.execution.loop import ToolExecutionContext


class MutableClock:
    def __init__(self, start: datetime) -> None:
        self.value = start

    def __call__(self) -> datetime:
        return self.value


class RecordingTurnExecutor:
    """Deterministic executor double: records every request it is asked to run."""

    starts_turn = False

    def __init__(self, outcome: ChildTurnOutcome | None = None) -> None:
        self.outcome = outcome or ChildTurnOutcome(status="completed", result="done")
        self.requests: list[ChildTurnRequest] = []

    def execute(self, request: ChildTurnRequest) -> ChildTurnOutcome:
        self.requests.append(request)
        return self.outcome


class ParentDispatchExecutor:
    """Parent Turn: dispatch child(ren), persist the wait set, then wait.

    On the resumed call it collects the ordered results from the durable wait
    set and completes the same Turn.
    """

    starts_turn = False

    def __init__(
        self,
        delegation: ThreadDelegationRuntime,
        *,
        child_tasks: tuple[str, ...] = ("child-task",),
        idempotency_key: str | None = None,
        resume_on_first: bool = False,
    ) -> None:
        self.delegation = delegation
        self.child_tasks = child_tasks
        self.idempotency_key = idempotency_key
        self.resume_on_first = resume_on_first
        self.parent_calls = 0
        self.child_requests: list[ChildTurnRequest] = []
        self.receipts: list[dict] = []
        self.wait_document: dict | None = None
        self.resumed_turn_id = None
        self.resumed_results: list[dict] = []
        self.resumed_results_history: list[list[dict]] = []
        self.resumed_complete_history: list[bool] = []

    def execute(self, request: ChildTurnRequest) -> ChildTurnOutcome:
        if request.parent_agent_id is not None:
            self.child_requests.append(request)
            return ChildTurnOutcome(status="completed", result="child done")
        first_parent_call = self.parent_calls == 0
        self.parent_calls += 1
        if first_parent_call and not self.resume_on_first:
            for index, task in enumerate(self.child_tasks):
                options = {
                    "turn_id": request.turn_id,
                    "task": task,
                }
                if self.idempotency_key is not None:
                    options["idempotency_key"] = (
                        f"{self.idempotency_key}:{index}"
                    )
                self.receipts.append(
                    self.delegation.dispatch_delegation(**options)
                )
            self.wait_document = self.delegation.begin_child_wait(
                parent_turn_id=request.turn_id,
                dispatches=self.receipts,
            )
            return ChildTurnOutcome(
                status="waiting", wait_ref=self.wait_document["wait_id"],
            )
        self.resumed_turn_id = request.turn_id
        self.resumed_results = self.delegation.ordered_child_results(
            request.turn_id,
        )
        current_wait = self.delegation.child_wait_document(request.turn_id)
        complete = True if current_wait is None else bool(current_wait["complete"])
        self.resumed_results_history.append(list(self.resumed_results))
        self.resumed_complete_history.append(complete)
        if not complete:
            # A single arriving result wakes the parent to process it, but the
            # full set is not ready yet: wait again for the remaining children.
            self.delegation.begin_child_wait(
                parent_turn_id=request.turn_id, dispatches=self.receipts,
            )
            return ChildTurnOutcome(
                status="waiting", wait_ref=current_wait["wait_id"],
            )
        return ChildTurnOutcome(status="completed", result="parent done")


class AsyncDispatchTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="koawa-async-dispatch-")
        self.addCleanup(temporary.cleanup)
        self.database = Path(temporary.name) / "async-dispatch.sqlite3"
        self.store = SqliteEventStore(self.database)
        self.clock = MutableClock(
            datetime(2026, 12, 20, 8, 0, tzinfo=timezone.utc)
        )
        self.limits = AgentBudgetLimits(
            max_depth=4, max_total_agents=16, max_concurrent_children=8,
        )
        self.control = AgentControlPlane(
            self.store, limits=self.limits, clock=self.clock, owner_id="operator-51",
        )
        self.runtime = ThreadRuntime(
            self.store, actor="async-dispatch", owner_id="operator-51",
        )
        self.thread = self.runtime.create_thread("async-dispatch-repo")
        self.turn = self.runtime.create_turn(
            self.thread.thread_id,
            "delegate asynchronously",
            expected_thread_version=self.thread.version,
        )

    # -- helpers -------------------------------------------------------

    def _delegation(self, *, executor=None, max_in_flight=1, runtime=None, control=None):
        delegation = ThreadDelegationRuntime(
            control or self.control,
            runtime or self.runtime,
            client=object(),
            provider="async-dispatch",
            model="async-dispatch-model",
            max_in_flight=max_in_flight,
            turn_executor=executor,
        )
        self.addCleanup(delegation.scheduler.close)
        return delegation

    def _root(self, delegation):
        return delegation._root_for_thread(self.thread.thread_id)

    def _parent_task(self, root) -> None:
        self.control.send_message(
            root.agent_id,
            from_agent_id=None,
            kind=MessageKind.TASK,
            body_ref="parent task",
            idempotency_key="parent-task-1",
        )

    def _events_of_type(self, event_type: str):
        return [
            event
            for event in self.store.read_all(after_position=0, limit=10_000)
            if event.event_type == event_type
        ]

    # -- 1. immediate receipt + replay ---------------------------------

    def test_dispatch_returns_queued_receipt_and_replay_reuses_message(self) -> None:
        executor = RecordingTurnExecutor()
        delegation = self._delegation(executor=executor)

        first = delegation.dispatch_delegation(
            turn_id=self.turn.turn_id,
            task="inspect src.py",
            idempotency_key="dispatch:fixed-1",
        )

        self.assertEqual("queued", first["child_state"])
        self.assertEqual("", first["result"])
        self.assertIsNotNone(first["message_id"])
        child_id = UUID(first["child_agent_id"])
        self.assertEqual(
            AgentState.CREATED,
            self.control.graph.load(child_id).state,
        )
        child_mailbox = self.control.mailbox.load(child_id)
        self.assertEqual(1, len(child_mailbox))
        self.assertEqual(MessageKind.TASK, child_mailbox[0].kind)
        self.assertEqual(MessageStatus.QUEUED, child_mailbox[0].status)
        # The immediate return did not execute the child turn.
        self.assertEqual([], executor.requests)

        # The synchronous wrapper can also stop after the enqueue receipt.
        immediate = delegation.run_delegation(
            turn_id=self.turn.turn_id,
            task="inspect second file",
            wait=False,
        )
        self.assertEqual("queued", immediate["child_state"])
        self.assertEqual([], executor.requests)

        # Replaying the same dispatch call reuses agent + message verbatim.
        replay = delegation.dispatch_delegation(
            turn_id=self.turn.turn_id,
            task="inspect src.py",
            idempotency_key="dispatch:fixed-1",
        )
        self.assertEqual(first["child_agent_id"], replay["child_agent_id"])
        self.assertEqual(first["message_id"], replay["message_id"])
        self.assertEqual("queued", replay["child_state"])
        self.assertEqual(1, len(self.control.mailbox.load(child_id)))
        agents = [
            event
            for event in self.store.read_all(after_position=0, limit=10_000)
            if event.event_type == "agent.spawned.v2"
            and event.stream_id.category == "agent"
            and str(event.payload.get("principal_id", "")).startswith("delegate-")
        ]
        # One child for the replayed dispatch + one for the immediate call.
        self.assertEqual(2, len(agents))

        completed = delegation.scheduler.run_turn(child_id)
        self.assertEqual("completed", completed.state)
        self.assertEqual(1, len(executor.requests))
        self.assertEqual(MessageStatus.ACKED, self.control.mailbox.load(child_id)[0].status)

        # Replay after completion still reuses the registered message and does
        # not execute the child a second time.
        after = delegation.dispatch_delegation(
            turn_id=self.turn.turn_id,
            task="inspect src.py",
            idempotency_key="dispatch:fixed-1",
        )
        self.assertEqual(first["message_id"], after["message_id"])
        self.assertEqual(1, len(executor.requests))
        self.assertEqual(1, len(self.control.mailbox.load(child_id)))

        # Reusing the key for a different dispatch is an identity conflict,
        # never a silently different task.
        with self.assertRaises(AgentError) as conflict:
            delegation.dispatch_delegation(
                turn_id=self.turn.turn_id,
                task="something else entirely",
                idempotency_key="dispatch:fixed-1",
            )
        self.assertEqual(
            "agent_spawn_idempotency_conflict", conflict.exception.code,
        )

    def test_tool_replay_key_is_stable_for_the_same_call_ref(self) -> None:
        class _RecordingDelegation:
            def __init__(self) -> None:
                self.calls: list[dict] = []

            def run_delegation(self, **kwargs):
                self.calls.append(kwargs)
                return {
                    "child_agent_id": str(uuid4()),
                    "child_state": "queued",
                    "message_id": str(uuid4()),
                    "result": "",
                }

        runtime = _RecordingDelegation()
        tool = DelegationTool(runtime)
        turn_id = uuid4()
        call_ref = ModelCallRef(uuid4(), "call-1")
        context = ToolExecutionContext(
            run_id=uuid4(),
            model_turn_id=call_ref.model_turn_id,
            model_round=1,
            call_ref=call_ref,
            turn_id=turn_id,
            turn_version=1,
        )
        tool(DelegationArguments(task="inspect"), context=context)
        tool(DelegationArguments(task="inspect"), context=context)
        other_ref = ModelCallRef(call_ref.model_turn_id, "call-2")
        tool(
            DelegationArguments(task="inspect"),
            context=ToolExecutionContext(
                run_id=context.run_id,
                model_turn_id=call_ref.model_turn_id,
                model_round=1,
                call_ref=other_ref,
                turn_id=turn_id,
                turn_version=1,
            ),
        )
        # A context without call_ref keeps the historical shape (no key kwarg).
        tool(
            DelegationArguments(task="inspect"),
            context=ToolExecutionContext(
                run_id=context.run_id,
                model_turn_id=uuid4(),
                model_round=1,
                call_ref=ModelCallRef(uuid4(), "call-1"),
                turn_id=turn_id,
                turn_version=1,
            ),
        )
        self.assertEqual(runtime.calls[0]["idempotency_key"], runtime.calls[1]["idempotency_key"])
        self.assertNotEqual(runtime.calls[0]["idempotency_key"], runtime.calls[2]["idempotency_key"])
        # The last call carries a different call_ref model turn id, so it is a
        # new key; a context with no call_ref attribute is checked separately.
        self.assertIn("idempotency_key", runtime.calls[3])

        from types import SimpleNamespace

        tool(
            DelegationArguments(task="inspect"),
            context=SimpleNamespace(turn_id=turn_id),
        )
        self.assertNotIn("idempotency_key", runtime.calls[4])

    # -- acceptance 1: parent waits, releases slot, child runs, resumes --

    def test_limited_slots_parent_waits_child_runs_parent_resumes_same_turn(self) -> None:
        executor = ParentDispatchExecutor(None)  # type: ignore[arg-type]
        delegation = self._delegation(executor=executor, max_in_flight=1)
        executor.delegation = delegation
        root, _root_run = self._root(delegation)
        self._parent_task(root)

        parent_waiting = delegation.scheduler.run_turn(root.agent_id)

        self.assertEqual("waiting", parent_waiting.state)
        self.assertTrue(parent_waiting.slot_held)
        parent_turn_id = parent_waiting.turn_id
        self.assertIsNotNone(parent_turn_id)
        parent_turn = self.runtime.get_turn(parent_turn_id)
        self.assertEqual(TurnStatus.PAUSED, parent_turn.status)
        # The single slot held by the parent was released after PAUSED.
        self.assertEqual(0, delegation.slots.in_flight)
        # Wait-set event precedes the durable PAUSED fact.
        registered = self._events_of_type(WAIT_REGISTERED)
        paused = self._events_of_type(TURN_PAUSED)
        self.assertEqual(1, len(registered))
        self.assertEqual(1, len(paused))
        self.assertLess(registered[0].global_position, paused[0].global_position)
        self.assertEqual("waiting_for_child", paused[0].payload["reason"])
        # The child TASK is enqueued but not executed yet.
        self.assertEqual(1, len(executor.receipts))
        receipt = executor.receipts[0]
        child_id = UUID(receipt["child_agent_id"])
        self.assertEqual(0, len(executor.child_requests))
        self.assertEqual(
            MessageStatus.QUEUED,
            self.control.mailbox.load(child_id)[0].status,
        )
        wait = delegation.child_wait_document(parent_turn_id)
        self.assertFalse(wait["complete"])
        self.assertEqual([], wait["results"])

        # With max_in_flight=1 the child can only run if the parent released
        # the slot; its completion immediately notifies and re-queues the
        # same parent Turn.
        child_result = delegation.scheduler.run_turn(child_id)
        self.assertEqual("completed", child_result.state)
        self.assertTrue(child_result.slot_held)
        self.assertEqual(1, len(executor.child_requests))
        self.assertEqual(1, delegation.slots.in_flight)
        resumed_turn = self.runtime.get_turn(parent_turn_id)
        self.assertEqual(TurnStatus.QUEUED, resumed_turn.status)
        self.assertEqual(parent_turn_id, resumed_turn.turn_id)
        wait = delegation.child_wait_document(parent_turn_id)
        self.assertTrue(wait["complete"])
        self.assertIsNotNone(wait["ready_at"])
        self.assertIsNotNone(wait["resumed_at"])
        self.assertEqual(1, len(wait["results"]))
        self.assertEqual("child done", wait["results"][0]["result"])
        self.assertEqual(str(child_id), wait["results"][0]["child_agent_id"])

        # The resumed parent continues the same Turn and sees the ordered result.
        parent_done = delegation.scheduler.run_turn(root.agent_id)
        self.assertEqual("completed", parent_done.state)
        self.assertEqual(parent_turn_id, parent_done.turn_id)
        self.assertEqual(2, executor.parent_calls)
        self.assertEqual(parent_turn_id, executor.resumed_turn_id)
        self.assertEqual(1, len(executor.resumed_results))
        self.assertEqual("child done", executor.resumed_results[0]["result"])
        self.assertEqual(0, delegation.slots.in_flight)
        self.assertEqual(
            TurnStatus.COMPLETED,
            self.runtime.get_turn(parent_turn_id).status,
        )
        self.assertEqual(
            MessageStatus.ACKED,
            self.control.mailbox.load(child_id)[0].status,
        )

    # -- 3 + 4: whole set, immediate notify, persisted-time ordering ----

    def test_parent_waits_for_whole_set_and_orders_results_by_delivery_time(self) -> None:
        executor = ParentDispatchExecutor(
            None,  # type: ignore[arg-type]
            child_tasks=("task-a", "task-b"),
        )
        delegation = self._delegation(executor=executor, max_in_flight=2)
        executor.delegation = delegation
        root, _root_run = self._root(delegation)
        self._parent_task(root)

        parent_waiting = delegation.scheduler.run_turn(root.agent_id)
        self.assertEqual("waiting", parent_waiting.state)
        parent_turn_id = parent_waiting.turn_id
        self.assertEqual(2, len(executor.receipts))
        child_a = UUID(executor.receipts[0]["child_agent_id"])
        child_b = UUID(executor.receipts[1]["child_agent_id"])
        # Re-registering the same set is idempotent (same wait epoch).
        again = delegation.begin_child_wait(
            parent_turn_id=parent_turn_id, dispatches=executor.receipts,
        )
        self.assertEqual(executor.wait_document["wait_id"], again["wait_id"])
        self.assertEqual(1, len(self._events_of_type(WAIT_REGISTERED)))

        # First child finishes: the parent is notified immediately and can
        # process A while B has not even run yet; the whole set is not complete.
        first = delegation.scheduler.run_turn(child_a)
        self.assertEqual("completed", first.state)
        self.assertEqual(
            TurnStatus.QUEUED, self.runtime.get_turn(parent_turn_id).status,
        )
        self.assertEqual(
            MessageStatus.QUEUED,
            self.control.mailbox.load(child_b)[0].status,
        )
        wait = delegation.child_wait_document(parent_turn_id)
        self.assertFalse(wait["complete"])
        self.assertIsNone(wait["ready_at"])
        self.assertEqual(1, len(wait["results"]))
        self.assertEqual(str(child_a), wait["results"][0]["child_agent_id"])
        self.assertEqual(0, len(self._events_of_type(WAIT_READY)))
        self.assertGreaterEqual(len(self._events_of_type(WAIT_RESUMED)), 1)

        # Parent processes A and waits again for the rest of the set.
        rewait = delegation.scheduler.run_turn(root.agent_id)
        self.assertEqual("waiting", rewait.state)
        self.assertEqual(parent_turn_id, rewait.turn_id)
        self.assertEqual(2, executor.parent_calls)
        self.assertEqual(False, executor.resumed_complete_history[-1])
        self.assertEqual(
            [str(child_a)],
            [entry["child_agent_id"] for entry in executor.resumed_results_history[-1]],
        )
        self.assertEqual(
            TurnStatus.PAUSED, self.runtime.get_turn(parent_turn_id).status,
        )
        self.assertEqual(0, delegation.slots.in_flight)

        # Second child finishes with an *earlier* persisted delivery time
        # (clock moved back): ordering follows the durable time, not sequence.
        self.clock.value -= timedelta(seconds=30)
        second = delegation.scheduler.run_turn(child_b)
        self.assertEqual("completed", second.state)
        self.assertEqual(
            TurnStatus.QUEUED, self.runtime.get_turn(parent_turn_id).status,
        )
        self.assertGreaterEqual(len(self._events_of_type(WAIT_READY)), 1)
        wait = delegation.child_wait_document(parent_turn_id)
        self.assertTrue(wait["complete"])
        ordered = [entry["child_agent_id"] for entry in wait["results"]]
        self.assertEqual([str(child_b), str(child_a)], ordered)
        self.assertGreater(
            wait["results"][0]["sequence"], wait["results"][1]["sequence"],
        )
        self.assertLess(
            wait["results"][0]["delivered_at"], wait["results"][1]["delivered_at"],
        )

        done = delegation.scheduler.run_turn(root.agent_id)
        self.assertEqual("completed", done.state)
        self.assertEqual(parent_turn_id, done.turn_id)
        self.assertEqual(3, executor.parent_calls)
        self.assertTrue(executor.resumed_complete_history[-1])
        self.assertEqual(
            [str(child_b), str(child_a)],
            [entry["child_agent_id"] for entry in executor.resumed_results],
        )

    # -- acceptance 2: crash after result recorded, before ACK ---------

    def test_recovery_after_result_recorded_only_acks_and_resumes_parent(self) -> None:
        # Phase 1: parent dispatches, persists its wait set, pauses and
        # releases its slot; child result is recorded but never ACKed.
        executor = ParentDispatchExecutor(None)  # type: ignore[arg-type]
        delegation = self._delegation(executor=executor, max_in_flight=1)
        executor.delegation = delegation
        root, _root_run = self._root(delegation)
        self._parent_task(root)

        parent_waiting = delegation.scheduler.run_turn(root.agent_id)
        self.assertEqual("waiting", parent_waiting.state)
        parent_turn_id = parent_waiting.turn_id
        receipt = executor.receipts[0]
        child_id = UUID(receipt["child_agent_id"])
        child_message_id = UUID(receipt["message_id"])
        child = self.control.graph.load(child_id)
        started = self.control.start_attempt(
            child_id, expected_version=child.version, lease_seconds=30,
        )
        delivered = self.control.deliver_message(
            child_id, child_message_id, run_id=started.run_id,
        )
        self.control.record_message_result(
            child_id,
            child_message_id,
            run_id=started.run_id,
            expected_delivery_attempt=delivered.delivery_attempt,
            outcome="persisted-before-crash",
        )
        delegation.scheduler.close()

        # Phase 2: fresh objects on the same ledger recover; no executor runs.
        store2 = SqliteEventStore(self.database)
        control2 = AgentControlPlane(
            store2, limits=self.limits, owner_id="operator-51",
        )
        runtime2 = ThreadRuntime(
            store2, actor="async-dispatch-fresh", owner_id="operator-51",
        )
        executor2 = ParentDispatchExecutor(
            None, resume_on_first=True,  # type: ignore[arg-type]
        )
        delegation2 = ThreadDelegationRuntime(
            control2,
            runtime2,
            client=object(),
            provider="async-dispatch",
            model="async-dispatch-model",
            max_in_flight=1,
            turn_executor=executor2,
        )
        self.addCleanup(delegation2.scheduler.close)
        delegation2 = delegation2
        executor2.delegation = delegation2

        reports = delegation2.recover_thread(self.thread.thread_id)

        self.assertEqual(1, len(reports))
        report = reports[0]
        self.assertEqual(str(child_id), str(report.agent_id))
        self.assertIn("ack_result_recorded", report.actions)
        self.assertEqual("completed", report.terminal_state)
        self.assertEqual((child_message_id,), report.acked_message_ids)
        # No child or parent execution happened during recovery.
        self.assertEqual([], executor2.child_requests)
        self.assertEqual(0, executor2.parent_calls)
        child_messages = control2.mailbox.load(child_id)
        self.assertEqual(MessageStatus.ACKED, child_messages[0].status)
        self.assertEqual(
            "persisted-before-crash", child_messages[0].result_summary,
        )
        self.assertEqual(
            AgentState.COMPLETED, control2.graph.load(child_id).state,
        )
        # The waiting parent was resumed (same Turn) by the notification path.
        parent_turn = runtime2.get_turn(parent_turn_id)
        self.assertEqual(TurnStatus.QUEUED, parent_turn.status)
        wait = delegation2.child_wait_document(parent_turn_id)
        self.assertTrue(wait["complete"])
        self.assertIsNotNone(wait["resumed_at"])
        self.assertEqual(1, len(wait["results"]))
        self.assertEqual(
            "persisted-before-crash", wait["results"][0]["result"],
        )
        parent_results = [
            message
            for message in control2.mailbox.load(root.agent_id)
            if message.kind is MessageKind.RESULT
        ]
        self.assertEqual(1, len(parent_results))

        # Running the child agent again is an ACK-only idle step; the parent
        # resumes the same Turn and sees the persisted result.
        child_idle = delegation2.scheduler.run_turn(child_id)
        self.assertEqual("idle", child_idle.state)
        self.assertEqual([], executor2.child_requests)
        resumed = delegation2.scheduler.run_turn(root.agent_id)
        self.assertEqual("completed", resumed.state)
        self.assertEqual(parent_turn_id, resumed.turn_id)
        self.assertEqual(1, executor2.parent_calls)
        self.assertEqual(parent_turn_id, executor2.resumed_turn_id)
        self.assertEqual(1, len(executor2.resumed_results))
        self.assertEqual(
            "persisted-before-crash", executor2.resumed_results[0]["result"],
        )

    # -- production path: tool -> Ledger -> TurnWorker -> app driver ----

    def test_production_tool_path_parks_parent_releases_slot_and_resumes_same_turn(self) -> None:
        from tests.test_lane_f_wiring import (
            _DelegatingModel,
            _config,
            _init_repo,
        )
        from koawa_agent_v2.control.models import TURN_RECOVERY_QUEUED
        from koawa_agent_v2.runtime.app import AppRuntime

        temporary = tempfile.TemporaryDirectory(prefix="koawa-async-prod-")
        self.addCleanup(temporary.cleanup)
        repo = Path(temporary.name) / "repo"
        repo.mkdir()
        _init_repo(repo)
        config = _config(repo, max_in_flight_turns=1)
        model = _DelegatingModel()
        app = AppRuntime(config, model_client=model)
        self.addCleanup(app.close)

        outcome = app.run("delegate the reading")

        # The model saw parent -> child rounds -> resumed parent, not a
        # second parent Turn.
        self.assertEqual(
            ["parent#1", "child#1", "child#2", "parent#2"], model.labels,
        )
        execution = app._execution_plane
        self.assertIsNotNone(execution)
        delegation = execution.delegation
        self.assertIsNotNone(delegation)
        self.assertEqual(0, delegation.slots.in_flight)
        parent_turn_id = UUID(outcome.payload["turn_id"])

        turn_events = execution.store.read_stream(
            __import__(
                "koawa_agent_v2.control.event_store", fromlist=["StreamId"],
            ).StreamId("turn", parent_turn_id),
        )
        types = [event.event_type for event in turn_events]
        self.assertIn(TURN_PAUSED, types)
        self.assertIn(TURN_RECOVERY_QUEUED, types)
        paused = next(event for event in turn_events if event.event_type == TURN_PAUSED)
        self.assertEqual("waiting_for_child", paused.payload["reason"])
        resumed = next(
            event for event in turn_events
            if event.event_type == TURN_RECOVERY_QUEUED
        )
        self.assertGreater(resumed.stream_version, paused.stream_version)
        # Exactly one parent Turn was created; resume reused it.
        self.assertEqual(1, types.count("turn.created.v1"))
        self.assertEqual(2, types.count("turn.started.v1"))

        all_events = execution.store.read_all(after_position=0, limit=10_000)
        wait_registered = next(
            event for event in all_events
            if event.event_type == WAIT_REGISTERED
        )
        self.assertLess(wait_registered.global_position, paused.global_position)
        # Child Turn started and completed strictly between parent pause and
        # parent resume: the parent slot must have been released for the child
        # under max_in_flight_turns=1.
        child_starts = [
            event for event in all_events
            if event.event_type == "turn.started.v1"
            and event.stream_id.aggregate_id != parent_turn_id
        ]
        self.assertEqual(1, len(child_starts))
        child_completed = [
            event for event in all_events
            if event.event_type == "turn.completed.v1"
            and event.stream_id.aggregate_id != parent_turn_id
        ]
        self.assertEqual(1, len(child_completed))
        self.assertLess(paused.global_position, child_starts[0].global_position)
        self.assertLess(child_completed[0].global_position, resumed.global_position)
        # Durable child handover result backs the resumed tool result.
        recorded = [
            event for event in all_events
            if event.event_type == "delegation.child-result-recorded.v1"
        ]
        self.assertEqual(1, len(recorded))

    def test_coding_child_replay_restores_patch_and_tests_from_durable_result(self) -> None:
        from types import SimpleNamespace
        from koawa_agent_v2.agents.scheduler import child_turn_id
        from koawa_agent_v2.runtime.child_results import record_child_result
        from koawa_agent_v2.runtime.child_workspace import ChildPatch
        from koawa_agent_v2.runtime.delegation import (
            ChildResult,
            _dispatch_key_from_context,
        )

        executor = RecordingTurnExecutor()
        delegation = self._delegation(executor=executor)
        call_ref = ModelCallRef(uuid4(), "call-coding-replay")
        context = ToolExecutionContext(
            run_id=uuid4(),
            model_turn_id=call_ref.model_turn_id,
            model_round=1,
            call_ref=call_ref,
            turn_id=self.turn.turn_id,
            turn_version=1,
            execution_id=uuid4(),
        )
        dispatch_key = _dispatch_key_from_context(context)
        self.assertIsNotNone(dispatch_key)
        receipt = delegation.dispatch_delegation(
            turn_id=self.turn.turn_id,
            task="fix in src.py",
            idempotency_key=dispatch_key,
        )
        child_id = UUID(receipt["child_agent_id"])
        message_id = UUID(receipt["message_id"])
        self.assertEqual("completed", delegation.scheduler.run_turn(child_id).state)
        patch = ChildPatch(
            document={"schema_version": 1, "changes": []},
            patch_json='{"schema_version":1,"changes":[]}',
            patch_sha256="1" * 64,
            changed_files=("src.py",),
            preview={"ok": True},
        )
        tests = SimpleNamespace(
            to_document=lambda: {
                "run_count": 2,
                "current_candidate_passed": True,
                "runs": [],
            }
        )
        record_child_result(
            self.control.event_store,
            turn_id=child_turn_id(message_id),
            child_agent_id=child_id,
            message_id=message_id,
            result=ChildResult(
                final_text="fixed src.py",
                status="completed",
                patch=patch,
                tests=tests,
            ),
        )

        # The resumed tool call replays the same dispatch call and must hand
        # back the persisted coding patch/evidence, not a read-only note.
        result = DelegationTool(delegation)(
            DelegationArguments(task="fix in src.py"), context=context,
        )
        self.assertFalse(result.is_error)
        payload = json.loads(result.content)
        self.assertEqual("completed", payload["child_state"])
        self.assertEqual("fixed src.py", payload["result"])
        self.assertEqual(["src.py"], payload["changed_files"])
        self.assertEqual(patch.patch_json, payload["patch_json"])
        self.assertEqual(patch.patch_sha256, payload["patch_sha256"])
        self.assertEqual(2, payload["tests"]["run_count"])
        self.assertIn("真实目录现在还没有任何变化", payload["note"])
        self.assertNotIn("只读调研", payload["note"])

    # -- rework: zero-write rejection, capacity retry, wait replay ------

    def test_rejected_dispatch_invalid_idempotency_key_writes_nothing(self) -> None:
        delegation = self._delegation(executor=RecordingTurnExecutor())
        before = self.store.read_all(after_position=0, limit=10_000)
        for index, bad_key in enumerate(("", "x" * 257)):
            with self.subTest(index=index):
                with self.assertRaises(AgentError) as raised:
                    delegation.dispatch_delegation(
                        turn_id=self.turn.turn_id,
                        task="inspect src.py",
                        idempotency_key=bad_key,
                    )
                self.assertEqual(
                    "invalid_message_idempotency", raised.exception.code,
                )
        after = self.store.read_all(after_position=0, limit=10_000)
        self.assertEqual(len(before), len(after))
        self.assertEqual(
            [],
            [event for event in after if event.stream_id.category == "agent"],
        )

    def _prepare_settled_child(self, delegation, receipt):
        child_id = UUID(receipt["child_agent_id"])
        child_message_id = UUID(receipt["message_id"])
        child = self.control.graph.load(child_id)
        started = self.control.start_attempt(
            child_id, expected_version=child.version, lease_seconds=30,
        )
        delivered = self.control.deliver_message(
            child_id, child_message_id, run_id=started.run_id,
        )
        self.control.record_message_result(
            child_id,
            child_message_id,
            run_id=started.run_id,
            expected_delivery_attempt=delivered.delivery_attempt,
            outcome="persisted result",
        )
        report = delegation.recovery.recover(child_id)
        self.assertIn("ack_result_recorded", report.actions)
        return child_id

    def test_slot_release_retries_paused_parent_with_ready_result(self) -> None:
        executor = ParentDispatchExecutor(None)  # type: ignore[arg-type]
        delegation = self._delegation(executor=executor, max_in_flight=1)
        executor.delegation = delegation
        root, _root_run = self._root(delegation)
        self._parent_task(root)
        parent_waiting = delegation.scheduler.run_turn(root.agent_id)
        self.assertEqual("waiting", parent_waiting.state)
        parent_turn_id = parent_waiting.turn_id
        child_id = self._prepare_settled_child(
            delegation, executor.receipts[0],
        )

        # An external Turn holds the only slot, so settlement cannot resume
        # the parent and it stays PAUSED with a ready result.
        external = delegation.slots.try_acquire("external-turn")
        self.assertIsNotNone(external)
        self.assertEqual((), delegation.notify_child_settled(child_id))
        self.assertEqual(
            TurnStatus.PAUSED, self.runtime.get_turn(parent_turn_id).status,
        )

        # Releasing that slot retries from the durable wait set and drives the
        # same parent Turn to completion with no further external call.
        self.assertTrue(delegation.slots.release("external-turn"))
        self.assertEqual(
            TurnStatus.COMPLETED,
            self.runtime.get_turn(parent_turn_id).status,
        )
        self.assertEqual(0, delegation.slots.in_flight)
        self.assertEqual((), delegation.slots.snapshot())
        self.assertEqual(2, executor.parent_calls)
        self.assertEqual(parent_turn_id, executor.resumed_turn_id)
        self.assertEqual(
            "persisted result", executor.resumed_results[0]["result"],
        )
        wait = delegation.child_wait_document(parent_turn_id)
        self.assertTrue(wait["complete"])
        self.assertIsNotNone(wait["ready_at"])
        self.assertIsNotNone(wait["resumed_at"])

    def test_restarted_runtime_finds_paused_parent_when_slot_released(self) -> None:
        executor = ParentDispatchExecutor(None)  # type: ignore[arg-type]
        delegation = self._delegation(executor=executor, max_in_flight=1)
        executor.delegation = delegation
        root, _root_run = self._root(delegation)
        self._parent_task(root)
        parent_waiting = delegation.scheduler.run_turn(root.agent_id)
        self.assertEqual("waiting", parent_waiting.state)
        parent_turn_id = parent_waiting.turn_id
        self._prepare_settled_child(delegation, executor.receipts[0])
        delegation.scheduler.close()

        store2 = SqliteEventStore(self.database)
        control2 = AgentControlPlane(
            store2, limits=self.limits, owner_id="operator-51",
        )
        runtime2 = ThreadRuntime(
            store2, actor="async-dispatch-restart", owner_id="operator-51",
        )
        executor2 = ParentDispatchExecutor(
            None, resume_on_first=True,  # type: ignore[arg-type]
        )
        delegation2 = ThreadDelegationRuntime(
            control2,
            runtime2,
            client=object(),
            provider="async-dispatch",
            model="async-dispatch-model",
            max_in_flight=1,
            turn_executor=executor2,
        )
        self.addCleanup(delegation2.scheduler.close)
        executor2.delegation = delegation2
        external = delegation2.slots.try_acquire("external-turn")
        self.assertIsNotNone(external)
        self.assertTrue(delegation2.slots.release("external-turn"))

        self.assertEqual(
            TurnStatus.COMPLETED, runtime2.get_turn(parent_turn_id).status,
        )
        self.assertEqual(0, delegation2.slots.in_flight)
        self.assertEqual(1, executor2.parent_calls)
        self.assertEqual(
            "persisted result", executor2.resumed_results[0]["result"],
        )

    def test_wait_set_subset_replay_does_not_open_new_epoch(self) -> None:
        delegation = self._delegation(executor=RecordingTurnExecutor())
        first = delegation.dispatch_delegation(
            turn_id=self.turn.turn_id, task="task-a",
        )
        second = delegation.dispatch_delegation(
            turn_id=self.turn.turn_id, task="task-b",
        )
        wait_a = delegation.begin_child_wait(
            parent_turn_id=self.turn.turn_id, dispatches=[first],
        )
        wait_ab = delegation.begin_child_wait(
            parent_turn_id=self.turn.turn_id, dispatches=[first, second],
        )
        self.assertNotEqual(wait_a["wait_id"], wait_ab["wait_id"])
        self.assertEqual(2, len(self._events_of_type(WAIT_REGISTERED)))

        replay_a = delegation.begin_child_wait(
            parent_turn_id=self.turn.turn_id, dispatches=[first],
        )
        replay_ab = delegation.begin_child_wait(
            parent_turn_id=self.turn.turn_id, dispatches=[first, second],
        )
        self.assertEqual(wait_ab["wait_id"], replay_a["wait_id"])
        self.assertEqual(wait_ab["wait_id"], replay_ab["wait_id"])
        self.assertEqual(2, len(self._events_of_type(WAIT_REGISTERED)))

        third = delegation.dispatch_delegation(
            turn_id=self.turn.turn_id, task="task-c",
        )
        wait_abc = delegation.begin_child_wait(
            parent_turn_id=self.turn.turn_id,
            dispatches=[first, second, third],
        )
        self.assertNotEqual(wait_ab["wait_id"], wait_abc["wait_id"])
        self.assertEqual(3, len(self._events_of_type(WAIT_REGISTERED)))

    def test_begin_child_wait_rejects_malformed_dispatches_stably(self) -> None:
        delegation = self._delegation(executor=RecordingTurnExecutor())
        dispatch = delegation.dispatch_delegation(
            turn_id=self.turn.turn_id, task="inspect",
        )
        cases = [
            [{}],
            [{"child_agent_id": dispatch["child_agent_id"]}],
            [{
                "child_agent_id": "not-a-uuid",
                "message_id": dispatch["message_id"],
            }],
            [[dispatch["child_agent_id"]]],
            [[dispatch["child_agent_id"], "bad-uuid"]],
            ["not-a-dispatch"],
            [None],
        ]
        for case in cases:
            with self.subTest(case=case):
                with self.assertRaises(AgentError) as raised:
                    delegation.begin_child_wait(
                        parent_turn_id=self.turn.turn_id, dispatches=case,
                    )
                self.assertEqual("delegation_wait_invalid", raised.exception.code)

    def test_begin_child_wait_groups_two_messages_for_one_child(self) -> None:
        delegation = self._delegation(executor=RecordingTurnExecutor())
        first = delegation.dispatch_delegation(
            turn_id=self.turn.turn_id, task="first message",
        )
        child_id = UUID(first["child_agent_id"])
        root = self.control.graph.load(child_id).parent_agent_id
        second = self.control.send_message(
            child_id,
            from_agent_id=root,
            kind=MessageKind.TASK,
            body_ref="second message",
            idempotency_key="second-task-message",
        )
        wait = delegation.begin_child_wait(
            parent_turn_id=self.turn.turn_id,
            dispatches=[
                first,
                {
                    "child_agent_id": first["child_agent_id"],
                    "message_id": str(second.message_id),
                },
            ],
        )
        self.assertEqual(2, len(wait["entries"]))
        links = [
            event
            for event in self.store.read_stream(
                StreamId("delegation-waiter", child_id),
            )
            if event.event_type == "delegation.waiter-linked.v1"
        ]
        self.assertEqual(2, len(links))
        self.assertEqual(
            (self.turn.turn_id,),
            delegation.waits.waiters_for_child(child_id),
        )

    def test_slot_refused_command_reports_explicit_deferred_state(self) -> None:
        from tests.test_lane_f_wiring import _DelegatingModel, _config, _init_repo
        from koawa_agent_v2.runtime.app import AppRuntime

        temporary = tempfile.TemporaryDirectory(prefix="koawa-async-slot-")
        self.addCleanup(temporary.cleanup)
        repo = Path(temporary.name) / "repo"
        repo.mkdir()
        _init_repo(repo)
        config = _config(repo, max_in_flight_turns=1)
        model = _DelegatingModel()
        app = AppRuntime(config, model_client=model)
        self.addCleanup(app.close)
        execution = app._ensure_execution_plane()
        delegation = execution.delegation
        lease = delegation.slots.try_acquire("external-turn")
        self.assertIsNotNone(lease)
        try:
            outcome = app.run("delegate the reading")
        finally:
            delegation.slots.release("external-turn")
        self.assertFalse(outcome.ok)
        self.assertEqual("turn_slot_unavailable", outcome.code)
        self.assertTrue(outcome.payload["deferred"])
        self.assertEqual("slot_unavailable", outcome.payload["reason"])
        self.assertEqual("queued", outcome.payload["status"])
        self.assertEqual([], model.labels)
        turn = execution.runtime.get_turn(UUID(outcome.payload["turn_id"]))
        self.assertEqual(TurnStatus.QUEUED, turn.status)


if __name__ == "__main__":
    unittest.main()
