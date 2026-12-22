"""#47 派单携带起点快照引用:提交引用 / 会话快照引用 / 默认父级工作目录。

覆盖:
- 提交引用解析:分支、tag、相对引用与完整 sha;blob/tree 不是提交;坏引用。
- 从提交建立 ChildWorkspace:只含提交树(不带工作区未提交改动),复用现有
  清单/摘要/补丁导出,关闭时清掉物化的基线目录。
- 会话快照存储:捕获含未提交改动的父级目录、归属校验、已回收、派生副本
  不按父级当前目录核对冲突。
- spawn 事件记录实际起点(类型 + 标识),重放后一致;无起点时旧事件/旧指纹
  保持可回放。
- 派单工具:起点不可用时在签发任何东西之前拒绝并返回工具错误;research
  不接受起点;默认编码派单记录父级工作区标识。
- 真实路径:编码子回合按指定提交/快照建立副本并交回按起点基线写的补丁。
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from uuid import UUID, uuid4

from koawa_agent_v2.agents.control import AgentBudgetLimits, AgentControlPlane
from koawa_agent_v2.agents.graph import AgentError, AgentGraph, ContextMode
from koawa_agent_v2.control.models import TurnStatus
from koawa_agent_v2.control.runtime import ThreadRuntime
from koawa_agent_v2.control.sqlite_store import SqliteEventStore
from koawa_agent_v2.editing.protocol import parse_patch_document
from koawa_agent_v2.execution.loop import ToolExecutionContext
from koawa_agent_v2.model.protocol import (
    AssistantTextItem,
    FinishReason,
    InstructionMessage,
    InstructionRole,
    ItemCompleted,
    ItemStarted,
    ModelRequest,
    ModelStreamEvent,
    ModelTurn,
    OutputKind,
    StreamHeader,
    ToolCallItem,
    ToolResultMessage,
    TurnCompleted,
    TurnStarted,
)
from koawa_agent_v2.runtime.app import AppRuntime
from koawa_agent_v2.runtime.child_workspace import (
    ChildPatch,
    export_child_patch,
    open_child_workspace_from_commit,
    resolve_commit_ref,
)
from koawa_agent_v2.runtime.config import (
    PolicyConfig,
    ProviderConfig,
    RepositoryTrustMode,
    RuntimeConfig,
    SandboxConfig,
    SandboxRunner,
    TestProfileConfig,
)
from koawa_agent_v2.runtime.delegation import (
    CODING_TOOLS,
    MODE_PATCH,
    DelegationArguments,
    DelegationTool,
    ThreadDelegationRuntime,
    TurnWorkerChildExecutor,
)
from koawa_agent_v2.runtime.workspace_snapshots import WorkspaceSnapshotStore


def _git(cwd: Path, *args: str) -> None:
    executable = shutil.which("git")
    if executable is None:
        raise unittest.SkipTest("git is not installed")
    subprocess.run(
        [executable, "-C", str(cwd), *args],
        check=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _git_output(cwd: Path, *args: str) -> str:
    executable = shutil.which("git")
    if executable is None:
        raise unittest.SkipTest("git is not installed")
    return subprocess.run(
        [executable, "-C", str(cwd), *args],
        check=True, stdin=subprocess.DEVNULL, capture_output=True, text=True,
    ).stdout.strip()


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _init_repo(root: Path) -> tuple[str, str]:
    """两个提交:``src.py`` 先 VALUE=1(返回 sha_a),后 VALUE=10(返回 sha_b)。"""

    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "dispatch-start@example.invalid")
    _git(root, "config", "user.name", "Dispatch Start")
    (root / "src.py").write_bytes(b"VALUE = 1\n")
    (root / "notes.txt").write_bytes(b"base notes\n")
    _git(root, "add", "--all")
    _git(root, "commit", "-qm", "A")
    sha_a = _git_output(root, "rev-parse", "HEAD")
    (root / "src.py").write_bytes(b"VALUE = 10\n")
    _git(root, "add", "--all")
    _git(root, "commit", "-qm", "B")
    sha_b = _git_output(root, "rev-parse", "HEAD")
    return sha_a, sha_b


def _tree_files(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*")) if path.is_file()
    }


class CommitRefResolutionTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="koawa-start-ref-")
        self.addCleanup(temporary.cleanup)
        self.repo = Path(temporary.name) / "repo"
        self.repo.mkdir()
        self.sha_a, self.sha_b = _init_repo(self.repo)

    def test_branch_relative_ref_and_full_sha_resolve_to_the_commit(self) -> None:
        _git(self.repo, "tag", "-a", "v1", "-m", "release", self.sha_a)

        self.assertEqual(self.sha_b, resolve_commit_ref(self.repo, "HEAD"))
        self.assertEqual(self.sha_a, resolve_commit_ref(self.repo, "HEAD~1"))
        self.assertEqual(self.sha_a, resolve_commit_ref(self.repo, self.sha_a))
        self.assertEqual(self.sha_a, resolve_commit_ref(self.repo, "v1"))

    def test_a_blob_or_tree_is_not_a_commit(self) -> None:
        blob = _git_output(self.repo, "rev-parse", "HEAD:src.py")
        tree = _git_output(self.repo, "rev-parse", "HEAD^{tree}")

        for ref in (blob, tree, "HEAD:src.py", "HEAD^{tree}"):
            with self.subTest(ref=ref):
                with self.assertRaises(AgentError) as failure:
                    resolve_commit_ref(self.repo, ref)
                self.assertEqual("delegation_start_not_commit", failure.exception.code)

    def test_unresolvable_and_malformed_refs_are_refused(self) -> None:
        with self.assertRaises(AgentError) as failure:
            resolve_commit_ref(self.repo, "no-such-ref")
        self.assertEqual("delegation_start_unresolved", failure.exception.code)

        for ref in ("--help", "", "HEAD branch", "HEAD\n--all"):
            with self.subTest(ref=ref):
                with self.assertRaises(AgentError) as failure:
                    resolve_commit_ref(self.repo, ref)
                self.assertEqual("delegation_start_invalid", failure.exception.code)

    def test_a_non_git_directory_cannot_resolve_commits(self) -> None:
        plain = self.repo.parent / "plain"
        plain.mkdir()

        with self.assertRaises(AgentError) as failure:
            resolve_commit_ref(plain, "HEAD")
        self.assertEqual("delegation_start_unresolved", failure.exception.code)


class CommitWorkspaceTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="koawa-start-commit-")
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.repo = self.base / "repo"
        self.repo.mkdir()
        self.copies = self.base / "copies"
        self.copies.mkdir()
        self.sha_a, self.sha_b = _init_repo(self.repo)
        # 父级当前目录:别的提交内容 + 未提交修改 + 未跟踪文件。
        (self.repo / "src.py").write_bytes(b"VALUE = 99\n")
        (self.repo / "untracked.txt").write_bytes(b"only in working tree\n")

    def test_the_copy_comes_from_the_commit_tree_not_the_working_directory(self) -> None:
        workspace = open_child_workspace_from_commit(
            self.repo, self.sha_a, parent_dir=self.copies,
        )
        self.addCleanup(workspace.close)

        self.assertEqual(
            {"src.py": b"VALUE = 1\n", "notes.txt": b"base notes\n"},
            _tree_files(workspace.root),
        )
        self.assertFalse(workspace.check_parent_conflicts)
        self.assertEqual(
            _sha(b"VALUE = 1\n"), workspace.manifest["src.py"],
        )

    def test_a_gitlink_entry_is_skipped_instead_of_failing_the_start(self) -> None:
        _git(
            self.repo, "update-index", "--add", "--cacheinfo",
            f"160000,{self.sha_a},submod",
        )
        _git(self.repo, "commit", "-qm", "add gitlink")
        commit = _git_output(self.repo, "rev-parse", "HEAD")

        workspace = open_child_workspace_from_commit(
            self.repo, commit, parent_dir=self.copies,
        )
        self.addCleanup(workspace.close)

        self.assertEqual(
            {"src.py": b"VALUE = 10\n", "notes.txt": b"base notes\n"},
            _tree_files(workspace.root),
        )
        self.assertNotIn("submod", workspace.manifest)

    def test_a_patch_from_a_commit_start_uses_the_start_as_its_base(self) -> None:
        workspace = open_child_workspace_from_commit(
            self.repo, self.sha_a, parent_dir=self.copies,
        )
        try:
            (workspace.root / "src.py").write_bytes(b"VALUE = 2\n")
            patch = export_child_patch(workspace)
            base_dir = workspace.source_root
        finally:
            workspace.close()

        # 父级当前目录里的 src.py 是 VALUE=99,若按父级核对会把改动列为冲突;
        # 指定起点时补丁只按起点基线导出。
        self.assertEqual(("src.py",), patch.changed_files)
        self.assertEqual((), patch.conflicts)
        self.assertEqual(
            _sha(b"VALUE = 1\n"), patch.document["changes"][0]["base_sha256"],
        )
        self.assertFalse(base_dir.exists())
        self.assertEqual([], list(self.copies.iterdir()))

    def test_a_missing_commit_and_oversized_tree_leave_no_copy(self) -> None:
        with self.assertRaises(AgentError) as failure:
            open_child_workspace_from_commit(
                self.repo, "0" * 40, parent_dir=self.copies,
            )
        self.assertEqual("delegation_start_unresolved", failure.exception.code)

        with self.assertRaises(AgentError) as failure:
            open_child_workspace_from_commit(
                self.repo, self.sha_a, parent_dir=self.copies, max_files=1,
            )
        self.assertEqual("delegation_workspace_too_large", failure.exception.code)
        self.assertEqual([], list(self.copies.iterdir()))


class SnapshotStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="koawa-start-snap-")
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.source = self.base / "source"
        self.source.mkdir()
        (self.source / "a.txt").write_bytes(b"one\n")
        self.store = WorkspaceSnapshotStore(self.base / "snapshots")
        self.addCleanup(self.store.close)

    def test_a_snapshot_keeps_uncommitted_content_after_the_parent_moves_on(self) -> None:
        record = self.store.capture(self.source, owner="session-a")
        (self.source / "a.txt").write_bytes(b"two\n")
        (self.source / "b.txt").write_bytes(b"new\n")

        workspace = self.store.open(record.snapshot_id, owner="session-a")
        self.addCleanup(workspace.close)

        self.assertEqual({"a.txt": b"one\n"}, _tree_files(workspace.root))
        self.assertFalse(workspace.check_parent_conflicts)
        (workspace.root / "a.txt").write_bytes(b"three\n")
        patch = export_child_patch(workspace)
        self.assertEqual(("a.txt",), patch.changed_files)
        self.assertEqual((), patch.conflicts)
        self.assertEqual(
            _sha(b"one\n"), patch.document["changes"][0]["base_sha256"],
        )

    def test_missing_reclaimed_and_foreign_snapshots_are_refused(self) -> None:
        record = self.store.capture(self.source, owner="session-a")

        with self.assertRaises(AgentError) as failure:
            self.store.require("0" * 32, owner="session-a")
        self.assertEqual("delegation_start_snapshot_missing", failure.exception.code)

        with self.assertRaises(AgentError) as failure:
            self.store.require(record.snapshot_id, owner="session-b")
        self.assertEqual(
            "delegation_start_snapshot_foreign_session", failure.exception.code,
        )
        with self.assertRaises(AgentError) as failure:
            self.store.open(record.snapshot_id, owner="session-b")
        self.assertEqual(
            "delegation_start_snapshot_foreign_session", failure.exception.code,
        )

        self.store.reclaim(record.snapshot_id, owner="session-a")
        self.assertFalse((self.base / "snapshots" / record.snapshot_id).exists())
        with self.assertRaises(AgentError) as failure:
            self.store.require(record.snapshot_id, owner="session-a")
        self.assertEqual("delegation_start_snapshot_reclaimed", failure.exception.code)
        with self.assertRaises(AgentError) as failure:
            self.store.open(record.snapshot_id, owner="session-a")
        self.assertEqual("delegation_start_snapshot_reclaimed", failure.exception.code)

        for bad in ("not-a-hex-id", "0" * 31, "../escape"):
            with self.subTest(snapshot_id=bad):
                with self.assertRaises(AgentError) as failure:
                    self.store.require(bad, owner="session-a")
                self.assertEqual("delegation_start_invalid", failure.exception.code)

    def test_old_snapshots_are_reclaimed_when_the_session_cap_is_exceeded(self) -> None:
        store = WorkspaceSnapshotStore(self.base / "bounded", max_per_session=1)
        self.addCleanup(store.close)
        first = store.capture(self.source, owner="session-a")
        second = store.capture(self.source, owner="session-a")

        with self.assertRaises(AgentError) as failure:
            store.require(first.snapshot_id, owner="session-a")
        self.assertEqual("delegation_start_snapshot_reclaimed", failure.exception.code)
        self.assertEqual(
            second.snapshot_id,
            store.require(second.snapshot_id, owner="session-a").snapshot_id,
        )


class SpawnedWorkspaceStartEventTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="koawa-start-event-")
        self.addCleanup(temporary.cleanup)
        self.db = Path(temporary.name) / "start.sqlite3"
        self.store = SqliteEventStore(self.db)
        self.control = AgentControlPlane(
            self.store,
            limits=AgentBudgetLimits(
                max_depth=3, max_total_agents=16, max_concurrent_children=8,
            ),
        )
        self.root = self.control.spawn_agent(
            parent_agent_id=None,
            task_id="start-root",
            principal_id="root",
            scopes=("workspace.read",),
            context_mode=ContextMode.FRESH,
        )
        self.root_run = self.control.start_attempt(
            self.root.agent_id, expected_version=self.root.version, lease_seconds=600,
        )

    def _spawn_child(self, *args, **kwargs):
        return self.control.spawn_agent(
            parent_agent_id=self.root.agent_id,
            parent_run_id=self.root_run.run_id,
            task_id="delegate-1",
            principal_id="delegate-1",
            scopes=("workspace.read",),
            context_mode=ContextMode.FRESH,
            *args,
            **kwargs,
        )

    def test_the_chosen_start_is_durable_and_replays_identically(self) -> None:
        child = self._spawn_child(
            semantic_idempotency_key="start-event:1",
            workspace_start=("commit", "a" * 40),
        )
        reloaded = AgentGraph(SqliteEventStore(self.db)).load(child.agent_id)

        self.assertEqual(("commit", "a" * 40), reloaded.workspace_start)
        self.assertEqual(
            {"kind": "commit", "ref": "a" * 40},
            reloaded.to_document()["workspace_start"],
        )
        events = SqliteEventStore(self.db).read_stream(
            __import__(
                "koawa_agent_v2.control.event_store", fromlist=["StreamId"],
            ).StreamId("agent", child.agent_id),
        )
        spawned = [event for event in events if event.event_type == "agent.spawned.v2"]
        self.assertEqual(
            [{"kind": "commit", "ref": "a" * 40}],
            [event.payload["workspace_start"] for event in spawned],
        )

    def test_an_undeclared_start_keeps_the_old_event_shape_and_fingerprint(self) -> None:
        child = self._spawn_child(
            semantic_idempotency_key="start-event:2",
            workspace_start=None,
        )
        reloaded = AgentGraph(SqliteEventStore(self.db)).load(child.agent_id)
        events = self.store.read_stream(
            __import__(
                "koawa_agent_v2.control.event_store", fromlist=["StreamId"],
            ).StreamId("agent", child.agent_id),
        )
        spawned = [event for event in events if event.event_type == "agent.spawned.v2"]

        self.assertIsNone(reloaded.workspace_start)
        self.assertIsNone(reloaded.to_document()["workspace_start"])
        self.assertNotIn("workspace_start", spawned[0].payload)

    def test_invalid_start_values_are_refused_without_writes(self) -> None:
        before = self.store.current_global_position()
        for bad in (
            ("bogus", "x"),
            ("commit", ""),
            ("commit", "line\nbreak"),
            ("commit", "x" * 513),
            ["commit", "x"],
        ):
            with self.subTest(workspace_start=bad):
                with self.assertRaises(AgentError) as failure:
                    self._spawn_child(
                        semantic_idempotency_key="start-event:bad",
                        workspace_start=bad,
                    )
                self.assertEqual(
                    "invalid_agent_workspace_start", failure.exception.code,
                )
        self.assertEqual(before, self.store.current_global_position())


def _stub_executor():
    class _Executor:
        last_final_text = "stub-done"

        def execute(self, request):
            from koawa_agent_v2.agents.scheduler import ChildTurnOutcome

            return ChildTurnOutcome(status="completed", result="stub-done")

    return _Executor()


class DelegationStartValidationTest(unittest.TestCase):
    """起点在签发任何 Agent/事件之前完成校验;实际起点落进子 Agent 记录。"""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="koawa-start-delegation-")
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.repo = self.base / "repo"
        self.repo.mkdir()
        self.sha_a, self.sha_b = _init_repo(self.repo)
        self.store = SqliteEventStore(self.base / "delegate.sqlite3")
        self.control = AgentControlPlane(
            self.store,
            limits=AgentBudgetLimits(
                max_depth=4, max_total_agents=16, max_concurrent_children=8,
            ),
            owner_id="operator-47",
        )
        self.runtime = ThreadRuntime(
            self.store, actor="start-test", owner_id="operator-47",
        )
        self.delegation = ThreadDelegationRuntime(
            self.control, self.runtime, client=object(),
            provider="dispatch-start", model="dispatch-start-model",
            turn_executor=_stub_executor(),
            snapshot_root=self.base / "snapshots",
        )
        self.addCleanup(self.delegation.scheduler.close)
        self.addCleanup(self.delegation.close)
        self.delegation.attach(SimpleNamespace(
            config=SimpleNamespace(repo=self.repo, policy=PolicyConfig()),
        ))
        self.thread = self.runtime.create_thread("repo")
        self.turn = self.runtime.create_turn(
            self.thread.thread_id, "delegate", expected_thread_version=self.thread.version,
        )

    def _events(self) -> int:
        return len(self.store.read_all(after_position=0, limit=10_000))

    def _child(self, outcome):
        return self.control.graph.load(UUID(outcome["child_agent_id"]))

    def _delegated_agents(self) -> list:
        agent_ids = {
            event.stream_id.aggregate_id
            for event in self.store.read_all(after_position=0, limit=10_000)
            if event.stream_id.category == "agent"
        }
        return [
            record
            for record in map(self.control.graph.load, sorted(agent_ids))
            if record is not None and record.principal_id.startswith("delegate-")
        ]

    def test_a_commit_start_is_resolved_and_recorded(self) -> None:
        outcome = self.delegation.run_delegation(
            turn_id=self.turn.turn_id, task="fix", mode=MODE_PATCH,
            start=f"commit:{self.sha_a}",
        )
        child = self._child(outcome)

        self.assertEqual(("commit", self.sha_a), child.workspace_start)
        self.assertEqual(
            {"kind": "commit", "ref": self.sha_a}, outcome["start"],
        )
        # 裸引用按提交解析,同样落成完整提交 sha。
        bare = self.delegation.run_delegation(
            turn_id=self.turn.turn_id, task="fix", mode=MODE_PATCH,
            start="HEAD~1",
        )
        self.assertEqual(
            ("commit", self.sha_a),
            self._child(bare).workspace_start,
        )

    def test_a_snapshot_start_must_belong_to_this_session_and_still_exist(self) -> None:
        ref = self.delegation.capture_workspace_snapshot(turn_id=self.turn.turn_id)
        outcome = self.delegation.run_delegation(
            turn_id=self.turn.turn_id, task="fix", mode=MODE_PATCH, start=ref,
        )
        snapshot_id = ref[len("snapshot:"):]
        self.assertEqual(
            ("snapshot", snapshot_id), self._child(outcome).workspace_start,
        )

        # 另一个会话(线程)不能引用这条快照。
        other_thread = self.runtime.create_thread("other-repo")
        other_turn = self.runtime.create_turn(
            other_thread.thread_id, "delegate",
            expected_thread_version=other_thread.version,
        )
        before = self._events()
        with self.assertRaises(AgentError) as failure:
            self.delegation.run_delegation(
                turn_id=other_turn.turn_id, task="fix", mode=MODE_PATCH,
                start=ref,
            )
        self.assertEqual(
            "delegation_start_snapshot_foreign_session", failure.exception.code,
        )
        self.assertEqual(before, self._events())

        # 回收后引用得到明确的已回收错误,同样零写入。
        self.delegation.reclaim_workspace_snapshot(
            turn_id=self.turn.turn_id, start=ref,
        )
        before = self._events()
        with self.assertRaises(AgentError) as failure:
            self.delegation.run_delegation(
                turn_id=self.turn.turn_id, task="fix", mode=MODE_PATCH, start=ref,
            )
        self.assertEqual(
            "delegation_start_snapshot_reclaimed", failure.exception.code,
        )
        self.assertEqual(before, self._events())

    def test_unavailable_commit_starts_are_refused_without_writes(self) -> None:
        blob = _git_output(self.repo, "rev-parse", "HEAD:src.py")
        cases = {
            "commit:no-such-ref": "delegation_start_unresolved",
            f"commit:{blob}": "delegation_start_not_commit",
            "commit:": "delegation_start_invalid",
            f"snapshot:{'0' * 32}": "delegation_start_snapshot_missing",
            "snapshot:bad": "delegation_start_invalid",
            "bad ref": "delegation_start_invalid",
        }
        for start, code in cases.items():
            with self.subTest(start=start):
                before = self._events()
                with self.assertRaises(AgentError) as failure:
                    self.delegation.run_delegation(
                        turn_id=self.turn.turn_id, task="fix",
                        mode=MODE_PATCH, start=start,
                    )
                self.assertEqual(code, failure.exception.code)
                self.assertEqual(before, self._events())
        self.assertEqual([], self._delegated_agents())

    def test_research_dispatch_has_no_start_and_refuses_a_start(self) -> None:
        before = self._events()
        with self.assertRaises(AgentError) as failure:
            self.delegation.run_delegation(
                turn_id=self.turn.turn_id, task="inspect",
                start=f"commit:{self.sha_a}",
            )
        self.assertEqual(
            "delegation_start_requires_patch_mode", failure.exception.code,
        )
        self.assertEqual(before, self._events())

        outcome = self.delegation.run_delegation(
            turn_id=self.turn.turn_id, task="inspect",
        )
        self.assertIsNone(outcome["start"])
        self.assertIsNone(self._child(outcome).workspace_start)

    def test_default_patch_dispatch_records_the_parent_workspace_identity(self) -> None:
        outcome = self.delegation.run_delegation(
            turn_id=self.turn.turn_id, task="fix", mode=MODE_PATCH,
        )
        kind, ref = self._child(outcome).workspace_start

        self.assertEqual("workspace", kind)
        self.assertRegex(ref, r"[0-9a-f]{64}")
        self.assertEqual({"kind": "workspace", "ref": ref}, outcome["start"])

    def test_the_tool_turns_an_unavailable_start_into_a_tool_error(self) -> None:
        blocked = DelegationTool(self.delegation)(
            DelegationArguments(
                task="fix", mode=MODE_PATCH, start="commit:no-such-ref",
            ),
            context=SimpleNamespace(turn_id=self.turn.turn_id),
        )
        self.assertTrue(blocked.is_error)
        self.assertEqual(
            {"error": {"code": "delegation_start_unresolved"}},
            json.loads(blocked.content),
        )
        self.assertEqual([], self._delegated_agents())

        runtime = SimpleNamespace(
            run_delegation=mock.Mock(
                return_value={
                    "child_agent_id": str(uuid4()), "child_state": "completed",
                    "result": "", "error_code": None, "patch": None,
                    "start": {"kind": "snapshot", "ref": "a" * 32},
                }
            )
        )
        result = DelegationTool(runtime)(
            DelegationArguments(
                task="fix", mode=MODE_PATCH, start=f"snapshot:{'a' * 32}",
            ),
            context=SimpleNamespace(turn_id=uuid4()),
        )
        payload = json.loads(result.content)
        self.assertFalse(result.is_error)
        self.assertEqual(
            {"kind": "snapshot", "ref": "a" * 32}, payload["start"],
        )
        runtime.run_delegation.assert_called_once_with(
            turn_id=mock.ANY, task="fix", paths=(), tools=(), scopes=(),
            mode=MODE_PATCH, start=f"snapshot:{'a' * 32}",
        )


class ChildExecutorStartTest(unittest.TestCase):
    def test_the_persisted_start_is_handed_to_the_coding_runner(self) -> None:
        opened: list[dict] = []

        class _Runtime:
            def get_turn(self, turn_id):
                return SimpleNamespace(
                    version=3, current_run_id=uuid4(), status=TurnStatus.QUEUED,
                    attempt=0, last_resume_response=None,
                )

        class _Session:
            worker = SimpleNamespace(execute=mock.Mock(return_value=SimpleNamespace(
                loop_result=SimpleNamespace(final_text="done"),
                turn=SimpleNamespace(
                    status=SimpleNamespace(value="completed"),
                    outcome=None, error=None,
                ),
            )))

            def export(self):
                return ChildPatch(
                    document={"schema_version": 1, "changes": []},
                    patch_json="", patch_sha256="", changed_files=(), preview={},
                )

            def test_evidence(self):
                return None

            def close(self):
                pass

        coding = SimpleNamespace(
            open=lambda **options: (opened.append(options), _Session())[1],
        )
        record = SimpleNamespace(
            tool_scope=tuple(sorted(CODING_TOOLS)), change_scope=("src.py",),
            workspace_start=("commit", "b" * 40),
        )
        executor = TurnWorkerChildExecutor(
            _Runtime(), child_record=lambda agent_id: record,
            build_worker=lambda **options: None,
        )
        executor.set_builder(lambda **options: None, coding=coding)

        outcome = executor.execute(SimpleNamespace(
            turn_id=uuid4(), parent_agent_id=uuid4(), child_agent_id=uuid4(),
            task_ref="fix",
        ))

        self.assertEqual("completed", outcome.status)
        self.assertEqual(1, len(opened))
        self.assertEqual(("commit", "b" * 40), opened[0]["workspace_start"])
        self.assertEqual(frozenset(CODING_TOOLS), opened[0]["allowed_tools"])


# ---------------------------------------------------------------- 真实路径


def _header(request: ModelRequest, response_id: str, sequence: int) -> StreamHeader:
    return StreamHeader(
        request.model_turn_id, request.provider, response_id, sequence, sequence,
    )


def _text_stream(request: ModelRequest, text: str) -> tuple[ModelStreamEvent, ...]:
    item = AssistantTextItem(0, "start-final", text)
    turn = ModelTurn(
        request.model_turn_id, request.provider, request.model, "r1",
        (item,), FinishReason.STOP,
    )
    return (
        TurnStarted(_header(request, "r1", 0), request.model),
        ItemStarted(
            _header(request, "r1", 1), 0, item.item_id, OutputKind.ASSISTANT_TEXT,
        ),
        ItemCompleted(_header(request, "r1", 2), item),
        TurnCompleted(_header(request, "r1", 3), turn),
    )


def _tool_call_stream(request: ModelRequest, name: str, arguments_json: str):
    call = ToolCallItem(0, f"item-{name}", f"call-{name}", name, arguments_json)
    return (
        TurnStarted(_header(request, "r-tool", 0), request.model),
        ItemStarted(
            _header(request, "r-tool", 1), call.canonical_index, call.item_id,
            OutputKind.TOOL_CALL, call.call_id, call.name,
        ),
        ItemCompleted(_header(request, "r-tool", 2), call),
        TurnCompleted(
            _header(request, "r-tool", 3),
            ModelTurn(
                request.model_turn_id, request.provider, request.model, "r-tool",
                (call,), FinishReason.TOOL_CALLS,
            ),
        ),
    )


def _is_child_request(request: ModelRequest) -> bool:
    return any(
        isinstance(item, InstructionMessage)
        and item.role is InstructionRole.SYSTEM
        and item.content.startswith("你是被父 Agent 委派的子 Agent,负责完成一项编码任务")
        for item in request.input_items
    )


def _tool_results(request: ModelRequest) -> list[ToolResultMessage]:
    return [
        item for item in request.input_items
        if isinstance(item, ToolResultMessage)
    ]


def _update_patch(old_value: str, new_value: str, base_sha256: str) -> str:
    return json.dumps({
        "schema_version": 1,
        "changes": [{
            "operation": "update", "path": "src.py",
            "base_sha256": base_sha256,
            "hunks": [{
                "old_start": 1, "old_lines": [old_value], "new_lines": [new_value],
            }],
        }],
    })


class _StartModel:
    def __init__(self, start: str, old_value: str, base_sha256: str) -> None:
        self.start = start
        self.old_value = old_value
        self.base_sha256 = base_sha256
        self.labels: list[str] = []
        self.requests: list[tuple[str, ModelRequest]] = []

    def stream(self, request: ModelRequest):
        label = "child" if _is_child_request(request) else "parent"
        number = 1 + sum(item.startswith(label) for item in self.labels)
        self.labels.append(f"{label}#{number}")
        self.requests.append((label, request))
        if label == "child":
            if number == 1:
                return _tool_call_stream(
                    request, "apply_patch", json.dumps({
                        "patch_json": _update_patch(
                            self.old_value, "VALUE = 2", self.base_sha256,
                        ),
                    }),
                )
            return _text_stream(request, "changed VALUE to 2")
        if not self.start:
            return _text_stream(request, "setup done")
        if not _tool_results(request):
            return _tool_call_stream(
                request, "dispatch_child_task", json.dumps({
                    "task": "change VALUE to 2 in src.py",
                    "paths": ["src.py"], "mode": "patch", "start": self.start,
                }),
            )
        return _text_stream(request, "done")


class CodingDelegationStartPathTest(unittest.TestCase):
    def setUp(self) -> None:
        executable = shutil.which("git")
        if executable is None:
            raise unittest.SkipTest("git is not installed")
        temporary = tempfile.TemporaryDirectory(prefix="koawa-start-path-")
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.repo = self.base / "repo"
        self.repo.mkdir()
        self.sha_a, self.sha_b = _init_repo(self.repo)
        self.config = RuntimeConfig(
            repo=self.repo,
            db=self.base / "state.sqlite3",
            provider=ProviderConfig(
                base_url="http://127.0.0.1:1/v1",
                api_key_env="DISPATCH_START_TEST_KEY",
                model="start-model",
            ),
            sandbox=SandboxConfig(
                runner=SandboxRunner.HOST,
                host_trust=RepositoryTrustMode.BUILTIN_FIXTURE,
            ),
            test_profiles=(
                TestProfileConfig(
                    "unit",
                    (str(Path(sys.executable).resolve()), "-B", "-m", "unittest"),
                    timeout_seconds=30,
                    profile_version="v1",
                ),
            ),
            policy=PolicyConfig(),
            system_prompt="Dispatch start fixture.",
            max_in_flight_turns=1,
        )

    def _app(self, model) -> AppRuntime:
        app = AppRuntime(self.config, model_client=model)
        self.addCleanup(app.close)
        return app

    def _dispatch_payload(self, model: _StartModel) -> dict:
        results = [
            item
            for label, request in model.requests
            if label == "parent"
            for item in _tool_results(request)
            if item.call_ref.call_id == "call-dispatch_child_task"
        ]
        self.assertEqual(1, len(results))
        return json.loads(results[0].content)

    def test_a_child_started_from_a_commit_builds_its_patch_on_that_base(self) -> None:
        # 父级工作目录在取完提交 B 后又被改成未提交的 VALUE=99。
        (self.repo / "src.py").write_bytes(b"VALUE = 99\n")
        model = _StartModel(
            f"commit:{self.sha_a}", "VALUE = 1", _sha(b"VALUE = 1\n"),
        )
        app = self._app(model)

        outcome = app.run("delegate the fix")
        self.assertIsInstance(outcome.ok, bool)

        payload = self._dispatch_payload(model)
        self.assertEqual("completed", payload["child_state"], payload)
        self.assertEqual(["src.py"], payload["changed_files"])
        self.assertNotIn("conflicts", payload)
        self.assertEqual(
            {"kind": "commit", "ref": self.sha_a}, payload["start"],
        )
        patch = parse_patch_document(payload["patch_json"])
        self.assertEqual(
            _sha(b"VALUE = 1\n"), patch.changes[0].base_sha256,
        )
        # 真实目录没有被碰过:仍是父级自己的 VALUE=99。
        self.assertEqual(b"VALUE = 99\n", (self.repo / "src.py").read_bytes())
        child = app.assembled.agent_control.graph.load(
            UUID(payload["child_agent_id"]),
        )
        self.assertEqual(("commit", self.sha_a), child.workspace_start)
        # 起点落到 spawn 事件里,重放一致。
        events = app.assembled.store.read_stream(
            __import__(
                "koawa_agent_v2.control.event_store", fromlist=["StreamId"],
            ).StreamId("agent", child.agent_id),
        )
        spawned = next(
            event for event in events if event.event_type == "agent.spawned.v2"
        )
        self.assertEqual(
            {"kind": "commit", "ref": self.sha_a},
            spawned.payload["workspace_start"],
        )

    def test_a_child_started_from_a_snapshot_keeps_uncommitted_content(self) -> None:
        # 父级工作目录带着未提交改动 VALUE=5;快照捕获之后父级又改成 VALUE=6。
        (self.repo / "src.py").write_bytes(b"VALUE = 5\n")
        model = _StartModel(
            "", "VALUE = 5", _sha(b"VALUE = 5\n"),
        )
        app = self._app(model)
        runtime = app.assembled.runtime
        thread = runtime.create_thread("snapshot-session")
        setup = app.chat("setup", thread_id=thread.thread_id)
        self.assertTrue(setup.ok, setup)
        execution = app._ensure_execution_plane()
        start_ref = execution.delegation.capture_workspace_snapshot(
            turn_id=setup.payload["turn_id"],
        )
        model.start = start_ref
        (self.repo / "src.py").write_bytes(b"VALUE = 6\n")

        outcome = app.chat("delegate the fix", thread_id=thread.thread_id)
        self.assertIsInstance(outcome.ok, bool)
        payload = self._dispatch_payload(model)

        self.assertEqual("completed", payload["child_state"], payload)
        self.assertEqual(["src.py"], payload["changed_files"])
        self.assertNotIn("conflicts", payload)
        snapshot_id = start_ref[len("snapshot:"):]
        self.assertEqual(
            {"kind": "snapshot", "ref": snapshot_id}, payload["start"],
        )
        patch = parse_patch_document(payload["patch_json"])
        self.assertEqual(
            _sha(b"VALUE = 5\n"), patch.changes[0].base_sha256,
        )
        self.assertEqual(b"VALUE = 6\n", (self.repo / "src.py").read_bytes())


if __name__ == "__main__":
    unittest.main()
