"""Lane F 接线守卫：调度机制必须有生产调用点，而不是只活在测试里。

覆盖：
- ``build_worker`` 每 Turn 独立 ``AgentLoop``，claim / completion gate 不变。
- 生产 registry 注册 ``dispatch_child_task``，调用到达 ``TaskDispatcher.dispatch``。
- ``max_in_flight_turns`` 被真实消费：名额不足时子 Turn 保持 QUEUED 且零副作用。
- ``app.resume`` 在续跑前触发 ``ChildTurnRecovery.recover``。
- 源码守卫：装配层引用 ``build_delegation``，应用层引用 ``recover_child_turns``。
"""

from __future__ import annotations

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

from koawa_agent_v2.agents.graph import AgentError, AgentState
from koawa_agent_v2.agents.messages import MessageKind, MessageStatus
from koawa_agent_v2.agents.scheduler import ChildTurnOutcome, child_turn_id
from koawa_agent_v2.agents.turn_recovery import ChildTurnRecovery
from koawa_agent_v2.control.models import TurnStatus
from koawa_agent_v2.execution.loop import ToolExecutionContext
from koawa_agent_v2.model.protocol import (
    AssistantTextItem,
    FinishReason,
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
from koawa_agent_v2.runtime.delegation import (
    DelegationArguments,
    DelegationTool,
    ThreadDelegationRuntime,
    TurnWorkerChildExecutor,
)
from koawa_agent_v2.runtime.delegation_wiring import (
    DelegationHolder,
    delegation_registrar,
)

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


def _init_repo(root: Path) -> None:
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "lane-f@example.invalid")
    _git(root, "config", "user.name", "Lane F")
    (root / "src.py").write_text("VALUE = 1\n", encoding="utf-8")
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


class _DelegatingModel:
    """父回合先派单、拿到结果后收尾；子回合（种子以 delegate-task: 开头）可再派
    一次单，然后只回一段文字。"""

    def __init__(self, *, child_dispatches: bool = False) -> None:
        self.requests: list[tuple[str, ModelRequest]] = []
        self.labels: list[str] = []
        self.child_dispatches = child_dispatches

    def stream(self, request: ModelRequest):
        child = any(
            isinstance(item, UserMessage)
            and item.input_id.startswith("delegate-task:")
            for item in request.input_items
        )
        label = "child" if child else "parent"
        number = 1 + sum(item.startswith(label) for item in self.labels)
        self.labels.append(f"{label}#{number}")
        self.requests.append((label, request))
        if child:
            if self.child_dispatches and number == 1:
                return _tool_call_stream(
                    request, "dispatch_child_task",
                    json.dumps({"task": "nested research"}),
                )
            return _text_stream(request, "VALUE is defined in src.py")
        if number == 1:
            return _tool_call_stream(
                request, "dispatch_child_task",
                json.dumps({"task": "inspect src.py", "paths": ["src.py"]}),
            )
        return _text_stream(request, "done")


class RealDelegationPathTest(_AssembledFixture):
    """真实路径：模型的工具调用经生产 Loop 与账本到达 dispatch_child_task，
    子回合由真实 TurnWorker 执行，结果回到父回合的下一轮。"""

    def test_dispatch_tool_executes_a_real_child_turn(self) -> None:
        model = _DelegatingModel()
        app = AppRuntime(self.config, model_client=model)
        self.addCleanup(app.close)

        outcome = app.run("find where VALUE is defined; delegate the reading")

        # 父回合没有被委派打断：模型被问到第二轮，第二轮带着工具结果。
        self.assertEqual(
            ["parent", "child", "parent"], [label for label, _ in model.requests]
        )
        results = [
            item for item in model.requests[2][1].input_items
            if isinstance(item, ToolResultMessage)
        ]
        self.assertEqual(1, len(results))
        self.assertFalse(results[0].is_error)
        payload = json.loads(results[0].content)
        child_id = UUID(payload["child_agent_id"])

        # 子回合确实由真实 TurnWorker 跑过：独立线程与回合，作用域收窄到 src.py。
        # 只回一段文字的子回合拿不出验证证据，按任务回合的完成门失败收口。
        control = app.assembled.agent_control
        child = control.graph.load(child_id)
        self.assertEqual(AgentState.FAILED, child.state)
        self.assertEqual("delegate-1", child.principal_id)
        self.assertEqual(("src.py",), child.change_scope)
        message = control.mailbox.load(child_id)[0]
        self.assertEqual(
            (MessageStatus.ACKED, "d2_verification_required"),
            (message.status, message.result_error_code),
        )
        turn = app.assembled.runtime.get_turn(child_turn_id(message.message_id))
        self.assertEqual(
            (TurnStatus.FAILED, "d2:verification_required"),
            (turn.status, turn.error),
        )
        # 父级拿到的是如实结果：状态、原因，以及一句不再声称"已完成"的说明。
        self.assertEqual("failed", payload["child_state"])
        self.assertEqual("d2_verification_required", payload["error_code"])
        self.assertEqual("", payload["result"])
        self.assertIn("子回合失败", payload["note"])
        self.assertNotIn("已完成", payload["note"])
        # 父级邮箱收到子级结果。
        parent_results = control.mailbox.load(child.parent_agent_id)
        self.assertEqual([MessageKind.RESULT], [item.kind for item in parent_results])
        self.assertEqual(child.result_ref, parent_results[0].body_ref)

        # 父回合按任务回合的规则收场（脚本模型同样只回文字），不是异常冲出。
        self.assertEqual((False, "turn_failed"), (outcome.ok, outcome.code))
        self.assertEqual("d2:verification_required", outcome.payload["error"])

    def _agent_records(self, app: AppRuntime) -> list:
        control = app.assembled.agent_control
        ids = {
            event.stream_id.aggregate_id
            for event in app.assembled.store.read_all(after_position=0, limit=10_000)
            if event.stream_id.category == "agent"
        }
        return [record for record in map(control.graph.load, sorted(ids)) if record]

    def test_a_child_turn_cannot_dispatch_again(self) -> None:
        # 子回合有自己的线程。按线程签发会话根的话，子 Agent 再派单就等于给自己
        # 另发一棵根权限完整的新树，绕开父级权限子集、委派深度与按根记账的额度。
        model = _DelegatingModel(child_dispatches=True)
        app = AppRuntime(self.config, model_client=model)
        self.addCleanup(app.close)

        app.run("delegate outward")

        # 子回合试着派单被拒，没有生出下一层：模型只被问到 父→子→子→父 四次。
        self.assertEqual(
            ["parent#1", "child#1", "child#2", "parent#2"], model.labels
        )
        nested = [
            json.loads(item.content)
            for item in model.requests[2][1].input_items
            if isinstance(item, ToolResultMessage)
        ]
        self.assertEqual(
            [{"error": {"code": "delegation_nested_unsupported"}}], nested
        )
        records = self._agent_records(app)
        self.assertEqual(
            [("delegate-1", "root"), ("root", None)],
            sorted((r.principal_id, r.parent_agent_id and "root") for r in records),
        )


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


class DelegationOutcomeCodesTest(unittest.TestCase):
    """委派接线的两个稳定失败码：运行时尚未回填、子工作区准备失败。"""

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

    def test_failed_child_workspace_preparation_fails_the_child_turn(self) -> None:
        for label, child_workspace in (
            ("explicit False", lambda **kwargs: False),
            ("raised", _raise_prepare_failure),
        ):
            with self.subTest(preparation=label):
                built: list[object] = []
                executor = TurnWorkerChildExecutor(
                    built.append, _TurnRuntimeStub(), child_workspace=child_workspace,
                )

                outcome = executor.execute(_child_request())

                self.assertEqual(
                    ("failed", "workspace_write_child_prepare_failed"),
                    (outcome.status, outcome.error_code),
                )
                self.assertEqual([], built)

    def test_prepared_child_workspace_reaches_the_worker(self) -> None:
        built: list[object] = []
        worker = SimpleNamespace(
            execute=mock.Mock(
                return_value=SimpleNamespace(
                    loop_result=SimpleNamespace(final_text="  done  "),
                    turn=SimpleNamespace(
                        status=SimpleNamespace(value="completed"), outcome=None,
                    ),
                )
            )
        )
        executor = TurnWorkerChildExecutor(
            lambda **options: (built.append(options), worker)[1],
            _TurnRuntimeStub(),
            child_workspace=lambda **kwargs: None,
        )

        outcome = executor.execute(_child_request())

        self.assertEqual(("completed", "done"), (outcome.status, outcome.result))
        worker.execute.assert_called_once()
        self.assertEqual(1, len(built))

    def test_a_failed_child_turn_keeps_its_failure_reason(self) -> None:
        # 失败原因在 turn.error；turn.outcome 是成功摘要，失败时为空。
        worker = SimpleNamespace(
            execute=mock.Mock(
                return_value=SimpleNamespace(
                    loop_result=SimpleNamespace(final_text=None),
                    turn=SimpleNamespace(
                        status=SimpleNamespace(value="failed"),
                        outcome=None,
                        error="d2:verification_required",
                    ),
                )
            )
        )
        executor = TurnWorkerChildExecutor(
            lambda **options: worker, _TurnRuntimeStub(),
        )

        outcome = executor.execute(_child_request())

        self.assertEqual(("failed", "d2:verification_required"), (outcome.status, outcome.error_code))

    def test_a_turn_that_is_not_queued_is_not_executed_twice(self) -> None:
        # 真实 TurnWorker 只从 QUEUED 启动；已在运行的子回合不盲目再跑一次。
        built: list[object] = []
        executor = TurnWorkerChildExecutor(built.append, _TurnRuntimeStub(status="running"))

        outcome = executor.execute(_child_request())

        self.assertEqual(("outcome_unknown", "child_turn_state_invalid"), (outcome.status, outcome.error_code))
        self.assertEqual([], built)

    def test_a_child_turn_that_did_not_finish_is_reported_unknown(self) -> None:
        # 取消/等待等收场不是失败：报 outcome_unknown（合法状态），不是崩在非法的 "unknown"。
        worker = SimpleNamespace(
            execute=mock.Mock(
                return_value=SimpleNamespace(
                    loop_result=SimpleNamespace(final_text=None),
                    turn=SimpleNamespace(
                        status=SimpleNamespace(value="cancelled"), error=None,
                    ),
                )
            )
        )
        executor = TurnWorkerChildExecutor(lambda **options: worker, _TurnRuntimeStub())

        outcome = executor.execute(_child_request())

        self.assertEqual("outcome_unknown", outcome.status)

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
            ("completed", "子 Agent 已完成委派回合"),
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
                    # 没完成就不许说"已完成委派回合"。
                    self.assertNotIn("子 Agent 已完成委派回合", payload["note"])


def _raise_prepare_failure(**kwargs):
    raise RuntimeError("candidate workspace cannot be prepared")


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
