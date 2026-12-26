"""P0 应用层基座：命令结果、激活门与运行时构造。

命令组按职责拆到 ``runtime.app_*`` 子模块，``runtime.app`` 只做组合与稳定
名字再导出。档位语义全部经 ``runtime.modes.facade`` 的中性接口。
"""

from __future__ import annotations

import json
import sys
import traceback
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Mapping

from ..mcp.activation import ActivationView
from .assembly import (
    ActivationPending,
    AssembledRuntime,
    ControlPlaneRuntime,
    RuntimeAssemblyError,
    assemble_control_plane,
    assemble_execution_plane,
    preflight_execution_activation,
)
from .config import RuntimeConfig, load_runtime_config

EventSink = Callable[[object], None]


@dataclass(frozen=True, slots=True)
class CommandOutcome:
    ok: bool
    code: str
    payload: Mapping[str, Any]

    def to_json(self) -> str:
        return json.dumps(
            {"ok": self.ok, "code": self.code, "payload": dict(self.payload)},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )


class _ActivationPendingError(Exception):
    # Preflight found durable mcp_process_start ASKs; no Turn was created.

    def __init__(self, plan: ActivationPending) -> None:
        self.plan = plan
        super().__init__("mcp_process_activation_pending")


class AppRuntimeBase:
    # One configured durable runtime for a repository task.
    # I6 §8.5/§8.9: construction assembles only the CONTROL plane (no model
    # client, no MCP spawn).  run / chat / resume preflight activation first;
    # a pending host_trusted grant returns a bounded request_id and creates
    # no Turn.  status / doctor / approvals / approve / deny / cancel run
    # from the control plane only and never spawn the execution plane.

    def __init__(
        self,
        config: RuntimeConfig,
        *,
        model_client: object | None = None,
        api_key: str | None = None,
        reasoning_sink: Callable[[str], None] | None = None,
        config_base_dir: str | Path | None = None,
        launcher_builder=None,
    ) -> None:
        self.config = config
        self.assembled: ControlPlaneRuntime = assemble_control_plane(
            config,
            config_base_dir=(
                None if config_base_dir is None else Path(config_base_dir)
            ),
        )
        self._model_client = model_client
        self._api_key = api_key
        self._reasoning_sink = reasoning_sink
        self._launcher_builder = launcher_builder
        self._execution_plane: AssembledRuntime | None = None
        # Turns started through chat() resume without the D5 completion gate.
        self._chat_turn_ids: set = set()
        # WP-D/R1: per-turn result-projection publication status, exposed on
        # every turn outcome so a pending/failed projection is observable
        # instead of swallowed.
        self._projection_publications: dict = {}

    def _ensure_execution_plane(self) -> AssembledRuntime:
        # Preflight activation, then lazily assemble the execution plane.
        # Raises _ActivationPendingError BEFORE any Turn/Thread creation
        # when a host_trusted grant is pending (doc §8.5).
        if self._execution_plane is not None:
            return self._execution_plane
        plan = preflight_execution_activation(
            self.assembled, command_context="run",
        )
        if isinstance(plan, ActivationPending):
            raise _ActivationPendingError(plan)
        execution = assemble_execution_plane(
            self.assembled,
            plan,
            model_client=self._model_client,
            api_key=self._api_key,
            reasoning_sink=self._reasoning_sink,
            launcher_builder=self._launcher_builder,
            # RT-1: optional trusted control-exercise tool registrars
            # (e.g. the frozen loopback egress probe), set by the operator
            # bridge before the first execution-plane build.
            post_build_registrars=tuple(
                getattr(self, "_post_build_registrars", ()) or ()
            ),
        )
        self._execution_plane = execution
        self._on_execution_plane_assembled(execution)
        return execution

    def _on_execution_plane_assembled(self, execution: AssembledRuntime) -> None:
        """Hook for command groups to wire assembly-level executors."""

        return None

    def _mode_facade(self, unavailable_code: str) -> object:
        execution = self._ensure_execution_plane()
        facade = getattr(execution, "mode_facade", None)
        if facade is None:
            raise RuntimeAssemblyError(unavailable_code)
        return facade

    @staticmethod
    def _command_outcome(outcome: object) -> CommandOutcome:
        return CommandOutcome(
            outcome.ok, outcome.code, outcome.document,
        )

    @classmethod
    def from_config_file(
        cls,
        path: str | Path,
        *,
        repo_override: str | Path | None = None,
        mode: object | None = None,
        model_client: object | None = None,
        api_key: str | None = None,
        reasoning_sink: Callable[[str], None] | None = None,
        launcher_builder=None,
    ) -> "AppRuntimeBase":
        config = load_runtime_config(path)
        if repo_override is not None:
            config = replace(
                config,
                repo=Path(repo_override).expanduser().resolve(),
            )
        if mode is not None:
            config = config.with_mode(mode)
        return cls(
            config,
            model_client=model_client,
            api_key=api_key,
            reasoning_sink=reasoning_sink,
            config_base_dir=Path(path).parent,
            launcher_builder=launcher_builder,
        )

    def close(self) -> None:
        self.assembled.close()

    def __enter__(self) -> "AppRuntimeBase":
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.close()


def _failure(exc: BaseException) -> CommandOutcome:
    if getattr(exc, "code", None) is None:
        traceback.print_exception(
            type(exc), exc, exc.__traceback__, file=sys.stderr,
        )
    return CommandOutcome(False, getattr(exc, "code", "runtime_error"), {})


def _activation_pending_outcome(
    exc: _ActivationPendingError,
) -> CommandOutcome:
    """单一形状的“执行面激活待审批”命令结果。"""
    return CommandOutcome(
        False,
        "mcp_process_activation_pending",
        _activation_pending_payload(exc.plan),
    )


def _check(ok: bool, value: Any) -> dict[str, Any]:
    return {"ok": bool(ok), "value": "" if value is None else str(value)}


def _trace_diagnostics(trace_sink: object) -> dict[str, Any]:
    """Return explicitly process-local trace health without probing storage."""

    read = getattr(trace_sink, "diagnostics", None)
    if not callable(read):
        return {
            "scope": "process_local",
            "dropped_since_start": 0,
            "last_error_code": None,
            "last_failure_at": None,
        }
    diagnostic = read()
    failure_at = getattr(diagnostic, "last_failure_at", None)
    return {
        "scope": "process_local",
        "dropped_since_start": int(
            getattr(diagnostic, "dropped_since_start", 0),
        ),
        "last_error_code": getattr(diagnostic, "last_error_code", None),
        "last_failure_at": (
            None if failure_at is None else failure_at.isoformat()
        ),
    }


def _activation_document(view: ActivationView) -> dict[str, Any]:
    return {
        "kind": "mcp_process_start",
        "request_id": view.request_id_str,
        "server_id": view.server_id,
        "status": view.status,
        "execution_profile": view.execution_profile,
        "launch_identity_digest": view.launch_identity_digest,
        "principal_id": view.principal_id,
        "capability_scope": [view.scope],
        "expires_at": (
            None if view.expires_at is None else view.expires_at.isoformat()
        ),
        "version": view.version,
    }


def _activation_pending_payload(plan: ActivationPending) -> dict[str, Any]:
    return {
        "requests": [
            _activation_document(view) for view in plan.requests.values()
        ],
        "hint": (
            "approve the listed mcp_process_start request, then re-issue the "
            "same run command; approval alone never auto-resumes the task",
        ),
    }


def _turn_document_from_state(turn) -> dict[str, Any]:
    return {
        "turn_id": str(turn.turn_id),
        "thread_id": str(turn.thread_id),
        "status": turn.status.value,
        # TurnState.outcome persists the worker final_text on completion.
        "final_text": turn.outcome,
        "error": turn.error,
        "disclosure_mode": (
            None if turn.disclosure_mode is None else turn.disclosure_mode.value
        ),
        **(
            {}
            if turn.recipient is None
            else {"recipient": turn.recipient.to_document()}
        ),
    }
