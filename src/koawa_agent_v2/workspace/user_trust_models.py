"""user_trust 纯值模型：错误类型、挂载授权、读取目标与扩围申请。

只依赖标准库、:mod:`koawa_agent_v2.workspace.scope` 与词法路径校验
（:mod:`.user_trust_paths`，按需延迟导入以保持本模块在依赖链最底层）；
不读文件正文、不持久化、不实现审批状态机。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

from .scope import ScopeError, ScopePathKind

_MAX_PURPOSE_CHARS: Final[int] = 500


class UserTrustError(ScopeError):
    """稳定、内容无关的 user_trust 错误；``str(error)`` 与 ``code`` 相同。"""


@dataclass(frozen=True, slots=True, repr=False)
class MountGrant:
    """一个用户显式声明的挂载；``declared`` 是声明原文，``root`` 是实际目录。"""

    declared: str
    root: Path = field(repr=False)

    def __repr__(self) -> str:
        # 不显示解析后的宿主绝对路径。
        return f"MountGrant(declared={self.declared!r})"


@dataclass(frozen=True, slots=True)
class MountExpansionRequest:
    """一次挂载范围外的读取扩围申请；字段均可直接 JSON 序列化。"""

    path: str
    kind: ScopePathKind
    purpose: str

    def __post_init__(self) -> None:
        # 路径文本校验只有一份实现（``user_trust_paths``）；本模块是依赖链
        # 底层，故在构造时延迟导入，避免模块级循环。
        from .user_trust_paths import _caller_text

        display, _ = _caller_text(self.path, "invalid_user_trust_expansion")
        object.__setattr__(self, "path", display)
        if not isinstance(self.kind, ScopePathKind):
            try:
                object.__setattr__(self, "kind", ScopePathKind(self.kind))
            except (TypeError, ValueError):
                raise UserTrustError("invalid_user_trust_expansion") from None
        purpose = self.purpose.strip() if isinstance(self.purpose, str) else ""
        if (
            not purpose
            or len(purpose) > _MAX_PURPOSE_CHARS
            or any(ord(char) < 32 or ord(char) == 127 for char in purpose)
        ):
            raise UserTrustError("invalid_user_trust_purpose")
        object.__setattr__(self, "purpose", purpose)

    def as_dict(self) -> dict[str, str]:
        """返回可直接 JSON 序列化的字段视图。"""
        return {"path": self.path, "kind": self.kind.value, "purpose": self.purpose}


@dataclass(frozen=True, slots=True, repr=False)
class ReadTarget:
    """一次已授权读/写的目标；``root`` 可交给 ``WorkspacePathResolver`` 代读。"""

    root: Path = field(repr=False)
    relative: str
    display: str
    kind: ScopePathKind
    exists: bool = True

    def __repr__(self) -> str:
        # 不显示 root，避免宿主绝对路径进入日志。
        return (
            f"ReadTarget(relative={self.relative!r}, display={self.display!r}, "
            f"kind={self.kind.value!r}, exists={self.exists!r})"
        )


@dataclass(frozen=True, slots=True, repr=False)
class _ApprovedTarget:
    """已批准的读取目标（内部记录），绑定重新解析后的实际路径。"""

    path: Path
    kind: ScopePathKind
    request: MountExpansionRequest
