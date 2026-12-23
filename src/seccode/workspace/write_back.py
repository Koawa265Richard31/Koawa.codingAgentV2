"""workspace_write 免审批整份写回：三条件门、持久账本与原子补丁事务。

本模块是编排/执行器；三条件检查在 :mod:`write_back_checks`，请求/结果与账本
结果辅助在 :mod:`write_back_models` / :mod:`write_back_support`。它不运行测试、
不调用审批服务、不修改配置；测试回执只是**已经绑定**的输入。

一次写回只有在路径 ⊆ 写范围、基线匹配、已测版本一致三个条件按顺序全部通过
时才会触碰宿主目录。应用阶段用 ``AtomicPatchWorkspace`` 在宿主 ``repo_root``
上原子应用补丁；内容摘要按 Git clean 过滤器比较，eol/LFS 仓库不会因工作树
字节差异误报 ``stale_patch_base``。账本全程使用 ``WorkspaceEffectStore``，
重放 APPLIED 返回同一结果且不再写宿主。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from uuid import UUID

from ..editing.protocol import PatchError
from ..editing.transaction import AtomicPatchWorkspace
from ..patterns import PRINCIPAL_PATTERN
from ..tools.workspace import WorkspacePathError, WorkspacePathResolver
from . import write_back_ledger as ledger
from .effects import (
    WorkspaceEffectError,
    WorkspaceEffectKind,
    WorkspaceEffectResultKind,
    WorkspaceEffectState,
    workspace_effect_id,
)
from .write_back_checks import (
    check_baseline,
    check_scope,
    check_tested_version,
)
from .write_back_models import (
    _SHA256,
    WriteBackError,
    WriteBackRequest,
    WriteBackResult,
)
from .write_back_support import (
    bounded_applied_diff,
    canonical_digest,
    fit_ledger_result,
    receipt_document,
    receipt_from_document,
    semantic_command_id,
)
from .write_git import normalized_content_sha256
from .write_scope import WriteScope, WriteScopeError, write_scope_digest

__all__ = [
    "WriteBackEngine", "WriteBackError", "WriteBackRequest", "WriteBackResult",
    "write_scope_digest",
]


class WriteBackEngine:
    """绑定宿主 repo、写范围与效果账本的免审批整份写回执行器。"""

    def __init__(
        self,
        repo_root: str | Path,
        write_scope: WriteScope,
        effects: Any,
        repository_identity_digest: str,
        protected_patterns: tuple[str, ...] = (),
        owner_id: str = "workspace-write",
        resolver: WorkspacePathResolver | None = None,
        git_binary: str | None = None,
    ) -> None:
        if not isinstance(write_scope, WriteScope):
            raise TypeError("write_scope must be WriteScope")
        try:
            root = Path(repo_root).resolve(strict=True)
        except (OSError, TypeError, ValueError):
            raise WriteBackError("invalid_write_back_root") from None
        if not root.is_dir():
            raise WriteBackError("invalid_write_back_root")
        if not isinstance(repository_identity_digest, str) or not _SHA256.fullmatch(
            repository_identity_digest
        ):
            raise WriteBackError("invalid_write_back_repository_identity")
        if git_binary is not None and (
            not isinstance(git_binary, str) or not git_binary
        ):
            raise WriteBackError("invalid_write_back_git_binary")
        try:
            patterns = tuple(protected_patterns)
        except TypeError:
            raise WriteBackError("invalid_write_back_protected_patterns") from None
        if any(not isinstance(item, str) for item in patterns):
            raise WriteBackError("invalid_write_back_protected_patterns")
        if not isinstance(owner_id, str) or not PRINCIPAL_PATTERN.fullmatch(owner_id):
            raise WriteBackError("invalid_write_back_owner")
        for name in (
            "load", "intend", "claim", "record_applied",
            "record_failed_before_effect", "record_outcome_unknown",
        ):
            if not callable(getattr(effects, name, None)):
                raise TypeError("effects must implement WorkspaceEffectStore")
        owned = resolver is None
        if owned:
            try:
                resolver = WorkspacePathResolver(root)
            except WorkspacePathError:
                raise WriteBackError("invalid_write_back_root") from None
        elif not isinstance(resolver, WorkspacePathResolver):
            raise TypeError("resolver must be WorkspacePathResolver or None")
        try:
            workspace = AtomicPatchWorkspace(
                root,
                resolver,
                content_sha256=lambda path, data: normalized_content_sha256(
                    root, path, data, git_binary=git_binary
                ),
            )
        except PatchError:
            if owned:
                resolver.close()
            raise WriteBackError("invalid_write_back_resolver") from None
        self._repo_root = root
        self._write_scope = write_scope
        self._effects = effects
        self._repository_identity_digest = repository_identity_digest
        self._protected_patterns = patterns
        self._owner_id = owner_id
        self._resolver = resolver
        self._owns_resolver = owned
        self._workspace = workspace
        self._git_binary = git_binary
        self._closed = False

    def __enter__(self) -> WriteBackEngine:
        self._ensure_open()
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def apply(self, request: WriteBackRequest) -> WriteBackResult:
        """三条件全部通过后整份应用；任何失败都不留下部分写入。"""
        if not isinstance(request, WriteBackRequest):
            raise TypeError("request must be WriteBackRequest")
        self._ensure_open()
        semantic = semantic_command_id(request)
        effect_id = workspace_effect_id(WorkspaceEffectKind.WRITE_BACK_APPLY, semantic)
        existing = self._load(effect_id)
        if existing is not None and existing.state is not WorkspaceEffectState.INTENDED:
            return self._resolve_existing(request, existing)

        patch = check_scope(self, request)
        check_baseline(self, request)
        check_tested_version(self, request)

        record = self._intend(request, semantic)
        if record.state is not WorkspaceEffectState.INTENDED:
            return self._resolve_existing(request, record)
        claimed = self._claim(request, record)
        if isinstance(claimed, WriteBackResult):
            return claimed
        record = claimed

        try:
            check_baseline(self, request)
        except WriteBackError as error:
            self._record_failed_before_effect(record, error.code)
            raise

        try:
            applied = self._workspace.apply(patch)
        except PatchError as error:
            if error.code == "workspace_outcome_unknown":
                self._record_outcome_unknown(record, "write_back_outcome_unknown")
                raise WriteBackError("write_back_outcome_unknown") from None
            if error.code == "stale_patch_base":
                self._record_failed_before_effect(record, "write_back_stale_base")
                raise WriteBackError("write_back_stale_base") from None
            self._record_failed_before_effect(record, "write_back_apply_failed")
            raise WriteBackError("write_back_apply_failed") from None
        except BaseException:
            self._record_outcome_unknown(record, "write_back_outcome_unknown")
            raise

        applied_diff, truncated = bounded_applied_diff(
            "".join(item.diff for item in applied.files)
        )
        result_doc = fit_ledger_result({
            "applied_diff": applied_diff,
            "diff_truncated": truncated,
            "patch_digest": request.patch_digest,
            "source_agent_id": str(request.source_agent_id),
            "run_id": str(request.run_id),
            "test_receipt_id": str(request.test_receipt.receipt_id),
            "test_receipt_stream_version": int(request.test_receipt.stream_version),
            "test_receipt_event_id": str(request.test_receipt.event_id),
            "test_receipt_digest": request.test_receipt.receipt_digest,
            "test_result_kind": request.test_result_kind,
            "test_exit_code": request.test_exit_code,
            "tested_scope_digest": request.tested_scope_digest,
        })
        applied_diff = result_doc["applied_diff"]
        truncated = bool(result_doc["diff_truncated"])
        try:
            postcondition = write_scope_digest(
                self._repo_root, self._write_scope, git_binary=self._git_binary
            )
        except WriteScopeError:
            self._record_outcome_unknown(record, "write_back_postcondition_mismatch")
            raise WriteBackError("write_back_postcondition_mismatch") from None
        if postcondition != request.tested_scope_digest:
            self._record_outcome_unknown(record, "write_back_postcondition_mismatch")
            raise WriteBackError("write_back_postcondition_mismatch")

        try:
            terminal = self._effects.record_applied(
                record.effect_id,
                expected_version=record.version,
                claim_epoch=record.claim_epoch,
                claim_token=record.claim_token,
                result_kind=WorkspaceEffectResultKind.SUCCESS,
                result_code="write_back_applied",
                exit_code=request.test_exit_code,
                postcondition_digest=postcondition,
                evidence_digest=canonical_digest({
                    "patch_digest": request.patch_digest,
                    "postcondition_digest": postcondition,
                    "test_receipt_id": str(request.test_receipt.receipt_id),
                    "diff_truncated": truncated,
                }),
                result=result_doc,
            ).record
        except WorkspaceEffectError:
            raise WriteBackError("write_back_outcome_unknown") from None
        return WriteBackResult(
            applied_diff=applied_diff,
            patch_digest=request.patch_digest,
            test_receipt=request.test_receipt,
            effect_id=terminal.effect_id,
            postcondition_digest=postcondition,
            replayed=False,
        )

    def close(self) -> None:
        """关闭自建 resolver；调用方传入的 resolver 由调用方负责。"""
        if self._closed:
            return
        self._closed = True
        resolver = self._resolver
        self._resolver = None
        if self._owns_resolver and resolver is not None:
            resolver.close()

    def _ensure_open(self) -> None:
        if self._closed or self._resolver is None:
            raise WriteBackError("write_back_engine_closed")

    def _load(self, effect_id: UUID):
        return ledger.load(self, effect_id)

    def _intend(self, request: WriteBackRequest, semantic: UUID):
        return ledger.intend(self, request, semantic)

    def _claim(self, request: WriteBackRequest, record: Any):
        return ledger.claim(self, request, record)

    def _resolve_existing(
        self, request: WriteBackRequest, record: Any
    ) -> WriteBackResult:
        return ledger.resolve_existing(self, request, record)

    def _verify_identity(self, request: WriteBackRequest, record: Any) -> None:
        ledger.verify_identity(self, request, record)

    def _record_failed_before_effect(self, record: Any, code: str) -> None:
        ledger.record_failed_before_effect(self, record, code)

    def _record_outcome_unknown(self, record: Any, code: str) -> None:
        ledger.record_outcome_unknown(self, record, code)
