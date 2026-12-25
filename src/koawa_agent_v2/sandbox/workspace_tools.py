"""Host adapter for repository tools whose filesystem effects run in Docker."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import tempfile
from dataclasses import asdict
from pathlib import Path
from uuid import uuid4

from ..disclosure import DisclosureMode
from ..editing.tools import apply_patch_tool_spec
from ..execution.loop import ToolExecutionResult
from ..tools.repo_map import repo_map_tool_spec
from ..tools.errors import tool_error_result
from ..tools.repository import repository_tool_specs
from ..verification.git import GitDiffSnapshot, GitFacade, GitFacadeError, GitStatusEntry, GitStatusSnapshot
from ..verification.runner import CommandRunnerError
from ..workspace.sandbox_write_models import SandboxWriteError, _GIT_OUTPUT_LIMIT
from .protocol import SandboxCommandProfile


_WORKER_PROFILE = SandboxCommandProfile(
    "sandbox-workspace-tool",
    (
        "/usr/local/bin/python", "-I", "-B", "-c",
        "import sys; sys.path.insert(0, '/koawa-code'); "
        "from koawa_agent_v2.sandbox.workspace_worker import main; main()",
    ),
    timeout_seconds=150,
    max_stdout_bytes=16 * 1024 * 1024,
    max_stderr_bytes=8192,
)


class SandboxWorkspaceTools:
    """Route a closed set of repository operations through the test runner."""

    def __init__(self, runner, root: Path) -> None:
        self._runner = runner
        self._root = root.resolve(strict=True)
        self._code = Path(__file__).resolve().parents[1]

    def request(self, document, *, progress_guard=None, execution_id=None):
        try:
            request = json.dumps(document, ensure_ascii=True, allow_nan=False)
            with tempfile.TemporaryDirectory(prefix="koawa-sandbox-request-") as directory:
                folder = Path(directory)
                (folder / "request.json").write_text(request, encoding="utf-8")
                result = self._runner.run_profile_object(
                    _WORKER_PROFILE,
                    progress_guard=progress_guard,
                    execution_id=execution_id or uuid4(),
                    readonly_mounts=(
                        (self._code, "/koawa-code/koawa_agent_v2"),
                        (folder, "/koawa-request"),
                    ),
                )
        except CommandRunnerError as error:
            raise SandboxWriteError(error.code) from None
        except OSError:
            raise SandboxWriteError("sandbox_workspace_tool_transport_failed") from None
        if not result.passed or result.stdout_truncated:
            raise SandboxWriteError("sandbox_workspace_tool_execution_failed")
        try:
            response = json.loads(result.stdout)
        except ValueError:
            raise SandboxWriteError("sandbox_workspace_tool_invalid_response") from None
        if not isinstance(response, dict):
            raise SandboxWriteError("sandbox_workspace_tool_invalid_response")
        if "error" in response:
            try:
                error = SandboxWriteError(response["error"])
            except (TypeError, ValueError):
                raise SandboxWriteError("sandbox_workspace_tool_invalid_response") from None
            raise error
        return response

    def run_git(self, root, arguments, *, input_bytes=None) -> bytes:
        if Path(root).resolve(strict=True) != self._root:
            raise SandboxWriteError("sandbox_workspace_tool_root_mismatch")
        request = {
            "operation": "baseline_git",
            "arguments": list(arguments),
            "input": None if input_bytes is None else base64.b64encode(input_bytes).decode("ascii"),
        }
        output = bytearray()
        expected_total = None
        try:
            while True:
                response = self.request({**request, "offset": len(output)})
                chunk = base64.b64decode(response["stdout"], validate=True)
                total = response["total"]
                if (
                    type(total) is not int
                    or not len(output) + len(chunk) <= total <= _GIT_OUTPUT_LIMIT
                    or (expected_total is not None and total != expected_total)
                ):
                    raise ValueError("invalid Git result size")
                output.extend(chunk)
                if len(output) == total:
                    return bytes(output)
                if not chunk:
                    raise ValueError("invalid empty Git result chunk")
                expected_total = total
        except (KeyError, TypeError, ValueError, binascii.Error):
            raise SandboxWriteError("sandbox_workspace_tool_invalid_response") from None

    def register(self, registry, verification, *, repository_limits, patch_limits,
                 protected_patterns, workspace_scope, include_repository_wide_tools,
                 disclosure_mode=DisclosureMode.FULL):
        specs = (*repository_tool_specs(repository_limits), apply_patch_tool_spec(patch_limits))
        if include_repository_wide_tools:
            specs = (*specs, repo_map_tool_spec())
        for spec in specs:
            registry.register(
                spec,
                self._handler(
                    spec.name, verification, repository_limits, patch_limits,
                    protected_patterns, workspace_scope, disclosure_mode,
                ),
            )

    def _handler(self, name, verification, repository_limits, patch_limits,
                 protected_patterns, workspace_scope,
                 disclosure_mode=DisclosureMode.FULL):
        def execute(arguments, *, context):
            try:
                response = self.request(
                    {
                        "operation": "repository_tool",
                        "name": name,
                        "arguments": asdict(arguments),
                        "repository_limits": asdict(repository_limits),
                        "patch_limits": asdict(patch_limits),
                        "protected_patterns": protected_patterns,
                        "workspace_scope": workspace_scope,
                        "disclosure_mode": disclosure_mode.value,
                    },
                    progress_guard=context.check_progress,
                    execution_id=context.execution_id,
                )
            except SandboxWriteError as error:
                # 与测试、Git 工具一致:容器或传输故障以稳定错误码交给模型。
                return tool_error_result(error.code)
            result = ToolExecutionResult(response["content"], response["is_error"])
            if name == "apply_patch" and not result.is_error:
                receipt = response["patch_receipt"]
                verification.record_patch_receipt(
                    context.run_id, receipt["digest"], tuple(receipt["paths"]),
                )
            return result
        return execute


class SandboxGitFacade(GitFacade):
    """D5's Git view of a freshly committed candidate, served by the worker."""

    def __init__(self, workspace: SandboxWorkspaceTools, baseline_ref: str, limits) -> None:
        self._workspace = workspace
        self._baseline_ref = baseline_ref
        self._limits = limits
        self._baseline = GitStatusSnapshot((), hashlib.sha256(b"[]").hexdigest())
        self._protected_paths = self._baseline_paths = frozenset()
        self.status()

    def _call(self, operation, progress_guard=None):
        try:
            return self._workspace.request(
                {
                    "operation": operation,
                    "baseline_ref": self._baseline_ref,
                    "git_limits": None if self._limits is None else asdict(self._limits),
                    # Docker Desktop exposes Windows files with synthetic Unix
                    # modes. The candidate snapshot validates modes on the host.
                    "ignore_file_modes": os.name == "nt",
                },
                progress_guard=progress_guard,
            )
        except SandboxWriteError as error:
            raise GitFacadeError(error.code) from None

    def status(self, *, progress_guard=None):
        status = self._call("git_status", progress_guard)
        return GitStatusSnapshot(
            tuple(GitStatusEntry(**entry) for entry in status["entries"]),
            status["digest"],
        )

    def diff(self, *, progress_guard=None):
        diff = self._call("git_diff", progress_guard)
        return GitDiffSnapshot(
            tuple(diff["changed_paths"]), diff["diff"], diff["diff_sha256"],
            diff["truncated"], diff["status_digest"],
        )

    def baseline_unchanged(self) -> bool:
        try:
            self._call("git_check_baseline")
        except GitFacadeError:
            return False
        return True

    def baseline_ref(self) -> str:
        """候选的基线提交号;读它不需要再进一次容器。"""

        return self._baseline_ref
