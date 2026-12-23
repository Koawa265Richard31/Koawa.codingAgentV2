"""#42 恢复的证据核验与共享小工具。

``_verify`` 只把注入的 verifier 适配成统一调用；证据状态归一为
``completed``/``failed``/``unknown``/``None``。本模块不执行子 Turn。
"""

from __future__ import annotations

from uuid import UUID

from .messages import MessageKind, MessageRecord, MessageStatus


def _verify(
    verifier,
    agent_id: UUID,
    message: MessageRecord,
    turn_id: UUID,
):
    """调用注入的 OutcomeVerifier；未注入时返回 ``None``（无法核实）。"""
    if verifier is None:
        return None
    return verifier.verify(
        agent_id=agent_id,
        message_id=message.message_id,
        delivery_attempt=message.delivery_attempt,
        turn_id=turn_id,
    )


def _evidence_status(evidence) -> str | None:
    if evidence is None:
        return None
    status = getattr(evidence, "status", None)
    if status in ("completed", "failed", "unknown", None):
        return status
    return "unknown"


def _child_result_ready(messages) -> bool:
    """True when at least one child RESULT is queued/settled for this agent."""

    return any(
        message.kind is MessageKind.RESULT
        and message.status
        in (
            MessageStatus.QUEUED,
            MessageStatus.RESULT_RECORDED,
            MessageStatus.ACKED,
        )
        for message in messages
    )


def _dedupe(values):
    seen = set()
    ordered = []
    for value in values:
        if value in seen:
            continue
        seen.add(value)
        ordered.append(value)
    return ordered
