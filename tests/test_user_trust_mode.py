"""``user_trust`` 运行时模式验收：挂载、扩围、MCP 授权复用与 OS 边界。

覆盖 issue #40 确认项：

* A 挂载树内读写，入口识别与低权限排除清单不适用；
* B 链接/junction 按实际路径核对挂载边界；
* C 范围外读取先审批后读，批准只增加指定目标、不产生写权限；
* D 工具面 = 用户装配项，模式不注册、不新增工具；
* E OS 边界不可用时宿主 runner 与 ``require_host_file_boundary`` 稳定拒绝；
* F 激活不接收档位或旧 ``host_trust`` 参数，是否进入本档只由 assembly 分派；
* G 会话内复用已配置挂载/工具/MCP 目的地/操作/数据授权，仅新增维度走审批；
* H 错误码精确、内容无关。

内置 ``read_file`` 用真实 ``WorkspacePathResolver`` 探针模拟：先
``authorize_read`` 取得 ``root``/``relative``，再经受限接口读正文。E1/E2 使用
真实实现，只有 OS 边界探针与内层 runner 用 fake。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from koawa_agent_v2.approval_decision import (
    ApprovalDecision,
    ApprovalSubjectKind,
)
from koawa_agent_v2.editing.tools import register_patch_tool
from koawa_agent_v2.errors import AgentError
from koawa_agent_v2.execution.loop import ToolExecutionContext, ToolExecutionResult
from koawa_agent_v2.model.protocol import ModelCallRef, ToolCallItem
from koawa_agent_v2.runtime.modes.user_trust import USER_TRUST_MODE, UserTrustMode
from koawa_agent_v2.runtime.modes.user_trust_tools import (
    UserTrustGateChannel,
    UserTrustRuntimeState,
    directory_gate,
    mcp_call_gate,
    read_gate,
    tool_surface_gate,
    write_gate,
)
from koawa_agent_v2.tools.repository import (
    RepositoryToolRegistry,
    register_read_file_tool,
    register_repository_tools,
)
from koawa_agent_v2.tools.workspace import WorkspacePathResolver
from koawa_agent_v2.verification.os_file_boundary import (
    BoundaryAvailability,
    HostBoundaryGuardedRunner,
)
from koawa_agent_v2.verification.runner import CommandRunnerError
from koawa_agent_v2.workspace.scope import ScopePathKind
from koawa_agent_v2.workspace.user_trust_mounts import (
    MountExpansionRequest,
    ReadTarget,
    UserTrustError,
)
from koawa_agent_v2.workspace.user_trust_session import (
    McpCallScope,
    McpExpansionRequest,
    McpGrant,
    UserTrustSession,
)

FILE = ScopePathKind.FILE
DIRECTORY = ScopePathKind.DIRECTORY
READ_BUDGET = 1_048_576
MCP_TOOL = "mcp__local__issue"
DEFAULT_GRANT = McpGrant(
    "local",
    destinations=("repo:org/project",),
    operations=("get_issue",),
    data_kinds=("diagnostic_text",),
)


def _read_decision(request, *, granted: bool = True) -> ApprovalDecision:
    return ApprovalDecision(
        ApprovalSubjectKind.READ_EXPANSION,
        uuid4(),
        uuid4(),
        1,
        granted,
        request.as_dict(),
    )


def _mcp_decision(request, *, granted: bool = True) -> ApprovalDecision:
    return ApprovalDecision(
        ApprovalSubjectKind.MCP_EXPANSION,
        uuid4(),
        uuid4(),
        1,
        granted,
        request.as_dict(),
    )


def _execute_tool(
    registry: RepositoryToolRegistry,
    name: str,
    arguments: dict[str, object],
) -> tuple[ToolExecutionResult, dict[str, object]]:
    model_turn_id = uuid4()
    context = ToolExecutionContext(
        run_id=uuid4(),
        model_turn_id=model_turn_id,
        model_round=1,
        call_ref=ModelCallRef(model_turn_id, "call-1"),
    )
    result = registry.execute(
        ToolCallItem(
            0,
            "tool-item",
            "call-1",
            name,
            json.dumps(arguments, separators=(",", ":")),
        ),
        context=context,
    )
    return result, json.loads(result.content)


class UserTrustModeTestCase(unittest.TestCase):
    """公共夹具：一个 base 下的 project 与 shared 两棵树。"""

    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.root = Path(self._temp.name).resolve()
        self.project = self.make_dir("project")
        self.shared = self.make_dir("shared")
        self.make_file("project/a.txt", "alpha")
        self.make_file("project/.env", "TOKEN=1")
        self.make_file("project/.git/config", "[core]")
        self.make_file("project/data.sqlite3", "db")
        self.make_file("project/__pycache__/x.pyc", "pyc")
        self.make_file("shared/a.txt", "outside")
        self.make_file("shared/schema.json", '{"schema":true}')
        self.make_file("shared/other.json", '{"other":true}')
        self.make_file("shared/sub/nested.json", '{"nested":true}')

    def tearDown(self) -> None:
        self._temp.cleanup()

    def make_dir(self, relative: str) -> Path:
        path = self.root.joinpath(*relative.split("/"))
        path.mkdir(parents=True, exist_ok=True)
        return path.resolve()

    def make_file(self, relative: str, data: str) -> Path:
        path = self.root.joinpath(*relative.split("/"))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(data, encoding="utf-8")
        return path

    def activate(self, **overrides: object) -> UserTrustMode:
        options: dict[str, object] = {
            "mount_declarations": ["project"],
            "base": self.root,
        }
        options.update(overrides)
        return UserTrustMode.activate(**options)  # type: ignore[arg-type]

    def activate_with_mcp(self, **overrides: object) -> UserTrustMode:
        options: dict[str, object] = {
            "assembled_tool_ids": [MCP_TOOL],
            "mcp_grants": [DEFAULT_GRANT],
        }
        options.update(overrides)
        return self.activate(**options)

    def mcp_scope(
        self,
        *,
        tool_id: str = MCP_TOOL,
        server_id: str = "local",
        destination: str = "repo:org/project",
        operation: str = "get_issue",
        data_kinds: tuple[str, ...] = ("diagnostic_text",),
    ) -> McpCallScope:
        return McpCallScope(
            tool_id=tool_id,
            server_id=server_id,
            destination=destination,
            operation=operation,
            data_kinds=data_kinds,
        )

    def error_code(self, action, *args: object, **kwargs: object) -> str:
        with self.assertRaises(UserTrustError) as caught:
            action(*args, **kwargs)
        return caught.exception.code

    def read_via_mode(
        self, mode: UserTrustMode, path: str, *, kind: ScopePathKind = FILE
    ) -> bytes:
        target = mode.authorize_read(path, kind=kind)
        with WorkspacePathResolver(target.root) as resolver:
            return resolver.read_bytes(target.relative, max_bytes=READ_BUDGET).data

    def make_directory_link(self, target: Path, link: Path) -> None:
        try:
            os.symlink(target, link, target_is_directory=True)
            return
        except (OSError, NotImplementedError):
            pass
        if os.name != "nt":
            raise unittest.SkipTest("directory link creation unavailable")
        completed = subprocess.run(
            ["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True,
            check=False,
        )
        is_junction = getattr(os.path, "isjunction", None)
        if completed.returncode == 0 and (
            is_junction is None or is_junction(link)
        ):
            return
        raise unittest.SkipTest("junction creation unavailable")


class MountReadWriteTest(UserTrustModeTestCase):
    """A：挂载即树内读写，低权限排除清单不适用。"""

    def test_mounted_file_reads_and_writes(self) -> None:
        mode = self.activate()
        self.assertEqual(USER_TRUST_MODE, mode.mode)
        self.assertEqual(1, len(mode.mounts))
        self.assertEqual(self.project, mode.mounts[0].root)
        self.assertEqual(self.root, Path(mode.base))
        self.assertEqual(self.root, Path(mode.session.base))
        self.assertEqual(b"alpha", self.read_via_mode(mode, "project/a.txt"))

        target = mode.authorize_write("project/a.txt")
        self.assertIsInstance(target, ReadTarget)
        self.assertTrue(target.exists)
        self.assertEqual("a.txt", target.relative)
        self.assertEqual(self.project, target.root)

    def test_mounted_new_file_is_writable(self) -> None:
        target = self.activate().authorize_write("project/new.txt")
        self.assertFalse(target.exists)
        self.assertEqual("new.txt", target.relative)
        self.assertEqual(self.project, target.root)

    def test_low_privilege_exclusions_do_not_apply(self) -> None:
        mode = self.activate()
        for relative in (".env", ".git/config", "data.sqlite3", "__pycache__/x.pyc"):
            with self.subTest(relative=relative):
                path = f"project/{relative}"
                target = mode.authorize_read(path)
                self.assertEqual(relative, target.relative)
                self.assertEqual(
                    (self.project / relative).read_bytes(),
                    self.read_via_mode(mode, path),
                )
                write_target = mode.authorize_write(path)
                self.assertEqual(relative, write_target.relative)
                self.assertEqual(self.project, write_target.root)

    def test_path_outside_mount_is_rejected_for_read_and_write(self) -> None:
        mode = self.activate()
        for path in ("shared/a.txt", str(self.shared / "a.txt")):
            with self.subTest(path=path):
                self.assertEqual(
                    "user_trust_path_outside_mount",
                    self.error_code(mode.authorize_read, path),
                )
                self.assertEqual(
                    "user_trust_path_outside_mount",
                    self.error_code(mode.authorize_write, path),
                )

    def test_covered_path_has_no_pending_request(self) -> None:
        mode = self.activate()
        self.assertIsNone(
            mode.request_read_expansion("project/a.txt", FILE, "already mounted")
        )

    def test_default_session_has_empty_tool_and_mcp_surface(self) -> None:
        mode = self.activate()
        self.assertIsInstance(mode.session, UserTrustSession)
        self.assertEqual(frozenset(), mode.tool_ids)
        self.assertEqual((), mode.mcp_grants)
        self.assertEqual((), mode.approved_expansions)


class ActualPathBoundaryTest(UserTrustModeTestCase):
    """B：链接与 junction 按解析后的实际位置核对。"""

    def test_link_escape_is_outside_mount(self) -> None:
        self.make_directory_link(self.shared, self.project / "link")
        mode = self.activate()
        for action in (mode.authorize_read, mode.authorize_write):
            with self.subTest(action=action.__name__):
                self.assertEqual(
                    "user_trust_path_outside_mount",
                    self.error_code(action, "project/link/schema.json"),
                )

    def test_link_into_mount_is_allowed_by_actual_path(self) -> None:
        link = self.shared / "link_in"
        try:
            os.symlink(self.project / ".env", link)
        except (OSError, NotImplementedError):
            self.skipTest("file symlink creation unavailable")

        mode = self.activate()
        target = mode.authorize_read("shared/link_in")
        self.assertEqual(self.project, target.root)
        self.assertEqual(".env", target.relative)
        self.assertEqual(b"TOKEN=1", self.read_via_mode(mode, "shared/link_in"))


class ExpansionApprovalTest(UserTrustModeTestCase):
    """C：范围外读取先审批后读，批准只增加指定目标。"""

    def test_unapproved_outside_read_yields_no_body(self) -> None:
        mode = self.activate()
        self.assertEqual(
            "user_trust_path_outside_mount",
            self.error_code(mode.authorize_read, "shared/schema.json"),
        )
        self.assertEqual(
            "user_trust_path_outside_mount",
            self.error_code(self.read_via_mode, mode, "shared/schema.json"),
        )

    def test_request_is_pending_until_approved(self) -> None:
        mode = self.activate()
        request = mode.request_read_expansion(
            "shared/schema.json", FILE, "inspect schema"
        )
        self.assertIsInstance(request, MountExpansionRequest)
        self.assertEqual("shared/schema.json", request.path)
        self.assertEqual(FILE, request.kind)
        self.assertEqual("inspect schema", request.purpose)
        self.assertEqual((), mode.approved_expansions)

        rejected = mode.apply_read_expansion(request, _read_decision(request, granted=False))
        self.assertIs(mode, rejected)
        self.assertEqual(mode.mounts, rejected.mounts)
        self.assertEqual((), rejected.approved_expansions)
        self.assertEqual(
            "user_trust_path_outside_mount",
            self.error_code(rejected.authorize_read, "shared/schema.json"),
        )
        self.assertEqual(
            "user_trust_path_outside_mount",
            self.error_code(self.read_via_mode, rejected, "shared/schema.json"),
        )

    def test_approval_adds_only_the_named_file(self) -> None:
        mode = self.activate()
        request = mode.request_read_expansion(
            "shared/schema.json", FILE, "inspect schema"
        )
        approved = mode.apply_read_expansion(request, _read_decision(request))
        self.assertIsNot(mode, approved)
        self.assertEqual((request,), approved.approved_expansions)
        self.assertEqual(mode.mounts, approved.mounts)
        self.assertEqual(mode.tool_ids, approved.tool_ids)
        self.assertEqual(mode.mcp_grants, approved.mcp_grants)
        self.assertEqual(
            b'{"schema":true}', self.read_via_mode(approved, "shared/schema.json")
        )

        self.assertEqual(
            "user_trust_path_outside_mount",
            self.error_code(approved.authorize_read, "shared/other.json"),
        )
        self.assertEqual(
            "user_trust_path_outside_mount",
            self.error_code(approved.authorize_read, "shared", kind=DIRECTORY),
        )
        self.assertEqual(
            "user_trust_path_outside_mount",
            self.error_code(approved.authorize_write, "shared/schema.json"),
        )
        self.assertEqual(
            "user_trust_path_outside_mount",
            self.error_code(mode.authorize_read, "shared/schema.json"),
        )
        self.assertIsNone(
            approved.request_read_expansion("shared/schema.json", FILE, "again")
        )

    def test_invalid_expansion_arguments_are_rejected(self) -> None:
        mode = self.activate()
        request = mode.request_read_expansion(
            "shared/schema.json", FILE, "inspect schema"
        )
        self.assertEqual(
            "invalid_user_trust_expansion",
            self.error_code(
                mode.apply_read_expansion, object(), _read_decision(request)
            ),
        )
        self.assertEqual(
            "invalid_user_trust_approval",
            self.error_code(mode.apply_read_expansion, request, "yes"),
        )

    def test_directory_approval_covers_only_that_subtree(self) -> None:
        mode = self.activate()
        request = mode.request_read_expansion(
            "shared/sub", DIRECTORY, "inspect subdirectory"
        )
        approved = mode.apply_read_expansion(request, _read_decision(request))
        self.assertEqual(
            b'{"nested":true}',
            self.read_via_mode(approved, "shared/sub/nested.json"),
        )
        target = approved.authorize_read("shared/sub", kind=DIRECTORY)
        self.assertEqual(DIRECTORY, target.kind)

        self.assertEqual(
            "user_trust_path_outside_mount",
            self.error_code(approved.authorize_read, "shared/other.json"),
        )
        self.assertEqual(
            "user_trust_path_outside_mount",
            self.error_code(approved.authorize_write, "shared/sub/nested.json"),
        )


class BuiltInReadGateWiringTest(UserTrustModeTestCase):
    """内置 ``read_file`` 必须经 mount gate 才能触碰 resolver。

    这是集成接线的最小可执行范式：``register_read_file_tool`` 已支持
    ``path_gate``，user_trust 集成必须传入由当前 mode 构造的 gate；扩围批准后
    用新 mode 重建注册表。``list_files``/``search_text``/git/patch 的同类 gate
    或 mount-bound resolver 见 wiring 要求。
    """

    def _gate(self, mode: UserTrustMode):
        return read_gate(mode)

    def _registry(self, mode: UserTrustMode) -> RepositoryToolRegistry:
        resolver = WorkspacePathResolver(self.root)
        registry = RepositoryToolRegistry(resolver)
        try:
            register_read_file_tool(
                registry, resolver, path_gate=self._gate(mode)
            )
        except BaseException:
            registry.close()
            raise
        return registry

    @staticmethod
    def _call(path: str) -> ToolCallItem:
        return ToolCallItem(
            0,
            "tool-item",
            "call-1",
            "read_file",
            json.dumps(
                {"path": path, "start_line": 1, "max_lines": 100},
                separators=(",", ":"),
            ),
        )

    def _read(
        self, registry: RepositoryToolRegistry, path: str
    ) -> tuple[ToolExecutionResult, dict[str, object]]:
        model_turn_id = uuid4()
        context = ToolExecutionContext(
            run_id=uuid4(),
            model_turn_id=model_turn_id,
            model_round=1,
            call_ref=ModelCallRef(model_turn_id, "call-1"),
        )
        result = registry.execute(self._call(path), context=context)
        return result, json.loads(result.content)

    def test_gate_denies_mount_external_read_before_resolver(self) -> None:
        mode = self.activate()
        with self._registry(mode) as registry:
            result, document = self._read(registry, "shared/schema.json")

        self.assertIs(True, result.is_error)
        self.assertEqual(
            "user_trust_path_outside_mount", document["error"]["code"]
        )
        self.assertNotIn("schema", result.content)

    def test_mounted_file_passes_the_same_gate(self) -> None:
        mode = self.activate()
        with self._registry(mode) as registry:
            result, document = self._read(registry, "project/a.txt")

        self.assertIs(False, result.is_error)
        self.assertEqual("alpha", document["content"])

    def test_approved_expansion_enables_exactly_that_file(self) -> None:
        mode = self.activate()
        request = mode.request_read_expansion(
            "shared/schema.json", FILE, "inspect schema"
        )
        approved = mode.apply_read_expansion(request, _read_decision(request))
        with self._registry(approved) as registry:
            allowed, allowed_document = self._read(
                registry, "shared/schema.json"
            )
            denied, denied_document = self._read(
                registry, "shared/other.json"
            )

        self.assertIs(False, allowed.is_error)
        self.assertEqual('{"schema":true}', allowed_document["content"])
        self.assertIs(True, denied.is_error)
        self.assertEqual(
            "user_trust_path_outside_mount", denied_document["error"]["code"]
        )


class BuiltInDirectoryGateWiringTest(UserTrustModeTestCase):
    """``list_files`` / ``search_text`` 同样必须先过挂载 gate。"""

    def _registry(self, mode: UserTrustMode) -> RepositoryToolRegistry:
        resolver = WorkspacePathResolver(self.root)
        registry = RepositoryToolRegistry(resolver)
        try:
            register_repository_tools(
                registry,
                resolver,
                read_gate=read_gate(mode),
                list_gate=directory_gate(mode),
                search_gate=directory_gate(mode),
            )
        except BaseException:
            registry.close()
            raise
        return registry

    def test_list_files_denies_mount_external_directory(self) -> None:
        mode = self.activate()
        with self._registry(mode) as registry:
            denied, denied_document = _execute_tool(
                registry,
                "list_files",
                {"path": "shared", "max_depth": 1, "max_entries": 10},
            )
            allowed, _ = _execute_tool(
                registry,
                "list_files",
                {"path": "project", "max_depth": 1, "max_entries": 10},
            )

        self.assertIs(True, denied.is_error)
        self.assertEqual(
            "user_trust_path_outside_mount", denied_document["error"]["code"]
        )
        self.assertIs(False, allowed.is_error)

    def test_search_text_denies_mount_external_directory(self) -> None:
        mode = self.activate()
        with self._registry(mode) as registry:
            denied, denied_document = _execute_tool(
                registry,
                "search_text",
                {
                    "query": "outside",
                    "path": "shared",
                    "max_depth": 1,
                    "max_files": 10,
                    "max_matches": 10,
                },
            )
            allowed, allowed_document = _execute_tool(
                registry,
                "search_text",
                {
                    "query": "alpha",
                    "path": "project",
                    "max_depth": 1,
                    "max_files": 10,
                    "max_matches": 10,
                },
            )

        self.assertIs(True, denied.is_error)
        self.assertEqual(
            "user_trust_path_outside_mount", denied_document["error"]["code"]
        )
        self.assertIs(False, allowed.is_error)
        self.assertEqual(1, len(allowed_document["matches"]))


class BuiltInPatchGateWiringTest(UserTrustModeTestCase):
    """``apply_patch`` 必须先过写权限 gate，再进入原子事务。"""

    def _registry(self, mode: UserTrustMode) -> RepositoryToolRegistry:
        resolver = WorkspacePathResolver(self.root)
        registry = RepositoryToolRegistry(resolver)
        try:
            register_patch_tool(
                registry, self.root, resolver, path_gate=write_gate(mode)
            )
        except BaseException:
            registry.close()
            raise
        return registry

    @staticmethod
    def _add_patch(path: str) -> str:
        return json.dumps(
            {
                "schema_version": 1,
                "changes": [
                    {
                        "operation": "add",
                        "path": path,
                        "content": "new\n",
                        "newline": "lf",
                        "utf8_bom": False,
                    }
                ],
            },
            separators=(",", ":"),
        )

    def test_patch_denies_mount_external_write_before_apply(self) -> None:
        mode = self.activate()
        with self._registry(mode) as registry:
            denied, denied_document = _execute_tool(
                registry,
                "apply_patch",
                {"patch_json": self._add_patch("shared/evil.txt")},
            )

        self.assertIs(True, denied.is_error)
        self.assertEqual(
            "user_trust_path_outside_mount", denied_document["error"]["code"]
        )
        self.assertFalse((self.shared / "evil.txt").exists())

    def test_patch_allows_mounted_write(self) -> None:
        mode = self.activate()
        with self._registry(mode) as registry:
            allowed, _ = _execute_tool(
                registry,
                "apply_patch",
                {"patch_json": self._add_patch("project/new.txt")},
            )

        self.assertIs(False, allowed.is_error)
        self.assertEqual("new\n", (self.project / "new.txt").read_text())


class ToolSurfaceTest(UserTrustModeTestCase):
    """D：工具面只能来自用户装配输入。"""

    def test_tool_surface_matches_assembled_ids(self) -> None:
        mode = self.activate(
            assembled_tool_ids=["read_file", "mcp__local__read"]
        )
        self.assertEqual(
            frozenset({"read_file", "mcp__local__read"}), mode.tool_ids
        )
        mode.assert_tool_assembled("read_file")
        mode.assert_tool_assembled("mcp__local__read")
        self.assertEqual(
            "tool_not_assembled",
            self.error_code(mode.assert_tool_assembled, "mcp__proposed"),
        )
        self.assertFalse(hasattr(mode, "register"))
        self.assertFalse(hasattr(mode, "add_tool"))

    def test_duplicate_tool_ids_collapse(self) -> None:
        mode = self.activate(assembled_tool_ids=["read_file", "read_file"])
        self.assertEqual(frozenset({"read_file"}), mode.tool_ids)

    def test_invalid_tool_surfaces_are_rejected(self) -> None:
        for value in (
            None,
            "read_file",
            b"read_file",
            [""],
            ["bad\nid"],
            ["x" * 129],
            [1],
        ):
            with self.subTest(value=value):
                self.assertEqual(
                    "invalid_user_trust_tool_surface",
                    self.error_code(self.activate, assembled_tool_ids=value),
                )


class _SpyRunner:
    """内层宿主 runner；记录是否被调用并返回哨兵值。"""

    def __init__(self) -> None:
        self.validate_calls = 0
        self.run_calls = 0
        self.sentinel = object()
        self.release_contract = "sentinel-contract"

    @property
    def profile_ids(self) -> tuple[str, ...]:
        return ("pytest",)

    def validate_profile(self, profile_id: str) -> None:
        self.validate_calls += 1

    def run(self, profile_id: str, *, progress_guard=None, execution_id=None):
        self.run_calls += 1
        return self.sentinel


class _AvailableBoundary:
    def availability(self) -> BoundaryAvailability:
        return BoundaryAvailability(True)


class _ExplicitlyUnavailableBoundary:
    def availability(self) -> BoundaryAvailability:
        return BoundaryAvailability(False)


class _BrokenBoundary:
    availability = "not callable"


class _LyingBoundary:
    def availability(self) -> bool:  # type: ignore[override]
        return True


class _RaisingBoundary:
    def availability(self) -> BoundaryAvailability:
        raise RuntimeError("probe exploded")


class HostBoundaryGateTest(UserTrustModeTestCase):
    """E：OS 边界不可用时稳定拒绝，绝不以宿主完整权限运行。"""

    def test_unavailable_boundary_blocks_runner_before_delegation(self) -> None:
        mode = self.activate()
        spy = _SpyRunner()
        guarded = mode.guard_host_runner(spy)
        self.assertIsInstance(guarded, HostBoundaryGuardedRunner)

        for action in (guarded.validate_profile, guarded.run):
            with self.subTest(action=action.__name__):
                with self.assertRaises(CommandRunnerError) as caught:
                    action("pytest")
                self.assertEqual(
                    "os_file_boundary_unavailable", caught.exception.code
                )
        self.assertEqual(0, spy.validate_calls)
        self.assertEqual(0, spy.run_calls)

        with self.assertRaises(CommandRunnerError) as caught:
            mode.require_host_file_boundary()
        self.assertEqual("os_file_boundary_unavailable", caught.exception.code)

    def test_explicit_false_boundary_fails_closed(self) -> None:
        mode = self.activate(
            host_file_boundary=_ExplicitlyUnavailableBoundary()
        )
        spy = _SpyRunner()
        guarded = mode.guard_host_runner(spy)
        with self.assertRaises(CommandRunnerError) as caught:
            guarded.run("pytest")
        self.assertEqual("os_file_boundary_unavailable", caught.exception.code)
        self.assertEqual(0, spy.validate_calls)
        self.assertEqual(0, spy.run_calls)
        with self.assertRaises(CommandRunnerError) as caught:
            mode.require_host_file_boundary()
        self.assertEqual("os_file_boundary_unavailable", caught.exception.code)

    def test_available_boundary_delegates_and_preserves_attributes(self) -> None:
        mode = self.activate(host_file_boundary=_AvailableBoundary())
        spy = _SpyRunner()
        guarded = mode.guard_host_runner(spy)

        self.assertEqual(("pytest",), guarded.profile_ids)
        guarded.validate_profile("pytest")
        self.assertIs(spy.sentinel, guarded.run("pytest"))
        self.assertEqual(1, spy.validate_calls)
        self.assertEqual(1, spy.run_calls)
        self.assertEqual("sentinel-contract", guarded.release_contract)
        mode.require_host_file_boundary()

    def test_invalid_boundary_is_rejected_at_activation(self) -> None:
        for value in (object(), _BrokenBoundary()):
            with self.subTest(value=value):
                self.assertEqual(
                    "invalid_user_trust_boundary",
                    self.error_code(self.activate, host_file_boundary=value),
                )

    def test_non_conforming_availability_fails_closed(self) -> None:
        mode = self.activate(host_file_boundary=_LyingBoundary())
        with self.assertRaises(CommandRunnerError) as caught:
            mode.require_host_file_boundary()
        self.assertEqual("os_file_boundary_unavailable", caught.exception.code)
        # 探针结论只接受明确的 bool；非 bool 在构造阶段即被拒绝。
        with self.assertRaises(TypeError):
            BoundaryAvailability("yes")  # type: ignore[arg-type]

    def test_raising_probe_fails_closed_without_calling_runner(self) -> None:
        mode = self.activate(host_file_boundary=_RaisingBoundary())
        spy = _SpyRunner()
        guarded = mode.guard_host_runner(spy)
        for action in (guarded.validate_profile, guarded.run):
            with self.subTest(action=action.__name__):
                with self.assertRaises(CommandRunnerError) as caught:
                    action("pytest")
                self.assertEqual(
                    "os_file_boundary_unavailable", caught.exception.code
                )
        self.assertEqual(0, spy.validate_calls)
        self.assertEqual(0, spy.run_calls)

    def test_os_file_boundary_module_import_does_not_pull_sandbox(self) -> None:
        source_root = Path(__file__).resolve().parents[1] / "src"
        env = dict(os.environ)
        inherited = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = (
            str(source_root) + os.pathsep + inherited
            if inherited
            else str(source_root)
        )
        script = (
            "import sys\n"
            "import koawa_agent_v2.verification.os_file_boundary\n"
            "loaded = sorted(\n"
            "    name for name in sys.modules\n"
            "    if name == 'koawa_agent_v2.sandbox'\n"
            "    or name.startswith('koawa_agent_v2.sandbox.')\n"
            ")\n"
            "assert not loaded, loaded\n"
        )
        completed = subprocess.run(
            [sys.executable, "-c", script],
            cwd=str(self.root),
            env=env,
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )
        self.assertEqual(0, completed.returncode, completed.stderr)


class NoImplicitConversionTest(UserTrustModeTestCase):
    """F：激活不接收档位/旧 ``host_trust``；选择只由 assembly 分派。"""

    def test_activation_rejects_mode_and_legacy_trust_arguments(self) -> None:
        for kwargs in (
            {"workspace_mode": USER_TRUST_MODE},
            {"workspace_mode": "read_only"},
            {"workspace_mode": None},
            {"host_trust": "user_confirmed"},
            {"host_trust": None},
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(TypeError):
                    UserTrustMode.activate(
                        mount_declarations=["project"],
                        base=self.root,
                        **kwargs,
                    )

    def test_activation_is_unconditional_once_selected(self) -> None:
        mode = self.activate()
        self.assertEqual(USER_TRUST_MODE, mode.mode)
        self.assertEqual(1, len(mode.mounts))
        self.assertEqual(self.project, mode.mounts[0].root)

    def test_activation_still_requires_mounts(self) -> None:
        self.assertEqual(
            "user_trust_mounts_required",
            self.error_code(self.activate, mount_declarations=None),
        )


class MountDeclarationErrorTest(UserTrustModeTestCase):
    """G：挂载声明为空、缺失、非目录与类型错误的稳定错误码。"""

    def test_empty_declarations_require_mounts(self) -> None:
        for value in (None, [], ()):
            with self.subTest(value=value):
                self.assertEqual(
                    "user_trust_mounts_required",
                    self.error_code(self.activate, mount_declarations=value),
                )

    def test_bare_string_is_invalid_mount_type(self) -> None:
        for value in ("project", "", b"project"):
            with self.subTest(value=value):
                self.assertEqual(
                    "invalid_user_trust_mounts",
                    self.error_code(self.activate, mount_declarations=value),
                )

    def test_non_iterable_declaration_is_invalid(self) -> None:
        self.assertEqual(
            "invalid_user_trust_mounts",
            self.error_code(self.activate, mount_declarations=42),
        )

    def test_empty_item_is_invalid(self) -> None:
        self.assertEqual(
            "invalid_user_trust_mounts",
            self.error_code(self.activate, mount_declarations=[""]),
        )

    def test_iterable_declarations_are_materialized(self) -> None:
        mode = self.activate(
            mount_declarations=(item for item in ["project"])
        )
        self.assertEqual(1, len(mode.mounts))

    def test_missing_mount_is_rejected(self) -> None:
        self.assertEqual(
            "user_trust_mount_not_found",
            self.error_code(self.activate, mount_declarations=["missing"]),
        )

    def test_file_mount_is_not_a_directory(self) -> None:
        self.make_file("plain.txt", "x")
        self.assertEqual(
            "user_trust_mount_not_directory",
            self.error_code(self.activate, mount_declarations=["plain.txt"]),
        )


class SessionReuseTest(UserTrustModeTestCase):
    """G：会话内复用已配置授权，仅新增维度进入扩围审批。"""

    def test_configured_mount_tool_and_mcp_authorization_pass(self) -> None:
        mode = self.activate_with_mcp()
        self.assertIsInstance(mode.session, UserTrustSession)
        self.assertEqual(frozenset({MCP_TOOL}), mode.tool_ids)
        self.assertEqual((DEFAULT_GRANT,), mode.mcp_grants)
        mode.assert_tool_assembled(MCP_TOOL)
        self.assertEqual(b"alpha", self.read_via_mode(mode, "project/a.txt"))
        self.assertEqual(self.project, mode.authorize_write("project/a.txt").root)
        self.assertIsNone(mode.authorize_mcp_call(self.mcp_scope()))

    def test_new_destination_requests_only_the_destination(self) -> None:
        mode = self.activate_with_mcp()
        request = mode.authorize_mcp_call(
            self.mcp_scope(destination="repo:org/other")
        )
        self.assertIsInstance(request, McpExpansionRequest)
        self.assertEqual("local", request.server_id)
        self.assertEqual(("repo:org/other",), request.destinations)
        self.assertEqual((), request.operations)
        self.assertEqual((), request.data_kinds)
        self.assertEqual(
            {
                "server_id": "local",
                "destinations": ["repo:org/other"],
                "operations": [],
                "data_kinds": [],
            },
            request.as_dict(),
        )

    def test_new_operation_requests_only_the_operation(self) -> None:
        request = self.activate_with_mcp().authorize_mcp_call(
            self.mcp_scope(operation="create_comment")
        )
        self.assertIsNotNone(request)
        self.assertEqual((), request.destinations)
        self.assertEqual(("create_comment",), request.operations)
        self.assertEqual((), request.data_kinds)

    def test_new_data_kind_requests_only_the_data_kind(self) -> None:
        request = self.activate_with_mcp().authorize_mcp_call(
            self.mcp_scope(data_kinds=("project_patch",))
        )
        self.assertIsNotNone(request)
        self.assertEqual((), request.destinations)
        self.assertEqual((), request.operations)
        self.assertEqual(("project_patch",), request.data_kinds)

    def test_mixed_scope_requests_only_new_parts(self) -> None:
        request = self.activate_with_mcp().authorize_mcp_call(
            self.mcp_scope(
                destination="repo:org/other",
                operation="create_comment",
                data_kinds=("diagnostic_text", "project_patch"),
            )
        )
        self.assertIsNotNone(request)
        self.assertEqual(("repo:org/other",), request.destinations)
        self.assertEqual(("create_comment",), request.operations)
        self.assertEqual(("project_patch",), request.data_kinds)

    def test_rejection_keeps_the_original_session(self) -> None:
        mode = self.activate_with_mcp()
        request = mode.authorize_mcp_call(
            self.mcp_scope(destination="repo:org/other")
        )
        rejected = mode.apply_mcp_expansion(request, _mcp_decision(request, granted=False))
        self.assertIs(mode, rejected)
        self.assertIs(mode.session, rejected.session)
        self.assertEqual(mode.mcp_grants, rejected.mcp_grants)
        again = rejected.authorize_mcp_call(
            self.mcp_scope(destination="repo:org/other")
        )
        self.assertEqual(request, again)

    def test_approval_adds_only_the_named_dimension(self) -> None:
        mode = self.activate_with_mcp()
        request = mode.authorize_mcp_call(
            self.mcp_scope(destination="repo:org/other")
        )
        approved = mode.apply_mcp_expansion(request, _mcp_decision(request))
        self.assertIsNot(mode, approved)
        self.assertIsNot(mode.session, approved.session)
        self.assertEqual((DEFAULT_GRANT,), mode.mcp_grants)
        self.assertEqual(mode.mounts, approved.mounts)
        self.assertEqual(mode.tool_ids, approved.tool_ids)
        self.assertEqual(mode.approved_expansions, approved.approved_expansions)

        self.assertEqual(1, len(approved.mcp_grants))
        merged = approved.mcp_grants[0]
        self.assertEqual(
            ("repo:org/other", "repo:org/project"), merged.destinations
        )
        self.assertEqual(("get_issue",), merged.operations)
        self.assertEqual(("diagnostic_text",), merged.data_kinds)

        self.assertIsNone(
            approved.authorize_mcp_call(
                self.mcp_scope(destination="repo:org/other")
            )
        )
        self.assertIsNone(approved.authorize_mcp_call(self.mcp_scope()))
        third = approved.authorize_mcp_call(
            self.mcp_scope(destination="repo:org/third")
        )
        self.assertEqual(("repo:org/third",), third.destinations)
        original = mode.authorize_mcp_call(
            self.mcp_scope(destination="repo:org/other")
        )
        self.assertEqual(("repo:org/other",), original.destinations)

    def test_approval_for_data_kind_does_not_unlock_other_kinds(self) -> None:
        mode = self.activate_with_mcp()
        request = mode.authorize_mcp_call(
            self.mcp_scope(data_kinds=("project_patch",))
        )
        approved = mode.apply_mcp_expansion(request, _mcp_decision(request))
        self.assertIsNone(
            approved.authorize_mcp_call(
                self.mcp_scope(data_kinds=("project_patch",))
            )
        )
        self.assertIsNone(
            approved.authorize_mcp_call(
                self.mcp_scope(data_kinds=("diagnostic_text",))
            )
        )
        other = approved.authorize_mcp_call(
            self.mcp_scope(data_kinds=("environment_dump",))
        )
        self.assertEqual(("environment_dump",), other.data_kinds)

    def test_mount_read_does_not_grant_mcp_data_authorization(self) -> None:
        mode = self.activate_with_mcp()
        self.assertEqual(b"alpha", self.read_via_mode(mode, "project/a.txt"))
        request = mode.authorize_mcp_call(
            self.mcp_scope(data_kinds=("project_patch",))
        )
        self.assertIsNotNone(request)
        self.assertEqual((), request.destinations)
        self.assertEqual((), request.operations)
        self.assertEqual(("project_patch",), request.data_kinds)

    def test_outside_mount_read_is_still_per_target(self) -> None:
        mode = self.activate_with_mcp()
        self.assertEqual(
            "user_trust_path_outside_mount",
            self.error_code(mode.authorize_read, "shared/schema.json"),
        )
        request = mode.request_read_expansion(
            "shared/schema.json", FILE, "inspect schema"
        )
        approved = mode.apply_read_expansion(request, _read_decision(request))
        self.assertEqual(
            b'{"schema":true}', self.read_via_mode(approved, "shared/schema.json")
        )
        self.assertEqual(
            "user_trust_path_outside_mount",
            self.error_code(approved.authorize_read, "shared/other.json"),
        )
        self.assertEqual(mode.mcp_grants, approved.mcp_grants)
        self.assertEqual(mode.tool_ids, approved.tool_ids)
        self.assertIsNone(approved.authorize_mcp_call(self.mcp_scope()))

    def test_multiple_grants_for_one_server_merge(self) -> None:
        mode = self.activate(
            assembled_tool_ids=[MCP_TOOL],
            mcp_grants=[
                McpGrant("local", destinations=("repo:org/project",)),
                McpGrant("local", operations=("get_issue",)),
                McpGrant("local", data_kinds=("diagnostic_text",)),
            ],
        )
        self.assertEqual(1, len(mode.mcp_grants))
        grant = mode.mcp_grants[0]
        self.assertEqual(("repo:org/project",), grant.destinations)
        self.assertEqual(("get_issue",), grant.operations)
        self.assertEqual(("diagnostic_text",), grant.data_kinds)
        self.assertIsNone(mode.authorize_mcp_call(self.mcp_scope()))


class McpAuthorizationErrorTest(UserTrustModeTestCase):
    """H：MCP 授权错误的稳定错误码。"""

    def test_unassembled_mcp_tool_is_rejected(self) -> None:
        mode = self.activate(
            assembled_tool_ids=["read_file"],
            mcp_grants=[DEFAULT_GRANT],
        )
        self.assertEqual(
            "tool_not_assembled",
            self.error_code(mode.authorize_mcp_call, self.mcp_scope()),
        )

    def test_invalid_scope_type_is_rejected(self) -> None:
        mode = self.activate_with_mcp()
        self.assertEqual(
            "invalid_user_trust_mcp_scope",
            self.error_code(mode.authorize_mcp_call, object()),
        )

    def test_invalid_scope_fields_are_rejected(self) -> None:
        cases = (
            (
                dict(tool_id="", server_id="local", destination="d", operation="o"),
                "invalid_user_trust_mcp_scope",
            ),
            (
                dict(tool_id=MCP_TOOL, server_id="", destination="d", operation="o"),
                "invalid_user_trust_mcp_scope",
            ),
            (
                dict(tool_id=MCP_TOOL, server_id="local", destination="", operation="o"),
                "invalid_user_trust_mcp_scope",
            ),
            (
                dict(tool_id=MCP_TOOL, server_id="local", destination="d", operation=""),
                "invalid_user_trust_mcp_scope",
            ),
            (
                dict(
                    tool_id=MCP_TOOL,
                    server_id="local",
                    destination="d",
                    operation="o",
                    data_kinds=[""],
                ),
                "invalid_user_trust_mcp_scope",
            ),
            (
                dict(
                    tool_id=MCP_TOOL,
                    server_id="local",
                    destination="d",
                    operation="o",
                    data_kinds="text",
                ),
                "invalid_user_trust_mcp_scope",
            ),
        )
        for kwargs, code in cases:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(UserTrustError) as caught:
                    McpCallScope(**kwargs)
                self.assertEqual(code, caught.exception.code)

    def test_invalid_grants_are_rejected_at_activation(self) -> None:
        for value in ("local", b"local", [object()], 42):
            with self.subTest(value=value):
                self.assertEqual(
                    "invalid_user_trust_mcp_grant",
                    self.error_code(
                        self.activate,
                        assembled_tool_ids=[MCP_TOOL],
                        mcp_grants=value,
                    ),
                )
        with self.assertRaises(UserTrustError) as caught:
            McpGrant("")
        self.assertEqual("invalid_user_trust_mcp_grant", caught.exception.code)

    def test_invalid_expansions_are_rejected(self) -> None:
        mode = self.activate_with_mcp()
        request = mode.authorize_mcp_call(
            self.mcp_scope(destination="repo:org/other")
        )
        self.assertEqual(
            "invalid_user_trust_mcp_expansion",
            self.error_code(
                mode.apply_mcp_expansion, object(), _mcp_decision(request)
            ),
        )
        self.assertEqual(
            "invalid_user_trust_approval",
            self.error_code(mode.apply_mcp_expansion, request, "yes"),
        )
        with self.assertRaises(UserTrustError) as caught:
            McpExpansionRequest("", destinations=("repo:org/other",))
        self.assertEqual(
            "invalid_user_trust_mcp_expansion", caught.exception.code
        )

    def test_error_text_and_str_are_code_only(self) -> None:
        mode = self.activate()
        with self.assertRaises(UserTrustError) as caught:
            mode.authorize_read("shared/schema.json")
        self.assertEqual("user_trust_path_outside_mount", caught.exception.code)
        self.assertEqual(caught.exception.code, str(caught.exception))
        self.assertNotIn(str(self.root), str(caught.exception))


class ImmutableModeTest(UserTrustModeTestCase):
    """模式与会话在构造后都不接受状态写入。"""

    def test_mode_rejects_attribute_writes(self) -> None:
        mode = self.activate()
        with self.assertRaises(AttributeError):
            mode._session = mode.session
        with self.assertRaises(AttributeError):
            mode._boundary = object()
        with self.assertRaises(AttributeError):
            mode.extra = 1

    def test_session_rejects_attribute_writes(self) -> None:
        mode = self.activate()
        with self.assertRaises(AttributeError):
            mode.session._tool_ids = frozenset({"injected"})


class ToolGateStableCodeTest(UserTrustModeTestCase):
    """工具层 gate 的稳定结果码：base 外挂载、未装配工具、待审批的 MCP 扩围。"""

    def _state(self, mode: UserTrustMode) -> UserTrustRuntimeState:
        state = UserTrustRuntimeState(UserTrustGateChannel())
        state.mode = mode
        return state

    def _gate_code(self, gate, path: str) -> str:
        result = gate(path)
        self.assertIsNotNone(result)
        self.assertTrue(result.is_error)
        self.assertNotIn(str(self.root), result.content)
        return json.loads(result.content)["error"]["code"]

    def test_mount_outside_base_is_refused_by_every_file_gate(self) -> None:
        # base 是 project；显式挂载指向 base 之外的 shared。
        mode = self.activate(mount_declarations=[str(self.shared)], base=self.project)
        for label, gate, path in (
            ("read", read_gate(mode), self.shared / "a.txt"),
            ("directory", directory_gate(mode), self.shared),
            ("write", write_gate(mode), self.shared / "a.txt"),
        ):
            with self.subTest(gate=label):
                self.assertEqual(
                    "user_trust_mount_outside_base_unsupported",
                    self._gate_code(gate, str(path)),
                )

    def test_mount_inside_base_passes_every_file_gate(self) -> None:
        mode = self.activate()
        self.assertIsNone(read_gate(mode)(str(self.project / "a.txt")))
        self.assertIsNone(directory_gate(mode)(str(self.project)))
        self.assertIsNone(write_gate(mode)(str(self.project / "a.txt")))

    def test_tool_outside_the_assembled_surface_is_refused(self) -> None:
        mode = self.activate(assembled_tool_ids=["read_file"])
        gate = tool_surface_gate(self._state(mode))
        with self.assertRaises(AgentError) as raised:
            gate(SimpleNamespace(name="run_shell_command"))
        self.assertEqual("user_trust_tool_not_assembled", raised.exception.code)
        # 用户装配过的工具，以及装配层注册的检索工具，都放行。
        gate(SimpleNamespace(name="read_file"))
        gate(SimpleNamespace(name="recall_history"))

    def test_uncovered_mcp_dimension_needs_an_expansion_approval(self) -> None:
        gate = mcp_call_gate(self._state(self.activate_with_mcp()))
        server = SimpleNamespace(server_id="local")
        call = SimpleNamespace(name=MCP_TOOL)
        # 工具已绑定，但它的操作不在授权清单里。
        binding = SimpleNamespace(tool_name="list_issues")
        with self.assertRaises(AgentError) as raised:
            gate(server, binding, call)
        self.assertEqual("user_trust_mcp_expansion_required", raised.exception.code)
        # 负向对照：全维度已覆盖的调用放行。
        self.assertIsNone(gate(server, SimpleNamespace(tool_name="get_issue"), call))


if __name__ == "__main__":
    unittest.main()
