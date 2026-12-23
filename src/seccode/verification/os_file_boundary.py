"""user_trust 档的 OS 级文件边界诚实门。

``workspace-permission-modes.md`` 已确认：工具可信、可以启动，并不自动扩大
本次任务的挂载范围；宿主测试及其子进程只能通过受限文件接口或操作系统级
边界访问获准路径。若现有执行方式不能落实该边界，应返回原因，避免以宿主
完整权限运行（docs/open-active/workspace-permission-modes.md:101-105）。

本模块只实现这道“诚实门”：宿主测试执行前询问 OS 级文件边界是否可用，
不可用一律以 ``os_file_boundary_unavailable`` 拒绝。它不实现任何具体 OS
机制（AppContainer / 受限令牌 / namespace 仍未选型），也不触碰容器执行
路径——断网容器本身就是边界，容器 runner 不应经过本门。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Protocol, runtime_checkable
from uuid import UUID

from .runner import CommandResult, CommandRunner, CommandRunnerError

OS_FILE_BOUNDARY_UNAVAILABLE = "os_file_boundary_unavailable"

__all__ = [
    "BoundaryAvailability",
    "HostBoundaryGuardedRunner",
    "HostFileBoundary",
    "OS_FILE_BOUNDARY_UNAVAILABLE",
    "UnavailableHostFileBoundary",
    "require_host_file_boundary",
]


@dataclass(frozen=True, slots=True)
class BoundaryAvailability:
    """OS 级文件边界探针的结论；只允许明确的 True / False。"""

    available: bool

    def __post_init__(self) -> None:
        if not isinstance(self.available, bool):
            raise TypeError("boundary availability must be a bool")


@runtime_checkable
class HostFileBoundary(Protocol):
    """宿主侧 OS 文件边界的探针端口。

    探针只回答“当前进程及其子进程是否真的被操作系统限制了文件访问范围”，
    不能拿配置声明或调用方口头的可信声明冒充可用。
    """

    def availability(self) -> BoundaryAvailability:
        """报告边界当前是否可用。"""
        ...


class UnavailableHostFileBoundary:
    """默认实现：具体 OS 机制未选型，如实报告不可用，绝不假装可用。"""

    def availability(self) -> BoundaryAvailability:
        return BoundaryAvailability(False)

    def __repr__(self) -> str:
        return "UnavailableHostFileBoundary()"


def require_host_file_boundary(boundary: HostFileBoundary | None) -> None:
    """边界不可用时抛出稳定错误码，可用时原样返回。

    fail closed：``None``、探针异常、返回非 :class:`BoundaryAvailability`
    一律按不可用处理。``KeyboardInterrupt`` / ``SystemExit`` 属于
    ``BaseException``，不会被这里的 ``except Exception`` 吞掉。
    """

    if boundary is None:
        raise CommandRunnerError(OS_FILE_BOUNDARY_UNAVAILABLE)
    try:
        availability = boundary.availability()
    except Exception:
        # 探针自身失败不能证明边界存在；不把异常细节带进错误链。
        raise CommandRunnerError(OS_FILE_BOUNDARY_UNAVAILABLE) from None
    if not isinstance(availability, BoundaryAvailability):
        raise CommandRunnerError(OS_FILE_BOUNDARY_UNAVAILABLE)
    if not availability.available:
        raise CommandRunnerError(OS_FILE_BOUNDARY_UNAVAILABLE)


class HostBoundaryGuardedRunner:
    """给宿主 runner 套上诚实门：validate_profile 与 run 都先探测边界。

    两处都设门，是因为 ``_VerificationTools.run_test_profile`` 先
    ``validate_profile`` 再 ``reserve_test``（verification/tools.py:103-164）：
    早失败可避免占用测试预算，而直接调用 ``run`` 的路径同样必须被拦住。
    不可用时不返回 ``CommandResult``，不降级为宿主完整权限，也不做“部分
    限制”，内层 runner 的对应方法绝不会被调用。

    ``profile_ids`` 原样委托；``release_rule`` / ``release_contract`` /
    ``backend_name`` 等公开附加能力经 ``__getattr__`` 透明委托。私有名称
    一律不向内层转发，避免借 ``_root`` 之类的内部字段绕开本模块的脱敏承诺。
    可用性不缓存，每次执行前重新探测。
    """

    def __init__(self, runner: CommandRunner, boundary: HostFileBoundary) -> None:
        self._runner = runner
        self._boundary = boundary

    @property
    def profile_ids(self) -> tuple[str, ...]:
        return self._runner.profile_ids

    def validate_profile(self, profile_id: str) -> None:
        require_host_file_boundary(self._boundary)
        self._runner.validate_profile(profile_id)

    def run(
        self,
        profile_id: str,
        *,
        progress_guard: Callable[[], None] | None = None,
        execution_id: UUID | None = None,
    ) -> CommandResult:
        require_host_file_boundary(self._boundary)
        return self._runner.run(
            profile_id,
            progress_guard=progress_guard,
            execution_id=execution_id,
        )

    def __getattr__(self, name: str) -> Any:
        # 仅当本类没有该属性时触发，用于透明委托公开附加能力。私有名称一律
        # 抛 AttributeError：既避免初始化未完成时通过 ``self._runner`` 递归
        # 查找，也避免把内层 runner 的 ``_root`` / ``_profiles`` 等内部状态
        # 转发出去。本类自身已存在的 ``_runner`` / ``_boundary`` 走正常属性
        # 查找，不会进入这里。
        if name.startswith("_"):
            raise AttributeError(name)
        try:
            runner = object.__getattribute__(self, "_runner")
        except AttributeError:
            raise AttributeError(name) from None
        return getattr(runner, name)

    def __repr__(self) -> str:
        # 不暴露仓库路径、环境变量或内层 runner 状态，只报告类型名。
        try:
            runner_name = type(object.__getattribute__(self, "_runner")).__name__
            boundary_name = type(object.__getattribute__(self, "_boundary")).__name__
        except AttributeError:
            return "HostBoundaryGuardedRunner(<uninitialized>)"
        return (
            "HostBoundaryGuardedRunner("
            f"runner={runner_name}, boundary={boundary_name})"
        )
