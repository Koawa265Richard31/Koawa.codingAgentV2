"""写回结果的持久化/截断与回执序列化辅助。"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5

from .identity import canonical_digest
from .integration import IntegrationReceiptRef
from .write_back_models import WriteBackError, WriteBackRequest

_SHA256 = re.compile(r"[0-9a-f]{64}")
_MAX_LEDGER_DIFF_BYTES = 3000
_MAX_LEDGER_RESULT_BYTES = 7600
_TRUNCATION_MARKER = "\n[seccode: applied diff truncated]\n"


def semantic_command_id(request: WriteBackRequest) -> UUID:
    return uuid5(
        NAMESPACE_URL,
        "koawa-v2:workspace-write-back:"
        f"{request.source_agent_id}:{request.run_id}:{request.patch_digest}",
    )


def bounded_applied_diff(diff: str) -> tuple[str, bool]:
    """把 per-file diff 拼接结果收敛到账本可持久化的大小，并显式标记截断。"""

    try:
        data = diff.encode("utf-8", "strict")
    except UnicodeError:
        data = diff.encode("utf-8", "replace")
    if len(data) <= _MAX_LEDGER_DIFF_BYTES:
        return diff, False
    prefix = data[:_MAX_LEDGER_DIFF_BYTES].decode("utf-8", "ignore")
    return prefix + _TRUNCATION_MARKER, True


def fit_ledger_result(document: dict[str, Any]) -> dict[str, Any]:
    """按效果账本同一 JSON 编码精确收缩 ``applied_diff``，保证结果可入账。"""

    def encoded_size(candidate: dict[str, Any]) -> int:
        return len(json.dumps(
            candidate, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8"))

    if encoded_size(document) <= _MAX_LEDGER_RESULT_BYTES:
        return document
    raw_diff = str(document.get("applied_diff", ""))
    if raw_diff.endswith(_TRUNCATION_MARKER):
        raw_diff = raw_diff[: -len(_TRUNCATION_MARKER)]
    data = raw_diff.encode("utf-8", "replace")
    best: dict[str, Any] | None = None
    low, high = 0, len(data)
    while low <= high:
        middle = (low + high) // 2
        candidate = {
            **document,
            "applied_diff": data[:middle].decode("utf-8", "ignore") + _TRUNCATION_MARKER,
            "diff_truncated": True,
        }
        if encoded_size(candidate) <= _MAX_LEDGER_RESULT_BYTES:
            best = candidate
            low = middle + 1
        else:
            high = middle - 1
    if best is not None:
        return best
    return {**document, "applied_diff": "", "diff_truncated": True}


def receipt_document(receipt: IntegrationReceiptRef) -> dict[str, object]:
    """JSON-safe durable copy of a test receipt reference."""
    return {
        "receipt_id": str(receipt.receipt_id),
        "stream_version": int(receipt.stream_version),
        "event_id": str(receipt.event_id),
        "receipt_digest": receipt.receipt_digest,
    }


def receipt_from_document(value: object) -> IntegrationReceiptRef:
    """Rebuild the originally recorded receipt from flat result keys."""

    if not isinstance(value, Mapping):
        raise WriteBackError("write_back_effect_state_invalid")
    receipt_id = value.get("test_receipt_id")
    raw_version = value.get("test_receipt_stream_version")
    event_id = value.get("test_receipt_event_id")
    receipt_digest = value.get("test_receipt_digest")
    if (
        receipt_id is None
        and raw_version is None
        and event_id is None
        and receipt_digest is None
    ):
        nested = value.get("test_receipt")
        if not isinstance(nested, Mapping):
            raise WriteBackError("write_back_effect_state_invalid")
        receipt_id = nested.get("receipt_id")
        raw_version = nested.get("stream_version")
        event_id = nested.get("event_id")
        receipt_digest = nested.get("receipt_digest")
    if (
        type(raw_version) is not int
        or raw_version < 0
        or not isinstance(receipt_id, str)
        or not isinstance(event_id, str)
        or not isinstance(receipt_digest, str)
        or _SHA256.fullmatch(receipt_digest) is None
    ):
        raise WriteBackError("write_back_effect_state_invalid")
    try:
        return IntegrationReceiptRef(
            UUID(receipt_id), raw_version, UUID(event_id), receipt_digest,
        )
    except (TypeError, ValueError):
        raise WriteBackError("write_back_effect_state_invalid") from None


__all__ = [
    "bounded_applied_diff",
    "canonical_digest",
    "fit_ledger_result",
    "receipt_document",
    "receipt_from_document",
    "semantic_command_id",
]
