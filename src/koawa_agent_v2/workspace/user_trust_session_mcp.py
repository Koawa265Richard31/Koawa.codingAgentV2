"""user_trust 会话的 MCP 调用授权与扩围应用。

只接受持久审批记录产出的 :class:`ApprovalDecision`；拒绝返回原实例，批准只并入
对应 server 的新增维度。数据授权独立于本地挂载读写权限。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from ..approval_decision import ApprovalDecision, ApprovalSubjectKind
from .user_trust_grants import (
    McpCallScope,
    McpExpansionRequest,
    McpGrant,
    UserTrustSessionError,
)

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .user_trust_session import UserTrustSession


class McpAuthorizationMixin:
    """MCP 调用授权/扩围；宿主类提供挂载、工具面与授权列表。"""

    __slots__ = ()

    def authorize_mcp_call(
        self, scope: McpCallScope
    ) -> McpExpansionRequest | None:
        """校验一次 MCP 调用；全部维度已覆盖返回 ``None``，否则只请求新增部分。

        数据授权独立于本地挂载权限：本方法不接收路径，挂载内读写不会自动
        产生向 MCP 发送数据的授权，``data_kinds`` 未覆盖时必须进入扩围申请。
        """
        if not isinstance(scope, McpCallScope):
            raise UserTrustSessionError("invalid_user_trust_mcp_scope")
        self.assert_tool_assembled(scope.tool_id)
        grant = self._grant_for(scope.server_id)
        if grant is None:
            destinations: tuple[str, ...] = (scope.destination,)
            operations: tuple[str, ...] = (scope.operation,)
            data_kinds: tuple[str, ...] = scope.data_kinds
        else:
            destinations = (
                () if scope.destination in grant.destinations
                else (scope.destination,)
            )
            operations = (
                () if scope.operation in grant.operations
                else (scope.operation,)
            )
            data_kinds = tuple(
                kind for kind in scope.data_kinds if kind not in grant.data_kinds
            )
        if not (destinations or operations or data_kinds):
            return None
        return McpExpansionRequest(
            scope.server_id, destinations, operations, data_kinds
        )

    def apply_mcp_expansion(
        self,
        request: McpExpansionRequest,
        decision: ApprovalDecision,
    ) -> "UserTrustSession":
        """应用持久审批决定：拒绝返回原实例，批准只并入新增维度。"""
        if not isinstance(request, McpExpansionRequest):
            raise UserTrustSessionError("invalid_user_trust_mcp_expansion")
        if (
            not isinstance(decision, ApprovalDecision)
            or decision.kind is not ApprovalSubjectKind.MCP_EXPANSION
            or dict(decision.request) != request.as_dict()
        ):
            raise UserTrustSessionError("invalid_user_trust_approval")
        if not decision.granted:
            return self  # type: ignore[return-value]
        if not (request.destinations or request.operations or request.data_kinds):
            # 空扩围申请不产生新的 server 授权。
            return self  # type: ignore[return-value]
        current = self._grant_for(request.server_id)
        if current is None:
            merged = McpGrant(
                request.server_id,
                request.destinations,
                request.operations,
                request.data_kinds,
            )
        else:
            merged = McpGrant(
                current.server_id,
                (*current.destinations, *request.destinations),
                (*current.operations, *request.operations),
                (*current.data_kinds, *request.data_kinds),
            )
        if merged == current:
            return self  # type: ignore[return-value]
        grants = {grant.server_id: grant for grant in self._mcp_grants}
        grants[merged.server_id] = merged
        return self._with_grants(
            tuple(grants[key] for key in sorted(grants))
        )

    def _grant_for(self, server_id: str) -> McpGrant | None:
        for grant in self._mcp_grants:
            if grant.server_id == server_id:
                return grant
        return None

    def _with_grants(
        self, grants: tuple[McpGrant, ...]
    ) -> "UserTrustSession":
        clone = object.__new__(type(self))
        object.__setattr__(clone, "_mounts", self._mounts)
        object.__setattr__(clone, "_tool_ids", self._tool_ids)
        object.__setattr__(clone, "_mcp_grants", grants)
        return clone
