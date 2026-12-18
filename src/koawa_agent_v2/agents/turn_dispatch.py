"""Delegation dispatch: fix the sender from the parent's durable Turn.

The Runtime calls :meth:`TaskDispatcher.dispatch` from inside a running parent
Turn.  The caller names the child and supplies an opaque intent reference; it
cannot supply the sender identity, scopes or a principal.  The sender is always
the parent recorded in the control plane, and the command is refused unless:

* the parent is ``RUNNING`` and has a current run (and ``parent_run_id``, when
  supplied, matches that run);
* the target is a direct child of that parent (``parent_agent_id`` matches);
* the target is not in a terminal state;
* the child's ``scopes`` are still a subset of the parent's ``scopes`` and,
  when the parent declared a non-empty ``change_scope``, the child's
  ``change_scope`` is a path-allowlist subset of it (directory prefix, exact
  path, or filename prefix).  An empty child scope means "unrestricted" and is
  rejected by a restricted parent;
* under the same rule, the child's ``tool_scope`` (the tools its Turns may
  use) is a subset of the parent's ``tool_scope``.

``body_ref`` is an opaque intent reference.  It is never parsed here, and any
authorization claim inside the referenced body is not an input to this module:
the only authority facts are the durable ``AgentRecord`` projection and the
control plane's mailbox command.  Text claiming broader authority cannot change
the child's stored scopes/principal and is never copied into a message field
beyond the reference itself.

The whole effect of a dispatch is one ``TASK`` message queued through the
existing :meth:`AgentControlPlane.send_message`; no attempt is started, no
message is delivered and no provider is executed.  Retrying with the same
``(child, idempotency_key)`` while the child is still dispatchable reuses the
mailbox dedupe in ``agents/message_service.py`` and yields the same
``MessageRecord``.
"""

from __future__ import annotations

from uuid import UUID

from .control import AgentControlPlane
from .graph import (
    AgentError,
    AgentRecord,
    AgentState,
    TERMINAL_AGENT_STATES,
    tool_scope_within,
)
from .messages import MessageKind, MessageRecord


class TaskDispatcher:
    """Queue one ``TASK`` from a live parent Turn to a direct child agent."""

    def __init__(self, control: AgentControlPlane) -> None:
        if not callable(getattr(control, "send_message", None)):
            raise TypeError("control must implement send_message")
        graph = getattr(control, "graph", None)
        if graph is None or not callable(getattr(graph, "load", None)):
            raise TypeError("control.graph must implement load")
        self._control = control

    def dispatch(
        self,
        *,
        parent_agent_id: UUID,
        child_agent_id: UUID,
        body_ref: str,
        idempotency_key: str,
        parent_run_id: UUID | None = None,
    ) -> MessageRecord:
        """Queue a ``TASK`` for ``child_agent_id`` and return its record.

        Keyword parameters are fixed: the sender, scopes and principal are
        read from the durable parent record, never from the caller or from the
        referenced body.
        """

        if not isinstance(body_ref, str) or not body_ref:
            # Same stable code the mailbox command uses; the dispatcher only
            # accepts a non-empty opaque reference.
            raise AgentError("invalid_message_body_ref")
        parent = self._require_running_parent(parent_agent_id, parent_run_id)
        child = self._require_direct_child(parent, child_agent_id)
        if child.state in TERMINAL_AGENT_STATES:
            raise AgentError("message_target_terminal")
        self._require_child_within_parent_authority(parent, child)
        return self._control.send_message(
            child.agent_id,
            from_agent_id=parent.agent_id,
            kind=MessageKind.TASK,
            body_ref=body_ref,
            idempotency_key=idempotency_key,
        )

    def _require_running_parent(
        self, parent_agent_id: UUID, parent_run_id: UUID | None
    ) -> AgentRecord:
        parent = self._control.graph.load(parent_agent_id)
        if (
            parent is None
            or parent.state is not AgentState.RUNNING
            or parent.run_id is None
        ):
            raise AgentError("parent_agent_not_active")
        if parent_run_id is not None and parent_run_id != parent.run_id:
            raise AgentError("parent_run_fenced")
        return parent

    def _require_direct_child(
        self, parent: AgentRecord, child_agent_id: UUID
    ) -> AgentRecord:
        child = self._control.graph.load(child_agent_id)
        if child is None or child.parent_agent_id != parent.agent_id:
            raise AgentError("dispatch_child_not_direct")
        return child

    def _require_child_within_parent_authority(
        self, parent: AgentRecord, child: AgentRecord
    ) -> None:
        # Re-check at dispatch time instead of trusting the spawn-time check:
        # authority is compared against the current durable projections.
        if not set(child.scopes).issubset(set(parent.scopes)):
            raise AgentError("child_scope_escalation")
        if not _change_scope_within(child.change_scope, parent.change_scope):
            raise AgentError("child_scope_escalation")
        if not tool_scope_within(child.tool_scope, parent.tool_scope):
            raise AgentError("child_scope_escalation")


def _change_scope_within(
    child_scope: tuple[str, ...], parent_scope: tuple[str, ...]
) -> bool:
    """Whether every path the child may change is also allowed by the parent.

    ``change_scope`` entries follow the same three-segment semantics as
    :func:`koawa_agent_v2.workspace.merge.path_in_scope`:

    * a trailing ``/`` allows the directory subtree;
    * a pattern containing ``/`` is one exact path;
    * a bare token matches a filename prefix.

    An empty parent scope is unrestricted and covers any child.  An empty
    child scope is itself unrestricted, so a restricted parent may not
    delegate it (``control.authorize_merge`` would otherwise skip the path
    gate entirely).
    """
    from ..workspace.merge import path_in_scope

    if not isinstance(parent_scope, tuple) or not isinstance(child_scope, tuple):
        return False
    if not parent_scope:
        return True
    if not child_scope:
        return False
    for pattern in child_scope:
        if not isinstance(pattern, str) or not pattern:
            return False
        if pattern.endswith("/"):
            folded = pattern.casefold()
            if not any(
                isinstance(parent, str)
                and parent.endswith("/")
                and (
                    folded == parent.casefold()
                    or folded.startswith(parent.casefold())
                )
                for parent in parent_scope
            ):
                return False
        elif not path_in_scope(pattern, parent_scope):
            return False
    return True


__all__ = ["TaskDispatcher"]
