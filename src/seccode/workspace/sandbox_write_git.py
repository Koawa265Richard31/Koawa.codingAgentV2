"""`sandbox_write` 私有 Git plumbing：固定环境、基线构建与复核。

所有 Git 调用只发生在私有候选副本内，且全部走 plumbing（``hash-object``、
``update-index --index-info``、``write-tree``、``commit-tree``、``ls-tree``、
``cat-file --batch``），因此 ``.gitignore``、``.gitattributes``、
``core.autocrlf`` 与宿主全局配置都不会改写基线字节。宿主目录永不
``git init``、永不写入、永不刷新索引。

边界：依赖标准库、``..errors``、``..path_rules`` 的链接判定、``subprocesses``
的有界执行、``sandbox_write_support`` 的哈希与 ``sandbox_write_models`` 的
稳定错误码/常量。
"""

from __future__ import annotations

import os
import shutil
import stat
from pathlib import Path
from typing import Callable, Sequence

from ..errors import AgentError
from ..path_rules import is_link_or_reparse
from .sandbox_write_models import (
    SandboxWriteError,
    _BASELINE_BRANCH,
    _BASELINE_MESSAGE,
    _FIXED_GIT_DATE,
    _GIT_DIRECTORY,
    _GIT_OBJECT_ID,
    _GIT_OUTPUT_LIMIT,
    _GIT_TIMEOUT_SECONDS,
)
from .sandbox_write_support import _sha256
from .snapshot import SnapshotEntry
from .subprocesses import run_bounded


class _GitRunner:
    """Run Git only inside the private candidate with a fixed environment."""

    def __init__(self, executable: str, home: str, run: Callable[..., bytes] | None = None) -> None:
        self.executable = executable
        self.home = home
        self._run = run

    def run(
        self,
        root: Path,
        arguments: Sequence[str],
        *,
        input_bytes: bytes | None = None,
    ) -> bytes:
        if self._run is not None:
            return self._run(root, arguments, input_bytes=input_bytes)
        environment = _git_environment(self.executable, self.home)
        argv = (
            self.executable,
            "-c",
            f"safe.directory={root}",
            "-c",
            "core.autocrlf=false",
            "-c",
            "core.safecrlf=false",
            "-c",
            "core.hooksPath=",
            "-c",
            "core.attributesFile=",
            "-c",
            "core.excludesFile=",
            "-c",
            "commit.gpgsign=false",
            *arguments,
        )
        try:
            result = run_bounded(
                argv,
                cwd=root,
                environment=environment,
                timeout=_GIT_TIMEOUT_SECONDS,
                output_limit=_GIT_OUTPUT_LIMIT,
                failure_code="sandbox_git_failed",
                output_limit_code="sandbox_git_output_limit",
                input_bytes=input_bytes,
            )
        except AgentError as error:
            code = getattr(error, "code", "")
            raise SandboxWriteError(
                "sandbox_git_output_limit"
                if code == "sandbox_git_output_limit"
                else "sandbox_git_failed"
            ) from None
        if result.returncode != 0:
            raise SandboxWriteError("sandbox_git_failed")
        return result.stdout


def _resolve_git(git_binary: str | None) -> str:
    candidate = git_binary or shutil.which("git")
    if not candidate:
        raise SandboxWriteError("sandbox_git_unavailable")
    try:
        resolved = Path(candidate).resolve(strict=True)
    except (OSError, ValueError, RuntimeError):
        raise SandboxWriteError("sandbox_git_unavailable") from None
    if not resolved.is_file():
        raise SandboxWriteError("sandbox_git_unavailable")
    return str(resolved)


def _git_environment(git_binary: str, home: str) -> dict[str, str]:
    environment = {
        "PATH": str(Path(git_binary).parent),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_SYSTEM": os.devnull,
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_TEMPLATE_DIR": home,
        "HOME": home,
        "USERPROFILE": home,
        "XDG_CONFIG_HOME": home,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ASKPASS": "",
        "GIT_PAGER": "cat",
        "GIT_EXTERNAL_DIFF": "",
        "LC_ALL": "C",
        "GIT_AUTHOR_NAME": "Seccode Sandbox",
        "GIT_AUTHOR_EMAIL": "sandbox@seccode.invalid",
        "GIT_AUTHOR_DATE": _FIXED_GIT_DATE,
        "GIT_COMMITTER_NAME": "Seccode Sandbox",
        "GIT_COMMITTER_EMAIL": "sandbox@seccode.invalid",
        "GIT_COMMITTER_DATE": _FIXED_GIT_DATE,
    }
    for name in ("SYSTEMROOT", "WINDIR", "COMSPEC", "TEMP", "TMP"):
        value = os.environ.get(name)
        if value:
            environment[name] = value
    return environment


def _init_private_repository(git: _GitRunner, root: Path) -> None:
    """Initialize Git only inside the private candidate copy."""

    git.run(root, ("init", "--quiet", "."))
    dot_git = root / _GIT_DIRECTORY
    try:
        info = dot_git.lstat()
    except OSError:
        raise SandboxWriteError("sandbox_workspace_corrupt") from None
    if is_link_or_reparse(info) or not stat.S_ISDIR(info.st_mode):
        raise SandboxWriteError("sandbox_workspace_corrupt")


def _build_baseline(
    git: _GitRunner,
    root: Path,
    snapshot: Sequence[SnapshotEntry],
) -> str:
    blob_ids: dict[str, str] = {}
    if snapshot:
        request = "".join(entry.path + "\n" for entry in snapshot).encode("utf-8")
        output = git.run(
            root,
            ("hash-object", "-w", "--no-filters", "--stdin-paths"),
            input_bytes=request,
        )
        try:
            identifiers = output.decode("ascii", "strict").split()
        except UnicodeError:
            raise SandboxWriteError("sandbox_workspace_corrupt") from None
        if len(identifiers) != len(snapshot):
            raise SandboxWriteError("sandbox_workspace_corrupt")
        for entry, identifier in zip(snapshot, identifiers):
            if _GIT_OBJECT_ID.fullmatch(identifier) is None:
                raise SandboxWriteError("sandbox_workspace_corrupt")
            blob_ids[entry.path] = identifier
        index = "".join(
            f"{'100755' if entry.mode == 0o755 else '100644'} "
            f"{blob_ids[entry.path]}\t{entry.path}\n"
            for entry in snapshot
        ).encode("utf-8")
        git.run(root, ("update-index", "--index-info"), input_bytes=index)
    try:
        tree = git.run(root, ("write-tree",)).decode("ascii", "strict").strip()
    except UnicodeError:
        raise SandboxWriteError("sandbox_workspace_corrupt") from None
    if _GIT_OBJECT_ID.fullmatch(tree) is None:
        raise SandboxWriteError("sandbox_workspace_corrupt")
    try:
        commit = git.run(
            root,
            ("commit-tree", tree, "-m", _BASELINE_MESSAGE),
        ).decode("ascii", "strict").strip()
    except UnicodeError:
        raise SandboxWriteError("sandbox_workspace_corrupt") from None
    if _GIT_OBJECT_ID.fullmatch(commit) is None:
        raise SandboxWriteError("sandbox_workspace_corrupt")
    git.run(
        root,
        ("update-ref", f"refs/heads/{_BASELINE_BRANCH}", commit),
    )
    git.run(
        root,
        ("symbolic-ref", "HEAD", f"refs/heads/{_BASELINE_BRANCH}"),
    )
    return commit


def _verify_baseline(
    git: _GitRunner,
    root: Path,
    baseline_ref: str,
    snapshot: Sequence[SnapshotEntry],
) -> None:
    raw = git.run(
        root, ("ls-tree", "-r", "-z", baseline_ref)
    )
    records: list[tuple[str, str, str, str]] = []
    for record in raw.split(b"\x00"):
        if not record:
            continue
        try:
            metadata, path_bytes = record.split(b"\t", 1)
            mode, kind, object_id = metadata.split(b" ")
            path = path_bytes.decode("utf-8", "strict")
            mode_text = mode.decode("ascii", "strict")
            kind_text = kind.decode("ascii", "strict")
            identifier = object_id.decode("ascii", "strict")
        except (ValueError, UnicodeError):
            raise SandboxWriteError("sandbox_workspace_corrupt") from None
        records.append((path, mode_text, kind_text, identifier))
    expected = {entry.path: entry for entry in snapshot}
    if len(records) != len(expected):
        raise SandboxWriteError("sandbox_workspace_corrupt")
    blob_by_path: dict[str, str] = {}
    for path, mode_text, kind_text, identifier in records:
        entry = expected.get(path)
        if (
            entry is None
            or kind_text != "blob"
            or _GIT_OBJECT_ID.fullmatch(identifier) is None
            or mode_text
            != ("100755" if entry.mode == 0o755 else "100644")
        ):
            raise SandboxWriteError("sandbox_workspace_corrupt")
        blob_by_path[path] = identifier
    object_ids = [blob_by_path[entry.path] for entry in snapshot]
    contents = _read_git_blobs(git, root, object_ids)
    for entry, identifier in zip(snapshot, object_ids):
        data = contents[identifier]
        if len(data) != entry.size or _sha256(data) != entry.sha256:
            raise SandboxWriteError("sandbox_workspace_corrupt")


def _baseline_tree_blobs(
    git: _GitRunner, root: Path, baseline_ref: str
) -> dict[str, str]:
    raw = git.run(root, ("ls-tree", "-r", "-z", baseline_ref))
    blobs: dict[str, str] = {}
    for record in raw.split(b"\x00"):
        if not record:
            continue
        try:
            metadata, path_bytes = record.split(b"\t", 1)
            _mode, kind, object_id = metadata.split(b" ")
            path = path_bytes.decode("utf-8", "strict")
            identifier = object_id.decode("ascii", "strict")
        except (ValueError, UnicodeError):
            raise SandboxWriteError("sandbox_workspace_corrupt") from None
        if kind != b"blob" or _GIT_OBJECT_ID.fullmatch(identifier) is None:
            raise SandboxWriteError("sandbox_workspace_corrupt")
        blobs[path] = identifier
    return blobs


def _read_git_blobs(
    git: _GitRunner, root: Path, object_ids: Sequence[str]
) -> dict[str, bytes]:
    if not object_ids:
        return {}
    request = "".join(identifier + "\n" for identifier in object_ids).encode(
        "ascii"
    )
    raw = git.run(root, ("cat-file", "--batch"), input_bytes=request)
    contents: dict[str, bytes] = {}
    offset = 0
    for identifier in object_ids:
        newline = raw.find(b"\n", offset)
        if newline < 0:
            raise SandboxWriteError("sandbox_workspace_corrupt")
        header = raw[offset:newline].split(b" ")
        if len(header) != 3:
            raise SandboxWriteError("sandbox_workspace_corrupt")
        _object, kind, size_text = header
        try:
            size = int(size_text)
        except ValueError:
            raise SandboxWriteError("sandbox_workspace_corrupt") from None
        if kind != b"blob" or size < 0:
            raise SandboxWriteError("sandbox_workspace_corrupt")
        start = newline + 1
        end = start + size
        if end >= len(raw) or raw[end : end + 1] != b"\n":
            raise SandboxWriteError("sandbox_workspace_corrupt")
        contents[identifier] = raw[start:end]
        offset = end + 1
    if offset != len(raw):
        raise SandboxWriteError("sandbox_workspace_corrupt")
    return contents
