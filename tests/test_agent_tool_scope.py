"""#36 子回合契约:Agent 的 ``tool_scope`` 是持久权限事实。

钉死的契约:

- ``spawn_agent`` 新增带默认值的关键字参数 ``tool_scope: tuple[str, ...] = ()``;
  空元组 = 不限制(沿用父级的已注册目录),非空 = 该 Agent 的回合只能使用
  名单内的工具。名单进 ``agent.spawned.v2`` 载荷,回放后落在
  ``AgentRecord.tool_scope`` 上,``to_document`` 也带出去。
- 工具面出现之前落库的 spawned.v2(没有 ``tool_scope`` 键)照旧可回放,得到
  默认的空元组;名单外的未知键仍然算流损坏。
- 子名单必须是父名单的子集(与 ``change_scope`` 同一套代数):父不限制时随便
  派;父有限时,超出的名字和"空名单 = 不限制"都拒绝。spawn 时核一次,
  派单时 ``TaskDispatcher`` 按当时的持久投影再核一次。
- 未声明名单的 spawn,指纹与工具面出现之前逐字节相同:升级前签发的会话根,
  升级后按同样的语义键重放必须还是命中旧回执。

环境纪律同 ``test_merge_change_scope.py``:agent 平面走无 owner 的 legacy
路径,不依赖网络与 Docker。
"""

from __future__ import annotations

import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID, uuid4, uuid5

from koawa_agent_v2.agents.control import (
    AgentBudgetLimits,
    AgentControlPlane,
    _fingerprint,
    _limits_document,
    _spawn_command_id,
)
from koawa_agent_v2.agents.graph import AgentError, AgentGraph, ContextMode
from koawa_agent_v2.agents.turn_dispatch import TaskDispatcher
from koawa_agent_v2.control.event_store import (
    EventMetadata,
    NewEvent,
    StreamId,
    StreamWrite,
)
from koawa_agent_v2.control.sqlite_store import SqliteEventStore

_LEASE_SECONDS = 600
_OCCURRED_AT = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)
READ_TOOLS = ("read_file", "search_text")


class AgentToolScopeTest(unittest.TestCase):
    """声明、校验、父子包含、派单复核。"""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.store = SqliteEventStore(Path(temporary.name, "tool-scope.sqlite3"))
        self.control = AgentControlPlane(
            self.store,
            limits=AgentBudgetLimits(
                max_depth=3, max_total_agents=16, max_concurrent_children=8
            ),
        )
        self.root = self.control.spawn_agent(
            parent_agent_id=None,
            task_id="tool-scope-root",
            principal_id="root",
            scopes=("read",),
            context_mode=ContextMode.FRESH,
        )
        self.root_run = self.control.start_attempt(
            self.root.agent_id,
            expected_version=self.root.version,
            lease_seconds=_LEASE_SECONDS,
        )

    def _spawn_running(
        self,
        parent,
        parent_run,
        task_id: str,
        **kwargs,
    ):
        child = self.control.spawn_agent(
            parent_agent_id=parent.agent_id,
            parent_run_id=parent_run.run_id,
            task_id=task_id,
            principal_id="worker",
            scopes=("read",),
            context_mode=ContextMode.FRESH,
            **kwargs,
        )
        child_run = self.control.start_attempt(
            child.agent_id,
            expected_version=child.version,
            lease_seconds=_LEASE_SECONDS,
        )
        return child, child_run

    def test_a_declared_scope_is_durable_on_the_record(self) -> None:
        child, _run = self._spawn_running(
            self.root, self.root_run, "reader", tool_scope=("search_text", "read_file"),
        )
        fresh = self.control.graph.load(child.agent_id)

        self.assertEqual(READ_TOOLS, fresh.tool_scope)
        self.assertEqual(list(READ_TOOLS), fresh.to_document()["tool_scope"])

    def test_without_a_declared_scope_the_record_is_unrestricted(self) -> None:
        child, _run = self._spawn_running(self.root, self.root_run, "plain")
        fresh = self.control.graph.load(child.agent_id)

        self.assertEqual((), fresh.tool_scope)
        self.assertEqual([], fresh.to_document()["tool_scope"])

    def test_an_unrestricted_parent_can_delegate_any_scope(self) -> None:
        child, _run = self._spawn_running(
            self.root, self.root_run, "reader", tool_scope=("read_file",),
        )

        self.assertEqual(("read_file",), child.tool_scope)

    def test_a_child_scope_must_stay_within_its_parent_scope(self) -> None:
        parent, parent_run = self._spawn_running(
            self.root, self.root_run, "reader", tool_scope=READ_TOOLS,
        )

        narrower, _run = self._spawn_running(
            parent, parent_run, "narrower", tool_scope=("read_file",),
        )
        self.assertEqual(("read_file",), narrower.tool_scope)

        for widening in (("read_file", "apply_patch"), ()):
            with self.subTest(tool_scope=widening):
                with self.assertRaises(AgentError) as failure:
                    self._spawn_running(
                        parent, parent_run, "widening", tool_scope=widening,
                    )
                self.assertEqual("child_scope_escalation", failure.exception.code)

    def test_invalid_scope_names_are_refused_before_anything_is_written(self) -> None:
        for bad in (["read_file"], ("",), ("read file",), (3,), ("x" * 129,)):
            with self.subTest(tool_scope=bad):
                with self.assertRaises(AgentError) as failure:
                    self._spawn_running(
                        self.root, self.root_run, "bad", tool_scope=bad,
                    )
                self.assertEqual("invalid_agent_tool_scope", failure.exception.code)
        self.assertEqual([], self.control.list_agents(self.root.agent_id))

    def test_dispatch_rechecks_the_tool_scope_against_the_durable_records(self) -> None:
        child, _run = self._spawn_running(
            self.root, self.root_run, "reader", tool_scope=("read_file",),
        )
        dispatcher = TaskDispatcher(self.control)

        message = dispatcher.dispatch(
            parent_agent_id=self.root.agent_id,
            child_agent_id=child.agent_id,
            body_ref="调研 read_file 的调用点",
            idempotency_key="dispatch-1",
            parent_run_id=self.root_run.run_id,
        )

        self.assertEqual(child.agent_id, message.agent_id)
        self.assertEqual(self.root.agent_id, message.from_agent_id)
        self.assertEqual("调研 read_file 的调用点", message.body_ref)
        restricted_parent = replace(self.root, tool_scope=("read_file",))
        authority = dispatcher._require_child_within_parent_authority
        # 父不限制时,任何子名单都在权限内(上面的真实派单就是这种情况)。
        authority(self.root, replace(child, tool_scope=("read_file", "apply_patch")))
        # 父有限时:按当时的持久投影,超出的名字和"空名单 = 不限制"都拒绝。
        authority(restricted_parent, child)
        for widened in (("read_file", "apply_patch"), ()):
            with self.subTest(tool_scope=widened):
                with self.assertRaises(AgentError) as failure:
                    authority(restricted_parent, replace(child, tool_scope=widened))
                self.assertEqual("child_scope_escalation", failure.exception.code)


class SpawnedEventReplayTest(unittest.TestCase):
    """旧形状 spawned.v2 回放与 spawn 回执的向后兼容。"""

    def _store(self) -> SqliteEventStore:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        return SqliteEventStore(Path(temporary.name, "spawn-replay.sqlite3"))

    @staticmethod
    def _payload(agent_id: UUID, *, parent, root, depth: int, task: str, **extra):
        # 恰为 graph.py 钉死的 13 键,外加调用方给的键。
        return {
            "agent_id": str(agent_id),
            "parent_agent_id": None if parent is None else str(parent),
            "root_agent_id": str(root),
            "task_id": task,
            "attempt": 1,
            "run_id": None,
            "principal_id": "root",
            "scopes": ["read"],
            "context_mode": "fresh",
            "created_at": _OCCURRED_AT.isoformat(),
            "depth": depth,
            "capacity_reservation_id": None,
            "budget_reservation_id": None,
            **extra,
        }

    @staticmethod
    def _append(store: SqliteEventStore, agent_id: UUID, document: dict, *, command: UUID):
        event = NewEvent(
            uuid5(command, "event:spawned"),
            "agent.spawned.v2",
            2,
            _OCCURRED_AT,
            document,
            EventMetadata(command, uuid5(command, "correlation"), actor="test"),
        )
        store.append_batch(
            (StreamWrite(StreamId("agent", agent_id), -1, (event,)),),
            idempotency_key=command,
        )

    def test_an_event_without_the_key_replays_as_unrestricted(self) -> None:
        store = self._store()
        old_root = uuid4()
        # 工具面出现之前的最新形状:带 change_scope,不带 tool_scope。
        self._append(
            store, old_root,
            self._payload(
                old_root, parent=None, root=old_root, depth=0,
                task="old-root", change_scope=["src/"],
            ),
            command=uuid4(),
        )
        newest_root = uuid4()
        self._append(
            store, newest_root,
            self._payload(
                newest_root, parent=None, root=newest_root, depth=0,
                task="new-root", change_scope=["src/"], tool_scope=["read_file"],
            ),
            command=uuid4(),
        )

        graph = AgentGraph(store)
        old_record = graph.load(old_root)
        new_record = graph.load(newest_root)

        self.assertEqual((), old_record.tool_scope)
        self.assertEqual(("src/",), old_record.change_scope)
        self.assertEqual(("read_file",), new_record.tool_scope)

    def test_a_lookalike_key_still_corrupts_the_stream(self) -> None:
        store = self._store()
        agent_id = uuid4()
        self._append(
            store, agent_id,
            self._payload(
                agent_id, parent=None, root=agent_id, depth=0,
                task="typo", tool_scopex=["read_file"],
            ),
            command=uuid4(),
        )

        with self.assertRaises(AgentError) as failure:
            AgentGraph(store).load(agent_id)

        self.assertEqual("corrupt_agent_stream", failure.exception.code)

    def test_an_undeclared_spawn_keeps_the_fingerprint_written_before_tool_scopes(self) -> None:
        """升级前签发的回执:升级后按同样的键重放必须命中,而不是幂等冲突。"""

        store = self._store()
        control = AgentControlPlane(
            store,
            limits=AgentBudgetLimits(
                max_depth=3, max_total_agents=16, max_concurrent_children=8
            ),
        )
        key = "session-root:11111111-1111-1111-1111-111111111111"
        command_id = _spawn_command_id(None, key)
        child_id = uuid5(command_id, "child")
        # 工具面出现之前的指纹源:没有 tool_scope 这一项。
        before_upgrade = _fingerprint({
            "operation": "spawn",
            "parent": None,
            "task_id": "session-root-11111111",
            "principal_id": "root",
            "scopes": ["read", "write"],
            "change_scope": [],
            "context_mode": "fresh",
            "turn_id": None,
            "limits": _limits_document(control.limits),
        })
        document = self._payload(
            child_id, parent=None, root=child_id, depth=0, task="session-root-11111111",
        )
        document["principal_id"] = "root"
        document["scopes"] = ["read", "write"]
        event = NewEvent(
            uuid5(command_id, "event:spawned"),
            "agent.spawned.v2",
            2,
            _OCCURRED_AT,
            document,
            EventMetadata(command_id, uuid5(command_id, "correlation"), actor="test"),
        )
        store.append_batch(
            (StreamWrite(StreamId("agent", child_id), -1, (event,)),),
            idempotency_key=command_id,
            request_fingerprint=before_upgrade,
        )

        replayed = control.spawn_agent(
            parent_agent_id=None,
            task_id="session-root-11111111",
            principal_id="root",
            scopes=("read", "write"),
            context_mode=ContextMode.FRESH,
            semantic_idempotency_key=key,
        )

        self.assertEqual(child_id, replayed.agent_id)
        self.assertEqual((), replayed.tool_scope)
        # 同一个键换一份不同的语义(声明了名单)= 另一个指纹,必须报冲突。
        with self.assertRaises(AgentError) as failure:
            control.spawn_agent(
                parent_agent_id=None,
                task_id="session-root-11111111",
                principal_id="root",
                scopes=("read", "write"),
                context_mode=ContextMode.FRESH,
                semantic_idempotency_key=key,
                tool_scope=("read_file",),
            )
        self.assertEqual("agent_spawn_idempotency_conflict", failure.exception.code)


if __name__ == "__main__":
    unittest.main()
