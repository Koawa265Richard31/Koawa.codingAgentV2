"""runtime.modes 门面结果码的定向测试：每个稳定结果码的 ok / code 精确断言。

审批收口到门面之后（R2），这些结果码只有生产路径、没有测试断言。这里分三层
钉住：纯状态映射 → ``resolve_subject_outcome`` 的落定规则 → 经
``ModeRuntimeFacade`` 的交付与读取扩围全程。夹具只用临时 SQLite 审批流和
假档位对象，不建仓库。
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

from koawa_agent_v2.approval_decision import ApprovalSubjectKind
from koawa_agent_v2.authorization.approval_service import (
    ApprovalService,
    SubjectApprovalRecord,
)
from koawa_agent_v2.control.sqlite_store import SqliteEventStore
from koawa_agent_v2.errors import AgentError
from koawa_agent_v2.ledger.store import ToolLedgerStore
from koawa_agent_v2.runtime.modes.facade import ModeRuntimeFacade
from koawa_agent_v2.runtime.modes.facade_documents import (
    KIND_DELIVERY,
    KIND_READ,
    delivery_request_outcome,
    mcp_status_outcome,
    read_request_outcome,
    read_status_outcome,
    resolve_subject_outcome,
)
from koawa_agent_v2.runtime.modes.read_only import ReadOnlyMode
from koawa_agent_v2.workspace.delivery_journal import DeliveryJournal


def _code(outcome) -> tuple[bool, str]:
    return outcome.ok, outcome.code


def _boom(settled):
    raise AssertionError("a refused resolution must not reach apply")


class StatusMappingTest(unittest.TestCase):
    """纯映射：文档状态 → 结果码，不含任何审批或档位对象。"""

    def test_request_status_has_three_codes(self) -> None:
        for status, code in (
            ("approved", "expansion_approved"),
            ("denied", "expansion_denied"),
            ("pending", "expansion_pending"),
        ):
            with self.subTest(status=status):
                outcome = read_request_outcome({"status": status})
                self.assertEqual((True, code), _code(outcome))
                self.assertEqual({"status": status}, outcome.document)

    def test_resolved_status_never_reads_an_unresolved_state_as_denied(
        self,
    ) -> None:
        # 生产调用点只在 approved/denied 时走这里；映射表本身仍不得把
        # 其它状态读成「已拒绝」。
        for status, code in (
            ("approved", "expansion_approved"),
            ("denied", "expansion_denied"),
            ("pending", "expansion_pending"),
        ):
            with self.subTest(status=status):
                self.assertEqual((True, code), _code(read_status_outcome({"status": status})))

    def test_mcp_status_has_three_codes(self) -> None:
        for status, code in (
            ("approved", "mcp_expansion_approved"),
            ("denied", "mcp_expansion_denied"),
            ("pending", "mcp_expansion_pending"),
        ):
            with self.subTest(status=status):
                self.assertEqual((True, code), _code(mcp_status_outcome({"status": status})))

    def test_delivery_document_status_codes(self) -> None:
        for status, expected in (
            ("pending", (True, "delivery_requested")),
            ("applied", (True, "delivery_applied")),
            ("denied", (True, "delivery_denied")),
            ("outcome_unknown", (False, "workspace_delivery_outcome_unknown")),
            ("stale", (False, "workspace_delivery_stale")),
            ("failed", (False, "workspace_delivery_stale")),
        ):
            with self.subTest(status=status):
                self.assertEqual(
                    expected, _code(delivery_request_outcome({"status": status}))
                )


class _ApprovalsCase(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory(prefix="koawa-facade-docs-")
        self.addCleanup(self._temporary.cleanup)
        store = SqliteEventStore(Path(self._temporary.name, "events.sqlite3"))
        self.approvals = ApprovalService(
            store, ToolLedgerStore(store), budget_action_limits={"root": 5},
        )

    def subject(
        self, kind: ApprovalSubjectKind, request: dict | None = None,
    ) -> SubjectApprovalRecord:
        request_id = uuid4()
        return self.approvals.request_subject(
            kind=kind,
            subject_id=request_id,
            request_id=request_id,
            request={"version": 1, **(request or {})},
        )


class ResolveSubjectOutcomeTest(_ApprovalsCase):
    """落定规则：版本核对、状态迁移与结果码选择都在 resolve_subject_outcome。"""

    def test_delivery_resolution_requires_an_explicit_version(self) -> None:
        record = self.subject(KIND_DELIVERY)
        outcome = resolve_subject_outcome(
            self.approvals, record, approved=True, expected_version=None, apply=_boom,
        )
        self.assertEqual((False, "delivery_expected_version_required"), _code(outcome))
        self.assertEqual("pending", outcome.document["status"])

    def test_read_expansion_resolution_codes(self) -> None:
        for approved, status, code in (
            (True, "approved", "expansion_approved"),
            (False, "denied", "expansion_denied"),
        ):
            with self.subTest(approved=approved):
                record = self.subject(KIND_READ)
                outcome = resolve_subject_outcome(
                    self.approvals, record, approved=approved,
                    expected_version=record.version,
                    apply=lambda settled: {"status": status},
                )
                self.assertEqual((True, code), _code(outcome))

    def test_resolving_against_a_settled_decision_is_already_resolved(self) -> None:
        for kind in (KIND_READ, KIND_DELIVERY):
            with self.subTest(kind=kind.value):
                record = self.subject(kind)
                resolve_subject_outcome(
                    self.approvals, record, approved=True,
                    expected_version=record.version, apply=lambda settled: {},
                )
                settled = self.approvals.load_subject(record.request_id)
                outcome = resolve_subject_outcome(
                    self.approvals, settled, approved=False,
                    expected_version=settled.version, apply=_boom,
                )
                self.assertEqual((False, "approval_already_resolved"), _code(outcome))

    def test_delivery_version_drift_is_workspace_delivery_stale(self) -> None:
        record = self.subject(KIND_DELIVERY)
        resolve_subject_outcome(
            self.approvals, record, approved=False,
            expected_version=record.version, apply=lambda settled: {},
        )
        settled = self.approvals.load_subject(record.request_id)
        outcome = resolve_subject_outcome(
            self.approvals, settled, approved=False,
            expected_version=settled.version + 1, apply=_boom,
        )
        self.assertEqual((False, "workspace_delivery_stale"), _code(outcome))

    def test_delivery_document_version_selects_the_same_record(self) -> None:
        # 交付文档版本与审批流版本是两个计数器；操作者报的是文档版本 5。
        record = self.subject(KIND_DELIVERY, {"version": 5})
        resolve_subject_outcome(
            self.approvals, record, approved=True,
            expected_version=record.version, apply=lambda settled: {},
        )
        granted = self.approvals.load_subject(record.request_id)
        outcome = resolve_subject_outcome(
            self.approvals, granted, approved=False, expected_version=5, apply=_boom,
        )
        self.assertEqual((False, "approval_already_resolved"), _code(outcome))

    def test_delivery_that_lost_a_resolution_race_is_stale(self) -> None:
        snapshot = self.subject(KIND_DELIVERY)
        self.approvals.resolve_subject(
            snapshot.request_id, True,
            expected_version=snapshot.version, approver_principal_id="operator-b",
        )
        outcome = resolve_subject_outcome(
            self.approvals, snapshot, approved=False,
            expected_version=snapshot.version, apply=_boom,
        )
        self.assertEqual((False, "workspace_delivery_stale"), _code(outcome))
        self.assertEqual("stale", outcome.document["status"])
        self.assertEqual(snapshot.version, outcome.document["approval_version"])

    def test_apply_failure_of_a_stale_kind_is_workspace_delivery_stale(self) -> None:
        record = self.subject(KIND_DELIVERY)

        def failing(settled):
            raise AgentError("workspace_delivery_snapshot_changed")

        outcome = resolve_subject_outcome(
            self.approvals, record, approved=True,
            expected_version=record.version, apply=failing,
        )
        self.assertEqual((False, "workspace_delivery_stale"), _code(outcome))
        self.assertEqual("stale", outcome.document["status"])

    def test_apply_failure_outside_the_stale_set_is_raised(self) -> None:
        record = self.subject(KIND_DELIVERY)

        def failing(settled):
            raise AgentError("workspace_delivery_journal_failed")

        with self.assertRaises(AgentError) as raised:
            resolve_subject_outcome(
                self.approvals, record, approved=True,
                expected_version=record.version, apply=failing,
            )
        self.assertEqual("workspace_delivery_journal_failed", raised.exception.code)

    def test_read_apply_failure_is_never_relabelled_as_delivery_stale(self) -> None:
        record = self.subject(KIND_READ)

        def failing(settled):
            raise AgentError("workspace_delivery_snapshot_changed")

        with self.assertRaises(AgentError) as raised:
            resolve_subject_outcome(
                self.approvals, record, approved=True,
                expected_version=record.version, apply=failing,
            )
        self.assertEqual("workspace_delivery_snapshot_changed", raised.exception.code)


class _SandboxMode:
    """门面交付路径只调用这两个钩子；写回结果由测试给定。

    与真实档位一致：返回文档的 ``status`` 是本次操作的交付结果，拒绝返回
    ``denied``、宿主不写。
    """

    def __init__(self) -> None:
        self.decisions: list[object] = []

    def prepare_delivery(self, *, integration_receipt_ref, test_passed) -> dict:
        return {
            "request_id": str(uuid4()),
            "version": 1,
            "patch_digest": "0" * 64,
            "test_passed": test_passed,
        }

    def resolve_delivery(self, *, decision) -> dict:
        self.decisions.append(decision)
        if not decision.granted:
            return {"status": "denied"}
        return {"status": "applied", "applied_paths": ["src/app.py"]}


class FacadeDeliveryFlowTest(_ApprovalsCase):
    """经门面的交付全程：准备 → 落定 → 重放。"""

    def setUp(self) -> None:
        super().setUp()
        self.mode = _SandboxMode()
        self.facade = ModeRuntimeFacade(
            approvals=self.approvals, sandbox_write_mode=self.mode,
        )

    def _prepare(self) -> SubjectApprovalRecord:
        prepared = self.facade.prepare_delivery(
            integration_receipt_ref=object(), test_passed=True,
        )
        self.assertEqual((True, "delivery_requested"), _code(prepared))
        self.assertEqual("pending", prepared.document["status"])
        record = DeliveryJournal(self.approvals).record(prepared.document["request_id"])
        self.assertIsNotNone(record)
        return record

    def test_approve_applies_the_candidate_once(self) -> None:
        record = self._prepare()

        resolved = self.facade.resolve_delivery(
            record, approved=True, expected_version=record.version,
        )

        self.assertEqual((True, "delivery_applied"), _code(resolved))
        self.assertEqual("applied", resolved.document["status"])
        self.assertEqual(["src/app.py"], resolved.document["applied_paths"])
        self.assertEqual(1, len(self.mode.decisions))
        self.assertTrue(self.mode.decisions[0].granted)

    def test_replaying_the_old_snapshot_or_the_settled_record_is_stale(self) -> None:
        record = self._prepare()
        self.facade.resolve_delivery(
            record, approved=True, expected_version=record.version,
        )

        stale_snapshot = self.facade.resolve_delivery(
            record, approved=True, expected_version=record.version,
        )
        self.assertEqual((False, "workspace_delivery_stale"), _code(stale_snapshot))
        self.assertEqual("stale", stale_snapshot.document["status"])

        settled = DeliveryJournal(self.approvals).record(record.request_id)
        replay = self.facade.resolve_delivery(
            settled, approved=True, expected_version=settled.version,
        )
        self.assertEqual((False, "workspace_delivery_stale"), _code(replay))
        # 两次重放都没有再触发写回。
        self.assertEqual(1, len(self.mode.decisions))

    def test_resolution_without_a_version_touches_nothing(self) -> None:
        record = self._prepare()

        outcome = self.facade.resolve_delivery(record, approved=True)

        self.assertEqual(
            (False, "delivery_expected_version_required"), _code(outcome)
        )
        self.assertEqual([], self.mode.decisions)

    def test_denied_delivery_reports_denied(self) -> None:
        record = self._prepare()

        outcome = self.facade.resolve_delivery(
            record, approved=False, expected_version=record.version,
        )

        self.assertEqual((True, "delivery_denied"), _code(outcome))
        self.assertEqual("denied", outcome.document["status"])
        self.assertFalse(self.mode.decisions[0].granted)


class FacadeReadExpansionFlowTest(_ApprovalsCase):
    """经门面的读取扩围全程：覆盖 → 待审批 → 批准 → 不可翻转。"""

    def setUp(self) -> None:
        super().setUp()
        root = Path(self._temporary.name, "repo")
        for relative in ("app.py", "tests/test_app.py", "docs/secret.md", "docs/private.md"):
            path = root.joinpath(*relative.split("/"))
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("x", encoding="utf-8")
        self.root = root
        self.refreshed: list[object] = []
        self.facade = ModeRuntimeFacade(
            approvals=self.approvals,
            read_only_mode=ReadOnlyMode.open(root),
            refresh_read_only=self.refreshed.append,
        )

    def test_readable_path_needs_no_expansion(self) -> None:
        outcome = self.facade.request_expansion("app.py", "file", "already readable")

        self.assertEqual((True, "expansion_not_required"), _code(outcome))
        self.assertEqual((), self.approvals.pending_subjects())

    def test_request_is_pending_until_resolved(self) -> None:
        request = ("docs/secret.md", "file", "need the design note")

        first = self.facade.request_expansion(*request)
        second = self.facade.request_expansion(*request)

        self.assertEqual((True, "expansion_pending"), _code(first))
        self.assertEqual((True, "expansion_pending"), _code(second))
        # 同一请求幂等：复用同一条待审批记录。
        self.assertEqual(first.document["request_id"], second.document["request_id"])
        self.assertEqual(1, len(self.approvals.pending_subjects()))

        resolved = self.facade.resolve_expansion(*request, granted=True)

        self.assertEqual((True, "expansion_approved"), _code(resolved))
        self.assertEqual((), self.approvals.pending_subjects())
        # 批准真的生效：门面持有的档位对象已换成带新范围的那个。
        self.facade._expansion.read_only.check_read("docs/secret.md")
        self.assertEqual(1, len(self.refreshed))

    def test_an_approved_path_is_covered_so_the_request_cannot_be_flipped(
        self,
    ) -> None:
        request = ("docs/secret.md", "file", "need the design note")
        self.facade.resolve_expansion(*request, granted=True)

        flipped = self.facade.resolve_expansion(*request, granted=False)

        # 批准已生效：同一路径不再是扩围请求，谈不上“改成拒绝”。
        self.assertEqual((True, "expansion_not_required"), _code(flipped))
        self.facade._expansion.read_only.check_read("docs/secret.md")

    def test_a_denied_read_expansion_grants_nothing_and_cannot_be_approved_later(
        self,
    ) -> None:
        request = ("docs/private.md", "file", "need the private note")

        denied = self.facade.resolve_expansion(*request, granted=False)

        self.assertEqual((True, "expansion_denied"), _code(denied))
        self.assertEqual((), self.approvals.pending_subjects())
        with self.assertRaises(Exception) as raised:
            self.facade._expansion.read_only.check_read("docs/private.md")
        self.assertEqual("scope_path_not_readable", getattr(raised.exception, "code", None))

        later = self.facade.resolve_expansion(*request, granted=True)

        self.assertEqual((False, "approval_already_resolved"), _code(later))
        with self.assertRaises(Exception) as raised:
            self.facade._expansion.read_only.check_read("docs/private.md")
        self.assertEqual("scope_path_not_readable", getattr(raised.exception, "code", None))


if __name__ == "__main__":
    unittest.main()
