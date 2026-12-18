"""写回请求/结果与稳定错误类型。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from .integration import IntegrationReceiptRef

_STABLE_CODE = re.compile(r"[a-z][a-z0-9_]{0,127}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_BASE_COMMIT = re.compile(r"[0-9a-f]{7,64}")


class WriteBackError(RuntimeError):
    """可安全跨边界传播的稳定写回失败码。"""

    def __init__(self, code: str) -> None:
        if not isinstance(code, str) or not _STABLE_CODE.fullmatch(code):
            raise ValueError("invalid write back error code")
        self.code = code
        super().__init__(code)


@dataclass(frozen=True, slots=True)
class WriteBackRequest:
    """一次待写回的不可变载体；全部输入都由父级绑定后才进入本模块。"""

    patch_json: str
    patch_digest: str
    source_agent_id: UUID
    run_id: UUID
    base_commit: str
    baseline_scope_digest: str
    tested_scope_digest: str
    candidate_worktree: Path | None
    test_receipt: IntegrationReceiptRef
    test_exit_code: int
    test_result_kind: str

    def __post_init__(self) -> None:
        for digest in (
            self.patch_digest, self.baseline_scope_digest, self.tested_scope_digest,
        ):
            if not isinstance(digest, str) or not _SHA256.fullmatch(digest):
                raise WriteBackError("invalid_write_back_request")
        if not isinstance(self.source_agent_id, UUID) or not isinstance(
            self.run_id, UUID
        ):
            raise WriteBackError("invalid_write_back_request")
        if not isinstance(self.base_commit, str) or not _BASE_COMMIT.fullmatch(
            self.base_commit
        ):
            raise WriteBackError("invalid_write_back_request")
        if not isinstance(self.patch_json, str) or not self.patch_json:
            raise WriteBackError("invalid_write_back_request")
        try:
            self.patch_json.encode("utf-8", "strict")
        except UnicodeError:
            raise WriteBackError("invalid_write_back_request") from None
        candidate = self.candidate_worktree
        if isinstance(candidate, str):
            if not candidate:
                raise WriteBackError("invalid_write_back_request")
            object.__setattr__(self, "candidate_worktree", Path(candidate))
        elif candidate is not None and not isinstance(candidate, Path):
            raise WriteBackError("invalid_write_back_request")
        if not isinstance(self.test_receipt, IntegrationReceiptRef):
            raise WriteBackError("invalid_write_back_request")
        receipt = self.test_receipt
        if (
            not isinstance(receipt.receipt_id, UUID)
            or not isinstance(receipt.event_id, UUID)
            or type(receipt.stream_version) is not int
            or receipt.stream_version < 0
            or not isinstance(receipt.receipt_digest, str)
            or not _SHA256.fullmatch(receipt.receipt_digest)
        ):
            raise WriteBackError("invalid_write_back_request")
        if not isinstance(self.test_exit_code, int) or isinstance(
            self.test_exit_code, bool
        ):
            raise WriteBackError("invalid_write_back_request")
        if not isinstance(self.test_result_kind, str) or not self.test_result_kind:
            raise WriteBackError("invalid_write_back_request")


@dataclass(frozen=True, slots=True)
class WriteBackResult:
    """写回结果：已应用 diff 与账本身份；重放时 ``replayed`` 为 True。"""

    applied_diff: str
    patch_digest: str
    test_receipt: IntegrationReceiptRef
    effect_id: UUID
    postcondition_digest: str
    replayed: bool


__all__ = ["WriteBackError", "WriteBackRequest", "WriteBackResult"]
