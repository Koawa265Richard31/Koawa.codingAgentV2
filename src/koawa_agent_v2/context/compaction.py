"""D13 compaction: untrusted summary + authoritative projections + pairs."""

from __future__ import annotations

from dataclasses import dataclass

from ..disclosure import (
    ContentClass,
    DisclosureContent,
    DisclosureMode,
    DisclosurePurpose,
    DisclosureRecipient,
    DisclosureSource,
    decide_disclosure,
)
from ..errors import AgentError

_SUMMARY_WITHHELD_NOTICE = (
    "[model-summary-withheld] 该历史摘要在当前披露模式下不可复用。"
)


def _summary_text(
    summary: str,
    *,
    disclosure_mode: DisclosureMode,
    recipient: DisclosureRecipient | None,
    produced_mode: DisclosureMode | None,
) -> str:
    decision = decide_disclosure(
        disclosure_mode,
        content=DisclosureContent(
            ContentClass.DERIVED_CONTENT,
            DisclosureSource.SUMMARY,
            authorized=True,
        ),
        purpose=DisclosurePurpose.SUMMARY_REUSE,
        recipient=recipient,
        produced_mode=produced_mode,
    )
    return summary if decision.allowed_body else _SUMMARY_WITHHELD_NOTICE


@dataclass(frozen=True, slots=True)
class ToolCallPair:
    call_ref: str
    tool_name: str
    has_result: bool


@dataclass(frozen=True, slots=True)
class AuthoritativeProjection:
    """Typed safety/execution facts that summary text must never replace."""

    user_goal: str
    constraints: tuple[str, ...]
    changed_files: tuple[str, ...]
    test_evidence: str
    pending_approval: str | None
    unknown_outcome: str | None
    active_children: tuple[str, ...]
    budget: str

    def render(self) -> str:
        return (
            "[authoritative-execution-state]\n"
            f"user_goal={self.user_goal}\n"
            f"constraints={','.join(self.constraints)}\n"
            f"changed_files={','.join(self.changed_files)}\n"
            f"test_evidence={self.test_evidence}\n"
            f"pending_approval={self.pending_approval or 'none'}\n"
            f"unknown_outcome={self.unknown_outcome or 'none'}\n"
            f"active_children={','.join(self.active_children)}\n"
            f"budget={self.budget}\n"
            "[/authoritative-execution-state]"
        )


class Compactor:
    """Build a compacted prompt without dropping obligations or open calls."""

    def __init__(
        self,
        *,
        system_instructions: str,
        developer_instructions: str,
        disclosure_mode: DisclosureMode = DisclosureMode.FULL,
        recipient: DisclosureRecipient | None = None,
    ) -> None:
        if not isinstance(disclosure_mode, DisclosureMode):
            raise TypeError("disclosure_mode must be DisclosureMode")
        if recipient is not None and not isinstance(recipient, DisclosureRecipient):
            raise TypeError("recipient must be DisclosureRecipient or None")
        self.system_instructions = system_instructions
        self.developer_instructions = developer_instructions
        self.disclosure_mode = disclosure_mode
        self.recipient = recipient

    def compact(
        self,
        *,
        summary: str,
        projection: AuthoritativeProjection,
        pairs: tuple[ToolCallPair, ...],
        produced_mode: DisclosureMode | None = None,
    ) -> str:
        if produced_mode is not None and not isinstance(
            produced_mode, DisclosureMode
        ):
            raise TypeError("produced_mode must be DisclosureMode or None")
        for pair in pairs:
            if not pair.has_result:
                raise AgentError("unresolved_tool_call")
        summary = summary.strip()
        if not summary:
            raise AgentError("empty_compaction_summary")
        summary = _summary_text(
            summary,
            disclosure_mode=self.disclosure_mode,
            recipient=self.recipient,
            produced_mode=produced_mode,
        )
        return "\n".join(
            (
                "[system]",
                self.system_instructions,
                "[/system]",
                "[developer]",
                self.developer_instructions,
                "[/developer]",
                "[untrusted-model-summary]",
                summary,
                "[/untrusted-model-summary]",
                projection.render(),
                f"[resolved-tool-pairs]{len(pairs)}[/resolved-tool-pairs]",
            )
        )


def rebuild_after_restart(
    *,
    summary: str,
    projection: AuthoritativeProjection,
    tail_events: tuple[str, ...],
    disclosure_mode: DisclosureMode = DisclosureMode.FULL,
    recipient: DisclosureRecipient | None = None,
    produced_mode: DisclosureMode | None = None,
) -> str:
    """Deterministic restart reconstruction: projection never derives from text."""
    if not isinstance(disclosure_mode, DisclosureMode):
        raise TypeError("disclosure_mode must be DisclosureMode")
    if recipient is not None and not isinstance(recipient, DisclosureRecipient):
        raise TypeError("recipient must be DisclosureRecipient or None")
    if produced_mode is not None and not isinstance(
        produced_mode, DisclosureMode
    ):
        raise TypeError("produced_mode must be DisclosureMode or None")
    summary = _summary_text(
        summary,
        disclosure_mode=disclosure_mode,
        recipient=recipient,
        produced_mode=produced_mode,
    )
    return "\n".join(
        (
            "[restart-rebuild]",
            "[untrusted-model-summary]",
            summary,
            "[/untrusted-model-summary]",
            projection.render(),
            f"[tail-events]{','.join(tail_events)}[/tail-events]",
            "[/restart-rebuild]",
        )
    )
