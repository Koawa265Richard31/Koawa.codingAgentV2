"""user_trust 挂载范围外的读取扩围：申请与持久审批应用。

只接受持久审批记录产出的 :class:`ApprovalDecision`；拒绝时原样返回，批准时
只追加该读取目标，绝不产生写权限，也不自动批准。
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

from ..approval_decision import ApprovalDecision, ApprovalSubjectKind
from .scope import ScopePathKind
from .user_trust_models import (
    MountExpansionRequest,
    UserTrustError,
    _ApprovedTarget,
)
from .user_trust_paths import (
    _actual_kind,
    _caller_text,
    _resolve_existing,
    _target_key,
)

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .user_trust_mounts import UserTrustMounts


class MountExpansionMixin:
    """读取扩围的申请/应用；宿主类提供 ``_candidate``/``_covered``/``_derive``。"""

    __slots__ = ()

    def request_expansion(
        self,
        path: str | os.PathLike[str],
        kind: ScopePathKind | str,
        purpose: str,
    ) -> MountExpansionRequest | None:
        """申请读取扩围；已覆盖返回 None。只记录目标，不写审批记录。"""
        display, parts = _caller_text(path, "invalid_user_trust_path")
        request = MountExpansionRequest(display, kind, purpose)
        actual = _resolve_existing(self._candidate(display, parts))
        actual_kind = _actual_kind(actual)
        if actual_kind is not request.kind:
            raise UserTrustError("user_trust_path_kind_mismatch")
        return None if self._covered(actual, request.kind) else request

    def apply_expansion(
        self,
        request: MountExpansionRequest,
        decision: ApprovalDecision,
    ) -> "UserTrustMounts":
        """拒绝时原样返回；批准时重新解析并只追加该目标，确定性去重。

        决定必须来自持久审批记录，且绑定到同一份扩围请求；裸布尔值或别的
        请求的决定一律拒绝。
        """
        if not isinstance(request, MountExpansionRequest):
            raise UserTrustError("invalid_user_trust_expansion")
        if (
            not isinstance(decision, ApprovalDecision)
            or decision.kind is not ApprovalSubjectKind.READ_EXPANSION
            or dict(decision.request) != request.as_dict()
        ):
            raise UserTrustError("invalid_user_trust_approval")
        if not decision.granted:
            return self  # type: ignore[return-value]
        display, parts = _caller_text(request.path, "invalid_user_trust_path")
        actual = _resolve_existing(self._candidate(display, parts))
        actual_kind = _actual_kind(actual)
        if actual_kind is not request.kind:
            raise UserTrustError("user_trust_path_kind_mismatch")
        if self._covered(actual, request.kind):
            return self  # type: ignore[return-value]
        target = _ApprovedTarget(actual, request.kind, request)
        items = {_target_key(item): item for item in self._approved}
        items.setdefault(_target_key(target), target)
        return self._derive(tuple(items[key] for key in sorted(items)))
