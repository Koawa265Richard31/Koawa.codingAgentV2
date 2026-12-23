"""Deterministic host snapshot commits for workspace_write baselines.

只负责用临时 ``GIT_INDEX_FILE`` 把授权路径 stage 成 tree 并生成固定身份/时间的
commit；物理 worktree 与基线编排在 ``write_worktrees``。宿主 index 与工作区不被
写入。被忽略的未跟踪文件只有在授权路径本身被 ignore（即显式授权）时才用
``git add -f`` 纳入。
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path

from ..errors import AgentError
from .subprocesses import BoundedProcessResult, run_bounded
from .write_git import stage_authorized_paths

_SNAPSHOT_NAME = "Seccode Workspace Snapshot"
_SNAPSHOT_EMAIL = "workspace-snapshot@seccode.invalid"
_SNAPSHOT_DATE = "2000-01-01T00:00:00+0000"
_SNAPSHOT_MESSAGE = "seccode workspace baseline snapshot"
_GIT_TIMEOUT_SECONDS = 60
_GIT_OUTPUT_LIMIT = 4 * 1024 * 1024


class SnapshotCommitter:
    """Build a deterministic commit from HEAD + authorized worktree edits."""

    def __init__(self, manager: object) -> None:
        self._manager = manager

    def commit(
        self, head: str, paths: tuple[str, ...], *, commit_required: bool
    ) -> str | None:
        """Return the snapshot commit, or ``None`` when no commit is needed."""

        environment = self._environment({
            "GIT_INDEX_FILE": str(self._temporary_index()),
        })
        try:
            self._checked(environment, "read-tree", head)
            stage_authorized_paths(self._runner(environment), paths)
            tree = self._checked(environment, "write-tree").strip()
            if not _full_commit(tree):
                raise AgentError("workspace_snapshot_failed")
            head_tree = self._checked(
                environment, "rev-parse", head + "^{tree}",
            ).strip()
            if not _full_commit(head_tree):
                raise AgentError("workspace_snapshot_failed")
            if tree == head_tree and not commit_required:
                return None
            commit = self._checked(
                environment, "commit-tree", os.fsdecode(tree), "-p", head,
                "-m", _SNAPSHOT_MESSAGE,
            ).strip()
            if not _full_commit(commit):
                raise AgentError("workspace_snapshot_failed")
            return os.fsdecode(commit)
        finally:
            _cleanup(Path(environment["GIT_INDEX_FILE"]).parent)

    def _temporary_index(self) -> Path:
        managed_root = Path(self._manager.store.managed_root)
        try:
            temporary = Path(tempfile.mkdtemp(
                prefix=".koawa-snapshot-", dir=str(managed_root),
            ))
        except OSError:
            raise AgentError("workspace_snapshot_failed") from None
        return temporary / "index"

    def _runner(self, environment: dict[str, str]) -> SnapshotRunner:
        return SnapshotRunner(self._manager, environment)

    def _environment(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        environment = self._manager.git_environment()
        environment.update({
            "GIT_AUTHOR_NAME": _SNAPSHOT_NAME,
            "GIT_AUTHOR_EMAIL": _SNAPSHOT_EMAIL,
            "GIT_AUTHOR_DATE": _SNAPSHOT_DATE,
            "GIT_COMMITTER_NAME": _SNAPSHOT_NAME,
            "GIT_COMMITTER_EMAIL": _SNAPSHOT_EMAIL,
            "GIT_COMMITTER_DATE": _SNAPSHOT_DATE,
        })
        if extra is not None:
            environment.update(extra)
        return environment

    def _run(
        self, environment: dict[str, str], *arguments: str
    ) -> BoundedProcessResult:
        return self._runner(environment).run(*arguments)

    def _checked(self, environment: dict[str, str], *arguments: str) -> bytes:
        return self._runner(environment).checked(*arguments)


class SnapshotRunner:
    """``GitRunner``-compatible facade carrying snapshot env/identity."""

    def __init__(self, manager: object, environment: dict[str, str]) -> None:
        self._manager = manager
        self._environment = environment

    @property
    def cwd(self) -> Path:
        return self._manager.repo_root

    def run(self, *arguments: str) -> BoundedProcessResult:
        return run_bounded(
            [self._manager.git_binary, "-c", "core.hooksPath=",
             "-c", "commit.gpgsign=false", *arguments],
            cwd=self.cwd,
            environment=self._environment,
            timeout=_GIT_TIMEOUT_SECONDS,
            output_limit=_GIT_OUTPUT_LIMIT,
            failure_code="workspace_snapshot_failed",
            output_limit_code="workspace_snapshot_failed",
        )

    def checked(self, *arguments: str) -> bytes:
        result = self.run(*arguments)
        if result.returncode != 0:
            raise AgentError("workspace_snapshot_failed")
        return result.stdout


def _full_commit(value: object) -> bool:
    if isinstance(value, str):
        try:
            value = value.encode("ascii", "strict")
        except UnicodeError:
            return False
    if not isinstance(value, bytes) or len(value) != 40:
        return False
    return all(character in b"0123456789abcdef" for character in value)


def _cleanup(path: Path) -> None:
    try:
        shutil.rmtree(path)
    except OSError:
        if sys.exc_info()[0] is None:
            raise AgentError("workspace_snapshot_failed") from None


__all__ = ["SnapshotCommitter"]
