"""user_trust 会话的 MCP 授权维度校验与值模型。

只依赖标准库与 ``user_trust_models`` 的错误类型：校验授权维度文本（非空、有界、无控制字符、
可 UTF-8 编码）并按 server_id 合并授权。不连接 MCP、不解析网络地址、不读正文。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from .user_trust_models import UserTrustError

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
