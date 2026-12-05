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

from koawa_agent_v2.agents.messages import MessageStatus
from koawa_agent_v2.agents.scheduler import ChildTurnOutcome
from koawa_agent_v2.agents.turn_recovery import ChildTurnRecovery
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
    TurnCompleted,
    TurnStarted,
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
        root = control.agent_control.spawn_agent(
            parent_agent_id=None,
            task_id="resume-root",
            principal_id="root",
            scopes=("workspace.read",),
            thread_id=thread.thread_id,
        )
        control.agent_control.spawn_agent(
            parent_agent_id=root.agent_id,
            task_id="resume-child",
            principal_id="worker",
            scopes=("workspace.read",),
        )
        execution.delegation._roots[str(thread.thread_id)] = (
            control.agent_control.graph.load(root.agent_id)
        )

        with mock.patch.object(
            ChildTurnRecovery, "recover", return_value=SimpleNamespace(),
        ) as recover:
            outcome = app.resume(turn.turn_id)

        self.assertEqual(1, recover.call_count)
        self.assertIsInstance(outcome.ok, bool)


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


def _raise_prepare_failure(**kwargs):
    raise RuntimeError("candidate workspace cannot be prepared")


class _TurnRuntimeStub:
    def get_turn(self, turn_id):
        return SimpleNamespace(version=3, current_run_id=uuid4())


def _child_request():
    return SimpleNamespace(
        turn_id=uuid4(), parent_agent_id=uuid4(), child_agent_id=uuid4(),
        task_ref="inspect src.py",
    )


if __name__ == "__main__":
    unittest.main()
