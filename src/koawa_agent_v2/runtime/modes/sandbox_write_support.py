"""sandbox_write 模式的稳定错误码、常量与纯校验/工具函数（最底层）。

拆分后本模块是 ``sandbox_write`` 家族的唯一叶子：策略层
(:mod:`~koawa_agent_v2.runtime.modes.sandbox_write`) 与 lane 交付适配层
(:mod:`~koawa_agent_v2.runtime.modes.sandbox_write_lane`) 都从这里取错误码、
错误类型与校验函数，本模块不反向 import 它们，因此不存在循环导入。

这里只放与具体 lane 无关的东西：稳定错误码、请求文档字段契约、路径/宿主
泄漏校验、JSON 安全化与候选属性读取。交付计划、交付锁与快照仍只由
:mod:`koawa_agent_v2.workspace.sandbox_delivery` /
:mod:`koawa_agent_v2.workspace.sandbox_write` 实现，本模块不复制。
"""

from __future__ import annotations

import dataclasses
import json
import math
import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

_STABLE_CODE = re.compile(r"[a-z][a-z0-9_]{0,95}\Z")
_HEX64 = re.compile(r"[0-9a-f]{64}\Z")

_MODE = "sandbox_write"
_KIND = "workspace_delivery"

#: 请求文档的常量状态；不是审批生命周期，不得据此判断决定结果。
_REQUEST_STATUS = "pending"
_STATUS_DENIED = "denied"
_STATUS_APPLIED = "applied"

_PAYLOAD_KEYS = (
    "kind",
    "request_id",
    "version",
    "status",
    "workspace_ref",
    "base_snapshot_ref",
    "diff",
    "patch_digest",
    "integration_receipt_ref",
)

#: 交付 payload 的稳定错误码（模式层）。
_MODE_REQUIRED = "sandbox_write_mode_required"
_HOST_WRITE_FORBIDDEN = "sandbox_write_host_write_forbidden"
_MCP_FORBIDDEN = "sandbox_write_mcp_forbidden"
_TESTS_NOT_PASSED = "sandbox_write_tests_not_passed"
_NO_CHANGES = "sandbox_write_no_changes"
_NOT_PREPARED = "sandbox_write_delivery_not_prepared"
_VERSION_MISMATCH = "sandbox_write_delivery_version_mismatch"
_CLEANUP_FAILED = "sandbox_write_workspace_cleanup_failed"
_MODE_DISCARDED = "sandbox_write_mode_discarded"

#: 交付校验的稳定错误码；与交付门同名，调用方只需认一个码。
_RECEIPT_REQUIRED = "workspace_delivery_receipt_required"

#: 模式自身的输入/契约错误码（下层错误码优先，这里只覆盖模式边界）。
_HOST_ROOT_INVALID = "sandbox_write_host_root_invalid"
_READ_SCOPE_REQUIRED = "sandbox_write_read_scope_required"
_BINDING_ROOT_MISMATCH = "sandbox_write_binding_root_mismatch"
_BINDING_INVALID = "sandbox_write_binding_invalid"
_DECISION_INVALID = "sandbox_write_delivery_decision_invalid"
_CONTRACT_INVALID = "sandbox_write_contract_invalid"
_HOST_PATH_LEAKED = "sandbox_write_host_path_leaked"

#: 交付门用来表达「候选与基线无差异」的码，统一收敛到模式码。
_NO_CHANGE_CODES = frozenset(
    {
        "workspace_delivery_empty",
        "workspace_delivery_no_changes",
        "workspace_delivery_empty_diff",
        "workspace_delivery_no_diff",
    }
)

#: 短于该长度的宿主根无法可靠地区分「路径泄漏」与普通文本。
_MIN_LEAK_NEEDLE = 8


class SandboxWriteModeError(RuntimeError):
    """稳定、内容无关的 sandbox_write 模式错误；正文只含错误码。"""

    def __init__(self, code: str) -> None:
        if not isinstance(code, str) or not _STABLE_CODE.fullmatch(code):
            raise ValueError("invalid sandbox write mode error code")
        self.code = code
        super().__init__(code)

    def __str__(self) -> str:
        return self.code


def _mode_name(value: object | None) -> str:
    if value is None:
        return _MODE
    raw = getattr(value, "value", value)
    return raw if isinstance(raw, str) else ""


def _lower_code(error: object) -> str:
    code = getattr(error, "code", None)
    return (
        code
        if isinstance(code, str) and _STABLE_CODE.fullmatch(code)
        else _CONTRACT_INVALID
    )


def _existing_directory(value: object, code: str) -> Path:
    try:
        path = Path(os.fspath(value))
    except (TypeError, ValueError):
        raise SandboxWriteModeError(code) from None
    try:
        resolved = path.resolve(strict=True)
    except (OSError, RuntimeError):
        raise SandboxWriteModeError(code) from None
    if not resolved.is_dir():
        raise SandboxWriteModeError(code)
    return resolved


def _resolved_path(value: object, code: str) -> Path:
    """解析绑定目标；不要求存在，但必须能规范化成绝对路径。"""

    try:
        path = Path(os.fspath(value))
    except (TypeError, ValueError):
        raise SandboxWriteModeError(code) from None
    try:
        return path.resolve(strict=False)
    except (OSError, RuntimeError):
        raise SandboxWriteModeError(code) from None


def _require_receipt(value: object) -> str:
    """交付回执必须是字符串引用；缺失、空串或非字符串一律不可准备。"""

    if not isinstance(value, str) or not value.strip():
        raise SandboxWriteModeError(_RECEIPT_REQUIRED)
    return value


def _identity(value: object) -> str:
    text = value if isinstance(value, str) else str(value)
    text = text.strip()
    if not text:
        raise SandboxWriteModeError(_CONTRACT_INVALID)
    return text


def _normalise_payload(request: object, *, version: int) -> dict[str, Any]:
    """把交付门的请求收敛到恰好 9 个字段；version/status 由本模式决定。"""

    supplier = getattr(request, "as_payload", None)
    if not callable(supplier):
        raise SandboxWriteModeError(_CONTRACT_INVALID)
    try:
        raw = supplier()
    except Exception as error:
        raise SandboxWriteModeError(_CONTRACT_INVALID) from error
    if not isinstance(raw, Mapping):
        raise SandboxWriteModeError(_CONTRACT_INVALID)
    if any(key not in raw for key in _PAYLOAD_KEYS):
        raise SandboxWriteModeError(_CONTRACT_INVALID)
    payload = {key: _json_safe(raw[key]) for key in _PAYLOAD_KEYS}
    if payload["kind"] != _KIND:
        raise SandboxWriteModeError(_CONTRACT_INVALID)
    payload["request_id"] = _identity(raw["request_id"])
    digest = payload["patch_digest"]
    if not isinstance(digest, str) or not _HEX64.fullmatch(digest):
        raise SandboxWriteModeError(_CONTRACT_INVALID)
    if not isinstance(payload["diff"], str):
        raise SandboxWriteModeError(_CONTRACT_INVALID)
    payload["version"] = version
    payload["status"] = _REQUEST_STATUS
    return payload


def _content_key(payload: Mapping[str, Any]) -> str:
    """待审批内容的幂等键；不是 P0-5 的持久化身份/快照摘要。

    这里保留既有的 ``ensure_ascii=True`` 编码以冻结行为，不参与
    :mod:`workspace.identity` 的摘要迁移。
    """

    document = {
        "base_snapshot_ref": payload["base_snapshot_ref"],
        "patch_digest": payload["patch_digest"],
    }
    return json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _candidate_root(workspace: object) -> str | os.PathLike[str]:
    for name in ("candidate_root", "_candidate_root"):
        value = getattr(workspace, name, None)
        if value is not None:
            return value
    raise SandboxWriteModeError(_CONTRACT_INVALID)


def _workspace_refs(workspace: object) -> tuple[object, object, object]:
    candidate = _candidate_of(workspace)
    workspace_ref = _first_value(workspace, candidate, "workspace_ref")
    base_snapshot_ref = _first_value(workspace, candidate, "base_snapshot_ref")
    start_ref = _first_value(candidate, workspace, "baseline_ref")
    if workspace_ref is None or base_snapshot_ref is None or start_ref is None:
        raise SandboxWriteModeError(_CONTRACT_INVALID)
    return workspace_ref, base_snapshot_ref, start_ref


def _candidate_of(workspace: object) -> object:
    for name in ("candidate", "_candidate"):
        value = getattr(workspace, name, None)
        if value is not None:
            return value
    return workspace


def _first_value(subject: object, fallback: object | None, name: str) -> object | None:
    for holder in (subject, fallback):
        if holder is None:
            continue
        for attribute in (name, f"_{name}"):
            value = getattr(holder, attribute, None)
            if value is not None:
                return value
    return None


def _json_safe(value: object) -> object:
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else repr(value)
    if isinstance(value, Mapping):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return sorted((_json_safe(item) for item in value), key=repr)
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return _json_safe(dataclasses.asdict(value))
    return str(value)


def _portable_path(value: object) -> str | None:
    try:
        text = os.fspath(value)
    except TypeError:
        return None
    if not isinstance(text, str) or not text:
        return None
    return _portable(text)


def _portable(text: str) -> str:
    return os.path.normcase(text).replace("\\", "/")


def _reject_host_path(document: object, host_root: object) -> None:
    needle = _portable_path(host_root)
    if needle is None or len(needle) < _MIN_LEAK_NEEDLE:
        return
    if _contains_path(document, needle):
        raise SandboxWriteModeError(_HOST_PATH_LEAKED)


def _contains_path(value: object, needle: str) -> bool:
    if isinstance(value, str):
        return needle in _portable(value)
    if isinstance(value, Mapping):
        return any(_contains_path(item, needle) for item in value.values())
    if isinstance(value, (list, tuple)):
        return any(_contains_path(item, needle) for item in value)
    return False
