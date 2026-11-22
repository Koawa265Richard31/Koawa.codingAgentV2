"""工作区写范围模型：显式写入授权清单与稳定错误码。

本模块只回答"哪些相对路径被授权写"，不读取文件正文、不持久化、不运行测试、
不提供任何默认值。边界、排除项与符号链接/reparse 判定复用
:mod:`koawa_agent_v2.workspace.scope` 的同一份实现；另额外拒绝补丁事务的
内部控制目录。任务级授权与摘要分别见 ``task_grant`` / ``write_digest``。
"""

from __future__ import annotations

import os
import re
import stat
from pathlib import Path
from typing import Any, Iterable

from ..path_rules import is_link_or_reparse, relative_is_within
from .scope import ReadScope, ScopeError, ScopePath, ScopePathKind

# AtomicPatchWorkspace 的内部控制名（editing/transaction.py:47 的
# _CONTROL_NAMES 与 ".koawa-patch-" 前缀）；写范围从不授权它们。
_WRITE_CONTROL_COMPONENTS = frozenset({"__pycache__"})
_WRITE_CONTROL_PREFIX = ".koawa-patch-"

# 与 workspace.merge / workspace.write_back 相同的稳定错误码形状：小写字母开头，
# 仅小写字母/数字/下划线，最长 128。错误码本就与内容无关。
_STABLE_CODE = re.compile(r"[a-z][a-z0-9_]{0,127}")

# ReadScope 的错误码 → 写范围的稳定错误码。source 只会产生这里列出的码；
# 未列出的形状问题统一折叠为 write_scope_path_invalid，避免把内部实现细节
# 泄漏成新的公开契约。
_PATH_ERROR_CODES = {
    "scope_path_excluded": "write_scope_path_excluded",
    "scope_path_link_forbidden": "write_scope_path_link_forbidden",
    "scope_path_not_readable": "write_scope_path_outside",
    "scope_path_outside": "write_scope_path_outside",
    "scope_path_access_denied": "write_scope_path_access_denied",
    "scope_io_error": "write_scope_io_error",
    "scope_path_unsupported_kind": "write_scope_path_unsupported_kind",
    "scope_path_kind_mismatch": "write_scope_path_invalid",
    "invalid_scope_path": "write_scope_path_invalid",
}

_ENTRY_ERROR_CODES = {
    "scope_entry_excluded": "write_scope_entry_excluded",
    "scope_path_link_forbidden": "write_scope_path_link_forbidden",
    "scope_path_not_found": "write_scope_entry_missing",
    "scope_path_access_denied": "write_scope_path_access_denied",
    "scope_io_error": "write_scope_io_error",
    "scope_path_unsupported_kind": "write_scope_entry_unsupported_kind",
    "scope_path_outside": "write_scope_entry_outside",
    "invalid_scope_path": "write_scope_entry_invalid",
}


class WriteScopeError(Exception):
    """稳定、内容无关的写范围错误；正文只含错误码。"""

    def __init__(self, code: str) -> None:
        if not isinstance(code, str) or not _STABLE_CODE.fullmatch(code):
            raise ValueError("invalid write scope error code")
        self.code = code
        super().__init__(code)


class TaskGrantError(WriteScopeError):
    """任务级授权的稳定、内容无关错误；正文只含错误码。"""


class WriteScope:
    """绑定工作区 root 的显式写入授权清单；不可变、不持有文件正文。"""

    __slots__ = ("_root", "_read_scope", "_entries")

    def __init__(
        self,
        root: str | os.PathLike[str],
        entries: Iterable[str | ScopePath] = (),
    ) -> None:
        resolved = _resolve_write_root(root)
        items = _normalize_entries(entries)
        try:
            read_scope = ReadScope(resolved, items)
        except ScopeError as error:
            raise WriteScopeError(_entry_error_code(error.code)) from None
        planned: list[tuple[ScopePath, ScopePathKind]] = []
        for path in read_scope.entries:
            if _is_control_path(path):
                raise WriteScopeError("write_scope_entry_excluded")
            planned.append((path, _entry_kind(resolved, path)))
        self._root = resolved
        self._read_scope = read_scope
        self._entries = tuple(planned)

    @classmethod
    def create(
        cls,
        root: str | os.PathLike[str],
        entries: Iterable[str | ScopePath] = (),
    ) -> WriteScope:
        """创建写范围；空清单是配置错误（``write_scope_empty``）。"""
        return cls(root, entries)

    def __repr__(self) -> str:
        return f"WriteScope(entries={len(self._entries)})"

    @property
    def entries(self) -> tuple[ScopePath, ...]:
        """规范化后的授权写路径，排序去重；不携带宿主绝对路径。"""
        return tuple(path for path, _ in self._entries)

    def contains(self, path: str | ScopePath) -> bool:
        """布尔查询：非法、越界、排除、链接或父目录不合法一律返回 False。"""
        try:
            self.check(path)
        except WriteScopeError:
            return False
        return True

    def check(self, path: str | ScopePath) -> ScopePath:
        """校验可写性并返回规范化路径；不可写时抛出稳定错误。

        已存在的目标按读范围同一套边界/排除/链接规则校验；不存在的目标按
        "父目录在写范围内且确实是目录"校验，从而允许在授权目录下新增文件。
        """
        try:
            candidate = path if isinstance(path, ScopePath) else ScopePath(path)
        except ScopeError:
            raise WriteScopeError("write_scope_path_invalid") from None
        if _is_control_path(candidate):
            raise WriteScopeError("write_scope_path_excluded")
        try:
            return self._read_scope.check(candidate)
        except ScopeError as error:
            if error.code == "scope_path_not_found":
                self._validate_new_target(candidate)
                return candidate
            raise WriteScopeError(_path_error_code(error.code)) from None

    def as_dict(self) -> dict[str, Any]:
        """返回可直接 JSON 序列化的字段视图（只有相对路径）。"""
        return {"entries": [entry.value for entry in self.entries]}

    def _validate_new_target(self, candidate: ScopePath) -> None:
        """新增文件的父目录校验：在范围内、存在、非链接、确实是目录。"""
        parent = _parent_path(candidate)
        try:
            checked_parent = self._read_scope.check(parent)
        except ScopeError as error:
            if error.code == "scope_path_not_found":
                raise WriteScopeError("write_scope_path_parent_missing") from None
            raise WriteScopeError(_path_error_code(error.code)) from None
        target = self._root if not checked_parent.parts else self._root.joinpath(
            *checked_parent.parts
        )
        try:
            info = target.lstat()
        except FileNotFoundError:
            raise WriteScopeError("write_scope_path_parent_missing") from None
        except PermissionError:
            raise WriteScopeError("write_scope_path_access_denied") from None
        except OSError:
            raise WriteScopeError("write_scope_io_error") from None
        if is_link_or_reparse(info):
            raise WriteScopeError("write_scope_path_link_forbidden")
        if not stat.S_ISDIR(info.st_mode):
            raise WriteScopeError("write_scope_path_parent_not_directory")

    def _contains_relative(self, value: str) -> bool:
        """纯词法的范围包含判定（不访问文件系统），供跨 root 摘要使用。

        排除项由摘要函数通过 :class:`ReadScope` 的同一份规则判定；这里只回答
        "相对路径是否落在某个授权条目之下"，因此对 candidate worktree 等
        非宿主 root 同样成立。
        """
        try:
            candidate = ScopePath(value)
        except ScopeError:
            return False
        for path, kind in self._entries:
            if candidate == path:
                return True
            if kind is ScopePathKind.DIRECTORY and relative_is_within(
                candidate.value, path.value
            ):
                return True
        return False


def _resolve_write_root(root: str | os.PathLike[str]) -> Path:
    try:
        raw = root if isinstance(root, str) else os.fspath(root)
    except TypeError:
        raise WriteScopeError("invalid_write_scope_root") from None
    if not isinstance(raw, str) or not raw:
        raise WriteScopeError("invalid_write_scope_root")
    try:
        resolved = Path(raw).resolve(strict=True)
    except FileNotFoundError:
        raise WriteScopeError("write_scope_root_not_found") from None
    except PermissionError:
        raise WriteScopeError("write_scope_root_access_denied") from None
    except (OSError, RuntimeError, ValueError):
        raise WriteScopeError("write_scope_root_invalid") from None
    if not resolved.is_dir():
        raise WriteScopeError("write_scope_root_not_directory")
    return resolved


def _normalize_entries(
    entries: Iterable[str | ScopePath],
) -> tuple[str | ScopePath, ...]:
    if isinstance(entries, (str, ScopePath)):
        entries = (entries,)
    try:
        items = tuple(entries)
    except TypeError:
        raise WriteScopeError("invalid_write_scope_entries") from None
    if not items:
        raise WriteScopeError("write_scope_empty")
    return items


def _entry_kind(root: Path, path: ScopePath) -> ScopePathKind:
    target = root if not path.parts else root.joinpath(*path.parts)
    try:
        info = target.lstat()
    except FileNotFoundError:
        raise WriteScopeError("write_scope_entry_missing") from None
    except PermissionError:
        raise WriteScopeError("write_scope_path_access_denied") from None
    except OSError:
        raise WriteScopeError("write_scope_io_error") from None
    if is_link_or_reparse(info):
        raise WriteScopeError("write_scope_path_link_forbidden")
    if stat.S_ISDIR(info.st_mode):
        return ScopePathKind.DIRECTORY
    if stat.S_ISREG(info.st_mode):
        return ScopePathKind.FILE
    raise WriteScopeError("write_scope_entry_unsupported_kind")


def _parent_path(path: ScopePath) -> ScopePath:
    parts = path.parts
    if len(parts) <= 1:
        return ScopePath(".")
    return ScopePath("/".join(parts[:-1]))


def _is_control_path(path: ScopePath) -> bool:
    return any(
        part.casefold() in _WRITE_CONTROL_COMPONENTS
        or part.casefold().startswith(_WRITE_CONTROL_PREFIX)
        for part in path.parts
    )


def _path_error_code(code: str) -> str:
    return _PATH_ERROR_CODES.get(code, "write_scope_path_invalid")


def _entry_error_code(code: str) -> str:
    return _ENTRY_ERROR_CODES.get(code, "write_scope_entry_invalid")
