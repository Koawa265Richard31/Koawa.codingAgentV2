"""sandbox_write 的容器内工作区工具:worker 与宿主适配器(#52)。

worker(`sandbox/workspace_worker.py`)在断网容器里跑,但 `run_request` 只依赖一个
候选目录,所以它的行为可以在宿主上直接验:封闭的 Git 命令集合、仓库工具、基于
基线的 Git 视图。宿主适配器(`sandbox/workspace_tools.py`)只做请求/响应的搬运与
校验,用假 runner 验。真正的 Docker 路径由装配测试和实机探针覆盖。
"""

from __future__ import annotations

import base64
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from dataclasses import asdict
from pathlib import Path
from uuid import uuid4

from koawa_agent_v2.execution.loop import ToolExecutionContext
from koawa_agent_v2.model.protocol import ModelCallRef, ToolCallItem
from koawa_agent_v2.editing.protocol import PatchLimits
from koawa_agent_v2.sandbox.workspace_tools import (
    SandboxGitFacade,
    SandboxWorkspaceTools,
    _WORKER_PROFILE,
)
from koawa_agent_v2.sandbox.workspace_worker import main, run_request
from koawa_agent_v2.tools.errors import ToolConfigurationError
from koawa_agent_v2.tools.repository import (
    RepositoryToolLimits,
    RepositoryToolRegistry,
)
from koawa_agent_v2.tools.workspace import WorkspacePathResolver
from koawa_agent_v2.verification.git import GitLimits
from koawa_agent_v2.verification.runner import (
    CommandOutcome,
    CommandProfile,
    CommandResult,
    CommandRunnerError,
    RepositoryTrust,
    TrustedCommandRunner,
)
from koawa_agent_v2.verification.tools import build_verified_coding_tool_registry
from koawa_agent_v2.workspace.sandbox_write_models import (
    _BASELINE_BRANCH,
    _BASELINE_MESSAGE,
    _GIT_OUTPUT_LIMIT,
    SandboxWriteError,
)

APP = "def add(left, right):\n    return left - right\n"
TEST = "import unittest\nfrom app import add\n\n\nclass AppTest(unittest.TestCase):\n    def test_add(self):\n        self.assertEqual(5, add(2, 3))\n"
FIXED = APP.replace("left - right", "left + right")


def _candidate() -> tempfile.TemporaryDirectory:
    directory = tempfile.TemporaryDirectory(prefix="koawa-swt-")
    root = Path(directory.name)
    (root / "app.py").write_text(APP, encoding="utf-8", newline="\n")
    (root / "tests").mkdir()
    (root / "tests" / "test_app.py").write_text(TEST, encoding="utf-8", newline="\n")
    return directory


def _git(root: Path, *arguments: str, input_bytes: bytes | None = None) -> bytes:
    response = run_request(root, {
        "operation": "baseline_git",
        "arguments": list(arguments),
        "input": None if input_bytes is None
        else base64.b64encode(input_bytes).decode("ascii"),
        "offset": 0,
    })
    if "error" in response:
        raise AssertionError(f"baseline git {arguments[0]} failed: {response['error']}")
    return base64.b64decode(response["stdout"])


def _baseline(root: Path) -> str:
    """与宿主建基线相同的 plumbing 序列,全部经 worker 的 baseline_git 走。"""

    _git(root, "init", "--quiet", ".")
    files = sorted(
        path for path in root.rglob("*")
        if path.is_file() and ".git" not in path.relative_to(root).parts
    )
    if files:
        listing = "".join(f"{path.relative_to(root).as_posix()}\n" for path in files)
        identifiers = _git(
            root, "hash-object", "-w", "--no-filters", "--stdin-paths", input_bytes=listing.encode()
        ).decode("ascii").split()
        index = "".join(
            f"100644 {identifier}\t{path.relative_to(root).as_posix()}\n"
            for path, identifier in zip(files, identifiers)
        )
        _git(root, "update-index", "--index-info", input_bytes=index.encode())
    tree = _git(root, "write-tree").decode("ascii").strip()
    commit = _git(
        root, "commit-tree", tree, "-m", _BASELINE_MESSAGE
    ).decode("ascii").strip()
    _git(root, "update-ref", f"refs/heads/{_BASELINE_BRANCH}", commit)
    _git(root, "symbolic-ref", "HEAD", f"refs/heads/{_BASELINE_BRANCH}")
    return commit


def _tool(root: Path, name: str, arguments: dict, *, protected: tuple[str, ...] = ()) -> dict:
    return run_request(root, {
        "operation": "repository_tool",
        "name": name,
        "arguments": arguments,
        "repository_limits": asdict(RepositoryToolLimits()),
        "patch_limits": asdict(PatchLimits()),
        "protected_patterns": protected,
        "workspace_scope": None,
    })


def _main(raw: bytes, root: Path) -> dict:
    """按容器入口的方式处理一份原始请求:错误收敛成固定错误码。"""

    with tempfile.TemporaryDirectory(prefix="koawa-swt-request-") as directory:
        path = Path(directory) / "request.json"
        path.write_bytes(raw)
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            main(request_path=path, root=root)
    return json.loads(buffer.getvalue())


def _patch(path: str, line: int, old: str, new: str, sha256: str) -> dict:
    return {
        "patch_json": json.dumps({
            "schema_version": 1,
            "changes": [{
                "operation": "update",
                "path": path,
                "base_sha256": sha256,
                "hunks": [{"old_start": line, "old_lines": [old], "new_lines": [new]}],
            }],
        })
    }


class WorkerTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._directory = _candidate()
        self.addCleanup(self._directory.cleanup)
        self.root = Path(self._directory.name)
        self.baseline = _baseline(self.root)

    def _tool(self, name: str, arguments: dict, **options) -> dict:
        return _tool(self.root, name, arguments, **options)


class WorkerBaselineGitTest(WorkerTestCase):
    def test_baseline_is_built_with_plumbing_and_head_matches(self) -> None:
        head = _git(self.root, "rev-parse", "HEAD").decode("ascii").strip()
        self.assertEqual(self.baseline, head)
        self.assertTrue((self.root / ".git").is_dir())
        tree = _git(self.root, "ls-tree", "-r", "--name-only", "HEAD").decode("utf-8").split()
        self.assertEqual(["app.py", "tests/test_app.py"], tree)

    def test_commands_outside_the_closed_set_are_refused(self) -> None:
        for arguments in (
            ("log", "--oneline"), ("commit", "-m", "x"), ("push", "origin", "main"),
            ("checkout", "main"), ("config", "user.name", "x"), (),
        ):
            with self.subTest(arguments=arguments):
                response = run_request(self.root, {
                    "operation": "baseline_git", "arguments": list(arguments),
                    "input": None, "offset": 0,
                })
                self.assertEqual(
                    "invalid_sandbox_workspace_tool_operation", response.get("error")
                )

    def test_large_output_is_streamed_in_chunks(self) -> None:
        payload = b"x" * (4 * 1024 * 1024 + 100_000)
        (self.root / "big.bin").write_bytes(payload)
        blob = _git(
            self.root, "hash-object", "-w", "--no-filters", "--stdin-paths",
            input_bytes=b"big.bin\n",
        ).decode("ascii").strip()
        collected = bytearray()
        offset = 0
        rounds = 0
        while True:
            response = run_request(self.root, {
                "operation": "baseline_git", "arguments": ["cat-file", "blob", blob],
                "input": None, "offset": offset,
            })
            chunk = base64.b64decode(response["stdout"], validate=True)
            collected.extend(chunk)
            offset += len(chunk)
            rounds += 1
            if offset == response["total"]:
                break
            self.assertTrue(chunk and rounds <= 4)
        self.assertEqual(payload, bytes(collected))
        self.assertEqual(2, rounds)

    def test_offset_outside_the_output_is_refused(self) -> None:
        response = run_request(self.root, {
            "operation": "baseline_git", "arguments": ["rev-parse", "HEAD"],
            "input": None, "offset": 999,
        })
        self.assertEqual("invalid_sandbox_workspace_tool_offset", response.get("error"))


class WorkerRepositoryToolTest(WorkerTestCase):
    def test_reads_and_patches_the_candidate_and_returns_a_patch_receipt(self) -> None:
        read = self._tool("read_file", {"path": "app.py", "start_line": 1, "max_lines": 50})
        self.assertFalse(read["is_error"])
        document = json.loads(read["content"])
        self.assertIn("left - right", document["content"])

        patched = self._tool("apply_patch", _patch(
            "app.py", 2, "    return left - right", "    return left + right", document["sha256"],
        ))

        self.assertFalse(patched["is_error"], patched["content"])
        self.assertEqual(["app.py"], patched["patch_receipt"]["paths"])
        self.assertEqual(64, len(patched["patch_receipt"]["digest"]))
        self.assertEqual(FIXED, (self.root / "app.py").read_text(encoding="utf-8"))

    def test_list_search_and_repo_map_answer_against_the_candidate(self) -> None:
        listed = self._tool("list_files", {"path": ".", "max_depth": 3, "max_entries": 50})
        self.assertFalse(listed["is_error"], listed["content"])
        self.assertIn("app.py", listed["content"])
        # 与宿主上的仓库工具一致:`.git` 本身作为一个目录条目出现,但不列出其内容。
        listed_paths = [entry["path"] for entry in json.loads(listed["content"])["entries"]]
        self.assertIn(".git", listed_paths)
        self.assertEqual([], [path for path in listed_paths if path.startswith(".git/")])
        found = self._tool("search_text", {
            "query": "left - right", "path": ".", "max_depth": 3, "max_files": 10,
            "max_matches": 10, "case_sensitive": True, "include": [], "exclude": [],
        })
        self.assertFalse(found["is_error"], found["content"])
        self.assertIn("app.py", found["content"])
        mapped = self._tool("repo_map", {"path": ".", "max_depth": 3})
        self.assertFalse(mapped["is_error"], mapped["content"])

    def test_tool_names_outside_the_set_are_refused(self) -> None:
        for name in ("git_status", "run_test_profile", "finalize_task", "dispatch_child_task"):
            with self.subTest(name=name):
                response = run_request(self.root, {
                    "operation": "repository_tool", "name": name, "arguments": {},
                    "repository_limits": asdict(RepositoryToolLimits()),
                    "patch_limits": asdict(PatchLimits()),
                    "protected_patterns": (), "workspace_scope": None,
                })
                self.assertEqual(
                    "invalid_sandbox_workspace_tool_operation", response.get("error")
                )

    def test_protected_patterns_are_enforced_inside_the_worker(self) -> None:
        before = (self.root / "tests" / "test_app.py").read_text(encoding="utf-8")
        read = self._tool("read_file", {"path": "tests/test_app.py", "start_line": 1, "max_lines": 50})
        sha256 = json.loads(read["content"])["sha256"]

        arguments = _patch("tests/test_app.py", 7, "        self.assertEqual(5, add(2, 3))",
                           "        self.assertEqual(-1, add(2, 3))", sha256)

        # 不保护时同一份补丁能落下,说明下面拒绝的原因确实是保护规则。
        accepted = self._tool("apply_patch", arguments)
        self.assertFalse(accepted["is_error"], accepted["content"])
        (self.root / "tests" / "test_app.py").write_text(TEST, encoding="utf-8", newline="\n")
        refused = self._tool("apply_patch", arguments, protected=("tests/",))

        self.assertEqual("protected_path_forbidden", json.loads(refused["content"])["error"]["code"])
        self.assertIsNone(refused["patch_receipt"])
        self.assertEqual(TEST, (self.root / "tests" / "test_app.py").read_text(encoding="utf-8"))

    def test_malformed_requests_report_a_fixed_code(self) -> None:
        for note, request in (
            ("缺字段", {"operation": "repository_tool", "name": "read_file"}),
            ("上限不是整数", {"operation": "repository_tool", "name": "read_file", "arguments": {},
                             "repository_limits": {"max_file_bytes": "x"}, "patch_limits": asdict(PatchLimits()),
                             "protected_patterns": (), "workspace_scope": None}),
            ("偏移是字符串", {"operation": "baseline_git", "arguments": ["rev-parse", "HEAD"],
                             "offset": "0"}),
            ("不是 JSON", b"[1, 2]"),
            ("不是对象", b"null"),
            ("候选目录不可用", {"operation": "repository_tool", "name": "read_file",
                               "arguments": {"path": "app.py"},
                               "repository_limits": asdict(RepositoryToolLimits()),
                               "patch_limits": asdict(PatchLimits()),
                               "protected_patterns": (), "workspace_scope": None}),
        ):
            with self.subTest(note=note):
                raw = request if isinstance(request, bytes) else json.dumps(request).encode("utf-8")
                root = self.root / "missing" if note == "候选目录不可用" else self.root
                self.assertEqual({"error": "sandbox_workspace_tool_invalid_request"}, _main(raw, root))

    def test_oversized_requests_are_refused_before_parsing(self) -> None:
        response = _main(b" " * (16 * 1024 * 1024 + 1), self.root)
        self.assertEqual({"error": "sandbox_workspace_request_too_large"}, response)


class WorkerGitViewTest(WorkerTestCase):
    def _view(self, operation: str, **extra) -> dict:
        # 与宿主适配器一致:Windows 上的文件模式不可信,不参与状态判定。
        return run_request(self.root, {
            "operation": operation, "baseline_ref": self.baseline,
            "git_limits": asdict(GitLimits()),
            "ignore_file_modes": os.name == "nt", **extra,
        })

    def test_status_and_diff_are_relative_to_the_baseline(self) -> None:
        clean = self._view("git_status")
        self.assertEqual((), clean["entries"])
        (self.root / "app.py").write_text(FIXED, encoding="utf-8", newline="\n")

        status = self._view("git_status")
        diff = self._view("git_diff")

        self.assertEqual(["app.py"], [entry["path"] for entry in status["entries"]])
        self.assertEqual(("app.py",), tuple(diff["changed_paths"]))
        self.assertIn("left + right", diff["diff"])
        self.assertEqual({}, self._view("git_check_baseline"))

    def test_a_different_head_is_reported_as_baseline_changed(self) -> None:
        for operation in ("git_status", "git_diff"):
            with self.subTest(operation=operation):
                response = self._view(operation, baseline_ref="0" * 40)
                self.assertEqual("sandbox_git_baseline_changed", response.get("error"))

    def test_staged_changes_fail_the_baseline_check(self) -> None:
        (self.root / "app.py").write_text(FIXED, encoding="utf-8", newline="\n")
        self.assertEqual({}, self._view("git_check_baseline"))
        blob = _git(
            self.root, "hash-object", "-w", "--no-filters", "--stdin-paths",
            input_bytes=b"app.py\n",
        ).decode("ascii").strip()
        _git(self.root, "update-index", "--cacheinfo", f"100644,{blob},app.py")

        response = self._view("git_check_baseline")

        self.assertEqual("git_command_failed", response.get("error"))


def _result(stdout: str = "", *, passed: bool = True, truncated: bool = False) -> CommandResult:
    return CommandResult(
        profile_id="sandbox-workspace-tool",
        outcome=CommandOutcome.PASSED if passed else CommandOutcome.FAILED,
        exit_code=0 if passed else 1,
        stdout=stdout, stderr="", stdout_bytes=len(stdout), stderr_bytes=0,
        stdout_truncated=truncated, stderr_truncated=False,
        duration_ms=1, argv=(), timeout_seconds=1.0,
    )


def _encoded(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


class _FakeRunner:
    """记录一次容器请求,并按 handler 的意思回一份 worker 响应。"""

    def __init__(self, handler) -> None:
        self.calls: list[dict] = []
        self._handler = handler

    def run_profile_object(self, profile, *, progress_guard=None, execution_id=None,
                           readonly_mounts=()):
        request_document = None
        for source, destination in readonly_mounts:
            if destination == "/koawa-request":
                request_document = json.loads((Path(source) / "request.json").read_text("utf-8"))
        self.calls.append({
            "profile": profile,
            "execution_id": execution_id,
            "mounts": tuple((Path(source), destination) for source, destination in readonly_mounts),
            "request": request_document,
        })
        return self._handler(request_document)


class HostAdapterTest(unittest.TestCase):
    def setUp(self) -> None:
        self._directory = _candidate()
        self.addCleanup(self._directory.cleanup)
        self.root = Path(self._directory.name)

    def _tools(self, handler) -> tuple[SandboxWorkspaceTools, _FakeRunner]:
        runner = _FakeRunner(handler)
        return SandboxWorkspaceTools(runner, self.root), runner

    def test_the_request_travels_through_the_worker_profile_with_readonly_mounts(self) -> None:
        tools, runner = self._tools(lambda request: _result(json.dumps({"ok": request["n"]})))

        response = tools.request({"operation": "x", "n": 7}, execution_id="exec-1")

        self.assertEqual({"ok": 7}, response)
        (call,) = runner.calls
        self.assertIs(_WORKER_PROFILE, call["profile"])
        self.assertEqual("exec-1", call["execution_id"])
        self.assertEqual(
            {"/koawa-code/koawa_agent_v2", "/koawa-request"},
            {destination for _, destination in call["mounts"]},
        )
        (code, _), (request_folder, _) = sorted(call["mounts"], key=lambda mount: mount[1])
        self.assertEqual("koawa_agent_v2", code.name)
        self.assertTrue((code / "sandbox" / "workspace_worker.py").is_file())
        self.assertFalse(request_folder.exists(), "请求目录用完即删")
        self.assertEqual({"operation": "x", "n": 7}, call["request"])

    def test_worker_error_codes_are_raised_verbatim(self) -> None:
        tools, _ = self._tools(lambda request: _result('{"error": "sandbox_git_failed"}'))
        with self.assertRaises(SandboxWriteError) as raised:
            tools.request({})
        self.assertEqual("sandbox_git_failed", raised.exception.code)

    def test_responses_that_cannot_be_trusted_are_rejected(self) -> None:
        cases = (
            ("worker 失败退出", "sandbox_workspace_tool_execution_failed",
             lambda: _result("{}", passed=False)),
            ("输出被截断", "sandbox_workspace_tool_execution_failed",
             lambda: _result("{}", truncated=True)),
            ("不是 JSON", "sandbox_workspace_tool_invalid_response", lambda: _result("not json")),
            ("不是对象", "sandbox_workspace_tool_invalid_response", lambda: _result("[1, 2]")),
            ("错误码不是字符串", "sandbox_workspace_tool_invalid_response",
             lambda: _result('{"error": 5}')),
            ("错误码不合形状", "sandbox_workspace_tool_invalid_response",
             lambda: _result('{"error": "can exit"}')),
        )
        for note, code, make in cases:
            with self.subTest(note=note):
                tools, _ = self._tools(lambda request, make=make: make())
                with self.assertRaises(SandboxWriteError) as raised:
                    tools.request({})
                self.assertEqual(code, raised.exception.code)

    def test_runner_failures_keep_their_stable_code(self) -> None:
        def failing(request):
            raise CommandRunnerError("sandbox_test_timeout")

        tools, _ = self._tools(failing)
        with self.assertRaises(SandboxWriteError) as raised:
            tools.request({})
        self.assertEqual("sandbox_test_timeout", raised.exception.code)

    def test_run_git_reassembles_chunks(self) -> None:
        payload = bytes(range(256)) * 40  # 10_240 字节,分三段回
        cuts = (0, 4000, 8000, len(payload))

        def chunks(request):
            offset = request["offset"]
            end = min(offset + 4000, len(payload))
            return _result(json.dumps({
                "stdout": _encoded(payload[offset:end]), "total": len(payload),
            }))

        tools, runner = self._tools(chunks)
        self.assertEqual(
            payload, tools.run_git(self.root, ["rev-parse", "HEAD"], input_bytes=b"in")
        )
        self.assertEqual([0, 4000, 8000], [call["request"]["offset"] for call in runner.calls])
        self.assertEqual(["rev-parse", "HEAD"], runner.calls[0]["request"]["arguments"])
        self.assertEqual(_encoded(b"in"), runner.calls[0]["request"]["input"])

    def test_run_git_rejects_sizes_that_do_not_add_up(self) -> None:
        limit = _GIT_OUTPUT_LIMIT
        lies = {
            (b"abc", 2): "total 小于已收到的字节",
            (b"abc", limit + 1): "total 超出 Git 输出上限",
            (b"", 5): "还没收完就给了空块",
        }
        for (chunk, total), note in lies.items():
            with self.subTest(note=note):
                tools, _ = self._tools(
                    lambda request, chunk=chunk, total=total: _result(json.dumps({
                        "stdout": _encoded(chunk), "total": total,
                    }))
                )
                with self.assertRaises(SandboxWriteError) as raised:
                    tools.run_git(self.root, ["rev-parse", "HEAD"])
                self.assertEqual("sandbox_workspace_tool_invalid_response", raised.exception.code)

        def shrinking(request):
            return _result(json.dumps({"stdout": _encoded(b"ab"), "total": 6 if not request["offset"] else 4}))

        tools, _ = self._tools(shrinking)
        with self.assertRaises(SandboxWriteError) as raised:
            tools.run_git(self.root, ["rev-parse", "HEAD"])
        self.assertEqual("sandbox_workspace_tool_invalid_response", raised.exception.code)

    def test_run_git_refuses_roots_other_than_the_candidate(self) -> None:
        tools, runner = self._tools(lambda request: _result("{}"))
        other = self.root / "tests"
        with self.assertRaises(SandboxWriteError) as raised:
            tools.run_git(other, ["rev-parse", "HEAD"])
        self.assertEqual("sandbox_workspace_tool_root_mismatch", raised.exception.code)
        self.assertEqual([], runner.calls)

    def test_register_installs_the_sandboxed_repository_surface(self) -> None:
        tools, _ = self._tools(lambda request: _result("{}"))
        resolver = WorkspacePathResolver(self.root)
        try:
            for wide, expected in ((True, {"read_file", "list_files", "search_text", "repo_map",
                                           "apply_patch"}),
                                   (False, {"read_file", "list_files", "search_text",
                                            "apply_patch"})):
                with self.subTest(include_repository_wide_tools=wide), \
                        RepositoryToolRegistry(resolver) as registry:
                    tools.register(
                        registry, None, repository_limits=RepositoryToolLimits(),
                        patch_limits=PatchLimits(), protected_patterns=(),
                        workspace_scope=None, include_repository_wide_tools=wide,
                    )
                    self.assertEqual(expected, {item.name for item in registry.definitions()})
        finally:
            resolver.close()


class _FakeVerification:
    def __init__(self) -> None:
        self.receipts: list[tuple] = []

    def record_patch_receipt(self, run_id, digest, paths) -> None:
        self.receipts.append((run_id, digest, paths))


def _context() -> ToolExecutionContext:
    model_turn_id = uuid4()
    return ToolExecutionContext(
        run_id=uuid4(),
        model_turn_id=model_turn_id,
        model_round=1,
        call_ref=ModelCallRef(model_turn_id, "call-1"),
    )


def _call(name: str, arguments: dict) -> ToolCallItem:
    return ToolCallItem(0, "item", "call-1", name, json.dumps(arguments))


class HostHandlerTest(unittest.TestCase):
    """模型实际调用的那一面:注册进工具目录的 handler。"""

    def setUp(self) -> None:
        self._directory = _candidate()
        self.addCleanup(self._directory.cleanup)
        self.root = Path(self._directory.name)
        self.resolver = WorkspacePathResolver(self.root)
        self.addCleanup(self.resolver.close)

    def _registry(self, tools: SandboxWorkspaceTools, verification) -> RepositoryToolRegistry:
        registry = RepositoryToolRegistry(self.resolver)
        tools.register(
            registry, verification, repository_limits=RepositoryToolLimits(),
            patch_limits=PatchLimits(), protected_patterns=(), workspace_scope=None,
            include_repository_wide_tools=False,
        )
        return registry

    def test_a_failed_container_run_is_a_tool_error_with_its_stable_code(self) -> None:
        for note, failure, code in (
            ("运行器错误", CommandRunnerError("sandbox_test_timeout"), "sandbox_test_timeout"),
            ("传输错误", OSError("unavailable"), "sandbox_workspace_tool_transport_failed"),
            ("worker 失败退出", None, "sandbox_workspace_tool_execution_failed"),
        ):
            with self.subTest(note=note):
                def failing(request, failure=failure):
                    if failure is None:
                        return _result("{}", passed=False)
                    raise failure

                tools = SandboxWorkspaceTools(_FakeRunner(failing), self.root)
                registry = self._registry(tools, _FakeVerification())

                result = registry.execute(
                    _call("read_file", {"path": "app.py", "start_line": 1, "max_lines": 50}),
                    context=_context(),
                )

                self.assertTrue(result.is_error)
                self.assertEqual({"code": code}, json.loads(result.content)["error"])

    def test_the_ledger_receives_a_receipt_only_for_an_accepted_patch(self) -> None:
        accepted = {"content": "{}", "is_error": False,
                    "patch_receipt": {"digest": "d" * 64, "paths": ["app.py"]}}
        refused = {"content": '{"error": {"code": "protected_path_forbidden"}}', "is_error": True,
                   "patch_receipt": None}
        for response, receipts in ((accepted, 1), (refused, 0)):
            with self.subTest(is_error=response["is_error"]):
                tools = SandboxWorkspaceTools(
                    _FakeRunner(lambda request, response=response: _result(json.dumps(response))),
                    self.root,
                )
                verification = _FakeVerification()
                registry = self._registry(tools, verification)
                context = _context()

                result = registry.execute(
                    _call("apply_patch", {"patch_json": "{}"}), context=context
                )

                self.assertEqual(response["is_error"], result.is_error)
                self.assertEqual(response["content"], result.content)
                self.assertEqual(receipts, len(verification.receipts))
                if receipts:
                    self.assertEqual(
                        ((context.run_id, "d" * 64, ("app.py",)),), tuple(verification.receipts)
                    )


class RegistryWiringTest(unittest.TestCase):
    """工具目录装配:沙箱工具面与宿主侧闸门互斥。"""

    def setUp(self) -> None:
        self._directory = _candidate()
        self.addCleanup(self._directory.cleanup)
        self.root = Path(self._directory.name)

    def _build(self, tools, **options):
        runner = TrustedCommandRunner(
            self.root,
            (CommandProfile(
                "unit", (sys.executable, "-c", "pass"),
                profile_version="v1",
                release_mode="detailed",
                audience_policy_ref="audience/fixture",
                environment_ref="env/fixture-host",
                scratch_policy_ref="scratch/fixture",
            ),),
            trust=RepositoryTrust.BUILTIN_FIXTURE,
        )
        facade = SandboxGitFacade(
            _FakeWorkspace([{"entries": [], "digest": "d"}] * 4), "b" * 40, None
        )
        return build_verified_coding_tool_registry(
            self.root, command_runner=runner, git_facade=facade,
            workspace_tools=tools, **options,
        )

    def test_host_gates_are_refused_next_to_the_sandboxed_surface(self) -> None:
        tools = SandboxWorkspaceTools(_FakeRunner(lambda request: _result("{}")), self.root)
        for gate in ("read_gate", "list_gate", "search_gate", "write_gate", "fault_injector"):
            with self.subTest(gate=gate):
                with self.assertRaises(ToolConfigurationError) as caught:
                    self._build(tools, **{gate: lambda *arguments: None})
                self.assertEqual("sandbox_workspace_tool_gate_not_supported", caught.exception.code)

    def test_the_host_surface_still_accepts_gates(self) -> None:
        # 对照:同样的闸门配宿主工具面照常装配,被拒的是"沙箱工具面 + 宿主闸门"这个组合。
        registry = self._build(None, read_gate=lambda path: None, write_gate=lambda path: None)
        self.addCleanup(registry.close)
        self.assertIn("apply_patch", {item.name for item in registry.definitions()})


class _FakeWorkspace:
    def __init__(self, responses) -> None:
        self.calls: list[dict] = []
        self._responses = list(responses)

    def request(self, document, *, progress_guard=None):
        self.calls.append(document)
        response = self._responses.pop(0)
        if isinstance(response, SandboxWriteError):
            raise response
        return response


class SandboxGitFacadeTest(unittest.TestCase):
    def test_views_are_served_by_the_workspace_and_checked_against_the_baseline(self) -> None:
        workspace = _FakeWorkspace([
            {"entries": [{"status": " ", "path": "app.py"}], "digest": "d1"},
            {"entries": [{"status": "M", "path": "app.py"}], "digest": "d2"},
            {"changed_paths": ("app.py",), "diff": "+ 1", "diff_sha256": "x" * 64,
             "truncated": False, "status_digest": "d2"},
            {},
        ])

        facade = SandboxGitFacade(workspace, "b" * 40, GitLimits())

        self.assertEqual(["app.py"], list(facade.status().paths))
        self.assertEqual(("app.py",), facade.diff().changed_paths)
        self.assertTrue(facade.baseline_unchanged())
        for call in workspace.calls:
            self.assertEqual("b" * 40, call["baseline_ref"])
            self.assertEqual(asdict(GitLimits()), call["git_limits"])
        self.assertIn("git_status", [call["operation"] for call in workspace.calls])
        self.assertIn("git_diff", [call["operation"] for call in workspace.calls])

    def test_a_failed_baseline_check_reads_as_changed(self) -> None:
        workspace = _FakeWorkspace([{"entries": [], "digest": "d"},
                                    SandboxWriteError("sandbox_git_failed")])
        facade = SandboxGitFacade(workspace, "b" * 40, None)
        self.assertFalse(facade.baseline_unchanged())


if __name__ == "__main__":
    unittest.main()
