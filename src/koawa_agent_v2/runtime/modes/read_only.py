"""``read_only`` 工作区档位：入口识别、读取范围与只读目录清单。

本模块只把 Lane A 的纯模型组合成可用的模式对象：

* :func:`discover_entries` 识别业务/测试入口；
* :class:`ReadScope` 负责可读范围、排除项与扩围；
* 本模块负责稳定错误包装、目录清单渲染，以及把工具注册与 Git 状态采集留到
  调用时再延迟 import。

因此模块导入本身不依赖工具层、Git 实现或装配层；所有错误码稳定、内容无关，
正文只含错误码，不回显宿主绝对路径。
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from ...approval_decision import ApprovalDecision
from ...workspace.entry import (
    EntryDiscoveryError,
    EntryScanLimits,
    EntrySelection,
    discover_entries,
)
from ...workspace.scope import (
    ReadScope,
    ScopeError,
    ScopeExpansionRequest,
    ScopePath,
    ScopePathKind,
)
from .wiring import ModeWiring, WiringCall

#: 本档位的机器可校验装配事实：源符号 → 生产调用方。说明文本见模块 docstring。
WIRING: Final[ModeWiring] = ModeWiring(
    mode="read_only",
    production_calls=(
        WiringCall(
            source_module="koawa_agent_v2.runtime.modes.read_only",
            symbol="ReadOnlyMode",
            caller_module="koawa_agent_v2.runtime.assembly",
        ),
        WiringCall(
            source_module="koawa_agent_v2.runtime.modes.read_only",
            symbol="ReadOnlyMode.render_catalog",
            caller_module="koawa_agent_v2.runtime.modes.facade",
        ),
    ),
)

DEFAULT_MAX_READABLE_FILES: Final[int] = 10_000
DEFAULT_CATALOG_MAX_PATHS: Final[int] = 500
DEFAULT_CATALOG_MAX_CHARS: Final[int] = 8_000
_MAX_CODE_CHARS: Final[int] = 96
_FALLBACK_ENTRY: Final[tuple[str, ...]] = (".",)


class ReadOnlyModeError(Exception):
    """稳定、内容无关的只读模式错误；正文只含错误码，不含宿主路径。"""

    def __init__(self, code: str) -> None:
        if not _valid_code(code):
            raise ValueError("invalid read only mode error code")
        self.code = code
        super().__init__(code)


def _valid_code(code: object) -> bool:
    """``[a-z][a-z0-9_]{0,95}``，与工作区纯模型层的错误码保持一致。"""

    if not isinstance(code, str) or not 1 <= len(code) <= _MAX_CODE_CHARS:
        return False
    if not ("a" <= code[0] <= "z"):
        return False
    return all(
        ("a" <= char <= "z") or ("0" <= char <= "9") or char == "_"
        for char in code[1:]
    )


@dataclass(frozen=True, slots=True)
class ReadOnlyMode:
    """绑定 root、入口识别结果与读取范围的只读模式对象；不可变。

    ``root`` 与 ``scope`` 必须指向同一个解析后的目录；直接以不一致的两个来源
    构造时抛出 ``scope_root_mismatch``。
    """

    root: Path
    selection: EntrySelection
    scope: ReadScope

    def __post_init__(self) -> None:
        """保证 ``root`` 与 ``scope`` 同源；两者来自独立参数的调用一律拒绝。"""
        if not isinstance(self.scope, ReadScope):
            raise ReadOnlyModeError("invalid_read_only_scope")
        if not isinstance(self.selection, EntrySelection):
            raise ReadOnlyModeError("invalid_read_only_selection")
        if not isinstance(self.root, (str, os.PathLike)):
            raise ReadOnlyModeError("invalid_read_only_root")
        try:
            resolved = Path(self.root).resolve(strict=True)
        except FileNotFoundError:
            raise ReadOnlyModeError("scope_root_not_found") from None
        except PermissionError:
            raise ReadOnlyModeError("scope_root_access_denied") from None
        except (OSError, ValueError, RuntimeError):
            raise ReadOnlyModeError("scope_root_invalid") from None
        if resolved != self.scope.root:
            raise ReadOnlyModeError("scope_root_mismatch")
        object.__setattr__(self, "root", resolved)

    @property
    def truncated(self) -> bool:
        """入口识别是否因扫描上限而截断。"""

        return self.selection.truncated

    @property
    def wiring(self) -> ModeWiring:
        """本档位的结构化装配声明；与模块级 :data:`WIRING` 是同一对象。"""
        return WIRING

    @classmethod
    def open(
        cls,
        root: str | os.PathLike[str],
        *,
        entry_limits: EntryScanLimits | Mapping[str, int] | None = None,
        max_readable_files: int = DEFAULT_MAX_READABLE_FILES,
    ) -> ReadOnlyMode:
        """识别入口并构造读取范围；任何工作区错误都翻译成稳定错误码。"""

        try:
            selection = discover_entries(root, entry_limits)
        except EntryDiscoveryError as error:
            raise ReadOnlyModeError(error.code) from None

        if selection.fallback_all:
            entries: tuple[str, ...] = _FALLBACK_ENTRY
        else:
            entries = tuple(sorted(set(selection.business) | set(selection.test)))
            if not entries:
                entries = _FALLBACK_ENTRY

        try:
            resolved = Path(root).resolve(strict=True)
        except FileNotFoundError:
            raise ReadOnlyModeError("scope_root_not_found") from None
        except PermissionError:
            raise ReadOnlyModeError("scope_root_access_denied") from None
        except (OSError, ValueError, RuntimeError):
            raise ReadOnlyModeError("scope_root_invalid") from None

        try:
            scope = ReadScope(
                resolved, entries, max_readable_files=max_readable_files
            )
        except ScopeError as error:
            raise ReadOnlyModeError(error.code) from None

        return cls(resolved, selection, scope)

    def check_read(self, path: str | ScopePath) -> ScopePath:
        """校验路径可读并返回规范化相对路径；不可读时抛出稳定错误。"""

        try:
            return self.scope.check(path)
        except ScopeError as error:
            raise ReadOnlyModeError(error.code) from None

    def readable_paths(self, *, limit: int | None = None) -> tuple[ScopePath, ...]:
        """枚举可读普通文件；超过上限时抛出稳定错误。"""

        try:
            return self.scope.readable_files(limit=limit)
        except ScopeError as error:
            raise ReadOnlyModeError(error.code) from None

    def request_expansion(
        self,
        path: str | ScopePath,
        kind: ScopePathKind | str,
        purpose: str,
    ) -> ScopeExpansionRequest | None:
        """申请扩围；已可读返回 ``None``，审批由上层负责。"""

        try:
            return self.scope.request_expansion(path, kind, purpose)
        except ScopeError as error:
            raise ReadOnlyModeError(error.code) from None

    def apply_expansion(
        self,
        request: ScopeExpansionRequest,
        decision: ApprovalDecision,
    ) -> ReadOnlyMode:
        """应用持久审批决定：拒绝返回原实例，批准返回携带新范围的新实例。

        工具注册表的读取 gate 与 Git 状态采集都绑定构造时的 ``scope``；批准
        扩围后调用方必须用本方法返回的新实例替换会话中的 mode，并用新实例
        重新构造注册表/采集摘要，旧实例的授权不会自动生效。

        ``decision`` 只能来自 :class:`ApprovalService` 的持久记录；模式层不再
        接受裸 ``approved: bool``。
        """

        try:
            updated = self.scope.apply_expansion(request, decision)
        except ScopeError as error:
            raise ReadOnlyModeError(error.code) from None
        if updated is self.scope:
            return self
        return ReadOnlyMode(self.root, self.selection, updated)

    def render_catalog(
        self,
        *,
        max_paths: int = DEFAULT_CATALOG_MAX_PATHS,
        max_chars: int = DEFAULT_CATALOG_MAX_CHARS,
    ) -> str:
        """渲染只含相对路径的目录清单；超限时截断并由调用方看到标记。"""

        _require_limit(max_paths)
        _require_limit(max_chars)

        lines = ["read_only_catalog", "entries:"]
        if self.scope.entries:
            lines.extend(f"- {entry.value}" for entry in self.scope.entries)
        else:
            lines.append("- (none)")

        try:
            files = self.scope.readable_files()
        except ScopeError as error:
            lines.append(f"readable_files: unavailable ({error.code})")
            lines.append("note: readable file listing failed; use the entries above")
        else:
            lines.append(f"readable_files: {len(files)}")
            for path in files[:max_paths]:
                lines.append(f"- {path.value}")
            if len(files) > max_paths:
                lines.append(
                    f"truncated: readable_files shown={max_paths} total={len(files)}"
                )

        if self.selection.truncated:
            lines.append("truncated: entry_scan")
        return _bounded_catalog(lines, max_chars)

    def build_tool_registry(
        self,
        *,
        limits: Any = None,
        disclosure_mode: Any = None,
        recipient: Any = None,
    ) -> Any:
        """构造只读工具注册表；工具层实现延迟到调用时导入。"""

        from .read_only_tools import build_read_only_registry

        if disclosure_mode is None:
            return build_read_only_registry(self.root, self.scope, limits=limits)
        return build_read_only_registry(
            self.root,
            self.scope,
            limits=limits,
            disclosure_mode=disclosure_mode,
            recipient=recipient,
        )

    def collect_git_status(self, *, now: Any = None, limits: Any = None) -> Any:
        """采集只读 Git 状态摘要；采集实现延迟到调用时导入。"""

        from .git_status import collect_git_status

        return collect_git_status(self.root, self.scope, now=now, limits=limits)


def apply_read_expansion(
    mode: ReadOnlyMode,
    document: Mapping[str, object],
    decision: ApprovalDecision,
) -> ReadOnlyMode:
    """Adapter used by :mod:`runtime.modes.facade` for read expansion.

    Rebuilds the pure request from the durable approval document and applies
    the typed decision; the mode layer never sees an operator bool.
    """

    request = ScopeExpansionRequest(
        ScopePath(str(document["path"])),
        ScopePathKind(str(document["kind"])),
        str(document["purpose"]),
    )
    return mode.apply_expansion(request, decision)


def _require_limit(value: object) -> None:
    if type(value) is not int or value < 0:
        raise ReadOnlyModeError("invalid_catalog_limit")


def _bounded_catalog(lines: list[str], max_chars: int) -> str:
    """按字符数约束渲染；必要时丢弃尾部行并附加截断标记。"""

    text = "\n".join(lines) + "\n"
    if len(text) <= max_chars:
        return text

    marker = "truncated: catalog_chars"
    if max_chars <= len(marker):
        return marker[:max_chars]

    budget = max_chars - len(marker) - 1  # 保留换行与标记本身
    kept: list[str] = []
    used = 0
    for line in lines:
        needed = len(line) + (1 if kept else 0)
        if used + needed > budget:
            break
        kept.append(line)
        used += needed
    if not kept:
        return marker
    return "\n".join(kept) + "\n" + marker
