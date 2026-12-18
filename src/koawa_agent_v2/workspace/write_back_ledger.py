"""WriteBackEngine 的效果账本生命周期（intend/claim/replay/终态记账）。

本模块依赖共享层 ``effects.WorkspaceEffectKind.WRITE_BACK_APPLY``；该枚举成员必须
与 workspace_write lane 同批提交，否则首次 apply 在导入账本时即失败。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from uuid import UUID

from .effects import (
    WorkspaceEffectConflict,
    WorkspaceEffectError,
    WorkspaceEffectKind,
    WorkspaceEffectState,
    workspace_effect_id,
    workspace_resource_nonce,
)
from .write_back_models import (
    _SHA256,
    WriteBackError,
    WriteBackRequest,
    WriteBackResult,
)
from .write_back_support import (
    canonical_digest,
    receipt_document,
    receipt_from_document,
)


def load(engine: Any, effect_id: UUID):
    try:
        return engine._effects.load(effect_id)
    except WorkspaceEffectError:
        raise WriteBackError("write_back_effect_unavailable") from None


def intend(engine: Any, request: WriteBackRequest, semantic: UUID):
    effect_id = workspace_effect_id(WorkspaceEffectKind.WRITE_BACK_APPLY, semantic)
    nonce = workspace_resource_nonce(effect_id)
    input_fields = {
        "test_receipt": receipt_document(request.test_receipt),
        "test_result_kind": request.test_result_kind,
        "test_exit_code": request.test_exit_code,
        "tested_scope_digest": request.tested_scope_digest,
        "patch_digest": request.patch_digest,
    }
    try:
        return engine._effects.intend(
            semantic_command_id=semantic,
            kind=WorkspaceEffectKind.WRITE_BACK_APPLY,
            repository_identity_digest=engine._repository_identity_digest,
            agent_id=request.source_agent_id,
            run_id=request.run_id,
            resource_ref=(
                f"write-back/{request.source_agent_id}/{request.run_id}/{nonce}"
            ),
            base_digest=canonical_digest({"base_commit": request.base_commit}),
            input_digest=canonical_digest(input_fields),
            precondition_digest=request.baseline_scope_digest,
            expected_postcondition_digest=request.tested_scope_digest,
        ).record
    except WorkspaceEffectConflict:
        raise WriteBackError("write_back_effect_identity_mismatch") from None
    except WorkspaceEffectError:
        raise WriteBackError("write_back_effect_unavailable") from None


def claim(engine: Any, request: WriteBackRequest, record: Any):
    """抢占 CLAIMED；抢占失败时按当前账本状态重放或报冲突。"""
    try:
        return engine._effects.claim(
            record.effect_id,
            expected_version=record.version,
            owner_id=engine._owner_id,
        ).record
    except WorkspaceEffectConflict:
        raise WriteBackError("write_back_effect_identity_mismatch") from None
    except WorkspaceEffectError:
        current = load(engine, record.effect_id)
        if current is not None and current.state is not WorkspaceEffectState.INTENDED:
            return resolve_existing(engine, request, current)
        raise WriteBackError("write_back_effect_unavailable") from None


def resolve_existing(
    engine: Any, request: WriteBackRequest, record: Any
) -> WriteBackResult:
    """APPLIED 重放；其余已存在状态按约定失败闭合。"""
    verify_identity(engine, request, record)
    state = record.state
    if state is WorkspaceEffectState.APPLIED:
        stored = record.result if isinstance(record.result, Mapping) else {}
        stored_diff = stored.get("applied_diff")
        postcondition = record.postcondition_digest
        if not isinstance(postcondition, str) or not _SHA256.fullmatch(postcondition):
            raise WriteBackError("write_back_effect_state_invalid")
        receipt = receipt_from_document(stored)
        if receipt != request.test_receipt:
            raise WriteBackError("write_back_effect_identity_mismatch")
        return WriteBackResult(
            applied_diff=stored_diff if isinstance(stored_diff, str) else "",
            patch_digest=request.patch_digest,
            test_receipt=receipt,
            effect_id=record.effect_id,
            postcondition_digest=postcondition,
            replayed=True,
        )
    if state is WorkspaceEffectState.OUTCOME_UNKNOWN:
        raise WriteBackError("write_back_outcome_unknown")
    if state is WorkspaceEffectState.CLAIMED:
        record_outcome_unknown(engine, record, "write_back_outcome_unknown")
        raise WriteBackError("write_back_outcome_unknown")
    if state is WorkspaceEffectState.FAILED_BEFORE_EFFECT:
        raise WriteBackError("write_back_effect_failed_before_effect")
    raise WriteBackError("write_back_effect_state_invalid")


def verify_identity(engine: Any, request: WriteBackRequest, record: Any) -> None:
    stored = record.result if isinstance(record.result, Mapping) else {}
    durable_patch = stored.get("patch_digest")
    durable_receipt = stored.get("test_receipt_id")
    durable_kind = stored.get("test_result_kind")
    durable_exit = stored.get("test_exit_code")
    if (
        record.kind is not WorkspaceEffectKind.WRITE_BACK_APPLY
        or record.agent_id != request.source_agent_id
        or record.run_id != request.run_id
        or record.repository_identity_digest != engine._repository_identity_digest
        or record.precondition_digest != request.baseline_scope_digest
        or record.expected_postcondition_digest != request.tested_scope_digest
        or (durable_patch is not None and durable_patch != request.patch_digest)
        or (
            durable_receipt is not None
            and durable_receipt != str(request.test_receipt.receipt_id)
        )
        or (durable_kind is not None and durable_kind != request.test_result_kind)
        or (durable_exit is not None and durable_exit != request.test_exit_code)
        or (
            record.exit_code is not None
            and record.exit_code != request.test_exit_code
        )
    ):
        raise WriteBackError("write_back_effect_identity_mismatch")


def record_failed_before_effect(engine: Any, record: Any, code: str) -> None:
    if record.claim_epoch < 1 or record.claim_token is None:
        return
    try:
        engine._effects.record_failed_before_effect(
            record.effect_id,
            expected_version=record.version,
            claim_epoch=record.claim_epoch,
            claim_token=record.claim_token,
            error_code=code,
            evidence_digest=canonical_digest({"error_code": code}),
        )
    except (WorkspaceEffectError, TypeError, ValueError):
        pass


def record_outcome_unknown(engine: Any, record: Any, code: str) -> None:
    if record.claim_epoch < 1 or record.claim_token is None:
        return
    try:
        engine._effects.record_outcome_unknown(
            record.effect_id,
            expected_version=record.version,
            claim_epoch=record.claim_epoch,
            claim_token=record.claim_token,
            uncertainty_code=code,
            evidence_digest=None,
        )
    except (WorkspaceEffectError, TypeError, ValueError):
        pass


__all__ = [
    "claim",
    "intend",
    "load",
    "record_failed_before_effect",
    "record_outcome_unknown",
    "resolve_existing",
    "verify_identity",
]
