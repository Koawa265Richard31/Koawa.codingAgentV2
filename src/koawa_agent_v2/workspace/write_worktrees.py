"""workspace_write 模式的宿主基线与每写代理 worktree 派生。

语义层模块：把宿主当前工作区捕获成一个不可变基线（必要时生成包含授权范围内
未提交修改的快照提交），再通过 :class:`WorktreeManager` 为根代理和每个写子
代理创建彼此独立的 worktree。物理 ``git worktree add/remove``、effect ledger
与 inventory 投影仍由 manager 负责；本模块不新增 effect，也不直接改写宿主。

快照提交由 :mod:`koawa_agent_v2.workspace.write_snapshot` 用 managed_root 下的
临时 ``GIT_INDEX_FILE`` 生成；本模块只负责捕获 prestate、选择基线 commit 与
派生 worktree。宿主 index 与工作区不会被写入。

"显式授权"按路径本身判定：授权目录下的 tracked/未跟踪改动会自动纳入，但被
``.gitignore`` 覆盖的文件只有在 ``authorized_paths`` 里直接点名（文件或目录）
时才会 ``git add -f`` 进入快照；不会因为父目录被授权就把整个忽略树扫进来。
是否需要快照提交由临时 index 写出的 tree 与 ``HEAD^{tree}`` 是否相同决定，
因此"只有显式授权的被忽略文件发生变化"也能被捕获。
"""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from ..errors import AgentError
from ..path_rules import InvalidRelativePath, relative_parts
from .content import capture_repository, repository_identity
from .write_git import GitRunner
from .write_snapshot import SnapshotCommitter
from .worktree import WorktreeManager, is_commit_ref

_BASELINE_CODES = frozenset({
    "workspace_baseline_repository_mismatch",
    "workspace_write_requires_git",
    "workspace_snapshot_changed_during_capture",
    "workspace_snapshot_unsupported_path",
})


@dataclass(frozen=True, slots=True)
class WorkspaceBaseline:
    """一个写代理 worktree 的不可变起点。

    ``commit`` 是新 worktree 的 base；``snapshot_commit`` 是宿主捕获到的快照
    提交（宿主干净时等于 HEAD）；``prestate_digest`` 是捕获时宿主 prestate 的
    摘要，供后续写回阶段做基线匹配；``snapshot`` 表示是否实际生成了快照提交。
    """

    commit: str
    snapshot_commit: str
    prestate_digest: str
    repository_identity_digest: str
    snapshot: bool
    baseline_scope_digest: str | None = None

    def as_dict(self) -> dict[str, object]:
        return {
            "commit": self.commit,
            "snapshot_commit": self.snapshot_commit,
            "prestate_digest": self.prestate_digest,
            "repository_identity_digest": self.repository_identity_digest,
            "snapshot": self.snapshot,
            "baseline_scope_digest": self.baseline_scope_digest,
        }


class WorkspaceWriteWorktrees:
    """Capture one host baseline and derive root/child write worktrees."""

    def __init__(
        self, manager: WorktreeManager, *, owner_id: str = "workspace-write",
    ) -> None:
        if not isinstance(manager, WorktreeManager):
            raise TypeError("manager must be WorktreeManager")
        self.manager = manager
        self.owner_id = owner_id

    def capture_baseline(
        self, *, authorized_paths: tuple[str, ...],
        semantic_command_id: UUID | None = None,
        scope_digest: Callable[[str], str] | None = None,
    ) -> WorkspaceBaseline:
        """Capture the host worktree as a baseline without touching the host.

        ``semantic_command_id`` is accepted for caller/symmetry; the snapshot
        commit itself is deterministic (fixed identity, date and message), so
        a retry over the same content produces the same commit.
        ``scope_digest`` 接收本次基线的 commit（快照提交或 HEAD），供调用方把
        基线写范围摘要绑定到这一次捕获的 tree，而不是稍后重扫可能已变化的宿主。
        """
        paths = _authorized_paths(authorized_paths)
        try:
            return self._capture_baseline(paths, scope_digest)
        except AgentError as error:
            if error.code in _BASELINE_CODES:
                raise
            raise AgentError("workspace_snapshot_failed") from None

    def create_root(
        self, *, agent_id: UUID, run_id: UUID, baseline: WorkspaceBaseline,
        semantic_command_id: UUID | None = None,
    ) -> Path:
        """Create the root write agent's detached worktree from ``baseline``."""
        self._require_baseline(baseline)
        path = self.manager.create(
            agent_id, run_id=run_id, base_commit=baseline.commit,
            write_agent=True,
            snapshot_commit=baseline.snapshot_commit if baseline.snapshot else None,
            semantic_command_id=semantic_command_id,
        )
        return self._postcheck(path, baseline)

    def create_child(
        self, *, parent_agent_id: UUID, agent_id: UUID, run_id: UUID,
        baseline: WorkspaceBaseline, base_commit: str | None = None,
        semantic_command_id: UUID | None = None,
    ) -> Path:
        """Create an independent worktree for one write-capable child agent.

        ``parent_agent_id`` must name a prepared (active, effect-backed) write
        agent; a child cannot be derived from an unknown or reaped parent.
        The physical path is derived from the child's own agent/run identity so
        siblings never share a directory.  An optional ``base_commit`` pins
        the child beyond the parent's baseline and must descend from the
        parent's captured ``snapshot_commit``.
        """
        if not isinstance(parent_agent_id, UUID):
            raise AgentError("invalid_workspace_identity")
        self._require_prepared_parent(parent_agent_id)
        derived = self.derive_child_baseline(baseline, base_commit=base_commit)
        path = self.manager.create(
            agent_id, run_id=run_id, base_commit=derived.commit,
            write_agent=True,
            snapshot_commit=derived.snapshot_commit if derived.snapshot else None,
            semantic_command_id=semantic_command_id,
        )
        return self._postcheck(path, derived)

    def derive_child_baseline(
        self, parent: WorkspaceBaseline, *, base_commit: str | None = None,
    ) -> WorkspaceBaseline:
        """Derive a child baseline from the parent's snapshot.

        The child keeps the parent's captured snapshot/prestate identity.  A
        parent may pin an explicit ``base_commit`` (for example the root
        worktree's HEAD); it must descend from the captured snapshot.
        """
        self._require_baseline(parent)
        if base_commit is None:
            commit = parent.commit
        else:
            if not is_commit_ref(base_commit):
                raise AgentError("workspace_worktree_baseline_mismatch")
            if not self._ancestor(parent.snapshot_commit, base_commit):
                raise AgentError("workspace_worktree_baseline_mismatch")
            commit = base_commit
        return WorkspaceBaseline(
            commit=commit,
            snapshot_commit=parent.snapshot_commit,
            prestate_digest=parent.prestate_digest,
            repository_identity_digest=parent.repository_identity_digest,
            snapshot=parent.snapshot,
            baseline_scope_digest=parent.baseline_scope_digest,
        )

    def reap(self, agent_id: UUID, run_id: UUID, reason: str = "completed"):
        """Delegate physical removal to the manager's effect-ledgered path."""
        return self.manager.reap(agent_id, run_id=run_id, reason=reason)

    def _capture_baseline(
        self,
        paths: tuple[str, ...],
        scope_digest: Callable[[str], str] | None,
    ) -> WorkspaceBaseline:
        root = self.manager.repo_root
        git = self.manager.git_binary
        self._require_head()
        identity = repository_identity(root, git_binary=git)
        if identity != self.manager.repository_identity_digest:
            raise AgentError("workspace_baseline_repository_mismatch")
        prefixes = tuple(os.fsencode(path) for path in paths)
        # Observe status before the coherent capture so any index stat-cache
        # refresh happens outside the prestate fence.  A dirty host needs a
        # snapshot commit even when no authorized path changed: the worktree
        # manager only accepts a write worktree on a dirty host when the
        # caller presents the captured snapshot it started from.
        dirty = bool(self.manager.user_worktree_dirty())
        host = capture_repository(root, git_binary=git, include_prefixes=prefixes)
        head = host.prestate.head_commit
        snapshot_commit = SnapshotCommitter(self.manager).commit(
            head, paths, commit_required=dirty
        )
        # The prestate fence covers both shapes: a clean host that needs no
        # snapshot still records a prestate digest, and it must not have moved
        # while the authorized tree was being computed.
        after = capture_repository(root, git_binary=git, include_prefixes=prefixes)
        if after.prestate.prestate_digest != host.prestate.prestate_digest:
            raise AgentError("workspace_snapshot_changed_during_capture")
        digest: str | None = None
        baseline_commit = snapshot_commit if snapshot_commit is not None else head
        if scope_digest is not None:
            try:
                digest = scope_digest(baseline_commit)
            except Exception:
                raise AgentError("workspace_snapshot_failed") from None
            if not isinstance(digest, str):
                raise AgentError("workspace_snapshot_failed")
        if snapshot_commit is None:
            return WorkspaceBaseline(
                commit=head,
                snapshot_commit=head,
                prestate_digest=host.prestate.prestate_digest,
                repository_identity_digest=self.manager.repository_identity_digest,
                snapshot=False,
                baseline_scope_digest=digest,
            )
        return WorkspaceBaseline(
            commit=snapshot_commit,
            snapshot_commit=snapshot_commit,
            prestate_digest=host.prestate.prestate_digest,
            repository_identity_digest=self.manager.repository_identity_digest,
            snapshot=True,
            baseline_scope_digest=digest,
        )

    def _require_head(self) -> str:
        result = self._git_runner().run("rev-parse", "--verify", "HEAD")
        if result.returncode != 0:
            raise AgentError("workspace_write_requires_git")
        head = result.stdout.strip().decode("ascii", "replace")
        if not _full_commit(head):
            raise AgentError("workspace_write_requires_git")
        return head

    def _postcheck(self, path: Path, baseline: WorkspaceBaseline) -> Path:
        try:
            resolved = Path(path).resolve()
            inside = self._inside_managed(resolved)
        except (OSError, ValueError):
            raise AgentError("workspace_worktree_postcheck_failed") from None
        if not inside:
            raise AgentError("workspace_worktree_postcheck_failed")
        result = self._git_runner(resolved).run("rev-parse", "HEAD")
        if result.returncode != 0:
            raise AgentError("workspace_worktree_postcheck_failed")
        head = result.stdout.strip().decode("ascii", "replace")
        if head != baseline.commit:
            raise AgentError("workspace_worktree_postcheck_failed")
        return resolved

    def _inside_managed(self, path: Path) -> bool:
        root = self.manager.store.managed_root
        try:
            path.relative_to(root)
        except ValueError:
            return False
        return path != root

    def _require_baseline(self, baseline: object) -> None:
        """Reject forged/foreign baselines before any physical Git command.

        A baseline must come from this repository's manager, carry full commit
        ids, and (when it pins a base beyond the captured snapshot) that base
        must descend from ``snapshot_commit``.  Anything else is reported as
        ``workspace_worktree_baseline_mismatch`` rather than surfacing a raw
        Git error or silently creating a worktree at an unrelated commit.
        """
        if not isinstance(baseline, WorkspaceBaseline):
            raise TypeError("baseline must be WorkspaceBaseline")
        if (
            baseline.repository_identity_digest
            != self.manager.repository_identity_digest
            or not _full_commit(baseline.commit)
            or not _full_commit(baseline.snapshot_commit)
        ):
            raise AgentError("workspace_worktree_baseline_mismatch")
        if baseline.commit != baseline.snapshot_commit and not self._ancestor(
            baseline.snapshot_commit, baseline.commit
        ):
            raise AgentError("workspace_worktree_baseline_mismatch")

    def _require_prepared_parent(self, parent_agent_id: UUID) -> None:
        """A child may only descend from an active, effect-backed parent."""
        record = self.manager.store.load(parent_agent_id)
        if (
            record is None
            or record.state != "active"
            or record.effect_id is None
            or record.legacy_unverified
        ):
            raise AgentError("workspace_worktree_parent_missing")

    def _ancestor(self, ancestor: str, descendant: str) -> bool:
        try:
            return self.manager.is_ancestor(ancestor, descendant)
        except AgentError:
            # A missing/ambiguous commit is a baseline mismatch, not a Git
            # infrastructure result the caller could retry blindly.
            raise AgentError("workspace_worktree_baseline_mismatch") from None

    def _git_runner(self, cwd: Path | None = None) -> GitRunner:
        return GitRunner(
            self.manager.git_binary,
            cwd=cwd or self.manager.repo_root,
            environment=self.manager.git_environment(),
        )


def _authorized_paths(values: tuple[str, ...]) -> tuple[str, ...]:
    """Validate caller-supplied relative paths and normalize to POSIX form."""
    if not isinstance(values, tuple):
        raise TypeError("authorized_paths must be a tuple")
    normalized: list[str] = []
    for value in values:
        try:
            parts = relative_parts(value)
        except InvalidRelativePath:
            raise AgentError("workspace_snapshot_unsupported_path") from None
        normalized.append("/".join(parts) if parts else ".")
    return tuple(dict.fromkeys(normalized))


def _full_commit(value: object) -> bool:
    if isinstance(value, str):
        try:
            value = value.encode("ascii", "strict")
        except UnicodeError:
            return False
    if not isinstance(value, bytes) or len(value) != 40:
        return False
    return all(character in b"0123456789abcdef" for character in value)


__all__ = ["WorkspaceBaseline", "WorkspaceWriteWorktrees"]
