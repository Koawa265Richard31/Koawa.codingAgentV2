"""只读 Git 状态的限额收敛与有界渲染：纯函数，无命令执行、无副作用。

- 坏配置回落到默认预算，而不是让采集失败；
- 条目排序、确定性去重并按 ``max_entries`` 截断；
- ``unknown`` 摘要与 UTC 时间戳的稳定构造；
- 文本渲染严格不越过 ``max_chars``，超限追加稳定截断标记。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timezone

from .git_status_model import (
    _DEFAULT_MAX_ENTRIES,
    _DEFAULT_MAX_STDERR_BYTES,
    _DEFAULT_MAX_STDOUT_BYTES,
    _DEFAULT_RENDER_CHARS,
    _DEFAULT_TIMEOUT_SECONDS,
    STATUS_AVAILABLE,
    STATUS_UNKNOWN,
    UNKNOWN_REASON,
    GitStatusEntry,
    GitStatusLimits,
    GitStatusSummary,
)


def render_summary(
    summary: GitStatusSummary,
    *,
    max_chars: int = _DEFAULT_RENDER_CHARS,
) -> str:
    """渲染有界文本；只含时间戳、状态与相对路径，不含 root/stderr。"""

    cap = _render_limit(max_chars)
    if summary.status != STATUS_AVAILABLE:
        header = (
            f"Git status unknown at {summary.captured_at} "
            f"({summary.reason or UNKNOWN_REASON}); continue without git status."
        )
        return header[:cap]

    lines = [
        f"Git status captured at {summary.captured_at} "
        "(read_only; only readable paths):"
    ]
    lines.extend(f"{entry.status} {entry.path}" for entry in summary.entries)
    if summary.truncated:
        lines.append(f"... {len(summary.entries)} entries shown (truncated).")
    return _bounded_lines(lines, cap)


def _finalize(
    entries: Sequence[GitStatusEntry],
    limits: GitStatusLimits,
) -> tuple[tuple[GitStatusEntry, ...], bool]:
    """排序、确定性去重，并按 ``max_entries`` 截断。"""

    unique: dict[tuple[str, str, str], GitStatusEntry] = {}
    for entry in entries:
        key = (entry.path, entry.status, entry.old_path or "")
        unique.setdefault(key, entry)
    ordered = sorted(
        unique.values(),
        key=lambda item: (item.path, item.status, item.old_path or ""),
    )
    truncated = len(ordered) > limits.max_entries
    return tuple(ordered[: limits.max_entries]), truncated


def _coerce_limits(value: object) -> GitStatusLimits:
    """坏配置回落到默认预算，而不是让采集失败；也接受只读 Mapping。"""

    try:
        if isinstance(value, GitStatusLimits):
            source: Mapping[object, object] = {
                "timeout_seconds": value.timeout_seconds,
                "max_stdout_bytes": value.max_stdout_bytes,
                "max_stderr_bytes": value.max_stderr_bytes,
                "max_entries": value.max_entries,
            }
        elif isinstance(value, Mapping):
            source = value
        else:
            return GitStatusLimits()
        timeout = source.get("timeout_seconds", _DEFAULT_TIMEOUT_SECONDS)
    except Exception:
        return GitStatusLimits()
    try:
        if (
            not isinstance(timeout, (int, float))
            or isinstance(timeout, bool)
            or not 0.05 <= float(timeout) <= 60.0
        ):
            timeout = _DEFAULT_TIMEOUT_SECONDS
        return GitStatusLimits(
            timeout_seconds=float(timeout),
            max_stdout_bytes=_positive_int(
                source.get("max_stdout_bytes", _DEFAULT_MAX_STDOUT_BYTES),
                _DEFAULT_MAX_STDOUT_BYTES,
            ),
            max_stderr_bytes=_positive_int(
                source.get("max_stderr_bytes", _DEFAULT_MAX_STDERR_BYTES),
                _DEFAULT_MAX_STDERR_BYTES,
            ),
            max_entries=_non_negative_int(
                source.get("max_entries", _DEFAULT_MAX_ENTRIES),
                _DEFAULT_MAX_ENTRIES,
            ),
        )
    except Exception:
        return GitStatusLimits()


def _positive_int(value: object, default: int) -> int:
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return default


def _non_negative_int(value: object, default: int) -> int:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return default


def _render_limit(value: object) -> int:
    if isinstance(value, int) and not isinstance(value, bool):
        return max(0, value)
    return _DEFAULT_RENDER_CHARS


def _bounded_lines(lines: Sequence[str], max_chars: int) -> str:
    """逐行装配，绝不越过 ``max_chars``；超限时追加稳定截断标记。"""

    kept: list[str] = []
    used = 0
    for line in lines:
        needed = len(line) + (1 if kept else 0)
        if used + needed > max_chars:
            break
        kept.append(line)
        used += needed
    text = "\n".join(kept)
    if len(kept) == len(lines):
        return text
    marker = "... output truncated."
    if not kept:
        return lines[0][:max_chars] if lines else ""
    if len(text) + 1 + len(marker) <= max_chars:
        return text + "\n" + marker
    return text[:max_chars]


def _utc_timestamp(now: datetime | str | None) -> str:
    """UTC ISO-8601 秒级时间戳，固定以 ``Z`` 结尾。"""

    if isinstance(now, datetime):
        value = now
    elif isinstance(now, str):
        try:
            text = now.strip()
            if text.endswith(("Z", "z")):
                text = text[:-1] + "+00:00"
            value = datetime.fromisoformat(text)
        except ValueError:
            value = datetime.now(timezone.utc)
    else:
        value = datetime.now(timezone.utc)
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    else:
        try:
            value = value.astimezone(timezone.utc)
        except (OverflowError, OSError, ValueError):
            value = datetime.now(timezone.utc)
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


def _unknown(captured_at: str) -> GitStatusSummary:
    return GitStatusSummary(
        captured_at=captured_at,
        status=STATUS_UNKNOWN,
        entries=(),
        truncated=False,
        skipped=0,
        reason=UNKNOWN_REASON,
    )
