"""写回三条件门：路径 ⊆ 写范围、基线匹配、已测版本一致。"""

from __future__ import annotations

from typing import Any

from ..editing.protocol import PatchError, PatchSet, parse_patch_document
from .merge import (
    MergeError,
    MergeRequest,
    export_patch,
    patch_paths,
    validate_merge_request,
)
from .write_back_models import WriteBackError, WriteBackRequest
from .write_scope import WriteScopeError, write_scope_digest


def check_scope(engine: Any, request: WriteBackRequest) -> PatchSet:
    """条件 a：结构/摘要复核 + 每个 change 路径 ⊆ 写范围。"""

    merge_request = MergeRequest(
        source_agent_id=request.source_agent_id,
        run_id=request.run_id,
        base_commit=request.base_commit,
        patch_digest=request.patch_digest,
        patch_json=request.patch_json,
    )
    try:
        validate_merge_request(
            merge_request,
            candidate_root=engine._repo_root,
            protected_patterns=engine._protected_patterns,
        )
        paths = patch_paths(request.patch_json)
    except MergeError:
        raise WriteBackError("write_back_scope_violation") from None
    for path in paths:
        try:
            engine._write_scope.check(path)
        except WriteScopeError:
            raise WriteBackError("write_back_scope_violation") from None
    try:
        return parse_patch_document(request.patch_json)
    except PatchError:
        raise WriteBackError("write_back_invalid_patch") from None


def check_baseline(engine: Any, request: WriteBackRequest) -> None:
    """条件 b：宿主写范围摘要必须等于父级绑定的基线摘要。"""
    if live_scope_digest(engine) != request.baseline_scope_digest:
        raise WriteBackError("write_back_baseline_mismatch")


def live_scope_digest(engine: Any) -> str:
    try:
        return write_scope_digest(
            engine._repo_root, engine._write_scope, git_binary=engine._git_binary
        )
    except WriteScopeError as error:
        raise WriteBackError(error.code) from None
    except (OSError, TypeError, ValueError):
        raise WriteBackError("write_back_baseline_unavailable") from None


def check_tested_version(engine: Any, request: WriteBackRequest) -> None:
    """条件 c：测试已绿；给出候选时证明"测过的版本即这份补丁"。"""
    if request.test_result_kind != "success" or request.test_exit_code != 0:
        raise WriteBackError("write_back_tests_not_green")
    candidate = request.candidate_worktree
    if candidate is None:
        return
    try:
        candidate_digest = write_scope_digest(
            candidate, engine._write_scope, git_binary=engine._git_binary
        )
    except WriteScopeError:
        raise WriteBackError("write_back_tested_version_mismatch") from None
    if candidate_digest != request.tested_scope_digest:
        raise WriteBackError("write_back_tested_version_mismatch")
    try:
        exported = export_patch(
            worktree_path=candidate,
            base_commit=request.base_commit,
            git_binary=engine._git_binary,
        )
    except MergeError:
        raise WriteBackError("write_back_patch_not_from_candidate") from None
    if exported.digest != request.patch_digest:
        raise WriteBackError("write_back_patch_not_from_candidate")


__all__ = ["check_baseline", "check_scope", "check_tested_version", "live_scope_digest"]
