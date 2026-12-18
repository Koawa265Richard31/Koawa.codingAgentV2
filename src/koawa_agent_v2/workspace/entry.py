"""工作区入口识别：业务入口与测试入口的纯模型层。

仅依赖标准库与 ``..path_rules``（纯模型层共享规则），不向上依赖档位语义层、
装配层或应用层；不读取文件正文，也不知道授权范围、模式或运行时装配。输出为相对
``root`` 的 POSIX 路径（``"."`` 表示 root 自身），排序去重。测试目录与测试文件名
优先归测试；任意深度的精确业务文件名归业务，否则使用包含 ``.py`` 的源码根。只命中
一类时从候选父目录与 root 做深度 1 的补找，绝不越过 root；两类都未命中时置
``fallback_all``。错误码稳定、与内容无关，异常正文不包含宿主绝对路径。
"""

from __future__ import annotations

import os
import stat
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Final

from ..path_rules import is_link_or_reparse, relative_is_within


BUSINESS_ENTRY_NAMES: Final[frozenset[str]] = frozenset(
    {"main.py", "app.py", "cli.py", "__main__.py", "manage.py", "server.py", "run.py"}
)
TEST_DIRECTORY_NAMES: Final[frozenset[str]] = frozenset({"tests", "test"})
SOURCE_ROOT_NAMES: Final[frozenset[str]] = frozenset({"src", "app", "lib"})

# 仅用于扫描性能；授权与排除规则由范围模型单点负责。
EXCLUDED_DIRECTORY_NAMES: Final[frozenset[str]] = frozenset(
    {
        ".git", ".hg", ".svn", "__pycache__", ".mypy_cache", ".pytest_cache",
        ".ruff_cache", ".tox", ".nox", ".venv", "venv", "env", "virtualenv",
        "node_modules", ".idea", ".vscode", ".cache", "build", "dist",
        "site-packages", ".eggs",
    }
)

DEFAULT_MAX_DEPTH: Final[int] = 32
DEFAULT_MAX_ENTRIES: Final[int] = 20_000
_LIMIT_KEYS: Final[frozenset[str]] = frozenset({"max_depth", "max_entries"})


class EntryDiscoveryError(Exception):
    """稳定、内容无关的入口识别错误；正文只含错误码。"""

    def __init__(self, code: str) -> None:
        if not (isinstance(code, str) and 1 <= len(code) <= 96 and all(
                ("a" <= c <= "z") or ("0" <= c <= "9") or c == "_" for c in code)):
            raise ValueError("invalid entry discovery error code")
        self.code = code
        super().__init__(code)


@dataclass(frozen=True, slots=True)
class EntryScanLimits:
    """扫描上限；超过任一上限时返回已发现候选并置 ``truncated=True``。"""

    max_depth: int = DEFAULT_MAX_DEPTH
    max_entries: int = DEFAULT_MAX_ENTRIES


@dataclass(frozen=True, slots=True)
class EntrySelection:
    """识别结果；``business``/``test`` 为相对 root 的 POSIX 路径，已排序去重。"""

    business: tuple[str, ...]
    test: tuple[str, ...]
    fallback_all: bool
    truncated: bool


def discover_entries(
    root: str | os.PathLike[str],
    limits: EntryScanLimits | Mapping[str, int] | None = None,
) -> EntrySelection:
    """识别 ``root`` 下的业务入口与测试入口；任何越界或 IO 失败都 fail closed。"""

    settings = _normalize_limits(limits)
    absolute_root, root_name = _resolve_root(root)
    if root_name in TEST_DIRECTORY_NAMES:
        # 用户直接选中测试目录：整棵树都属于测试入口，无需再扫描。
        return EntrySelection((), (".",), False, False)

    scan = _scan_tree(absolute_root, root_name, settings)
    business = _business_candidates(scan)
    tests = scan.test_directories | scan.test_files
    if not business and not tests:
        return EntrySelection((), (), True, scan.truncated)

    if not business:
        found, supplement_truncated = _scan_supplement(
            absolute_root, tests, want_test=False, limits=settings
        )
        business |= found
        scan.truncated = scan.truncated or supplement_truncated
    elif not tests:
        found, supplement_truncated = _scan_supplement(
            absolute_root, business, want_test=True, limits=settings
        )
        tests |= found
        scan.truncated = scan.truncated or supplement_truncated

    return EntrySelection(
        _ordered_unique(business), _ordered_unique(tests), False, scan.truncated
    )


class _ScanState:
    __slots__ = (
        "business_files", "test_files", "test_directories",
        "source_roots", "python_directories", "truncated",
    )

    def __init__(self) -> None:
        self.business_files: set[str] = set()
        self.test_files: set[str] = set()
        self.test_directories: set[str] = set()
        self.source_roots: set[str] = set()
        self.python_directories: set[str] = set()
        self.truncated = False


class _Budget:
    """条目预算；耗尽即视为截断。"""

    __slots__ = ("remaining", "truncated")

    def __init__(self, max_entries: int) -> None:
        self.remaining = max_entries
        self.truncated = False

    def take(self) -> bool:
        if self.remaining <= 0:
            self.truncated = True
            return False
        self.remaining -= 1
        return True


def _normalize_limits(
    limits: EntryScanLimits | Mapping[str, int] | None,
) -> EntryScanLimits:
    if limits is None:
        return EntryScanLimits()
    if isinstance(limits, EntryScanLimits):
        max_depth, max_entries = limits.max_depth, limits.max_entries
    elif isinstance(limits, Mapping):
        if set(limits) - _LIMIT_KEYS:
            raise EntryDiscoveryError("entry_limits_invalid")
        max_depth = limits.get("max_depth", DEFAULT_MAX_DEPTH)
        max_entries = limits.get("max_entries", DEFAULT_MAX_ENTRIES)
    else:
        raise EntryDiscoveryError("entry_limits_invalid")
    if type(max_depth) is not int or max_depth < 0:
        raise EntryDiscoveryError("entry_limits_invalid")
    if type(max_entries) is not int or max_entries < 1:
        raise EntryDiscoveryError("entry_limits_invalid")
    return EntryScanLimits(max_depth=max_depth, max_entries=max_entries)


def _resolve_root(root: str | os.PathLike[str]) -> tuple[str, str]:
    try:
        raw = os.fspath(root)
    except TypeError:
        raise EntryDiscoveryError("entry_root_invalid") from None
    if not isinstance(raw, str) or not raw or "\x00" in raw:
        raise EntryDiscoveryError("entry_root_invalid")
    try:
        absolute = os.path.abspath(raw)
        info = os.lstat(absolute)
    except FileNotFoundError:
        raise EntryDiscoveryError("entry_root_missing") from None
    except NotADirectoryError:
        raise EntryDiscoveryError("entry_root_not_directory") from None
    except OSError:
        raise EntryDiscoveryError("entry_root_unreadable") from None
    if is_link_or_reparse(info):
        raise EntryDiscoveryError("entry_root_symlink")
    if not stat.S_ISDIR(info.st_mode):
        raise EntryDiscoveryError("entry_root_not_directory")
    return absolute, os.path.basename(absolute)


def _scan_tree(
    absolute_root: str, root_name: str, limits: EntryScanLimits
) -> _ScanState:
    state = _ScanState()
    under_test_at_root = root_name in TEST_DIRECTORY_NAMES
    if under_test_at_root:
        state.test_directories.add(".")
    if root_name in SOURCE_ROOT_NAMES:
        state.source_roots.add(".")

    budget = _Budget(limits.max_entries)
    # 广度优先保证确定性：先浅层，再逐层深入；同级条目按名称排序。
    queue: list[tuple[str, int, bool]] = [("", 0, under_test_at_root)]
    cursor = 0
    while cursor < len(queue):
        relative_directory, depth, under_test = queue[cursor]
        cursor += 1
        absolute_directory = _absolute_path(absolute_root, relative_directory)
        for entry in _sorted_entries(absolute_directory, relative_directory):
            if not budget.take():
                break
            info = _stat_entry(entry)
            if is_link_or_reparse(info):
                continue
            name = entry.name
            child = _join(relative_directory, name)
            if stat.S_ISDIR(info.st_mode):
                if name in EXCLUDED_DIRECTORY_NAMES:
                    continue
                if not under_test and name in TEST_DIRECTORY_NAMES:
                    state.test_directories.add(child)
                    continue
                if not under_test and name in SOURCE_ROOT_NAMES:
                    state.source_roots.add(child)
                if depth + 1 > limits.max_depth:
                    budget.truncated = True
                    continue
                queue.append((child, depth + 1, under_test))
            elif stat.S_ISREG(info.st_mode) and name.endswith(".py") and not under_test:
                _record_python_ancestors(state.python_directories, relative_directory)
                if _is_test_file(name):
                    state.test_files.add(child)
                elif name in BUSINESS_ENTRY_NAMES:
                    state.business_files.add(child)
        if budget.truncated:
            break

    state.truncated = budget.truncated
    return state


def _business_candidates(scan: _ScanState) -> set[str]:
    if scan.business_files:
        return set(scan.business_files)
    return set(scan.source_roots & scan.python_directories)


def _scan_supplement(
    absolute_root: str,
    seeds: Iterable[str],
    *,
    want_test: bool,
    limits: EntryScanLimits,
) -> tuple[set[str], bool]:
    """从候选父目录与 root 做深度 1 的补找，永不越过 root。"""

    found: set[str] = set()
    budget = _Budget(limits.max_entries)
    for relative_parent in _supplement_parents(seeds):
        if budget.remaining <= 0:
            budget.truncated = True
            break
        absolute_parent = _absolute_path(absolute_root, relative_parent)
        for entry in _sorted_entries(absolute_parent, relative_parent):
            if not budget.take():
                break
            info = _stat_entry(entry)
            if is_link_or_reparse(info):
                continue
            name = entry.name
            child = _join(relative_parent, name)
            if stat.S_ISDIR(info.st_mode):
                if (
                    want_test
                    and name not in EXCLUDED_DIRECTORY_NAMES
                    and name in TEST_DIRECTORY_NAMES
                ):
                    found.add(child)
            elif stat.S_ISREG(info.st_mode) and name.endswith(".py"):
                if want_test and _is_test_file(name):
                    found.add(child)
                elif not want_test and name in BUSINESS_ENTRY_NAMES:
                    found.add(child)
        if budget.truncated:
            break

    return found, budget.truncated


def _supplement_parents(seeds: Iterable[str]) -> tuple[str, ...]:
    parents = {""}
    for seed in seeds:
        if seed != "." and "/" in seed:
            parents.add(seed.rsplit("/", 1)[0])
    return tuple(sorted(parents))


def _sorted_entries(
    absolute_directory: str, relative_directory: str
) -> list[os.DirEntry[str]]:
    try:
        with os.scandir(absolute_directory) as iterator:
            entries = list(iterator)
    except OSError:
        code = "entry_root_unreadable" if relative_directory == "" else "entry_scan_failed"
        raise EntryDiscoveryError(code) from None
    entries.sort(key=lambda entry: entry.name)
    return entries


def _stat_entry(entry: os.DirEntry[str]) -> os.stat_result:
    try:
        return entry.stat(follow_symlinks=False)
    except OSError:
        raise EntryDiscoveryError("entry_scan_failed") from None


def _record_python_ancestors(directories: set[str], relative_directory: str) -> None:
    current = relative_directory
    while True:
        directories.add("." if current == "" else current)
        if current == "":
            return
        current = current.rsplit("/", 1)[0] if "/" in current else ""


def _absolute_path(absolute_root: str, relative: str) -> str:
    if relative in {"", "."}:
        return absolute_root
    parts = relative.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise EntryDiscoveryError("entry_path_invalid")
    return os.path.join(absolute_root, *parts)


def _join(relative_directory: str, name: str) -> str:
    return name if not relative_directory else f"{relative_directory}/{name}"


def _is_test_file(name: str) -> bool:
    return name == "conftest.py" or name.endswith("_test.py") or (
        name.startswith("test_") and name.endswith(".py")
    )


def _ordered_unique(paths: Iterable[str]) -> tuple[str, ...]:
    """排序去重，并剔除已被另一个候选目录覆盖的后代路径。"""
    kept: list[str] = []
    for path in sorted(set(paths)):
        if any(relative_is_within(path, parent) for parent in kept):
            continue
        kept.append(path)
    return tuple(kept)
