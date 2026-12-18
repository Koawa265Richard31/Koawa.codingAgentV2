"""user_trust 会话内授权复用模型：显式挂载、已装配工具面与 MCP 授权。

纯数据模型层，只依赖标准库、:mod:`koawa_agent_v2.workspace.scope`、同包
:mod:`user_trust_mounts` 与 ``..approval_decision``（纯值对象）；不连接 MCP、
不解析网络/URL、不读取数据正文、不持久化、不实现自动审批（扩围只接受持久审批
记录产出的 :class:`ApprovalDecision`）。进入会话时复用用户显式挂载、已装配工具面和已配置的 MCP
目的地/远端操作/数据授权；只有未覆盖的维度才生成扩围申请，批准前一律不可用，
绝不自动批准。本地挂载读写权限不产生向 MCP 发送数据的授权。错误只含稳定错误码，
异常正文不回显宿主绝对路径。

MCP 授权维度与值模型见 :mod:`.user_trust_grants`，MCP 调用授权见
:mod:`.user_trust_session_mcp`。
"""

from __future__ import annotations

import os
from collections.abc import Iterable

from ..approval_decision import ApprovalDecision
from .scope import ScopePathKind
from .user_trust_grants import (
    McpCallScope,
    McpExpansionRequest,
    McpGrant,
    UserTrustSessionError,
    _merge_grants,
    _tool_surface,
)
from .user_trust_mounts import (
    MountExpansionRequest,
    MountGrant,
    ReadTarget,
    UserTrustMounts,
)
from .user_trust_session_mcp import McpAuthorizationMixin


class UserTrustSession(McpAuthorizationMixin):
    """绑定挂载模型、工具面与 MCP 授权的不可变会话对象。

    :meth:`open` 是公开构造入口。进入会话时直接复用显式挂载、已装配工具与
    已配置 MCP 授权；挂载外读取仍委托 :class:`UserTrustMounts` 按具体目标审批，
    会话复用不扩围。MCP 调用只有全部维度已覆盖才直接放行，否则返回只含未覆盖
    维度的扩围申请；拒绝返回原实例，批准只并入对应 server 的新增维度。
    """

    __slots__ = ("_mounts", "_tool_ids", "_mcp_grants")

    def __init__(
        self,
        *,
        mounts: UserTrustMounts,
        assembled_tool_ids: Iterable[str],
        mcp_grants: Iterable[McpGrant] = (),
    ) -> None:
        if not isinstance(mounts, UserTrustMounts):
            raise UserTrustSessionError("invalid_user_trust_mounts")
        object.__setattr__(self, "_mounts", mounts)
        object.__setattr__(self, "_tool_ids", _tool_surface(assembled_tool_ids))
        object.__setattr__(self, "_mcp_grants", _merge_grants(mcp_grants))

    def __setattr__(self, name: str, value: object) -> None:
        # 与 frozen 模型对齐：构造完成后不接受任何状态写入。
        raise AttributeError("UserTrustSession is immutable")

    def __repr__(self) -> str:
        return (
            "UserTrustSession("
            f"mounts={len(self._mounts.mounts)}, "
            f"tools={len(self._tool_ids)}, "
            f"mcp_grants={len(self._mcp_grants)})"
        )

    @classmethod
    def open(
        cls,
        *,
        mounts: UserTrustMounts,
        assembled_tool_ids: Iterable[str],
        mcp_grants: Iterable[McpGrant] = (),
    ) -> "UserTrustSession":
        """进入会话：复用显式挂载、已装配工具面与已配置 MCP 授权。"""
        return cls(
            mounts=mounts,
            assembled_tool_ids=assembled_tool_ids,
            mcp_grants=mcp_grants,
        )

    @property
    def mounts(self) -> tuple[MountGrant, ...]:
        """用户显式声明的挂载清单，确定性排序。"""
        return self._mounts.mounts

    @property
    def approved_read_expansion(self) -> tuple[MountExpansionRequest, ...]:
        """已批准的读取扩围目标；批准不会进入挂载清单。"""
        return self._mounts.approved

    @property
    def tool_ids(self) -> frozenset[str]:
        """用户实际装配的工具身份；会话自身不注册、不新增工具。"""
        return self._tool_ids

    @property
    def mcp_grants(self) -> tuple[McpGrant, ...]:
        """按 server_id 合并后的 MCP 授权，确定性排序。"""
        return self._mcp_grants

    @property
    def base(self) -> os.PathLike[str]:
        """挂载声明的解析基准；工具 resolver 必须与它同根。"""
        return self._mounts.base

    def authorize_read(
        self,
        path: str | os.PathLike[str],
        *,
        kind: ScopePathKind | str = ScopePathKind.FILE,
    ) -> ReadTarget:
        """委托挂载模型校验读取；会话复用不会扩大挂载范围。"""
        return self._mounts.authorize_read(path, kind=kind)

    def authorize_write(self, path: str | os.PathLike[str]) -> ReadTarget:
        """委托挂载模型校验写入；已批准的读取扩围不产生写权限。"""
        return self._mounts.authorize_write(path)

    def request_read_expansion(
        self,
        path: str | os.PathLike[str],
        kind: ScopePathKind | str,
        purpose: str,
    ) -> MountExpansionRequest | None:
        """申请范围外读取；已覆盖返回 ``None``，审批由既有流程承载。"""
        return self._mounts.request_expansion(path, kind, purpose)

    def apply_read_expansion(
        self,
        request: MountExpansionRequest,
        decision: ApprovalDecision,
    ) -> "UserTrustSession":
        """应用持久审批决定：拒绝返回原实例，批准只更新读取扩围。"""
        updated = self._mounts.apply_expansion(request, decision)
        if updated is self._mounts:
            return self
        return self._with_mounts(updated)

    def assert_tool_assembled(self, tool_id: str) -> None:
        """确认工具身份来自用户装配；仓库内容或模型提议不得自行取得。"""
        if not isinstance(tool_id, str) or tool_id not in self._tool_ids:
            raise UserTrustSessionError("tool_not_assembled")

    def _with_mounts(self, mounts: UserTrustMounts) -> "UserTrustSession":
        clone = object.__new__(type(self))
        object.__setattr__(clone, "_mounts", mounts)
        object.__setattr__(clone, "_tool_ids", self._tool_ids)
        object.__setattr__(clone, "_mcp_grants", self._mcp_grants)
        return clone


__all__ = [
    "McpCallScope",
    "McpExpansionRequest",
    "McpGrant",
    "UserTrustSession",
    "UserTrustSessionError",
]
