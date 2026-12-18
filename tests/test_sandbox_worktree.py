"""`sandbox_write` 候选物化/基线与可写挂载开关的单元测试。

覆盖工作单测试矩阵：普通文件夹、已有 Git 工作树中的未提交修改、排除项、
复制期间源变化与链接、差异与 patch 摘要、挂载参数、私有根安全性。测试不启动
Docker、不联网；缺少 Git 时整组跳过。宿主文件在整个过程中必须保持原字节与
原 mtime，且宿主绝不出现新的 ``.git``。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from uuid import uuid4

from koawa_agent_v2.sandbox.protocol import (
    SandboxAllocation,
    SandboxCommandProfile,
    SandboxError,
    SandboxLimits,
)
from koawa_agent_v2.sandbox.runtime import (
    DockerCommandRunner,
    _container_security_matches,
    resolve_workspace_mount,
    workspace_mount_argument,
)
from koawa_agent_v2.workspace import sandbox_write
from koawa_agent_v2.workspace.sandbox_write import (
    SandboxWriteError,
    materialize_sandbox_candidate,
)
from koawa_agent_v2.workspace.scope import ReadScope, ScopePath


GIT = shutil.which("git")


def _sha256(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _git_environment() -> dict[str, str]:
    environment = {
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "LC_ALL": "C",
        "GIT_AUTHOR_NAME": "Koawa Test",
        "GIT_AUTHOR_EMAIL": "test@koawa.invalid",
        "GIT_AUTHOR_DATE": "2000-01-01T00:00:00+0000",
        "GIT_COMMITTER_NAME": "Koawa Test",
        "GIT_COMMITTER_EMAIL": "test@koawa.invalid",
        "GIT_COMMITTER_DATE": "2000-01-01T00:00:00+0000",
    }
    for name in (
        "PATH",
        "SYSTEMROOT",
        "WINDIR",
        "COMSPEC",
        "TEMP",
        "TMP",
        "USERPROFILE",
        "HOME",
    ):
        value = os.environ.get(name)
        if value:
            environment[name] = value
    return environment


def _git(root: Path, *arguments: str, input_bytes: bytes | None = None) -> bytes:
    assert GIT is not None
    completed = subprocess.run(
        (GIT, *arguments),
        cwd=root,
        input=input_bytes,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=_git_environment(),
        check=False,
    )
    if completed.returncode != 0:
        raise AssertionError(
            "git failed: "
            + completed.stderr.decode("utf-8", "replace")
        )
    return completed.stdout


def _show(root: Path, reference: str, path: str) -> bytes:
    return _git(root, "show", f"{reference}:{path}")


def _file_states(root: Path) -> dict[str, tuple[str, int]]:
    states: dict[str, tuple[str, int]] = {}
    for path in root.rglob("*"):
        if path.is_file():
            relative = path.relative_to(root).as_posix()
            states[relative] = (_sha256(path.read_bytes()), path.stat().st_mtime_ns)
    return states


def _tree_digest(root: Path) -> list[tuple[str, str]]:
    values: list[tuple[str, str]] = []
    for path in root.rglob("*"):
        if path.is_file():
            values.append(
                (
                    path.relative_to(root).as_posix(),
                    _sha256(path.read_bytes()),
                )
            )
    return sorted(values)


def _create_link(target: Path, link: Path) -> bool:
    """Create a symlink, or a Windows directory junction when unprivileged."""

    try:
        os.symlink(target, link, target_is_directory=True)
        return True
    except (OSError, NotImplementedError):
        pass
    if os.name != "nt":
        return False
    completed = subprocess.run(
        ("cmd", "/c", "mklink", "/J", str(link), str(target)),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    return completed.returncode == 0


@unittest.skipUnless(GIT, "git executable required")
class SandboxCandidateTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name)
        self.host = self.base / "host"
        self.private = self.base / "private"
        self.host.mkdir()

    def _materialize(self, private: Path | None = None):
        return materialize_sandbox_candidate(
            self.host,
            ReadScope(self.host, ["."]),
            self.private if private is None else private,
        )

    def test_plain_folder_baseline_uses_current_bytes_and_host_is_untouched(self):
        (self.host / "src").mkdir()
        (self.host / "src" / "app.py").write_bytes(b"print('hello')\n")
        (self.host / "notes.txt").write_bytes(b"line1\nline2\n")
        (self.host / ".gitattributes").write_bytes(b"*.txt text eol=crlf\n")
        before = _file_states(self.host)

        candidate = self._materialize()

        self.assertFalse((self.host / ".git").exists())
        self.assertTrue((self.private / ".git").is_dir())
        self.assertEqual(
            b"print('hello')\n",
            _show(self.private, candidate.baseline_ref, "src/app.py"),
        )
        # .gitattributes must not rewrite baseline bytes (no CRLF conversion).
        self.assertEqual(
            b"line1\nline2\n",
            _show(self.private, candidate.baseline_ref, "notes.txt"),
        )
        entries = {entry.path: entry for entry in candidate.base_snapshot}
        self.assertEqual(_sha256(b"line1\nline2\n"), entries["notes.txt"].sha256)
        self.assertEqual(_sha256(b"line1\nline2\n"), entries["notes.txt"].sha256)
        self.assertEqual(before, _file_states(self.host))

    def test_worktree_uncommitted_bytes_enter_baseline_and_host_git_is_untouched(self):
        (self.host / "tracked.txt").write_bytes(b"committed\n")
        (self.host / "untracked.txt").write_bytes(b"untracked\n")
        _git(self.host, "init", "--quiet", ".")
        _git(self.host, "add", "tracked.txt")
        _git(self.host, "commit", "--quiet", "-m", "base")
        (self.host / "tracked.txt").write_bytes(b"modified-but-uncommitted\n")
        head_bytes = _show(self.host, "HEAD", "tracked.txt")
        git_digest = _tree_digest(self.host / ".git")

        candidate = self._materialize()

        baseline = _show(self.private, candidate.baseline_ref, "tracked.txt")
        self.assertEqual(b"modified-but-uncommitted\n", baseline)
        self.assertNotEqual(head_bytes, baseline)
        self.assertEqual(
            b"untracked\n",
            _show(self.private, candidate.baseline_ref, "untracked.txt"),
        )
        self.assertEqual(git_digest, _tree_digest(self.host / ".git"))

    def test_exclusions_and_outside_scope_files_do_not_enter_candidate(self):
        (self.host / "src").mkdir()
        (self.host / "other").mkdir()
        (self.host / "src" / "app.py").write_bytes(b"app\n")
        (self.host / "other" / "secret.txt").write_bytes(b"secret\n")
        (self.host / ".env").write_bytes(b"SECRET=1\n")
        (self.host / "data.sqlite3").write_bytes(b"db")
        (self.host / ".venv").mkdir()
        (self.host / ".venv" / "lib.py").write_bytes(b"venv\n")
        (self.host / ".git").mkdir()
        (self.host / ".git" / "config").write_bytes(b"metadata\n")

        scoped = materialize_sandbox_candidate(
            self.host,
            ReadScope(self.host, ["src"]),
            self.base / "private-scoped",
        )
        self.assertEqual(
            {"src/app.py"},
            {entry.path for entry in scoped.base_snapshot},
        )

        everything = materialize_sandbox_candidate(
            self.host,
            ReadScope(self.host, ["."]),
            self.base / "private-all",
        )
        paths = {entry.path for entry in everything.base_snapshot}
        self.assertIn("src/app.py", paths)
        self.assertIn("other/secret.txt", paths)
        for excluded in (
            ".env",
            "data.sqlite3",
            ".venv/lib.py",
            ".git/config",
        ):
            self.assertNotIn(excluded, paths)
        for excluded in (".env", "data.sqlite3", ".venv"):
            self.assertFalse((self.base / "private-all" / excluded).exists())
        # The private copy owns its own .git; the host metadata is never copied.
        self.assertNotEqual(
            sorted(
                path.name
                for path in (self.host / ".git").iterdir()
            ),
            sorted(
                path.name
                for path in (self.base / "private-all" / ".git").iterdir()
            ),
        )

    def test_source_changed_during_copy_raises_input_changed(self):
        (self.host / "a.txt").write_bytes(b"original")

        real = sandbox_write._read_regular_file
        calls = {"count": 0}

        def flaky(path, **kwargs):
            data, info = real(path, **kwargs)
            if Path(path).name == "a.txt" and calls["count"] == 0:
                calls["count"] = 1
                Path(path).write_bytes(b"tampered")
            return data, info

        with mock.patch.object(
            sandbox_write, "_read_regular_file", side_effect=flaky
        ):
            with self.assertRaises(SandboxWriteError) as caught:
                self._materialize()
        self.assertEqual("sandbox_input_changed", caught.exception.code)

    def test_symlink_or_reparse_source_is_rejected_before_copy(self):
        outside = self.base / "outside"
        outside.mkdir()
        (outside / "secret.txt").write_bytes(b"outside\n")
        link = self.host / "link.txt"
        if not _create_link(outside, link):
            self.skipTest("symlink/junction creation is unavailable")

        scope = ReadScope(self.host, ["."])
        with mock.patch.object(
            ReadScope,
            "readable_files",
            return_value=(ScopePath("link.txt"),),
        ):
            with self.assertRaises(SandboxWriteError) as caught:
                materialize_sandbox_candidate(self.host, scope, self.private)
        self.assertEqual("sandbox_input_link_forbidden", caught.exception.code)

    def test_diff_reports_only_candidate_changes_and_patch_digest_is_stable(self):
        (self.host / "src").mkdir()
        original = b"one\ntwo\n"
        (self.host / "src" / "app.py").write_bytes(original)
        (self.host / "bin.dat").write_bytes(b"\x00\x01")
        (self.host / "removed.txt").write_bytes(b"remove me\n")
        before = _file_states(self.host)

        candidate = self._materialize()
        empty = candidate.diff()
        self.assertTrue(empty.empty)
        self.assertEqual((), empty.changes)
        self.assertEqual("", empty.diff)

        changed = b"one\nchanged\n"
        (self.private / "src" / "app.py").write_bytes(changed)
        (self.private / "bin.dat").write_bytes(b"\x00\x02")
        (self.private / "added.txt").write_bytes(b"new\n")
        (self.private / "removed.txt").unlink()

        result = candidate.diff()
        changes = {change.path: change for change in result.changes}
        self.assertEqual(
            {"src/app.py", "bin.dat", "added.txt", "removed.txt"},
            set(changes),
        )
        app = changes["src/app.py"]
        self.assertEqual("modified", app.kind)
        self.assertEqual(_sha256(original), app.base_sha256)
        self.assertEqual(_sha256(changed), app.candidate_sha256)
        self.assertEqual(app.base_mode, app.candidate_mode)
        added = changes["added.txt"]
        self.assertEqual("added", added.kind)
        self.assertIsNone(added.base_sha256)
        self.assertEqual(_sha256(b"new\n"), added.candidate_sha256)
        removed = changes["removed.txt"]
        self.assertEqual("deleted", removed.kind)
        self.assertEqual(_sha256(b"remove me\n"), removed.base_sha256)
        self.assertIsNone(removed.candidate_sha256)
        self.assertIn("--- a/src/app.py", result.diff)
        self.assertIn("+changed", result.diff)
        self.assertIn("Binary files", result.diff)
        self.assertEqual(64, len(result.patch_digest))
        self.assertEqual(result.patch_digest, candidate.diff().patch_digest)
        self.assertEqual(before, _file_states(self.host))

        with self.assertRaises(SandboxWriteError) as caught:
            candidate.diff(max_bytes=10)
        self.assertEqual("sandbox_diff_too_large", caught.exception.code)

    def test_repeated_materialize_is_idempotent(self):
        (self.host / "a.txt").write_bytes(b"a\n")
        first = self._materialize()
        second = self._materialize()
        self.assertEqual(first.workspace_ref, second.workspace_ref)
        self.assertEqual(first.baseline_ref, second.baseline_ref)
        self.assertEqual(first.base_snapshot_ref, second.base_snapshot_ref)
        self.assertEqual(first.base_snapshot, second.base_snapshot)

    def test_candidate_identity_matches_mount_identity_and_is_container_writable(self):
        (self.host / "src").mkdir()
        (self.host / "src" / "app.py").write_bytes(b"app\n")
        candidate = self._materialize()
        _, mount_digest = resolve_workspace_mount(self.host)
        self.assertEqual(mount_digest, candidate.host_identity_digest)
        self.assertEqual(
            0o666,
            stat.S_IMODE(
                (self.private / "src" / "app.py").stat().st_mode
            ),
        )
        self.assertEqual(
            0o777,
            stat.S_IMODE((self.private / "src").stat().st_mode),
        )

    def test_ready_marker_with_missing_baseline_is_corrupt(self):
        (self.host / "a.txt").write_bytes(b"a\n")
        self._materialize()
        marker_path = self.private / ".git" / "koawa-candidate.json"
        document = json.loads(marker_path.read_text(encoding="utf-8"))
        document["baseline_ref"] = "0" * 40
        marker_path.write_text(json.dumps(document), encoding="utf-8")

        with self.assertRaises(SandboxWriteError) as caught:
            self._materialize()
        self.assertEqual("sandbox_workspace_corrupt", caught.exception.code)

    def test_initializing_marker_is_rebuilt(self):
        (self.host / "a.txt").write_bytes(b"a\n")
        first = self._materialize()
        marker_path = self.private / ".git" / "koawa-candidate.json"
        document = json.loads(marker_path.read_text(encoding="utf-8"))
        document["state"] = "initializing"
        marker_path.write_text(json.dumps(document), encoding="utf-8")
        (self.private / "junk.txt").write_bytes(b"junk\n")

        second = self._materialize()
        self.assertEqual(first.base_snapshot, second.base_snapshot)
        self.assertFalse((self.private / "junk.txt").exists())

    def test_quarantine_renames_only_the_private_copy(self):
        (self.host / "a.txt").write_bytes(b"a\n")
        before = _file_states(self.host)
        candidate = self._materialize()
        target = candidate.quarantine()
        self.assertFalse(self.private.exists())
        self.assertTrue(target.is_dir())
        self.assertEqual(before, _file_states(self.host))

    def test_private_root_equal_to_or_inside_host_is_unsafe(self):
        (self.host / "a.txt").write_bytes(b"a\n")
        scope = ReadScope(self.host, ["."])
        for private in (self.host, self.host / "nested"):
            with self.assertRaises(SandboxWriteError) as caught:
                materialize_sandbox_candidate(self.host, scope, private)
            self.assertEqual("sandbox_private_root_unsafe", caught.exception.code)

        outer = self.base / "outer"
        inner_host = outer / "host"
        inner_host.mkdir(parents=True)
        (inner_host / "a.txt").write_bytes(b"a\n")
        with self.assertRaises(SandboxWriteError) as caught:
            materialize_sandbox_candidate(
                inner_host,
                ReadScope(inner_host, ["."]),
                outer,
            )
        self.assertEqual("sandbox_private_root_unsafe", caught.exception.code)

    def test_discard_removes_only_the_private_copy(self):
        (self.host / "a.txt").write_bytes(b"a\n")
        before = _file_states(self.host)
        candidate = self._materialize()
        candidate.discard()
        self.assertFalse(self.private.exists())
        self.assertEqual(before, _file_states(self.host))


class WorkspaceMountArgumentTest(unittest.TestCase):
    def test_default_mount_is_readonly(self):
        root = Path("/tmp/koawa-workspace")
        self.assertEqual(
            f"type=bind,src={root},dst=/workspace,readonly",
            workspace_mount_argument(root),
        )
        self.assertEqual(
            f"type=bind,src={root},dst=/workspace,readonly",
            workspace_mount_argument(root, writable=False),
        )

    def test_writable_mount_omits_readonly(self):
        root = Path("/tmp/koawa-workspace")
        self.assertEqual(
            f"type=bind,src={root},dst=/workspace",
            workspace_mount_argument(root, writable=True),
        )

    def test_non_bool_writable_is_rejected(self):
        for value in (1, 0, "true", None, [], object()):
            with self.subTest(value=type(value).__name__):
                with self.assertRaises(SandboxError) as caught:
                    workspace_mount_argument(Path("/tmp/ws"), writable=value)
                self.assertEqual(
                    "invalid_workspace_writable", caught.exception.code
                )


class DockerCreateArgumentsMountTest(unittest.TestCase):
    """Exercise argv construction without contacting a Docker daemon."""

    root = Path("/tmp/koawa-workspace")
    image_id = "sha256:" + "a" * 64

    def _runner(self, writable: bool) -> DockerCommandRunner:
        runner = object.__new__(DockerCommandRunner)
        runner._root = self.root
        runner._image_id = self.image_id
        runner._limits = SandboxLimits()
        runner._workspace_writable = writable
        return runner

    def _allocation(self) -> SandboxAllocation:
        return SandboxAllocation(
            allocation_id=uuid4(),
            owner_execution_id=uuid4(),
            owner_nonce="b" * 64,
            image_id=self.image_id,
            mount_digest="c" * 64,
            profile_digest="d" * 64,
            command_digest="e" * 64,
            deadline_at=datetime.now(timezone.utc),
        )

    def _arguments(
        self,
        writable: bool,
        allocation: SandboxAllocation | None = None,
    ) -> tuple[str, ...]:
        profile = SandboxCommandProfile("unit", ("/bin/true",))
        return self._runner(writable)._create_arguments(
            profile,
            self._allocation() if allocation is None else allocation,
        )

    def test_default_argv_keeps_the_existing_readonly_mount(self):
        arguments = self._arguments(False)
        mount = arguments[arguments.index("--mount") + 1]
        self.assertEqual(
            f"type=bind,src={self.root},dst=/workspace,readonly", mount
        )
        self.assertEqual("none", arguments[arguments.index("--network") + 1])
        self.assertIn("--read-only", arguments)
        self.assertEqual(
            "65532:65532", arguments[arguments.index("--user") + 1]
        )

    def test_writable_runner_only_drops_the_readonly_mount_suffix(self):
        allocation = self._allocation()
        readonly = self._arguments(False, allocation)
        writable = self._arguments(True, allocation)
        self.assertEqual(
            f"type=bind,src={self.root},dst=/workspace",
            writable[writable.index("--mount") + 1],
        )
        self.assertEqual(
            [
                value
                for index, value in enumerate(readonly)
                if index != readonly.index("--mount") + 1
            ],
            [
                value
                for index, value in enumerate(writable)
                if index != writable.index("--mount") + 1
            ],
        )
        self.assertEqual("none", writable[writable.index("--network") + 1])
        self.assertIn("--read-only", writable)

    def test_manifest_workspace_stays_readonly_for_writable_runner(self):
        workspace = SimpleNamespace(
            candidate_dir=Path("/tmp/candidate"),
            scratch_dir=Path("/tmp/scratch"),
        )
        profile = SandboxCommandProfile("unit", ("/bin/true",))
        arguments = self._runner(True)._create_arguments(
            profile,
            self._allocation(),
            workspace=workspace,
        )
        self.assertEqual(
            f"type=bind,src={workspace.candidate_dir},dst=/workspace,readonly",
            arguments[arguments.index("--mount") + 1],
        )


class ToolMountTest(unittest.TestCase):
    """sandbox_write 仓库工具的只读附加挂载(#52):创建参数与启动后的核对。"""

    def setUp(self) -> None:
        self._directory = tempfile.TemporaryDirectory(prefix="koawa-tool-mount-")
        self.addCleanup(self._directory.cleanup)
        base = Path(self._directory.name)
        self.base = base
        self.root, self.code, self.request = base / "candidate", base / "code", base / "request"
        for path in (self.root, self.code, self.request):
            path.mkdir()
        (self.request / "request.json").write_text("{}", encoding="utf-8")
        self.limits = SandboxLimits()
        self.mounts = (
            (self.code.resolve(), "/koawa-code/koawa_agent_v2"),
            (self.request.resolve(), "/koawa-request"),
        )
        # `_WORKER_PROFILE` 来自 sandbox.workspace_tools;真实的工作 profile。
        from koawa_agent_v2.sandbox.workspace_tools import _WORKER_PROFILE

        self.profile = _WORKER_PROFILE

    def _runner(self) -> DockerCommandRunner:
        runner = object.__new__(DockerCommandRunner)
        runner._root = self.root.resolve()
        runner._image_id = "sha256:" + "a" * 64
        runner._limits = self.limits
        runner._workspace_writable = True
        return runner

    def _allocation(self) -> SandboxAllocation:
        return SandboxAllocation(
            allocation_id=uuid4(),
            owner_execution_id=uuid4(),
            owner_nonce="b" * 64,
            image_id="sha256:" + "a" * 64,
            mount_digest=resolve_workspace_mount(self.root)[1],
            profile_digest="d" * 64,
            command_digest="e" * 64,
            deadline_at=datetime.now(timezone.utc),
        )

    def _inspected(self, allocation: SandboxAllocation) -> dict:
        """一份通过核对的 `docker inspect`,挂载部分由各用例改写。"""

        limits = self.limits
        return {
            "Id": "c" * 64,
            "Name": f"/koawa-v2-{allocation.allocation_id.hex}",
            "Image": allocation.image_id,
            "Path": self.profile.argv[0],
            "Args": list(self.profile.argv[1:]),
            "Config": {
                "Labels": {name: value for name, value in allocation.expected_labels},
                "User": "65532:65532",
                "WorkingDir": self.profile.working_directory,
                "Env": [f"{name}={value}" for name, value in self.profile.environment],
            },
            "HostConfig": {
                "NetworkMode": "none",
                "ReadonlyRootfs": True,
                "PidsLimit": limits.pids_limit,
                "NanoCpus": int(limits.cpus * 1_000_000_000),
                "Memory": limits.memory_bytes,
                "MemorySwap": limits.memory_bytes,
                "Init": True,
                "CapDrop": ["ALL"],
                "SecurityOpt": ["no-new-privileges"],
                "LogConfig": {"Type": "none"},
                "Tmpfs": {
                    "/tmp": f"rw,noexec,nosuid,nodev,size={limits.tmpfs_bytes},mode=1777"
                },
            },
            "Mounts": [
                {"Type": "bind", "Source": str(self.root.resolve()),
                 "Destination": "/workspace", "RW": True},
                {"Type": "bind", "Source": str(self.mounts[0][0]),
                 "Destination": "/koawa-code/koawa_agent_v2", "RW": False},
                {"Type": "bind", "Source": str(self.mounts[1][0]),
                 "Destination": "/koawa-request", "RW": False},
            ],
        }

    def _matches(self, inspected: dict, allocation: SandboxAllocation, mounts=None) -> bool:
        return _container_security_matches(
            inspected, allocation, self.profile, self.limits,
            workspace_writable=True,
            readonly_mounts=self.mounts if mounts is None else mounts,
        )

    def test_create_arguments_mount_the_tool_inputs_readonly(self) -> None:
        arguments = self._runner()._create_arguments(
            self.profile, self._allocation(), readonly_mounts=self.mounts
        )
        mounts = [
            value for index, value in enumerate(arguments)
            if index and arguments[index - 1] == "--mount"
        ]
        self.assertEqual(3, len(mounts))
        self.assertIn(f"type=bind,src={self.root.resolve()},dst=/workspace", mounts)
        self.assertIn(
            f"type=bind,src={self.mounts[0][0]},dst=/koawa-code/koawa_agent_v2,readonly", mounts
        )
        self.assertIn(
            f"type=bind,src={self.mounts[1][0]},dst=/koawa-request,readonly", mounts
        )
        self.assertEqual("none", arguments[arguments.index("--network") + 1])
        self.assertIn("--read-only", arguments)

    def test_mount_destinations_are_a_closed_set(self) -> None:
        profile = SandboxCommandProfile("unit", ("/bin/true",))
        for note, mounts in (
            ("重复目标", ((self.code, "/koawa-request"), (self.request, "/koawa-request"))),
            ("集合之外", ((self.request, "/etc"),)),
            ("目标不是精确匹配", ((self.request, "/koawa-request/nested"),)),
            ("代码挂载的包根不对", ((self.code, "/koawa-code"),)),
        ):
            with self.subTest(note=note):
                with self.assertRaises(SandboxError) as caught:
                    self._runner()._run_profile(profile, uuid4(), None, readonly_mounts=mounts)
                self.assertEqual("invalid_sandbox_tool_mount", caught.exception.code)

    def test_manifest_profiles_refuse_tool_mounts(self) -> None:
        manifest = SimpleNamespace(
            workspace_manifest=("app.py",), scratch_policy_ref="policy-1"
        )
        with self.assertRaises(SandboxError) as caught:
            self._runner()._run_profile(manifest, uuid4(), None, readonly_mounts=self.mounts)
        self.assertEqual("sandbox_manifest_mount_conflict", caught.exception.code)

    def test_the_started_container_must_show_exactly_the_requested_mounts(self) -> None:
        allocation = self._allocation()
        self.assertTrue(self._matches(self._inspected(allocation), allocation))

    def test_tampered_mounts_fail_the_check(self) -> None:
        other = self.base / "other"
        other.mkdir()
        allocation = self._allocation()
        inspected = self._inspected(allocation)
        workspace, code, request = inspected["Mounts"]
        for note, mounts in (
            ("代码目录变成可写", [workspace, {**code, "RW": True}, request]),
            ("请求目录变成可写", [workspace, code, {**request, "RW": True}]),
            ("代码目录指向别处", [workspace, {**code, "Source": str(other)}, request]),
            ("多出一个挂载", [*inspected["Mounts"], {
                "Type": "bind", "Source": str(other), "Destination": "/etc", "RW": False}]),
            ("少一个挂载", [workspace, code]),
        ):
            with self.subTest(note=note):
                self.assertFalse(
                    self._matches({**inspected, "Mounts": mounts}, allocation)
                )

        # 对照:不声明附加挂载的调用方(测试、shell)不因此被拒——拒绝来自新参数。
        extra = [*inspected["Mounts"], {
            "Type": "bind", "Source": str(other), "Destination": "/etc", "RW": False}]
        self.assertTrue(self._matches({**inspected, "Mounts": extra}, allocation, mounts=()))


if __name__ == "__main__":
    unittest.main()
