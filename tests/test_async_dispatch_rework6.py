"""#51 rework round 6 regression: a slot release landing at cancel_turn entry
must fence the failing driver's cancel instead of cancelling the parent that
the new advance driver now owns."""

from __future__ import annotations

import tempfile
import threading
import unittest
from datetime import datetime, timezone
from pathlib import Path

from koawa_agent_v2.agents.control import AgentBudgetLimits, AgentControlPlane
from koawa_agent_v2.agents.turn_wait import WAIT_ADVANCE
from koawa_agent_v2.control.models import TurnStatus
from koawa_agent_v2.control.runtime import ThreadRuntime
from koawa_agent_v2.control.sqlite_store import SqliteEventStore
from koawa_agent_v2.runtime.delegation import ThreadDelegationRuntime
from tests.test_async_dispatch import MutableClock, RecordingTurnExecutor


class Rework6CancelWindowTest(unittest.TestCase):
    def _prepare(self):
        temporary = tempfile.TemporaryDirectory(prefix="koawa-r6-cancel-")
        self.addCleanup(temporary.cleanup)
        store = SqliteEventStore(Path(temporary.name) / "db.sqlite3")
        clock = MutableClock(datetime(2026, 12, 20, 8, 0, tzinfo=timezone.utc))
        limits = AgentBudgetLimits(
            max_depth=4, max_total_agents=16, max_concurrent_children=8,
        )
        control = AgentControlPlane(
            store, limits=limits, clock=clock, owner_id="operator-r6",
        )
        runtime = ThreadRuntime(store, actor="r6", owner_id="operator-r6")
        thread = runtime.create_thread("r6-repo")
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

    def test_late_release_at_cancel_entry_does_not_cancel_parent(self):
        store, runtime, parent_id, delegation, slots = self._prepare()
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
        original_cancel = runtime.cancel_turn
        state = {"injected": False, "new_driver": False}

        def hooked_cancel(turn_id, reason, **kwargs):
            if (
                not state["injected"]
                and driver_a
                and threading.current_thread() is driver_a[0]
                and turn_id == parent_id
            ):
                # The failing driver has passed both takeover rechecks and is
                # inside cancel_turn; a release now signs up a new driver.
                state["injected"] = True
                self.assertTrue(slots.release("external-b"))
                self.assertTrue(
                    second_entered.wait(10), "new driver never entered run_turn",
                )
                holder = delegation._parent_drivers.get(parent_id)
                state["new_driver"] = (
                    holder is not None and holder is not driver_a[0]
                )
                threading.Timer(0.3, allow_second.set).start()
            return original_cancel(turn_id, reason, **kwargs)

        runtime.cancel_turn = hooked_cancel
        try:
            self.assertTrue(slots.release("external-a"))
            self.assertTrue(delegation.wait_for_continuations(timeout=15))
        finally:
            allow_second.set()
            delegation.scheduler.run_turn = original_run_turn
            runtime.cancel_turn = original_cancel

        after = runtime.get_turn(parent_id)
        self.assertTrue(state["injected"])
        self.assertTrue(state["new_driver"])
        self.assertGreaterEqual(calls["n"], 2)
        self.assertEqual(TurnStatus.COMPLETED, after.status)
        self.assertEqual(0, slots.in_flight)
        self.assertEqual({}, delegation._parent_drivers)
        self.assertEqual(set(), delegation._parent_redrive)
        events = store.read_all(after_position=0, limit=10_000)
        self.assertTrue(
            any(event.event_type == WAIT_ADVANCE for event in events)
        )


if __name__ == "__main__":
    unittest.main()
