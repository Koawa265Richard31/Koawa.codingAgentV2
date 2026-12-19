from __future__ import annotations

import json
import shutil
import subprocess
import sys
import unittest
from collections.abc import Iterable
from pathlib import Path
from tempfile import TemporaryDirectory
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
    RepositoryTrustMode,
    RuntimeConfig,
    SandboxConfig,
    SandboxRunner,
    TestProfileConfig,
    WorkspaceMode,
)
from koawa_agent_v2.runtime.modes.model_context import model_instructions
from koawa_agent_v2.verification.runner import CommandProfile, RepositoryTrust, TrustedCommandRunner


def _git(root: Path, *arguments: str) -> None:
    executable = shutil.which("git")
    if executable is None:
        raise unittest.SkipTest("git is not installed")
    subprocess.run(
        (executable, "-C", str(root), *arguments),
        check=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        shell=False,
    )


def _init_repo(root: Path) -> None:
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "assembly@example.invalid")
    _git(root, "config", "user.name", "Assembly Fixture")
    _git(root, "config", "core.fsmonitor", "false")
    _git(root, "config", "core.autocrlf", "false")
    _git(root, "config", "core.filemode", "false")
    _git(root, "add", "--all")
    _git(root, "commit", "-qm", "fixture baseline")


def _header(request: ModelRequest, response_id: str, sequence: int) -> StreamHeader:
    return StreamHeader(
        request.model_turn_id,
        request.provider,
        response_id,
        sequence,
        sequence,
    )


def _stream(
    request: ModelRequest,
    item: ToolCallItem | AssistantTextItem,
    finish: FinishReason,
    response_id: str,
) -> tuple[ModelStreamEvent, ...]:
    kind = (
        OutputKind.TOOL_CALL
        if isinstance(item, ToolCallItem)
        else OutputKind.ASSISTANT_TEXT
    )
    started = (
        ItemStarted(
            _header(request, response_id, 1),
            0,
            item.item_id,
            kind,
            item.call_id,
            item.name,
        )
        if isinstance(item, ToolCallItem)
        else ItemStarted(_header(request, response_id, 1), 0, item.item_id, kind)
    )
    turn = ModelTurn(
        request.model_turn_id,
        request.provider,
        request.model,
        response_id,
        (item,),
        finish,
    )
    return (
        TurnStarted(_header(request, response_id, 0), request.model),
        started,
        ItemCompleted(_header(request, response_id, 2), item),
        TurnCompleted(_header(request, response_id, 3), turn),
    )


def _call(name: str, arguments: dict[str, object], call_id: str) -> ToolCallItem:
    return ToolCallItem(
        0,
        f"item-{call_id}",
        call_id,
        name,
        json.dumps(arguments, ensure_ascii=False, separators=(",", ":")),
    )


def _result(request: ModelRequest, call_id: str) -> tuple[dict[str, object], bool]:
    item = next(
        value
        for value in request.input_items
        if isinstance(value, ToolResultMessage)
        and value.call_ref.call_id == call_id
    )
    return json.loads(item.content), item.is_error


def _result_outcome(document) -> str:
    """Read the test verdict across receipt generations: the legacy receipt
    carried a top-level outcome; the contracts §4 receipt carries `verdict`;
    the plan-B delivered projection carries it under diagnostics."""
    if isinstance(document.get("verdict"), str):
        return document["verdict"]
    embedded = document.get("receipt")
    if isinstance(embedded, dict) and isinstance(embedded.get("verdict"), str):
        return embedded["verdict"]
    diag = document.get("diagnostics") or document.get("diagnostic")
    if isinstance(diag, dict):
        embedded2 = diag.get("receipt")
        if isinstance(embedded2, dict) and isinstance(
            embedded2.get("verdict"), str
        ):
            return embedded2["verdict"]
    if isinstance(document.get("outcome"), str):
        return document["outcome"]
    diagnostics = document.get("diagnostics") or document.get("diagnostic")
    if isinstance(diagnostics, dict) and isinstance(
        diagnostics.get("outcome"), str
    ):
        return diagnostics["outcome"]
    return None


class _RepairModel:
    def __init__(self) -> None:
        self.round = 0

    def stream(self, request: ModelRequest) -> Iterable[ModelStreamEvent]:
        self.round += 1
        if self.round == 1:
            return _stream(
                request,
                _call("run_test_profile", {"profile_id": "unit"}, "test-before"),
                FinishReason.TOOL_CALLS,
                "r1",
            )
        if self.round == 2:
            failed, is_error = _result(request, "test-before")
            # Plan B: a publication failure delivers the fixed unavailable
            # placeholder instead of the receipt - both are accepted here;
            # the repair narrative proceeds identically.
            acceptable = (
                _result_outcome(failed) == "failed"
                or failed.get("availability") == "projection_unavailable"
            )
            if is_error or not acceptable:
                raise AssertionError(failed)
            return _stream(
                request,
                _call(
                    "read_file",
                    {"path": "app.py", "start_line": 1, "max_lines": 50},
                    "read",
                ),
                FinishReason.TOOL_CALLS,
                "r2",
            )
        if self.round == 3:
            read, is_error = _result(request, "read")
            if is_error:
                raise AssertionError(read)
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
                                    "new_lines": ["    return left + right  # fixed"],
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
        if self.round == 4:
            patched, is_error = _result(request, "patch")
            if is_error or patched["changed_files"] != 1:
                raise AssertionError(patched)
            return _stream(
                request,
                _call("run_test_profile", {"profile_id": "unit"}, "test-after"),
                FinishReason.TOOL_CALLS,
                "r4",
            )
        if self.round == 5:
            passed, is_error = _result(request, "test-after")
            if is_error or _result_outcome(passed) != "passed":
                raise AssertionError(passed)
            return _stream(
                request,
                _call("git_status", {}, "status"),
                FinishReason.TOOL_CALLS,
                "r5",
            )
        if self.round == 6:
            status, is_error = _result(request, "status")
            if is_error or status["agent_changed_paths"] != ["app.py"]:
                raise AssertionError(status)
            return _stream(
                request,
                _call("git_diff", {}, "diff"),
                FinishReason.TOOL_CALLS,
                "r6",
            )
        if self.round == 7:
            diff, is_error = _result(request, "diff")
            if is_error or "left + right  # fixed" not in diff["diff"]:
                raise AssertionError(diff)
            return _stream(
                request,
                _call("finalize_task", {}, "finalize"),
                FinishReason.TOOL_CALLS,
                "r7",
            )
        if self.round == 8:
            report, is_error = _result(request, "finalize")
            if is_error or report["test"]["outcome"] != "passed":
                raise AssertionError(report)
            return _stream(
                request,
                AssistantTextItem(0, "final", "fixed and verified"),
                FinishReason.STOP,
                "r8",
            )
        raise AssertionError("unexpected model round")


class RuntimeAssemblyTest(unittest.TestCase):
    def test_real_assembly_runs_verified_registry_through_policy_and_ledger(self) -> None:
        with TemporaryDirectory(prefix="koawa-p0-assembly-") as temporary:
            base = Path(temporary)
            root = base / "repo"
            root.mkdir()
            (root / "tests").mkdir()
            (root / "app.py").write_text(
                "def add(left, right):\n    return left - right\n",
                encoding="utf-8",
            )
            (root / "tests" / "test_app.py").write_text(
                "import unittest\n"
                "from app import add\n\n"
                "class AppTest(unittest.TestCase):\n"
                "    def test_add(self):\n"
                "        self.assertEqual(5, add(2, 3))\n",
                encoding="utf-8",
            )
            _init_repo(root)
            config = RuntimeConfig(
                repo=root,
                db=base / "state" / "agent.sqlite3",
                provider=ProviderConfig(
                    base_url="http://127.0.0.1:1/v1",
                    api_key_env="P0_TEST_KEY",
                    model="test-model",
                ),
                sandbox=SandboxConfig(
                    runner=SandboxRunner.HOST,
                    host_trust=RepositoryTrustMode.BUILTIN_FIXTURE,
                ),
                test_profiles=(
                    TestProfileConfig(
                        "unit",
                        argv=(
                            str(Path(sys.executable).resolve()),
                            "-B",
                            "-m",
                            "unittest",
                            "discover",
                            "-s",
                            "tests",
                        ),
                        profile_version="v1",
                        release_mode="detailed",
                        audience_policy_ref="audience/fixture",
                        environment_ref="env/fixture-host",
                        scratch_policy_ref="scratch/fixture",
                        timeout_seconds=30,
                    ),
                ),
                policy=PolicyConfig(),
                system_prompt="Repair the failing test and finalize evidence.",
            )
            app = AppRuntime(config, model_client=_RepairModel())
            outcome = app.run("make tests pass")
            self.assertTrue(outcome.ok, outcome.payload)
            self.assertEqual("completed", outcome.payload["status"])
            self.assertIn("fixed and verified", outcome.payload["final_text"])
            events = app.assembled.store.read_all(after_position=0, limit=500)
            event_types = {event.event_type for event in events}
            self.assertIn("tool.execution-prepared.v1", event_types)
            self.assertIn("tool.execution-succeeded.v1", event_types)

    def test_workspace_instruction_names_each_mode_and_bound_target(self) -> None:
        for mode, target in (
            (WorkspaceMode.READ_ONLY, "none"),
            (WorkspaceMode.SANDBOX_WRITE, "sandbox_candidate"),
            (WorkspaceMode.WORKSPACE_WRITE, "candidate_worktree"),
            (WorkspaceMode.USER_TRUST, "host_workspace"),
        ):
            with self.subTest(mode=mode):
                system, mode_instruction = model_instructions("Test instruction.", mode)
                self.assertIs(system.role, InstructionRole.SYSTEM)
                self.assertIs(mode_instruction.role, InstructionRole.DEVELOPER)
                self.assertIn(f"Runtime workspace mode: {mode.value}.", mode_instruction.content)
                self.assertIn(f"Write target: {target}.", mode_instruction.content)
        self.assertEqual(
            (InstructionMessage(InstructionRole.SYSTEM, "Test instruction."),),
            model_instructions("Test instruction.", None),
        )

    def test_sandbox_model_sees_candidate_and_then_operator_delivery(self) -> None:
        class RecordingModel(_RepairModel):
            def __init__(self) -> None:
                super().__init__()
                self.requests = []

            def stream(self, request: ModelRequest) -> Iterable[ModelStreamEvent]:
                self.requests.append(request)
                if self.round < 8:
                    return super().stream(request)
                return _stream(
                    request,
                    AssistantTextItem(0, "delivery", "Delivery status received."),
                    FinishReason.STOP,
                    f"delivery-{len(self.requests)}",
                )

        with TemporaryDirectory(prefix="koawa-mode-context-") as temporary:
            base = Path(temporary)
            root = base / "repo"
            root.mkdir()
            file = root / "app.py"
            broken = "def add(left, right):\n    return left - right\n"
            file.write_text(broken, encoding="utf-8")
            (root / "test_app.py").write_text(
                "import unittest\n"
                "from app import add\n\n"
                "class AppTest(unittest.TestCase):\n"
                "    def test_add(self):\n"
                "        self.assertEqual(5, add(2, 3))\n",
                encoding="utf-8",
            )
            _init_repo(root)
            argv = (str(Path(sys.executable).resolve()), "-B", "-m", "unittest", "test_app")
            profile = TestProfileConfig(
                "unit", ("/usr/local/bin/python", *argv[1:]),
                profile_version="v1",
                release_mode="detailed",
                audience_policy_ref="audience/fixture",
                environment_ref="env/fixture-host",
                scratch_policy_ref="scratch/fixture",
            )
            config = RuntimeConfig(
                repo=root,
                db=base / "state" / "agent.sqlite3",
                provider=ProviderConfig("http://127.0.0.1:1/v1", "P0_TEST_KEY", "test-model"),
                sandbox=SandboxConfig(
                    runner=SandboxRunner.DOCKER, image_id="sha256:" + "a" * 64,
                ),
                test_profiles=(profile,),
                policy=PolicyConfig(),
                system_prompt="Repair the failing test and finalize evidence.",
                workspace_mode=WorkspaceMode.SANDBOX_WRITE,
            )
            model = RecordingModel()
            operations = []

            def run_workspace_fixture(workspace, request, **_kwargs):
                from koawa_agent_v2.sandbox.workspace_worker import run_request

                operations.append((request["operation"], request.get("name")))
                return run_request(workspace._root, request)

            def run_fixture_tests(candidate, *args, **kwargs):
                return TrustedCommandRunner(
                    candidate,
                    (CommandProfile(
                        "unit", argv,
                        profile_version="v1",
                        release_mode="detailed",
                        audience_policy_ref="audience/fixture",
                        environment_ref="env/fixture-host",
                        scratch_policy_ref="scratch/fixture",
                    ),),
                    trust=RepositoryTrust.BUILTIN_FIXTURE,
                )

            with (
                patch("koawa_agent_v2.runtime.assembly.DockerCommandRunner", run_fixture_tests),
                patch(
                    "koawa_agent_v2.sandbox.workspace_tools.SandboxWorkspaceTools.request",
                    run_workspace_fixture,
                ),
                AppRuntime(config, model_client=model) as app,
            ):
                outcome = app.run("make tests pass")
                self.assertTrue(outcome.ok, outcome.to_json())
                self.assertIn("Runtime workspace mode: sandbox_write.", model.requests[0].input_items[1].content)
                self.assertIn("Write target: sandbox_candidate.", model.requests[0].input_items[1].content)
                patch_receipt, _ = _result(model.requests[-1], "patch")
                self.assertEqual("sandbox_candidate", patch_receipt["workspace"]["write_target"])
                self.assertFalse(patch_receipt["workspace"]["host_workspace_updated"])
                self.assertIn(("baseline_git", None), operations)
                self.assertIn(("repository_tool", "read_file"), operations)
                self.assertIn(("repository_tool", "apply_patch"), operations)
                self.assertIn(("git_status", None), operations)
                self.assertIn(("git_diff", None), operations)
                final_receipt, _ = _result(model.requests[-1], "finalize")
                self.assertEqual("passed", final_receipt["test"]["outcome"])
                self.assertEqual("not_applied", final_receipt["workspace"]["host_delivery_status"])
                self.assertEqual(broken, file.read_text(encoding="utf-8"))

                def latest_delivery():
                    item = next(
                        value for value in model.requests[-1].input_items
                        if isinstance(value, InstructionMessage)
                        and value.role is InstructionRole.DEVELOPER
                        and value.content.startswith("Runtime delivery receipt")
                    )
                    self.assertNotIn(str(root), item.content)
                    return json.loads(item.content.split("\n", 1)[1])

                prepared = app.prepare_delivery(
                    integration_receipt_ref="sandbox-test-fixture", test_passed=True,
                )
                self.assertTrue(prepared.ok, prepared.payload)
                self.assertTrue(app.chat("What is pending?").ok)
                self.assertEqual("pending", latest_delivery()["approval_status"])
                self.assertEqual("not_applied", latest_delivery()["writeback_status"])

                denied = app.resolve_approval(
                    prepared.payload["request_id"],
                    False,
                    expected_version=prepared.payload["approval_version"],
                )
                self.assertTrue(denied.ok, denied.to_json())
                self.assertEqual(broken, file.read_text(encoding="utf-8"))
                self.assertTrue(app.chat("What did the user decide?").ok)
                self.assertEqual("denied", latest_delivery()["approval_status"])
                self.assertEqual("not_applied", latest_delivery()["writeback_status"])

                prepared = app.prepare_delivery(
                    integration_receipt_ref="sandbox-test-fixture", test_passed=True,
                )
                self.assertTrue(prepared.ok, prepared.to_json())
                request_id = UUID(prepared.payload["request_id"])
                granted = app.assembled.approvals.resolve_subject(
                    request_id,
                    True,
                    expected_version=prepared.payload["approval_version"],
                    approver_principal_id="operator",
                )
                self.assertTrue(app.chat("Has the granted patch been written back?").ok)
                self.assertEqual("approved", latest_delivery()["approval_status"])
                self.assertEqual("unconfirmed", latest_delivery()["writeback_status"])
                self.assertEqual(broken, file.read_text(encoding="utf-8"))

                applied = app.resolve_approval(request_id, True, expected_version=granted.version)
                self.assertTrue(applied.ok, applied.payload)
                self.assertIn("left + right", file.read_text(encoding="utf-8"))
                self.assertTrue(app.chat("Has the host workspace been updated?").ok)
                delivery = latest_delivery()
                self.assertEqual(prepared.payload["patch_digest"], delivery["patch_digest"])
                self.assertEqual("approved", delivery["approval_status"])
                self.assertEqual("applied", delivery["writeback_status"])
                self.assertIs(delivery["current_candidate_matches"], True)

                candidate = Path(app._ensure_execution_plane().sandbox_write_mode.candidate_root)
                (candidate / "app.py").write_text(
                    broken.replace("left - right", "left + right + 1"),
                    encoding="utf-8",
                )
                self.assertTrue(app.chat("Is the new candidate covered?").ok)
                delivery = latest_delivery()
                self.assertIs(delivery["current_candidate_matches"], False)
                self.assertEqual(prepared.payload["patch_digest"], delivery["patch_digest"])

    def test_non_git_repo_fails_with_clear_code(self) -> None:
        """非 git 目录装配时报 not_a_git_repository，而不是模糊的 runtime_assembly_failed。"""
        from koawa_agent_v2.runtime.assembly import RuntimeAssemblyError
        from koawa_agent_v2.runtime.config import RuntimeConfig, PolicyConfig

        with TemporaryDirectory(prefix="koawa-p0-nongit-") as temporary:
            base = Path(temporary)
            root = base / "nongit"
            root.mkdir()
            config = RuntimeConfig(
                repo=root,
                db=base / "state.sqlite3",
                provider=ProviderConfig(
                    base_url="http://127.0.0.1:1/v1",
                    api_key_env="P0_TEST_KEY",
                    model="test-model",
                ),
                sandbox=SandboxConfig(
                    runner=SandboxRunner.HOST,
                    host_trust=RepositoryTrustMode.BUILTIN_FIXTURE,
                ),
                test_profiles=(
                    TestProfileConfig(
                        "unit",
                        argv=(str(Path(sys.executable).resolve()), "-B"),
                        profile_version="v1",
                        timeout_seconds=30,
                    ),
                ),
                policy=PolicyConfig(),
                system_prompt="s",
            )
            with self.assertRaises(RuntimeAssemblyError) as raised:
                AppRuntime(config, model_client=_RepairModel())
            self.assertEqual("not_a_git_repository", raised.exception.code)


if __name__ == "__main__":
    unittest.main()
