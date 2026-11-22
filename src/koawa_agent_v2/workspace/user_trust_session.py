"""user_trust 会话内授权复用模型：显式挂载、已装配工具面与 MCP 授权。

纯数据模型层，只依赖标准库、:mod:`koawa_agent_v2.workspace.scope`、同包
:mod:`user_trust_mounts` 与 ``..approval_decision``（纯值对象）；不连接 MCP、
不解析网络/URL、不读取数据正文、不持久化、不实现自动审批（扩围只接受持久审批
记录产出的 :class:`ApprovalDecision`）。进入会话时复用用户显式挂载、已装配工具面和已配置的 MCP
目的地/远端操作/数据授权；只有未覆盖的维度才生成扩围申请，批准前一律不可用，
绝不自动批准。本地挂载读写权限不产生向 MCP 发送数据的授权。错误只含稳定错误码，
异常正文不回显宿主绝对路径。
"""

from __future__ import annotations

import os
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Final

from ..approval_decision import ApprovalDecision, ApprovalSubjectKind
from .scope import ScopePathKind
from .user_trust_mounts import (
    MountExpansionRequest,
    MountGrant,
    ReadTarget,
    UserTrustError,
    UserTrustMounts,
)

_MAX_TOOL_ID_CHARS: Final[int] = 128
_MAX_SERVER_ID_CHARS: Final[int] = 128
_MAX_DIMENSION_CHARS: Final[int] = 4096


class UserTrustSessionError(UserTrustError):
    """稳定、内容无关的 user_trust 会话错误；``str(error)`` 与 ``code`` 相同。"""


def _text(value: object, code: str, *, limit: int) -> str:
    """校验授权维度字符串：非空、有界、无控制字符、可 UTF-8 编码。"""
    if not isinstance(value, str) or not value or len(value) > limit:
        raise UserTrustSessionError(code)
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise UserTrustSessionError(code)
    try:
        value.encode("utf-8", "strict")
    except UnicodeError:
        raise UserTrustSessionError(code) from None
    return value


def _tool_id(value: object) -> str:
    return _text(value, "invalid_user_trust_tool_surface", limit=_MAX_TOOL_ID_CHARS)


def _server_id(value: object, code: str) -> str:
    return _text(value, code, limit=_MAX_SERVER_ID_CHARS)


def _dimension(value: object, code: str) -> str:
    return _text(value, code, limit=_MAX_DIMENSION_CHARS)


def _dimensions(value: object, code: str) -> tuple[str, ...]:
    """物化授权维度为去重、确定性排序的 tuple；裸字符串与非法项一律拒绝。"""
    if value is None or isinstance(value, (str, bytes, bytearray)):
        raise UserTrustSessionError(code)
    try:
        items = tuple(value)  # type: ignore[arg-type]
    except TypeError:
        raise UserTrustSessionError(code) from None
    return tuple(sorted({_dimension(item, code) for item in items}))


def _tool_surface(value: object) -> frozenset[str]:
    """校验并去重用户装配的工具面；工具身份只能来自装配输入。"""
    if value is None or isinstance(value, (str, bytes, bytearray)):
        raise UserTrustSessionError("invalid_user_trust_tool_surface")
    try:
        items = tuple(value)  # type: ignore[arg-type]
    except TypeError:
        raise UserTrustSessionError("invalid_user_trust_tool_surface") from None
    return frozenset(_tool_id(item) for item in items)


def _merge_grants(value: object) -> tuple[McpGrant, ...]:
    """按 server_id 合并授权并集；结果按 server_id 确定性排序。"""
    if value is None or isinstance(value, (str, bytes, bytearray)):
        raise UserTrustSessionError("invalid_user_trust_mcp_grant")
    try:
        items = tuple(value)  # type: ignore[arg-type]
    except TypeError:
        raise UserTrustSessionError("invalid_user_trust_mcp_grant") from None
    merged: dict[str, McpGrant] = {}
    for item in items:
        if not isinstance(item, McpGrant):
            raise UserTrustSessionError("invalid_user_trust_mcp_grant")
        previous = merged.get(item.server_id)
        if previous is None:
            merged[item.server_id] = item
            continue
        merged[item.server_id] = McpGrant(
            previous.server_id,
            (*previous.destinations, *item.destinations),
            (*previous.operations, *item.operations),
            (*previous.data_kinds, *item.data_kinds),
        )
    return tuple(merged[key] for key in sorted(merged))


@dataclass(frozen=True, slots=True)
class McpGrant:
    """一个 MCP 服务的已配置授权；同 server_id 的多个 grant 按并集合并。"""

    server_id: str
    destinations: tuple[str, ...] = ()
    operations: tuple[str, ...] = ()
    data_kinds: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        code = "invalid_user_trust_mcp_grant"
        object.__setattr__(
            self, "server_id", _server_id(self.server_id, code)
        )
        object.__setattr__(
            self, "destinations", _dimensions(self.destinations, code)
        )
        object.__setattr__(
            self, "operations", _dimensions(self.operations, code)
        )
        object.__setattr__(
            self, "data_kinds", _dimensions(self.data_kinds, code)
        )


@dataclass(frozen=True, slots=True)
class McpCallScope:
    """一次 MCP 调用的授权维度；只含字符串，不携带正文或网络地址解析。"""

    tool_id: str
    server_id: str
    destination: str
    operation: str
    data_kinds: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        code = "invalid_user_trust_mcp_scope"
        # scope 自身的字段错误统一归为 invalid_user_trust_mcp_scope；工具面
        # 装配列表的校验才使用 invalid_user_trust_tool_surface。
        object.__setattr__(
            self,
            "tool_id",
            _text(self.tool_id, code, limit=_MAX_TOOL_ID_CHARS),
        )
        object.__setattr__(
            self, "server_id", _server_id(self.server_id, code)
        )
        object.__setattr__(
            self, "destination", _dimension(self.destination, code)
        )
        object.__setattr__(
            self, "operation", _dimension(self.operation, code)
        )
        object.__setattr__(
            self, "data_kinds", _dimensions(self.data_kinds, code)
        )


@dataclass(frozen=True, slots=True)
class McpExpansionRequest:
    """一次 MCP 授权扩围申请；只保存尚未覆盖的新增维度。"""

    server_id: str
    destinations: tuple[str, ...] = ()
    operations: tuple[str, ...] = ()
    data_kinds: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        code = "invalid_user_trust_mcp_expansion"
        object.__setattr__(
            self, "server_id", _server_id(self.server_id, code)
        )
        object.__setattr__(
            self, "destinations", _dimensions(self.destinations, code)
        )
        object.__setattr__(
            self, "operations", _dimensions(self.operations, code)
        )
        object.__setattr__(
            self, "data_kinds", _dimensions(self.data_kinds, code)
        )

    def as_dict(self) -> dict[str, object]:
        """返回可直接 JSON 序列化的字段视图（只含新增部分）。"""
        return {
            "server_id": self.server_id,
            "destinations": list(self.destinations),
            "operations": list(self.operations),
            "data_kinds": list(self.data_kinds),
        }


class UserTrustSession:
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
            return self
        if not (request.destinations or request.operations or request.data_kinds):
            # 空扩围申请不产生新的 server 授权。
            return self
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
            return self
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

    def _with_mounts(self, mounts: UserTrustMounts) -> "UserTrustSession":
        clone = object.__new__(type(self))
        object.__setattr__(clone, "_mounts", mounts)
        object.__setattr__(clone, "_tool_ids", self._tool_ids)
        object.__setattr__(clone, "_mcp_grants", self._mcp_grants)
        return clone

    def _with_grants(
        self, grants: tuple[McpGrant, ...]
    ) -> "UserTrustSession":
        clone = object.__new__(type(self))
        object.__setattr__(clone, "_mounts", self._mounts)
        object.__setattr__(clone, "_tool_ids", self._tool_ids)
        object.__setattr__(clone, "_mcp_grants", grants)
        return clone


__all__ = [
    "McpCallScope",
    "McpExpansionRequest",
    "McpGrant",
    "UserTrustSession",
    "UserTrustSessionError",
]
