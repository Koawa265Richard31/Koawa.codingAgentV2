"""sandbox_write 交付契约与模式集成验收。

覆盖工作单要求的 8 组契约：payload 形状、待审批/拒绝不写宿主、批准只写变更
文件、A 版批准不适用于 B 版、宿主被改动后的基线复核对齐、交付锁、准备前置
条件，以及工具/测试绑定、禁 MCP 与派单描述符。全部使用 unittest + tempfile，
不联网、不起 Docker、不触碰本仓库的 ``.git``。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from uuid import UUID, uuid4

from koawa_agent_v2.approval_decision import (
    ApprovalDecision,
    ApprovalSubjectKind,
)

try:  # 跨 lane 集成守卫：交付门落地前，本组契约无法执行。
    from koawa_agent_v2.runtime.modes import sandbox_write as sandbox_write_module
    from koawa_agent_v2.runtime.modes.sandbox_write import (
        SandboxWriteMode,
        SandboxWriteModeError,
        WorkspaceBinding,
    )
    from koawa_agent_v2.workspace import sandbox_delivery as sandbox_delivery_module
    from koawa_agent_v2.workspace.scope import ReadScope

    _INTEGRATED = True
except ModuleNotFoundError as error:  # pragma: no cover - 仅在兄弟 lane 未合并时触发
    if error.name != "koawa_agent_v2.workspace.sandbox_delivery":
        raise
    _INTEGRATED = False


PAYLOAD_KEYS = {
    "kind",
    "request_id",
    "version",
    "status",
    "workspace_ref",
    "base_snapshot_ref",
    "diff",
    "patch_digest",
    "integration_receipt_ref",
}
HEX64 = re.compile(r"\A[0-9a-f]{64}\Z")


def _decision(
    payload: dict,
    *,
    granted: bool = True,
    request_id: object | None = None,
) -> ApprovalDecision:
    """Typed decision bound to one delivery payload (production: D9 record)."""

    return ApprovalDecision(
        ApprovalSubjectKind.WORKSPACE_DELIVERY,
        UUID(str(payload["request_id"])),
        UUID(str(request_id or payload["request_id"])),
        1,
        granted,
        payload,
    )
GIT_ENV = {
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_CONFIG_NOSYSTEM": "1",
}


def _git(root: Path, *arguments: str) -> None:
    executable = shutil.which("git")
    if executable is None:
        raise unittest.SkipTest("git is not installed")
    environment = dict(os.environ)
    environment.update(GIT_ENV)
    subprocess.run(
        (executable, "-C", str(root), *arguments),
        check=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        shell=False,
        env=environment,
    )


def _occupy(path: Path):
    """按交付门同一原语占用交付锁：文件锁，不是简单的 ``O_EXCL``。"""

    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path, "a+b")
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"\0")
                handle.flush()
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        raise
    return handle


@unittest.skipUnless(
    _INTEGRATED, "workspace/sandbox_delivery.py（交付门 lane）尚未合并"
)
class SandboxCase(unittest.TestCase):
    """宿主文件夹 + 私有根的公共夹具；``GIT_HOST`` 决定宿主是否已有仓库。"""

    GIT_HOST = False
    INITIAL = {
        "docs/readme.txt": "original\n",
        "src/main.py": "VALUE = 1\n",
    }

    def setUp(self) -> None:
        if shutil.which("git") is None:
            self.skipTest("git is not installed")
        self._temp = tempfile.TemporaryDirectory()
        base = Path(self._temp.name)
        self.host = base / "host"
        self.private = base / "private"
        self.host.mkdir()
        for relative, data in self.INITIAL.items():
            self.write(self.host, relative, data)
        if self.GIT_HOST:
            self._init_host_repository()
        self.scope = ReadScope(self.host, ["docs", "src"])
        self.mode = SandboxWriteMode.activate(
            host_root=self.host,
            private_root=self.private,
            read_scope=self.scope,
        )

    def tearDown(self) -> None:
        mode = getattr(self, "mode", None)
        if mode is not None:
            try:
                mode.discard()
            except Exception:
                pass
        self._temp.cleanup()

    # ------------------------------------------------------------ 夹具工具

    def _init_host_repository(self) -> None:
        _git(self.host, "init", "--quiet")
        _git(self.host, "add", "--all")
        _git(
            self.host,
            "-c", "user.name=acceptance",
            "-c", "user.email=acceptance@example.invalid",
            "commit", "--quiet", "-m", "host baseline",
        )

    def write(self, root: Path, relative: str, data: str) -> Path:
        path = root.joinpath(*relative.split("/"))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(data, encoding="utf-8")
        return path

    def candidate(self, relative: str) -> Path:
        return Path(self.mode.candidate_root).joinpath(*relative.split("/"))

    def edit_candidate(self, relative: str, data: str) -> Path:
        path = self.candidate(relative)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(data, encoding="utf-8")
        return path

    def host_read(self, relative: str) -> str:
        return self.host.joinpath(*relative.split("/")).read_text(encoding="utf-8")

    def host_state(self) -> dict[str, tuple[bytes, int]]:
        """宿主全部文件（不含 ``.git``）的字节与 mtime。"""

        state: dict[str, tuple[bytes, int]] = {}
        for path in sorted(self.host.rglob("*")):
            if not path.is_file():
                continue
            relative = path.relative_to(self.host)
            if ".git" in relative.parts:
                continue
            state[relative.as_posix()] = (
                path.read_bytes(),
                path.stat().st_mtime_ns,
            )
        return state

    def git_digest(self) -> str | None:
        """宿主 ``.git`` 的语义摘要；``index`` 与锁文件只是 Git 的缓存。"""

        git_dir = self.host / ".git"
        if not git_dir.is_dir():
            return None
        digest = hashlib.sha256()
        for path in sorted(git_dir.rglob("*")):
            if not path.is_file():
                continue
            relative = path.relative_to(git_dir).as_posix()
            if relative == "index" or relative.endswith(".lock"):
                continue
            digest.update(relative.encode("utf-8"))
            digest.update(b"\0")
            digest.update(path.read_bytes())
            digest.update(b"\0")
        return digest.hexdigest()

    # ------------------------------------------------------- payload 断言

    def texts(self, value: object) -> tuple[str, ...]:
        if isinstance(value, str):
            return (value,)
        if isinstance(value, dict):
            return tuple(
                text for item in value.values() for text in self.texts(item)
            )
        if isinstance(value, (list, tuple)):
            return tuple(text for item in value for text in self.texts(item))
        return ()

    def assert_no_host_path(self, document: dict) -> None:
        needles = {str(self.host), self.host.as_posix()}
        for key, value in document.items():
            for text in self.texts(value):
                for needle in needles:
                    self.assertNotIn(needle, text, f"{key} 泄漏了宿主绝对路径")

    def prepare(self, receipt: object = "receipt-0001") -> dict:
        payload = self.mode.prepare_delivery(
            integration_receipt_ref=receipt, test_passed=True
        )
        self.assertEqual(PAYLOAD_KEYS, set(payload))
        json.dumps(payload)
        return payload

    def assert_code(self, code: str, action, *args, **kwargs):
        with self.assertRaises(SandboxWriteModeError) as caught:
            action(*args, **kwargs)
        self.assertEqual(code, caught.exception.code)
        return caught.exception


class PayloadContractTest(SandboxCase):
    """① 结构化待审批返回。"""

    def test_prepare_returns_the_documented_pending_payload(self) -> None:
        self.edit_candidate("docs/readme.txt", "approved change\n")
        payload = self.prepare()

        self.assertEqual("workspace_delivery", payload["kind"])
        self.assertEqual("pending", payload["status"])
        self.assertIs(type(payload["version"]), int)
        self.assertEqual(0, payload["version"])
        self.assertRegex(payload["patch_digest"], HEX64)
        for key in ("request_id", "workspace_ref", "base_snapshot_ref"):
            self.assertIsInstance(payload[key], str)
            self.assertTrue(payload[key])
        self.assertIn("approved change", payload["diff"])
        self.assertIn("a/docs/readme.txt", payload["diff"])
        self.assert_no_host_path(payload)

    def test_same_content_prepare_is_idempotent(self) -> None:
        self.edit_candidate("docs/readme.txt", "approved change\n")
        first = self.prepare("receipt-0001")
        second = self.prepare("receipt-0001")

        self.assertEqual(first, second)
        self.assertIsNot(first, second)
        self.assertEqual(first["request_id"], second["request_id"])
        self.assertEqual(first["version"], second["version"])
        self.assertEqual(first, self.mode.pending_delivery())

    def test_missing_pending_delivery_is_reported(self) -> None:
        self.assert_code(
            "sandbox_write_delivery_not_prepared", self.mode.pending_delivery
        )


class HostUntouchedTest(SandboxCase):
    """② 待审批与拒绝期间宿主完全不变。"""

    def test_pending_and_denied_leave_host_bytes_and_mtime(self) -> None:
        before = self.host_state()
        git_before = self.git_digest()
        self.edit_candidate("docs/readme.txt", "denied change\n")
        payload = self.prepare()

        self.assertEqual(before, self.host_state())
        self.assertEqual(git_before, self.git_digest())

        with mock.patch.object(
            sandbox_write_module,
            "_deliver_delivery",
            side_effect=AssertionError("拒绝审批不得调用交付门"),
        ) as deliver:
            denied = self.mode.resolve_delivery(
                decision=_decision(payload, granted=False),
            )
            self.assertEqual(0, deliver.call_count)

        self.assertEqual("denied", denied["status"])
        self.assertEqual(payload["version"] + 1, denied["version"])
        self.assertEqual(payload["request_id"], denied["request_id"])
        json.dumps(denied)
        self.assertEqual(before, self.host_state())
        self.assertEqual(git_before, self.git_digest())

    def test_denied_request_cannot_be_resolved_twice(self) -> None:
        self.edit_candidate("docs/readme.txt", "denied change\n")
        payload = self.prepare()
        denied = self.mode.resolve_delivery(
            decision=_decision(payload, granted=False),
        )
        self.assert_code(
            "sandbox_write_delivery_not_prepared",
            self.mode.resolve_delivery,
            decision=_decision(payload),
        )
        self.assertNotEqual("applied", denied["status"])


class GitHostUntouchedTest(HostUntouchedTest):
    """② 的 Git 宿主变体：``.git`` 摘要同样不变。"""

    GIT_HOST = True


class ApprovalTest(SandboxCase):
    """③ 批准后只写变更文件。"""

    def test_approval_writes_only_the_changed_file(self) -> None:
        before = self.host_state()
        git_before = self.git_digest()
        self.edit_candidate("docs/readme.txt", "approved change\n")
        payload = self.prepare()

        applied = self.mode.resolve_delivery(
            decision=_decision(payload),
        )

        self.assertEqual("applied", applied["status"])
        self.assertEqual(payload["version"] + 1, applied["version"])
        json.dumps(applied)
        self.assertEqual("approved change\n", self.host_read("docs/readme.txt"))
        after = self.host_state()
        self.assertEqual(set(before), set(after))
        self.assertEqual(before["src/main.py"], after["src/main.py"])
        self.assertEqual(git_before, self.git_digest())
        if not self.GIT_HOST:
            self.assertFalse((self.host / ".git").exists(), "普通文件夹不得产生 .git")


class GitHostApprovalTest(ApprovalTest):
    """③ 的 Git 宿主变体：已有仓库的 ``.git`` 摘要不变。"""

    GIT_HOST = True


class DurableApprovalIntegrationTest(SandboxCase):
    """审批单点：交付只消费 ApprovalService 持久化的 typed decision。"""

    def test_delivery_requires_a_durable_approval_record(self) -> None:
        from koawa_agent_v2.authorization.approval_service import (
            ApprovalError,
            ApprovalService,
            SubjectApprovalStatus,
        )
        from koawa_agent_v2.control.sqlite_store import SqliteEventStore
        from koawa_agent_v2.ledger.store import ToolLedgerStore

        store = SqliteEventStore(Path(self._temp.name) / "approval.sqlite3")
        approvals = ApprovalService(
            store,
            ToolLedgerStore(store),
            budget_action_limits={"local-user": 10},
        )
        self.edit_candidate("docs/readme.txt", "durable approval\n")
        payload = self.prepare()
        request_id = UUID(payload["request_id"])

        record = approvals.request_subject(
            kind=ApprovalSubjectKind.WORKSPACE_DELIVERY,
            subject_id=request_id,
            request_id=request_id,
            request=payload,
        )
        self.assertEqual(SubjectApprovalStatus.PENDING, record.status)
        with self.assertRaises(ApprovalError):
            record.decision()

        granted = approvals.resolve_subject(
            request_id,
            True,
            expected_version=record.version,
            approver_principal_id="operator",
        )
        applied = self.mode.resolve_delivery(decision=granted.decision())
        self.assertEqual("applied", applied["status"])
        self.assertEqual("durable approval\n", self.host_read("docs/readme.txt"))
        settled = approvals.record_subject_outcome(
            request_id,
            expected_version=granted.version,
            status="applied",
            outcome=applied,
        )
        self.assertEqual(SubjectApprovalStatus.APPLIED, settled.status)


class VersionBindingTest(SandboxCase):
    """④ A 版批准不适用于 B 版。"""

    def test_approval_for_an_older_version_is_rejected(self) -> None:
        self.edit_candidate("docs/readme.txt", "version A\n")
        first = self.prepare("receipt-A")
        before = self.host_state()

        self.edit_candidate("docs/readme.txt", "version B\n")
        second = self.prepare("receipt-B")

        self.assertNotEqual(first["request_id"], second["request_id"])
        self.assertEqual(first["version"] + 2, second["version"])
        self.assert_code(
            "sandbox_write_delivery_version_mismatch",
            self.mode.resolve_delivery,
            decision=_decision(first),
        )
        self.assertEqual(before, self.host_state())

        applied = self.mode.resolve_delivery(
            decision=_decision(second),
        )
        self.assertEqual("applied", applied["status"])
        self.assertEqual("version B\n", self.host_read("docs/readme.txt"))

    def test_mismatched_request_id_for_the_current_version_is_rejected(self) -> None:
        self.edit_candidate("docs/readme.txt", "version A\n")
        payload = self.prepare()
        self.assert_code(
            "sandbox_write_delivery_version_mismatch",
            self.mode.resolve_delivery,
            decision=_decision(
                payload,
                request_id=UUID("00000000-0000-0000-0000-000000000000"),
            ),
        )


class BaselineRecheckTest(SandboxCase):
    """⑤ 准备后宿主被用户改动：写回被拒，用户改动保留。"""

    def test_host_edit_after_prepare_blocks_delivery(self) -> None:
        self.edit_candidate("docs/readme.txt", "candidate change\n")
        payload = self.prepare()

        self.write(self.host, "docs/readme.txt", "user change\n")
        user_state = self.host_state()

        self.assert_code(
            "workspace_delivery_baseline_mismatch",
            self.mode.resolve_delivery,
            decision=_decision(payload),
        )
        self.assertEqual(user_state, self.host_state())
        self.assertEqual("user change\n", self.host_read("docs/readme.txt"))


class GitHostBaselineRecheckTest(BaselineRecheckTest):
    """⑤ 的 Git 宿主变体：用户改动同样不被覆盖。"""

    GIT_HOST = True


class DeliveryLockTest(SandboxCase):
    """⑥ 交付锁：被占用时拒绝写回；锁路径不安全时拒绝。"""

    def default_lock_path(self) -> Path:
        # 交付门的缺省锁位置：候选根父目录下的 delivery.lock。
        return Path(self.mode.candidate_root).parent / "delivery.lock"

    def test_occupied_lock_blocks_delivery_without_host_change(self) -> None:
        self.edit_candidate("docs/readme.txt", "approved change\n")
        payload = self.prepare()
        before = self.host_state()

        handle = _occupy(self.default_lock_path())
        try:
            self.assert_code(
                "workspace_delivery_locked",
                self.mode.resolve_delivery,
                decision=_decision(payload),
            )
        finally:
            handle.close()

        self.assertEqual(before, self.host_state())

    def test_lock_error_does_not_consume_the_request(self) -> None:
        self.edit_candidate("docs/readme.txt", "approved change\n")
        payload = self.prepare()
        lock = self.default_lock_path()
        handle = _occupy(lock)
        try:
            self.assert_code(
                "workspace_delivery_locked",
                self.mode.resolve_delivery,
                decision=_decision(payload),
            )
        finally:
            handle.close()
        try:
            lock.unlink()
        except OSError:
            pass

        applied = self.mode.resolve_delivery(
            decision=_decision(payload),
        )
        self.assertEqual("applied", applied["status"])
        self.assertEqual("approved change\n", self.host_read("docs/readme.txt"))

    def test_unsafe_lock_path_is_refused_by_the_delivery_gate(self) -> None:
        self.edit_candidate("docs/readme.txt", "approved change\n")
        candidate_root = Path(self.mode.candidate_root)
        before = self.host_state()

        with self.assertRaises(sandbox_delivery_module.WorkspaceDeliveryError) as caught:
            sandbox_delivery_module.prepare(
                workspace_ref="sw_acceptance",
                host_identity_digest=None,
                base_snapshot_ref="snap_acceptance",
                base_snapshot=sandbox_delivery_module.capture_snapshot(self.host),
                candidate_snapshot=sandbox_delivery_module.capture_snapshot(
                    candidate_root
                ),
                diff_text=(
                    "--- a/docs/readme.txt\n"
                    "+++ b/docs/readme.txt\n"
                    "+approved change\n"
                ),
                patch_digest="0" * 64,
                integration_receipt_ref="receipt-0001",
                candidate_root=candidate_root,
                target_root=self.host,
                version=0,
                lock_path=self.host / "delivery.lock",
            )

        self.assertEqual("workspace_delivery_lock_unsafe", caught.exception.code)
        self.assertEqual(before, self.host_state())


class PreparePreconditionTest(SandboxCase):
    """⑦ 准备前置条件：回执、测试结果与空变更。"""

    def test_receipt_reference_is_required(self) -> None:
        self.edit_candidate("docs/readme.txt", "change\n")
        for value in (None, "", "   "):
            self.assert_code(
                "workspace_delivery_receipt_required",
                self.mode.prepare_delivery,
                integration_receipt_ref=value,
                test_passed=True,
            )

    def test_failed_tests_block_preparation(self) -> None:
        self.edit_candidate("docs/readme.txt", "change\n")
        self.assert_code(
            "sandbox_write_tests_not_passed",
            self.mode.prepare_delivery,
            integration_receipt_ref="receipt-0001",
            test_passed=False,
        )

    def test_unchanged_candidate_reports_no_changes(self) -> None:
        before = self.host_state()
        self.assert_code(
            "sandbox_write_no_changes",
            self.mode.prepare_delivery,
            integration_receipt_ref="receipt-0001",
            test_passed=True,
        )
        self.assertEqual(before, self.host_state())
        self.assert_code(
            "sandbox_write_delivery_not_prepared", self.mode.pending_delivery
        )


class PatchBindingTest(SandboxCase):
    """审批 payload 的 diff/digest 必须绑定到本次候选快照。"""

    def direct_prepare(self, *, diff_text: str, patch_digest: str):
        candidate_root = Path(self.mode.candidate_root)
        return sandbox_delivery_module.prepare(
            workspace_ref="sw_acceptance",
            host_identity_digest=None,
            base_snapshot_ref="snap_acceptance",
            base_snapshot=sandbox_delivery_module.capture_snapshot(self.host),
            candidate_snapshot=sandbox_delivery_module.capture_snapshot(
                candidate_root
            ),
            diff_text=diff_text,
            patch_digest=patch_digest,
            integration_receipt_ref="receipt-0001",
            candidate_root=candidate_root,
            target_root=self.host,
            version=0,
        )

    def test_malformed_patch_digest_is_rejected(self) -> None:
        self.edit_candidate("docs/readme.txt", "change\n")
        with self.assertRaises(
            sandbox_delivery_module.WorkspaceDeliveryError
        ) as caught:
            self.direct_prepare(diff_text="", patch_digest="not-a-digest")
        self.assertEqual("workspace_delivery_patch_invalid", caught.exception.code)

    def test_empty_diff_with_changes_is_rejected(self) -> None:
        self.edit_candidate("docs/readme.txt", "change\n")
        with self.assertRaises(
            sandbox_delivery_module.WorkspaceDeliveryError
        ) as caught:
            self.direct_prepare(diff_text="", patch_digest="0" * 64)
        self.assertEqual("workspace_delivery_empty_diff", caught.exception.code)

    def test_digest_not_bound_to_changes_and_diff_is_rejected(self) -> None:
        self.edit_candidate("docs/readme.txt", "change\n")
        with self.assertRaises(
            sandbox_delivery_module.WorkspaceDeliveryError
        ) as caught:
            self.direct_prepare(
                diff_text=(
                    "--- a/docs/readme.txt\n"
                    "+++ b/docs/readme.txt\n"
                    "+change\n"
                ),
                patch_digest="0" * 64,
            )
        self.assertEqual(
            "workspace_delivery_patch_mismatch", caught.exception.code
        )

    def test_approval_for_diff_a_cannot_deliver_candidate_b(self) -> None:
        self.edit_candidate("docs/readme.txt", "APPROVED-A\n")
        diff_a = self.mode._workspace.diff()
        self.edit_candidate("docs/readme.txt", "UNAPPROVED-B\n")
        before = self.host_state()

        with mock.patch.object(
            sandbox_write_module.SandboxCandidate,
            "diff",
            return_value=diff_a,
        ):
            with self.assertRaises(SandboxWriteModeError) as caught:
                self.mode.prepare_delivery(
                    integration_receipt_ref="receipt-0001",
                    test_passed=True,
                )

        self.assertEqual(
            "workspace_delivery_patch_mismatch", caught.exception.code
        )
        self.assertEqual(before, self.host_state())
        self.assert_code(
            "sandbox_write_delivery_not_prepared", self.mode.pending_delivery
        )


class BindingAndDelegationTest(SandboxCase):
    """⑧ 绑定同根、宿主根被拒、禁 MCP 与派单描述符。"""

    @staticmethod
    def _fake_candidate(root: Path) -> object:
        return SimpleNamespace(
            candidate_root=root,
            workspace_ref="sw_fake",
            base_snapshot_ref="snap_fake",
            baseline_ref="base_fake",
        )

    def test_tool_and_test_bindings_share_the_candidate_root(self) -> None:
        tool = self.mode.tool_binding()
        test = self.mode.test_binding()

        self.assertIsInstance(tool, WorkspaceBinding)
        self.assertEqual(tool.workspace_root, test.workspace_root)
        self.assertEqual(self.mode.candidate_root, tool.workspace_root)
        self.assertIs(False, tool.read_only)
        self.assertEqual("none", tool.network)
        self.assertIs(False, tool.mcp_allowed)
        self.assertIs(True, tool.host_root_forbidden)

    def test_host_root_cannot_be_a_tool_or_test_root(self) -> None:
        for build in (self.mode.tool_binding, self.mode.test_binding):
            self.assert_code(
                "sandbox_write_host_write_forbidden", build, self.host
            )

    def test_activate_rejects_candidate_equal_to_host(self) -> None:
        self.assert_code(
            "sandbox_write_host_write_forbidden",
            SandboxWriteMode.activate,
            host_root=self.host,
            private_root=self.private.parent / "unused-private",
            read_scope=self.scope,
            workspace=self._fake_candidate(self.host),
        )

    def test_activate_rejects_candidate_that_contains_host(self) -> None:
        self.assert_code(
            "sandbox_write_host_write_forbidden",
            SandboxWriteMode.activate,
            host_root=self.host,
            private_root=self.private.parent / "unused-private",
            read_scope=self.scope,
            workspace=self._fake_candidate(self.host.parent),
        )

    def test_activate_still_accepts_a_separate_candidate(self) -> None:
        other = self.private.parent / "candidate-other"
        other.mkdir()
        mode = SandboxWriteMode.activate(
            host_root=self.host,
            private_root=self.private.parent / "unused-private",
            read_scope=self.scope,
            workspace=self._fake_candidate(other),
        )
        self.assertEqual(other, Path(mode.candidate_root))
        self.assertEqual(other, mode.tool_binding().workspace_root)

    def test_non_candidate_root_is_refused(self) -> None:
        self.assert_code(
            "sandbox_write_binding_root_mismatch",
            self.mode.tool_binding,
            self.private.parent / "elsewhere",
        )

    def test_mcp_is_forbidden_everywhere(self) -> None:
        self.assertIs(False, self.mode.mcp_allowed)
        self.assertEqual((), self.mode.mcp_servers())
        for action in (self.mode.activate_mcp, self.mode.connect_mcp):
            self.assert_code("sandbox_write_mcp_forbidden", action, "server")

    def test_delegation_descriptor_is_path_free(self) -> None:
        descriptor = self.mode.delegation_descriptor()

        self.assertEqual("sandbox_write", descriptor["mode"])
        self.assertIs(False, descriptor["mcp_allowed"])
        for key in ("workspace_ref", "base_snapshot_ref", "start_ref"):
            self.assertTrue(descriptor[key], f"{key} 不能为空")
        self.assert_no_host_path(descriptor)
        json.dumps(descriptor)

    def test_activate_rejects_other_workspace_modes(self) -> None:
        self.assert_code(
            "sandbox_write_mode_required",
            SandboxWriteMode.activate,
            host_root=self.host,
            private_root=self.private.parent / "unused-private",
            read_scope=self.scope,
            mode="workspace_write",
        )

    def test_activate_accepts_the_sandbox_write_mode_value(self) -> None:
        class _Declared:
            value = "sandbox_write"

        second = SandboxWriteMode.activate(
            host_root=self.host,
            private_root=self.private.parent / "private-second",
            read_scope=self.scope,
            mode=_Declared(),
        )
        try:
            self.assertEqual(
                Path(self.mode.candidate_root).parent,
                Path(second.candidate_root).parent,
            )
            self.assertNotEqual(self.mode.candidate_root, second.candidate_root)
        finally:
            second.discard()


class LifecycleTest(SandboxCase):
    """生命周期：清理只删私有副本，失败收敛到稳定错误码。"""

    def test_discard_removes_only_the_candidate(self) -> None:
        candidate = Path(self.mode.candidate_root)
        self.assertTrue(candidate.exists())
        before = self.host_state()

        self.mode.discard()

        self.assertFalse(candidate.exists())
        self.assertEqual(before, self.host_state())
        self.mode.discard()  # 幂等

    def test_cleanup_failure_maps_to_a_stable_code(self) -> None:
        candidate = Path(self.mode.candidate_root)

        class _BrokenCandidate:
            workspace_ref = "sw_broken"
            base_snapshot_ref = "0" * 64
            baseline_ref = "0" * 40
            candidate_root = candidate

            def discard(self) -> None:
                raise OSError("cleanup boom")

        mode = SandboxWriteMode.activate(
            host_root=self.host,
            private_root=self.private,
            read_scope=self.scope,
            workspace=_BrokenCandidate(),
        )
        before = self.host_state()
        self.assert_code(
            "sandbox_write_workspace_cleanup_failed", mode.discard
        )
        self.assertEqual(before, self.host_state())


class DeliveryChangePathTest(unittest.TestCase):
    """交付请求里的变更路径必须是规范的相对 POSIX 路径（不含 ``.git``）。"""

    def _change(self, path: str):
        from koawa_agent_v2.workspace.delivery_models import DeliveryChange

        return DeliveryChange(path, "modified", "0" * 64, "1" * 64, 0o644)

    def test_non_canonical_paths_are_refused_with_one_stable_code(self) -> None:
        from koawa_agent_v2.workspace.delivery_models import WorkspaceDeliveryError

        for path in (
            "/etc/passwd", "../escape.py", "src\\app.py",
            "./app.py", "src//app.py", ".git/config",
        ):
            with self.subTest(path=path):
                with self.assertRaises(WorkspaceDeliveryError) as raised:
                    self._change(path)
                self.assertEqual(
                    "workspace_delivery_path_invalid", raised.exception.code
                )
                # 错误正文只有稳定码，不回显调用方给的路径。
                self.assertEqual("workspace_delivery_path_invalid", str(raised.exception))

    def test_canonical_relative_path_is_accepted(self) -> None:
        self.assertEqual("src/app.py", self._change("src/app.py").path)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
