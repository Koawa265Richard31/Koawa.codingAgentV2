"""Lane F 接线守卫：调度机制必须有生产调用点，而不是只活在测试里。

覆盖：
- ``build_worker`` 每 Turn 独立 ``AgentLoop``，claim / completion gate 不变。
- 生产 registry 注册 ``dispatch_child_task``，调用到达 ``TaskDispatcher.dispatch``。
- ``max_in_flight_turns`` 被真实消费：名额不足时子 Turn 保持 QUEUED 且零副作用。
- ``app.resume`` 在续跑前触发 ``ChildTurnRecovery.recover``。
- 源码守卫：装配层引用 ``build_delegation``，应用层引用 ``recover_child_turns``。
- #36 子回合契约走真实路径：父回合经生产 Loop 与账本派单，子回合由真实
  TurnWorker 以只读工具面执行并把结论交回父回合；子回合硬点名写工具/派单
  工具时在第一个副作用之前被拒（同一份补丁经父回合能落盘，作为反向对照）。
- 派单声明落成子 Agent 的持久 ``tool_scope``；被拒的派单零写入；任务不截断。
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from uuid import UUID, uuid4

from koawa_agent_v2.agents.control import AgentBudgetLimits, AgentControlPlane
from koawa_agent_v2.agents.graph import AgentError, AgentState
from koawa_agent_v2.agents.messages import MessageKind, MessageStatus
from koawa_agent_v2.agents.scheduler import ChildTurnOutcome, child_turn_id
from koawa_agent_v2.agents.turn_recovery import ChildTurnRecovery
from koawa_agent_v2.authorization.policy import Decision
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
    ModelCallRef,
    ModelRequest,
    ModelStreamEvent,
    ModelTurn,
    OutputKind,
    StreamHeader,
    ToolCallItem,
    ToolResultMessage,
    TurnCompleted,
    TurnStarted,
    UserMessage,
)
from koawa_agent_v2.runtime.app import AppRuntime
from koawa_agent_v2.runtime import assembly
from koawa_agent_v2.runtime.assembly import assemble_runtime
from koawa_agent_v2.runtime.config import (
    PolicyConfig,
    ProviderConfig,
    RepositoryTrustMode,
    RuntimeConfig,
    SandboxConfig,
    SandboxRunner,
    TestProfileConfig,
)
from koawa_agent_v2.runtime.child_workspace import ChildPatch
from koawa_agent_v2.runtime.delegation import (
    _DELEGATE_SYSTEM,
    _scoped_builder,
    ALL_DELEGABLE_TOOLS,
    CODING_TOOLS,
    DELEGABLE_TOOLS,
    MAX_TASK_CHARS,
    DelegationArguments,
    DelegationTool,
    ThreadDelegationRuntime,
    TurnWorkerChildExecutor,
)
from koawa_agent_v2.runtime.delegation_wiring import (
    DelegationHolder,
    delegation_registrar,
)
from koawa_agent_v2.runtime.modes.facade import tool_surface_root
from koawa_agent_v2.verification.runner import CommandRunnerError

_ROOT = Path(__file__).resolve().parents[1]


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


def _init_repo(root: Path) -> None:
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "lane-f@example.invalid")
    _git(root, "config", "user.name", "Lane F")
    # 字节级固定为 LF:父级自己落补丁的用例要按已知字节算基线摘要。
    (root / "src.py").write_bytes(b"VALUE = 1\n")
    # 仓库里带着一个现在会失败的测试:子回合在副本里改完 VALUE 之后它能通过。
    (root / "test_src.py").write_text(
        "import unittest\n\nfrom src import VALUE\n\n\n"
        "class ValueTest(unittest.TestCase):\n"
        "    def test_value_is_two(self):\n        self.assertEqual(2, VALUE)\n",
        encoding="utf-8",
    )
    _git(root, "add", "--all")
    _git(root, "commit", "-qm", "fixture baseline")


def _config(repo: Path, *, max_in_flight_turns: int | None) -> RuntimeConfig:
    return RuntimeConfig(
        repo=repo,
        db=repo.parent / "lane-f.sqlite3",
        provider=ProviderConfig(
            base_url="http://127.0.0.1:1/v1",
            api_key_env="LANE_F_TEST_KEY",
            model="lane-f-model",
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
        system_prompt="Lane F wiring fixture.",
        max_in_flight_turns=max_in_flight_turns,
    )


def _header(request: ModelRequest, response_id: str, sequence: int) -> StreamHeader:
    return StreamHeader(
        request.model_turn_id,
        request.provider,
        response_id,
        sequence,
        sequence,
    )


def _text_stream(request: ModelRequest, text: str) -> tuple[ModelStreamEvent, ...]:
    item = AssistantTextItem(0, "lane-f-final", text)
    turn = ModelTurn(
        request.model_turn_id,
        request.provider,
        request.model,
        "r1",
        (item,),
        FinishReason.STOP,
    )
    return (
        TurnStarted(_header(request, "r1", 0), request.model),
        ItemStarted(
            _header(request, "r1", 1), 0, item.item_id, OutputKind.ASSISTANT_TEXT,
        ),
        ItemCompleted(_header(request, "r1", 2), item),
        TurnCompleted(_header(request, "r1", 3), turn),
    )


class _TextModel:
    """Deterministic text-only model: one assistant answer per turn."""

    def stream(self, request: ModelRequest) -> tuple[ModelStreamEvent, ...]:
        return _text_stream(request, "ok")


class _AssembledFixture(unittest.TestCase):
    max_in_flight_turns: int | None = 1

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="koawa-lane-f-")
        self.addCleanup(temporary.cleanup)
        self.repo = Path(temporary.name) / "repo"
        self.repo.mkdir()
        _init_repo(self.repo)
        self.config = _config(
            self.repo, max_in_flight_turns=self.max_in_flight_turns,
        )
        self.assembled = assemble_runtime(
            self.config, model_client=_TextModel(),
        )
        self.addCleanup(self.assembled.close)
        add_delegation_cleanup = getattr(self.assembled.delegation, "scheduler", None)
        if add_delegation_cleanup is not None:
            self.addCleanup(add_delegation_cleanup.close)


class WorkerFactoryTest(_AssembledFixture):
    def test_build_worker_returns_fresh_loop_with_same_gates(self) -> None:
        first = self.assembled.build_worker()
        second = self.assembled.build_worker()
        self.assertIsNot(first._loop, second._loop)
        self.assertIsNot(first._loop, self.assembled.loop)
        # Task face keeps D5 completion gate + D22 claim gate.
        self.assertIs(first._loop._completion_gate, self.assembled.registry)
        self.assertIs(second._loop._completion_gate, self.assembled.registry)
        self.assertTrue(first._loop._claim_gate)
        self.assertTrue(second._loop._claim_gate)

        chat = self.assembled.build_worker(task_mode=False, claim_gate=True)
        self.assertIsNot(chat._loop, first._loop)
        self.assertIsNone(chat._loop._completion_gate)
        self.assertTrue(chat._loop._claim_gate)


class ProductionRegistryTest(_AssembledFixture):
    def test_registry_registers_dispatch_child_task(self) -> None:
        names = {item.name for item in self.assembled.registry.definitions()}
        self.assertIn("dispatch_child_task", names)

    def test_handler_call_reaches_task_dispatcher(self) -> None:
        thread = self.assembled.runtime.create_thread("lane-f-dispatch")
        turn = self.assembled.runtime.create_turn(
            thread.thread_id,
            "delegate this",
            expected_thread_version=thread.version,
        )
        entry = self.assembled.registry._entries["dispatch_child_task"]
        calls: list[dict] = []

        def _dispatch(**kwargs):
            calls.append(kwargs)
            return SimpleNamespace(message_id=uuid4())

        context = ToolExecutionContext(
            run_id=uuid4(),
            model_turn_id=uuid4(),
            model_round=0,
            call_ref=ModelCallRef(uuid4(), "call-1"),
            turn_id=turn.turn_id,
            turn_version=turn.version,
        )
        with mock.patch.object(
            self.assembled.delegation.dispatcher, "dispatch",
            side_effect=_dispatch,
        ):
            result = entry.handler(
                DelegationArguments(task="inspect src.py"), context=context,
            )
        self.assertFalse(result.is_error)
        self.assertEqual(1, len(calls))
        self.assertEqual("inspect src.py", calls[0]["body_ref"])


class _StubTurnExecutor:
    """执行适配桩：只证明调度器给了名额，不涉 #36 的完整子回合接线。"""

    def __init__(self) -> None:
        self.last_final_text = None
        self.requests = []

    def execute(self, request) -> ChildTurnOutcome:
        self.requests.append(request)
        self.last_final_text = "stub-done"
        return ChildTurnOutcome(status="completed", result="stub-done")


class CapacityDeferralTest(_AssembledFixture):
    """max_in_flight_turns=1: second child stays QUEUED until a slot frees."""

    def test_deferred_child_keeps_message_queued_then_resumes(self) -> None:
        # #36 owns the full child-Turn execution adapter; this test isolates
        # the capacity wiring by injecting a stub executor.
        stub = _StubTurnExecutor()
        delegation = ThreadDelegationRuntime(
            self.assembled.delegation._control,
            self.assembled.runtime,
            client=_TextModel(),
            provider="lane-f",
            model="lane-f-model",
            max_in_flight=self.config.max_in_flight_turns,
            turn_executor=stub,
        )
        self.addCleanup(delegation.scheduler.close)
        self.assertIsNotNone(delegation.slots)
        thread = self.assembled.runtime.create_thread("lane-f-slots")
        turn = self.assembled.runtime.create_turn(
            thread.thread_id,
            "deferred delegation",
            expected_thread_version=thread.version,
        )
        lease = delegation.slots.try_acquire("parent-holds-slot")
        self.assertIsNotNone(lease)
        try:
            deferred = delegation.run_delegation(
                turn_id=turn.turn_id, task="inspect",
            )
        finally:
            delegation.slots.release("parent-holds-slot")
        self.assertEqual("deferred", deferred["child_state"])
        child_id = UUID(deferred["child_agent_id"])
        mailbox = delegation._control.mailbox.load(child_id)
        self.assertEqual(MessageStatus.QUEUED, mailbox[0].status)

        resumed = delegation.scheduler.run_turn(child_id)
        self.assertNotEqual("deferred", resumed.state)
        self.assertTrue(resumed.slot_held)
        self.assertEqual(
            MessageStatus.ACKED,
            delegation._control.mailbox.load(child_id)[0].status,
        )


class ResumeRecoveryTest(_AssembledFixture):
    def test_app_resume_triggers_child_turn_recovery(self) -> None:
        app = AppRuntime(self.config, model_client=_TextModel())
        self.addCleanup(app.close)
        control = app.assembled
        thread = control.runtime.create_thread("lane-f-resume")
        turn = control.runtime.create_turn(
            thread.thread_id,
            "resume parent",
            expected_thread_version=thread.version,
        )
        execution = app._ensure_execution_plane()
        # 根由委派运行时按线程签发（带会话根键）。这里不往它的进程内缓存里塞
        # 东西：续跑时的恢复必须自己按线程从控制面找回这个根，重启后也一样。
        root, root_run = execution.delegation._root_for_thread(thread.thread_id)
        control.agent_control.spawn_agent(
            parent_agent_id=root.agent_id,
            parent_run_id=root_run.run_id,
            task_id="resume-child",
            principal_id="worker",
            scopes=("workspace.read",),
        )

        with mock.patch.object(
            ChildTurnRecovery, "recover", return_value=SimpleNamespace(),
        ) as recover:
            outcome = app.resume(turn.turn_id)

        self.assertEqual(1, recover.call_count)
        self.assertIsInstance(outcome.ok, bool)


def _tool_call_stream(request: ModelRequest, name: str, arguments_json: str):
    call = ToolCallItem(0, f"item-{name}", f"call-{name}", name, arguments_json)
    events: list[ModelStreamEvent] = [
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
    ]
    return tuple(events)


_CHILD_SYSTEM_PREFIX = "你是被父 Agent 委派的子 Agent"
_CHILD_FINDING = "VALUE is defined in src.py: `VALUE = 1`."
_CHILD_TASK = "find where VALUE is defined"
# 一份合法的"新增文件"补丁:子回合与父回合都用它,证明两边走的是同一个写工具。
_CHILD_PATCH = json.dumps(
    {
        "schema_version": 1,
        "changes": [
            {
                "operation": "add",
                "path": "child_note.txt",
                "content": "written through apply_patch\n",
                "newline": "lf",
                "utf8_bom": False,
            }
        ],
    }
)
_READ_FILE_CALL = json.dumps({"path": "src.py", "start_line": 1, "max_lines": 20})


def _is_child_request(request: ModelRequest) -> bool:
    """子回合的请求带的是委派说明,不是父级的系统提示。"""

    return any(
        isinstance(item, InstructionMessage)
        and item.role is InstructionRole.SYSTEM
        and item.content.startswith(_CHILD_SYSTEM_PREFIX)
        for item in request.input_items
    )


def _tool_names(request: ModelRequest) -> list[str]:
    return [item.name for item in request.tool_definitions]


def _tool_results(request: ModelRequest) -> list[ToolResultMessage]:
    return [
        item for item in request.input_items
        if isinstance(item, ToolResultMessage)
    ]


class _DelegatingModel:
    """父回合先派单、拿到结果后收尾。子回合第一轮按 ``child_first`` 行动:
    ``read``(默认)先读 src.py 再交结论;``write`` / ``dispatch`` 一上来就硬
    点名一个不在它工具面里的工具。"""

    def __init__(self, *, child_first: str = "read") -> None:
        self.requests: list[tuple[str, ModelRequest]] = []
        self.labels: list[str] = []
        self.child_first = child_first

    def stream(self, request: ModelRequest):
        label = "child" if _is_child_request(request) else "parent"
        number = 1 + sum(item.startswith(label) for item in self.labels)
        self.labels.append(f"{label}#{number}")
        self.requests.append((label, request))
        if label == "child":
            if number > 1:
                return _text_stream(request, _CHILD_FINDING)
            if self.child_first == "write":
                return _tool_call_stream(
                    request, "apply_patch", json.dumps({"patch_json": _CHILD_PATCH}),
                )
            if self.child_first == "dispatch":
                return _tool_call_stream(
                    request, "dispatch_child_task",
                    json.dumps({"task": "nested research"}),
                )
            return _tool_call_stream(request, "read_file", _READ_FILE_CALL)
        if number == 1:
            return _tool_call_stream(
                request, "dispatch_child_task",
                json.dumps({"task": _CHILD_TASK, "paths": ["src.py"]}),
            )
        return _text_stream(request, "done")


class _ParentWritingModel:
    """父回合(根权限)第一轮写同一个补丁,拿到结果后收尾。"""

    def stream(self, request: ModelRequest):
        if _tool_results(request):
            return _text_stream(request, "done")
        return _tool_call_stream(
            request, "apply_patch", json.dumps({"patch_json": _CHILD_PATCH}),
        )


_CODING_SYSTEM_PREFIX = "你是被父 Agent 委派的子 Agent,负责完成一项编码任务"
_CHILD_CODING_SUMMARY = "changed VALUE to 2 in src.py; tests were not run."
_CHILD_CODING_TASK = "change VALUE to 2 in src.py"


def _update_patch(base_sha256: str) -> str:
    """子回合交回的那种补丁:把 src.py 的 VALUE 改成 2。"""

    return json.dumps(
        {
            "schema_version": 1,
            "changes": [
                {
                    "operation": "update", "path": "src.py",
                    "base_sha256": base_sha256,
                    "hunks": [
                        {"old_start": 1, "old_lines": ["VALUE = 1"], "new_lines": ["VALUE = 2"]},
                    ],
                }
            ],
        }
    )


def _own_fix_patch(base_sha256: str) -> str:
    """父级自己写的另一份修法:同样让测试通过,但文档与子补丁不同。"""

    return json.dumps(
        {
            "schema_version": 1,
            "changes": [
                {
                    "operation": "update", "path": "src.py",
                    "base_sha256": base_sha256,
                    "hunks": [
                        {"old_start": 1, "old_lines": ["VALUE = 1"], "new_lines": ["VALUE = 1 + 1"]},
                    ],
                }
            ],
        }
    )


_OUT_OF_SCOPE_PATCH = json.dumps(
    {
        "schema_version": 1,
        "changes": [
            {
                "operation": "add", "path": "elsewhere.txt",
                "content": "nope\n", "newline": "lf", "utf8_bom": False,
            }
        ],
    }
)


class _CodingModel:
    """父回合派一个编码子回合(``mode="patch"``);拿到结果后 ``apply`` 决定
    它是否用自己的 apply_patch 落盘。子回合按 ``child_first`` 走:

    - ``read``:读 src.py → 用 apply_patch 改它 → 交说明。
    - ``test``:一上来就在副本里点名 run_test_profile(改之前,测试失败)。
    - ``read_test``:读 → 改 → 跑测试(此时副本里 VALUE 已是 2,测试通过)。
    - ``dispatch``:一上来就点名 dispatch_child_task(不在它的工具面里)。
    - ``out_of_scope``:先试着往范围外加文件,被拒后照常读、改、交说明。
    - ``only_out_of_scope``:只试着往范围外加文件,被拒后直接交说明。
    """

    _STEPS = {
        "read": ("read", "patch"),
        "test": ("test",),
        "read_test": ("read", "patch", "test"),
        "dispatch": ("dispatch",),
        "out_of_scope": ("out_of_scope", "read", "patch"),
        "only_out_of_scope": ("out_of_scope",),
    }

    def __init__(
        self, *, apply: bool = False, child_first: str = "read", finalize: bool = False,
        own_fix: bool = False,
    ) -> None:
        self.requests: list[tuple[str, ModelRequest]] = []
        self.labels: list[str] = []
        self.apply = apply
        self.child_first = child_first
        self.finalize = finalize
        #: True = 父级不采纳子补丁,落一份自己写的同样的改动。
        self.own_fix = own_fix
        self.parent_patch_arguments: list[str] = []

    def stream(self, request: ModelRequest):
        label = "child" if _is_child_request(request) else "parent"
        number = 1 + sum(item.startswith(label) for item in self.labels)
        self.labels.append(f"{label}#{number}")
        self.requests.append((label, request))
        results = _tool_results(request)
        if label == "child":
            steps = self._STEPS[self.child_first]
            if number > len(steps):
                return _text_stream(request, _CHILD_CODING_SUMMARY)
            step = steps[number - 1]
            if step == "test":
                return _tool_call_stream(
                    request, "run_test_profile", json.dumps({"profile_id": "unit"}),
                )
            if step == "dispatch":
                return _tool_call_stream(
                    request, "dispatch_child_task", json.dumps({"task": "nested"}),
                )
            if step == "out_of_scope":
                return _tool_call_stream(
                    request, "apply_patch",
                    json.dumps({"patch_json": _OUT_OF_SCOPE_PATCH}),
                )
            if step == "read":
                return _tool_call_stream(request, "read_file", _READ_FILE_CALL)
            read = next(
                item for item in reversed(results)
                if item.call_ref.call_id == "call-read_file"
            )
            return _tool_call_stream(
                request, "apply_patch",
                json.dumps({"patch_json": _update_patch(json.loads(read.content)["sha256"])}),
            )
        if not results:
            return _tool_call_stream(
                request, "dispatch_child_task",
                json.dumps({"task": _CHILD_CODING_TASK, "paths": ["src.py"], "mode": "patch"}),
            )
        if self.apply and results[-1].call_ref.call_id == "call-dispatch_child_task":
            patch_json = (
                _own_fix_patch(_sha(b"VALUE = 1\n")) if self.own_fix
                else json.loads(results[-1].content)["patch_json"]
            )
            self.parent_patch_arguments.append(patch_json)
            return _tool_call_stream(
                request, "apply_patch", json.dumps({"patch_json": patch_json}),
            )
        if self.finalize:
            # 父级落盘之后:看 Git 视图、在自己的目录上跑测试、交付。
            following = {
                "call-apply_patch": ("git_status", {}),
                "call-git_status": ("git_diff", {}),
                "call-git_diff": ("run_test_profile", {"profile_id": "unit"}),
                "call-run_test_profile": ("finalize_task", {}),
            }
            step = following.get(results[-1].call_ref.call_id)
            if step is not None:
                return _tool_call_stream(request, step[0], json.dumps(step[1]))
        return _text_stream(request, "done")


class _ParentEditsDuringChildModel(_CodingModel):
    """父级在子回合运行期间改了 src.py(模拟并发编辑)。

    子回合的第二个请求带着 read 结果:此时改真实目录,之后子回合交回的补丁
    还按派单那一刻的快照基线写。
    """

    def __init__(self, repo: Path, **kwargs) -> None:
        super().__init__(**kwargs)
        self._repo = repo
        self._mutated = False

    def stream(self, request: ModelRequest):
        if (
            not self._mutated
            and _is_child_request(request)
            and _tool_results(request)
        ):
            (self._repo / "src.py").write_bytes(b"VALUE = 999\n")
            self._mutated = True
        return super().stream(request)


def _requests(model, label: str) -> list[ModelRequest]:
    """脚本模型收到的某一侧(``parent`` / ``child``)的请求,按先后顺序。"""

    return [item for name, item in model.requests if name == label]


def _porcelain(repo: Path) -> str:
    executable = shutil.which("git")
    if executable is None:
        raise unittest.SkipTest("git is not installed")
    return subprocess.run(
        [executable, "-C", str(repo), "status", "--porcelain"],
        check=True, stdin=subprocess.DEVNULL, capture_output=True, text=True,
    ).stdout


def _agent_records(app: AppRuntime) -> list:
    control = app.assembled.agent_control
    ids = {
        event.stream_id.aggregate_id
        for event in app.assembled.store.read_all(after_position=0, limit=10_000)
        if event.stream_id.category == "agent"
    }
    return [record for record in map(control.graph.load, sorted(ids)) if record]


class RealDelegationPathTest(_AssembledFixture):
    """真实路径：模型的工具调用经生产 Loop 与账本到达 dispatch_child_task，
    子回合由真实 TurnWorker 执行，结果回到父回合的下一轮。"""

    def _app(self, model) -> AppRuntime:
        app = AppRuntime(self.config, model_client=model)
        self.addCleanup(app.close)
        return app

    def _git_status(self) -> str:
        executable = shutil.which("git")
        if executable is None:
            raise unittest.SkipTest("git is not installed")
        return subprocess.run(
            [executable, "-C", str(self.repo), "status", "--porcelain"],
            check=True, stdin=subprocess.DEVNULL, capture_output=True, text=True,
        ).stdout

    def test_dispatch_tool_executes_a_real_child_turn(self) -> None:
        model = _DelegatingModel()
        app = self._app(model)

        outcome = app.run("find where VALUE is defined; delegate the reading")

        # 父回合没有被委派打断:模型被问到第二轮,第二轮带着工具结果。子回合
        # 自己走了"读文件 → 交结论"两轮。
        self.assertEqual(
            ["parent#1", "child#1", "child#2", "parent#2"], model.labels
        )
        child_first, child_second = model.requests[1][1], model.requests[2][1]

        # 子回合的工具面 = 只读调研面 ∩ 已注册:没有写、测试、派单、收尾工具。
        self.assertEqual(sorted(DELEGABLE_TOOLS), sorted(_tool_names(child_first)))
        for name in (
            "apply_patch", "run_test_profile", "dispatch_child_task", "finalize_task",
        ):
            self.assertNotIn(name, _tool_names(child_first))

        # 子回合的指令是委派说明 + 阅读重点,不是父级的系统提示。
        instructions = [
            item for item in child_first.input_items
            if isinstance(item, InstructionMessage)
        ]
        self.assertEqual(
            [InstructionRole.SYSTEM, InstructionRole.DEVELOPER],
            [item.role for item in instructions],
        )
        self.assertTrue(instructions[0].content.startswith(_CHILD_SYSTEM_PREFIX))
        self.assertIn("src.py", instructions[1].content)
        self.assertNotIn(self.config.system_prompt, [item.content for item in instructions])

        # 任务正文只出现一次:就是回合自己的用户输入。
        users = [item for item in child_first.input_items if isinstance(item, UserMessage)]
        self.assertEqual(1, len(users))
        self.assertEqual(_CHILD_TASK, users[0].content)

        # 子回合真的读了文件:第二轮带着 read_file 的结果。
        read_results = _tool_results(child_second)
        self.assertEqual(["call-read_file"], [item.call_ref.call_id for item in read_results])
        self.assertIn("VALUE = 1", read_results[0].content)

        results = _tool_results(model.requests[3][1])
        self.assertEqual(1, len(results))
        self.assertFalse(results[0].is_error)
        payload = json.loads(results[0].content)
        child_id = UUID(payload["child_agent_id"])
        self.assertEqual(("completed", _CHILD_FINDING), (payload["child_state"], payload["result"]))
        self.assertIn("子 Agent 已完成只读调研回合", payload["note"])
        self.assertNotIn("error_code", payload)

        control = app.assembled.agent_control
        child = control.graph.load(child_id)
        self.assertEqual(AgentState.COMPLETED, child.state)
        self.assertEqual("delegate-1", child.principal_id)
        self.assertEqual(("src.py",), child.change_scope)
        # 没声明 tools = 整个只读调研面,作为持久权限事实落在子 Agent 记录上。
        self.assertEqual(tuple(sorted(DELEGABLE_TOOLS)), child.tool_scope)
        message = control.mailbox.load(child_id)[0]
        self.assertEqual(
            (MessageStatus.ACKED, None),
            (message.status, message.result_error_code),
        )
        turn = app.assembled.runtime.get_turn(child_turn_id(message.message_id))
        self.assertEqual(TurnStatus.COMPLETED, turn.status)
        # 父级邮箱收到子级结果。
        parent_results = control.mailbox.load(child.parent_agent_id)
        self.assertEqual([MessageKind.RESULT], [item.kind for item in parent_results])
        self.assertEqual(child.result_ref, parent_results[0].body_ref)

        # 父回合按任务回合的规则收场(脚本模型同样只回文字),不是异常冲出。
        self.assertEqual((False, "turn_failed"), (outcome.ok, outcome.code))
        self.assertEqual("d2:verification_required", outcome.payload["error"])

    def test_a_forced_write_from_a_child_is_refused_before_any_side_effect(self) -> None:
        model = _DelegatingModel(child_first="write")
        app = self._app(model)

        app.run("delegate outward")

        # 子回合硬点名 apply_patch:第一轮就被拒,没有第二轮。
        self.assertEqual(["parent#1", "child#1", "parent#2"], model.labels)
        payload = json.loads(_tool_results(model.requests[2][1])[0].content)
        self.assertEqual(
            ("failed", "d2_unknown_tool_requested", ""),
            (payload["child_state"], payload["error_code"], payload["result"]),
        )
        # 宿主仓库一个字节都没动。
        self.assertNotIn("child_note.txt", [item.name for item in self.repo.iterdir()])
        self.assertEqual("", self._git_status())

    def test_a_forced_dispatch_from_a_child_is_refused_and_spawns_nothing(self) -> None:
        # 子回合有自己的线程。它若能再派单,按线程签发会话根就等于给自己另发一棵
        # 根权限完整的新树,绕开父级权限子集、委派深度与按根记账的额度。现在
        # 派单工具根本不在它的工具面里。
        model = _DelegatingModel(child_first="dispatch")
        app = self._app(model)

        app.run("delegate outward")

        self.assertEqual(["parent#1", "child#1", "parent#2"], model.labels)
        payload = json.loads(_tool_results(model.requests[2][1])[0].content)
        self.assertEqual(
            ("failed", "d2_unknown_tool_requested"),
            (payload["child_state"], payload["error_code"]),
        )
        records = self._agent_records(app)
        self.assertEqual(
            [("delegate-1", "root"), ("root", None)],
            sorted((r.principal_id, r.parent_agent_id and "root") for r in records),
        )

    def test_the_same_write_is_live_on_the_parent_turn(self) -> None:
        # 反向对照:同一份补丁经父回合(根权限)在同一条装配上落得了盘——子回合
        # 写不进去是因为它的工具面,不是因为这套夹具里写工具本来就不可用。
        app = self._app(_ParentWritingModel())

        app.run("add a note")

        self.assertEqual(
            "written through apply_patch\n",
            (self.repo / "child_note.txt").read_text(encoding="utf-8"),
        )

    def _agent_records(self, app: AppRuntime) -> list:
        control = app.assembled.agent_control
        ids = {
            event.stream_id.aggregate_id
            for event in app.assembled.store.read_all(after_position=0, limit=10_000)
            if event.stream_id.category == "agent"
        }
        return [record for record in map(control.graph.load, sorted(ids)) if record]

    def test_the_tool_trace_names_the_child_turn_tools_too(self) -> None:
        # 交互层只收到父回合的模型事件,它的 calls 表里没有子回合的调用。工具
        # 轨迹此前把这些执行打成 "✓ ?";名字要从账本的持久事实取。
        import contextlib
        import io

        from koawa_agent_v2.runtime.cli import _print_tool_trace

        app = self._app(_DelegatingModel())
        app.run("delegate the reading")

        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            # 只有父回合自己那次派单调用是交互层认识的。
            _print_tool_trace(
                app, 0, {"call-dispatch_child_task": "dispatch_child_task"},
            )
        lines = [line for line in buffer.getvalue().splitlines() if "✓" in line]

        self.assertEqual(["  ✓ read_file", "  ✓ dispatch_child_task"], lines)
        self.assertNotIn("?", buffer.getvalue())


class CodingDelegationPathTest(_AssembledFixture):
    """真实路径上的编码子回合:在隔离副本里改 → 导成补丁交回 → 父级自己落盘。

    模型的工具调用经生产 Loop 与账本到达 dispatch_child_task;子回合由真实
    TurnWorker 执行,它的 apply_patch 走自己的注册表与策略链,写在副本上。
    """

    def _app(self, model, config: RuntimeConfig | None = None) -> AppRuntime:
        app = AppRuntime(config or self.config, model_client=model)
        self.addCleanup(app.close)
        return app

    def _child_copies(self) -> set[str]:
        return {
            path.name
            for path in Path(tempfile.gettempdir()).glob("koawa-child-*")
        }

    def _dispatch_payload(self, model: _CodingModel) -> dict:
        results = _tool_results(_requests(model, "parent")[1])
        return json.loads(results[0].content)

    def test_a_coding_child_hands_back_a_patch_and_leaves_the_real_directory_alone(self) -> None:
        model = _CodingModel()
        app = self._app(model)
        copies_before = self._child_copies()

        app.run("delegate the fix")

        # 父回合两轮(派单、收尾);子回合三轮(读、改、交说明)。
        self.assertEqual(
            ["parent#1", "child#1", "child#2", "child#3", "parent#2"],
            model.labels,
        )
        child_first = _requests(model, "child")[0]

        # 工具面 = 读三个 + apply_patch + run_test_profile:没有派单、收尾,也
        # 没有 git 类工具。
        self.assertEqual(sorted(CODING_TOOLS), _tool_names(child_first))
        instructions = [
            item for item in child_first.input_items
            if isinstance(item, InstructionMessage)
        ]
        self.assertEqual(
            [InstructionRole.SYSTEM, InstructionRole.DEVELOPER, InstructionRole.DEVELOPER],
            [item.role for item in instructions],
        )
        self.assertTrue(instructions[0].content.startswith(_CODING_SYSTEM_PREFIX))
        self.assertIn("允许改动的范围", instructions[1].content)
        self.assertIn("src.py", instructions[1].content)
        # 子回合知道自己能用哪些测试 profile(与父级同一条 runtime 事实)。
        self.assertIn('the registered test profiles are "unit"', instructions[2].content)
        # 任务正文只出现一次。
        self.assertEqual(
            [_CHILD_CODING_TASK],
            [item.content for item in child_first.input_items if isinstance(item, UserMessage)],
        )

        payload = self._dispatch_payload(model)
        self.assertEqual(
            ("completed", _CHILD_CODING_SUMMARY),
            (payload["child_state"], payload["result"]),
        )
        self.assertEqual(["src.py"], payload["changed_files"])
        self.assertNotIn("error_code", payload)
        # 候选没动过:没有冲突,交回的补丁可以直接落盘。
        self.assertNotIn("conflicts", payload)
        self.assertIn("真实目录现在还没有任何变化", payload["note"])
        # 子回合这次没跑测试:证据如实说没有运行,更没有"这一版通过了"。
        tests = payload["tests"]
        self.assertEqual(
            (0, False, [], []),
            (tests["run_count"], tests["current_candidate_passed"], tests["runs"],
             tests["side_effect_paths"]),
        )
        patch = parse_patch_document(payload["patch_json"])
        self.assertEqual(patch.document_sha256, payload["patch_sha256"])
        self.assertEqual("src.py", patch.changes[0].path)
        self.assertTrue(payload["preview"]["ok"])

        # 父级没有落盘:真实目录一个字节都没动,也没有多出文件。
        self.assertEqual("VALUE = 1\n", (self.repo / "src.py").read_text(encoding="utf-8"))
        self.assertEqual("", _porcelain(self.repo))
        # 隔离副本和试放样本都已清掉,临时目录里没有留下东西。
        self.assertEqual(copies_before, self._child_copies())
        # 默认档:父级工具面的目录就是配置里的仓库(真实装配,不是替身)。
        self.assertEqual(self.repo.resolve(), tool_surface_root(app.assembled))
        # 没声明 tools = 整个编码面,作为持久权限事实落在子 Agent 记录上。
        child = app.assembled.agent_control.graph.load(
            UUID(payload["child_agent_id"]),
        )
        self.assertEqual(tuple(sorted(CODING_TOOLS)), child.tool_scope)
        self.assertEqual(("src.py",), child.change_scope)
        self.assertEqual(AgentState.COMPLETED, child.state)

    def test_a_conflicting_change_is_held_back_and_reported(self) -> None:
        # 父级在子回合运行期间改了 src.py:交回时 conflicts 列出它,这份改动
        # 不进补丁;父级基于更新后的候选重新派单,而不是落盘时才撞
        # patch_context_mismatch。
        model = _ParentEditsDuringChildModel(self.repo)
        app = self._app(model)

        app.run("delegate the fix")

        payload = self._dispatch_payload(model)
        self.assertEqual("completed", payload["child_state"])
        # conflicts 带子回合想改成的内容:父级据此判断重叠,决定抛弃、覆盖或重派。
        self.assertEqual(
            [{"path": "src.py", "reason": "candidate_changed", "operation": "update",
              "content": "VALUE = 2\n"}],
            payload["conflicts"],
        )
        # 唯一的一处改动冲突了:没有可交回的补丁。
        self.assertEqual([], payload["changed_files"])
        self.assertNotIn("patch_json", payload)
        self.assertIn("重新派单", payload["note"])
        # 补丁按派单那一刻的快照基线写;原样落到更新后的候选上确实会被拒。
        self.assertEqual("VALUE = 999\n", (self.repo / "src.py").read_text(encoding="utf-8"))

    def test_the_parent_lands_the_childs_patch_through_its_own_apply_patch(self) -> None:
        model = _CodingModel(apply=True)
        app = self._app(model)

        app.run("delegate the fix")

        self.assertEqual(
            ["parent#1", "child#1", "child#2", "child#3", "parent#2", "parent#3"],
            model.labels,
        )
        handed_over = self._dispatch_payload(model)
        # 父级原样传给自己的 apply_patch 的,就是交回的那份补丁。
        self.assertEqual([handed_over["patch_json"]], model.parent_patch_arguments)
        # 第三轮的请求里带着两个结果(派单的、落盘的),要的是落盘那个。
        applied = json.loads(next(
            item for item in _tool_results(_requests(model, "parent")[2])
            if item.call_ref.call_id == "call-apply_patch"
        ).content)
        self.assertTrue(applied["ok"], applied)
        # 父级落盘回执里的补丁摘要 = 交回时的摘要:同一份补丁,没有走样。
        self.assertEqual(handed_over["patch_sha256"], applied["patch_sha256"])
        self.assertEqual(
            "VALUE = 2\n", (self.repo / "src.py").read_text(encoding="utf-8"),
        )
        self.assertEqual(" M src.py\n", _porcelain(self.repo))

    def test_a_coding_child_runs_tests_in_its_own_copy_and_hands_back_evidence(self) -> None:
        model = _CodingModel(child_first="read_test")
        app = self._app(model)

        app.run("delegate the fix")

        # 子回合四轮:读、改、跑测试、交说明。
        self.assertEqual(
            ["parent#1", "child#1", "child#2", "child#3", "child#4", "parent#2"],
            model.labels,
        )
        payload = self._dispatch_payload(model)
        self.assertEqual(("completed", ["src.py"]), (payload["child_state"], payload["changed_files"]))
        tests = payload["tests"]
        self.assertEqual(1, tests["run_count"], tests)
        self.assertEqual(("unit", "passed", 0), (
            tests["runs"][0]["profile_id"], tests["runs"][0]["outcome"], tests["runs"][0]["exit_code"],
        ))
        # 通过的那一版就是交回的这一版。
        self.assertIs(True, tests["current_candidate_passed"])
        self.assertEqual([], tests["side_effect_paths"])
        self.assertIn("current_candidate_passed", payload["note"])
        # 反向对照:仓库里那个测试断言 VALUE == 2,而真实目录里 VALUE 还是 1。
        # 证据说"通过",所以被测的只能是副本——同一个测试在真实目录里会失败。
        self.assertEqual("VALUE = 1\n", (self.repo / "src.py").read_text(encoding="utf-8"))
        self.assertEqual("", _porcelain(self.repo))
        self.assertEqual(
            "VALUE = 2\n",
            parse_patch_document(payload["patch_json"]).changes[0].hunks[0].new_lines[0] + "\n",
        )

    def test_a_failing_test_run_is_handed_back_as_failed_evidence(self) -> None:
        model = _CodingModel(child_first="test")
        app = self._app(model)

        app.run("delegate the fix")

        # 子回合改之前跑了一次测试(失败):证据如实是失败,不替任何版本背书。
        payload = self._dispatch_payload(model)
        tests = payload["tests"]
        self.assertEqual(1, tests["run_count"], tests)
        self.assertEqual("failed", tests["runs"][0]["outcome"])
        self.assertIs(False, tests["current_candidate_passed"])

    def _final_report(self, model: _CodingModel) -> dict:
        reports = [
            json.loads(item.content)
            for request in _requests(model, "parent")
            for item in _tool_results(request)
            if item.call_ref.call_id == "call-finalize_task"
        ]
        self.assertEqual(1, len(reports), str(reports)[:400])
        return reports[0]

    def test_the_parents_final_report_links_the_adopted_child_patch(self) -> None:
        # 逐级交付门:父级原样采纳子补丁后,在自己的目录上重跑测试并交付;报告
        # 把目标基线、最终补丁和被测版本对上,并列出被采纳的子补丁及其证据。
        model = _CodingModel(child_first="read_test", apply=True, finalize=True)
        app = self._app(model)

        app.run("delegate the fix")

        handed = self._dispatch_payload(model)
        report = self._final_report(model)
        self.assertTrue(report["ok"], report)
        self.assertEqual([handed["patch_sha256"]], report["patch_sha256"])
        self.assertEqual(
            [{"child_agent_id": handed["child_agent_id"], "changed_files": ["src.py"],
              "tests": handed["tests"]}],
            report["child_patches"],
        )
        head = _git_output(self.repo, "rev-parse", "HEAD")
        self.assertEqual(head, report["baseline_ref"])
        self.assertEqual(
            hashlib.sha256(
                json.dumps([head, report["diff_sha256"]], ensure_ascii=True, separators=(",", ":"))
                .encode("ascii")
            ).hexdigest(),
            report["tested_version_sha256"],
        )
        # 子回合的证据只说明子回合的副本:父级自己也跑过测试才交付得了。
        self.assertEqual(1, report["test_runs"])
        self.assertEqual("VALUE = 2\n", (self.repo / "src.py").read_text(encoding="utf-8"))

    def test_a_child_patch_the_parent_did_not_adopt_is_not_in_the_final_report(self) -> None:
        # 对照:父级收到了子补丁但没有采纳,自己改完交付——报告里没有子补丁。
        model = _CodingModel(child_first="read", apply=True, finalize=True, own_fix=True)
        app = self._app(model)

        app.run("delegate the fix")

        handed = self._dispatch_payload(model)
        report = self._final_report(model)
        self.assertNotIn("child_patches", report)
        self.assertNotIn(handed["patch_sha256"], report["patch_sha256"])
        self.assertEqual("VALUE = 1 + 1\n", (self.repo / "src.py").read_text(encoding="utf-8"))

    def test_a_coding_child_still_cannot_dispatch(self) -> None:
        model = _CodingModel(child_first="dispatch")
        app = self._app(model)

        app.run("delegate the fix")

        # 子回合点名 dispatch_child_task:第一轮就被拒,没有第二轮。
        self.assertEqual(["parent#1", "child#1", "parent#2"], model.labels)
        payload = self._dispatch_payload(model)
        self.assertEqual(
            ("failed", "d2_unknown_tool_requested"),
            (payload["child_state"], payload["error_code"]),
        )
        self.assertNotIn("patch_json", payload)
        self.assertEqual("", _porcelain(self.repo))

    def test_the_child_test_decision_follows_the_parent_configuration(self) -> None:
        # 父级配了"测试要拒":子回合在副本上也跑不了,委派不是绕开的路。
        config = replace(
            self.config, policy=replace(self.config.policy, test_decision=Decision.DENY),
        )
        model = _CodingModel(child_first="read_test")
        app = self._app(model, config)

        app.run("delegate the fix")

        refused = next(
            item for item in _tool_results(_requests(model, "child")[3])
            if item.call_ref.call_id == "call-run_test_profile"
        )
        self.assertTrue(refused.is_error, refused.content)
        payload = self._dispatch_payload(model)
        self.assertEqual("completed", payload["child_state"])
        self.assertEqual(
            (0, False), (payload["tests"]["run_count"], payload["tests"]["current_candidate_passed"]),
        )

    def test_an_out_of_scope_write_is_refused_in_the_copy_on_the_spot(self) -> None:
        model = _CodingModel(child_first="out_of_scope")
        app = self._app(model)

        app.run("delegate the fix")

        child_requests = _requests(model, "child")
        self.assertEqual(4, len(child_requests))
        refused = _tool_results(child_requests[1])[0]
        self.assertTrue(refused.is_error)
        self.assertIn("delegation_patch_outside_scope", refused.content)
        # 越界的那次没有留下痕迹:交回的补丁里只有范围内的文件。
        payload = self._dispatch_payload(model)
        self.assertEqual(
            ("completed", ["src.py"]),
            (payload["child_state"], payload["changed_files"]),
        )
        self.assertEqual("", _porcelain(self.repo))

    def test_a_child_that_changed_nothing_in_scope_hands_back_no_patch(self) -> None:
        model = _CodingModel(child_first="only_out_of_scope")
        app = self._app(model)

        app.run("delegate the fix")

        payload = self._dispatch_payload(model)
        self.assertEqual(
            ("completed", []), (payload["child_state"], payload["changed_files"]),
        )
        self.assertNotIn("patch_json", payload)
        self.assertIn("没有改动任何文件", payload["note"])
        self.assertEqual("", _porcelain(self.repo))

    def test_patch_mode_is_refused_when_the_parent_cannot_write(self) -> None:
        # 父级自己的 apply_patch 被策略拒绝:编码子回合的补丁没有去处。
        config = replace(
            self.config,
            policy=replace(self.config.policy, patch_decision=Decision.DENY),
        )
        model = _CodingModel()
        app = self._app(model, config)

        app.run("delegate the fix")

        self.assertEqual(["parent#1", "parent#2"], model.labels)
        refused = _tool_results(_requests(model, "parent")[1])[0]
        self.assertTrue(refused.is_error)
        self.assertEqual(
            {"error": {"code": "delegation_coding_unavailable"}},
            json.loads(refused.content),
        )
        # 被拒的派单零写入:没有签发任何子 Agent,仓库没动。
        self.assertEqual(
            [], [r for r in _agent_records(app) if r.principal_id.startswith("delegate-")],
        )
        self.assertEqual("", _porcelain(self.repo))

    def test_when_no_test_runner_can_be_built_the_child_gets_no_test_surface(self) -> None:
        # 给副本配不出测试运行器(这里模拟容器守护进程不可用):子回合照常改
        # 代码,但没有 run_test_profile,回执里没有证据,说明里写明没在副本上
        # 测过。父级自己的运行器不受影响。
        model = _CodingModel()
        app = self._app(model)
        build_runner = assembly._build_command_runner

        def parent_only(config, store, *, user_trust=False):
            if Path(config.repo) != self.repo.resolve():
                raise CommandRunnerError("docker_daemon_unavailable")
            return build_runner(config, store, user_trust=user_trust)

        with mock.patch.object(assembly, "_build_command_runner", parent_only):
            app.run("delegate the fix")

        child_first = _requests(model, "child")[0]
        self.assertEqual(
            sorted(CODING_TOOLS - {"run_test_profile"}), _tool_names(child_first),
        )
        instructions = [
            item for item in child_first.input_items if isinstance(item, InstructionMessage)
        ]
        self.assertEqual(2, len(instructions))
        payload = self._dispatch_payload(model)
        self.assertEqual("completed", payload["child_state"])
        self.assertEqual(["src.py"], payload["changed_files"])
        self.assertNotIn("tests", payload)
        self.assertIn("这次子回合没有测试面", payload["note"])


class ChildWorkerConstructionTest(_AssembledFixture):
    """子回合 worker 与父回合 worker 用同一套装配,只有系统指令与工具面不同。

    子回合的 worker 由委派模块直接构造(不经 ``build_worker``),所以这里把
    两边的构造结果逐项对齐:装配层以后给 worker 加参数而委派这边没跟上,
    这组断言会先红。
    """

    _SHARED = (
        "_runtime",
        "_provider",
        "_model",
        "_max_output_tokens",
        "_checkpoint_store",
        "_owner_id",
        "_lease_seconds",
    )

    def _child(self):
        return _scoped_builder(self.assembled)(
            allowed_tools=DELEGABLE_TOOLS, initial_context=(),
        )

    def test_the_child_worker_shares_the_assembly_with_the_parent_worker(self) -> None:
        parent = self.assembled.build_worker((), task_mode=False, claim_gate=False)
        child = self._child()

        for name in self._SHARED:
            with self.subTest(attribute=name):
                self.assertEqual(getattr(parent, name), getattr(child, name))
        # 每 Turn 一份独立 Loop(同一次装配不共用可变状态)。
        self.assertIsNot(child._loop, parent._loop)
        # 会话面回合:没有任务完成门,也不启用 claim gate。
        self.assertIsNone(child._loop._completion_gate)
        self.assertFalse(child._loop._claim_gate)

    def test_the_child_instructions_are_the_delegate_prompt_and_nothing_else(self) -> None:
        # 父回合那条档位"写目标"说明描述的是父回合的写入目标,不进子回合。
        child = self._child()

        self.assertEqual(
            (InstructionMessage(InstructionRole.SYSTEM, _DELEGATE_SYSTEM),),
            child._instructions,
        )
        self.assertEqual((), child._initial_context)

    def test_the_child_loop_sees_only_the_delegable_tools(self) -> None:
        parent = self.assembled.build_worker((), task_mode=False, claim_gate=False)
        child = self._child()

        self.assertEqual(
            DELEGABLE_TOOLS & parent._loop._available_tools,
            child._loop._available_tools,
        )
        self.assertIn("apply_patch", parent._loop._available_tools)
        self.assertNotIn("apply_patch", child._loop._available_tools)


class WiringSourceGuardTest(unittest.TestCase):
    """源码守卫：wiring 必须在生产调用点，防止再次出现「测试有、生产没有」。"""

    def test_assembly_calls_build_delegation(self) -> None:
        source = (_ROOT / "src/koawa_agent_v2/runtime/assembly.py").read_text(
            encoding="utf-8",
        )
        self.assertIn("build_delegation(", source)
        self.assertIn("_finish_delegation(", source)
        self.assertIn("delegation_registrar(", source)

    def test_app_turns_calls_recover_child_turns(self) -> None:
        source = (_ROOT / "src/koawa_agent_v2/runtime/app_turns.py").read_text(
            encoding="utf-8",
        )
        self.assertIn("recover_child_turns(", source)


class _RecordingRegistry:
    def __init__(self) -> None:
        self.entries: dict[str, object] = {}

    def register(self, spec, handler) -> None:
        self.entries[spec.name] = handler


def _child_record(tool_scope=(), change_scope=()):
    return SimpleNamespace(tool_scope=tuple(tool_scope), change_scope=tuple(change_scope))


def _built_worker(status: str, *, final_text=None, error=None):
    return SimpleNamespace(
        execute=mock.Mock(
            return_value=SimpleNamespace(
                loop_result=SimpleNamespace(final_text=final_text),
                turn=SimpleNamespace(
                    status=SimpleNamespace(value=status), outcome=None, error=error,
                ),
            )
        )
    )


class DelegationOutcomeCodesTest(unittest.TestCase):
    """委派执行面的稳定结果码与工具面来源。"""

    def test_dispatch_before_the_runtime_is_attached_is_unavailable(self) -> None:
        registry = _RecordingRegistry()
        delegation_registrar(DelegationHolder())(registry)

        result = registry.entries["dispatch_child_task"](
            DelegationArguments(task="inspect src.py"), context=SimpleNamespace(),
        )

        self.assertTrue(result.is_error)
        self.assertEqual(
            {"error": {"code": "delegation_unavailable"}}, json.loads(result.content)
        )

    def test_dispatch_reaches_the_runtime_once_attached(self) -> None:
        holder = DelegationHolder()
        registry = _RecordingRegistry()
        delegation_registrar(holder)(registry)
        runtime = SimpleNamespace(
            run_delegation=mock.Mock(
                return_value={
                    "child_agent_id": str(uuid4()), "child_state": "completed",
                    "message_id": str(uuid4()), "turn_id": str(uuid4()),
                    "result": "found", "slot_held": False,
                }
            )
        )
        holder.attach(runtime)

        result = registry.entries["dispatch_child_task"](
            DelegationArguments(task="inspect src.py"),
            context=SimpleNamespace(turn_id=uuid4()),
        )

        self.assertFalse(result.is_error)
        self.assertEqual("found", json.loads(result.content)["result"])
        runtime.run_delegation.assert_called_once()

    def test_the_dispatch_tool_hands_the_declaration_to_the_runtime(self) -> None:
        delegation = SimpleNamespace(
            run_delegation=mock.Mock(
                return_value={
                    "child_agent_id": str(uuid4()), "child_state": "failed",
                    "result": "", "error_code": "d2_verification_required",
                }
            )
        )

        DelegationTool(delegation)(
            DelegationArguments(
                task="inspect src.py", paths=("src/",),
                tools=("read_file",), scopes=("workspace.read",),
            ),
            context=SimpleNamespace(turn_id=uuid4()),
        )

        delegation.run_delegation.assert_called_once_with(
            turn_id=mock.ANY, task="inspect src.py",
            paths=("src/",), tools=("read_file",), scopes=("workspace.read",),
            mode="research",
        )

    def test_the_dispatch_tool_hands_the_patch_mode_to_the_runtime(self) -> None:
        delegation = SimpleNamespace(
            run_delegation=mock.Mock(
                return_value={
                    "child_agent_id": str(uuid4()), "child_state": "completed",
                    "result": "", "error_code": None, "patch": None,
                }
            )
        )

        result = DelegationTool(delegation)(
            DelegationArguments(task="fix it", mode="patch"),
            context=SimpleNamespace(turn_id=uuid4()),
        )

        self.assertFalse(result.is_error)
        delegation.run_delegation.assert_called_once_with(
            turn_id=mock.ANY, task="fix it", paths=(), tools=(), scopes=(),
            mode="patch",
        )

    def test_a_failed_child_turn_keeps_its_failure_reason(self) -> None:
        # 失败原因在 turn.error；turn.outcome 是成功摘要，失败时为空。
        worker = _built_worker("failed", error="d2:verification_required")
        executor = TurnWorkerChildExecutor(
            _TurnRuntimeStub(), child_record=lambda agent_id: _child_record(),
            build_worker=lambda **options: worker,
        )

        outcome = executor.execute(_child_request())

        self.assertEqual(("failed", "d2:verification_required"), (outcome.status, outcome.error_code))

    def test_a_turn_that_is_not_queued_is_not_executed_twice(self) -> None:
        # 真实 TurnWorker 只从 QUEUED 启动；已在运行的子回合不盲目再跑一次。
        built: list[object] = []
        executor = TurnWorkerChildExecutor(
            _TurnRuntimeStub(status="running"), child_record=lambda agent_id: _child_record(),
            build_worker=lambda **options: built.append(options),
        )

        outcome = executor.execute(_child_request())

        self.assertEqual(("outcome_unknown", "child_turn_state_invalid"), (outcome.status, outcome.error_code))
        self.assertEqual([], built)

    def test_a_child_turn_that_did_not_finish_is_reported_unknown(self) -> None:
        # 取消/等待等收场不是失败：报 outcome_unknown（合法状态），不是崩在非法的 "unknown"。
        executor = TurnWorkerChildExecutor(
            _TurnRuntimeStub(), child_record=lambda agent_id: _child_record(),
            build_worker=lambda **options: _built_worker("cancelled"),
        )

        outcome = executor.execute(_child_request())

        self.assertEqual("outcome_unknown", outcome.status)

    def test_an_executor_without_a_builder_fails_closed(self) -> None:
        executor = TurnWorkerChildExecutor(
            _TurnRuntimeStub(), child_record=lambda agent_id: _child_record(),
        )

        outcome = executor.execute(_child_request())

        self.assertEqual(
            ("failed", "delegation:worker_not_attached"),
            (outcome.status, outcome.error_code),
        )

    def test_a_coding_child_without_a_runner_is_unavailable(self) -> None:
        executor = TurnWorkerChildExecutor(
            _TurnRuntimeStub(),
            child_record=lambda agent_id: _child_record(tool_scope=("apply_patch",)),
            build_worker=lambda **options: self.fail("no worker may be built"),
        )

        with self.assertRaises(AgentError) as raised:
            executor.execute(_child_request())

        self.assertEqual("delegation_coding_unavailable", raised.exception.code)

    def test_a_coding_child_turn_is_never_resumed(self) -> None:
        # 隔离副本只活一次:等过审批或进程重启之后的续跑,副本已经不在了。
        for resumed in ({"attempt": 1}, {"last_resume_response": "paused"}):
            with self.subTest(resumed=resumed):
                opened: list[dict] = []

                class _ResumedRuntime:
                    def get_turn(self, turn_id):
                        return SimpleNamespace(
                            version=3, current_run_id=uuid4(),
                            status=TurnStatus.QUEUED,
                            **{"attempt": 0, "last_resume_response": None, **resumed},
                        )

                executor = TurnWorkerChildExecutor(
                    _ResumedRuntime(),
                    child_record=lambda agent_id: _child_record(tool_scope=("apply_patch",)),
                )
                executor.set_builder(
                    lambda **options: self.fail("no worker may be built"),
                    coding=SimpleNamespace(open=lambda **options: opened.append(options)),
                )

                with self.assertRaises(AgentError) as raised:
                    executor.execute(_child_request())

                self.assertEqual(
                    "delegation_coding_turn_not_resumable", raised.exception.code,
                )
                self.assertEqual([], opened)

    def test_a_handed_over_patch_travels_to_the_parent_verbatim(self) -> None:
        patch_json = _update_patch("0" * 64)
        delegation = SimpleNamespace(
            run_delegation=mock.Mock(
                return_value={
                    "child_agent_id": str(uuid4()), "child_state": "completed",
                    "result": "changed", "error_code": None,
                    "patch": ChildPatch(
                        document={"schema_version": 1, "changes": []},
                        patch_json=patch_json, patch_sha256="1" * 64,
                        changed_files=("src.py",), preview={"ok": True},
                    ),
                }
            )
        )

        payload = json.loads(DelegationTool(delegation)(
            DelegationArguments(task="fix", mode="patch"),
            context=SimpleNamespace(turn_id=uuid4()),
        ).content)

        self.assertEqual(
            ("completed", "changed", ["src.py"]),
            (payload["child_state"], payload["result"], payload["changed_files"]),
        )
        self.assertEqual(patch_json, payload["patch_json"])
        self.assertEqual("1" * 64, payload["patch_sha256"])
        self.assertEqual({"ok": True}, payload["preview"])
        self.assertIn("真实目录现在还没有任何变化", payload["note"])
        self.assertNotIn("error_code", payload)

    def test_a_completed_coding_child_whose_patch_was_refused_reports_why(self) -> None:
        delegation = SimpleNamespace(
            run_delegation=mock.Mock(
                return_value={
                    "child_agent_id": str(uuid4()), "child_state": "completed",
                    "result": "I edited docs.", "error_code": "delegation_patch_outside_scope",
                    "patch": ChildPatch(
                        document={"schema_version": 1, "changes": []},
                        patch_json="", patch_sha256="", changed_files=(), preview={},
                    ),
                }
            )
        )

        payload = json.loads(DelegationTool(delegation)(
            DelegationArguments(task="fix", mode="patch"),
            context=SimpleNamespace(turn_id=uuid4()),
        ).content)

        self.assertEqual([], payload["changed_files"])
        self.assertNotIn("patch_json", payload)
        self.assertEqual("delegation_patch_outside_scope", payload["error_code"])
        self.assertIn("没有通过核对(delegation_patch_outside_scope)", payload["note"])
        self.assertIn("整份改动都没有交回", payload["note"])

    def test_the_child_tool_surface_is_the_durable_scope_within_the_delegable_set(self) -> None:
        self.assertEqual(DELEGABLE_TOOLS, TurnWorkerChildExecutor.allowed_tools(()))
        self.assertEqual(
            frozenset({"read_file", "search_text"}),
            TurnWorkerChildExecutor.allowed_tools(("search_text", "read_file", "search_text")),
        )
        # 只读调研的名单里写了调研面之外的工具:只留交集,一个都不越界。
        self.assertEqual(
            frozenset({"read_file"}),
            TurnWorkerChildExecutor.allowed_tools(
                ("read_file", "dispatch_child_task", "run_test_profile"),
            ),
        )
        for name in ("apply_patch", "run_test_profile", "dispatch_child_task", "finalize_task"):
            self.assertNotIn(name, DELEGABLE_TOOLS)

    def test_a_scope_naming_apply_patch_is_a_coding_child(self) -> None:
        # 持久名单里有 apply_patch = 编码子回合:读三个 + apply_patch +
        # run_test_profile(测试跑在它自己的副本上);派单、收尾照旧一个都不带。
        self.assertEqual(
            frozenset({"read_file", "apply_patch"}),
            TurnWorkerChildExecutor.allowed_tools(
                ("read_file", "apply_patch", "dispatch_child_task", "finalize_task"),
            ),
        )
        self.assertEqual(
            frozenset({"apply_patch"}),
            TurnWorkerChildExecutor.allowed_tools(("apply_patch",)),
        )
        self.assertEqual(CODING_TOOLS, TurnWorkerChildExecutor.allowed_tools(tuple(CODING_TOOLS)))
        self.assertIn("run_test_profile", CODING_TOOLS)
        for name in ("dispatch_child_task", "finalize_task", "git_diff"):
            self.assertNotIn(name, CODING_TOOLS)
        self.assertTrue(CODING_TOOLS <= ALL_DELEGABLE_TOOLS)
        self.assertTrue(DELEGABLE_TOOLS <= ALL_DELEGABLE_TOOLS)

    def test_the_worker_is_built_from_the_durable_record_not_the_request(self) -> None:
        built: list[dict] = []
        record = _child_record(tool_scope=("read_file",), change_scope=("src/", "docs/"))

        def build(**options):
            built.append(options)
            return _built_worker("completed", final_text="  done  ")

        executor = TurnWorkerChildExecutor(
            _TurnRuntimeStub(), child_record=lambda agent_id: record, build_worker=build,
        )

        outcome = executor.execute(_child_request())

        self.assertEqual(("completed", "done"), (outcome.status, outcome.result))
        (options,) = built
        self.assertEqual(frozenset({"read_file"}), options["allowed_tools"])
        # 父级声明的路径作为阅读重点提示交给子回合;任务正文不放种子。
        (hint,) = options["initial_context"]
        self.assertEqual(InstructionRole.DEVELOPER, hint.role)
        self.assertIn("src/", hint.content)
        self.assertIn("docs/", hint.content)

    def test_no_paths_means_no_hint_and_the_whole_read_only_surface(self) -> None:
        built: list[dict] = []

        def build(**options):
            built.append(options)
            return _built_worker("completed", final_text="ok")

        executor = TurnWorkerChildExecutor(
            _TurnRuntimeStub(), child_record=lambda agent_id: _child_record(),
            build_worker=build,
        )

        executor.execute(_child_request())

        (options,) = built
        self.assertEqual(DELEGABLE_TOOLS, options["allowed_tools"])
        self.assertEqual((), options["initial_context"])

    def test_a_child_without_a_durable_record_fails_without_building_a_worker(self) -> None:
        def missing(agent_id):
            raise AgentError("agent_missing")

        built: list[dict] = []
        executor = TurnWorkerChildExecutor(
            _TurnRuntimeStub(), child_record=missing,
            build_worker=lambda **options: built.append(options),
        )

        outcome = executor.execute(_child_request())

        self.assertEqual(("failed", "agent_missing"), (outcome.status, outcome.error_code))
        self.assertEqual([], built)

    def test_only_a_turn_bound_to_a_child_message_counts_as_a_child_turn(self) -> None:
        from tests.test_delegation_recovery import open_process

        temporary = tempfile.TemporaryDirectory(prefix="koawa-delegation-identity-")
        self.addCleanup(temporary.cleanup)
        store, control, runtime, delegation = open_process(
            Path(temporary.name) / "delegation.sqlite3", "identity",
        )
        self.addCleanup(delegation.scheduler.close)
        # 会话线程：工作区引用恰好以 agent: 开头，但没有任何消息与它的 Turn 绑定。
        lookalike = runtime.create_thread(f"agent:{uuid4()}")
        session_turn = runtime.create_turn(
            lookalike.thread_id, "delegate", expected_thread_version=lookalike.version,
        )
        self.assertFalse(
            delegation._is_delegated_turn(runtime.get_turn(session_turn.turn_id))
        )
        # 真正的子回合：子线程 agent:<id>，邮箱里的消息与 Turn 按确定性 id 绑定。
        session = runtime.create_thread("repo")
        root, root_run = delegation._root_for_thread(session.thread_id)
        child = control.graph.load(
            control.spawn_agent(
                parent_agent_id=root.agent_id, parent_run_id=root_run.run_id,
                task_id="delegate-1", principal_id="delegate-1",
                scopes=("workspace.read",),
            ).agent_id
        )
        message = delegation.dispatcher.dispatch(
            parent_agent_id=root.agent_id, child_agent_id=child.agent_id,
            body_ref="inspect", idempotency_key="delegate:identity:1",
            parent_run_id=root_run.run_id,
        )
        thread_id, child_turn = delegation.scheduler._bind_turn(child.agent_id, message)
        self.assertEqual(
            f"agent:{child.agent_id}", runtime.get_thread(thread_id).workspace_ref
        )
        self.assertTrue(delegation._is_delegated_turn(child_turn))

        events_before = len(store.read_all(after_position=0, limit=10_000))
        with self.assertRaises(AgentError) as raised:
            delegation.run_delegation(turn_id=child_turn.turn_id, task="nested")

        self.assertEqual("delegation_nested_unsupported", raised.exception.code)
        # 拒绝即零写入：没有给子线程签发会话根。
        self.assertEqual(
            events_before, len(store.read_all(after_position=0, limit=10_000))
        )

    def test_the_result_note_follows_the_child_state(self) -> None:
        for state, expected in (
            ("completed", "子 Agent 已完成只读调研回合"),
            ("failed", "子回合失败"),
            ("waiting", "子回合仍在等待"),
            ("outcome_unknown", "子回合的结果未知"),
        ):
            with self.subTest(state=state):
                delegation = SimpleNamespace(
                    run_delegation=mock.Mock(
                        return_value={
                            "child_agent_id": str(uuid4()), "child_state": state,
                            "result": "", "error_code": None,
                        }
                    )
                )

                result = DelegationTool(delegation)(
                    DelegationArguments(task="inspect src.py"),
                    context=SimpleNamespace(turn_id=uuid4()),
                )

                payload = json.loads(result.content)
                self.assertIn(expected, payload["note"])
                self.assertNotIn("error_code", payload)
                if state != "completed":
                    # 没完成就不许说成子 Agent 已完成了委派回合。
                    self.assertNotIn("子 Agent 已完成", payload["note"])


class DelegationDeclarationTest(unittest.TestCase):
    """派单声明 → 子 Agent 的持久权限事实;被拒的派单零写入;任务不截断。"""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="koawa-delegation-declare-")
        self.addCleanup(temporary.cleanup)
        self.store = SqliteEventStore(Path(temporary.name) / "delegation.sqlite3")
        self.control = AgentControlPlane(
            self.store,
            limits=AgentBudgetLimits(
                max_depth=4, max_total_agents=16, max_concurrent_children=8,
            ),
            owner_id="operator-7",
        )
        self.runtime = ThreadRuntime(self.store, actor="declare", owner_id="operator-7")
        delegation = ThreadDelegationRuntime(
            self.control, self.runtime, client=_TextModel(),
            provider="lane-f", model="lane-f-model", turn_executor=_StubTurnExecutor(),
        )
        self.delegation = delegation
        self.addCleanup(delegation.scheduler.close)
        thread = self.runtime.create_thread("repo")
        self.turn = self.runtime.create_turn(
            thread.thread_id, "delegate", expected_thread_version=thread.version,
        )

    def _events(self) -> int:
        return len(self.store.read_all(after_position=0, limit=10_000))

    def _child(self, outcome):
        return self.control.graph.load(UUID(outcome["child_agent_id"]))

    def test_declared_tools_and_paths_become_the_child_record(self) -> None:
        outcome = self.delegation.run_delegation(
            turn_id=self.turn.turn_id, task="inspect",
            tools=["search_text", "read_file", "search_text"],
            paths=["src/"], scopes=["workspace.read"],
        )
        child = self._child(outcome)

        self.assertEqual(("read_file", "search_text"), child.tool_scope)
        self.assertEqual(("src/",), child.change_scope)
        self.assertEqual(("workspace.read",), child.scopes)
        self.assertEqual("stub-done", outcome["result"])

    def test_undeclared_tools_mean_the_whole_read_only_surface(self) -> None:
        child = self._child(
            self.delegation.run_delegation(turn_id=self.turn.turn_id, task="inspect")
        )

        self.assertEqual(tuple(sorted(DELEGABLE_TOOLS)), child.tool_scope)

    def _attach_writable_parent(self, policy: PolicyConfig = PolicyConfig()) -> None:
        """接上一个"父级可以写"的最小装配:编码子回合的派单前置检查只看这些。"""

        self.delegation.attach(SimpleNamespace(
            config=SimpleNamespace(repo=Path(tempfile.gettempdir()), policy=policy),
        ))

    def test_patch_mode_declares_the_coding_surface_and_the_change_scope(self) -> None:
        self._attach_writable_parent()

        outcome = self.delegation.run_delegation(
            turn_id=self.turn.turn_id, task="fix", mode="patch", paths=["src/"],
        )
        child = self._child(outcome)

        self.assertEqual(tuple(sorted(CODING_TOOLS)), child.tool_scope)
        self.assertEqual(("src/",), child.change_scope)
        self.assertEqual("stub-done", outcome["result"])
        self.assertIsNone(outcome["patch"])

    def test_patch_mode_refuses_tools_outside_both_surfaces(self) -> None:
        self._attach_writable_parent()
        before = self._events()

        for tools in (["mcp:whatever"], ["dispatch_child_task"]):
            with self.subTest(tools=tools):
                with self.assertRaises(AgentError) as failure:
                    self.delegation.run_delegation(
                        turn_id=self.turn.turn_id, task="fix",
                        mode="patch", tools=tools,
                    )
                self.assertEqual("delegation_tool_not_delegable", failure.exception.code)

        self.assertEqual(before, self._events())
        # run_test_profile 在编码面里:编码子回合在自己的副本上跑测试。
        self._attach_writable_parent()
        outcome = self.delegation.run_delegation(
            turn_id=self.turn.turn_id, task="fix", mode="patch", tools=["run_test_profile"],
        )
        self.assertEqual(("run_test_profile",), self._child(outcome).tool_scope)

    def test_an_unknown_mode_is_refused_without_writes(self) -> None:
        self._attach_writable_parent()
        before = self._events()

        with self.assertRaises(AgentError) as failure:
            self.delegation.run_delegation(
                turn_id=self.turn.turn_id, task="fix", mode="review",
            )

        self.assertEqual("delegation_mode_invalid", failure.exception.code)
        self.assertEqual(before, self._events())

    def test_patch_mode_needs_an_assembled_parent(self) -> None:
        before = self._events()

        with self.assertRaises(AgentError) as failure:
            self.delegation.run_delegation(
                turn_id=self.turn.turn_id, task="fix", mode="patch",
            )

        self.assertEqual("delegation_coding_unavailable", failure.exception.code)
        self.assertEqual(before, self._events())

    def test_patch_mode_is_unavailable_when_the_parent_cannot_write(self) -> None:
        # 父级自己落不了盘时,编码子回合的补丁没有去处:策略拒绝补丁,或者
        # 主体根本没有写权限。
        denied = replace(PolicyConfig(), patch_decision=Decision.DENY)
        no_write_scope = replace(
            PolicyConfig(), principal_scopes=("workspace.read", "sandbox.test"),
        )
        for policy in (denied, no_write_scope):
            with self.subTest(policy=policy):
                self._attach_writable_parent(policy)
                before = self._events()
                with self.assertRaises(AgentError) as failure:
                    self.delegation.run_delegation(
                        turn_id=self.turn.turn_id, task="fix", mode="patch",
                    )
                self.assertEqual("delegation_coding_unavailable", failure.exception.code)
                self.assertEqual(before, self._events())

    def test_anything_outside_the_read_only_surface_is_refused_without_writes(self) -> None:
        before = self._events()
        for tools in (
            ["apply_patch"], ["read_file", "run_test_profile"],
            ["dispatch_child_task"], ["mcp:whatever"],
        ):
            with self.subTest(tools=tools):
                with self.assertRaises(AgentError) as failure:
                    self.delegation.run_delegation(
                        turn_id=self.turn.turn_id, task="inspect", tools=tools,
                    )
                self.assertEqual("delegation_tool_not_delegable", failure.exception.code)
        self.assertEqual(before, self._events())
        self.assertIsNone(self.control.find_spawned(
            parent_agent_id=None,
            semantic_idempotency_key=f"session-root:{self.turn.thread_id}",
        ))

    def test_an_oversized_task_is_refused_instead_of_truncated(self) -> None:
        before = self._events()

        with self.assertRaises(AgentError) as failure:
            self.delegation.run_delegation(
                turn_id=self.turn.turn_id, task="长" * (MAX_TASK_CHARS + 1),
            )

        self.assertEqual("delegation_task_too_long", failure.exception.code)
        self.assertEqual(before, self._events())

    def test_the_task_reaches_the_child_intact(self) -> None:
        # 超过旧的 512 字符截断线,仍在上限之内。
        task = "调研 " + "细节;" * 300
        self.assertGreater(len(task), 512)

        outcome = self.delegation.run_delegation(turn_id=self.turn.turn_id, task=task)

        child_id = UUID(outcome["child_agent_id"])
        self.assertEqual(task, self.control.mailbox.load(child_id)[0].body_ref)
        turn = self.runtime.get_turn(child_turn_id(UUID(outcome["message_id"])))
        self.assertEqual(task, turn.user_input)


class _TurnRuntimeStub:
    def __init__(self, status: TurnStatus = TurnStatus.QUEUED) -> None:
        self._status = status

    def get_turn(self, turn_id):
        return SimpleNamespace(
            version=3, current_run_id=uuid4(), status=self._status,
        )


def _child_request():
    return SimpleNamespace(
        turn_id=uuid4(), parent_agent_id=uuid4(), child_agent_id=uuid4(),
        task_ref="inspect src.py",
    )


if __name__ == "__main__":
    unittest.main()
