"""只读 Git 状态摘要：固定参数、无副作用、失败即 ``unknown``。

采集层只做三件事：用固定的只读参数查询 ``rev-parse``/``status``，把仓库相对
路径按用户选择的 root 前缀裁剪，再用 :class:`ReadScope` 过滤成可读范围内的
变化。任何 Git 缺失、预检失败、超时、非零退出、输出截断或解析失败都返回
``status=unknown``；不抛异常、不创建 ``.git``、不失败 turn，也不调用
``init``/``add``/``commit`` 等写操作。

本模块只向下依赖验证执行器与工作区纯模型层，不 import 装配/应用层。
"""

from __future__ import annotations

import os
import shutil
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Final, Protocol

from ...path_rules import InvalidRelativePath, relative_is_within, relative_parts
from ...verification.runner import run_bounded_process
from ...workspace.scope import ReadScope, ScopeError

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

        cap = _render_limit(max_chars)
        if self.status != STATUS_AVAILABLE:
            header = (
                f"Git status unknown at {self.captured_at} "
                f"({self.reason or UNKNOWN_REASON}); continue without git status."
            )
            return header[:cap]

        lines = [
            f"Git status captured at {self.captured_at} "
            "(read_only; only readable paths):"
        ]
        lines.extend(f"{entry.status} {entry.path}" for entry in self.entries)
        if self.truncated:
            lines.append(f"... {len(self.entries)} entries shown (truncated).")
        return _bounded_lines(lines, cap)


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


def _parse_prefix(raw: bytes) -> str | None:
    """解析 ``rev-parse --show-prefix``；返回规范化的 ``pkg/sub/`` 形式。"""

    try:
        text = raw.decode("utf-8", "strict")
    except UnicodeDecodeError:
        return None
    text = text.rstrip("\r\n")
    if not text:
        return ""
    if not text.endswith("/"):
        return None
    try:
        parts = relative_parts(text[:-1])
    except InvalidRelativePath:
        return None
    if not parts:
        return None
    return "/".join(parts) + "/"


def _parse_status(
    raw: bytes,
    prefix: str,
) -> tuple[list[GitStatusEntry], int] | None:
    """解析 ``status --porcelain=v1 -z``；结构损坏返回 ``None``。"""

    if not isinstance(raw, bytes):
        return None
    fields = raw.split(b"\x00")
    if fields and fields[-1] == b"":
        fields.pop()

    entries: list[GitStatusEntry] = []
    skipped = 0
    index = 0
    while index < len(fields):
        field = fields[index]
        index += 1
        if len(field) < 4 or field[2:3] != b" ":
            return None
        try:
            status = field[:2].decode("ascii", "strict")
        except UnicodeDecodeError:
            return None
        if len(status) != 2 or any(char not in _STATUS_CHARS for char in status):
            return None

        old_raw: bytes | None = None
        if "R" in status or "C" in status:
            if index >= len(fields):
                return None
            old_raw = fields[index]
            index += 1

        try:
            raw_path = field[3:].decode("utf-8", "strict")
        except UnicodeDecodeError:
            skipped += 1
            continue
        path, invalid = _normalize_selected(raw_path, prefix)
        if invalid:
            skipped += 1
            continue
        if path is None:
            # 位于所选 root 之外；不生成摘要条目。
            continue

        old_path: str | None = None
        if old_raw is not None:
            try:
                old_text = old_raw.decode("utf-8", "strict")
            except UnicodeDecodeError:
                skipped += 1
            else:
                old_path, old_invalid = _normalize_selected(old_text, prefix)
                if old_invalid:
                    skipped += 1
                    old_path = None
        entries.append(GitStatusEntry(status=status, path=path, old_path=old_path))
    return entries, skipped


def _normalize_selected(
    raw_path: str,
    prefix: str,
) -> tuple[str | None, bool]:
    """剥掉仓库前缀并做共享词法校验；返回 ``(路径, 是否非法)``。"""

    if prefix:
        if not raw_path.startswith(prefix):
            return None, False
        raw_path = raw_path[len(prefix):]
    if not raw_path:
        return None, False
    try:
        parts = relative_parts(raw_path)
    except InvalidRelativePath:
        return None, True
    if not parts:
        return None, True
    return "/".join(parts), False


def _filter_entries(
    entries: Sequence[GitStatusEntry],
    scope: ReadScope,
) -> list[GitStatusEntry]:
    """按读取范围过滤；已删除但仍在范围内的路径按词法包含保留。"""

    kept: list[GitStatusEntry] = []
    for entry in entries:
        path_ok = _path_in_scope(entry.path, scope)
        if entry.old_path is None:
            if path_ok:
                kept.append(entry)
            continue
        old_ok = _path_in_scope(entry.old_path, scope)
        if path_ok:
            kept.append(
                GitStatusEntry(
                    entry.status,
                    entry.path,
                    entry.old_path if old_ok else None,
                )
            )
        elif old_ok:
            # 新路径在范围外、旧路径在范围内：对模型而言是范围内文件被删除。
            kept.append(GitStatusEntry("D ", entry.old_path, None))
    return kept


def _path_in_scope(path: str, scope: ReadScope) -> bool:
    try:
        scope.check(path)
    except ScopeError as error:
        if error.code != "scope_path_not_found":
            return False
        return _lexically_in_scope(path, scope)
    except Exception:
        return False
    return True


def _lexically_in_scope(path: str, scope: ReadScope) -> bool:
    """纯词法包含：等于入口或以「入口 + /」开头；``.`` 匹配全部。"""

    try:
        bases = [entry.value for entry in scope.entries]
        bases.extend(request.path.value for request in scope.approved)
    except Exception:
        return False
    return any(relative_is_within(path, base) for base in bases)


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
