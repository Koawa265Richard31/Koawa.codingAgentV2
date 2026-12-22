"""sandbox_write 的真实容器链路(#52)。

仓库工具、候选的 Git 命令和测试在断网容器里对同一个候选执行。需要本机
Docker 和带 Git 的运行镜像:``docker build -f docker/agent-runtime.Dockerfile
-t koawa-agent-runtime:local .``。缺任何一项整组跳过。

容器确实执行过的证据取自沙箱分配账本:每个 worker 请求对应一次
``sandbox.container-started.v1``,结束时全部 ``released``。
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from unittest.mock import patch
from uuid import UUID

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
from koawa_agent_v2.runtime.config import (
    PolicyConfig,
    ProviderConfig,
    RuntimeConfig,
    SandboxConfig,
    SandboxRunner,
    TestProfileConfig,
    WorkspaceMode,
)
from koawa_agent_v2.sandbox.workspace_tools import SandboxWorkspaceTools


IMAGE_REFERENCE = "koawa-agent-runtime:local"
BROKEN = "def add(left, right):\n    return left - right\n"
FIXED_LINE = "    return left + right  # fixed"
TEST = (
    "import unittest\n"
    "from app import add\n\n"
    "class AppTest(unittest.TestCase):\n"
    "    def test_add(self):\n"
    "        self.assertEqual(5, add(2, 3))\n"
)


def _image_id() -> str:
    executable = shutil.which("docker")
    if executable is None:
        raise unittest.SkipTest("docker_executable_unavailable")
    try:
        completed = subprocess.run(
            (executable, "image", "inspect", IMAGE_REFERENCE, "--format", "{{.Id}}"),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            check=False,
            shell=False,
        )
    except (OSError, subprocess.SubprocessError):
        raise unittest.SkipTest("docker_unavailable") from None
    image_id = completed.stdout.strip()
    if completed.returncode != 0 or not image_id.startswith("sha256:"):
        raise unittest.SkipTest("runtime_image_not_built")
    return image_id


def _init_repo(root: Path) -> None:
    executable = shutil.which("git")
    if executable is None:
        raise unittest.SkipTest("git is not installed")
    for arguments in (
        ("init", "-q"),
        ("config", "user.email", "container@example.invalid"),
        ("config", "user.name", "Container Fixture"),
        ("config", "core.fsmonitor", "false"),
        ("config", "core.autocrlf", "false"),
        ("config", "core.filemode", "false"),
        ("add", "--all"),
        ("commit", "-qm", "fixture baseline"),
    ):
        subprocess.run(
            (executable, "-C", str(root), *arguments),
            check=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            shell=False,
        )


def _header(request: ModelRequest, response_id: str, sequence: int) -> StreamHeader:
    return StreamHeader(
        request.model_turn_id, request.provider, response_id, sequence, sequence
    )


def _stream(
    request: ModelRequest,
    item: ToolCallItem | AssistantTextItem,
    finish: FinishReason,
    response_id: str,
) -> tuple[ModelStreamEvent, ...]:
    kind = (
        OutputKind.TOOL_CALL if isinstance(item, ToolCallItem) else OutputKind.ASSISTANT_TEXT
    )
    started = (
        ItemStarted(
            _header(request, response_id, 1), 0, item.item_id, kind, item.call_id, item.name
        )
        if isinstance(item, ToolCallItem)
        else ItemStarted(_header(request, response_id, 1), 0, item.item_id, kind)
    )
    turn = ModelTurn(
        request.model_turn_id, request.provider, request.model, response_id, (item,), finish
    )
    return (
        TurnStarted(_header(request, response_id, 0), request.model),
        started,
        ItemCompleted(_header(request, response_id, 2), item),
        TurnCompleted(_header(request, response_id, 3), turn),
    )


def _call(name: str, arguments: dict[str, object], call_id: str) -> ToolCallItem:
    return ToolCallItem(
        0, f"item-{call_id}", call_id, name, json.dumps(arguments, separators=(",", ":"))
    )


def _result(request: ModelRequest, call_id: str) -> tuple[dict[str, object], bool]:
    item = next(
        value
        for value in request.input_items
        if isinstance(value, ToolResultMessage) and value.call_ref.call_id == call_id
    )
    return json.loads(item.content), item.is_error


def _outcome(document: dict[str, object]) -> str | None:
    """读出测试结论;回执各代把它放在不同位置。"""

    if isinstance(document.get("verdict"), str):
        return document["verdict"]
    receipt = document.get("receipt")
    if isinstance(receipt, dict) and isinstance(receipt.get("verdict"), str):
        return receipt["verdict"]
    diagnostics = document.get("diagnostics") or document.get("diagnostic")
    if isinstance(diagnostics, dict):
        embedded = diagnostics.get("receipt")
        if isinstance(embedded, dict) and isinstance(embedded.get("verdict"), str):
            return embedded["verdict"]
        if isinstance(diagnostics.get("outcome"), str):
            return diagnostics["outcome"]
    if isinstance(document.get("outcome"), str):
        return document["outcome"]
    return None


class _ScriptedModel:
    """先让测试失败,读文件、打补丁、再测、看 Git 视图、交付;之后只回一句话。"""

    def __init__(self) -> None:
        self.round = 0
        self.requests: list[ModelRequest] = []

    def _accepted(self, call_id: str, *checks) -> dict[str, object]:
        document, is_error = _result(self.requests[-1], call_id)
        if is_error:
            raise AssertionError(document)
        for check in checks:
            if not check(document):
                raise AssertionError(document)
        return document

    def stream(self, request: ModelRequest):
        self.requests.append(request)
        self.round += 1
        turn = self.round
        if turn > 8:
            return _stream(
                request,
                AssistantTextItem(0, "delivery", "Delivery status received."),
                FinishReason.STOP,
                f"delivery-{turn}",
            )

        def tool(call_id, next_name, next_arguments):
            return _stream(
                request,
                _call(next_name, next_arguments, call_id),
                FinishReason.TOOL_CALLS,
                f"r{turn}",
            )

        if turn == 1:
            return _stream(
                request,
                _call("run_test_profile", {"profile_id": "unit"}, "test-before"),
                FinishReason.TOOL_CALLS,
                "r1",
            )
        if turn == 2:
            before = self._accepted(
                "test-before", lambda document: _outcome(document) == "failed"
            )
            del before
            return tool(
                "read", "read_file", {"path": "app.py", "start_line": 1, "max_lines": 50}
            )
        if turn == 3:
            read = self._accepted("read", lambda document: "left - right" in document["content"])
            patch = json.dumps(
                {
                    "schema_version": 1,
                    "changes": [
                        {
                            "operation": "update",
                            "path": "app.py",
                            "base_sha256": read["sha256"],
                            "hunks": [
                                {
                                    "old_start": 2,
                                    "old_lines": ["    return left - right"],
                                    "new_lines": [FIXED_LINE],
                                }
                            ],
                        }
                    ],
                },
                separators=(",", ":"),
            )
            return _stream(
                request,
                _call("apply_patch", {"patch_json": patch}, "patch"),
                FinishReason.TOOL_CALLS,
                "r3",
            )
        if turn == 4:
            self._accepted("patch", lambda document: document["changed_files"] == 1)
            return _stream(
                request,
                _call("run_test_profile", {"profile_id": "unit"}, "test-after"),
                FinishReason.TOOL_CALLS,
                "r4",
            )
        if turn == 5:
            self._accepted("test-after", lambda document: _outcome(document) == "passed")
            return tool("status", "git_status", {})
        if turn == 6:
            self._accepted(
                "status", lambda document: document["agent_changed_paths"] == ["app.py"]
            )
            return tool("diff", "git_diff", {})
        if turn == 7:
            self._accepted("diff", lambda document: FIXED_LINE in document["diff"])
            return _stream(
                request,
                _call("finalize_task", {}, "finalize"),
                FinishReason.TOOL_CALLS,
                "r7",
            )
        self._accepted("finalize", lambda document: document["test"]["outcome"] == "passed")
        return _stream(
            request,
            AssistantTextItem(0, "final", "fixed and verified"),
            FinishReason.STOP,
            "r8",
        )


class SandboxWorkspaceContainerTest(unittest.TestCase):
    def test_tools_git_views_and_tests_run_in_containers_against_one_candidate(self) -> None:
        image_id = _image_id()
        with tempfile.TemporaryDirectory(prefix="koawa-swt-docker-") as temporary:
            base = Path(temporary)
            root = base / "repo"
            root.mkdir()
            file = root / "app.py"
            file.write_text(BROKEN, encoding="utf-8")
            (root / "test_app.py").write_text(TEST, encoding="utf-8")
            _init_repo(root)
            profile = TestProfileConfig(
                "unit",
                ("/usr/local/bin/python", "-B", "-m", "unittest", "test_app"),
                profile_version="v1",
                release_mode="detailed",
                audience_policy_ref="audience/fixture",
                environment_ref="env/fixture-container",
                scratch_policy_ref="scratch/fixture",
            )
            config = RuntimeConfig(
                repo=root,
                db=base / "state" / "agent.sqlite3",
                provider=ProviderConfig("http://127.0.0.1:1/v1", "P0_TEST_KEY", "test-model"),
                sandbox=SandboxConfig(runner=SandboxRunner.DOCKER, image_id=image_id),
                test_profiles=(profile,),
                policy=PolicyConfig(),
                system_prompt="Repair the failing test and finalize evidence.",
                workspace_mode=WorkspaceMode.SANDBOX_WRITE,
            )
            model = _ScriptedModel()
            operations: list[str] = []
            original = SandboxWorkspaceTools.request

            def recording(self, document, **options):
                # 只记录,不改行为:请求仍由真实的容器链路处理。
                operation = document["operation"]
                name = (
                    f"repository_tool:{document['name']}"
                    if operation == "repository_tool" else operation
                )
                operations.append(name)
                return original(self, document, **options)

            def ledger(event_type_prefix: str) -> Counter:
                types: Counter = Counter()
                position = 0
                while True:
                    events = app.assembled.store.read_all(after_position=position, limit=500)
                    types.update(
                        event.event_type for event in events
                        if event.event_type.startswith(event_type_prefix)
                    )
                    if len(events) < 500:
                        return types
                    position = events[-1].global_position

            def latest_delivery() -> dict:
                item = next(
                    value for value in model.requests[-1].input_items
                    if isinstance(value, InstructionMessage)
                    and value.role is InstructionRole.DEVELOPER
                    and value.content.startswith("Runtime delivery receipt")
                )
                return json.loads(item.content.split("\n", 1)[1])

            with (
                patch.object(SandboxWorkspaceTools, "request", recording),
                AppRuntime(config, model_client=model) as app,
            ):
                outcome = app.run("make tests pass")
                self.assertTrue(outcome.ok, outcome.to_json())

                # 模型看到的是容器里执行的结果。
                patch_receipt, _ = _result(model.requests[-1], "patch")
                self.assertEqual("sandbox_candidate", patch_receipt["workspace"]["write_target"])
                self.assertFalse(patch_receipt["workspace"]["host_workspace_updated"])
                final_receipt, _ = _result(model.requests[-1], "finalize")
                self.assertEqual("passed", final_receipt["test"]["outcome"])
                self.assertEqual(
                    "not_applied", final_receipt["workspace"]["host_delivery_status"]
                )
                self.assertEqual(BROKEN, file.read_text(encoding="utf-8"))

                # 容器经可写挂载写进候选;宿主暂存目录里是同一份修改。
                mode = app._ensure_execution_plane().sandbox_write_mode
                candidate = Path(mode.candidate_root)
                self.assertEqual(
                    BROKEN.replace("    return left - right", FIXED_LINE),
                    (candidate / "app.py").read_text(encoding="utf-8"),
                )

                # 账本:每个 worker 请求和每次测试(test-before/test-after)各启动
                # 一个容器,结束时全部已释放。
                for expected in (
                    "baseline_git", "repository_tool:read_file", "repository_tool:apply_patch",
                    "git_status", "git_diff",
                ):
                    self.assertIn(expected, operations)
                self.assertEqual(
                    [],
                    [
                        name for name in operations
                        if not name.startswith(("baseline_git", "repository_tool:", "git_"))
                    ],
                )
                containers = ledger("sandbox.")
                self.assertEqual(
                    len(operations) + 2, containers["sandbox.container-started.v1"]
                )
                self.assertEqual(
                    containers["sandbox.container-started.v1"],
                    containers["sandbox.container-released.v1"],
                )

                # 交付:批准之后补丁才落到宿主工作区。
                prepared = app.prepare_delivery(
                    integration_receipt_ref="sandbox-container-test", test_passed=True,
                )
                self.assertTrue(prepared.ok, prepared.payload)
                self.assertTrue(app.chat("What is pending?").ok)
                self.assertEqual("pending", latest_delivery()["approval_status"])
                self.assertEqual(BROKEN, file.read_text(encoding="utf-8"))
                granted = app.assembled.approvals.resolve_subject(
                    UUID(prepared.payload["request_id"]),
                    True,
                    expected_version=prepared.payload["approval_version"],
                    approver_principal_id="operator",
                )
                applied = app.resolve_approval(
                    UUID(prepared.payload["request_id"]), True, expected_version=granted.version
                )
                self.assertTrue(applied.ok, applied.payload)
                self.assertEqual(
                    BROKEN.replace("    return left - right", FIXED_LINE),
                    file.read_text(encoding="utf-8"),
                )
                self.assertTrue(app.chat("Has the host workspace been updated?").ok)
                delivery = latest_delivery()
                self.assertEqual("approved", delivery["approval_status"])
                self.assertEqual("applied", delivery["writeback_status"])
                after_delivery = ledger("sandbox.")
                self.assertEqual(
                    after_delivery["sandbox.container-started.v1"],
                    after_delivery["sandbox.container-released.v1"],
                )


_CHILD_PREFIX = "你是被父 Agent 委派的子 Agent"


class _DelegatingModel:
    """父回合派一个编码子回合,落盘后在候选上测试、交付;子回合在自己的副本里
    读、改、跑测试。两侧都用真实容器链路。"""

    def __init__(self) -> None:
        self.requests: list[ModelRequest] = []
        self.parent_round = 0
        self.child_round = 0

    def stream(self, request: ModelRequest):
        self.requests.append(request)
        is_child = any(
            isinstance(item, InstructionMessage)
            and item.content.startswith(_CHILD_PREFIX)
            for item in request.input_items
        )
        if is_child:
            self.child_round += 1
            return self._child(request)
        self.parent_round += 1
        return self._parent(request)

    def _child(self, request: ModelRequest):
        turn = self.child_round

        def tool(name, arguments):
            return _stream(request, _call(name, arguments, f"c-{name}"), FinishReason.TOOL_CALLS, f"c{turn}")

        if turn == 1:
            return tool("read_file", {"path": "app.py", "start_line": 1, "max_lines": 50})
        if turn == 2:
            read, is_error = _result(request, "c-read_file")
            assert not is_error, read
            patch = json.dumps(
                {
                    "schema_version": 1,
                    "changes": [{
                        "operation": "update", "path": "app.py", "base_sha256": read["sha256"],
                        "hunks": [{"old_start": 2, "old_lines": ["    return left - right"],
                                   "new_lines": [FIXED_LINE]}],
                    }],
                },
                separators=(",", ":"),
            )
            return tool("apply_patch", {"patch_json": patch})
        if turn == 3:
            return tool("run_test_profile", {"profile_id": "unit"})
        return _stream(
            request, AssistantTextItem(0, "child-final", "fixed and tested in my copy"),
            FinishReason.STOP, f"c{turn}",
        )

    def _parent(self, request: ModelRequest):
        turn = self.parent_round

        def tool(call_id, name, arguments):
            return _stream(request, _call(name, arguments, call_id), FinishReason.TOOL_CALLS, f"p{turn}")

        if turn == 1:
            return tool("dispatch", "dispatch_child_task", {
                "task": "Fix add() in app.py and run the tests in your copy.",
                "paths": ["app.py"], "mode": "patch",
            })
        if turn == 2:
            handed, is_error = _result(request, "dispatch")
            assert not is_error, handed
            assert handed["child_state"] == "completed", handed
            return tool("land", "apply_patch", {"patch_json": handed["patch_json"]})
        if turn == 3:
            return tool("test-after", "run_test_profile", {"profile_id": "unit"})
        if turn == 4:
            return tool("status", "git_status", {})
        if turn == 5:
            return tool("diff", "git_diff", {})
        if turn == 6:
            return tool("finalize", "finalize_task", {})
        return _stream(
            request, AssistantTextItem(0, "final", "landed and verified"),
            FinishReason.STOP, f"p{turn}",
        )


class SandboxWriteDelegationContainerTest(unittest.TestCase):
    def test_a_coding_child_tests_its_copy_in_a_container_under_sandbox_write(self) -> None:
        image_id = _image_id()
        with tempfile.TemporaryDirectory(prefix="koawa-swt-delegate-") as temporary:
            base = Path(temporary)
            root = base / "repo"
            root.mkdir()
            file = root / "app.py"
            file.write_text(BROKEN, encoding="utf-8")
            (root / "test_app.py").write_text(TEST, encoding="utf-8")
            _init_repo(root)
            profile = TestProfileConfig(
                "unit", ("/usr/local/bin/python", "-B", "-m", "unittest", "test_app"),
                profile_version="v1", release_mode="detailed",
                audience_policy_ref="audience/fixture", environment_ref="env/fixture-container",
                scratch_policy_ref="scratch/fixture",
            )
            config = RuntimeConfig(
                repo=root, db=base / "state" / "agent.sqlite3",
                provider=ProviderConfig("http://127.0.0.1:1/v1", "P0_TEST_KEY", "test-model"),
                sandbox=SandboxConfig(runner=SandboxRunner.DOCKER, image_id=image_id),
                test_profiles=(profile,), policy=PolicyConfig(),
                system_prompt="Delegate the fix, land it, test and finalize evidence.",
                workspace_mode=WorkspaceMode.SANDBOX_WRITE,
            )
            model = _DelegatingModel()
            with AppRuntime(config, model_client=model) as app:
                outcome = app.run("delegate the fix")
                self.assertTrue(outcome.ok, outcome.to_json())
                self.assertEqual((7, 4), (model.parent_round, model.child_round))

                handed_request = next(
                    request for request in model.requests
                    if any(
                        isinstance(item, ToolResultMessage)
                        and item.call_ref.call_id == "dispatch"
                        for item in request.input_items
                    )
                )
                handed, _ = _result(handed_request, "dispatch")
                self.assertEqual(["app.py"], handed["changed_files"])
                # 子回合的测试在容器里跑在它自己的副本上:通过的那一版就是交回的这一版。
                tests = handed["tests"]
                self.assertEqual(
                    {"run_count": 1, "current_candidate_passed": True,
                     "runs": [{"profile_id": "unit", "outcome": "passed", "exit_code": 0,
                               "inputs_changed": False}],
                     "side_effect_paths": []},
                    {key: tests[key] for key in (
                        "run_count", "current_candidate_passed", "runs", "side_effect_paths",
                    )},
                )
                # 证据把目标基线与交回的候选对上。
                self.assertNotEqual(tests["baseline_sha256"], tests["candidate_sha256"])
                final_receipt, _ = _result(model.requests[-1], "finalize")
                self.assertEqual("passed", final_receipt["test"]["outcome"])
                self.assertEqual("not_applied", final_receipt["workspace"]["host_delivery_status"])
                # 父级的交付报告:最终补丁就是采纳的那份子补丁,并带上它的证据。
                self.assertEqual([handed["patch_sha256"]], final_receipt["patch_sha256"])
                self.assertEqual(
                    [{"child_agent_id": handed["child_agent_id"], "changed_files": ["app.py"],
                      "tests": tests}],
                    final_receipt["child_patches"],
                )
                mode = app._ensure_execution_plane().sandbox_write_mode
                self.assertEqual(mode.baseline_ref, final_receipt["baseline_ref"])
                # 宿主工作区没动;父级把补丁落在了候选上。
                self.assertEqual(BROKEN, file.read_text(encoding="utf-8"))
                candidate = Path(app._ensure_execution_plane().sandbox_write_mode.candidate_root)
                self.assertEqual(
                    BROKEN.replace("    return left - right", FIXED_LINE),
                    (candidate / "app.py").read_text(encoding="utf-8"),
                )
                types: Counter = Counter()
                position = 0
                while True:
                    events = app.assembled.store.read_all(after_position=position, limit=500)
                    types.update(
                        event.event_type for event in events
                        if event.event_type.startswith("sandbox.")
                    )
                    if len(events) < 500:
                        break
                    position = events[-1].global_position
                started = types["sandbox.container-started.v1"]
                # 建基线 9 次、两侧各自的工具调用和测试都各启动过容器,且全部已释放。
                self.assertGreaterEqual(started, 9 + 1 + 3)
                self.assertEqual(started, types["sandbox.container-released.v1"])


if __name__ == "__main__":
    unittest.main()
