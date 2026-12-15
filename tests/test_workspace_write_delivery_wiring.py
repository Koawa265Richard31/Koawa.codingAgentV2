"""workspace_write 生产交付接线的定向测试（免审批整份写回）。

覆盖：真 repo 上的整份写回与账本重放、三条件门各自的失败路径与宿主零改动、
无测试回执的失败闭合、回执来源判定（只有策略标记/旧标记/账本读不出来都不采信，
以最后一条可信事实为准）、ApprovalService 全程无新记录，以及生产调用点存在性
（facade→finalize、app_turns→facade、assembly 注入 provider/policy_builder）。
"""

from __future__ import annotations

import ast
import inspect
import json
import subprocess
import tempfile
import unittest
from dataclasses import fields
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from uuid import uuid4

from koawa_agent_v2.authorization.approval_service import ApprovalService
from koawa_agent_v2.authorization.policy import PolicyEngine
from koawa_agent_v2.control.event_store import (
    EventMetadata,
    EventStoreError,
    NewEvent,
    StreamId,
    StreamWrite,
)
from koawa_agent_v2.control.models import TurnStatus
from koawa_agent_v2.control.runtime import ThreadRuntime
from koawa_agent_v2.control.sqlite_store import SqliteEventStore
from koawa_agent_v2.errors import AgentError
from koawa_agent_v2.ledger.protocol import (
    DurableToolResult,
    RecoveryMode,
    SideEffectClass,
    ToolRecoveryProfile,
)
from koawa_agent_v2.ledger.store import ToolLedgerStore
from koawa_agent_v2.model.protocol import ToolDefinition
from koawa_agent_v2.runtime import app_turns, assembly
from koawa_agent_v2.runtime.app_turns import TurnCommands
from koawa_agent_v2.runtime.config import PolicyConfig
from koawa_agent_v2.runtime.modes import workspace_write_delivery
from koawa_agent_v2.runtime.modes.facade import ModeRuntimeFacade
from koawa_agent_v2.runtime.modes.facade_documents import ModeOutcome
from koawa_agent_v2.runtime.modes.workspace_write import build_workspace_write_mode
from koawa_agent_v2.runtime.modes.workspace_write_spec import WorkspaceWriteSpec
from koawa_agent_v2.verification.output_policy import POLICY_VERSION
from koawa_agent_v2.workspace.write_back import WriteBackError

SOURCE_ROOT = Path(__file__).resolve().parents[1] / "src"
APP_TURNS = SOURCE_ROOT / "koawa_agent_v2" / "runtime" / "app_turns.py"
TEST_TOOL = "run_test_profile"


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
    (repo / "docs").mkdir()
    (repo / "docs" / "note.md").write_text("docs v1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")
    return repo


_TEST_PROFILE = ToolRecoveryProfile(SideEffectClass.IDEMPOTENT_WRITE, RecoveryMode.RETRY)


def _append_test_fact(
    store: SqliteEventStore,
    running,
    *,
    passed: bool = True,
    is_error: bool = False,
    policy: str = POLICY_VERSION,
    bound: bool = True,
) -> None:
    """往一个已启动回合的 run-execution 流写一条测试工具结果。

    ``bound`` 为真时补上同一次调用的账本执行记录。可信测试事实 = 结果自带当前
    策略标记 + 同一 (turn, 模型回合, 调用) 的账本记录；缺任何一样，交付门都
    不得采信。
    """
    content = "tool_error" if is_error else json.dumps(
        {"profile_id": "unit", "exit_code": 0 if passed else 1,
         "outcome": "passed" if passed else "failed",
         "test_output_policy": policy},
        sort_keys=True,
    )
    model_turn_id = uuid4()
    call_id = f"call-{uuid4().hex[:8]}"
    item = {
        "kind": "tool_result",
        "model_turn_id": str(model_turn_id),
        "call_id": call_id,
        "content": content,
        "is_error": is_error,
    }
    command = uuid4()
    event = NewEvent(
        uuid4(), "tool.result-recorded.v1", 1, datetime.now(timezone.utc),
        {"thread_id": str(uuid4()), "turn_id": str(running.turn_id),
         "run_id": str(running.current_run_id), "context_item": item,
         "tool_count": 1, "tool_name": TEST_TOOL},
        EventMetadata(command, running.turn_id),
    )
    head = store.read_stream(
        StreamId("run-execution", running.turn_id), after_version=-1, limit=500
    )
    store.append_batch(
        (StreamWrite(
            StreamId("run-execution", running.turn_id),
            head[-1].stream_version if head else -1,
            (event,),
        ),),
        idempotency_key=command,
    )
    if not bound:
        return
    ledger = ToolLedgerStore(store)
    record = ledger.prepare(
        turn_id=running.turn_id,
        turn_version=running.version,
        run_id=running.current_run_id,
        model_turn_id=model_turn_id,
        call_id=call_id,
        tool_name=TEST_TOOL,
        arguments_json='{"profile_id":"unit"}',
        profile=_TEST_PROFILE,
    )
    claimed = ledger.claim(
        record,
        turn_version=running.version,
        run_id=running.current_run_id,
    )
    ledger.commit_result(claimed, DurableToolResult(content, is_error=is_error))


class _Fixture:
    """临时宿主仓库 + 真实 workspace_write 会话 + 已准备的根候选。"""

    def __init__(self, root: Path) -> None:
        self.repo = _make_repo(root)
        managed = root / "managed"
        managed.mkdir()
        self.events = SqliteEventStore(root / "events.sqlite3")
        self.control: ThreadRuntime | None = None
        self.spec = WorkspaceWriteSpec(repo_root=self.repo, write_paths=("src",))
        self.session = build_workspace_write_mode(
            self.spec, event_store=self.events, managed_root=managed
        )
        self.agent_id, self.run_id = uuid4(), uuid4()
        self.candidate = self.session.prepare_root(
            agent_id=self.agent_id, run_id=self.run_id
        )

    def turn(self):
        """一个已启动的真实回合；账本的回合栅栏要求流上有 turn.started 事件。"""

        if self.control is None:
            self.control = ThreadRuntime(self.events)
        thread = self.control.create_thread("repo")
        queued = self.control.create_turn(
            thread.thread_id,
            "run tests",
            expected_thread_version=thread.version,
        )
        return self.control.start_turn(queued.turn_id, queued.version)

    def edit(self, text: str = "value = 2\n") -> None:
        (self.candidate / "src" / "app.py").write_text(text, encoding="utf-8")

    def finalize(self, turn_id):
        return workspace_write_delivery.finalize(
            self.session,
            turn_id=turn_id,
            agent_id=self.agent_id,
            run_id=self.run_id,
        )

    def host(self, relative: str = "src/app.py") -> str:
        return (self.repo / relative).read_text(encoding="utf-8")


class _RepoTest(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.root = Path(self._temporary.name)
        self.fixture = _Fixture(self.root)
        self.addCleanup(self.fixture.session.close)
        self.events = self.fixture.events

    def _approvals(self) -> ApprovalService:
        return ApprovalService(
            self.events,
            ToolLedgerStore(self.events),
            budget_action_limits={"root": 5},
        )


class DeliveryTest(_RepoTest):
    def test_finalize_applies_the_whole_candidate_patch(self) -> None:
        running = self.fixture.turn()
        self.fixture.edit()
        _append_test_fact(self.events, running)
        document = self.fixture.finalize(running.turn_id)
        self.assertTrue(document["applied"])
        self.assertFalse(document["replayed"])
        self.assertEqual("value = 2", self.fixture.host().strip())
        self.assertIn("src/app.py", document["applied_diff"])
        for key in ("patch_digest", "effect_id", "test_receipt_id"):
            self.assertIn(key, document)
        self.assertNotIn(str(self.fixture.repo), json.dumps(document))

        replayed = self.fixture.finalize(running.turn_id)
        self.assertTrue(replayed["replayed"])
        self.assertEqual(document["patch_digest"], replayed["patch_digest"])

    def test_out_of_scope_path_is_refused_without_touching_the_host(self) -> None:
        running = self.fixture.turn()
        (self.fixture.candidate / "docs" / "note.md").write_text(
            "docs changed\n", encoding="utf-8"
        )
        _append_test_fact(self.events, running)
        with self.assertRaises(WriteBackError) as raised:
            self.fixture.finalize(running.turn_id)
        self.assertEqual("write_back_scope_violation", raised.exception.code)
        self.assertEqual("docs v1", self.fixture.host("docs/note.md").strip())

    def test_baseline_drift_is_refused_without_touching_the_host(self) -> None:
        running = self.fixture.turn()
        self.fixture.edit()
        _append_test_fact(self.events, running)
        (self.fixture.repo / "src" / "app.py").write_text(
            "host drift\n", encoding="utf-8"
        )

        with self.assertRaises(WriteBackError) as raised:
            self.fixture.finalize(running.turn_id)

        self.assertEqual("write_back_baseline_mismatch", raised.exception.code)
        self.assertEqual("host drift", self.fixture.host().strip())

    def test_non_green_or_missing_receipt_refuses_to_write(self) -> None:
        running = self.fixture.turn()
        self.fixture.edit()
        _append_test_fact(self.events, running, passed=False)
        with self.assertRaises(WriteBackError) as raised:
            self.fixture.finalize(running.turn_id)
        self.assertEqual("write_back_tests_not_green", raised.exception.code)
        self.assertEqual("value = 1", self.fixture.host().strip())
        with self.assertRaises(AgentError) as raised:
            self.fixture.finalize(uuid4())
        self.assertEqual(
            "workspace_write_test_receipt_missing", raised.exception.code
        )
        self.assertEqual("value = 1", self.fixture.host().strip())

    def test_finalize_creates_no_approval_records(self) -> None:
        approvals = self._approvals()
        self.assertEqual((), approvals.pending_subjects())
        running = self.fixture.turn()
        self.fixture.edit()
        _append_test_fact(self.events, running)

        self.fixture.finalize(running.turn_id)

        self.assertEqual((), approvals.pending_subjects())
        approval_events = [
            event.event_type
            for event in self.events.read_all(after_position=0, limit=500)
            if "approval" in event.event_type
        ]
        self.assertEqual([], approval_events)


class ReceiptTrustTest(_RepoTest):
    """交付门的测试回执与结果发布走同一套来源判定：只有策略标记不够。"""

    def test_marked_result_without_ledger_record_is_refused_as_untrusted(self) -> None:
        running = self.fixture.turn()
        self.fixture.edit()
        _append_test_fact(self.events, running, bound=False)

        with self.assertRaises(AgentError) as raised:
            self.fixture.finalize(running.turn_id)

        self.assertEqual(
            "workspace_write_test_receipt_untrusted", raised.exception.code
        )
        self.assertEqual("value = 1", self.fixture.host().strip())

    def test_stale_marker_or_tool_error_is_not_a_receipt(self) -> None:
        self.fixture.edit()
        for options in ({"policy": "policy-3"}, {"is_error": True}):
            running = self.fixture.turn()
            _append_test_fact(self.events, running, **options)

            with self.assertRaises(AgentError) as raised:
                self.fixture.finalize(running.turn_id)

            self.assertEqual(
                "workspace_write_test_receipt_missing",
                raised.exception.code,
                options,
            )
        self.assertEqual("value = 1", self.fixture.host().strip())

    def test_ledger_read_failure_fails_closed_as_unverified(self) -> None:
        running = self.fixture.turn()
        self.fixture.edit()
        _append_test_fact(self.events, running)

        class _LedgerReadBrokenStore:
            """run-execution 照常读；账本流一读就失败（暂时性故障）。"""

            def __init__(self, inner) -> None:
                self._inner = inner

            def __getattr__(self, name):
                return getattr(self._inner, name)

            def read_stream(self, stream_id, **kwargs):
                if stream_id.category == "tool-execution":
                    raise EventStoreError("ledger read outage")
                return self._inner.read_stream(stream_id, **kwargs)

        with mock.patch.object(
            self.fixture.session.store,
            "event_store",
            _LedgerReadBrokenStore(self.events),
        ):
            with self.assertRaises(AgentError) as raised:
                self.fixture.finalize(running.turn_id)

        self.assertEqual(
            "workspace_write_test_receipt_unverified", raised.exception.code
        )
        self.assertEqual("value = 1", self.fixture.host().strip())

    def test_the_latest_trusted_fact_decides(self) -> None:
        first = self.fixture.turn()
        self.fixture.edit()
        _append_test_fact(self.events, first)
        _append_test_fact(self.events, first, passed=False)
        with self.assertRaises(WriteBackError) as raised:
            self.fixture.finalize(first.turn_id)
        self.assertEqual("write_back_tests_not_green", raised.exception.code)
        self.assertEqual("value = 1", self.fixture.host().strip())

        second = self.fixture.turn()
        _append_test_fact(self.events, second, passed=False)
        _append_test_fact(self.events, second)
        self.assertTrue(self.fixture.finalize(second.turn_id)["applied"])
        self.assertEqual("value = 2", self.fixture.host().strip())


class ProductionCallerTest(_RepoTest):
    def test_facade_finalizes_through_the_session_write_back(self) -> None:
        running = self.fixture.turn()
        self.fixture.edit()
        _append_test_fact(self.events, running)
        facade = ModeRuntimeFacade(
            approvals=self._approvals(),
            workspace_write=self.fixture.session,
        )

        with mock.patch.object(
            self.fixture.session,
            "write_back",
            wraps=self.fixture.session.write_back,
        ) as write_back:
            outcome = facade.finalize_workspace_write(turn_id=running.turn_id)

        write_back.assert_called_once()
        self.assertTrue(outcome.ok)
        self.assertEqual("workspace_write_applied", outcome.code)
        self.assertEqual("value = 2", self.fixture.host().strip())
        # 未选中该档的门面返回 not_applicable，且没有可写会话。
        idle = ModeRuntimeFacade(approvals=self._approvals())
        skipped = idle.finalize_workspace_write(turn_id=uuid4())
        self.assertTrue(skipped.ok)
        self.assertEqual("not_applicable", skipped.code)
        self.assertFalse(skipped.document["applied"])

    def test_child_provider_and_egress_policy_are_forwarded(self) -> None:
        session = self.fixture.session
        with mock.patch.object(
            session, "prepare_child", wraps=session.prepare_child
        ) as prepare_child:
            provider = workspace_write_delivery.child_workspace_provider(session)
            child = provider(self.fixture.agent_id, uuid4(), uuid4())

        prepare_child.assert_called_once()
        self.assertTrue(Path(child).is_dir())

        with mock.patch.object(
            session, "egress_policy", wraps=session.egress_policy
        ) as egress:
            policy = workspace_write_delivery.egress_policy(session, ())

        egress.assert_called_once()
        self.assertIsInstance(policy, PolicyEngine)

    def test_bind_ledger_policy_uses_the_injected_builder(self) -> None:
        calls = []

        def builder(rules):
            calls.append(tuple(rules))
            return workspace_write_delivery.egress_policy(
                self.fixture.session, rules
            )

        class _Registry:
            """Schema-gated prepared delegate surface required by the ledger."""

            def definitions(self):
                return (ToolDefinition("read_file", None, "{}"),)

            def execute(self, *_args, **_kwargs):
                raise AssertionError("not executed")

            prepare = invoke_prepared = execute
            discard_prepared = bind_policy_authority = lambda self, *_: None

        with mock.patch.object(
            self.fixture.session,
            "egress_policy",
            wraps=self.fixture.session.egress_policy,
        ) as egress:
            executor = assembly._bind_ledger_policy(
                SimpleNamespace(policy=PolicyConfig(), canary_key_env=None),
                _Registry(),
                ToolLedgerStore(self.events),
                self._approvals(),
                None,
                uuid4(),
                policy_builder=builder,
            )

        egress.assert_called_once()
        self.assertEqual(1, len(calls))
        # 读 / 补丁 / 测试 / 受限 shell(#8,默认 deny)四条内置规则。
        self.assertEqual(4, len(calls[0]))
        self.assertEqual(
            "workspace-write-egress-v1", executor._policy_engine.policy_version
        )

    def test_assembly_injects_the_delivery_wiring(self) -> None:
        source = inspect.getsource(assembly._assemble_workspace_write_plane)

        self.assertIn('"child_workspace_provider"', source)
        self.assertIn("workspace_write_delivery.child_workspace_provider", source)
        self.assertIn("policy_builder=", source)
        self.assertIn("workspace_write_delivery.egress_policy", source)
        names = {field.name for field in fields(assembly.AssembledRuntime)}
        self.assertIn("child_workspace_provider", names)

    def test_truth_outcome_finalizes_through_the_facade(self) -> None:
        turn = uuid4()

        class _Facade:
            def __init__(self) -> None:
                self.calls = []

            def finalize_workspace_write(self, **kwargs):
                self.calls.append(kwargs)
                return ModeOutcome(
                    True, "workspace_write_applied", {"applied": True}
                )

        facade = _Facade()
        commands = object.__new__(TurnCommands)
        commands.assembled = SimpleNamespace(runtime=object(), store=object())
        commands._execution_plane = SimpleNamespace(mode_facade=facade)
        commands._projection_publications = {}
        truth = SimpleNamespace(
            turn=SimpleNamespace(turn_id=turn, status=TurnStatus.COMPLETED),
            run=None,
            completion_evidence=None,
            ledger_uncertain=False,
            workspace_uncertain=False,
            outcome_code="turn_completed",
        )
        with mock.patch.object(
            app_turns, "RuntimeTruthVerifier"
        ) as verifier, mock.patch.object(
            app_turns, "_turn_document_from_state", return_value={}
        ):
            verifier.return_value.read.return_value = truth
            outcome = commands._truth_outcome(
                SimpleNamespace(turn=SimpleNamespace(turn_id=turn))
            )

        self.assertTrue(outcome.ok)
        self.assertEqual([{"turn_id": turn}], facade.calls)
        self.assertTrue(outcome.payload["workspace_write"]["applied"])

    def test_app_turns_has_no_concrete_mode_import_or_mode_branch(self) -> None:
        source = APP_TURNS.read_text(encoding="utf-8")
        mode_modules = (
            "workspace_write", "sandbox_write", "read_only", "user_trust",
        )
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.ImportFrom):
                module = node.module or ""
                self.assertFalse(
                    any(name in module for name in mode_modules), module
                )
        for name in (
            "workspace_mode", "workspace_write_session",
            "workspace_write_agent_id", "workspace_write_run_id",
            "sandbox_write_mode", "read_only_mode", "user_trust_mode",
        ):
            self.assertNotIn(name, source)
