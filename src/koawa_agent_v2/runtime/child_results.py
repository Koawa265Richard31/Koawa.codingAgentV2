"""#51 durable child-turn handover result (patch + test evidence).

A coding child's patch and test evidence are derived from its isolated copy
and only exist in memory when the child finishes.  The parent Turn may crash
after the child result was written to the mailbox but before the parent tool
result was committed; replaying the dispatch call must hand the same patch
and evidence back without re-running the child.

The result is persisted as one typed event on
``delegation-result-<turn_id>`` guarded by the exact stream head version.
Only bounded JSON documents are stored (the patch document, preview/conflicts
and the same test-evidence document the tool already hands to the parent).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Mapping
from uuid import NAMESPACE_URL, UUID, uuid5

from ..agents.events import (
    MAX_CAS_RETRIES,
    _correlation,
    _event,
    _fingerprint,
    _read_all,
    _read_receipt,
)
from ..agents.graph import AgentError
from ..control.event_store import (
    IdempotencyConflict,
    StreamId,
    StreamWrite,
    WrongExpectedVersion,
)
from .child_workspace import ChildPatch

_logger = logging.getLogger(__name__)

CHILD_RESULT_STREAM_CATEGORY = "delegation-result"
CHILD_RESULT_EVENT = "delegation.child-result-recorded.v1"


def result_stream_id(turn_id: UUID) -> StreamId:
    return StreamId(CHILD_RESULT_STREAM_CATEGORY, turn_id)


@dataclass(frozen=True, slots=True)
class RecordedChildResult:
    """Plain-JSON round-trip of a child's handover result."""

    final_text: str | None
    status: str | None
    patch: ChildPatch | None = None
    patch_error: str | None = None
    tests_document: dict[str, Any] | None = None
    child_agent_id: str | None = None
    message_id: str | None = None
    error_code: str | None = None


def _thaw(value: Any) -> Any:
    """Convert frozen stored-event containers to plain JSON Python values."""

    if isinstance(value, Mapping):
        return {str(key): _thaw(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_thaw(item) for item in value]
    return value


def _patch_document(patch: ChildPatch) -> dict[str, Any]:
    return {
        "document": _thaw(patch.document),
        "patch_json": patch.patch_json,
        "patch_sha256": patch.patch_sha256,
        "changed_files": list(patch.changed_files),
        "preview": _thaw(patch.preview),
        "conflicts": _thaw(patch.conflicts),
    }


def _tests_document(tests: Any) -> dict[str, Any] | None:
    if tests is None:
        return None
    to_document = getattr(tests, "to_document", None)
    if not callable(to_document):
        return None
    return _thaw(to_document())


def record_child_result(
    event_store,
    *,
    turn_id: UUID,
    child_agent_id: UUID,
    message_id: UUID,
    result: Any,
) -> RecordedChildResult | None:
    """Persist one child result; returns None when persistence fails softly.

    Callers treat this as best-effort durability: the child Turn itself keeps
    running even if the handover cache cannot be written, but a replay after
    that failure will only see the mailbox summary.
    """

    if event_store is None:
        return None
    payload = {
        "turn_id": str(turn_id),
        "child_agent_id": str(child_agent_id),
        "message_id": str(message_id),
        "status": getattr(result, "status", None),
        "final_text": getattr(result, "final_text", None),
        "patch": (
            None if getattr(result, "patch", None) is None
            else _patch_document(result.patch)
        ),
        "patch_error": getattr(result, "patch_error", None),
        "tests": _tests_document(getattr(result, "tests", None)),
        "error_code": getattr(result, "error_code", None),
    }
    command_id = uuid5(
        NAMESPACE_URL, "koawa-v2:delegation-result:" + str(turn_id),
    )
    fingerprint = _fingerprint(payload)
    stream = result_stream_id(turn_id)
    for _ in range(MAX_CAS_RETRIES):
        events = _read_all(event_store, stream)
        receipt = _read_receipt(event_store, command_id, fingerprint)
        if receipt is not None:
            return load_child_result(event_store, turn_id=turn_id)
        try:
            event = _event(
                command_id,
                "child-result-recorded",
                CHILD_RESULT_EVENT,
                payload,
                occurred_at=event_store.database_time(),
                correlation_id=_correlation(command_id),
                turn_id=turn_id,
            )
            event_store.append_batch(
                (
                    StreamWrite(
                        stream,
                        events[-1].stream_version if events else -1,
                        (event,),
                    ),
                ),
                idempotency_key=command_id,
                request_fingerprint=fingerprint,
            )
        except WrongExpectedVersion:
            continue
        except IdempotencyConflict:
            return load_child_result(event_store, turn_id=turn_id)
        return load_child_result(event_store, turn_id=turn_id)
    _logger.warning(
        "delegation child result stream conflict for %s", turn_id,
    )
    return None


def load_child_result(
    event_store, *, turn_id: UUID,
) -> RecordedChildResult | None:
    """Replay the durable child handover result, if one was recorded."""

    if event_store is None:
        return None
    events = _read_all(event_store, result_stream_id(turn_id))
    if not events:
        return None
    payload = _thaw(events[-1].payload)
    if (
        payload.get("turn_id") != str(turn_id)
        or not isinstance(payload.get("status"), (str, type(None)))
    ):
        raise AgentError("corrupt_delegation_result_stream")
    patch_document = payload.get("patch")
    patch = None
    if patch_document is not None:
        if not isinstance(patch_document, Mapping):
            raise AgentError("corrupt_delegation_result_stream")
        patch = ChildPatch(
            document=patch_document.get("document"),
            patch_json=patch_document.get("patch_json", ""),
            patch_sha256=patch_document.get("patch_sha256", ""),
            changed_files=tuple(patch_document.get("changed_files", ())),
            preview=patch_document.get("preview", {}),
            conflicts=tuple(patch_document.get("conflicts", ())),
        )
    tests_document = payload.get("tests")
    if tests_document is not None and not isinstance(tests_document, Mapping):
        raise AgentError("corrupt_delegation_result_stream")
    return RecordedChildResult(
        final_text=payload.get("final_text"),
        status=payload.get("status"),
        patch=patch,
        patch_error=payload.get("patch_error"),
        tests_document=(
            None if tests_document is None else dict(tests_document)
        ),
        child_agent_id=payload.get("child_agent_id"),
        message_id=payload.get("message_id"),
        error_code=payload.get("error_code"),
    )


__all__ = [
    "CHILD_RESULT_EVENT",
    "CHILD_RESULT_STREAM_CATEGORY",
    "RecordedChildResult",
    "load_child_result",
    "record_child_result",
    "result_stream_id",
]
