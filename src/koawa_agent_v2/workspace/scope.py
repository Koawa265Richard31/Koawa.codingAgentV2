"""工作区读取范围模型：初始入口、已批准扩围与排除项。

纯模型层：仅依赖标准库、``..path_rules`` 与 ``..approval_decision``（纯值对
象），不向上依赖档位语义层、装配层、授权服务或应用层；不读文件正文、不持久化、
不实现审批引擎。扩围只接受持久审批记录产出的 :class:`ApprovalDecision`，不再
接受裸 ``approved: bool``。可读清单 = 初始入口 ∪ 已批准扩围 − 排除项。入口与
扩围目标按 root 解析后的实际路径校验，后代链接一律拒绝；错误只含稳定、内容无关
的错误码，不回显宿主绝对路径。
"""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Iterable

from ..approval_decision import ApprovalDecision, ApprovalSubjectKind
from ..path_rules import (
    InvalidRelativePath,
    is_link_or_reparse,
    relative_is_within,
    relative_parts,
)

_MAX_PURPOSE_CHARS = 500
_DEFAULT_READABLE_FILE_LIMIT, _HARD_READABLE_FILE_LIMIT = 10_000, 100_000
_GIT_COMPONENTS = frozenset({".git", ".hg", ".svn"})
_VENV_COMPONENTS = frozenset({".venv", "venv", "env", "virtualenv"})
_ENV_FILE_NAMES = frozenset({".env", ".envrc", "env"})
_DB_COMPONENTS = frozenset({"db", "database", "databases", ".db", ".database"})
_DB_SUFFIXES = (".db", ".sqlite", ".sqlite3", ".db3", ".mdb", ".accdb")
_DB_COMPANIONS = tuple(s + t for s in _DB_SUFFIXES for t in ("-wal", "-shm", "-journal"))

class ScopeError(Exception):
    """稳定、内容无关的读取范围错误；正文只含错误码。"""

    def __init__(self, code: str) -> None:
        if not (isinstance(code, str) and 1 <= len(code) <= 96 and all(
                ("a" <= c <= "z") or ("0" <= c <= "9") or c == "_" for c in code)):
            raise ValueError("invalid scope error code")
        self.code = code
        super().__init__(code)

class ScopePathKind(StrEnum):
    """扩围目标或入口的文件系统类型。"""

    FILE = "file"
    DIRECTORY = "directory"

@dataclass(frozen=True, slots=True, order=True)
class ScopePath:
    """工作区相对路径；构造时规范化为 POSIX 形式，不携带宿主绝对路径。"""

    value: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "value", _normalize_relative(self.value))

    @property
    def parts(self) -> tuple[str, ...]:
        """路径组件；root 自身（``"."``）没有组件。"""
        return () if self.value == "." else tuple(self.value.split("/"))

@dataclass(frozen=True, slots=True)
class ScopeExpansionRequest:
    """一次扩围申请：只含相对路径、目标类型和用途，字段均可 JSON 序列化。"""

    path: ScopePath
    kind: ScopePathKind
    purpose: str

    def __post_init__(self) -> None:
        if not isinstance(self.path, ScopePath):
            raise ScopeError("invalid_scope_request")
        if not isinstance(self.kind, ScopePathKind):
            try:
                object.__setattr__(self, "kind", ScopePathKind(self.kind))
            except (TypeError, ValueError):
                raise ScopeError("invalid_scope_kind") from None
        purpose = self.purpose.strip() if isinstance(self.purpose, str) else ""
        if (not purpose or len(purpose) > _MAX_PURPOSE_CHARS
                or any(ord(c) < 32 or ord(c) == 127 for c in purpose)):
            raise ScopeError("invalid_scope_purpose")
        object.__setattr__(self, "purpose", purpose)

    def as_dict(self) -> dict[str, str]:
        """返回可直接 JSON 序列化的字段视图。"""
        return {"path": self.path.value, "kind": self.kind.value, "purpose": self.purpose}

@dataclass(frozen=True, slots=True, repr=False, init=False)
class ReadScope:
    """绑定工作区 root 的读取范围；不可变，扩围返回新实例或原实例。"""

    _root: Path
    _entries: tuple[tuple[ScopePath, ScopePathKind], ...]
    _approved: tuple[ScopeExpansionRequest, ...]
    _max_files: int
    entries: tuple[ScopePath, ...]
    approved: tuple[ScopeExpansionRequest, ...]

    def __init__(self, root: str | os.PathLike[str], entries: Iterable[str | ScopePath] = (),
                 *, max_readable_files: int = _DEFAULT_READABLE_FILE_LIMIT) -> None:
        root_path = _resolve_root(root)
        initial = _validate_entries(root_path, entries)
        limit = _limit(max_readable_files)
        object.__setattr__(self, "_root", root_path)
        object.__setattr__(self, "_entries", initial)
        object.__setattr__(self, "_approved", ())
        object.__setattr__(self, "_max_files", limit)
        object.__setattr__(self, "entries", tuple(item[0] for item in initial))
        object.__setattr__(self, "approved", ())

    def __repr__(self) -> str:
        return f"ReadScope(entries={len(self.entries)}, approved={len(self.approved)})"

    @property
    def root(self) -> Path:
        """绑定并解析后的工作区根目录；仅供上层核对同源，不进入模型可见输出。"""
        return self._root

    def contains(self, path: str | ScopePath) -> bool:
        """布尔查询：非法、不存在、越界、排除或链接路径一律返回 False。"""
        try:
            candidate = _coerce_path(path)
        except ScopeError:
            return False
        if _has_excluded(candidate):
            return False
        try:
            _inspect_target(self._root, candidate, None)
        except ScopeError:
            return False
        return self._contained(candidate)

    def check(self, path: str | ScopePath) -> ScopePath:
        """校验可读性并返回规范化路径；不可读时抛出稳定错误。"""
        candidate = _coerce_path(path)
        if _has_excluded(candidate):
            raise ScopeError("scope_path_excluded")
        _inspect_target(self._root, candidate, None)
        if not self._contained(candidate):
            raise ScopeError("scope_path_not_readable")
        return candidate

    def request_expansion(
        self, path: str | ScopePath, kind: ScopePathKind | str, purpose: str,
    ) -> ScopeExpansionRequest | None:
        """申请扩围；已可读返回 None，其余不可申请的情况直接抛出稳定错误。"""
        candidate = _coerce_path(path)
        request = ScopeExpansionRequest(candidate, kind, purpose)
        if _has_excluded(candidate):
            raise ScopeError("scope_path_excluded")
        _inspect_target(self._root, candidate, request.kind)
        return None if self._contained(candidate) else request

    def apply_expansion(
        self, request: ScopeExpansionRequest, decision: ApprovalDecision,
    ) -> ReadScope:
        """拒绝时原样返回；批准时重新校验并追加，确定性去重。

        决定必须来自持久审批记录（:class:`ApprovalDecision`），且绑定到
        同一份扩围请求；裸布尔值或别的请求的决定一律拒绝。
        """
        if not isinstance(request, ScopeExpansionRequest):
            raise ScopeError("invalid_scope_request")
        if (
            not isinstance(decision, ApprovalDecision)
            or decision.kind is not ApprovalSubjectKind.READ_EXPANSION
            or dict(decision.request) != request.as_dict()
        ):
            raise ScopeError("invalid_scope_approval")
        if not decision.granted:
            return self
        if _has_excluded(request.path):
            raise ScopeError("scope_path_excluded")
        _inspect_target(self._root, request.path, request.kind)
        if self._contained(request.path):
            return self
        grants = tuple(sorted((*self._approved, request),
                              key=lambda item: _path_key(item.path)))
        return self._derive(grants)

    def readable_files(self, *, limit: int | None = None) -> tuple[ScopePath, ...]:
        """枚举可读普通文件，排序、去重；超过上限时抛出稳定错误。"""
        cap = self._max_files if limit is None else _limit(limit)
        found: dict[str, ScopePath] = {}
        for path, kind in self._all_entries():
            if kind is ScopePathKind.FILE:
                self._remember(path, found, cap)
            else:
                self._walk(path, found, cap)
        return tuple(found[key] for key in sorted(found))

    def _all_entries(self) -> tuple[tuple[ScopePath, ScopePathKind], ...]:
        items = {_path_key(p): (p, k) for p, k in self._entries}
        items.update({_path_key(g.path): (g.path, g.kind) for g in self._approved})
        return tuple(items[key] for key in sorted(items))

    def _contained(self, candidate: ScopePath) -> bool:
        for path, kind in self._all_entries():
            if candidate == path or (
                kind is ScopePathKind.DIRECTORY
                and relative_is_within(candidate.value, path.value)
            ):
                return True
        return False

    def _remember(self, path: ScopePath, found: dict[str, ScopePath], cap: int) -> None:
        key = _path_key(path)
        if key not in found:
            found[key] = path
            if len(found) > cap:
                raise ScopeError("scope_file_limit_exceeded")

    def _walk(self, start: ScopePath, found: dict[str, ScopePath], cap: int) -> None:
        pending = [start]
        while pending:
            relative = pending.pop()
            base = self._root if relative.value == "." else self._root.joinpath(*relative.parts)
            try:
                with os.scandir(base) as iterator:
                    children = list(iterator)
            except PermissionError:
                raise ScopeError("scope_path_access_denied") from None
            except OSError:
                raise ScopeError("scope_io_error") from None
            for item in children:
                try:
                    child = ScopePath(item.name if relative.value == "."
                                      else f"{relative.value}/{item.name}")
                    info = item.stat(follow_symlinks=False)
                except (OSError, ScopeError):
                    continue
                if _has_excluded(child) or is_link_or_reparse(info):
                    continue
                if stat.S_ISDIR(info.st_mode):
                    pending.append(child)
                elif stat.S_ISREG(info.st_mode):
                    self._remember(child, found, cap)

    def _derive(self, grants: tuple[ScopeExpansionRequest, ...]) -> ReadScope:
        clone = object.__new__(type(self))
        for name, value in (("_root", self._root), ("_entries", self._entries),
                            ("_approved", grants), ("_max_files", self._max_files),
                            ("entries", self.entries), ("approved", grants)):
            object.__setattr__(clone, name, value)
        return clone

def _resolve_root(root: str | os.PathLike[str]) -> Path:
    try:
        raw = root if isinstance(root, str) else os.fspath(root)
    except TypeError:
        raise ScopeError("invalid_scope_root") from None
    if not isinstance(raw, str) or not raw:
        raise ScopeError("invalid_scope_root")
    try:
        resolved = Path(raw).resolve(strict=True)
    except FileNotFoundError:
        raise ScopeError("scope_root_not_found") from None
    except PermissionError:
        raise ScopeError("scope_root_access_denied") from None
    except ValueError:
        raise ScopeError("invalid_scope_root") from None
    except RuntimeError:
        raise ScopeError("scope_root_invalid") from None
    except OSError:
        raise ScopeError("scope_root_invalid") from None
    if not resolved.is_dir():
        raise ScopeError("scope_root_not_directory")
    return resolved

def _validate_entries(root: Path, entries: Iterable[str | ScopePath]) -> tuple[tuple[ScopePath, ScopePathKind], ...]:
    if isinstance(entries, (str, ScopePath)):
        entries = (entries,)
    try:
        items = list(entries)
    except TypeError:
        raise ScopeError("invalid_scope_entry") from None
    result = {}
    for item in items:
        path = _coerce_path(item)
        if _has_excluded(path):
            raise ScopeError("scope_entry_excluded")
        result[_path_key(path)] = (path, _inspect_target(root, path, None))
    return tuple(result[key] for key in sorted(result))

def _inspect_target(root: Path, path: ScopePath, expected: ScopePathKind | None) -> ScopePathKind:
    current, info = root, None
    for part in path.parts:
        current = current / part
        try:
            info = current.lstat()
        except FileNotFoundError:
            raise ScopeError("scope_path_not_found") from None
        except PermissionError:
            raise ScopeError("scope_path_access_denied") from None
        except OSError:
            raise ScopeError("scope_io_error") from None
        if is_link_or_reparse(info):
            raise ScopeError("scope_path_link_forbidden")
    if info is None:
        try:
            info = root.stat()
        except OSError:
            raise ScopeError("scope_io_error") from None
    actual = (ScopePathKind.DIRECTORY if stat.S_ISDIR(info.st_mode)
              else ScopePathKind.FILE if stat.S_ISREG(info.st_mode) else None)
    if actual is None:
        raise ScopeError("scope_path_unsupported_kind")
    if expected is not None and actual is not expected:
        raise ScopeError("scope_path_kind_mismatch")
    try:
        current.resolve(strict=True).relative_to(root)
    except ValueError:
        raise ScopeError("scope_path_outside") from None
    except OSError:
        raise ScopeError("scope_io_error") from None
    return actual

def _coerce_path(value: str | ScopePath) -> ScopePath:
    return value if isinstance(value, ScopePath) else ScopePath(value)

def _has_excluded(path: ScopePath) -> bool:
    return any(_is_excluded_component(part) for part in path.parts)

def _normalize_relative(value: str) -> str:
    try:
        parts = relative_parts(value)
    except InvalidRelativePath:
        raise ScopeError("invalid_scope_path") from None
    return "/".join(parts) if parts else "."

def _is_excluded_component(name: str) -> bool:
    folded = name.casefold()
    if folded in _GIT_COMPONENTS | _VENV_COMPONENTS | _ENV_FILE_NAMES | _DB_COMPONENTS:
        return True
    return (folded.startswith(".env.") or folded.endswith(".env")
            or folded.endswith(_DB_COMPANIONS) or folded.endswith(_DB_SUFFIXES))

def _path_key(path: ScopePath) -> str:
    return os.path.normcase(path.value)

def _limit(value: int) -> int:
    if (not isinstance(value, int) or isinstance(value, bool)
            or value <= 0 or value > _HARD_READABLE_FILE_LIMIT):
        raise ScopeError("invalid_scope_limit")
    return value
