"""D9 审批的稳定、内容无关错误码。

持久审批服务与 typed-subject 记录/回放子模块共享同一套异常类型。本模块只
依赖 :mod:`koawa_agent_v2.authorization.policy` 的 :class:`PolicyError`，不
导入服务本体，因此可以作为两层之间的单向依赖，不会形成循环导入。
"""

from __future__ import annotations

from .policy import PolicyError

__all__ = ["ApprovalDenied", "ApprovalError", "ApprovalWaiting"]


class ApprovalError(PolicyError):
    """Stable, content-free approval failure."""


class ApprovalWaiting(ApprovalError):
    """The Turn was durably suspended before a tool claim."""

    approval_waiting = True


class ApprovalDenied(ApprovalError):
    """The exact request was durably denied."""
