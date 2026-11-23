"""workspace_write 的生产交付接线：候选准备、整份写回与出口策略。

本模块只把模式会话的既有能力接到生产调用点，不复制任何判定：

* :func:`child_workspace_provider` 是 delegation 用的 ``prepare_child`` 薄封装，
  候选 worktree 与父级基线仍由 :class:`WorkspaceWriteSession` 创建；
* :func:`finalize` 从会话读取已准备候选与基线，用
  :func:`workspace.merge.export_worktree_patch` 导出带来源身份的补丁，从该
  Turn 的 run-execution 耐久测试事实构造 :class:`IntegrationReceiptRef`，再
  交给 :meth:`WorkspaceWriteSession.write_back`。路径 ⊆ 写范围、基线匹配、
  已测版本一致三个条件只由 ``WriteBackEngine`` 判定，本模块不重复；
* :func:`egress_policy` 只转发 :meth:`WorkspaceWriteSession.egress_policy`。

写回是免审批的：本模块不 import 也不调用 ``ApprovalService`` / 交付审批，
不接受 ``approved: bool``，因此不存在第二套状态机。失败时保留稳定、内容
无关的错误码，且任何失败都不会留下宿主写入。
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final
from uuid import NAMESPACE_URL, UUID, uuid5

from ...authorization.policy import PolicyEngine, PolicyRule
from ...errors import AgentError
from ...workspace.identity import canonical_digest
from ...workspace.integration import IntegrationReceiptRef
from ...workspace.merge import MergeError, export_worktree_patch
from ...workspace.write_back import WriteBackRequest, WriteBackResult

__all__ = [
    "TEST_TOOL_NAME",
    "child_workspace_provider",
    "egress_policy",
    "finalize",
]

TEST_TOOL_NAME: Final[str] = "run_test_profile"
_TOOL_RESULT_EVENT: Final[str] = "tool.result-recorded.v1"
_RUN_EXECUTION: Final[str] = "run-execution"
_PAGE_LIMIT: Final[int] = 500
_RECEIPT_SCHEMA: Final[int] = 1
#: ``prepare_child`` 在父候选尚未准备时给出的稳定错误码。
_PARENT_BASELINE_MISSING: Final[str] = "workspace_write_parent_baseline_missing"


@dataclass(frozen=True, slots=True)
class _TestReceipt:
    """一条已绑定到耐久测试事实的写回回执。"""

    reference: IntegrationReceiptRef
    exit_code: int
    result_kind: str


# ---------------------------------------------------------------- child agents


def child_workspace_provider(session: object) -> Callable[..., Path]:
    """返回 delegation 用的 ``(parent_agent_id, agent_id, run_id)`` 提供者。

    provider 只调用会话的 ``prepare_child``；worktree 创建、父级基线派生与
    基线摘要绑定仍由会话单点实现。

    委派根 Agent 由控制面按线程签发，与工作区会话在装配期准备的根候选不是
    同一身份域。父候选未准备时（``workspace_write_parent_baseline_missing``）
    回退到会话的根候选：整份写回只有一个根基线，子候选必须从它派生；其余
    错误原样上抛，不吞掉真实失败。
    """

    prepare_child = _require_callable(session, "prepare_child")

    def provider(
        parent_agent_id: object,
        agent_id: object,
        run_id: object,
        *,
        parent_baseline_commit: str | None = None,
    ) -> Path:
        def _prepare(parent: object) -> Path:
            return prepare_child(
                parent_agent_id=parent,
                agent_id=agent_id,
                run_id=run_id,
                parent_baseline_commit=parent_baseline_commit,
            )

        try:
            return _prepare(parent_agent_id)
        except AgentError as error:
            if error.code != _PARENT_BASELINE_MISSING:
                raise
            root = _root_identity(session)
            if root is None or root[0] == parent_agent_id:
                raise
            return _prepare(root[0])

    return provider


def _root_identity(session: object) -> tuple[object, object] | None:
    """读取会话已准备的根 ``(agent_id, run_id)``；未提供访问器返回 None。"""

    resolve = getattr(session, "root_identity", None)
    return resolve() if callable(resolve) else None


# ------------------------------------------------------------------- delivery


def finalize(
    session: object, *, turn_id: object, agent_id: object, run_id: object,
) -> dict[str, Any]:
    """把该 Turn 的候选整份写回宿主；返回不含宿主路径的中性文档。

    三条件门只在 ``WriteBackEngine`` 内判定。``WriteBackError`` 原样上抛以
    保留稳定错误码；候选无变化时返回未应用文档。
    """

    prepared = _require_callable(session, "prepared")(agent_id, run_id)
    if prepared is None:
        raise AgentError("workspace_write_candidate_missing")
    turn = _identity(turn_id)
    agent, run = _identity(agent_id), _identity(run_id)
    receipt = _durable_test_receipt(session, turn)

    try:
        export = export_worktree_patch(
            worktree=Path(prepared.path),
            base_commit=prepared.baseline.commit,
            source_agent_id=agent,
            run_id=run,
            git_binary=getattr(session, "git_binary", None),
        )
    except MergeError as error:
        if error.code == "merge_no_changes":
            return {
                "applied": False,
                "replayed": False,
                "reason": "no_changes",
            }
        raise AgentError("workspace_write_patch_export_failed") from None

    request = WriteBackRequest(
        patch_json=export.patch_json,
        patch_digest=export.patch_digest,
        source_agent_id=agent,
        run_id=run,
        base_commit=prepared.baseline.commit,
        baseline_scope_digest=prepared.baseline_scope_digest,
        tested_scope_digest=_require_callable(session, "scope_digest")(prepared.path),
        candidate_worktree=Path(prepared.path),
        test_receipt=receipt.reference,
        test_exit_code=receipt.exit_code,
        test_result_kind=receipt.result_kind,
    )
    result = _require_callable(session, "write_back")(request)
    if not isinstance(result, WriteBackResult):
        raise AgentError("workspace_write_result_invalid")
    return _render_result(result)


def egress_policy(
    session: object, rules: Sequence[PolicyRule] = ()
) -> PolicyEngine:
    """转发会话的出口策略构造；白名单解析不在此复制。"""

    return _require_callable(session, "egress_policy")(rules)


# --------------------------------------------------------------- test receipt


def _durable_test_receipt(session: object, turn_id: UUID) -> _TestReceipt:
    """从 run-execution 的耐久测试事实构造回执；无事实即失败闭合。"""

    event = _latest_test_fact(session, turn_id)
    if event is None:
        raise AgentError("workspace_write_test_receipt_missing")
    payload = event.payload if isinstance(event.payload, Mapping) else {}
    item = payload.get("context_item")
    if not isinstance(item, Mapping):
        item = {}
    receipt = _json_object(item.get("content"))
    exit_code = _exit_code(receipt)
    kind = (
        "success"
        if not bool(item.get("is_error")) and _is_green(receipt, exit_code)
        else "failure"
    )
    document = {
        "schema_version": _RECEIPT_SCHEMA,
        "turn_id": str(turn_id),
        "stream_version": int(event.stream_version),
        "event_id": str(event.event_id),
        "tool_name": TEST_TOOL_NAME,
        "receipt": receipt,
        "test_result_kind": kind,
    }
    reference = IntegrationReceiptRef(
        uuid5(
            NAMESPACE_URL,
            "koawa-v2:workspace-write-test-receipt:"
            f"{turn_id}:{event.stream_version}:{event.event_id}",
        ),
        int(event.stream_version),
        UUID(str(event.event_id)),
        canonical_digest(document),
    )
    return _TestReceipt(reference, exit_code, kind)


def _latest_test_fact(session: object, turn_id: UUID):
    """读取该 Turn 的 run-execution 流，取最后一条可信测试工具结果。"""

    store = getattr(getattr(session, "store", None), "event_store", None)
    if store is None or not callable(getattr(store, "read_stream", None)):
        raise AgentError("workspace_write_event_store_missing")
    # 只读取既有流协议的值类型；不在本模块复制事件存储实现。
    from ...control.event_store import StreamId

    stream = StreamId(_RUN_EXECUTION, turn_id)
    latest = None
    cursor = -1
    try:
        while True:
            page = store.read_stream(stream, after_version=cursor, limit=_PAGE_LIMIT)
            if not page:
                break
            for event in page:
                if event.event_type != _TOOL_RESULT_EVENT:
                    continue
                payload = event.payload if isinstance(event.payload, Mapping) else {}
                if payload.get("tool_name") == TEST_TOOL_NAME:
                    latest = event
            cursor = page[-1].stream_version
            if len(page) < _PAGE_LIMIT:
                break
    except Exception:
        raise AgentError("workspace_write_test_fact_unavailable") from None
    return latest


def _json_object(value: object) -> dict[str, Any] | None:
    if isinstance(value, Mapping):
        return dict(value)
    if not isinstance(value, str):
        return None
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _exit_code(receipt: Mapping[str, Any] | None) -> int:
    """退出码只来自回执本身；发布契约把明细收在 ``diagnostic`` 下。"""

    if receipt is None:
        return 1
    for container in (receipt, receipt.get("diagnostic")):
        if not isinstance(container, Mapping):
            continue
        value = container.get("exit_code")
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    return 1


def _is_green(receipt: Mapping[str, Any] | None, exit_code: int) -> bool:
    """成功测试事实：退出码 0，且没有 withheld/否定性结论标记。"""

    if receipt is None or exit_code != 0:
        return False
    if receipt.get("availability") == "result_withheld":
        return False
    for field, expected in (
        ("execution_status", "completed"),
        ("verdict", "passed"),
        ("outcome", "passed"),
    ):
        value = receipt.get(field)
        if isinstance(value, str) and value != expected:
            return False
    return True


def _render_result(result: WriteBackResult) -> dict[str, Any]:
    """把写回结果渲染成中性文档：只有相对路径 diff 与稳定身份。"""

    return {
        "applied": True,
        "replayed": bool(result.replayed),
        "applied_diff": result.applied_diff,
        "patch_digest": result.patch_digest,
        "effect_id": str(result.effect_id),
        "test_receipt_id": str(result.test_receipt.receipt_id),
        "postcondition_digest": result.postcondition_digest,
    }


def _require_callable(session: object, name: str) -> Callable[..., Any]:
    value = getattr(session, name, None)
    if not callable(value):
        raise TypeError(f"session must provide {name}()")
    return value


def _identity(value: object) -> UUID:
    if isinstance(value, UUID):
        return value
    if isinstance(value, str):
        try:
            return UUID(value)
        except ValueError:
            pass
    raise AgentError("invalid_workspace_write_identity")
