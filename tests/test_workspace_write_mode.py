"""``workspace_write`` 档的分层测试：写范围、基线快照、写回门、模式会话与出口白名单。

每个测试都在临时目录里建真实 Git 仓库与 SQLite 事件库，断言只使用稳定错误码、
JSON 字段与相对路径，不依赖 Docker，也不读取宿主绝对路径。
"""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

from koawa_agent_v2.agents.graph import AgentError
from koawa_agent_v2.authorization.policy import (
    ActionKind,
    Decision,
    PolicyError,
    PolicyRule,
    Principal,
    ResolvedAction,
    SideEffectClass,
)
from koawa_agent_v2.control.sqlite_store import SqliteEventStore
from koawa_agent_v2.runtime.modes.workspace_write import (
    WorkspaceWriteSession,
    WorkspaceWriteSpec,
    build_workspace_write_mode,
)
from koawa_agent_v2.security.egress_allowlist import EgressAllowlist
from koawa_agent_v2.workspace.effects import (
    WorkspaceEffectKind,
    WorkspaceEffectStore,
)
from koawa_agent_v2.workspace.integration import IntegrationReceiptRef
from koawa_agent_v2.workspace.merge import export_patch
from koawa_agent_v2.workspace.scope import ReadScope
from koawa_agent_v2.workspace.store import AgentWorkspaceStore
from koawa_agent_v2.workspace.worktree import WorktreeManager
from koawa_agent_v2.workspace.write_back import (
    WriteBackEngine,
    WriteBackError,
    WriteBackRequest,
    write_scope_digest,
)
from koawa_agent_v2.workspace.write_scope import (
    PathGrant,
    TaskGrant,
    TaskGrantError,
    WriteScope,
    WriteScopeError,
)
from koawa_agent_v2.workspace.write_worktrees import WorkspaceWriteWorktrees

SOURCE_ROOT = Path(__file__).resolve().parents[1] / "src"
MODE_MODULE = SOURCE_ROOT / "koawa_agent_v2" / "runtime" / "modes" / "workspace_write.py"
EGRESS_MODULE = SOURCE_ROOT / "koawa_agent_v2" / "security" / "egress_allowlist.py"
POLICY_VERSION = "workspace-write-egress-v1"
PUBLIC_DNS = "93.184.216.34"


def _git(cwd: Path, *arguments: str) -> str:
    result = subprocess.run(
        ["git", *arguments], cwd=str(cwd), capture_output=True, text=True
    )
    if result.returncode != 0:
        raise AssertionError(result.stderr)
    return result.stdout.strip()


def _make_repo(root: Path) -> Path:
    repo = root / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "test")
    _git(repo, "config", "core.autocrlf", "false")
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("value = 1\n", encoding="utf-8")
    (repo / "src" / "util.py").write_text("helper = 1\n", encoding="utf-8")
    (repo / "docs").mkdir()
    (repo / "docs" / "note.md").write_text("docs v1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")
    (repo / ".env").write_text("SECRET=1\n", encoding="utf-8")
    return repo


def _receipt() -> IntegrationReceiptRef:
    return IntegrationReceiptRef(uuid4(), 1, uuid4(), "a" * 64)


def _dns(_: str) -> tuple[str, ...]:
    return (PUBLIC_DNS,)


def _network_action(target: object) -> ResolvedAction:
    return ResolvedAction(
        kind=ActionKind.BUILTIN_TOOL,
        tool_name="http_get",
        canonical_arguments_json="{}",
        principal=Principal("local-user", ("net",)),
        side_effect_class=SideEffectClass.READ_ONLY,
        sandbox_profile_id="sandbox.write.v1",
        policy_version=POLICY_VERSION,
        network_target=target,  # type: ignore[arg-type]
    )


class _RepoTestCase(unittest.TestCase):
    """临时宿主仓库 + managed 根 + 事件库的公共底座。"""

    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.root = Path(self._temporary.name)
        self.repo = _make_repo(self.root)
        self.managed = self.root / "managed"
        self.managed.mkdir()
        self.events = SqliteEventStore(self.root / "events.sqlite3")
        self.store = AgentWorkspaceStore(self.events, managed_root=self.managed)
        self.effects = WorkspaceEffectStore(self.events)
        self.effects_store = self.effects

    def make_symlink(self, target: Path, link: Path) -> None:
        try:
            os.symlink(target, link, target_is_directory=target.is_dir())
        except (OSError, NotImplementedError):
            self.skipTest("symlink creation is not supported on this host")


class WriteScopeModelTest(_RepoTestCase):
    """写范围与读范围分立，且只包含相对路径。"""

    def test_write_scope_is_independent_from_read_scope(self) -> None:
        read_scope = ReadScope(self.repo, ("src", "docs"))
        write_scope = WriteScope.create(self.repo, ("src",))

        self.assertTrue(read_scope.contains("docs/note.md"))
        self.assertFalse(write_scope.contains("docs/note.md"))
        with self.assertRaises(WriteScopeError) as raised:
            write_scope.check("docs/note.md")
        self.assertEqual("write_scope_path_outside", raised.exception.code)

    def test_empty_write_scope_is_rejected(self) -> None:
        with self.assertRaises(WriteScopeError) as raised:
            WriteScope.create(self.repo, ())
        self.assertEqual("write_scope_empty", raised.exception.code)

    def test_out_of_scope_excluded_and_absolute_paths(self) -> None:
        scope = WriteScope.create(self.repo, ("src",))
        for path, code in (
            ("docs/note.md", "write_scope_path_outside"),
            (".env", "write_scope_path_excluded"),
            ("/absolute/path.py", "write_scope_path_invalid"),
            ("../escape.py", "write_scope_path_invalid"),
        ):
            with self.subTest(path=path):
                with self.assertRaises(WriteScopeError) as raised:
                    scope.check(path)
                self.assertEqual(code, raised.exception.code)

    def test_new_file_needs_an_existing_authorized_parent(self) -> None:
        scope = WriteScope.create(self.repo, ("src",))

        self.assertEqual("src/new_file.py", scope.check("src/new_file.py").value)
        self.assertFalse(scope.contains("missing/new_file.py"))
        with self.assertRaises(WriteScopeError) as raised:
            scope.check("missing/new_file.py")
        self.assertEqual("write_scope_path_parent_missing", raised.exception.code)

    def test_link_targets_are_rejected(self) -> None:
        scope = WriteScope.create(self.repo, ("src",))
        self.make_symlink(self.repo / "src" / "app.py", self.repo / "src" / "linked.py")

        self.assertFalse(scope.contains("src/linked.py"))
        with self.assertRaises(WriteScopeError) as raised:
            scope.check("src/linked.py")
        self.assertEqual("write_scope_path_link_forbidden", raised.exception.code)

    def test_as_dict_carries_only_relative_paths(self) -> None:
        scope = WriteScope.create(self.repo, ("src", "docs"))
        rendered = json.dumps(scope.as_dict(), sort_keys=True)

        self.assertIn("src", rendered)
        self.assertIn("docs", rendered)
        self.assertNotIn(str(self.repo), rendered)
        self.assertNotIn(self.repo.as_posix(), rendered)


class TaskGrantModelTest(_RepoTestCase):
    """任务级五维授权：完整、独立、默认拒绝，扩围只限当前任务。"""

    def _grant(self, **changes: object) -> TaskGrant:
        scope = WriteScope.create(self.repo, ("src",))
        values: dict[str, object] = {
            "task_id": "task-1",
            "paths": PathGrant(read_paths=("docs", "src"), write_scope=scope),
            "tools": ("http_get", "read_file"),
            "network_destinations": ("https://api.example.com",),
            "remote_operations": (("issue", "read"),),
            "outbound_data": ("patch",),
        }
        values.update(changes)
        return TaskGrant(**values)  # type: ignore[arg-type]

    def test_each_dimension_authorizes_only_itself(self) -> None:
        grant = self._grant()

        self.assertTrue(grant.authorizes_write("src/app.py"))
        self.assertFalse(grant.authorizes_write("docs/note.md"))
        self.assertTrue(grant.authorizes_tool("http_get"))
        self.assertFalse(grant.authorizes_tool("shell"))
        self.assertTrue(grant.authorizes_network("https://api.example.com/v1"))
        self.assertFalse(grant.authorizes_network("https://other.example.com/v1"))
        self.assertTrue(grant.authorizes_remote("issue", "read"))
        self.assertFalse(grant.authorizes_remote("issue", "publish"))
        self.assertTrue(grant.allow_outbound("patch"))
        self.assertFalse(grant.allow_outbound("environment"))

    def test_defaults_deny_every_dimension(self) -> None:
        grant = TaskGrant(task_id="task-empty")

        self.assertEqual((), grant.paths.write_paths)
        self.assertEqual((), grant.tools)
        self.assertEqual((), grant.network_destinations)
        self.assertEqual((), grant.remote_operations)
        self.assertEqual((), grant.outbound_data)
        self.assertFalse(grant.authorizes_write("src/app.py"))
        self.assertFalse(grant.authorizes_tool("read_file"))
        self.assertFalse(grant.authorizes_network("https://api.example.com"))
        self.assertFalse(grant.authorizes_remote("issue", "read"))
        self.assertFalse(grant.allow_outbound("patch"))

    def test_expansion_is_bound_to_the_same_task(self) -> None:
        grant = self._grant()

        expanded = grant.with_expansion("tools", ("shell",), task_id="task-1")

        self.assertTrue(expanded.authorizes_tool("shell"))
        self.assertEqual(grant.paths, expanded.paths)
        self.assertEqual(grant.network_destinations, expanded.network_destinations)
        self.assertEqual(grant.remote_operations, expanded.remote_operations)
        self.assertEqual(grant.outbound_data, expanded.outbound_data)
        with self.assertRaises(TaskGrantError) as raised:
            grant.with_expansion("tools", ("shell",), task_id="task-2")
        self.assertEqual("task_grant_task_mismatch", raised.exception.code)

    def test_tool_expansion_never_widens_other_dimensions(self) -> None:
        grant = self._grant()

        expanded = grant.with_expansion("tools", ("shell",), task_id=grant.task_id)

        self.assertTrue(expanded.authorizes_write("src/app.py"))
        self.assertFalse(expanded.authorizes_write("docs/note.md"))
        self.assertFalse(expanded.authorizes_network("https://other.example.com"))
        self.assertFalse(expanded.authorizes_remote("issue", "publish"))
        self.assertFalse(expanded.allow_outbound("environment"))

    def test_path_expansion_adds_read_paths_but_never_write_scope(self) -> None:
        grant = self._grant()

        expanded = grant.with_expansion(
            "paths", ("docs", "tests"), task_id=grant.task_id
        )

        self.assertIn("tests", expanded.paths.read_paths)
        self.assertEqual(("src",), expanded.paths.write_paths)
        self.assertFalse(expanded.authorizes_write("docs/note.md"))
        self.assertFalse(expanded.authorizes_write("tests/test_app.py"))
        self.assertEqual(grant.tools, expanded.tools)
        self.assertEqual(grant.network_destinations, expanded.network_destinations)
        self.assertEqual(grant.remote_operations, expanded.remote_operations)
        self.assertEqual(grant.outbound_data, expanded.outbound_data)

    def test_read_only_path_grant_never_authorizes_write(self) -> None:
        paths = PathGrant(read_paths=("src", "docs"))

        self.assertEqual((), paths.write_paths)
        self.assertFalse(paths.authorizes_write("src/app.py"))
        self.assertFalse(
            TaskGrant(task_id="task-read", paths=paths).authorizes_write(
                "docs/note.md"
            )
        )


class WorkspaceWriteWorktreesTest(_RepoTestCase):
    """宿主基线快照与根/子 worktree 派生。"""

    def setUp(self) -> None:
        super().setUp()
        self.manager = WorktreeManager(
            self.store, repo_root=self.repo, effect_store=self.effects
        )
        self.worktrees = WorkspaceWriteWorktrees(self.manager)
        self.base = _git(self.repo, "rev-parse", "HEAD")

    def test_dirty_host_snapshot_carries_authorized_changes_only(self) -> None:
        (self.repo / "src" / "app.py").write_text("value = 2\n", encoding="utf-8")
        (self.repo / "docs" / "note.md").write_text("docs v2\n", encoding="utf-8")

        baseline = self.worktrees.capture_baseline(authorized_paths=("src",))
        candidate = self.worktrees.create_root(
            agent_id=uuid4(), run_id=uuid4(), baseline=baseline
        )

        self.assertTrue(baseline.snapshot)
        self.assertNotEqual(self.base, baseline.commit)
        self.assertEqual("value = 2", (candidate / "src" / "app.py").read_text().strip())
        self.assertEqual(
            "docs v1", (candidate / "docs" / "note.md").read_text().strip()
        )

    def test_root_and_child_worktrees_stay_independent(self) -> None:
        baseline = self.worktrees.capture_baseline(authorized_paths=("src",))
        parent_id = uuid4()
        root_path = self.worktrees.create_root(
            agent_id=parent_id, run_id=uuid4(), baseline=baseline
        )
        child_baseline = self.worktrees.derive_child_baseline(baseline)
        child_path = self.worktrees.create_child(
            parent_agent_id=parent_id,
            agent_id=uuid4(),
            run_id=uuid4(),
            baseline=child_baseline,
        )

        self.assertEqual(baseline.commit, child_baseline.commit)
        self.assertNotEqual(root_path, child_path)
        (child_path / "src" / "child_only.py").write_text("child\n", encoding="utf-8")
        self.assertFalse((root_path / "src" / "child_only.py").exists())
        self.assertFalse((self.repo / "src" / "child_only.py").exists())

    def test_parent_can_pin_the_child_base_commit(self) -> None:
        baseline = self.worktrees.capture_baseline(authorized_paths=("src",))
        parent_id = uuid4()
        root_path = self.worktrees.create_root(
            agent_id=parent_id, run_id=uuid4(), baseline=baseline
        )
        (root_path / "src" / "root_only.py").write_text("root\n", encoding="utf-8")
        _git(root_path, "add", "-A")
        _git(root_path, "commit", "-m", "root work")
        pinned = _git(root_path, "rev-parse", "HEAD")

        child_baseline = self.worktrees.derive_child_baseline(
            baseline, base_commit=pinned
        )
        child_path = self.worktrees.create_child(
            parent_agent_id=parent_id,
            agent_id=uuid4(),
            run_id=uuid4(),
            baseline=child_baseline,
        )

        self.assertEqual(pinned, child_baseline.commit)
        self.assertTrue((child_path / "src" / "root_only.py").is_file())

    def test_host_worktree_is_never_reset(self) -> None:
        (self.repo / "src" / "app.py").write_text("value = 9\n", encoding="utf-8")
        (self.repo / "docs" / "note.md").write_text("docs v9\n", encoding="utf-8")

        baseline = self.worktrees.capture_baseline(authorized_paths=("src",))
        self.worktrees.create_root(
            agent_id=uuid4(), run_id=uuid4(), baseline=baseline
        )

        self.assertEqual(self.base, _git(self.repo, "rev-parse", "HEAD"))
        self.assertEqual("value = 9", (self.repo / "src" / "app.py").read_text().strip())
        self.assertEqual(
            "docs v9", (self.repo / "docs" / "note.md").read_text().strip()
        )
        status = _git(self.repo, "status", "--porcelain")
        self.assertIn("src/app.py", status)
        self.assertIn("docs/note.md", status)

    def test_dirty_host_without_snapshot_commit_is_still_rejected(self) -> None:
        (self.repo / "src" / "app.py").write_text("value = 3\n", encoding="utf-8")

        with self.assertRaises(AgentError) as raised:
            self.manager.create(
                uuid4(), run_id=uuid4(), base_commit=self.base, write_agent=True
            )
        self.assertEqual(
            "dirty_user_worktree_requires_snapshot", raised.exception.code
        )


class WriteBackGateTest(_RepoTestCase):
    """写回门：三条件全过才整份应用，任一失败整份停用。"""

    def setUp(self) -> None:
        super().setUp()
        self.manager = WorktreeManager(
            self.store, repo_root=self.repo, effect_store=self.effects
        )
        self.worktrees = WorkspaceWriteWorktrees(self.manager)
        self.scope = WriteScope.create(self.repo, ("src",))
        self.engine = WriteBackEngine(
            self.repo,
            self.scope,
            self.effects,
            self.manager.repository_identity_digest,
        )
        self.baseline = self.worktrees.capture_baseline(authorized_paths=("src",))
        self.agent_id = uuid4()
        self.run_id = uuid4()
        self.host_digest = _write_digest(self.repo, self.scope)

    def tearDown(self) -> None:
        self.engine.close()
        super().tearDown()

    def _candidate(self) -> Path:
        return self.worktrees.create_root(
            agent_id=self.agent_id, run_id=self.run_id, baseline=self.baseline
        )

    def _request(
        self,
        candidate: Path,
        *,
        tested_digest: str | None = None,
        test_exit_code: int = 0,
        test_result_kind: str = "success",
        source_agent_id: object = None,
    ) -> WriteBackRequest:
        base_commit = _git(candidate, "rev-parse", "HEAD")
        export = export_patch(worktree_path=candidate, base_commit=base_commit)
        return WriteBackRequest(
            patch_json=export.patch_json,
            patch_digest=export.digest,
            source_agent_id=source_agent_id or self.agent_id,  # type: ignore[arg-type]
            run_id=self.run_id,
            base_commit=base_commit,
            baseline_scope_digest=self.host_digest,
            tested_scope_digest=tested_digest
            or _write_digest(candidate, self.scope),
            candidate_worktree=candidate,
            test_receipt=_receipt(),
            test_exit_code=test_exit_code,
            test_result_kind=test_result_kind,
        )

    def test_write_back_effect_kind_is_the_shared_workspace_write_member(self) -> None:
        self.assertEqual(
            "workspace_write", WorkspaceEffectKind.WRITE_BACK_APPLY.value
        )

    def test_all_conditions_met_applies_the_whole_patch(self) -> None:
        candidate = self._candidate()
        (candidate / "src" / "app.py").write_text("value = 42\n", encoding="utf-8")
        (candidate / "src" / "util.py").write_text("helper = 42\n", encoding="utf-8")
        request = self._request(candidate)

        result = self.engine.apply(request)

        self.assertFalse(result.replayed)
        self.assertEqual(
            "value = 42", (self.repo / "src" / "app.py").read_text().strip()
        )
        self.assertEqual(
            "helper = 42", (self.repo / "src" / "util.py").read_text().strip()
        )
        self.assertIn("src/app.py", result.applied_diff)
        self.assertIn("src/util.py", result.applied_diff)
        self.assertEqual(request.test_receipt, result.test_receipt)
        self.assertEqual(request.patch_digest, result.patch_digest)

    def test_one_out_of_scope_path_leaves_every_file_untouched(self) -> None:
        candidate = self._candidate()
        (candidate / "src" / "app.py").write_text("value = 7\n", encoding="utf-8")
        (candidate / "docs" / "note.md").write_text("docs v7\n", encoding="utf-8")
        request = self._request(candidate)

        with self.assertRaises(WriteBackError) as raised:
            self.engine.apply(request)

        self.assertEqual("write_back_scope_violation", raised.exception.code)
        self.assertEqual("value = 1", (self.repo / "src" / "app.py").read_text().strip())
        self.assertEqual(
            "docs v1", (self.repo / "docs" / "note.md").read_text().strip()
        )
        self.assertEqual(
            [], [item for item in self.repo.rglob("*") if item.name.startswith(".koawa-patch-")]
        )

    def test_baseline_drift_does_not_overwrite_user_changes(self) -> None:
        candidate = self._candidate()
        (candidate / "src" / "app.py").write_text("value = 5\n", encoding="utf-8")
        request = self._request(candidate)
        (self.repo / "src" / "app.py").write_text("user edit\n", encoding="utf-8")

        with self.assertRaises(WriteBackError) as raised:
            self.engine.apply(request)

        self.assertEqual("write_back_baseline_mismatch", raised.exception.code)
        self.assertEqual("user edit", (self.repo / "src" / "app.py").read_text().strip())

    def test_non_success_receipt_is_rejected(self) -> None:
        candidate = self._candidate()
        (candidate / "src" / "app.py").write_text("value = 8\n", encoding="utf-8")

        for kind, exit_code in (("known_negative", 0), ("success", 1)):
            with self.subTest(kind=kind, exit_code=exit_code):
                request = self._request(
                    candidate, test_result_kind=kind, test_exit_code=exit_code
                )
                with self.assertRaises(WriteBackError) as raised:
                    self.engine.apply(request)
                self.assertEqual("write_back_tests_not_green", raised.exception.code)
                self.assertEqual(
                    "value = 1", (self.repo / "src" / "app.py").read_text().strip()
                )

    def test_candidate_digest_mismatch_is_rejected(self) -> None:
        candidate = self._candidate()
        (candidate / "src" / "app.py").write_text("value = 6\n", encoding="utf-8")
        request = self._request(candidate, tested_digest="0" * 64)

        with self.assertRaises(WriteBackError) as raised:
            self.engine.apply(request)

        self.assertEqual("write_back_tested_version_mismatch", raised.exception.code)
        self.assertEqual("value = 1", (self.repo / "src" / "app.py").read_text().strip())

    def test_replay_never_applies_a_second_time(self) -> None:
        candidate = self._candidate()
        (candidate / "src" / "app.py").write_text("value = 11\n", encoding="utf-8")
        request = self._request(candidate)

        first = self.engine.apply(request)
        (self.repo / "src" / "app.py").write_text("manual\n", encoding="utf-8")
        second = self.engine.apply(request)

        self.assertFalse(first.replayed)
        self.assertTrue(second.replayed)
        self.assertEqual(first.effect_id, second.effect_id)
        self.assertEqual(first.applied_diff, second.applied_diff)
        self.assertEqual(first.patch_digest, second.patch_digest)
        self.assertEqual(first.postcondition_digest, second.postcondition_digest)
        self.assertEqual("manual", (self.repo / "src" / "app.py").read_text().strip())


class WorkspaceWriteModeTest(_RepoTestCase):
    """模式声明、会话编排与关闭语义。"""

    def _session(self, **changes: object) -> WorkspaceWriteSession:
        values: dict[str, object] = {
            "repo_root": self.repo,
            "write_paths": ("src",),
            "snapshot_paths": ("src", "docs"),
            "test_environment": (("DB_URL", "sqlite://test"),),
            "network_allowlist": ("https://api.example.com",),
            "egress_proxy_available": True,
        }
        values.update(changes)
        spec = WorkspaceWriteSpec(**values)  # type: ignore[arg-type]
        return build_workspace_write_mode(
            spec, event_store=self.events, managed_root=self.managed
        )

    def test_spec_rejects_non_declarative_fields(self) -> None:
        cases = (
            ({"write_paths": ["src"]}, "invalid_workspace_write_paths"),
            ({"write_paths": ("src", "src")}, "invalid_workspace_write_paths"),
            ({"snapshot_paths": ["docs"]}, "invalid_workspace_write_paths"),
            (
                {"network_allowlist": ["https://api.example.com"]},
                "invalid_workspace_write_network_allowlist",
            ),
            (
                {"egress_proxy_available": "yes"},
                "invalid_workspace_write_egress_proxy",
            ),
            ({"repo_root": 42}, "invalid_workspace_write_repo_root"),
        )
        for changes, code in cases:
            with self.subTest(code=code):
                with self.assertRaises(AgentError) as raised:
                    self._spec(**changes)
                self.assertEqual(code, raised.exception.code)

    def test_test_environment_must_be_an_explicit_declaration(self) -> None:
        for value in (
            dict(os.environ),
            os.environ,
            (lambda: {"A": "1"}),
            [("A", "1")],
            (("A", "1"), ("A", "2")),
            (("1BAD", "1"),),
            (("A", "line\nbreak"),),
        ):
            with self.subTest(value=type(value).__name__):
                with self.assertRaises(AgentError) as raised:
                    self._spec(test_environment=value)
                self.assertEqual(
                    "invalid_workspace_write_test_environment", raised.exception.code
                )

        ordered = self._spec(test_environment=(("B", "2"), ("A", "1")))
        self.assertEqual((("A", "1"), ("B", "2")), ordered.test_environment)

    def test_spec_rejects_invalid_grant_declarations(self) -> None:
        cases = (
            ({"tools": ["read_file"]}, "invalid_workspace_write_tools"),
            (
                {"tools": ("read_file", "read_file")},
                "invalid_workspace_write_tools",
            ),
            ({"tools": ("bad name",)}, "invalid_workspace_write_tools"),
            (
                {"remote_operations": [["issue", "read"]]},
                "invalid_workspace_write_remote_operations",
            ),
            (
                {"remote_operations": (("issue",),)},
                "invalid_workspace_write_remote_operations",
            ),
            (
                {"remote_operations": (("issue", "read"), ("issue", "read"))},
                "invalid_workspace_write_remote_operations",
            ),
            (
                {"outbound_data": ["patch"]},
                "invalid_workspace_write_outbound_data",
            ),
            (
                {"outbound_data": ("bad category",)},
                "invalid_workspace_write_outbound_data",
            ),
            ({"task_id": 42}, "invalid_workspace_write_task_id"),
            ({"task_id": ""}, "invalid_workspace_write_task_id"),
            (
                {"network_allowlist": ("http://api.example.com",)},
                "invalid_workspace_write_network_allowlist",
            ),
        )
        for changes, code in cases:
            with self.subTest(code=code, changes=changes):
                with self.assertRaises(AgentError) as raised:
                    self._spec(**changes)
                self.assertEqual(code, raised.exception.code)

    def test_spec_normalizes_the_declared_dimensions(self) -> None:
        spec = self._spec(
            tools=("read_file", "http_get"),
            network_allowlist=("https://API.Example.com/v1?x=1",),
            remote_operations=(("issue", "read"),),
            outbound_data=("patch",),
        )

        self.assertEqual(("http_get", "read_file"), spec.tools)
        self.assertEqual(("https://api.example.com",), spec.network_allowlist)
        self.assertEqual((("issue", "read"),), spec.remote_operations)
        self.assertEqual(("patch",), spec.outbound_data)

    def test_empty_write_paths_surface_from_the_scope_model(self) -> None:
        with self.assertRaises(WriteScopeError) as raised:
            self._session(write_paths=())
        self.assertEqual("write_scope_empty", raised.exception.code)

    def test_managed_root_must_exist_outside_the_repository(self) -> None:
        spec = self._spec()
        for managed in (self.root / "absent", self.repo / "inside"):
            with self.subTest(managed=managed.name):
                if managed == self.repo / "inside":
                    managed.mkdir()
                with self.assertRaises(AgentError) as raised:
                    build_workspace_write_mode(
                        spec, event_store=self.events, managed_root=managed
                    )
                self.assertEqual(
                    "workspace_write_managed_root_invalid", raised.exception.code
                )

    def test_prepare_root_child_and_write_back_round_trip(self) -> None:
        session = self._session()
        self.addCleanup(session.close)
        agent_id, run_id = uuid4(), uuid4()

        candidate = session.prepare_root(agent_id=agent_id, run_id=run_id)
        host_digest = session.scope_digest(self.repo)
        self.assertEqual(host_digest, session.scope_digest(candidate))
        self.assertEqual((("DB_URL", "sqlite://test"),), session.test_environment)
        self.assertTrue(session.offline)

        child = session.prepare_child(
            parent_agent_id=agent_id, agent_id=uuid4(), run_id=uuid4()
        )
        self.assertNotEqual(candidate, child)
        self.assertEqual(host_digest, session.scope_digest(child))

        (candidate / "src" / "app.py").write_text("value = 77\n", encoding="utf-8")
        base_commit = _git(candidate, "rev-parse", "HEAD")
        export = export_patch(worktree_path=candidate, base_commit=base_commit)
        request = WriteBackRequest(
            patch_json=export.patch_json,
            patch_digest=export.digest,
            source_agent_id=agent_id,
            run_id=run_id,
            base_commit=base_commit,
            baseline_scope_digest=host_digest,
            tested_scope_digest=session.scope_digest(candidate),
            candidate_worktree=candidate,
            test_receipt=_receipt(),
            test_exit_code=0,
            test_result_kind="success",
        )

        result = session.write_back(request)

        self.assertFalse(result.replayed)
        self.assertEqual(
            "value = 77", (self.repo / "src" / "app.py").read_text().strip()
        )
        self.assertIn("src/app.py", result.applied_diff)

        policy = session.egress_policy((PolicyRule("allow-egress", Decision.ALLOW),))
        self.assertEqual(POLICY_VERSION, policy.policy_version)
        self.assertTrue(policy.network_enabled)

    def _write_back_request(
        self, session: WorkspaceWriteSession, candidate: Path,
        agent_id: object, run_id: object, baseline: str,
    ) -> WriteBackRequest:
        base_commit = _git(candidate, "rev-parse", "HEAD")
        export = export_patch(worktree_path=candidate, base_commit=base_commit)
        return WriteBackRequest(
            patch_json=export.patch_json,
            patch_digest=export.digest,
            source_agent_id=agent_id,  # type: ignore[arg-type]
            run_id=run_id,  # type: ignore[arg-type]
            base_commit=base_commit,
            baseline_scope_digest=baseline,
            tested_scope_digest=session.scope_digest(candidate),
            candidate_worktree=candidate,
            test_receipt=_receipt(),
            test_exit_code=0,
            test_result_kind="success",
        )

    def test_baseline_digest_is_bound_to_the_captured_tree(self) -> None:
        session = self._session()
        self.addCleanup(session.close)
        agent_id, run_id = uuid4(), uuid4()
        candidate = session.prepare_root(agent_id=agent_id, run_id=run_id)
        captured = session.scope_digest(self.repo)

        (self.repo / "src" / "app.py").write_text(
            "host edit after capture\n", encoding="utf-8"
        )
        (candidate / "src" / "new.py").write_text("new\n", encoding="utf-8")
        request = self._write_back_request(
            session, candidate, agent_id, run_id, captured
        )

        with self.assertRaises(WriteBackError) as raised:
            session.write_back(request)

        self.assertEqual("write_back_baseline_mismatch", raised.exception.code)
        self.assertEqual(
            "host edit after capture",
            (self.repo / "src" / "app.py").read_text(encoding="utf-8").strip(),
        )
        self.assertFalse((self.repo / "src" / "new.py").exists())

    def test_snapshot_paths_are_unioned_with_write_paths(self) -> None:
        session = self._session(snapshot_paths=("docs",))
        self.addCleanup(session.close)
        agent_id, run_id = uuid4(), uuid4()
        candidate = session.prepare_root(agent_id=agent_id, run_id=run_id)

        self.assertTrue((candidate / "src" / "app.py").is_file())
        (candidate / "src" / "app.py").write_text("value = 2\n", encoding="utf-8")
        request = self._write_back_request(
            session, candidate, agent_id, run_id, session.scope_digest(self.repo)
        )
        result = session.write_back(request)

        self.assertFalse(result.replayed)
        self.assertEqual("value = 2", (self.repo / "src" / "app.py").read_text().strip())

    def test_ignored_large_file_outside_write_scope_does_not_block_prepare(self) -> None:
        (self.repo / ".gitignore").write_text("big/\n", encoding="utf-8")
        big = self.repo / "big"
        big.mkdir()
        with open(big / "model.bin", "wb") as handle:
            handle.seek(17 * 1024 * 1024 - 1)
            handle.write(b"0")

        session = self._session()
        self.addCleanup(session.close)
        candidate = session.prepare_root(agent_id=uuid4(), run_id=uuid4())

        self.assertTrue((candidate / "src" / "app.py").is_file())
        self.assertEqual(
            session.scope_digest(self.repo),
            session.scope_digest(candidate),
        )

    def test_path_only_declaration_grants_no_tools_or_network(self) -> None:
        session = self._session(
            network_allowlist=(),
            egress_proxy_available=False,
            tools=(),
            remote_operations=(),
            outbound_data=(),
        )
        self.addCleanup(session.close)

        grant = session.grant

        self.assertEqual((), grant.tools)
        self.assertEqual((), grant.network_destinations)
        self.assertEqual((), grant.remote_operations)
        self.assertEqual((), grant.outbound_data)
        self.assertFalse(grant.authorizes_tool("read_file"))
        self.assertFalse(grant.authorizes_network("https://api.example.com/x"))
        policy = session.egress_policy()
        self.assertFalse(policy.network_enabled)
        target = session.egress.resolve("https://api.example.com/x", _dns)
        verdict = policy.evaluate(_network_action(target))
        self.assertEqual(Decision.DENY, verdict.decision)
        self.assertEqual("network_disabled", verdict.code)

    def test_five_dimension_declaration_reaches_the_grant(self) -> None:
        session = self._session(
            tools=("read_file", "http_get"),
            remote_operations=(("issue", "read"),),
            outbound_data=("patch",),
        )
        self.addCleanup(session.close)

        grant = session.grant

        self.assertEqual(("http_get", "read_file"), grant.tools)
        self.assertEqual(("https://api.example.com",), grant.network_destinations)
        self.assertEqual((("issue", "read"),), grant.remote_operations)
        self.assertEqual(("patch",), grant.outbound_data)
        self.assertTrue(grant.authorizes_tool("http_get"))
        self.assertTrue(grant.authorizes_network("https://api.example.com/x"))
        self.assertTrue(grant.authorizes_remote("issue:read"))
        self.assertTrue(grant.allow_outbound("patch"))
        policy = session.egress_policy(
            (PolicyRule("allow-egress", Decision.ALLOW),)
        )
        target = session.egress.resolve("https://api.example.com/x", _dns)
        verdict = policy.evaluate(_network_action(target))
        self.assertEqual(Decision.ALLOW, verdict.decision)
        self.assertEqual("allowed", verdict.code)

    def test_snapshot_paths_never_become_write_paths(self) -> None:
        session = self._session(snapshot_paths=("src", "docs"))
        self.addCleanup(session.close)

        self.assertIn("docs", session.grant.paths.read_paths)
        self.assertFalse(session.write_scope.contains("docs/note.md"))
        self.assertFalse(session.grant.authorizes_write("docs/note.md"))
        with self.assertRaises(WriteScopeError) as raised:
            session.write_scope.check("docs/note.md")
        self.assertEqual("write_scope_path_outside", raised.exception.code)

    def test_declaration_does_no_dns(self) -> None:
        session = self._session(
            network_allowlist=("https://unresolvable.invalid/path",)
        )
        self.addCleanup(session.close)

        self.assertEqual("unresolvable.invalid", session.egress.origins[0].host)

    def test_child_baseline_must_descend_from_the_parent_snapshot(self) -> None:
        session = self._session()
        self.addCleanup(session.close)
        parent_id = uuid4()
        parent = session.prepare_root(agent_id=parent_id, run_id=uuid4())

        (parent / "src" / "root_only.py").write_text("root\n", encoding="utf-8")
        _git(parent, "add", "-A")
        _git(parent, "commit", "-m", "root work")
        pinned = _git(parent, "rev-parse", "HEAD")

        child = session.prepare_child(
            parent_agent_id=parent_id,
            agent_id=uuid4(),
            run_id=uuid4(),
            parent_baseline_commit=pinned,
        )
        self.assertTrue((child / "src" / "root_only.py").is_file())

        host_base = _git(self.repo, "rev-parse", "HEAD")
        with self.assertRaises(AgentError) as raised:
            session.prepare_child(
                parent_agent_id=parent_id,
                agent_id=uuid4(),
                run_id=uuid4(),
                parent_baseline_commit=host_base,
            )
        self.assertEqual(
            "workspace_worktree_baseline_mismatch", raised.exception.code
        )

    def test_prepare_child_requires_a_prepared_parent(self) -> None:
        session = self._session()
        self.addCleanup(session.close)

        with self.assertRaises(AgentError) as raised:
            session.prepare_child(
                parent_agent_id=uuid4(), agent_id=uuid4(), run_id=uuid4()
            )
        self.assertEqual(
            "workspace_write_parent_baseline_missing", raised.exception.code
        )

    def test_write_back_requires_a_prepared_source(self) -> None:
        session = self._session()
        self.addCleanup(session.close)
        candidate = session.prepare_root(agent_id=uuid4(), run_id=uuid4())
        (candidate / "src" / "app.py").write_text("value = 21\n", encoding="utf-8")
        base_commit = _git(candidate, "rev-parse", "HEAD")
        export = export_patch(worktree_path=candidate, base_commit=base_commit)
        request = WriteBackRequest(
            patch_json=export.patch_json,
            patch_digest=export.digest,
            source_agent_id=uuid4(),
            run_id=uuid4(),
            base_commit=base_commit,
            baseline_scope_digest=session.scope_digest(self.repo),
            tested_scope_digest=session.scope_digest(candidate),
            candidate_worktree=candidate,
            test_receipt=_receipt(),
            test_exit_code=0,
            test_result_kind="success",
        )

        with self.assertRaises(AgentError) as raised:
            session.write_back(request)
        self.assertEqual("workspace_write_baseline_missing", raised.exception.code)

    def test_write_back_rejects_a_drifted_scope_digest(self) -> None:
        session = self._session()
        self.addCleanup(session.close)
        agent_id, run_id = uuid4(), uuid4()
        candidate = session.prepare_root(agent_id=agent_id, run_id=run_id)
        (candidate / "src" / "app.py").write_text("value = 22\n", encoding="utf-8")
        base_commit = _git(candidate, "rev-parse", "HEAD")
        export = export_patch(worktree_path=candidate, base_commit=base_commit)
        request = WriteBackRequest(
            patch_json=export.patch_json,
            patch_digest=export.digest,
            source_agent_id=agent_id,
            run_id=run_id,
            base_commit=base_commit,
            baseline_scope_digest="0" * 64,
            tested_scope_digest=session.scope_digest(candidate),
            candidate_worktree=candidate,
            test_receipt=_receipt(),
            test_exit_code=0,
            test_result_kind="success",
        )

        with self.assertRaises(AgentError) as raised:
            session.write_back(request)
        self.assertEqual("workspace_write_scope_digest_mismatch", raised.exception.code)

    def test_close_is_idempotent(self) -> None:
        session = self._session()

        session.close()
        session.close()

        self.assertTrue(session.closed)
        with self.assertRaises(AgentError) as raised:
            session.prepare_root(agent_id=uuid4(), run_id=uuid4())
        self.assertEqual("workspace_write_session_closed", raised.exception.code)

    def test_module_text_never_names_the_mode_key(self) -> None:
        text = MODE_MODULE.read_text(encoding="utf-8")

        self.assertNotIn("workspace_mode", text)

    def _spec(self, **changes: object) -> WorkspaceWriteSpec:
        values: dict[str, object] = {
            "repo_root": self.repo,
            "write_paths": ("src",),
        }
        values.update(changes)
        return WorkspaceWriteSpec(**values)  # type: ignore[arg-type]


class EgressAllowlistTest(unittest.TestCase):
    """白名单只提供目的地；放行/拒绝一律由复用来的策略引擎判定。"""

    def test_empty_allowlist_means_network_disabled(self) -> None:
        allowlist = EgressAllowlist()
        target = allowlist.resolve("https://api.example.com/x", _dns)

        verdict = allowlist.build_policy().evaluate(_network_action(target))

        self.assertFalse(allowlist.enabled)
        self.assertEqual(Decision.DENY, verdict.decision)
        self.assertEqual("network_disabled", verdict.code)

    def test_declared_allowlist_without_a_proxy_fails_closed(self) -> None:
        allowlist = EgressAllowlist.from_declaration(
            ("https://api.example.com",), proxy_available=False
        )
        target = allowlist.resolve("https://api.example.com/x", _dns)

        verdict = allowlist.build_policy().evaluate(_network_action(target))

        self.assertFalse(target.via_proxy)
        self.assertEqual(Decision.DENY, verdict.decision)
        self.assertEqual("proxy_required", verdict.code)

    def test_allowed_origin_follows_the_granted_rule(self) -> None:
        allowlist = EgressAllowlist.from_declaration(
            ("https://api.example.com",), proxy_available=True
        )
        target = allowlist.resolve("https://api.example.com/x", _dns)
        policy = allowlist.build_policy(
            (PolicyRule("allow-egress", Decision.ALLOW),)
        )

        verdict = policy.evaluate(_network_action(target))

        self.assertEqual(POLICY_VERSION, policy.policy_version)
        self.assertTrue(policy.network_enabled)
        self.assertTrue(policy.proxy_required)
        self.assertEqual(Decision.ALLOW, verdict.decision)
        self.assertEqual("allowed", verdict.code)
        self.assertEqual(("allow-egress",), verdict.matched_rule_ids)

    def test_origin_outside_the_allowlist_is_denied(self) -> None:
        allowlist = EgressAllowlist.from_declaration(
            ("https://api.example.com",), proxy_available=True
        )
        target = allowlist.resolve("https://other.example.com/x", _dns)
        policy = allowlist.build_policy(
            (PolicyRule("allow-egress", Decision.ALLOW),)
        )

        verdict = policy.evaluate(_network_action(target))

        self.assertEqual(Decision.DENY, verdict.decision)
        self.assertEqual("network_origin_denied", verdict.code)

    def test_declaration_errors_are_stable(self) -> None:
        cases = (
            (("http://api.example.com",), "invalid_egress_origin"),
            (
                ("https://api.example.com", "https://api.example.com/v2"),
                "duplicate_egress_origin",
            ),
            (("not a url",), "invalid_egress_origin"),
            (("https://api.example.com", 7), "invalid_egress_allowlist"),
            ("https://api.example.com", "invalid_egress_allowlist"),
        )
        for declaration, code in cases:
            with self.subTest(declaration=declaration):
                with self.assertRaises(PolicyError) as raised:
                    EgressAllowlist.from_declaration(
                        declaration, proxy_available=True  # type: ignore[arg-type]
                    )
                self.assertEqual(code, raised.exception.code)

    def test_declaration_does_no_dns_work(self) -> None:
        allowlist = EgressAllowlist.from_declaration(
            ("https://unresolvable.invalid/path",), proxy_available=True
        )

        self.assertEqual(1, len(allowlist.origins))
        self.assertEqual("unresolvable.invalid", allowlist.origins[0].host)


class ArchitectureTest(unittest.TestCase):
    """新模块必须能被单独冷导入，且不反向依赖装配层。"""

    def test_new_modules_import_cold(self) -> None:
        environment = dict(os.environ)
        environment["PYTHONPATH"] = str(SOURCE_ROOT)
        for module in (
            "koawa_agent_v2.runtime.modes.workspace_write",
            "koawa_agent_v2.security.egress_allowlist",
        ):
            with self.subTest(module=module):
                result = subprocess.run(
                    [sys.executable, "-B", "-c", f"import {module}"],
                    cwd=str(SOURCE_ROOT.parent),
                    env=environment,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(0, result.returncode, result.stderr)

    def test_new_modules_do_not_import_the_assembly_layer(self) -> None:
        for path in (MODE_MODULE, EGRESS_MODULE):
            with self.subTest(module=path.name):
                for name in _imported_names(path):
                    self.assertNotEqual("runtime", name, name)
                    self.assertFalse(name.startswith("runtime."), name)
                    self.assertFalse("runtime." in name, name)
                    self.assertNotIn(
                        name.rsplit(".", 1)[-1],
                        {"assembly", "config", "cli", "app"},
                        name,
                    )

    def test_mode_module_never_names_the_mode_key(self) -> None:
        self.assertNotIn("workspace_mode", MODE_MODULE.read_text(encoding="utf-8"))


class EolAttributeRoundTripTest(unittest.TestCase):
    """eol/LFS 风格仓库：快照提交与摘要都按 Git 过滤后的内容比较。"""

    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.root = Path(self._temporary.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        _git(self.repo, "init", "-q", "-b", "main")
        _git(self.repo, "config", "user.email", "test@example.com")
        _git(self.repo, "config", "user.name", "test")
        _git(self.repo, "config", "core.autocrlf", "false")
        (self.repo / ".gitattributes").write_text(
            "*.py text eol=lf\n", encoding="utf-8"
        )
        (self.repo / "src").mkdir()
        (self.repo / "src" / "app.py").write_text("value = 1\n", encoding="utf-8")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "base")
        (self.repo / "src" / "app.py").write_bytes(b"value = 1\r\n")
        self.managed = self.root / "managed"
        self.managed.mkdir()
        self.events = SqliteEventStore(self.root / "events.sqlite3")

    def test_crlf_host_round_trips_through_normalized_digest(self) -> None:
        session = build_workspace_write_mode(
            WorkspaceWriteSpec(repo_root=self.repo, write_paths=("src",)),
            event_store=self.events,
            managed_root=self.managed,
        )
        self.addCleanup(session.close)
        agent_id, run_id = uuid4(), uuid4()
        candidate = session.prepare_root(agent_id=agent_id, run_id=run_id)
        self.assertEqual(
            session.scope_digest(self.repo), session.scope_digest(candidate)
        )

        (candidate / "src" / "app.py").write_text("value = 2\n", encoding="utf-8")
        base_commit = _git(candidate, "rev-parse", "HEAD")
        export = export_patch(worktree_path=candidate, base_commit=base_commit)
        request = WriteBackRequest(
            patch_json=export.patch_json,
            patch_digest=export.digest,
            source_agent_id=agent_id,
            run_id=run_id,
            base_commit=base_commit,
            baseline_scope_digest=session.scope_digest(self.repo),
            tested_scope_digest=session.scope_digest(candidate),
            candidate_worktree=candidate,
            test_receipt=_receipt(),
            test_exit_code=0,
            test_result_kind="success",
        )

        result = session.write_back(request)

        self.assertFalse(result.replayed)
        self.assertEqual(b"value = 2\r\n", (self.repo / "src" / "app.py").read_bytes())


def _write_digest(root: Path, scope: WriteScope) -> str:
    return write_scope_digest(root, scope)


def _imported_names(path: Path) -> tuple[str, ...]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            names.append(module)
            names.extend(f"{module}.{alias.name}" for alias in node.names)
    return tuple(name for name in names if name)


if __name__ == "__main__":
    unittest.main()
