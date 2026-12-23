"""把 user_trust 挂载授权适配成工具层 gate 与执行期门。

工具注册由装配层负责；本模块提供：

* :func:`read_gate` / :func:`directory_gate` / :func:`write_gate` — 无状态
  path gate，在 resolver 访问前校验挂载范围；
* :class:`UserTrustGateChannel` — 延迟绑定、每次调用读取当前 mode 的 gate
  通道，扩围批准后由装配层 rebind；
* :class:`UserTrustRuntimeState` 与 :func:`mcp_call_gate` — MCP 调用的
  fail-closed 授权适配，未覆盖维度经 mode facade 交给审批服务持久化；
* :func:`tool_surface_gate` — 只放行用户装配清单内的工具身份。

gate 返回稳定错误结果或抛出稳定错误码；不读取正文、不回显宿主路径。扩围
审批批准后必须用返回的新 mode 重建 gate 与工具注册表，旧注册表不会自动扩权。
"""

from __future__ import annotations

import os
from collections.abc import Callable

from ...errors import AgentError
from ...execution.loop import ToolExecutionResult
from ...path_rules import is_within
from ...tools.errors import tool_error_result
from ...workspace.scope import ScopePathKind
from ...workspace.user_trust_mounts import UserTrustError
from .user_trust import UserTrustMode

PathGate = Callable[[str], ToolExecutionResult | None]

#: 元数据检索工具由装配层注册，不属于用户装配清单；与 workspace_write 的
#: 既有处理一致，工具面 gate 始终放行。
_INFRASTRUCTURE_TOOL_IDS = frozenset(
    {
        "recall_history",
        "read_result_projection",
        "search_result_projections",
    }
)


def read_gate(mode: UserTrustMode) -> PathGate:
    """``read_file`` 的挂载 gate：目标必须是挂载或已批准目标内的文件。"""
    return _read_gate(mode, ScopePathKind.FILE)


def directory_gate(mode: UserTrustMode) -> PathGate:
    """``list_files`` / ``search_text`` 的挂载 gate：目标必须是目录。"""
    return _read_gate(mode, ScopePathKind.DIRECTORY)


def write_gate(mode: UserTrustMode) -> PathGate:
    """``apply_patch`` 的挂载 gate：只授权挂载内写入，扩围不产生写权限。"""
    if not isinstance(mode, UserTrustMode):
        raise TypeError("mode must be UserTrustMode")

    def gate(path: str) -> ToolExecutionResult | None:
        try:
            target = mode.authorize_write(path)
        except UserTrustError as error:
            return tool_error_result(error.code)
        if not _within_base(mode, target.root):
            # 显式挂载可以指向 base 外，但内置工具共用 base 根 resolver；
            # 在真正接入 mount-bound resolver 之前如实拒绝，而不是把宿主
            # 绝对路径交给 base resolver 得到含糊错误。
            return tool_error_result("user_trust_mount_outside_base_unsupported")
        return None

    return gate


def _read_gate(mode: UserTrustMode, kind: ScopePathKind) -> PathGate:
    if not isinstance(mode, UserTrustMode):
        raise TypeError("mode must be UserTrustMode")

    def gate(path: str) -> ToolExecutionResult | None:
        try:
            target = mode.authorize_read(path, kind=kind)
        except UserTrustError as error:
            return tool_error_result(error.code)
        if not _within_base(mode, target.root):
            return tool_error_result("user_trust_mount_outside_base_unsupported")
        return None

    return gate


def _within_base(mode: UserTrustMode, root: object) -> bool:
    """挂载目标根是否落在内置工具 resolver 的 base 根内。"""
    return is_within(os.fspath(root), os.fspath(mode.base))


class UserTrustGateChannel:
    """延迟绑定的挂载 gate：每次调用都读取 *当前* user_trust mode。

    ``build_verified_coding_tool_registry`` 只绑定一次 gate 可调用对象，但
    读取扩围批准后会替换挂载模型。channel 自身不持有授权，只把每次调用
    委托给当前 mode 的无状态 gate 工厂；未绑定任何 mode 时 fail closed。
    """

    __slots__ = ("mode", "_read", "_directory", "_write")

    def __init__(self) -> None:
        self.mode = None
        self._read = None
        self._directory = None
        self._write = None

    def bind(self, mode: UserTrustMode) -> None:
        self.mode = mode
        self._read = read_gate(mode)
        self._directory = directory_gate(mode)
        self._write = write_gate(mode)

    def read_gate(self, path: str):
        return self._call(self._read, path)

    def directory_gate(self, path: str):
        return self._call(self._directory, path)

    def write_gate(self, path: str):
        return self._call(self._write, path)

    @staticmethod
    def _call(gate, path: str):
        if gate is None:
            return tool_error_result("user_trust_mode_unavailable")
        return gate(path)


class UserTrustRuntimeState:
    """执行期 gate 与已装配运行时共享的可变持有者。

    装配层在 :func:`_finish_execution_plane` 完成后调用 :meth:`bind_assembled`
    回填运行时与当前 mode 的读取回调；MCP 扩围审批需要经运行时的
    ``mode_facade`` 持久化，因此 gate 执行前先读取当前 mode，扩围批准刷新后
    自然生效。
    """

    __slots__ = ("channel", "mode", "assembled", "_mode_getter")

    def __init__(self, channel: UserTrustGateChannel) -> None:
        self.channel = channel
        self.mode = None
        self.assembled = None
        self._mode_getter = None

    def bind_assembled(self, assembled, mode_getter) -> None:
        """回填运行时，并用装配层提供的回调读取当前 mode。

        回调由装配层给出，避免本模块直接引用运行时对象的档位字段（模式词汇
        只允许出现在 config、assembly 与门面三处）。
        """
        self.assembled = assembled
        self._mode_getter = mode_getter

    def current_mode(self) -> UserTrustMode | None:
        getter = self._mode_getter
        if getter is not None:
            mode = getter()
            if mode is not None:
                self.mode = mode
        return self.mode


def mcp_call_gate(state: UserTrustRuntimeState):
    """Fail-closed adapter from one MCP call to ``authorize_mcp_call``.

    配置只保存字面 destination/operation/data 声明，不描述任意工具参数如何
    映射到这些维度。因此仅当声明恰好留下一个 destination 和一个 data kind
    （映射无歧义）且调用 operation 等于绑定的工具名时才授权；其余一律
    fail closed，避免猜测空 scope。未覆盖维度经 ``mode_facade`` 交给
    ``ApprovalService`` 持久化，本 gate 只返回稳定待审批结果，绝不自动批准。
    """

    def gate(server_config, binding, call) -> None:
        from ...workspace.user_trust_session import McpCallScope

        mode = state.current_mode()
        if mode is None:
            raise AgentError("user_trust_mode_unavailable")
        grants = tuple(
            grant
            for grant in mode.mcp_grants
            if grant.server_id == server_config.server_id
        )
        if not grants:
            raise AgentError("user_trust_mcp_scope_unmapped")
        destinations = tuple(
            sorted({item for grant in grants for item in grant.destinations})
        )
        data_kinds = tuple(
            sorted({item for grant in grants for item in grant.data_kinds})
        )
        if len(destinations) != 1 or len(data_kinds) != 1:
            raise AgentError("user_trust_mcp_scope_unmapped")
        try:
            scope = McpCallScope(
                tool_id=call.name,
                server_id=server_config.server_id,
                destination=destinations[0],
                operation=binding.tool_name,
                data_kinds=data_kinds,
            )
        except Exception:
            raise AgentError("user_trust_mcp_scope_unmapped") from None
        request = mode.authorize_mcp_call(scope)
        if request is None:
            return
        # 未覆盖维度必须由门面交给 ApprovalService 持久化：门面按幂等
        # request_id 创建或复用待处理记录，本门只返回稳定的待审批结果，
        # 绝不自动批准（apply_mcp_expansion 只接受 ApprovalDecision）。
        assembled = state.assembled
        facade = (
            None
            if assembled is None
            else getattr(assembled, "mode_facade", None)
        )
        if facade is None:
            raise AgentError("user_trust_mcp_expansion_required")
        facade.request_mcp_expansion(
            server_id=request.server_id,
            destinations=request.destinations,
            operations=request.operations,
            data_kinds=request.data_kinds,
        )
        current = state.current_mode()
        if current is not None and current.authorize_mcp_call(scope) is None:
            # 重放已落定的持久审批时门面会 refresh mode；本次调用已被覆盖。
            return
        raise AgentError("user_trust_mcp_expansion_required")

    return gate


def tool_surface_gate(state: UserTrustRuntimeState):
    """Fail closed unless a dispatch names a user-assembled tool.

    ``mode.tool_ids`` 来自装配层按用户配置计算的装配清单（内置工具 +
    已绑定 MCP 工具），不是对已构建 registry 的事后拷贝；因此仓库内容或
    模型提议无法自行取得“已装配”身份。元数据检索工具由装配层注册，与
    workspace_write 的处理一致，始终放行。
    """

    def gate(call) -> None:
        name = getattr(call, "name", None)
        if name in _INFRASTRUCTURE_TOOL_IDS:
            return
        mode = state.current_mode()
        if mode is None:
            raise AgentError("user_trust_mode_unavailable")
        try:
            mode.assert_tool_assembled(name)
        except UserTrustError:
            raise AgentError("user_trust_tool_not_assembled") from None

    return gate


__all__ = [
    "PathGate",
    "UserTrustGateChannel",
    "UserTrustRuntimeState",
    "directory_gate",
    "mcp_call_gate",
    "read_gate",
    "tool_surface_gate",
    "write_gate",
]
