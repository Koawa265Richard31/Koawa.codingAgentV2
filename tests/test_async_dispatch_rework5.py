"""#51 rework round 5 regressions: resumed Turns loaded from a previous
process and a failing driver racing a new driver over the same parent."""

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


class Rework5CliParkedTurnTest(unittest.TestCase):
    def test_parked_turn_from_previous_process_prints_once_resumed(self):
        temporary = tempfile.TemporaryDirectory(prefix="koawa-r5-parked-")
        self.addCleanup(temporary.cleanup)
        repo = Path(temporary.name) / "repo"
        repo.mkdir()
        _init_repo(repo)
        config = _config(repo, max_in_flight_turns=2)

        app1 = AppRuntime(config, model_client=_DelegatingModel())
        execution1 = app1._ensure_execution_plane()
        delegation1 = execution1.delegation
        scheduler1 = delegation1.scheduler
        slots1 = delegation1.slots
        self.assertIsNotNone(slots1.try_acquire("external-a"))
        original_run_ready = scheduler1.run_ready

        def run_ready(agent_id):
            slots1.try_acquire("external-b")
            return original_run_ready(agent_id)

        scheduler1.run_ready = run_ready
        try:
            outcome = app1.run("delegate the reading")
        finally:
            scheduler1.run_ready = original_run_ready
            app1.close()
        self.assertFalse(outcome.ok)
        self.assertEqual("turn_waiting_for_child", outcome.code)
        parent_turn_id = outcome.payload["turn_id"]
        thread_id = outcome.payload["thread_id"]

        model2 = _DelegatingModel()
        app2 = AppRuntime(config, model_client=model2)
        self.addCleanup(app2.close)
        execution2 = app2._ensure_execution_plane()
        delegation2 = execution2.delegation
        slots2 = delegation2.slots

        def release_and_restore():
            self.assertIsNotNone(slots2.try_acquire("external-c"))
            self.assertTrue(slots2.release("external-c"))
            self.assertTrue(delegation2.wait_for_continuations(timeout=15))
            return "/status"

        code, text = _interactive(
            app2,
            [
                f"/thread {thread_id}",
                release_and_restore,
                "/history",
                "/exit",
            ],
        )
        self.assertEqual(0, code)
        self.assertIn("[resumed turn", text)
        self.assertIn(f"[resumed turn {parent_turn_id}: failed]", text)
        self.assertIn('"turns": 1', text)
        parent = execution2.runtime.get_turn(parent_turn_id)
        self.assertIn(parent.status, TERMINAL_TURN_STATUSES)


class Rework5DriverRaceTest(unittest.TestCase):
    def _fixture(self, *, max_in_flight: int = 2):
        temporary = tempfile.TemporaryDirectory(prefix="koawa-r5-race-")
        self.addCleanup(temporary.cleanup)
        store = SqliteEventStore(Path(temporary.name) / "db.sqlite3")
        clock = MutableClock(datetime(2026, 12, 20, 8, 0, tzinfo=timezone.utc))
        limits = AgentBudgetLimits(
            max_depth=4, max_total_agents=16, max_concurrent_children=8,
        )
        control = AgentControlPlane(
            store, limits=limits, clock=clock, owner_id="operator-r5",
        )
        runtime = ThreadRuntime(store, actor="r5", owner_id="operator-r5")
        thread = runtime.create_thread("r5-repo")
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

    def test_release_during_terminalize_does_not_cancel_taken_over_parent(self):
        store, runtime, parent_id, delegation, slots = self._prepare()
        original_run_turn = delegation.scheduler.run_turn
        driver_a: list[threading.Thread] = []
        second_entered = threading.Event()
        calls = {"n": 0}

        def run_turn(agent_id):
            calls["n"] += 1
            if calls["n"] == 1:
                driver_a.append(threading.current_thread())
                raise RuntimeError("injected child turn failure")
            second_entered.set()
            return original_run_turn(agent_id)

        delegation.scheduler.run_turn = run_turn
        original_get_turn = runtime.get_turn
        state = {"injected": False, "new_driver": False}

        def hooked_get_turn(turn_id):
            if (
                not state["injected"]
                and driver_a
                and threading.current_thread() is driver_a[0]
                and turn_id == parent_id
            ):
                # The failing driver has left _parent_drivers and is about to
                # read the Turn for _terminalize_failed_parent.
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
                    target=release_from_other_thread, name="r5-releaser",
                )
                walker.start()
                self.assertTrue(released.wait(10))
                walker.join()
                if errors:
                    raise errors[0]
                self.assertTrue(second_entered.wait(10))
                holder = delegation._parent_drivers.get(parent_id)
                state["new_driver"] = holder is not None and holder is not driver_a[0]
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
        self.assertTrue(state["new_driver"])
        self.assertGreaterEqual(calls["n"], 2)
        self.assertEqual(TurnStatus.COMPLETED, after.status)
        self.assertEqual(0, slots.in_flight)
        self.assertEqual({}, delegation._parent_drivers)
        self.assertEqual(set(), delegation._parent_redrive)

    def test_cancel_failure_hands_parent_to_fresh_driver(self):
        store, runtime, parent_id, delegation, slots = self._prepare()
        original_run_turn = delegation.scheduler.run_turn
        calls = {"n": 0}

        def flaky_run_turn(agent_id):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("injected child turn failure")
            return original_run_turn(agent_id)

        original_cancel = runtime.cancel_turn

        def failing_cancel(turn_id, reason, **kwargs):
            if turn_id == parent_id and calls.get("cancel_failed") is None:
                calls["cancel_failed"] = True
                raise RuntimeError("injected concurrent version change")
            return original_cancel(turn_id, reason, **kwargs)

        delegation.scheduler.run_turn = flaky_run_turn
        runtime.cancel_turn = failing_cancel
        try:
            self.assertTrue(slots.release("external-a"))
            self.assertTrue(delegation.wait_for_continuations(timeout=15))
        finally:
            delegation.scheduler.run_turn = original_run_turn
            runtime.cancel_turn = original_cancel

        self.assertTrue(calls.get("cancel_failed"))
        self.assertGreaterEqual(calls["n"], 2)
        self.assertEqual(
            TurnStatus.COMPLETED, runtime.get_turn(parent_id).status,
        )
        self.assertTrue(slots.release("external-b"))
        self.assertEqual(0, slots.in_flight)
        self.assertEqual({}, delegation._parent_drivers)
        self.assertEqual(set(), delegation._parent_redrive)


if __name__ == "__main__":
    unittest.main()
