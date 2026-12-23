"""Git-backed helpers shared by the workspace_write baseline and digests.

本模块只封装两类低层操作：

* 在调用方提供的临时 index / object 目录下，按授权路径把工作树内容 stage 到
  Git index（复用 ``git add -A`` 的 ignore/删除语义与 clean 过滤器）；
* 读取 index/tree 的 ``(path, mode, object)`` 条目，作为写范围摘要的规范输入。

宿主 ``.git/index`` 与工作区不会被写入；摘要路径使用临时 object 目录，连
loose object 也不落到宿主 object store。错误只以稳定 ``AgentError`` 码上抛，
由调用方翻译成自己的命名空间。
"""

from __future__ import annotations

import hashlib
import re
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

from ..errors import AgentError
from .subprocesses import BoundedProcessResult, git_environment, run_bounded

GIT_TIMEOUT_SECONDS = 60
GIT_OUTPUT_LIMIT = 64 * 1024 * 1024

_OBJECT_ID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?\Z")


@dataclass(frozen=True, slots=True)
class IndexEntry:
    """一个 stage-0 index/tree blob 条目；``mode`` 为八进制整数。"""

    path: str
    mode: int
    object_id: str


class GitRunner:
    """固定 git 可执行文件、cwd 与环境的最小命令封装。"""

    def __init__(
        self,
        git_binary: str,
        *,
        cwd: Path,
        environment: dict[str, str],
        output_limit: int = GIT_OUTPUT_LIMIT,
    ) -> None:
        self.git_binary = git_binary
        self.cwd = cwd
        self.environment = environment
        self.output_limit = output_limit

    def run(
        self, *arguments: str, input_bytes: bytes | None = None
    ) -> BoundedProcessResult:
        return run_bounded(
            [self.git_binary, "-c", "core.hooksPath=", *arguments],
            cwd=self.cwd,
            environment=self.environment,
            timeout=GIT_TIMEOUT_SECONDS,
            output_limit=self.output_limit,
            failure_code="workspace_snapshot_failed",
            output_limit_code="workspace_snapshot_failed",
            input_bytes=input_bytes,
        )

    def checked(self, *arguments: str, input_bytes: bytes | None = None) -> bytes:
        result = self.run(*arguments, input_bytes=input_bytes)
        if result.returncode != 0:
            raise AgentError("workspace_snapshot_failed")
        return result.stdout


def stage_authorized_paths(
    runner: GitRunner, paths: tuple[str, ...]
) -> None:
    """Stage authorized paths into the runner's temporary index.

    语义与旧 ``git add -A -- <path>`` 循环一致：tracked/未忽略未跟踪文件进入
    index；路径本身被 ignore 时用 ``-f`` 纳入整棵显式授权子树；缺失的 tracked
    文件由 ``git add -A`` 删除。调用方负责先 ``read-tree``。
    """

    for path in paths:
        if not _present_or_tracked(runner, path):
            continue
        ignored = _is_ignored(runner, path)
        added = runner.run("add", "-A", "--", path)
        if added.returncode == 0 and not ignored:
            continue
        if added.returncode != 0 and not ignored:
            raise AgentError("workspace_snapshot_unsupported_path")
        forced = runner.run("add", "-A", "-f", "--", path)
        if forced.returncode != 0:
            raise AgentError("workspace_snapshot_unsupported_path")


def index_entries(runner: GitRunner, paths: tuple[str, ...]) -> tuple[IndexEntry, ...]:
    """Read stage-0 index entries under ``paths``."""

    raw = runner.checked("ls-files", "-s", "-z", "--", *paths)
    entries: list[IndexEntry] = []
    for item in raw.split(b"\x00"):
        if not item:
            continue
        try:
            metadata, raw_path = item.split(b"\t", 1)
            mode_text, object_id, stage = metadata.split(b" ", 2)
        except ValueError:
            raise AgentError("workspace_snapshot_failed") from None
        if stage != b"0":
            continue
        try:
            mode = int(mode_text, 8)
            path = raw_path.decode("utf-8", "strict")
            object_text = object_id.decode("ascii", "strict")
        except (UnicodeError, ValueError):
            raise AgentError("workspace_snapshot_unsupported_path") from None
        if not _OBJECT_ID.fullmatch(object_text):
            raise AgentError("workspace_snapshot_failed")
        entries.append(IndexEntry(path, mode, object_text))
    entries.sort(key=lambda item: item.path)
    return tuple(entries)


def tree_entries(
    runner: GitRunner, commit: str, paths: tuple[str, ...]
) -> tuple[IndexEntry, ...]:
    """Read blob entries from ``commit``'s tree under ``paths``."""

    raw = runner.checked("ls-tree", "-r", "-z", commit, "--", *paths)
    entries: list[IndexEntry] = []
    for item in raw.split(b"\x00"):
        if not item:
            continue
        try:
            metadata, raw_path = item.split(b"\t", 1)
            mode_text, kind, object_id = metadata.split(b" ", 2)
        except ValueError:
            raise AgentError("workspace_snapshot_failed") from None
        if kind != b"blob":
            continue
        try:
            mode = int(mode_text, 8)
            path = raw_path.decode("utf-8", "strict")
            object_text = object_id.decode("ascii", "strict")
        except (UnicodeError, ValueError):
            raise AgentError("workspace_snapshot_unsupported_path") from None
        if not _OBJECT_ID.fullmatch(object_text):
            raise AgentError("workspace_snapshot_failed")
        entries.append(IndexEntry(path, mode, object_text))
    entries.sort(key=lambda item: item.path)
    return tuple(entries)


def normalized_content_sha256(
    repo_root: Path,
    relative_path: str,
    data: bytes,
    *,
    git_binary: str | None = None,
) -> str | None:
    """Return ``sha256`` of the content Git would store for ``relative_path``.

    Clean filters (``text``/``eol``/custom LFS) are applied through
    ``git hash-object --path``；object 写入临时 ``GIT_OBJECT_DIRECTORY``，宿主
    object store 不被污染。任何 Git 失败返回 ``None``，由调用方 fail closed。
    """

    git = _locate_git(git_binary)
    if git is None:
        return None
    temporary = tempfile.mkdtemp(prefix=".koawa-normalize-")
    try:
        objects = Path(temporary) / "objects"
        objects.mkdir()
        environment = git_environment(git)
        environment["GIT_OBJECT_DIRECTORY"] = str(objects)
        runner = GitRunner(git, cwd=repo_root, environment=environment)
        try:
            object_id = runner.checked(
                "hash-object", "-w", "--stdin", f"--path={relative_path}",
                input_bytes=data,
            ).strip().decode("ascii", "strict")
            if not _OBJECT_ID.fullmatch(object_id):
                return None
            blob = runner.checked("cat-file", "blob", object_id)
        except (AgentError, UnicodeError, ValueError):
            return None
        return hashlib.sha256(blob).hexdigest()
    finally:
        shutil.rmtree(temporary, ignore_errors=True)


def _present_or_tracked(runner: GitRunner, path: str) -> bool:
    target = runner.cwd if path == "." else runner.cwd / path
    if target.exists() or target.is_symlink():
        return True
    result = runner.run("ls-files", "-z", "--", path)
    if result.returncode != 0:
        raise AgentError("workspace_snapshot_failed")
    return bool(result.stdout)


def _is_ignored(runner: GitRunner, path: str) -> bool:
    result = runner.run("check-ignore", "--quiet", "--", path)
    if result.returncode == 0:
        return True
    if result.returncode == 1:
        return False
    raise AgentError("workspace_snapshot_failed")


def _locate_git(value: str | None) -> str | None:
    candidate = value or shutil.which("git")
    if not candidate:
        return None
    try:
        resolved = Path(candidate).resolve()
    except (OSError, TypeError, ValueError, RuntimeError):
        return None
    return str(resolved) if resolved.is_file() else None


__all__ = [
    "GIT_OUTPUT_LIMIT",
    "GIT_TIMEOUT_SECONDS",
    "GitRunner",
    "IndexEntry",
    "index_entries",
    "normalized_content_sha256",
    "stage_authorized_paths",
    "tree_entries",
]
