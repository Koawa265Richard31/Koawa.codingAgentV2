"""``user_trust`` 工作区档位：显式挂载、会话内授权复用与 OS 边界诚实门。

本模块只把两层纯模型/端口组合成一个运行时门面：

* :class:`UserTrustSession` 复用用户显式挂载、已装配工具面与已配置的 MCP
  目的地/远端操作/数据授权，并承载挂载外读取扩围；
* :class:`HostBoundaryGuardedRunner` 负责宿主测试执行前的 OS 级文件边界探测。

因此这里不复制审批引擎（扩围申请只产出可 JSON 序列化的目标，审批接线由集成层
复用现有 ``ApprovalService``），不实现第二份工具面/MCP 授权校验，也不实现任何
AppContainer / 受限令牌 / namespace。是否进入本档只由 assembly 的分派决定；
本模块不接收档位字符串，也不把旧 ``host_trust="user_confirmed"`` 转换成挂载
授权。错误码稳定、内容无关，异常正文只含错误码，不回显宿主绝对路径。
"""

from __future__ import annotations

import os
from collections.abc import Iterable, Mapping
from typing import Final

from ...approval_decision import ApprovalDecision
from ...verification.os_file_boundary import (
    HostBoundaryGuardedRunner,
    HostFileBoundary,
    UnavailableHostFileBoundary,
    require_host_file_boundary,
)
from ...verification.runner import CommandRunner
from ...workspace.scope import ScopePathKind
from ...workspace.user_trust_mounts import (
    MountExpansionRequest,
    MountGrant,
    ReadTarget,
    UserTrustError,
    UserTrustMounts,
)
from ...workspace.user_trust_session import (
    McpCallScope,
    McpExpansionRequest,
    McpGrant,
    UserTrustSession,
)
from .wiring import ModeWiring, WiringCall

USER_TRUST_MODE: Final[str] = "user_trust"

#: 本档位交给 integration lane 的装配需求；模式模块本身不构造工具面。
#: 不出现模式键名：档位选择只由 config/assembly 两处负责。
WIRING_REQUIREMENTS: Final[str] = (
    "(1) 选中本档位后，直接调用 activate(mount_declarations=..., base=...)"
    "（不传模式键或旧信任值），把返回的 UserTrustMode 存入 "
    "AssembledRuntime.user_trust_mode；每次读取扩围或 MCP 调用前重新取当前 "
    "mode（批准扩围会返回新实例）。"
    "(2) 内置本地文件工具必须按挂载 gate：read_file 用 "
    "register_read_file_tool(path_gate=user_trust_tools.read_gate(mode))；"
    "list_files/search_text 用 register_repository_tools("
    "read_gate=read_gate(mode), list_gate=directory_gate(mode), "
    "search_gate=directory_gate(mode))；apply_patch 用 register_patch_tool("
    "path_gate=user_trust_tools.write_gate(mode))，或通过 "
    "build_verified_coding_tool_registry(..., read_gate=..., list_gate=..., "
    "search_gate=..., write_gate=...) 传入同样的 gate。这些工具共用的 "
    "resolver 根必须等于 mode.base；base 外的绝对挂载需改用 mount-bound "
    "resolver，且不得把未 gate 的 config.repo resolver/registry 暴露给模型。"
    "(3) git/git_diff/repo_map 等 resolver 绑定工具必须改用 mount-bound "
    "resolver，或从本档位工具 catalog 移除；仅挂载内路径可触达。"
    "(4) 挂载外读取先 request_read_expansion，由 runtime.modes.facade 交给"
    " ApprovalService 持久化（typed subject + request_id + expected_version）；"
    "批准后把 SubjectApprovalRecord.decision() 交给 apply_read_expansion，"
    "并用新模式重建注册表；只读扩围不产生写权限。"
    "(5) MCP 调用前 authorize_mcp_call；未覆盖维度走同一 ApprovalService "
    "持久审批（apply_mcp_expansion 只接受 ApprovalDecision），禁止自动批准。"
    "(6) 宿主 runner 用 guard_host_runner 包裹；OS 边界不可用即稳定拒绝。"
    "(7) 工具面只暴露 mode.tool_ids 中用户装配的工具。"
)

_CONSTRUCTION_TOKEN: Final[object] = object()

#: 本档位的机器可校验装配事实：源符号 → 生产调用方。
WIRING: Final[ModeWiring] = ModeWiring(
    mode="user_trust",
    production_calls=(
        WiringCall(
            source_module="koawa_agent_v2.runtime.modes.user_trust",
            symbol="UserTrustMode",
            caller_module="koawa_agent_v2.runtime.assembly",
        ),
        WiringCall(
            source_module="koawa_agent_v2.runtime.modes.user_trust_tools",
            symbol="tool_surface_gate",
            caller_module="koawa_agent_v2.runtime.assembly",
        ),
        WiringCall(
            source_module="koawa_agent_v2.runtime.modes.user_trust_tools",
            symbol="mcp_call_gate",
            caller_module="koawa_agent_v2.runtime.assembly",
        ),
        WiringCall(
            source_module="koawa_agent_v2.runtime.modes.user_trust",
            symbol="apply_read_expansion",
            caller_module="koawa_agent_v2.runtime.modes.facade_expansion",
        ),
        WiringCall(
            source_module="koawa_agent_v2.runtime.modes.user_trust",
            symbol="apply_mcp_expansion",
            caller_module="koawa_agent_v2.runtime.modes.facade_expansion",
        ),
    ),
)


def _mount_declarations(value: object) -> tuple[object, ...]:
    """物化挂载声明；空声明与类型错误使用不同错误码。"""
    if value is None:
        raise UserTrustError("user_trust_mounts_required")
    if isinstance(value, (str, bytes, bytearray)):
        raise UserTrustError("invalid_user_trust_mounts")
    try:
        items = tuple(value)  # type: ignore[arg-type]
    except TypeError:
        raise UserTrustError("invalid_user_trust_mounts") from None
    if not items:
        raise UserTrustError("user_trust_mounts_required")
    return items


def _boundary(value: object) -> HostFileBoundary:
    """接受真实探针；缺省装成如实不可用的边界，假探针一律拒绝。"""
    if value is None:
        return UnavailableHostFileBoundary()
    if isinstance(value, HostFileBoundary) and callable(
        getattr(value, "availability", None)
    ):
        return value
    raise UserTrustError("invalid_user_trust_boundary")


class UserTrustMode:
    """绑定会话授权与 OS 边界探针的不可变模式对象。

    :meth:`activate` 是唯一公开构造入口，由 assembly 在分派选中本档后直接调用。
    挂载内读写与 MCP 授权复用由
    :class:`UserTrustSession` 判定；挂载外读取必须先走扩围审批，且批准只增加
    读取目标，绝不产生写权限。宿主 runner 执行前统一经过 OS 边界诚实门，
    不可用即稳定拒绝，绝不以宿主完整权限运行。
    """

    __slots__ = ("_session", "_boundary")

    def __init__(
        self,
        token: object,
        session: UserTrustSession,
        boundary: HostFileBoundary,
    ) -> None:
        if token is not _CONSTRUCTION_TOKEN:
            raise TypeError("use UserTrustMode.activate")
        object.__setattr__(self, "_session", session)
        object.__setattr__(self, "_boundary", boundary)

    def __setattr__(self, name: str, value: object) -> None:
        # 与 frozen 模型对齐：构造完成后不接受任何状态写入。
        raise AttributeError("UserTrustMode is immutable")

    def __repr__(self) -> str:
        return (
            "UserTrustMode("
            f"mounts={len(self._session.mounts)}, "
            f"approved={len(self._session.approved_read_expansion)}, "
            f"tools={len(self._session.tool_ids)}, "
            f"mcp_grants={len(self._session.mcp_grants)})"
        )

    @classmethod
    def activate(
        cls,
        *,
        mount_declarations: Iterable[str] | None,
        base: str | os.PathLike[str],
        assembled_tool_ids: Iterable[str] = (),
        host_file_boundary: HostFileBoundary | None = None,
        mcp_grants: Iterable[McpGrant] = (),
    ) -> "UserTrustMode":
        """由 assembly 选中本档后直接激活；挂载声明来自用户显式配置。

        本方法不接收档位字符串或旧信任值，因而没有第二个模式分派点。工具面与
        MCP 授权交给 :class:`UserTrustSession` 校验，本模块不复制第二份实现。
        """

        mounts = UserTrustMounts(base, _mount_declarations(mount_declarations))
        session = UserTrustSession.open(
            mounts=mounts,
            assembled_tool_ids=assembled_tool_ids,
            mcp_grants=mcp_grants,
        )
        return cls(_CONSTRUCTION_TOKEN, session, _boundary(host_file_boundary))

    @property
    def mode(self) -> str:
        """档位标识；恒为 ``"user_trust"``。"""
        return USER_TRUST_MODE

    @property
    def wiring(self) -> ModeWiring:
        """本档位的结构化装配声明；与模块级 :data:`WIRING` 是同一对象。"""
        return WIRING

    @property
    def mounts(self) -> tuple[MountGrant, ...]:
        """用户显式声明的挂载清单，确定性排序。"""
        return self._session.mounts

    @property
    def base(self) -> os.PathLike[str]:
        """挂载声明的解析基准；内置文件工具的 resolver 必须与它同根。"""
        return self._session.base

    @property
    def approved_expansions(self) -> tuple[MountExpansionRequest, ...]:
        """已批准的读取扩围目标；批准不会进入挂载清单。"""
        return self._session.approved_read_expansion

    @property
    def tool_ids(self) -> frozenset[str]:
        """用户实际装配的工具身份；模式自身不注册、不新增工具。"""
        return self._session.tool_ids

    @property
    def mcp_grants(self) -> tuple[McpGrant, ...]:
        """按 server_id 合并后的 MCP 授权，确定性排序。"""
        return self._session.mcp_grants

    @property
    def session(self) -> UserTrustSession:
        """本模式绑定的不可变会话；扩围审批返回携带新会话的模式。"""
        return self._session

    def authorize_read(
        self,
        path: str | os.PathLike[str],
        *,
        kind: ScopePathKind | str = ScopePathKind.FILE,
    ) -> ReadTarget:
        """校验实际路径可读，返回受限代读所需的 ``root``/``relative``。"""
        return self._session.authorize_read(path, kind=kind)

    def authorize_write(self, path: str | os.PathLike[str]) -> ReadTarget:
        """校验实际路径可写；已批准的只读扩围不产生写权限。"""
        return self._session.authorize_write(path)

    def request_read_expansion(
        self,
        path: str | os.PathLike[str],
        kind: ScopePathKind | str,
        purpose: str,
    ) -> MountExpansionRequest | None:
        """申请范围外读取；已覆盖返回 ``None``，审批由集成层现有流程承载。"""
        return self._session.request_read_expansion(path, kind, purpose)

    def apply_read_expansion(
        self,
        request: MountExpansionRequest,
        decision: ApprovalDecision,
    ) -> "UserTrustMode":
        """应用持久审批决定：拒绝返回原实例，批准仅增加读取目标。"""
        updated = self._session.apply_read_expansion(request, decision)
        return self._with_session(updated)

    def assert_tool_assembled(self, tool_id: str) -> None:
        """确认工具身份来自用户装配；仓库内容或模型提议不得自行取得该身份。"""
        self._session.assert_tool_assembled(tool_id)

    def authorize_mcp_call(self, scope: McpCallScope) -> McpExpansionRequest | None:
        """委托会话校验 MCP 调用；全维度已覆盖返回 ``None``，否则待审批。"""
        return self._session.authorize_mcp_call(scope)

    def apply_mcp_expansion(
        self,
        request: McpExpansionRequest,
        decision: ApprovalDecision,
    ) -> "UserTrustMode":
        """应用持久审批决定：拒绝返回原实例，批准只并入该次新增维度。"""
        updated = self._session.apply_mcp_expansion(request, decision)
        return self._with_session(updated)

    def guard_host_runner(self, runner: CommandRunner) -> HostBoundaryGuardedRunner:
        """给宿主 runner 套上 OS 边界诚实门；不可用时不执行内层 runner。"""
        return HostBoundaryGuardedRunner(runner, self._boundary)

    def require_host_file_boundary(self) -> None:
        """要求 OS 级文件边界当前可用；不可用抛稳定错误码。"""
        require_host_file_boundary(self._boundary)

    def _with_session(self, updated: UserTrustSession) -> "UserTrustMode":
        """扩围返回新会话时构造新模式；原会话未被修改时返回自身。"""
        if updated is self._session:
            return self
        return type(self)(_CONSTRUCTION_TOKEN, updated, self._boundary)


def apply_read_expansion(
    mode: UserTrustMode,
    document: Mapping[str, object],
    decision: ApprovalDecision,
) -> UserTrustMode:
    """Adapter used by :mod:`runtime.modes.facade` for mount read expansion."""

    request = MountExpansionRequest(
        str(document["path"]),
        str(document["kind"]),
        str(document["purpose"]),
    )
    return mode.apply_read_expansion(request, decision)


def apply_mcp_expansion(
    mode: UserTrustMode,
    document: Mapping[str, object],
    decision: ApprovalDecision,
) -> UserTrustMode:
    """Adapter used by :mod:`runtime.modes.facade` for MCP expansion."""

    request = McpExpansionRequest(
        str(document["server_id"]),
        tuple(str(item) for item in document.get("destinations") or ()),
        tuple(str(item) for item in document.get("operations") or ()),
        tuple(str(item) for item in document.get("data_kinds") or ()),
    )
    return mode.apply_mcp_expansion(request, decision)


__all__ = [
    "USER_TRUST_MODE",
    "WIRING",
    "WIRING_REQUIREMENTS",
    "UserTrustMode",
    "apply_mcp_expansion",
    "apply_read_expansion",
]
