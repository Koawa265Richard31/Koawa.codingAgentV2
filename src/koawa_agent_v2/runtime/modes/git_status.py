"""只读 Git 状态摘要：固定参数、无副作用、失败即 ``unknown``。

采集层只做三件事：用固定的只读参数查询 ``rev-parse``/``status``，把仓库相对
路径按用户选择的 root 前缀裁剪，再用 :class:`ReadScope` 过滤成可读范围内的
变化。任何 Git 缺失、预检失败、超时、非零退出、输出截断或解析失败都返回
``status=unknown``；不抛异常、不创建 ``.git``、不失败 turn，也不调用
``init``/``add``/``commit`` 等写操作。

本模块只负责命令采集与降级编排：模型/限额在
:mod:`~koawa_agent_v2.runtime.modes.git_status_model`，解析与范围过滤在
:mod:`~koawa_agent_v2.runtime.modes.git_status_parser`，渲染与限额收敛在
:mod:`~koawa_agent_v2.runtime.modes.git_status_render`。它只向下依赖验证执行器
与工作区纯模型层，不 import 装配/应用层。
"""

from __future__ import annotations

import os
import shutil
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path

from ...verification.runner import run_bounded_process
from ...workspace.scope import ReadScope
from .git_status_model import (
    KIND,
    STATUS_AVAILABLE,
    STATUS_UNKNOWN,
    UNKNOWN_REASON,
    GitStatusEntry,
    GitStatusLimits,
    GitStatusSummary,
    _ProcessResultLike,
)
from .git_status_parser import _filter_entries, _parse_prefix, _parse_status
from .git_status_render import _coerce_limits, _finalize, _unknown, _utc_timestamp

#: 兼容再导出：调用方与测试继续从本模块取公开模型/常量。
__all__ = [
    "KIND",
    "STATUS_AVAILABLE",
    "STATUS_UNKNOWN",
    "UNKNOWN_REASON",
    "GitStatusEntry",
    "GitStatusLimits",
    "GitStatusSummary",
    "collect_git_status",
]


def collect_git_status(
    root: str | os.PathLike[str],
    scope: ReadScope,
    *,
    now: datetime | str | None = None,
    limits: GitStatusLimits | Mapping[object, object] | None = None,
) -> GitStatusSummary:
    """采集一次只读 Git 状态摘要；任何失败都降级为 ``unknown``，不抛异常。

    ``root`` 必须与 ``scope`` 绑定的 root 同源；不一致时直接返回 ``unknown``，
    不执行任何 Git 命令。
    """

    captured_at = _utc_timestamp(now)
    try:
        if not isinstance(scope, ReadScope):
            return _unknown(captured_at)
        root_path = Path(os.path.abspath(os.fspath(root)))
        if not root_path.is_dir():
            return _unknown(captured_at)
        # root 与 scope 必须同源：否则可能用 B 的 scope 过滤 A 仓库的路径。
        if root_path.resolve(strict=True) != scope.root:
            return _unknown(captured_at)
        return _collect(
            scope.root,
            scope,
            captured_at=captured_at,
            limits=_coerce_limits(limits),
        )
    except Exception:
        # 采集失败绝不升级成 turn 失败；调用方看到稳定 unknown 摘要。
        return _unknown(captured_at)


def _collect(
    root: Path,
    scope: ReadScope,
    *,
    captured_at: str,
    limits: GitStatusLimits,
) -> GitStatusSummary:
    git = shutil.which("git")
    if not git:
        return _unknown(captured_at)
    base = _base_argv(git, root)

    preflight = _run(base + ("rev-parse", "--is-inside-work-tree"), root, limits)
    if preflight is None or preflight.stdout.strip() != b"true":
        return _unknown(captured_at)

    prefix_result = _run(base + ("rev-parse", "--show-prefix"), root, limits)
    if prefix_result is None:
        return _unknown(captured_at)
    prefix = _parse_prefix(prefix_result.stdout)
    if prefix is None:
        return _unknown(captured_at)

    status_result = _run(
        base
        + (
            "status",
            "--porcelain=v1",
            "-z",
            "--untracked-files=all",
            "--ignore-submodules=all",
            "--",
            ".",
        ),
        root,
        limits,
    )
    if status_result is None:
        return _unknown(captured_at)

    parsed = _parse_status(status_result.stdout, prefix)
    if parsed is None:
        return _unknown(captured_at)
    raw_entries, skipped = parsed

    filtered = _filter_entries(raw_entries, scope)
    entries, truncated = _finalize(filtered, limits)
    return GitStatusSummary(
        captured_at=captured_at,
        status=STATUS_AVAILABLE,
        entries=entries,
        truncated=truncated,
        skipped=skipped,
        reason=None,
    )


def _base_argv(git: str, root: Path) -> tuple[str, ...]:
    """固定只读前缀；模型与配置都无法改写这些参数。"""

    return (
        git,
        "--no-optional-locks",
        "-c", f"core.hooksPath={os.devnull}",
        "-c", "core.fsmonitor=false",
        "-c", "core.untrackedCache=false",
        "-c", "core.pager=cat",
        "-c", "pager.status=false",
        "-c", "color.ui=false",
        "-c", "submodule.recurse=false",
        "-C", os.fspath(root),
    )


def _git_environment() -> dict[str, str]:
    """隔离用户/系统配置，并禁止可选的索引写回与终端交互。"""

    return {
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull,
        "GIT_EXTERNAL_DIFF": "",
        "GIT_PAGER": "cat",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_OPTIONAL_LOCKS": "0",
    }


def _run(
    argv: Sequence[str],
    root: Path,
    limits: GitStatusLimits,
) -> _ProcessResultLike | None:
    """执行一次固定命令；启动失败、超时、非零退出或截断都返回 ``None``。"""

    try:
        result = run_bounded_process(
            root,
            argv,
            timeout_seconds=limits.timeout_seconds,
            max_stdout_bytes=limits.max_stdout_bytes,
            max_stderr_bytes=limits.max_stderr_bytes,
            environment=_git_environment(),
        )
    except Exception:
        return None
    if getattr(result, "start_failed", False) or getattr(result, "timed_out", False):
        return None
    if getattr(result, "exit_code", 0) != 0:
        return None
    stdout = getattr(result, "stdout", b"")
    if not isinstance(stdout, bytes):
        return None
    if getattr(result, "stdout_bytes", len(stdout)) > len(stdout):
        return None
    return result
