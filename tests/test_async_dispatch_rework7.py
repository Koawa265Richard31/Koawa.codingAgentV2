"""#51 rework round 7 regressions: failing-driver takeover races at wait-head
load and on command-thread takeover, mark-advance failure, /thread active Turn
settling during load, stream-preconditioned operator cancels and child cleanup
after a driver failure."""

from __future__ import annotations

import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path
from unittest.mock import patch
from uuid import UUID, uuid4

from koawa_agent_v2.agents.control import AgentBudgetLimits, AgentControlPlane
from koawa_agent_v2.agents.graph import AgentState
from koawa_agent_v2.agents.messages import MessageStatus
from koawa_agent_v2.agents.turn_wait import WAIT_ADVANCE
from koawa_agent_v2.control.event_store import (
    EventMetadata,
    IdempotencyConflict,
    NewEvent,
    StreamId,
    StreamPrecondition,
    StreamWrite,
    WrongExpectedVersion,
)
from koawa_agent_v2.control.models import TERMINAL_TURN_STATUSES, TurnStatus
from koawa_agent_v2.control.run_effects import RunEffectIndex
from koawa_agent_v2.control.runtime import ThreadRuntime
from koawa_agent_v2.control.sqlite_store import SqliteEventStore
from koawa_agent_v2.runtime.app import AppRuntime
from koawa_agent_v2.runtime.cli import _ThinkingDisplay, _interactive_main
from koawa_agent_v2.runtime.delegation import ThreadDelegationRuntime
from tests.test_async_dispatch import MutableClock, RecordingTurnExecutor
from tests.test_lane_f_wiring import _DelegatingModel, _config, _init_repo


def _interactive(app, commands):
    items = list(commands)

    def reply(prompt=""):
        item = items.pop(0)
        return item() if callable(item) else item

    output = StringIO()
    with patch("builtins.input", side_effect=reply), redirect_stdout(output):
        code = _interactive_main(app, thinking=_ThinkingDisplay())
    return code, output.getvalue()


class Rework7DriverTakeoverTest(unittest.TestCase):
    def _fixture(self, *, max_in_flight: int = 2):
        temporary = tempfile.TemporaryDirectory(prefix="koawa-r7-race-")
        self.addCleanup(temporary.cleanup)
        store = SqliteEventStore(Path(temporary.name) / "db.sqlite3")
        clock = MutableClock(datetime(2026, 12, 20, 8, 0, tzinfo=timezone.utc))
        limits = AgentBudgetLimits(
            max_depth=4, max_total_agents=16, max_concurrent_children=8,
        )
        control = AgentControlPlane(
            store, limits=limits, clock=clock, owner_id="operator-r7",
        )
        runtime = ThreadRuntime(store, actor="r7", owner_id="operator-r7")
        thread = runtime.create_thread("r7-repo")
        turn = runtime.create_turn(
            thread.thread_id, "delegate", expected_thread_version=thread.version,
        )
        delegation = ThreadDelegationRuntime(
            control, runtime, client=object(), provider="p", model="m",
            max_in_flight=max_in_flight, turn_executor=RecordingTurnExecutor(),
        )
        self.addCleanup(delegation.close)
        self.addCleanup(delegation.scheduler.close)
        return store, control, runtime, turn, delegation

    def _prepare(self):
        store, control, runtime, turn, delegation = self._fixture()
        parent_id = turn.turn_id
        slots = delegation.slots
        receipt = delegation.dispatch_delegation(
            turn_id=parent_id, task="child",
        )
        child_id = UUID(receipt["child_agent_id"])
        delegation.begin_child_wait(
            parent_turn_id=parent_id, dispatches=[receipt],
        )
        current = runtime.get_turn(parent_id)
        runtime.pause_turn(current.turn_id, current.version, "waiting_for_child")
        self.assertIsNotNone(slots.try_acquire("external-a"))
        self.assertIsNotNone(slots.try_acquire("external-b"))

        def parent_executor(turn_id):
            latest = runtime.get_turn(turn_id)
            if latest.status is TurnStatus.QUEUED:
                started = runtime.start_turn(turn_id, latest.version)
                runtime.complete_turn(
                    turn_id, "parent done",
                    expected_version=started.version,
                    run_id=started.current_run_id,
                )
            delegation.scheduler.release_turn_slot(turn_id)

        delegation.register_parent_executor(parent_executor)
        return store, control, runtime, parent_id, delegation, slots, child_id

    def test_release_at_wait_head_load_does_not_cancel_taken_over_parent(self):
        (
            store, control, runtime, parent_id, delegation, slots, child_id,
        ) = self._prepare()
        original_run_turn = delegation.scheduler.run_turn
        driver_a: list[threading.Thread] = []
        second_entered = threading.Event()
        allow_second = threading.Event()
        calls = {"n": 0}

        def run_turn(agent_id):
            calls["n"] += 1
            if calls["n"] == 1:
                driver_a.append(threading.current_thread())
                raise RuntimeError("injected child turn failure")
            second_entered.set()
            allow_second.wait(10)
            return original_run_turn(agent_id)

        delegation.scheduler.run_turn = run_turn
        original_load_latest = delegation.waits.load_latest
        state = {"injected": False, "new_driver": False}

        def hooked_load_latest(tid):
            if (
                not state["injected"]
                and driver_a
                and threading.current_thread() is driver_a[0]
                and UUID(str(tid)) == parent_id
            ):
                # The failing driver is about to read the wait head that feeds
                # its cancel precondition; a release now signs up a new driver.
                state["injected"] = True
                released = threading.Event()
                errors = []

                def release_from_other_thread():
                    try:
                        self.assertTrue(slots.release("external-b"))
                    except BaseException as exc:  # noqa: BLE001
                        errors.append(exc)
                    finally:
                        released.set()

                walker = threading.Thread(
                    target=release_from_other_thread, name="r7-releaser",
                )
                walker.start()
                self.assertTrue(released.wait(10))
                walker.join()
                if errors:
                    raise errors[0]
                self.assertTrue(second_entered.wait(10))
                holder = delegation._parent_drivers.get(parent_id)
                state["new_driver"] = (
                    holder is not None and holder is not driver_a[0]
                )
                threading.Timer(0.2, allow_second.set).start()
            return original_load_latest(tid)

        delegation.waits.load_latest = hooked_load_latest
        try:
            self.assertTrue(slots.release("external-a"))
            self.assertTrue(delegation.wait_for_continuations(timeout=15))
        finally:
            allow_second.set()
            delegation.scheduler.run_turn = original_run_turn
            delegation.waits.load_latest = original_load_latest

        after = runtime.get_turn(parent_id)
        self.assertTrue(state["injected"])
        self.assertTrue(state["new_driver"])
        self.assertGreaterEqual(calls["n"], 2)
        self.assertEqual(TurnStatus.COMPLETED, after.status)
        self.assertEqual(
            AgentState.COMPLETED, control.graph.load(child_id).state,
        )
        self.assertEqual(0, slots.in_flight)
        self.assertEqual({}, delegation._parent_drivers)
        self.assertEqual(set(), delegation._parent_redrive)
        events = store.read_all(after_position=0, limit=10_000)
        self.assertTrue(any(event.event_type == WAIT_ADVANCE for event in events))

    def test_command_thread_takeover_does_not_get_cancelled(self):
        (
            store, control, runtime, parent_id, delegation, slots, child_id,
        ) = self._prepare()
        original_run_turn = delegation.scheduler.run_turn
        driver_a: list[threading.Thread] = []
        second_entered = threading.Event()
        allow_second = threading.Event()
        calls = {"n": 0}

        def run_turn(agent_id):
            calls["n"] += 1
            if calls["n"] == 1:
                driver_a.append(threading.current_thread())
                raise RuntimeError("injected child turn failure")
            second_entered.set()
            allow_second.wait(10)
            return original_run_turn(agent_id)

        delegation.scheduler.run_turn = run_turn
        original_load_latest = delegation.waits.load_latest
        state = {
            "injected": False,
            "command_driver": False,
            "advance_errors": [],
            "walker": None,
        }

        def hooked_load_latest(tid):
            if (
                not state["injected"]
                and driver_a
                and threading.current_thread() is driver_a[0]
                and UUID(str(tid)) == parent_id
            ):
                state["injected"] = True

                def advance_from_command_thread():
                    try:
                        delegation.advance_waiting_parent(parent_id)
                    except BaseException as exc:  # noqa: BLE001
                        state["advance_errors"].append(repr(exc))

                walker = threading.Thread(
                    target=advance_from_command_thread, name="r7-cmd-advance",
                )
                walker.start()
                state["walker"] = walker
                self.assertTrue(second_entered.wait(10))
                holder = delegation._parent_drivers.get(parent_id)
                state["command_driver"] = (
                    holder is not None and holder is not driver_a[0]
                )
                threading.Timer(0.2, allow_second.set).start()
            return original_load_latest(tid)

        delegation.waits.load_latest = hooked_load_latest
        try:
            self.assertTrue(slots.release("external-a"))
            self.assertTrue(delegation.wait_for_continuations(timeout=15))
        finally:
            allow_second.set()
            delegation.scheduler.run_turn = original_run_turn
            delegation.waits.load_latest = original_load_latest
        if state["walker"] is not None:
            state["walker"].join(10)
        self.assertTrue(slots.release("external-b"))

        after = runtime.get_turn(parent_id)
        self.assertTrue(state["injected"])
        self.assertTrue(state["command_driver"])
        self.assertEqual([], state["advance_errors"])
        self.assertGreaterEqual(calls["n"], 2)
        self.assertEqual(TurnStatus.COMPLETED, after.status)
        self.assertEqual(
            AgentState.COMPLETED, control.graph.load(child_id).state,
        )
        self.assertEqual(0, slots.in_flight)
        self.assertEqual({}, delegation._parent_drivers)
        self.assertEqual(set(), delegation._parent_redrive)
        events = store.read_all(after_position=0, limit=10_000)
        self.assertTrue(any(event.event_type == WAIT_ADVANCE for event in events))

    def test_mark_advance_failure_refuses_takeover_and_cancels_safely(self):
        (
            store, control, runtime, parent_id, delegation, slots, child_id,
        ) = self._prepare()
        original_run_turn = delegation.scheduler.run_turn
        driver_a: list[threading.Thread] = []
        calls = {"n": 0}

        def run_turn(agent_id):
            calls["n"] += 1
            if calls["n"] == 1:
                driver_a.append(threading.current_thread())
                raise RuntimeError("injected child turn failure")
            return original_run_turn(agent_id)

        original_mark_advance = delegation.waits.mark_advance
        marks = {"n": 0}

        def failing_mark_advance(turn_id):
            marks["n"] += 1
            if marks["n"] > 1:
                raise RuntimeError("injected advance signal failure")
            return original_mark_advance(turn_id)

        delegation.scheduler.run_turn = run_turn
        delegation.waits.mark_advance = failing_mark_advance
        original_get_turn = runtime.get_turn
        state = {"injected": False}

        def hooked_get_turn(turn_id):
            if (
                not state["injected"]
                and driver_a
                and threading.current_thread() is driver_a[0]
                and turn_id == parent_id
            ):
                state["injected"] = True
                released = threading.Event()
                errors = []

                def release_from_other_thread():
                    try:
                        self.assertTrue(slots.release("external-b"))
                    except BaseException as exc:  # noqa: BLE001
                        errors.append(exc)
                    finally:
                        released.set()

                walker = threading.Thread(
                    target=release_from_other_thread, name="r7-releaser",
                )
                walker.start()
                self.assertTrue(released.wait(10))
                walker.join()
                if errors:
                    raise errors[0]
            return original_get_turn(turn_id)

        runtime.get_turn = hooked_get_turn
        try:
            self.assertTrue(slots.release("external-a"))
            self.assertTrue(delegation.wait_for_continuations(timeout=15))
        finally:
            delegation.scheduler.run_turn = original_run_turn
            runtime.get_turn = original_get_turn

        after = runtime.get_turn(parent_id)
        self.assertTrue(state["injected"])
        self.assertEqual(TurnStatus.CANCELLED, after.status)
        self.assertEqual(1, calls["n"])
        self.assertNotEqual(
            AgentState.CREATED, control.graph.load(child_id).state,
        )
        self.assertIn(control.graph.load(child_id).state, (
            AgentState.CANCELLED, AgentState.FAILED,
        ))
        self.assertEqual(0, slots.in_flight)
        self.assertEqual({}, delegation._parent_drivers)
        self.assertEqual(set(), delegation._parent_redrive)
        self.assertFalse(
            any(
                message.status in (
                    MessageStatus.QUEUED, MessageStatus.DELIVERED,
                    MessageStatus.UNRESOLVED,
                )
                for message in control.mailbox.load(child_id)
            )
        )


class Rework7FailedDriverChildCleanupTest(unittest.TestCase):
    def test_driver_exception_cancel_closes_wait_children(self):
        temporary = tempfile.TemporaryDirectory(prefix="koawa-r7-cleanup-")
        self.addCleanup(temporary.cleanup)
        store = SqliteEventStore(Path(temporary.name) / "db.sqlite3")
        clock = MutableClock(datetime(2026, 12, 20, 8, 0, tzinfo=timezone.utc))
        limits = AgentBudgetLimits(
            max_depth=4, max_total_agents=16, max_concurrent_children=8,
        )
        control = AgentControlPlane(
            store, limits=limits, clock=clock, owner_id="operator-r7c",
        )
        runtime = ThreadRuntime(store, actor="r7c", owner_id="operator-r7c")
        thread = runtime.create_thread("r7c-repo")
        turn = runtime.create_turn(
            thread.thread_id, "delegate", expected_thread_version=thread.version,
        )
        delegation = ThreadDelegationRuntime(
            control, runtime, client=object(), provider="p", model="m",
            max_in_flight=2, turn_executor=RecordingTurnExecutor(),
        )
        self.addCleanup(delegation.close)
        self.addCleanup(delegation.scheduler.close)
        parent_id = turn.turn_id
        slots = delegation.slots
        receipt = delegation.dispatch_delegation(
            turn_id=parent_id, task="child",
        )
        child_id = UUID(receipt["child_agent_id"])
        delegation.begin_child_wait(
            parent_turn_id=parent_id, dispatches=[receipt],
        )
        current = runtime.get_turn(parent_id)
        runtime.pause_turn(current.turn_id, current.version, "waiting_for_child")
        self.assertIsNotNone(slots.try_acquire("external-a"))
        self.assertIsNotNone(slots.try_acquire("external-b"))

        entered = threading.Event()
        fail_now = threading.Event()
        calls = {"n": 0}

        def failing_run_turn(agent_id):
            calls["n"] += 1
            entered.set()
            fail_now.wait(10)
            raise RuntimeError("injected child turn failure")

        delegation.scheduler.run_turn = failing_run_turn
        try:
            self.assertTrue(slots.release("external-a"))
            self.assertTrue(entered.wait(10))
            self.assertTrue(slots.release("external-b"))
            fail_now.set()
            self.assertTrue(delegation.wait_for_continuations(timeout=15))
        finally:
            fail_now.set()
        self.assertGreaterEqual(calls["n"], 1)
        self.assertEqual(
            TurnStatus.CANCELLED, runtime.get_turn(parent_id).status,
        )
        child = control.graph.load(child_id)
        self.assertNotEqual(AgentState.CREATED, child.state)
        self.assertIn(
            child.state,
            (AgentState.CANCELLED, AgentState.FAILED),
        )
        self.assertFalse(
            any(
                message.status in (
                    MessageStatus.QUEUED, MessageStatus.DELIVERED,
                    MessageStatus.UNRESOLVED,
                )
                for message in control.mailbox.load(child_id)
            )
        )
        self.assertEqual(0, slots.in_flight)
        self.assertEqual({}, delegation._parent_drivers)
        self.assertEqual(set(), delegation._parent_redrive)


class Rework7CliActiveTurnRaceTest(unittest.TestCase):
    def test_active_turn_settling_during_thread_load_is_shown_once(self):
        temporary = tempfile.TemporaryDirectory(prefix="koawa-r7-active-")
        self.addCleanup(temporary.cleanup)
        repo = Path(temporary.name) / "repo"
        repo.mkdir()
        _init_repo(repo)
        config = _config(repo, max_in_flight_turns=2)
        model = _DelegatingModel()
        app1 = AppRuntime(config, model_client=model)
        execution = app1._ensure_execution_plane()
        delegation = execution.delegation
        scheduler = delegation.scheduler
        slots = delegation.slots
        self.assertIsNotNone(slots.try_acquire("external-a"))
        original_run_ready = scheduler.run_ready

        def run_ready(agent_id):
            slots.try_acquire("external-b")
            return original_run_ready(agent_id)

        scheduler.run_ready = run_ready
        try:
            outcome = app1.run("delegate the reading")
        finally:
            scheduler.run_ready = original_run_ready
            app1.close()
        self.assertFalse(outcome.ok)
        self.assertEqual("turn_waiting_for_child", outcome.code)
        parent_turn_id = outcome.payload["turn_id"]
        thread_id = outcome.payload["thread_id"]

        model2 = _DelegatingModel()
        app2 = AppRuntime(config, model_client=model2)
        self.addCleanup(app2.close)
        execution2 = app2._ensure_execution_plane()
        runtime2 = execution2.runtime
        original_get_thread = runtime2.get_thread
        calls = {"n": 0}

        def hooked_get_thread(tid):
            if str(tid) == str(thread_id):
                calls["n"] += 1
                if calls["n"] == 2:
                    # The CLI already read active_turn_id; the Turn settles
                    # with a final answer before from_thread reads it.
                    current = runtime2.get_turn(parent_turn_id)
                    queued = runtime2.request_resume(
                        current.turn_id, current.version,
                    )
                    started = runtime2.start_turn(queued.turn_id, queued.version)
                    runtime2.complete_turn(
                        parent_turn_id,
                        "final answer for the resumed race",
                        expected_version=started.version,
                        run_id=started.current_run_id,
                    )
            return original_get_thread(tid)

        runtime2.get_thread = hooked_get_thread
        try:
            code, text = _interactive(
                app2, [f"/thread {thread_id}", "/history", "/exit"],
            )
        finally:
            runtime2.get_thread = original_get_thread

        self.assertEqual(0, code)
        self.assertIn("[resumed turn", text)
        self.assertIn("agent> final answer for the resumed race", text)
        self.assertEqual(1, text.count("[resumed turn"))
        self.assertIn('"turns": 1', text)
        parent = runtime2.get_turn(parent_turn_id)
        self.assertIn(parent.status, TERMINAL_TURN_STATUSES)
        self.assertEqual(TurnStatus.COMPLETED, parent.status)


class Rework7OperatorTerminateFenceTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="koawa-r7-op-")
        self.addCleanup(temporary.cleanup)
        self.store = SqliteEventStore(Path(temporary.name) / "db.sqlite3")
        self.runtime = ThreadRuntime(
            self.store, actor="r7-op", owner_id="operator-r7-op",
        )

    def _running_turn(self):
        thread = self.runtime.create_thread("r7-op-repo")
        queued = self.runtime.create_turn(
            thread.thread_id,
            "work",
            expected_thread_version=thread.version,
        )
        running = self.runtime.start_turn(queued.turn_id, queued.version)
        self.assertIsNotNone(running.current_run_id)
        return running

    def _append_event(self, stream_id: StreamId, event_type: str) -> None:
        command_id = uuid4()
        event = NewEvent(
            uuid4(),
            event_type,
            1,
            datetime(2026, 12, 20, 8, 0, tzinfo=timezone.utc),
            {"probe": True},
            EventMetadata(
                command_id=command_id,
                correlation_id=uuid4(),
                actor="r7-op",
            ),
        )
        self.store.append_batch(
            (StreamWrite(stream_id, -1, (event,)),),
            idempotency_key=command_id,
            request_fingerprint="r7-op-probe",
        )

    def test_open_effect_pause_branch_enforces_stream_preconditions(self):
        running = self._running_turn()
        effect_stream = StreamId("tool-effect", uuid4())
        self._append_event(effect_stream, "tool.execution-started.v1")
        index = RunEffectIndex(self.store)
        link_command_id = uuid4()
        link = index.link_write(
            run_id=running.current_run_id,
            effect_kind="tool",
            effect_stream=effect_stream,
            identity_digest="a" * 64,
            first_version=0,
            command_id=link_command_id,
            actor="r7-op",
        )
        self.store.append_batch(
            (link,),
            idempotency_key=link_command_id,
            request_fingerprint="r7-op-effect-link",
        )
        gate = StreamId("probe-gate", uuid4())
        self._append_event(gate, "probe.gate.v1")
        mismatched = StreamPrecondition(gate, 5)

        with self.assertRaises(WrongExpectedVersion):
            self.runtime.cancel_turn(
                running.turn_id,
                "operator stop",
                expected_version=running.version,
                stream_preconditions=(mismatched,),
            )
        self.assertEqual(
            TurnStatus.RUNNING, self.runtime.get_turn(running.turn_id).status,
        )

        paused = self.runtime.cancel_turn(
            running.turn_id,
            "operator stop",
            expected_version=running.version,
            stream_preconditions=(StreamPrecondition(gate, 0),),
        )
        self.assertEqual(TurnStatus.PAUSED, paused.status)

    def test_idempotency_fingerprint_includes_stream_preconditions(self):
        running = self._running_turn()
        gate = StreamId("probe-gate", uuid4())
        self._append_event(gate, "probe.gate.v1")
        command_id = uuid4()

        with self.assertRaises(WrongExpectedVersion):
            self.runtime.cancel_turn(
                running.turn_id,
                "operator stop",
                expected_version=running.version,
                command_id=command_id,
                stream_preconditions=(StreamPrecondition(gate, 3),),
            )
        self.assertEqual(
            TurnStatus.RUNNING, self.runtime.get_turn(running.turn_id).status,
        )

        cancelled = self.runtime.cancel_turn(
            running.turn_id,
            "operator stop",
            expected_version=running.version,
            command_id=command_id,
            stream_preconditions=(StreamPrecondition(gate, 0),),
        )
        self.assertEqual(TurnStatus.CANCELLED, cancelled.status)

        replay = self.runtime.cancel_turn(
            running.turn_id,
            "operator stop",
            expected_version=running.version,
            command_id=command_id,
            stream_preconditions=(StreamPrecondition(gate, 0),),
        )
        self.assertEqual(TurnStatus.CANCELLED, replay.status)

        with self.assertRaises(IdempotencyConflict):
            self.runtime.cancel_turn(
                running.turn_id,
                "operator stop",
                expected_version=running.version,
                command_id=command_id,
                stream_preconditions=(StreamPrecondition(gate, 1),),
            )


class Rework7WaitingScanIsolationTest(unittest.TestCase):
    def test_one_parent_mark_failure_does_not_abort_release_scan(self):
        temporary = tempfile.TemporaryDirectory(prefix="koawa-r7-scan-")
        self.addCleanup(temporary.cleanup)
        store = SqliteEventStore(Path(temporary.name) / "db.sqlite3")
        clock = MutableClock(datetime(2026, 12, 20, 8, 0, tzinfo=timezone.utc))
        limits = AgentBudgetLimits(
            max_depth=4, max_total_agents=16, max_concurrent_children=8,
        )
        control = AgentControlPlane(
            store, limits=limits, clock=clock, owner_id="operator-r7s",
        )
        runtime = ThreadRuntime(store, actor="r7s", owner_id="operator-r7s")
        delegation = ThreadDelegationRuntime(
            control, runtime, client=object(), provider="p", model="m",
            max_in_flight=4, turn_executor=RecordingTurnExecutor(),
        )
        self.addCleanup(delegation.close)
        self.addCleanup(delegation.scheduler.close)
        slots = delegation.slots
        children: dict[UUID, UUID] = {}
        for index in range(2):
            thread = runtime.create_thread(f"r7s-repo-{index}")
            turn = runtime.create_turn(
                thread.thread_id,
                f"delegate-{index}",
                expected_thread_version=thread.version,
            )
            receipt = delegation.dispatch_delegation(
                turn_id=turn.turn_id, task=f"child-{index}",
            )
            children[turn.turn_id] = UUID(receipt["child_agent_id"])
            delegation.begin_child_wait(
                parent_turn_id=turn.turn_id, dispatches=[receipt],
            )
            current = runtime.get_turn(turn.turn_id)
            runtime.pause_turn(
                current.turn_id, current.version, "waiting_for_child",
            )
        self.assertIsNotNone(slots.try_acquire("external-a"))
        self.assertIsNotNone(slots.try_acquire("external-b"))

        order = delegation._waiting_parent_ids()
        self.assertEqual(2, len(order))
        failing_parent = order[0]
        passing_parent = order[1]
        original_mark = delegation.waits.mark_advance

        def failing_mark(turn_id):
            if UUID(str(turn_id)) == failing_parent:
                raise RuntimeError("injected mark failure for first parent")
            return original_mark(turn_id)

        delegation.waits.mark_advance = failing_mark
        try:
            self.assertTrue(slots.release("external-a"))
            self.assertTrue(delegation.wait_for_continuations(timeout=15))
            self.assertEqual(
                AgentState.CREATED,
                control.graph.load(children[failing_parent]).state,
            )
            self.assertEqual(
                AgentState.COMPLETED,
                control.graph.load(children[passing_parent]).state,
            )
            for parent_id in (failing_parent, passing_parent):
                self.assertEqual(
                    TurnStatus.PAUSED, runtime.get_turn(parent_id).status,
                )
                self.assertNotIn(parent_id, delegation._parent_drivers)
        finally:
            delegation.waits.mark_advance = original_mark
        self.assertTrue(slots.release("external-b"))
        self.assertTrue(delegation.wait_for_continuations(timeout=15))
        for child_id in children.values():
            self.assertEqual(
                AgentState.COMPLETED, control.graph.load(child_id).state,
            )
        self.assertEqual(0, slots.in_flight)
        self.assertEqual({}, delegation._parent_drivers)


if __name__ == "__main__":
    unittest.main()
