"""D9 持久审批与工作区门共享的类型化审批决定。

持久记录本身归 :mod:`koawa_agent_v2.authorization.approval_service` 所有；
本模块只承载不可变的决定视图，使下层永远不直接应用裸 ``approved: bool``。
决定由 ``SubjectApprovalRecord.decision()`` 在审批服务落定操作者的答复后产出；
服务边界以下的调用方必须先核对 subject 类型与确切请求文档再应用。

这里只依赖标准库：纯模型层（``scope`` / ``user_trust_mounts`` /
``user_trust_session``）与运行时档位层可以共享该值，而无需导入授权服务。
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any
from uuid import UUID

__all__ = ["ApprovalDecision", "ApprovalSubjectKind", "thaw_json"]


class ApprovalSubjectKind(StrEnum):
    """持久审批的 subject 类型；它不是工作区档位选择器。"""

    TOOL_CALL = "tool_call"
    READ_EXPANSION = "read_expansion"
    MCP_EXPANSION = "mcp_expansion"
    WORKSPACE_DELIVERY = "workspace_delivery"


@dataclass(frozen=True, slots=True, repr=False)
class ApprovalDecision:
    """一条已落定、绑定到确切 subject 请求的审批决定。

    ``request`` 是审批服务持久化的 JSON 安全请求文档；因此一条批准不可能
    被重放到别的路径、版本或 patch digest 上。
    """

    kind: ApprovalSubjectKind
    subject_id: UUID
    request_id: UUID
    version: int
    granted: bool
    request: Mapping[str, Any]

    def __post_init__(self) -> None:
        if not isinstance(self.kind, ApprovalSubjectKind):
            raise ValueError("approval decision kind is invalid")
        if not isinstance(self.subject_id, UUID):
            raise ValueError("approval decision subject_id must be UUID")
        if not isinstance(self.request_id, UUID):
            raise ValueError("approval decision request_id must be UUID")
        if (
            not isinstance(self.version, int)
            or isinstance(self.version, bool)
            or self.version < 0
        ):
            raise ValueError("approval decision version must be an integer >= 0")
        if type(self.granted) is not bool:
            raise ValueError("approval decision granted must be bool")
        if not isinstance(self.request, Mapping):
            raise ValueError("approval decision request must be a mapping")
        try:
            encoded = json.dumps(
                thaw_json(self.request),
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            )
        except (TypeError, ValueError):
            raise ValueError("approval decision request must be JSON-safe") from None
        # 冻结一份脱离调用方的规范副本：之后修改原 mapping 不会改变本决定
        # 已授权的请求内容。
        object.__setattr__(self, "request", json.loads(encoded))

    def __repr__(self) -> str:
        return (
            f"ApprovalDecision(kind={self.kind.value!r}, "
            f"request_id={self.request_id}, version={self.version}, "
            f"granted={self.granted})"
        )


def thaw_json(value: Any) -> Any:
    """把事件库快照（MappingProxyType/tuple）还原为 JSON 值。"""

    if isinstance(value, Mapping):
        return {str(key): thaw_json(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [thaw_json(item) for item in value]
    return value
