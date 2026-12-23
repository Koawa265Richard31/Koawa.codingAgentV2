"""P0 应用层：档位命令（交付、读取扩围、MCP 扩围）。

全部决定都经 ``runtime.modes.facade`` 落定并应用；本模块只做 UUID/参数
传递、把中性 :class:`ModeOutcome` 转成 :class:`CommandOutcome`。
"""

from __future__ import annotations

from ..errors import AgentError
from .app_base import (
    CommandOutcome,
    _ActivationPendingError,
    _activation_pending_outcome,
    _failure,
)
from .assembly import RuntimeAssemblyError
from .config import RuntimeConfigError


class ModeCommands:
    """prepare-delivery / request-expansion / resolve-*-expansion。"""

    def prepare_delivery(
        self,
        *,
        integration_receipt_ref: str,
        test_passed: bool = False,
    ) -> CommandOutcome:
        """Prepare a delivery request and persist its pending approval."""
        try:
            if not getattr(self.assembled, "sandbox_write_enabled", False):
                raise RuntimeAssemblyError("sandbox_write_mode_required")
            facade = self._mode_facade("sandbox_write_mode_required")
            outcome = facade.prepare_delivery(
                integration_receipt_ref=integration_receipt_ref,
                test_passed=test_passed,
            )
            return self._command_outcome(outcome)
        except _ActivationPendingError as exc:
            return _activation_pending_outcome(exc)
        except (RuntimeConfigError, RuntimeAssemblyError, AgentError) as exc:
            return _failure(exc)
        except Exception as exc:
            if getattr(exc, "code", None) is None:
                raise
            return _failure(exc)

    def request_read_expansion(
        self,
        path: str,
        *,
        kind: str = "file",
        purpose: str = "approval requested",
    ) -> CommandOutcome:
        """Persist (idempotently) one pending read-expansion approval.

        Nothing is read and no authority changes until the durable approval is
        resolved through :meth:`resolve_approval`.
        """
        try:
            if not getattr(
                self.assembled, "read_expansion_supported", False,
            ):
                raise RuntimeAssemblyError("read_expansion_unavailable")
            facade = self._mode_facade("read_expansion_unavailable")
            outcome = facade.request_expansion(path, kind, purpose)
            return self._command_outcome(outcome)
        except _ActivationPendingError as exc:
            return _activation_pending_outcome(exc)
        except (RuntimeConfigError, RuntimeAssemblyError, AgentError) as exc:
            return _failure(exc)
        except Exception as exc:
            if getattr(exc, "code", None) is None:
                raise
            return _failure(exc)

    def resolve_read_expansion(
        self,
        path: str,
        *,
        kind: str = "file",
        purpose: str = "approval requested",
        approved: bool = False,
        expected_version: int | None = None,
    ) -> CommandOutcome:
        """Resolve a read expansion through the durable approval record.

        The operator decision is persisted by ``ApprovalService`` first; only
        the resulting typed decision is applied to the live session.
        """
        try:
            if not getattr(
                self.assembled, "read_expansion_supported", False,
            ):
                raise RuntimeAssemblyError("read_expansion_unavailable")
            facade = self._mode_facade("read_expansion_unavailable")
            outcome = facade.resolve_expansion(
                path,
                kind,
                purpose,
                granted=approved,
                expected_version=expected_version,
            )
            return self._command_outcome(outcome)
        except _ActivationPendingError as exc:
            return _activation_pending_outcome(exc)
        except (RuntimeConfigError, RuntimeAssemblyError, AgentError) as exc:
            return _failure(exc)
        except Exception as exc:
            if getattr(exc, "code", None) is None:
                raise
            return _failure(exc)

    def resolve_mcp_expansion(
        self,
        *,
        server_id: str,
        destinations: tuple[str, ...] = (),
        operations: tuple[str, ...] = (),
        data_kinds: tuple[str, ...] = (),
        approved: bool = False,
        expected_version: int | None = None,
    ) -> CommandOutcome:
        """Resolve an MCP authorization expansion through the durable record."""
        try:
            if not getattr(self.assembled, "user_trust_enabled", False):
                raise RuntimeAssemblyError("user_trust_mode_required")
            facade = self._mode_facade("user_trust_mode_required")
            outcome = facade.resolve_mcp_expansion(
                server_id=server_id,
                destinations=destinations,
                operations=operations,
                data_kinds=data_kinds,
                granted=approved,
                expected_version=expected_version,
            )
            return self._command_outcome(outcome)
        except _ActivationPendingError as exc:
            return _activation_pending_outcome(exc)
        except (RuntimeConfigError, RuntimeAssemblyError, AgentError) as exc:
            return _failure(exc)
        except Exception as exc:
            if getattr(exc, "code", None) is None:
                raise
            return _failure(exc)
