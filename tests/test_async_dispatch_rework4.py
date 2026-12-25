"""#51 rework round 4 regressions: background driver failure wakeups and
showing a tracked waiting Turn after switching back to its thread."""

from __future__ import annotations

import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from koawa_agent_v2.agents.control import AgentBudgetLimits, AgentControlPlane
from koawa_agent_v2.control.models import TERMINAL_TURN_STATUSES, TurnStatus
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


def _first_thread_id(app):
    tid = None
    for event in app.assembled.store.read_all(after_position=0, limit=5000):
        if event.event_type == "turn.created.v1":
            tid = event.payload.get("thread_id")
    return tid


class Rework4BackgroundDriverExceptionTest(unittest.TestCase):
    def _fixture(self, *, max_in_flight: int = 2):
        temporary = tempfile.TemporaryDirectory(prefix="koawa-rework4-")
        self.addCleanup(temporary.cleanup)
        store = SqliteEventStore(Path(temporary.name) / "db.sqlite3")
        clock = MutableClock(datetime(2026, 12, 20, 8, 0, tzinfo=timezone.utc))
        limits = AgentBudgetLimits(
            max_depth=4, max_total_agents=16, max_concurrent_children=8,
        )
        control = AgentControlPlane(
            store, limits=limits, clock=clock, owner_id="operator-r4",
        )
        runtime = ThreadRuntime(store, actor="r4", owner_id="operator-r4")
        thread = runtime.create_thread("r4-repo")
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
        return store, runtime, parent_id, delegation, slots

    def test_pending_request_during_failing_driver_reruns_and_completes(self):
        store, runtime, parent_id, delegation, slots = self._prepare()
        original_run_turn = delegation.scheduler.run_turn
        entered = threading.Event()
        release_failure = threading.Event()
        calls = []

        def flaky_run_turn(agent_id):
            calls.append(agent_id)
            if len(calls) == 1:
                entered.set()
                self.assertTrue(release_failure.wait(10))
                raise RuntimeError("injected child turn failure")
            return original_run_turn(agent_id)

        delegation.scheduler.run_turn = flaky_run_turn
        try:
            self.assertTrue(slots.release("external-a"))
            self.assertTrue(entered.wait(10))
            # Release lands while the background driver is inside run_turn.
            self.assertTrue(slots.release("external-b"))
            self.assertIn(parent_id, delegation._parent_redrive)
            release_failure.set()
            self.assertTrue(delegation.wait_for_continuations(timeout=10))
        finally:
            release_failure.set()
            delegation.scheduler.run_turn = original_run_turn

        self.assertGreaterEqual(len(calls), 2)
        self.assertEqual(
            TurnStatus.COMPLETED, runtime.get_turn(parent_id).status,
        )
        self.assertEqual(0, slots.in_flight)
        self.assertEqual({}, delegation._parent_drivers)
        self.assertEqual(set(), delegation._parent_redrive)

    def test_persistent_driver_failure_does_not_leave_parent_parked(self):
        store, runtime, parent_id, delegation, slots = self._prepare()
        original_run_turn = delegation.scheduler.run_turn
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
            self.assertIn(parent_id, delegation._parent_redrive)
            fail_now.set()
            self.assertTrue(delegation.wait_for_continuations(timeout=10))
        finally:
            fail_now.set()
            delegation.scheduler.run_turn = original_run_turn

        self.assertGreaterEqual(calls["n"], 2)
        after = runtime.get_turn(parent_id)
        self.assertIn(after.status, TERMINAL_TURN_STATUSES)
        self.assertEqual(0, slots.in_flight)
        self.assertEqual({}, delegation._parent_drivers)
        self.assertEqual(set(), delegation._parent_redrive)
        self.assertNotIn(
            parent_id, delegation._waiting_parents or set(),
        )


class Rework4CliPendingSwitchTest(unittest.TestCase):
    def test_pending_turn_prints_after_switch_back_without_duplicate_history(self):
        temporary = tempfile.TemporaryDirectory(prefix="koawa-r4-switch-")
        self.addCleanup(temporary.cleanup)
        repo = Path(temporary.name) / "repo"
        repo.mkdir()
        _init_repo(repo)
        config = _config(repo, max_in_flight_turns=2)
        model = _DelegatingModel()
        app = AppRuntime(config, model_client=model)
        self.addCleanup(app.close)
        other = app.assembled.runtime.create_thread("other-repo")
        execution = app._ensure_execution_plane()
        delegation = execution.delegation
        scheduler = delegation.scheduler
        slots = delegation.slots
        self.assertIsNotNone(slots.try_acquire("external-a"))
        original_run_ready = scheduler.run_ready

        def run_ready(agent_id):
            slots.try_acquire("external-b")
            return original_run_ready(agent_id)

        scheduler.run_ready = run_ready

        def release_and_status():
            scheduler.run_ready = original_run_ready
            self.assertTrue(slots.release("external-b"))
            self.assertTrue(slots.release("external-a"))
            self.assertTrue(delegation.wait_for_continuations(timeout=15))
            return "/status"

        thread_a = {"id": None}

        def switch_other():
            thread_a["id"] = _first_thread_id(app)
            return f"/thread {other.thread_id}"

        def switch_back():
            return f"/thread {thread_a['id']}"

        code, text = _interactive(
            app,
            [
                "delegate the reading",
                switch_other,
                release_and_status,
                switch_back,
                "/history",
                "/exit",
            ],
        )
        self.assertEqual(0, code)
        self.assertIn("[resumed turn", text)
        self.assertIn("agent> done", text)
        self.assertIn('"turns": 1', text)


if __name__ == "__main__":
    unittest.main()
