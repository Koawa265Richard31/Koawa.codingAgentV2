"""只读 Git 状态的纯模型层：公开常量、采集预算与可序列化摘要。

本模块只依赖标准库，是``git_status`` 拆分后的最底层：解析器、渲染器与采集
入口都从这里的模型出发，模型层不反向依赖它们。摘要的文本渲染落在
:mod:`~koawa_agent_v2.runtime.modes.git_status_render`，此处用延迟导入委托，
保证单独导入本模块不会拉起渲染/采集实现。

``status=unknown`` 的失败语义由模型字段承载：``reason`` 恒为稳定码
``git_status_unknown``，不含任何路径或 stderr 内容。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final, Protocol

KIND: Final[str] = "read_only_git_status"
STATUS_AVAILABLE: Final[str] = "available"
STATUS_UNKNOWN: Final[str] = "unknown"
UNKNOWN_REASON: Final[str] = "git_status_unknown"

_DEFAULT_TIMEOUT_SECONDS: Final[float] = 5.0
_DEFAULT_MAX_STDOUT_BYTES: Final[int] = 4_000_000
_DEFAULT_MAX_STDERR_BYTES: Final[int] = 32_768
_DEFAULT_MAX_ENTRIES: Final[int] = 500
_DEFAULT_RENDER_CHARS: Final[int] = 4_000

# porcelain v1 X/Y columns, including unmerged (U) and untracked/ignored.
_STATUS_CHARS: Final[frozenset[str]] = frozenset(" MADRCUT?!")


class _ProcessResultLike(Protocol):
    """``verification.runner`` 结果的只读结构视图；避免依赖其私有类型。"""

    exit_code: int | None
    timed_out: bool
    start_failed: bool
    stdout: bytes
    stdout_bytes: int


@dataclass(frozen=True, slots=True)
class GitStatusLimits:
    """采集预算；只影响本次摘要，不改变固定参数。"""

    timeout_seconds: float = _DEFAULT_TIMEOUT_SECONDS
    max_stdout_bytes: int = _DEFAULT_MAX_STDOUT_BYTES
    max_stderr_bytes: int = _DEFAULT_MAX_STDERR_BYTES
    max_entries: int = _DEFAULT_MAX_ENTRIES


@dataclass(frozen=True, slots=True)
class GitStatusEntry:
    """一个工作树变化；``path`` 是相对所选 root 的 POSIX 路径。"""

    status: str
    path: str
    old_path: str | None = None

    def as_dict(self) -> dict[str, object]:
        """返回可直接 JSON 序列化的字段视图。"""

        return {
            "status": self.status,
            "path": self.path,
            "old_path": self.old_path,
        }


@dataclass(frozen=True, slots=True)
class GitStatusSummary:
    """一次采集的结果；失败时 ``status=unknown`` 且 ``reason`` 稳定。"""

    captured_at: str
    status: str
    entries: tuple[GitStatusEntry, ...] = ()
    truncated: bool = False
    skipped: int = 0
    reason: str | None = None

    def as_dict(self) -> dict[str, object]:
        """返回可直接 JSON 序列化的摘要。"""

        return {
            "kind": KIND,
            "captured_at": self.captured_at,
            "status": self.status,
            "entries": [entry.as_dict() for entry in self.entries],
            "truncated": self.truncated,
            "skipped": self.skipped,
            "reason": self.reason,
        }

    def render(self, *, max_chars: int = _DEFAULT_RENDER_CHARS) -> str:
        """渲染有界文本；只含时间戳、状态与相对路径，不含 root/stderr。"""

        # 渲染实现属于 renderer 层；延迟导入避免模型层反向依赖渲染层。
        from .git_status_render import render_summary

        return render_summary(self, max_chars=max_chars)
