"""sandbox_write 档编排层：模式策略与装配入口，绝不直接写宿主文件。

本模块只做组合与策略：

- 用 :class:`~koawa_agent_v2.workspace.scope.ReadScope` 物化沙箱私有候选副本；
  副本、基线提交与清理由 :mod:`koawa_agent_v2.workspace.sandbox_write` 负责。
- 把补丁工具与测试运行器的根都绑定到同一个候选根；宿主根被显式拒绝，
  保证「读 / 打补丁 / 测试」针对同一候选。
- 交付审批由 :class:`ApprovalService` 的持久记录驱动；本模块只缓存未应用
  的请求文档/候选计划与其内容版本，并只接受持久记录产出的
  :class:`ApprovalDecision`，不再以裸 ``approved: bool`` 应用。请求文档的
  ``status`` 恒为常量 ``pending``，不承载审批生命周期；pending/denied/
  applied 等事实只来自 ApprovalService 记录（见
  :class:`~koawa_agent_v2.workspace.delivery_journal.DeliveryJournal`）。
  快照比较、交付锁与写回由
  :mod:`koawa_agent_v2.workspace.sandbox_delivery` 负责。本模块不复制审批
  服务本体，也不维护第二套决定状态机。
- 禁用 MCP，并且只向 F8 暴露父子派单所需的描述符；合并门仍在 F8，
  本模块不实现 merge、不复制源侧/父侧门。

``host_root`` 只用于身份与交付目标：它不会出现在任何返回 payload、绑定或
描述符里。所有失败都以带稳定错误码的 :class:`SandboxWriteModeError` 上报；
下层错误码原样保留，只把异常类型统一到模式边界。
"""

from __future__ import annotations

import dataclasses
import json
import math
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ...approval_decision import ApprovalDecision, ApprovalSubjectKind
from ...errors import AgentError
from ...path_rules import overlaps
from ...workspace.sandbox_delivery import (
    DeliveryDecision,
    DeliveryPlan,
    WorkspaceDeliveryError,
    WorkspaceDeliveryRequest,
    deliver as _deliver_delivery,
    prepare as _prepare_delivery,
    resolve as _resolve_delivery,
)
from ...workspace.sandbox_write import (
    SandboxCandidate,
    SandboxDiff,
    SandboxWriteError,
    materialize_sandbox_candidate,
)
from ...workspace.scope import ReadScope

__all__ = ["SandboxWriteMode", "SandboxWriteModeError", "WorkspaceBinding"]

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


@dataclass(frozen=True, slots=True)
class WorkspaceBinding:
    """补丁工具/测试运行器的根绑定。

    两个入口的 ``workspace_root`` 都必须是候选根：候选不可写就意味着本轮
    编辑无处落地，宿主根则意味着越权写入。字段全部固定，任何把绑定改成
    宿主可写或允许 MCP 的尝试都会在构造时失败。
    """

    workspace_root: str | os.PathLike[str]
    read_only: bool = False
    network: str = "none"
    mcp_allowed: bool = False
    host_root_forbidden: bool = True

    def __post_init__(self) -> None:
        try:
            root = os.fspath(self.workspace_root)
        except TypeError:
            raise SandboxWriteModeError(_BINDING_INVALID) from None
        if not isinstance(root, str) or not root:
            raise SandboxWriteModeError(_BINDING_INVALID)
        if (
            self.read_only is not False
            or self.network != "none"
            or self.mcp_allowed is not False
            or self.host_root_forbidden is not True
        ):
            raise SandboxWriteModeError(_BINDING_INVALID)


class SandboxWriteMode:
    """sandbox_write 档的编排对象；一个任务一个实例。"""

    MODE = _MODE

    def __init__(
        self,
        *,
        host_root: Path,
        candidate_root: str | os.PathLike[str],
        workspace: SandboxCandidate,
    ) -> None:
        self._host_root = host_root
        self._candidate_root = candidate_root
        self._workspace = workspace
        self._workspace_ref, self._base_snapshot_ref, self._start_ref = _workspace_refs(
            workspace
        )
        self._version: int | None = None
        self._content_key: str | None = None
        self._plan: DeliveryPlan | None = None
        # 已准备但尚未应用的请求文档缓存。请求文档的 ``status`` 恒为
        # ``pending``（契约字段），不承载审批生命周期；持久生命周期只来自
        # ApprovalService 记录，这里不维护第二套状态机。
        self._request: dict[str, Any] | None = None
        self.delivery_request_id: str | None = None

    def __repr__(self) -> str:
        return (
            f"SandboxWriteMode(version={self._version!r}, "
            f"prepared={self._request is not None!r})"
        )

    # ------------------------------------------------------------------ 装配

    @classmethod
    def activate(
        cls,
        *,
        host_root: str | os.PathLike[str],
        private_root: str | os.PathLike[str],
        read_scope: object,
        workspace: SandboxCandidate | None = None,
        git_binary: str | None = None,
        mode: object | None = None,
    ) -> SandboxWriteMode:
        """物化候选副本并返回该档位的编排对象。

        ``mode`` 只接受 ``"sandbox_write"``（也接受 ``WorkspaceMode`` 这类带
        ``value`` 的枚举值）；其它档位一律 ``sandbox_write_mode_required``，
        避免装配层把别的档位接到本模块上。``workspace`` 是本档位物化出的候选
        （:class:`SandboxCandidate`），仅用于测试/复用已物化的副本；传入时跳过
        物化，但仍校验候选不是宿主。
        """

        if _mode_name(mode) != _MODE:
            raise SandboxWriteModeError(_MODE_REQUIRED)
        if not isinstance(read_scope, ReadScope):
            raise SandboxWriteModeError(_READ_SCOPE_REQUIRED)
        host = _existing_directory(host_root, _HOST_ROOT_INVALID)
        if workspace is None:
            try:
                workspace = materialize_sandbox_candidate(
                    host,
                    read_scope,
                    private_root,
                    git_binary=git_binary,
                )
            except (SandboxWriteError, AgentError) as error:
                raise SandboxWriteModeError(_lower_code(error)) from None
        candidate = _existing_directory(_candidate_root(workspace), _CONTRACT_INVALID)
        if overlaps(os.fspath(host), os.fspath(candidate)):
            raise SandboxWriteModeError(_HOST_WRITE_FORBIDDEN)
        return cls(
            host_root=host,
            candidate_root=candidate,
            workspace=workspace,
        )

    @property
    def candidate_root(self) -> str | os.PathLike[str]:
        """沙箱候选根；工具/测试绑定都指向它。"""
        return self._candidate_root

    # -------------------------------------------------------------- 工具绑定

    def tool_binding(self, root: object | None = None) -> WorkspaceBinding:
        """补丁工具的根绑定；默认候选根，宿主根被拒绝。"""
        return self._binding(root)

    def test_binding(self, root: object | None = None) -> WorkspaceBinding:
        """测试运行器的根绑定；与工具绑定同一候选根。"""
        return self._binding(root)

    def _binding(self, root: object | None) -> WorkspaceBinding:
        candidate = self._candidate_root
        if root is not None:
            target = _resolved_path(root, _BINDING_INVALID)
            if overlaps(os.fspath(self._host_root), os.fspath(target)):
                raise SandboxWriteModeError(_HOST_WRITE_FORBIDDEN)
            target_key = _portable_path(target)
            candidate_key = _portable_path(candidate)
            if (
                target_key is None
                or candidate_key is None
                or target_key != candidate_key
            ):
                raise SandboxWriteModeError(_BINDING_ROOT_MISMATCH)
        return WorkspaceBinding(workspace_root=candidate)

    # ------------------------------------------------------------------ MCP

    @property
    def mcp_allowed(self) -> bool:
        """sandbox_write 全程禁用 MCP。"""
        return False

    def activate_mcp(self, *_args: object, **_kwargs: object) -> None:
        """本档位不启动、不连接任何 MCP 服务。"""
        raise SandboxWriteModeError(_MCP_FORBIDDEN)

    def connect_mcp(self, *_args: object, **_kwargs: object) -> None:
        """本档位不提供宿主 MCP 代调用。"""
        raise SandboxWriteModeError(_MCP_FORBIDDEN)

    def mcp_servers(self) -> tuple[object, ...]:
        """已连接服务列表恒为空。"""
        return ()

    # -------------------------------------------------------------- 父子派单

    def delegation_descriptor(self) -> dict[str, Any]:
        """F8 派单描述符；父级采纳仍需既有 F8 合并门，本模块不做 merge。"""
        if self._workspace is None:
            raise SandboxWriteModeError(_MODE_DISCARDED)
        descriptor = {
            "mode": _MODE,
            "workspace_ref": _json_safe(self._workspace_ref),
            "base_snapshot_ref": _json_safe(self._base_snapshot_ref),
            "start_ref": _json_safe(self._start_ref),
            "mcp_allowed": False,
        }
        _reject_host_path(descriptor, self._host_root)
        return descriptor

    # ------------------------------------------------------------ 交付审批

    def prepare_delivery(
        self,
        *,
        integration_receipt_ref: object,
        test_passed: bool,
    ) -> dict[str, Any]:
        """生成结构化待审批请求；不写宿主。

        ``version`` 由本模式维护：首次为 ``0``；内容变化时 ``+2`` 并取得新
        ``request_id``。当前请求文档尚未应用且内容相同时幂等返回同一
        payload；已应用（无论批准或拒绝）后缓存清空，下一次准备取得新版本。
        审批生命周期（pending/denied/applied/...）只由
        :class:`ApprovalService` 记录决定，本模式不解释 ``status``。
        """

        if test_passed is not True:
            raise SandboxWriteModeError(_TESTS_NOT_PASSED)
        if self._workspace is None:
            raise SandboxWriteModeError(_MODE_DISCARDED)
        receipt = _require_receipt(integration_receipt_ref)
        provisional = 0 if self._version is None else self._version + 2
        payload, plan, _ = self._prepare(provisional, receipt)
        key = _content_key(payload)
        if self._request is not None and self._content_key == key:
            # 同一份候选内容重复准备：沿用既有请求文档与版本，不消耗新版本。
            return dict(self._request)
        self._version = payload["version"]
        self._content_key = key
        self._plan = plan
        self._request = payload
        self.delivery_request_id = payload["request_id"]
        return dict(payload)

    def current_patch_digest(self) -> str | None:
        """Return the candidate digest, or None when it cannot be read."""
        if self._workspace is None:
            return None
        try:
            return self._workspace.diff().patch_digest
        except (SandboxWriteError, AgentError):
            return None

    def pending_delivery(self) -> dict[str, Any]:
        """返回当前已准备但尚未应用的请求文档。

        这只是本模式缓存的请求文档（``status`` 恒为常量 ``pending``），
        不是审批生命周期事实；审批状态必须从 :class:`ApprovalService` 记录
        读取。决定一旦应用，缓存即清空，再次调用报错。
        """
        if self._request is None:
            raise SandboxWriteModeError(_NOT_PREPARED)
        return dict(self._request)

    def resolve_delivery(
        self, *, decision: ApprovalDecision,
    ) -> dict[str, Any]:
        """按持久审批决定落定；返回可序列化状态。

        ``decision`` 必须来自 :class:`ApprovalService` 的持久记录，且
        request_id / version / patch_digest 与当前已准备计划一致；A 版批准
        不得用于 B 版。拒绝只返回 ``denied``，宿主不写；批准才调用交付门。
        返回文档的 ``status`` 是本次操作的交付结果，不是持久审批状态。
        """

        request = self._request
        if request is None or self._plan is None:
            raise SandboxWriteModeError(_NOT_PREPARED)
        if (
            not isinstance(decision, ApprovalDecision)
            or decision.kind is not ApprovalSubjectKind.WORKSPACE_DELIVERY
        ):
            raise SandboxWriteModeError(_DECISION_INVALID)
        document = dict(decision.request)
        if (
            _identity(decision.request_id) != request["request_id"]
            or document.get("request_id") != request["request_id"]
            or document.get("version") != request["version"]
            or document.get("patch_digest") != request["patch_digest"]
        ):
            raise SandboxWriteModeError(_VERSION_MISMATCH)
        delivery_decision = self._decision(decision, request["version"])
        if not decision.granted:
            return self._complete(
                _STATUS_DENIED, delivery_decision.version, request,
            )
        try:
            _deliver_delivery(
                self._plan,
                delivery_decision,
                target_root=self._host_root,
                expected_version=request["version"],
                expected_patch_digest=request["patch_digest"],
            )
        except (WorkspaceDeliveryError, AgentError) as error:
            raise SandboxWriteModeError(_lower_code(error)) from None
        return self._complete(
            _STATUS_APPLIED, delivery_decision.version, request,
        )

    def _prepare(
        self, version: int, receipt: str
    ) -> tuple[dict[str, Any], DeliveryPlan, WorkspaceDeliveryRequest]:
        candidate = self._workspace
        try:
            diff = candidate.diff()
        except (SandboxWriteError, AgentError) as error:
            raise SandboxWriteModeError(_lower_code(error)) from None
        if diff.empty or not diff.diff.strip():
            raise SandboxWriteModeError(_NO_CHANGES)
        try:
            plan = _build_plan(
                candidate,
                host_root=self._host_root,
                receipt=receipt,
                version=version,
                diff=diff,
            )
        except (WorkspaceDeliveryError, SandboxWriteError, AgentError) as error:
            code = _lower_code(error)
            if code in _NO_CHANGE_CODES:
                raise SandboxWriteModeError(_NO_CHANGES) from None
            raise SandboxWriteModeError(code) from None
        payload = _normalise_payload(plan.request, version=version)
        identity = {key: value for key, value in payload.items() if key != "diff"}
        _reject_host_path(identity, self._host_root)
        return payload, plan, plan.request

    def _decision(
        self, decision: ApprovalDecision, version: int,
    ) -> DeliveryDecision:
        try:
            return _resolve_delivery(
                self._plan, decision=decision, expected_version=version,
            )
        except (WorkspaceDeliveryError, AgentError) as error:
            raise SandboxWriteModeError(_lower_code(error)) from None

    def _complete(
        self, outcome: str, version: int, request: Mapping[str, Any],
    ) -> dict[str, Any]:
        """渲染一次交付结果并释放本地候选计划。

        ``outcome``（applied/denied）是本次调用的交付结果，不是持久审批
        状态；持久生命周期仍由 :class:`ApprovalService` 记录承载。释放后
        再次 ``resolve_delivery`` 会得到 ``sandbox_write_delivery_not_prepared``，
        与既有一次性语义一致。
        """

        document = dict(request)
        document["status"] = outcome
        document["version"] = version
        self._version = version
        self._request = None
        self._plan = None
        return document

    # ---------------------------------------------------------------- 生命周期

    def discard(self) -> None:
        """清理沙箱私有副本；绝不触碰宿主目录。"""
        workspace = self._workspace
        if workspace is None:
            return
        try:
            _discard_workspace(workspace)
        except Exception:
            raise SandboxWriteModeError(_CLEANUP_FAILED) from None
        self._workspace = None
        self._plan = None
        self._request = None
        self._version = None
        self._content_key = None
        self.delivery_request_id = None
        self._workspace_ref = None
        self._base_snapshot_ref = None
        self._start_ref = None


# ======================================================================= 适配层
# runtime 模式层与 workspace 两兄弟模块之间唯一的接缝：lane 1/2 的具体签名只
# 在这里出现，集成时改这里，不动上面的策略代码。


def _build_plan(
    candidate: SandboxCandidate,
    *,
    host_root: Path,
    receipt: str,
    version: int,
    diff: SandboxDiff,
) -> DeliveryPlan:
    """lane-2 契约：由基线快照与候选快照生成待审批交付计划（只读）。"""

    return _prepare_delivery(
        workspace_ref=candidate.workspace_ref,
        host_identity_digest=candidate.host_identity_digest,
        base_snapshot_ref=candidate.base_snapshot_ref,
        base_snapshot=candidate.base_snapshot,
        candidate_snapshot=candidate.snapshot(),
        diff_text=diff.diff,
        patch_digest=diff.patch_digest,
        integration_receipt_ref=receipt,
        candidate_root=candidate.candidate_root,
        target_root=host_root,
        version=version,
    )


def _discard_workspace(workspace: object) -> None:
    """lane-1 契约：清理私有副本；绝不触碰宿主。"""

    action = getattr(workspace, "discard", None)
    if not callable(action):
        raise SandboxWriteModeError(_CONTRACT_INVALID)
    action()


# =================================================================== 校验与工具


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
