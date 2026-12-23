"""P0 application layer: real run/resume/status/cancel/doctor commands.

The deterministic legacy CLI functions in ``runtime.cli`` remain available for
tests; production CLI uses this module when ``--config`` is supplied.

命令组按职责拆到 ``runtime.app_*`` 子模块（turn、审批、档位命令、投影）；
本模块只组合稳定的公开名字。档位语义一律经 ``runtime.modes.facade`` 中性
接口，应用层不做模式对象或审批状态分派。
"""

from __future__ import annotations

from .app_approvals import ApprovalCommands
from .app_base import (
    AppRuntimeBase,
    CommandOutcome,
    EventSink,
    _ActivationPendingError,
    _check,
    _failure,
    _trace_diagnostics,
)
from .app_modes import ModeCommands
from .app_projections import ProjectionCommands
from .app_turns import TurnCommands

__all__ = [
    "AppRuntime",
    "CommandOutcome",
    "EventSink",
    "_check",
    "_failure",
    "_trace_diagnostics",
]


class AppRuntime(
    TurnCommands,
    ApprovalCommands,
    ModeCommands,
    ProjectionCommands,
    AppRuntimeBase,
):
    """One configured durable runtime for a repository task.

    ``AppRuntimeBase`` owns construction and lazy execution-plane assembly;
    each command group adds one cohesive set of commands.
    """
