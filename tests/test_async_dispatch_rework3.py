"""#51 rework round 3 regressions: single advancer, handoff and CLI tracking."""

from __future__ import annotations

import linecache
import tempfile
import threading
import traceback
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path
from unittest.mock import patch
from uuid import UUID

from koawa_agent_v2.agents.control import AgentBudgetLimits, AgentControlPlane
from koawa_agent_v2.agents.graph import AgentState
from koawa_agent_v2.agents.turn_wait import WAIT_REGISTERED
from koawa_agent_v2.authorization.policy import Decision
from koawa_agent_v2.control.models import TERMINAL_TURN_STATUSES, TurnStatus
from koawa_agent_v2.control.runtime import ThreadRuntime
from koawa_agent_v2.control.sqlite_store import SqliteEventStore
from koawa_agent_v2.runtime.app import AppRuntime
from koawa_agent_v2.runtime.cli import _ThinkingDisplay, _interactive_main
from koawa_agent_v2.runtime.delegation import ThreadDelegationRuntime
from tests.test_async_dispatch import MutableClock, RecordingTurnExecutor
from tests.test_lane_f_wiring import _DelegatingModel, _TextModel, _config, _init_repo


def _interactive(app, commands):
    items = list(commands)

    def reply(prompt=""):
        item = items.pop(0)
        return item() if callable(item) else item

    output = StringIO()
    with patch("builtins.input", side_effect=reply), redirect_stdout(output):
        code = _interactive_main(app, thinking=_ThinkingDisplay())
    return code, output.getvalue()


class Rework3SerializedAdvanceTest(unittest.TestCase):
    def _runtime_fixture(self, *, max_in_flight: int = 2):
        temporary = tempfile.TemporaryDirectory(prefix="koawa-rework3-")
        self.addCleanup(temporary.cleanup)
        store = SqliteEventStore(Path(temporary.name) / "db.sqlite3")
        clock = MutableClock(datetime(2026, 12, 20, 8, 0, tzinfo=timezone.utc))
        limits = AgentBudgetLimits(
            max_depth=4, max_total_agents=16, max_concurrent_children=8,
        )
        control = AgentControlPlane(
            store, limits=limits, clock=clock, owner_id="operator-r3",
        )
        runtime = ThreadRuntime(store, actor="r3", owner_id="operator-r3")
        thread = runtime.create_thread("r3-repo")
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

    def _prepare_settled_child(self, control, delegation, receipt):
        child_id = UUID(receipt["child_agent_id"])
        child_message_id = UUID(receipt["message_id"])
        child = control.graph.load(child_id)
        started = control.start_attempt(
            child_id, expected_version=child.version, lease_seconds=30,
        )
        delivered = control.deliver_message(
            child_id, child_message_id, run_id=started.run_id,
        )
        control.record_message_result(
            child_id,
            child_message_id,
            run_id=started.run_id,
            expected_delivery_attempt=delivered.delivery_attempt,
            outcome="persisted result",
        )
        report = delegation.recovery.recover(child_id)
        self.assertIn("ack_result_recorded", report.actions)
        return child_id

    def test_release_scan_during_command_advance_does_not_run_same_child(self):
        temporary = tempfile.TemporaryDirectory(prefix="koawa-r3-cmd-")
        self.addCleanup(temporary.cleanup)
        repo = Path(temporary.name) / "repo"
        repo.mkdir()
        _init_repo(repo)
        config = _config(repo, max_in_flight_turns=2)
        model = _DelegatingModel()
        app = AppRuntime(config, model_client=model)
        self.addCleanup(app.close)
        execution = app._ensure_execution_plane()
        delegation = execution.delegation
        scheduler = delegation.scheduler
        slots = delegation.slots
        self.assertIsNotNone(slots.try_acquire("external-a"))

        child_started = threading.Event()
        release_child = threading.Event()
        ready_entered = threading.Event()
        allow_ready = threading.Event()
        child_requests = []
        executor = delegation.turn_executor
        original_execute = executor.execute

        def blocking_execute(request):
            if request.parent_agent_id is not None:
                child_requests.append(request)
                child_started.set()
                release_child.wait(10)
            return original_execute(request)

        executor.execute = blocking_execute
        original_run_ready = scheduler.run_ready

        def blocking_run_ready(agent_id):
            ready_entered.set()
            allow_ready.wait(10)
            return original_run_ready(agent_id)

        scheduler.run_ready = blocking_run_ready
        outcome_box = {}
        errors = []

        def command():
            try:
                outcome_box["outcome"] = app.run("delegate the reading")
            except BaseException as exc:  # noqa: BLE001 - surfaced below
                errors.append(exc)

        worker = threading.Thread(target=command, daemon=True)
        worker.start()
        try:
            self.assertTrue(ready_entered.wait(10))
            self.assertTrue(slots.release("external-a"))
            self.assertFalse(
                child_started.wait(0.3),
                "release scan started a background advance of the same child",
            )
            allow_ready.set()
            self.assertTrue(child_started.wait(10))
            release_child.set()
            worker.join(15)
        finally:
            release_child.set()
            allow_ready.set()
            worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertEqual([], errors)
        outcome = outcome_box["outcome"]
        parent_turn_id = UUID(outcome.payload["turn_id"])
        parent = execution.runtime.get_turn(parent_turn_id)
        self.assertIn(parent.status, TERMINAL_TURN_STATUSES)
        self.assertEqual(1, len(child_requests))
        child = delegation._control.graph.load(child_requests[0].child_agent_id)
        self.assertIn(child.state, (AgentState.COMPLETED, AgentState.FAILED))
        self.assertIn("parent#2", model.labels)
        self.assertEqual(0, slots.in_flight)

    def test_resume_during_active_continuation_hands_off_queued_parent(self):
        store, control, runtime, turn, delegation = self._runtime_fixture(
            max_in_flight=2,
        )
        parent_id = turn.turn_id
        slots = delegation.slots
        receipt = delegation.dispatch_delegation(
            turn_id=parent_id, task="child",
        )
        delegation.begin_child_wait(
            parent_turn_id=parent_id, dispatches=[receipt],
        )
        current = runtime.get_turn(parent_id)
        runtime.pause_turn(current.turn_id, current.version, "waiting_for_child")
        self._prepare_settled_child(control, delegation, receipt)

        calls = []
        parked = threading.Event()
        finish = threading.Event()
        block_resume = {"value": False}
        original_resume = delegation.scheduler.resume_turn

        def gated_resume(turn_id):
            if turn_id == parent_id and block_resume["value"]:
                return None
            return original_resume(turn_id)

        delegation.scheduler.resume_turn = gated_resume
        self.addCleanup(
            lambda: setattr(
                delegation.scheduler, "resume_turn", original_resume,
            )
        )

        def parent_executor(turn_id):
            calls.append(turn_id)
            if len(calls) == 1:
                # Re-park the parent while this continuation is active.  The
                # own slot release scans the wait set but capacity is refused
                # by the gate, keeping the parent PAUSED for the real release.
                delegation.begin_child_wait(
                    parent_turn_id=turn_id, dispatches=[receipt],
                )
                latest = runtime.get_turn(turn_id)
                runtime.pause_turn(
                    turn_id, latest.version, "waiting_for_child",
                )
                block_resume["value"] = True
                try:
                    delegation.scheduler.release_turn_slot(turn_id)
                finally:
                    block_resume["value"] = False
                parked.set()
                self.assertTrue(finish.wait(10))
                return
            latest = runtime.get_turn(turn_id)
            self.assertEqual(TurnStatus.QUEUED, latest.status)
            started = runtime.start_turn(turn_id, latest.version)
            completed = runtime.complete_turn(
                turn_id, "parent done",
                expected_version=started.version,
                run_id=started.current_run_id,
            )
            self.assertEqual(TurnStatus.COMPLETED, completed.status)
            delegation.scheduler.release_turn_slot(turn_id)

        delegation.register_parent_executor(parent_executor)
        self.assertIsNotNone(slots.try_acquire("external-a"))
        self.assertIsNotNone(slots.try_acquire("external-b"))
        # Full capacity: settlement marks the wait ready but cannot resume yet.
        self.assertEqual((), delegation.notify_child_settled(
            UUID(receipt["child_agent_id"]),
        ))
        self.assertTrue(slots.release("external-a"))
        try:
            self.assertTrue(parked.wait(10))
            self.assertEqual(1, len(calls))
            self.assertEqual(
                TurnStatus.PAUSED, runtime.get_turn(parent_id).status,
            )
            self.assertTrue(slots.release("external-b"))
            self.assertEqual(
                TurnStatus.QUEUED, runtime.get_turn(parent_id).status,
            )
            self.assertEqual(1, len(calls))
            finish.set()
            self.assertTrue(delegation.wait_for_continuations(timeout=10))
        finally:
            finish.set()
        self.assertEqual([parent_id, parent_id], calls)
        self.assertEqual(
            TurnStatus.COMPLETED, runtime.get_turn(parent_id).status,
        )
        self.assertEqual(0, slots.in_flight)
        events = store.read_all(after_position=0, limit=10_000)
        self.assertTrue(
            any(event.event_type == WAIT_REGISTERED for event in events)
        )

    def test_pending_redrive_at_driver_exit_hands_off(self):
        store, control, runtime, turn, delegation = self._runtime_fixture(
            max_in_flight=2,
        )
        parent_id = turn.turn_id
        slots = delegation.slots
        receipt = delegation.dispatch_delegation(
            turn_id=parent_id, task="child",
        )
        delegation.begin_child_wait(
            parent_turn_id=parent_id, dispatches=[receipt],
        )
        current = runtime.get_turn(parent_id)
        runtime.pause_turn(current.turn_id, current.version, "waiting_for_child")
        self._prepare_settled_child(control, delegation, receipt)

        calls = []
        parked = threading.Event()
        finish = threading.Event()
        trace_parked = threading.Event()
        release_trace = threading.Event()
        block_resume = {"value": False}
        original_resume = delegation.scheduler.resume_turn

        def gated_resume(turn_id):
            if turn_id == parent_id and block_resume["value"]:
                return None
            return original_resume(turn_id)

        delegation.scheduler.resume_turn = gated_resume
        self.addCleanup(
            lambda: setattr(
                delegation.scheduler, "resume_turn", original_resume,
            )
        )

        def parent_executor(turn_id):
            calls.append(turn_id)
            if len(calls) == 1:
                delegation.begin_child_wait(
                    parent_turn_id=turn_id, dispatches=[receipt],
                )
                latest = runtime.get_turn(turn_id)
                runtime.pause_turn(
                    turn_id, latest.version, "waiting_for_child",
                )
                block_resume["value"] = True
                try:
                    delegation.scheduler.release_turn_slot(turn_id)
                finally:
                    block_resume["value"] = False
                parked.set()
                self.assertTrue(finish.wait(10))
                return
            latest = runtime.get_turn(turn_id)
            self.assertEqual(TurnStatus.QUEUED, latest.status)
            started = runtime.start_turn(turn_id, latest.version)
            completed = runtime.complete_turn(
                turn_id, "parent done",
                expected_version=started.version,
                run_id=started.current_run_id,
            )
            self.assertEqual(TurnStatus.COMPLETED, completed.status)
            delegation.scheduler.release_turn_slot(turn_id)

        delegation.register_parent_executor(parent_executor)
        self.assertIsNotNone(slots.try_acquire("external-a"))
        self.assertIsNotNone(slots.try_acquire("external-b"))
        self.assertEqual((), delegation.notify_child_settled(
            UUID(receipt["child_agent_id"]),
        ))

        trace_state = {"blocked": False}

        def local_trace(frame, event, arg):
            if (
                event == "line"
                and frame.f_locals.get("passes") == 1
                and frame.f_locals.get("redrive") is False
                and linecache.getline(
                    frame.f_code.co_filename, frame.f_lineno,
                ).strip() == "break"
                and not trace_state["blocked"]
            ):
                trace_state["blocked"] = True
                trace_parked.set()
                release_trace.wait(10)
            return local_trace

        def trace(frame, event, arg):
            if (
                event == "call"
                and frame.f_code.co_name == "target"
                and str(frame.f_code.co_filename).endswith("delegation.py")
            ):
                return local_trace
            return None

        threading.settrace(trace)
        try:
            self.assertTrue(slots.release("external-a"))
            self.assertTrue(parked.wait(10))
            self.assertEqual(1, len(calls))
            self.assertEqual(
                TurnStatus.PAUSED, runtime.get_turn(parent_id).status,
            )
            finish.set()
            self.assertTrue(trace_parked.wait(10))
            self.assertTrue(slots.release("external-b"))
            self.assertEqual(
                TurnStatus.QUEUED, runtime.get_turn(parent_id).status,
            )
            self.assertIn(parent_id, delegation._parent_drivers)
            self.assertIn(parent_id, delegation._parent_redrive)
            self.assertEqual(1, len(calls))
            release_trace.set()
            self.assertTrue(delegation.wait_for_continuations(timeout=10))
        finally:
            finish.set()
            release_trace.set()
            threading.settrace(None)
        self.assertEqual([parent_id, parent_id], calls)
        self.assertEqual(
            TurnStatus.COMPLETED, runtime.get_turn(parent_id).status,
        )
        self.assertEqual(0, slots.in_flight)
        self.assertEqual({}, delegation._parent_drivers)
        self.assertEqual(set(), delegation._parent_redrive)

    def test_advance_request_during_continue_driver_is_not_lost(self):
        store, control, runtime, turn, delegation = self._runtime_fixture(
            max_in_flight=2,
        )
        parent_id = turn.turn_id
        slots = delegation.slots
        receipt1 = delegation.dispatch_delegation(
            turn_id=parent_id, task="child1",
        )
        delegation.begin_child_wait(
            parent_turn_id=parent_id, dispatches=[receipt1],
        )
        current = runtime.get_turn(parent_id)
        runtime.pause_turn(current.turn_id, current.version, "waiting_for_child")
        self._prepare_settled_child(control, delegation, receipt1)
        self.assertIsNotNone(slots.try_acquire("external-a"))

        calls = []
        parked = threading.Event()
        go = threading.Event()
        receipt2_box = {}

        def parent_executor(turn_id):
            calls.append(turn_id)
            if len(calls) == 1:
                receipt2 = delegation.dispatch_delegation(
                    turn_id=turn_id, task="child2",
                )
                receipt2_box["receipt"] = receipt2
                delegation.begin_child_wait(
                    parent_turn_id=turn_id, dispatches=[receipt2],
                )
                latest = runtime.get_turn(turn_id)
                runtime.pause_turn(
                    turn_id, latest.version, "waiting_for_child",
                )
                parked.set()
                self.assertTrue(go.wait(10))
                return
            latest = runtime.get_turn(turn_id)
            self.assertEqual(TurnStatus.QUEUED, latest.status)
            started = runtime.start_turn(turn_id, latest.version)
            completed = runtime.complete_turn(
                turn_id, "parent done",
                expected_version=started.version,
                run_id=started.current_run_id,
            )
            self.assertEqual(TurnStatus.COMPLETED, completed.status)
            delegation.scheduler.release_turn_slot(turn_id)

        delegation.register_parent_executor(parent_executor)
        resumed = delegation.resume_waiting_parents(released_key="external-x")
        self.assertEqual((parent_id,), resumed)
        self.assertTrue(parked.wait(10))
        self.assertEqual(1, len(calls))
        driver = delegation._parent_drivers.get(parent_id)
        self.assertIn(driver, delegation._continuation_started)
        self.assertEqual(
            TurnStatus.PAUSED, runtime.get_turn(parent_id).status,
        )

        self.assertTrue(slots.release("external-a"))
        self.assertIn(parent_id, delegation._parent_redrive)
        self.assertEqual(
            TurnStatus.PAUSED, runtime.get_turn(parent_id).status,
        )
        go.set()
        self.assertTrue(delegation.wait_for_continuations(timeout=10))
        self.assertEqual([parent_id, parent_id], calls)
        self.assertEqual(
            TurnStatus.COMPLETED, runtime.get_turn(parent_id).status,
        )
        self.assertEqual(1, len(delegation.turn_executor.requests))
        self.assertEqual(
            UUID(receipt2_box["receipt"]["child_agent_id"]),
            delegation.turn_executor.requests[0].child_agent_id,
        )
        self.assertEqual(0, slots.in_flight)
        self.assertEqual({}, delegation._parent_drivers)
        self.assertEqual(set(), delegation._parent_redrive)


class Rework3CliTrackingTest(unittest.TestCase):
    def test_thread_switch_premarks_loaded_terminal_turns(self):
        temporary = tempfile.TemporaryDirectory(prefix="koawa-r3-switch-")
        self.addCleanup(temporary.cleanup)
        repo = Path(temporary.name) / "repo"
        repo.mkdir()
        _init_repo(repo)
        config = _config(repo, max_in_flight_turns=2)
        app = AppRuntime(config, model_client=_TextModel())
        self.addCleanup(app.close)
        first = app.chat("hello")
        thread_id = first.payload["thread_id"]
        code, text = _interactive(
            app,
            [f"/thread {thread_id}", "/history", "/exit"],
        )
        self.assertEqual(0, code)
        self.assertNotIn("[resumed turn", text)
        self.assertIn('"turns": 1', text)

    def test_waiting_turn_prints_once_and_never_waiting_turn_is_silent(self):
        temporary = tempfile.TemporaryDirectory(prefix="koawa-r3-cli-")
        self.addCleanup(temporary.cleanup)
        repo = Path(temporary.name) / "repo"
        repo.mkdir()
        _init_repo(repo)
        config = _config(repo, max_in_flight_turns=2)
        model = _DelegatingModel()
        app = AppRuntime(config, model_client=model)
        self.addCleanup(app.close)
        execution = app._ensure_execution_plane()
        delegation = execution.delegation
        scheduler = delegation.scheduler
        slots = delegation.slots
        self.assertIsNotNone(slots.try_acquire("external-a"))
        original_run_ready = scheduler.run_ready
        original_read_all = app.assembled.store.read_all
        prompt_scans = []

        def tracking_read_all(*args, **kwargs):
            if any(
                frame.name in ("show_resumed_turns", "_thread_turn_ids")
                for frame in traceback.extract_stack()
            ):
                prompt_scans.append(1)
            return original_read_all(*args, **kwargs)

        app.assembled.store.read_all = tracking_read_all

        def run_ready(agent_id):
            slots.try_acquire("external-b")
            return original_run_ready(agent_id)

        scheduler.run_ready = run_ready

        def release_and_status():
            scheduler.run_ready = original_run_ready
            self.assertTrue(slots.release("external-b"))
            self.assertTrue(slots.release("external-a"))
            self.assertTrue(delegation.wait_for_continuations(timeout=15))
            print("RELEASE-MARKER", flush=True)
            return "/status"

        commands = [
            "delegate the reading",
            "/status",
            release_and_status,
            "/status",
            "plain follow-up",
            "/exit",
        ]
        code, text = _interactive(app, commands)
        self.assertEqual(0, code)
        before, after = text.split("RELEASE-MARKER", 1)
        self.assertNotIn("[resumed turn", before)
        self.assertEqual(1, after.count("[resumed turn"))
        events = app.assembled.store.read_all(
            after_position=0, limit=10_000,
        )
        followed = [
            event
            for event in events
            if event.event_type == "turn.created.v1"
            and event.payload.get("user_input") == "plain follow-up"
        ]
        self.assertEqual(1, len(followed))
        normal_turn_id = followed[0].payload["turn_id"]
        self.assertNotIn(f"[resumed turn {normal_turn_id}", text)
        self.assertIn("agent> done", text)
        self.assertEqual([], prompt_scans)

    def test_waiting_for_approval_turn_is_shown_and_added_to_history(self):
        from tests.test_d16_interactive_session import (
            _ApprovalModel,
            _init_repo as _init_approval_repo,
            _runtime_config,
        )

        temporary = tempfile.TemporaryDirectory(prefix="koawa-r3-approval-")
        self.addCleanup(temporary.cleanup)
        repo = Path(temporary.name) / "repo"
        repo.mkdir()
        _init_approval_repo(repo)
        app = AppRuntime(
            _runtime_config(repo, patch_decision=Decision.ASK),
            model_client=_ApprovalModel(),
        )
        self.addCleanup(app.close)
        code, text = _interactive(
            app,
            ["please change the code", "y", "/history", "/exit"],
        )
        self.assertEqual(0, code)
        self.assertIn("[resumed turn", text)
        self.assertIn("approved and done", text)
        self.assertIn('"turns": 1', text)


if __name__ == "__main__":
    unittest.main()
