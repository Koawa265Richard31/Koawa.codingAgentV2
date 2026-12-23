"""写范围摘要：临时 Git index / 基线 tree 的规范化内容摘要。

摘要只覆盖写范围条目，按 Git 的 clean 过滤器（eol/LFS 等）比较内容，因此宿主
与候选 worktree 的摘要可直接比较。所有写入只发生在系统临时目录；宿主 index、
工作区与 object store 不被改写。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any, Iterable

from .subprocesses import git_environment
from .write_git import (
    GitRunner,
    index_entries,
    stage_authorized_paths,
    tree_entries,
)
from .write_scope_model import WriteScope, WriteScopeError, _is_control_path

_DIGEST_VERSION = 2
_COMMIT = re.compile(r"[0-9a-f]{7,64}")


def write_scope_digest(
    repo_root: str | os.PathLike[str],
    write_scope: WriteScope,
    *,
    snapshot: object | None = None,
    git_binary: str | None = None,
) -> str:
    """写范围内现有普通文件的规范摘要（sha256 十六进制）。

    摘要来自一个临时 Git index：先 ``read-tree HEAD``，再按写范围条目执行与
    快照提交相同的 ``git add -A`` 语义（tracked/未忽略未跟踪/显式授权的忽略
    文件），最后读取 stage-0 的 ``(path, mode, object)``。因此宿主与候选
    worktree 即使存在 ``.gitattributes`` 的 eol/LFS 转换，也按 Git 存储内容
    比较；写入只发生在系统临时目录的 index/object，不触碰宿主 index、工作区
    或 object store。扫描只覆盖写范围条目，范围外的忽略树/大文件不会被读取。
    摘要只包含写范围内、未被排除的普通文件；控制目录永远不进入。任何 Git、
    快照或 IO 失败折叠为 ``write_scope_digest_failed``。

    ``snapshot`` 参数保留为调用兼容位；摘要始终从临时 index 重新计算，避免
    使用可能已过期的原始字节快照。
    """

    if not isinstance(write_scope, WriteScope):
        raise TypeError("write_scope must be WriteScope")
    try:
        root = Path(repo_root).resolve(strict=True)
    except (OSError, TypeError, ValueError):
        raise WriteScopeError("write_scope_digest_failed") from None
    git = locate_git(git_binary)
    if git is None:
        raise WriteScopeError("write_scope_digest_failed")
    paths = tuple(entry.value for entry in write_scope.entries)
    temporary = tempfile.mkdtemp(prefix=".koawa-digest-")
    try:
        os.makedirs(os.path.join(temporary, "objects"), exist_ok=True)
        environment = git_environment(git)
        environment["GIT_INDEX_FILE"] = os.path.join(temporary, "index")
        environment["GIT_OBJECT_DIRECTORY"] = os.path.join(temporary, "objects")
        alternates = _alternate_object_directories(root, git)
        if alternates:
            environment["GIT_ALTERNATE_OBJECT_DIRECTORIES"] = alternates
        runner = GitRunner(git, cwd=root, environment=environment)
        try:
            runner.checked("read-tree", "HEAD")
            stage_authorized_paths(runner, paths)
            entries = index_entries(runner, paths)
        except Exception:
            raise WriteScopeError("write_scope_digest_failed") from None
    finally:
        shutil.rmtree(temporary, ignore_errors=True)
    return _digest_scope_entries(write_scope, entries)


def write_scope_tree_digest(
    repo_root: str | os.PathLike[str],
    write_scope: WriteScope,
    commit: str,
    *,
    git_binary: str | None = None,
) -> str:
    """从已捕获的基线 commit tree 计算同一写范围摘要。"""

    if not isinstance(write_scope, WriteScope):
        raise TypeError("write_scope must be WriteScope")
    if not isinstance(commit, str) or not _COMMIT.fullmatch(commit):
        raise WriteScopeError("write_scope_digest_failed")
    try:
        root = Path(repo_root).resolve(strict=True)
    except (OSError, TypeError, ValueError):
        raise WriteScopeError("write_scope_digest_failed") from None
    git = locate_git(git_binary)
    if git is None:
        raise WriteScopeError("write_scope_digest_failed")
    paths = tuple(entry.value for entry in write_scope.entries)
    runner = GitRunner(git, cwd=root, environment=git_environment(git))
    try:
        entries = tree_entries(runner, commit, paths)
    except Exception:
        raise WriteScopeError("write_scope_digest_failed") from None
    return _digest_scope_entries(write_scope, entries)


def _digest_scope_entries(
    write_scope: WriteScope, entries: Iterable[object]
) -> str:
    documents: list[dict[str, Any]] = []
    for entry in entries:
        path = getattr(entry, "path", None)
        mode = getattr(entry, "mode", None)
        object_id = getattr(entry, "object_id", None)
        if (
            not isinstance(path, str)
            or mode not in (0o100644, 0o100755)
            or not isinstance(object_id, str)
        ):
            continue
        if not write_scope._contains_relative(path):
            continue
        try:
            checked = write_scope.check(path)
        except WriteScopeError as error:
            if error.code == "write_scope_path_excluded":
                continue
            raise WriteScopeError("write_scope_digest_failed") from None
        if _is_control_path(checked):
            continue
        documents.append(
            {"path": checked.value, "mode": int(mode), "object": object_id}
        )
    documents.sort(key=lambda item: item["path"])
    payload = {"version": _DIGEST_VERSION, "entries": documents}
    try:
        encoded = json.dumps(
            payload, ensure_ascii=True, sort_keys=True, separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError, UnicodeError):
        raise WriteScopeError("write_scope_digest_failed") from None
    return hashlib.sha256(encoded).hexdigest()


def locate_git(value: str | None) -> str | None:
    candidate = value or shutil.which("git")
    if not candidate:
        return None
    try:
        resolved = Path(candidate).resolve()
    except (OSError, TypeError, ValueError, RuntimeError):
        return None
    return str(resolved) if resolved.is_file() else None


def _alternate_object_directories(root: Path, git: str) -> str | None:
    try:
        result = GitRunner(git, cwd=root, environment=git_environment(git)).run(
            "rev-parse", "--git-common-dir"
        )
        if result.returncode != 0:
            return None
        raw = result.stdout.strip().decode("utf-8", "strict")
        common = Path(raw)
        if not common.is_absolute():
            common = root / common
        objects = (common / "objects").resolve()
    except Exception:
        return None
    return os.fspath(objects)


__all__ = ["write_scope_digest", "write_scope_tree_digest"]
