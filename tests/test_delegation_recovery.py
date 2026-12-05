"""#42：进程重启后，子回合恢复仍按线程找得到根 Agent。

``app.resume`` 续跑前会调用 ``recover_thread``。它此前只读委派运行时的进程内
缓存，重启后缓存为空，于是"不认识这个线程"被当成"没有子回合要恢复"。现在
根 Agent 按线程的会话根键从控制面读取。

两层用例：同一份账本上重新实例化（便宜、确定），以及真子进程两段式——前一个
进程做到"子回合结果已落盘、尚未 ACK"就退出，后一个进程只负责恢复。两个阶段
的代码只有一份，子进程直接导入本模块执行。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from uuid import UUID, uuid4

from koawa_agent_v2.agents.control import AgentBudgetLimits, AgentControlPlane
from koawa_agent_v2.agents.messages import MessageKind, MessageStatus
from koawa_agent_v2.agents.turn_recovery import RECOVERY_ACTION_ACK_RECORDED
from koawa_agent_v2.control.runtime import ThreadRuntime
from koawa_agent_v2.control.sqlite_store import SqliteEventStore
from koawa_agent_v2.runtime.delegation import ThreadDelegationRuntime

REPO = Path(__file__).resolve().parents[1]
OWNER = "operator-7"
LIMITS = AgentBudgetLimits(
    max_depth=4, max_total_agents=16, max_concurrent_children=8,
)
RESULT_SUMMARY = "persisted-before-crash"


def open_process(database: Path, actor: str):
    """一个"进程"：同一份账本，全新的控制面与运行时对象，没有任何内存缓存。"""

    store = SqliteEventStore(database)
    control = AgentControlPlane(store, limits=LIMITS, owner_id=OWNER)
    runtime = ThreadRuntime(store, actor=actor, owner_id=OWNER)
    delegation = ThreadDelegationRuntime(
        control, runtime, client=object(), provider="test", model="test",
    )
    return store, control, runtime, delegation


def crash_phase(database: Path) -> dict:
    """上一个进程：签发根、派单给子 Agent、记下结果，然后在 ACK 之前"崩溃"。"""

    store, control, runtime, delegation = open_process(database, "before-crash")
    try:
        thread = runtime.create_thread("repo")
        root, root_run = delegation._root_for_thread(thread.thread_id)
        child = control.graph.load(
            control.spawn_agent(
                parent_agent_id=root.agent_id,
                parent_run_id=root_run.run_id,
                task_id="delegate-1",
                principal_id="delegate-1",
                scopes=("workspace.read",),
                semantic_idempotency_key="delegate:recovery:1",
            ).agent_id
        )
        started = control.start_attempt(
            child.agent_id, expected_version=child.version, lease_seconds=30,
        )
        message = delegation.dispatcher.dispatch(
            parent_agent_id=root.agent_id,
            child_agent_id=child.agent_id,
            body_ref="inspect the ledger",
            idempotency_key="delegate:recovery:1",
            parent_run_id=root_run.run_id,
        )
        delivered = control.deliver_message(
            child.agent_id, message.message_id, run_id=started.run_id,
        )
        control.record_message_result(
            child.agent_id,
            message.message_id,
            run_id=started.run_id,
            expected_delivery_attempt=delivered.delivery_attempt,
            outcome=RESULT_SUMMARY,
        )
        return {
            "thread_id": str(thread.thread_id),
            "root_id": str(root.agent_id),
            "child_id": str(child.agent_id),
            "message_id": str(message.message_id),
        }
    finally:
        delegation.scheduler.close()


def recover_phase(database: Path, crash: dict, unknown_thread_id: UUID) -> dict:
    """下一个进程：对象全新，只有账本还在；只做恢复，不签发任何新 Agent。"""

    store, control, runtime, delegation = open_process(database, "after-restart")
    try:
        reports = delegation.recover_thread(UUID(crash["thread_id"]))
        # 反向对照只夹住"未知线程"这一次调用：它前后的账本必须一模一样。
        events_before = _event_count(store)
        unknown = delegation.recover_thread(unknown_thread_id)
        unknown_wrote = _event_count(store) - events_before
        child_messages = control.mailbox.load(UUID(crash["child_id"]))
        parent_results = [
            message
            for message in control.mailbox.load(UUID(crash["root_id"]))
            if message.kind is MessageKind.RESULT
        ]
        return {
            "reports": [
                {
                    "agent_id": str(report.agent_id),
                    "actions": list(report.actions),
                    "acked": [str(item) for item in report.acked_message_ids],
                    "terminal_state": report.terminal_state,
                }
                for report in reports
            ],
            "unknown_thread_reports": list(unknown),
            "unknown_thread_wrote_events": unknown_wrote,
            "child_state": control.graph.load(UUID(crash["child_id"])).state.value,
            "child_message": {
                "status": child_messages[0].status.value,
                "result_summary": child_messages[0].result_summary,
            }
            if child_messages
            else None,
            "parent_results": len(parent_results),
        }
    finally:
        delegation.scheduler.close()


def _event_count(store: SqliteEventStore) -> int:
    return len(store.read_all(after_position=0, limit=10_000))


class DurableThreadRootTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="koawa-delegation-recovery-")
        self.addCleanup(temporary.cleanup)
        self.database = Path(temporary.name) / "delegation.sqlite3"

    def _run_phase(self, phase: str, *arguments: str) -> dict:
        """在全新解释器里执行一个阶段（"另一个进程"），取回它的 JSON 结果。"""

        program = (
            "import json, sys\n"
            "from pathlib import Path\n"
            "from uuid import UUID\n"
            "import tests.test_delegation_recovery as phases\n"
            "extra = [json.loads(value) if value.startswith('{') else UUID(value)\n"
            "         for value in sys.argv[2:]]\n"
            f"print(json.dumps(phases.{phase}(Path(sys.argv[1]), *extra)))\n"
        )
        completed = subprocess.run(
            [sys.executable, "-B", "-c", program, str(self.database), *arguments],
            cwd=str(REPO),
            capture_output=True,
            text=True,
            timeout=120,
            encoding="utf-8",
            env={**os.environ, "PYTHONPATH": str(REPO / "src")},
        )
        self.assertEqual(0, completed.returncode, completed.stderr)
        self.assertEqual("", completed.stderr.strip(), completed.stderr)
        return json.loads(completed.stdout.strip().splitlines()[-1])

    def _assert_child_turn_recovered(self, crash: dict, recovered: dict) -> None:
        # 反向对照：从未签发过根的线程什么都不恢复，也不因为它而写下任何事件。
        self.assertEqual([], recovered["unknown_thread_reports"])
        self.assertEqual(0, recovered["unknown_thread_wrote_events"])
        self.assertEqual(1, len(recovered["reports"]), recovered["reports"])
        report = recovered["reports"][0]
        self.assertEqual(crash["child_id"], report["agent_id"])
        self.assertIn(RECOVERY_ACTION_ACK_RECORDED, report["actions"])
        self.assertEqual([crash["message_id"]], report["acked"])
        self.assertEqual("completed", report["terminal_state"])
        self.assertEqual("completed", recovered["child_state"])
        # 复用已经登记的结果：只补确认与收口，结果仍是崩溃前记下的那一条。
        self.assertEqual(
            {"status": MessageStatus.ACKED.value, "result_summary": RESULT_SUMMARY},
            recovered["child_message"],
        )
        self.assertEqual(1, recovered["parent_results"])

    def test_fresh_objects_on_the_same_ledger_recover_the_child_turn(self) -> None:
        crash = crash_phase(self.database)

        recovered = recover_phase(self.database, crash, uuid4())

        self._assert_child_turn_recovered(crash, recovered)

    def test_a_new_process_recovers_the_child_turn(self) -> None:
        crash = self._run_phase("crash_phase")

        recovered = self._run_phase(
            "recover_phase", json.dumps(crash), str(uuid4()),
        )

        self._assert_child_turn_recovered(crash, recovered)


if __name__ == "__main__":
    unittest.main()
