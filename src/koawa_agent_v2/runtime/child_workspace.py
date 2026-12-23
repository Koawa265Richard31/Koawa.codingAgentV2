"""被委派的编码子回合的隔离副本(#36)。

子 Agent 不碰父级的工作目录。先给父级当前目录拍一份快照(副本),子回合在
副本里用 apply_patch 改;回合结束后把副本相对快照的改动导成运行时自己的
补丁文档,并在一份干净的样本上试放一遍——放出来必须与副本逐字节一致,才
交给父级。父级用自己的 apply_patch 落盘:它仍是真实目录唯一的写入者,审批
与档位门照旧生效。

交回之前核对两件事:

- 路径范围:每一处改动都必须落在父级派单时声明的路径里(空 = 不限制)。
- 基线:被改/被删的文件在父级目录里必须还是快照时的样子;中途变过就拒绝,
  免得把别人的改动盖掉。

本模块只做文件层面的事(快照、比对、导出、试放),不认识 Agent、Turn 或
事件;失败一律是带稳定码的 ``AgentError``。
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import Final

from ..agents.graph import AgentError
from ..editing.protocol import (
    NewlineStyle,
    PatchError,
    PatchLimits,
    PatchOperation,
    PatchSet,
    decode_text_document,
    parse_patch_document,
)
from ..editing.tools import register_patch_tool
from ..editing.transaction import AtomicPatchWorkspace
from ..execution.loop import ToolExecutionResult
from ..tools.errors import ToolConfigurationError, tool_error_result
from ..tools.repository import (
    RepositoryToolLimits,
    RepositoryToolRegistry,
    register_repository_tools,
)
from ..tools.workspace import WorkspacePathResolver
from ..verification.finalization import VerificationLedger
from ..verification.git import GitDiffSnapshot, GitFacade, GitStatusSnapshot
from ..verification.tools import D5ToolLimits, register_test_tool
from ..workspace.merge import path_in_scope

#: 复制快照的硬上限。超过即拒绝(``delegation_workspace_too_large``),不截断。
DEFAULT_MAX_SNAPSHOT_FILES = 20_000
DEFAULT_MAX_SNAPSHOT_BYTES = 256 * 1024 * 1024
DEFAULT_MAX_SNAPSHOT_FILE_BYTES = 8 * 1024 * 1024

#: 非 Git 目录做有界遍历时跳过的目录;Git 目录按仓库自己的 .gitignore 走。
SKIP_DIRECTORIES = frozenset(
    {
        ".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv",
        ".tox", ".mypy_cache", ".pytest_cache", ".ruff_cache",
    }
)

#: 两处改动之间只隔这么多相同行时并成一个 hunk,省掉零碎的小块。
_CONTEXT_LINES = 3


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _closed(directory: Path) -> None:
    shutil.rmtree(directory, ignore_errors=True)


class ChildWorkspace:
    """父级目录的一份快照副本,以及快照时每个文件的 sha256。

    ``check_parent_conflicts`` 只在默认起点(父级当前工作目录)下为真:导出补丁
    时把父级目录里的当前内容与快照基线比对,发现派单后的并发写入就列为冲突
    (#49)。从指定提交/快照建立的副本没有"父级当前候选"这一基准,关闭该检查,
    补丁只按起点基线导出,由父级落盘时自己核对。
    """

    def __init__(
        self,
        root: Path,
        source_root: Path,
        manifest: dict[str, str],
        *,
        check_parent_conflicts: bool = True,
    ) -> None:
        self.root = root
        self.source_root = source_root
        self.manifest = dict(manifest)
        self.check_parent_conflicts = bool(check_parent_conflicts)
        self._owned_base: Path | None = None
        self.closed = False
        #: 测试运行期间被测试进程新建或改写的路径(缓存、产物)。它们不是
        #: 子回合的改动:不导出,也不参与"被测的是哪一版"的比对。
        self.test_side_effects: set[str] = set()

    def close(self) -> None:
        """删掉副本;已经删过就是空操作。由副本自己物化的基线目录一并删掉。"""

        if self.closed:
            return
        self.closed = True
        _closed(self.root)
        if self._owned_base is not None:
            _closed(self._owned_base)

    def state_digest(self) -> str:
        """副本当前全部文件(测试副作用除外)的内容摘要。"""

        return _state_digest(_current_files(self.root), self.test_side_effects)


def _state_digest(files: dict[str, str], exclude: set[str]) -> str:
    kept = {path: digest for path, digest in sorted(files.items()) if path not in exclude}
    return _sha256(json.dumps(kept, separators=(",", ":")).encode("utf-8"))


def _git_listing(source: Path) -> list[str] | None:
    """Git 目录:受跟踪的文件 + 未被忽略的未跟踪文件。不是 Git 目录就返回 None。

    环境与仓库自己的 Git 门面一样封闭(不读系统/全局配置),``ls-files`` 又是
    只读命令,所以仓库配置里写的东西不会被这里执行。
    """

    if not (source / ".git").exists():
        return None
    executable = shutil.which("git")
    if executable is None:
        return None
    env = dict(os.environ)
    env.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_OPTIONAL_LOCKS="0",
    )
    env.pop("GIT_INDEX_FILE", None)
    try:
        completed = subprocess.run(
            (
                executable,
                "-c", f"safe.directory={source}",
                "-c", "core.fsmonitor=false",
                "-C", str(source),
                "ls-files", "-z", "--cached", "--others", "--exclude-standard",
            ),
            capture_output=True,
            env=env,
            stdin=subprocess.DEVNULL,
            timeout=120,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    names = completed.stdout.decode("utf-8", "surrogateescape").split("\0")
    return [name for name in names if name]


def _walk_listing(source: Path, max_files: int) -> list[str]:
    names: list[str] = []
    for current, directories, files in os.walk(source):
        directories[:] = sorted(
            name for name in directories
            if name not in SKIP_DIRECTORIES
            and not Path(current, name).is_symlink()
        )
        for name in sorted(files):
            names.append(Path(current, name).relative_to(source).as_posix())
            if len(names) > max_files:
                raise AgentError("delegation_workspace_too_large")
    return names


def _safe_relative(name: str) -> PurePosixPath:
    pure = PurePosixPath(name)
    if pure.is_absolute() or not name or ".." in pure.parts or "\\" in name:
        raise AgentError("delegation_workspace_path_invalid")
    return pure


def open_child_workspace(
    source_root,
    *,
    max_files: int = DEFAULT_MAX_SNAPSHOT_FILES,
    max_total_bytes: int = DEFAULT_MAX_SNAPSHOT_BYTES,
    max_file_bytes: int = DEFAULT_MAX_SNAPSHOT_FILE_BYTES,
    parent_dir=None,
    check_parent_conflicts: bool = True,
) -> ChildWorkspace:
    """给 ``source_root`` 拍一份快照。任何一步失败都不留下半份副本。"""

    try:
        source = Path(source_root).resolve(strict=True)
    except (OSError, TypeError, ValueError):
        raise AgentError("delegation_workspace_root_invalid") from None
    if not source.is_dir():
        raise AgentError("delegation_workspace_root_invalid")
    names = _git_listing(source)
    if names is None:
        names = _walk_listing(source, max_files)
    if len(names) > max_files:
        raise AgentError("delegation_workspace_too_large")
    root = Path(tempfile.mkdtemp(prefix="koawa-child-", dir=parent_dir))
    manifest: dict[str, str] = {}
    total = 0
    try:
        for name in names:
            relative = _safe_relative(name)
            origin = source.joinpath(*relative.parts)
            try:
                if origin.is_symlink() or not origin.is_file():
                    # 受跟踪但已删除的文件、符号链接:都不是副本要带的东西。
                    continue
                size = origin.stat().st_size
            except OSError:
                continue
            if size > max_file_bytes:
                raise AgentError("delegation_workspace_too_large")
            total += size
            if total > max_total_bytes:
                raise AgentError("delegation_workspace_too_large")
            data = origin.read_bytes()
            target = root.joinpath(*relative.parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            manifest[relative.as_posix()] = _sha256(data)
    except BaseException:
        _closed(root)
        raise
    return ChildWorkspace(
        root, source, manifest,
        check_parent_conflicts=check_parent_conflicts,
    )


# ---------------------------------------------------------------- 提交起点

_COMMIT_OID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?\Z")


def _git_env() -> dict[str, str]:
    env = dict(os.environ)
    env.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_OPTIONAL_LOCKS="0",
        GIT_TERMINAL_PROMPT="0",
        LC_ALL="C",
    )
    env.pop("GIT_INDEX_FILE", None)
    return env


def _git_command(source: Path) -> tuple[str, tuple[str, ...]] | None:
    executable = shutil.which("git")
    if executable is None:
        return None
    return executable, (
        executable,
        "-c", f"safe.directory={source}",
        "-c", "core.fsmonitor=false",
        "-C", str(source),
    )


def _git_bytes(
    source: Path, arguments: tuple[str, ...], *, input_bytes: bytes | None = None,
    max_output: int = 32 * 1024 * 1024,
) -> subprocess.CompletedProcess[bytes] | None:
    command = _git_command(source)
    if command is None:
        return None
    _executable, prefix = command
    try:
        completed = subprocess.run(
            (*prefix, *arguments),
            input=input_bytes,
            capture_output=True,
            env=_git_env(),
            stdin=subprocess.DEVNULL if input_bytes is None else None,
            timeout=120,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if len(completed.stdout) > max_output:
        return None
    return completed


def _valid_ref_text(ref: object) -> bool:
    return (
        isinstance(ref, str)
        and bool(ref)
        and len(ref) <= 256
        and not ref.startswith("-")
        and "\x00" not in ref
        and not any(character.isspace() for character in ref)
    )


def resolve_commit_ref(source_root, ref: str) -> str:
    """把父级目录仓库里的提交引用解析成完整提交 sha。

    任何不可用都给出稳定码:引用解析不到、解析到的不是提交(blob/tree 等)、
    或该目录不是可用的 Git 仓库。
    """

    try:
        source = Path(source_root).resolve(strict=True)
    except (OSError, TypeError, ValueError):
        raise AgentError("delegation_start_unavailable") from None
    if not _valid_ref_text(ref):
        raise AgentError("delegation_start_invalid")
    if not source.is_dir():
        raise AgentError("delegation_start_unavailable")
    resolved = _git_bytes(source, ("rev-parse", "--verify", "--quiet", ref))
    if resolved is None:
        raise AgentError("delegation_start_unavailable")
    if resolved.returncode != 0:
        raise AgentError("delegation_start_unresolved")
    peeled = _git_bytes(source, ("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"))
    if peeled is None:
        raise AgentError("delegation_start_unavailable")
    if peeled.returncode != 0:
        raise AgentError("delegation_start_not_commit")
    try:
        commit = peeled.stdout.decode("ascii", "strict").strip()
    except UnicodeError:
        raise AgentError("delegation_start_unavailable") from None
    if _COMMIT_OID.fullmatch(commit) is None:
        raise AgentError("delegation_start_unavailable")
    return commit


def _git_blobs(
    source: Path, object_ids: list[str], *, max_output: int,
) -> dict[str, bytes] | None:
    if not object_ids:
        return {}
    request = "".join(identifier + "\n" for identifier in object_ids).encode("ascii")
    result = _git_bytes(
        source, ("cat-file", "--batch"), input_bytes=request, max_output=max_output,
    )
    if result is None or result.returncode != 0:
        return None
    raw = result.stdout
    contents: dict[str, bytes] = {}
    offset = 0
    for identifier in object_ids:
        newline = raw.find(b"\n", offset)
        if newline < 0:
            return None
        header = raw[offset:newline].split(b" ")
        if len(header) != 3:
            return None
        _object, kind, size_text = header
        try:
            size = int(size_text)
        except ValueError:
            return None
        if kind != b"blob" or size < 0:
            return None
        start = newline + 1
        end = start + size
        if end >= len(raw) or raw[end:end + 1] != b"\n":
            return None
        contents[identifier] = raw[start:end]
        offset = end + 1
    if offset != len(raw):
        return None
    return contents


def _materialize_commit(
    source: Path,
    commit: str,
    target: Path,
    *,
    max_files: int,
    max_total_bytes: int,
    max_file_bytes: int,
) -> None:
    """把一个提交的树写成普通文件目录(不带 ``.git``);跳过链接与子模块。"""

    listing = _git_bytes(
        source, ("ls-tree", "-r", "-z", "-l", "--full-tree", commit),
    )
    if listing is None:
        raise AgentError("delegation_start_unavailable")
    if listing.returncode != 0:
        raise AgentError("delegation_start_unresolved")
    blobs: list[tuple[str, str, int]] = []
    total = 0
    for record in listing.stdout.split(b"\x00"):
        if not record:
            continue
        try:
            metadata, path_bytes = record.split(b"\t", 1)
            mode, kind, object_id, size_text = metadata.split()
        except ValueError:
            raise AgentError("delegation_start_unavailable") from None
        if kind != b"blob" or mode not in (b"100644", b"100755"):
            # 符号链接与子模块不是副本要带的东西(同 open_child_workspace);
            # gitlink 的 size 列是 "-",不能在跳过之前按整数解析。
            continue
        try:
            path = path_bytes.decode("utf-8", "strict")
            identifier = object_id.decode("ascii", "strict")
            size = int(size_text)
        except (ValueError, UnicodeError):
            raise AgentError("delegation_start_unavailable") from None
        relative = _safe_relative(path)
        if size < 0 or size > max_file_bytes:
            raise AgentError("delegation_workspace_too_large")
        total += size
        if total > max_total_bytes or len(blobs) >= max_files:
            raise AgentError("delegation_workspace_too_large")
        if _COMMIT_OID.fullmatch(identifier) is None:
            raise AgentError("delegation_start_unavailable")
        blobs.append((relative.as_posix(), identifier, size))
    contents = _git_blobs(
        source,
        [identifier for _path, identifier, _size in blobs],
        max_output=total + len(blobs) * 128 + 4096,
    )
    if contents is None:
        raise AgentError("delegation_start_unavailable")
    for path, identifier, size in blobs:
        data = contents.get(identifier)
        if data is None or len(data) != size:
            raise AgentError("delegation_start_unavailable")
        target_path = target.joinpath(*PurePosixPath(path).parts)
        target_path.parent.mkdir(parents=True, exist_ok=True)
        target_path.write_bytes(data)


def open_child_workspace_from_commit(
    source_root,
    commit: str,
    *,
    max_files: int = DEFAULT_MAX_SNAPSHOT_FILES,
    max_total_bytes: int = DEFAULT_MAX_SNAPSHOT_BYTES,
    max_file_bytes: int = DEFAULT_MAX_SNAPSHOT_FILE_BYTES,
    parent_dir=None,
) -> ChildWorkspace:
    """从 ``source_root`` 仓库的指定提交建立副本(不走父级当前目录)。

    提交树先物化到一份临时基线目录,再走现有的 :func:`open_child_workspace`
    得到清单与副本;副本关闭时一并删掉基线目录。副本不按父级当前目录核对
    冲突(见 :class:`ChildWorkspace`)。
    """

    try:
        source = Path(source_root).resolve(strict=True)
    except (OSError, TypeError, ValueError):
        raise AgentError("delegation_start_unavailable") from None
    if not isinstance(commit, str) or _COMMIT_OID.fullmatch(commit) is None:
        raise AgentError("delegation_start_invalid")
    check = _git_bytes(source, ("cat-file", "-t", commit))
    if check is None or check.returncode != 0:
        raise AgentError("delegation_start_unresolved")
    if check.stdout.strip() != b"commit":
        raise AgentError("delegation_start_not_commit")
    base = Path(tempfile.mkdtemp(prefix="koawa-child-base-", dir=parent_dir))
    try:
        _materialize_commit(
            source, commit, base,
            max_files=max_files,
            max_total_bytes=max_total_bytes,
            max_file_bytes=max_file_bytes,
        )
        workspace = open_child_workspace(
            base,
            max_files=max_files,
            max_total_bytes=max_total_bytes,
            max_file_bytes=max_file_bytes,
            parent_dir=parent_dir,
            check_parent_conflicts=False,
        )
    except BaseException:
        _closed(base)
        raise
    workspace._owned_base = base
    return workspace


# ---------------------------------------------------------------- 导出补丁


@dataclass(frozen=True, slots=True)
class ChildPatch:
    """副本相对快照的改动,已经试放验证过。

    ``conflicts`` 是与父级候选冲突、没有进入补丁的改动,每项带 ``path``、
    ``reason``、``operation`` 和子回合想改成的内容(``content``):派单之后
    父级候选上有了别的写入,补丁按快照基线写、落盘会被拒,由父级判断重叠后
    决定抛弃、覆盖还是重新派单。
    """

    document: dict
    patch_json: str
    patch_sha256: str
    changed_files: tuple[str, ...]
    #: 试放得到的模型可见结果(changes/diff/diff_truncated),与父级自己
    #: apply_patch 拿到的结果同一个形状。
    preview: dict
    conflicts: tuple[dict, ...] = ()


def _current_files(root: Path) -> dict[str, str]:
    found: dict[str, str] = {}
    for current, _directories, files in os.walk(root):
        for name in files:
            path = Path(current, name)
            if path.is_symlink():
                continue
            found[path.relative_to(root).as_posix()] = _sha256(path.read_bytes())
    return found


def _chunks(count: int, max_lines: int) -> int:
    return max(1, -(-count // max_lines))


def _balanced_sizes(total: int, parts: int) -> list[int]:
    base, remainder = divmod(total, parts)
    return [base + 1] * remainder + [base] * (parts - remainder)


def _bounded_sizes(total: int, parts: int, max_lines: int) -> list[int]:
    sizes: list[int] = []
    remaining = total
    for index in range(parts):
        if index == parts - 1:
            sizes.append(remaining)
        else:
            take = min(max_lines, remaining)
            sizes.append(take)
            remaining -= take
    return sizes


def _group_opcodes(old, new, context: int) -> list[list[int]]:
    """把差异操作码归成改动块 ``[i1, i2, j1, j2]``。

    相隔不超过 ``context`` 行相同内容的块并成一块:两处改动之间只隔一两行
    相同内容时,合成一个 hunk 比留两个零碎的小块更省。
    """

    groups: list[list[int]] = []
    matcher = difflib.SequenceMatcher(a=old, b=new, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        if groups and i1 - groups[-1][1] <= context:
            groups[-1][1], groups[-1][3] = i2, j2
        else:
            groups.append([i1, i2, j1, j2])
    return groups


def _split(
    block: list[int], old, new, max_lines: int, *, end_slot_free: bool,
) -> list[dict] | None:
    """一块改动 → hunks。旧行不够当占位时返回 None,由调用方去扩上下文。

    补丁协议对一个文件里 hunks 的要求:``old_start`` 严格递增、互不重叠、
    起点不越界,旧行与新行各不超过 ``max_lines``。有旧行的 hunk 占掉它覆盖
    的那段区间,没有旧行的 hunk 只占一个起点。所以一块改动(旧行 L 行)的
    容量是 L 个 hunk,外加末尾一个纯插入槽位——它的起点正好是块结束的
    位置,紧挨着下一块改动时那个位置已被占用,只有 ``end_slot_free`` 时才算。
    新行均摊到各个 hunk 上,每个都不超过上限。
    """

    i1 = block[0]
    old_block = old[block[0]:block[1]]
    new_block = new[block[2]:block[3]]
    count = max(
        _chunks(len(old_block), max_lines), _chunks(len(new_block), max_lines),
    )
    if count > len(old_block) + (1 if end_slot_free else 0):
        return None
    if len(old_block) >= count:
        old_sizes = _balanced_sizes(len(old_block), count)
    else:
        old_sizes = [1] * len(old_block) + [0]
    hunks: list[dict] = []
    old_offset = new_offset = 0
    for old_size, new_size in zip(
        old_sizes, _bounded_sizes(len(new_block), count, max_lines),
    ):
        hunks.append(
            {
                "old_start": i1 + old_offset + 1,
                "old_lines": list(old_block[old_offset:old_offset + old_size]),
                "new_lines": list(new_block[new_offset:new_offset + new_size]),
            }
        )
        old_offset += old_size
        new_offset += new_size
    return hunks


def _widen(groups: list[list[int]], index: int, old_count: int, max_lines: int) -> bool:
    """用两侧没改的行把一块改动撑大,好有足够的旧行当占位。

    设旧块 L 行、新块 N 行、单个 hunk 上限 M 行:再并进 e 行相同内容后,
    可用 hunk 数是 L + e,新行是 N + e,要 N + e ≤ M·(L + e),解出
    e ≥ (N − M·L) / (M − 1)。这里不把末尾的纯插入槽位算进去:向后撑会把
    与下一块之间的空隙吃光,那个槽位就没了。先向后取,不够再向前取;能不能
    取到看相邻的改动块在哪。返回这一块是否变大过。
    """

    block = groups[index]
    size = block[1] - block[0]
    added = block[3] - block[2]
    if max_lines > 1:
        need = max(0, -(-(added - max_lines * size) // (max_lines - 1)))
    else:
        need = 0 if added <= size else added
    forward_limit = groups[index + 1][0] if index + 1 < len(groups) else old_count
    forward = min(need, max(0, forward_limit - block[1]))
    block[1] += forward
    block[3] += forward
    need -= forward
    backward_limit = groups[index - 1][1] if index > 0 else 0
    backward = min(need, max(0, block[0] - backward_limit))
    block[0] -= backward
    block[2] -= backward
    return bool(forward or backward)


def _merge_with_neighbour(groups: list[list[int]], index: int) -> int | None:
    """与相邻的一块合并(连同中间没改的行),返回合并后那一块的下标。

    两侧都有时合并离得近的一边,补丁小一些。没有邻居返回 None。
    """

    previous = groups[index - 1] if index > 0 else None
    following = groups[index + 1] if index + 1 < len(groups) else None
    if previous is None and following is None:
        return None
    if previous is None:
        target = index
    elif following is None:
        target = index - 1
    elif groups[index][0] - previous[1] <= following[0] - groups[index][1]:
        target = index - 1
    else:
        target = index
    first, second = groups[target], groups[target + 1]
    groups[target] = [first[0], second[1], first[2], second[3]]
    del groups[target + 1]
    return target


def _end_slot_free(groups: list[list[int]], index: int) -> bool:
    """块末尾的纯插入槽位是否可用:后面还有没改的行,或者已经到文件末尾。"""

    return index + 1 >= len(groups) or groups[index][1] < groups[index + 1][0]


def _hunks(
    old: tuple[str, ...], new: tuple[str, ...], limits: PatchLimits, *, context: int,
) -> list[dict]:
    """把"旧文件 → 新文件"导成 hunks:每一块改动尽量只带自己那几行。

    分两步。先定下每一块的范围:一块改动的旧行不够当占位时(典型的是一大段
    纯插入),先把两侧没改的行并进来,还不够就跟相邻的改动块合并——并到整个
    文件当一块还放不下,才是补丁协议真的表达不了
    (``delegation_patch_too_large``)。范围都定了,再统一出 hunks:合并与
    撑大会改动已经有过的块,所以不能边定范围边往结果里追加。
    """

    max_lines = limits.max_lines_per_hunk
    groups = _group_opcodes(old, new, context)
    index = 0
    while index < len(groups):
        if _split(
            groups[index], old, new, max_lines,
            end_slot_free=_end_slot_free(groups, index),
        ) is not None:
            index += 1
            continue
        if not _widen(groups, index, len(old), max_lines):
            if _merge_with_neighbour(groups, index) is None:
                raise AgentError("delegation_patch_too_large")
        # 这一块的范围变了:它向前撑可能贴到前一块的末尾,把前一块刚才还
        # 能用的末尾槽位占掉。所以回头从前一块开始重新核一遍。
        index = max(0, index - 1)
    hunks: list[dict] = []
    for index, block in enumerate(groups):
        produced = _split(
            block, old, new, max_lines, end_slot_free=_end_slot_free(groups, index),
        )
        assert produced is not None  # 上一步已经逐块验证过
        hunks.extend(produced)
    return hunks


def _update_change(path: str, before: bytes, after: bytes, limits: PatchLimits) -> dict:
    try:
        old_document = decode_text_document(before, max_lines=limits.max_file_lines)
        new_document = decode_text_document(after, max_lines=limits.max_file_lines)
    except PatchError:
        raise AgentError("delegation_patch_unsupported_file") from None
    # apply_patch 的 UPDATE 保留原文件的换行风格、BOM 与末行换行;副本里这些
    # 变了,就不是 apply_patch 改出来的,补丁表达不了。
    if (old_document.newline, old_document.utf8_bom, old_document.final_newline) != (
        new_document.newline, new_document.utf8_bom, new_document.final_newline,
    ):
        raise AgentError("delegation_patch_unsupported_file")
    hunks = _hunks(old_document.lines, new_document.lines, limits, context=_CONTEXT_LINES)
    if len(hunks) > limits.max_hunks_per_file:
        # 零碎的小块太多:放大上下文并成更少的大块,仍超限就是真的太大。
        hunks = _hunks(
            old_document.lines, new_document.lines, limits, context=len(old_document.lines) + 1,
        )
    if not hunks or len(hunks) > limits.max_hunks_per_file:
        raise AgentError("delegation_patch_too_large")
    return {
        "operation": "update",
        "path": path,
        "base_sha256": _sha256(before),
        "hunks": hunks,
    }


def _add_change(path: str, data: bytes, limits: PatchLimits) -> dict:
    try:
        document = decode_text_document(data, max_lines=limits.max_file_lines)
    except PatchError:
        raise AgentError("delegation_patch_unsupported_file") from None
    content = "\n".join(document.lines) + ("\n" if document.final_newline else "")
    newline = NewlineStyle.CRLF if document.newline == "\r\n" else NewlineStyle.LF
    return {
        "operation": "add",
        "path": path,
        "content": content,
        "newline": newline.value,
        "utf8_bom": document.utf8_bom,
    }


#: 冲突条目里子回合侧内容的单文件上限与总预算(字符)。内容要进父级的模型
#: 上下文,超出上限的只给路径与原因,不给正文。
_MAX_CONFLICT_CONTENT_CHARS: Final[int] = 12_000
_MAX_CONFLICT_DETAIL_CHARS: Final[int] = 48_000


def _live_base(workspace: ChildWorkspace, path: str) -> bytes | None:
    """被改/被删的文件在父级目录里的当前内容;读不到返回 ``None``。"""

    origin = workspace.source_root.joinpath(*PurePosixPath(path).parts)
    try:
        return origin.read_bytes()
    except OSError:
        return None


def _dry_run(
    workspace: ChildWorkspace,
    patch_set: PatchSet,
    originals: dict[str, bytes],
    expected: dict[str, bytes | None],
    limits: PatchLimits,
    max_preview_chars: int,
) -> dict:
    """在一份干净样本上用真正的补丁执行器放一遍,结果必须与副本逐字节一致。"""

    scratch = Path(tempfile.mkdtemp(prefix="koawa-child-verify-", dir=workspace.root.parent))
    resolver = None
    try:
        for change in patch_set.changes:
            target = scratch.joinpath(*PurePosixPath(change.path).parts)
            # 补丁执行器要求父目录已存在(它不建目录)。子回合能加出这个文件,
            # 说明源目录里本来就有这个目录;样本里只放了被改的文件,所以把
            # 目录补出来。
            target.parent.mkdir(parents=True, exist_ok=True)
            if change.operation is PatchOperation.ADD:
                continue
            target.write_bytes(originals[change.path])
        resolver = WorkspacePathResolver(scratch)
        try:
            result = AtomicPatchWorkspace(scratch, resolver, limits=limits).apply(patch_set)
        except PatchError:
            raise AgentError("delegation_patch_verification_failed") from None
        for change in patch_set.changes:
            applied = scratch.joinpath(*PurePosixPath(change.path).parts)
            actual = applied.read_bytes() if applied.is_file() else None
            if actual != expected[change.path]:
                raise AgentError("delegation_patch_verification_failed")
        return json.loads(result.to_tool_content(max_chars=max_preview_chars))
    finally:
        if resolver is not None:
            resolver.close()
        _closed(scratch)


def export_child_patch(
    workspace: ChildWorkspace,
    *,
    change_scope: tuple[str, ...] = (),
    limits: PatchLimits | None = None,
    max_preview_chars: int = 12_000,
    max_patch_chars: int | None = None,
) -> ChildPatch:
    """把副本相对快照的改动导成 apply_patch 文档,并试放验证。

    副本没有任何改动时 ``changed_files`` 为空、``patch_json`` 是空串。
    ``max_patch_chars`` 是调用方在协议上限之外再收的一道(补丁要进父级的模型
    上下文);超过即 ``delegation_patch_too_large``,什么都不交回。

    派单之后父级候选上有了别的写入(#49 冲突流):这些路径的改动**不进补丁**,
    作为 ``conflicts`` 单独交回——每项带原因和子回合想改成的内容,补丁按快照
    基线写,落盘会 ``patch_context_mismatch``。无冲突的部分照常导出、试放验证;
    父级判断重叠后决定抛弃、覆盖还是对冲突部分重新派单。
    """

    limits = limits or PatchLimits()
    if max_patch_chars is not None:
        limits = replace(limits, max_patch_json_chars=min(
            limits.max_patch_json_chars, max_patch_chars,
        ))
    current = _current_files(workspace.root)
    added = sorted(set(current) - set(workspace.manifest))
    deleted = sorted(set(workspace.manifest) - set(current))
    modified = sorted(
        path for path in set(current) & set(workspace.manifest)
        if current[path] != workspace.manifest[path]
    )
    changed = sorted(
        set(added) | set(deleted) | set(modified), key=lambda item: (item.casefold(), item)
    )
    # 测试进程留下的缓存和产物不是子回合的改动。
    changed = [path for path in changed if path not in workspace.test_side_effects]
    if not changed:
        return ChildPatch(
            document={"schema_version": 1, "changes": []},
            patch_json="",
            patch_sha256="",
            changed_files=(),
            preview={},
        )
    if change_scope:
        outside = [path for path in changed if not path_in_scope(path, change_scope)]
        if outside:
            raise AgentError("delegation_patch_outside_scope")
    if len(changed) > limits.max_files:
        raise AgentError("delegation_patch_too_large")

    changes: list[dict] = []
    originals: dict[str, bytes] = {}
    expected: dict[str, bytes | None] = {}
    conflicts: list[dict] = []
    conflict_budget = _MAX_CONFLICT_DETAIL_CHARS

    def _conflict(path: str, reason: str, operation: str) -> None:
        """记一条冲突:路径、原因、子回合想做的事,以及(能给时)想改成的内容。"""

        nonlocal conflict_budget
        entry: dict = {"path": path, "reason": reason, "operation": operation}
        if operation != "delete":
            data = workspace.root.joinpath(*PurePosixPath(path).parts).read_bytes()
            if b"\x00" in data:
                entry["binary"] = True
            else:
                try:
                    text = data.decode("utf-8")
                except UnicodeDecodeError:
                    entry["binary"] = True
                else:
                    if len(text) <= _MAX_CONFLICT_CONTENT_CHARS and conflict_budget >= len(text):
                        entry["content"] = text
                        conflict_budget -= len(text)
                    else:
                        entry["content_omitted"] = True
        conflicts.append(entry)

    for path in changed:
        _safe_relative(path)
        parts = PurePosixPath(path).parts
        if not workspace.check_parent_conflicts:
            # 指定起点(提交/快照)建立的副本:没有父级当前候选可比,不按父级
            # 当前目录核对冲突。补丁的 base_sha256 仍指向起点基线里的内容,
            # 父级落盘时由 apply_patch 自己核对上下文。
            if path in added:
                data = workspace.root.joinpath(*parts).read_bytes()
                changes.append(_add_change(path, data, limits))
                expected[path] = data
                continue
            before = _live_base(workspace, path)
            if before is None:
                raise AgentError("delegation_patch_base_missing")
            if path in deleted:
                changes.append(
                    {"operation": "delete", "path": path, "base_sha256": _sha256(before)},
                )
                expected[path] = None
                originals[path] = before
            else:
                after = workspace.root.joinpath(*parts).read_bytes()
                originals[path] = before
                changes.append(_update_change(path, before, after, limits))
                expected[path] = after
            continue
        live = workspace.source_root.joinpath(*parts)
        if path in added:
            if live.exists():
                # 父级候选里已经有同名文件:这份新增落不下去,列为冲突。
                _conflict(path, "candidate_exists", "add")
                continue
            data = workspace.root.joinpath(*parts).read_bytes()
            changes.append(_add_change(path, data, limits))
            expected[path] = data
            continue
        before = _live_base(workspace, path)
        if before is None:
            if path in deleted:
                # 父级也把它删了:结局与子回合的意图一致,不算冲突,不再交回。
                continue
            # 父级删了它:补丁按快照基线写,落不下去。
            _conflict(path, "candidate_deleted", "update")
            continue
        if _sha256(before) != workspace.manifest.get(path):
            # 父级改成了别的内容:补丁按快照基线写,落不下去。
            _conflict(path, "candidate_changed", "delete" if path in deleted else "update")
            continue
        if path in deleted:
            changes.append(
                {"operation": "delete", "path": path, "base_sha256": _sha256(before)},
            )
            expected[path] = None
            originals[path] = before
        else:
            after = workspace.root.joinpath(*parts).read_bytes()
            originals[path] = before
            changes.append(_update_change(path, before, after, limits))
            expected[path] = after
    if not changes:
        # 每一处改动都与父级候选冲突:没有可交回的补丁,冲突清单就是答案。
        return ChildPatch(
            document={"schema_version": 1, "changes": []},
            patch_json="",
            patch_sha256="",
            changed_files=(),
            preview={},
            conflicts=tuple(conflicts),
        )

    document = {"schema_version": 1, "changes": changes}
    patch_json = json.dumps(document, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    try:
        patch_set = parse_patch_document(patch_json, limits)
    except PatchError as error:
        code = (
            "delegation_patch_too_large"
            if error.code in {
                "patch_document_too_large", "patch_file_limit_exceeded",
                "patch_hunk_limit_exceeded", "patch_file_line_limit_exceeded",
            }
            else "delegation_patch_unsupported_file"
        )
        raise AgentError(code) from None
    preview = _dry_run(workspace, patch_set, originals, expected, limits, max_preview_chars)
    return ChildPatch(
        document=document,
        patch_json=patch_json,
        patch_sha256=patch_set.document_sha256,
        changed_files=tuple(
            change["path"] for change in changes
        ),
        preview=preview,
        conflicts=tuple(conflicts),
    )


# ---------------------------------------------------------------- 子回合的测试证据


#: 交给父级的测试证据里最多列这么多条运行记录。
_MAX_REPORTED_TEST_RUNS: Final[int] = 8
#: 交给父级的"测试副作用路径"最多列这么多条。
_MAX_REPORTED_SIDE_EFFECTS: Final[int] = 16


@dataclass(frozen=True, slots=True)
class ChildTestRun:
    """子回合在自己的副本上的一次测试运行。"""

    profile_id: str
    outcome: str
    exit_code: int | None
    #: 运行器报的"运行期间输入变了"。
    inputs_changed: bool
    #: 运行前、运行后副本的内容摘要(测试副作用不计入)。
    state_before: str
    state_after: str


@dataclass(frozen=True, slots=True)
class ChildTestEvidence:
    """子回合的测试证据。只说明子回合自己的那一版副本,不说明真实目录。

    证据把三样东西对上:目标基线(派单那一刻的快照)、最终补丁(随证据一起
    交回)、被测的那一版副本。
    """

    runs: tuple[ChildTestRun, ...]
    final_state_digest: str
    side_effect_paths: tuple[str, ...] = ()
    #: 快照的内容摘要:这份证据的目标基线。
    baseline_sha256: str = ""
    #: 规定测试的 profile id,与父级配置里的同一份。
    required_profiles: tuple[str, ...] = ()

    def _vouches_for_handover(self, run: ChildTestRun) -> bool:
        """这次运行通过,且被测的就是交回的这一版。

        运行前后副本一致、运行之后副本没有再改,才算对得上。测试之后再改过
        代码,证据就说明不了交回的这一版。
        """

        return (
            run.outcome == "passed"
            and not run.inputs_changed
            and run.state_before == run.state_after == self.final_state_digest
        )

    @property
    def current_candidate_passed(self) -> bool:
        """最近一次运行是否替交回的这一版背书。"""

        if not self.runs:
            return False
        return self._vouches_for_handover(self.runs[-1])

    @property
    def required_profiles_passed(self) -> bool:
        """每个规定测试 profile 最近一次运行都通过,且被测的都是交回的这一版。

        子任务各自通过的测试只说明各自的候选:这个结论进不了父级的完成闸门,
        父级落盘之后仍要在自己的候选上重跑规定测试。
        """

        for profile_id in self.required_profiles:
            latest = next(
                (run for run in reversed(self.runs) if run.profile_id == profile_id), None
            )
            if latest is None or not self._vouches_for_handover(latest):
                return False
        return True

    def to_document(self) -> dict[str, object]:
        return {
            "run_count": len(self.runs),
            "current_candidate_passed": self.current_candidate_passed,
            "runs": [
                {
                    "profile_id": run.profile_id,
                    "outcome": run.outcome,
                    "exit_code": run.exit_code,
                    "inputs_changed": run.inputs_changed,
                }
                for run in self.runs[-_MAX_REPORTED_TEST_RUNS:]
            ],
            "side_effect_paths": list(self.side_effect_paths[:_MAX_REPORTED_SIDE_EFFECTS]),
            "baseline_sha256": self.baseline_sha256,
            "candidate_sha256": self.final_state_digest,
            "required_profiles": list(self.required_profiles),
            # 没有规定测试时不适用,不给一个空心的 true。
            "required_profiles_passed": (
                self.required_profiles_passed if self.required_profiles else None
            ),
        }


class _CopyGitFacade(GitFacade):
    """验证账本需要一个 GitFacade;副本不带 ``.git``,这里给一个没有仓库的。

    账本的测试路径(``reserve_test`` / ``record_test``)不读 Git。父级目录里受
    保护的文件在副本里是快照的一部分,仍由保护模式拦。
    """

    def __init__(self) -> None:
        self._baseline = GitStatusSnapshot((), _sha256(b"[]"))
        self._protected_paths = self._baseline_paths = frozenset()

    def status(self, *, progress_guard=None) -> GitStatusSnapshot:
        return GitStatusSnapshot((), _sha256(b"[]"))

    def diff(self, *, progress_guard=None) -> GitDiffSnapshot:
        return GitDiffSnapshot((), "", _sha256(b""), False, _sha256(b"[]"))

    def baseline_unchanged(self) -> bool:
        return True

    def baseline_ref(self) -> None:
        # 副本没有提交;它的基线是快照,摘要记在证据的 baseline_sha256 里。
        return None


class _EvidenceRunner:
    """子回合的测试运行器:同一个运行器,多记一份"被测的是哪一版副本"。"""

    def __init__(self, runner, workspace: ChildWorkspace) -> None:
        self._runner = runner
        self._workspace = workspace
        self.runs: list[ChildTestRun] = []

    def __getattr__(self, name):
        # ``release_contract`` 之类的访问器原样透给真实运行器。
        return getattr(self._runner, name)

    @property
    def profile_ids(self):
        return self._runner.profile_ids

    def validate_profile(self, profile_id: str) -> None:
        self._runner.validate_profile(profile_id)

    def run(self, profile_id: str, **options):
        before = _current_files(self._workspace.root)
        result = self._runner.run(profile_id, **options)
        after = _current_files(self._workspace.root)
        touched = {
            path for path in set(before) | set(after) if before.get(path) != after.get(path)
        }
        self._workspace.test_side_effects.update(touched)
        self.runs.append(
            ChildTestRun(
                profile_id=profile_id,
                outcome=result.outcome.value,
                exit_code=result.exit_code,
                inputs_changed=bool(result.inputs_changed),
                state_before=_state_digest(before, touched),
                state_after=_state_digest(after, touched),
            )
        )
        return result


def _reportable_side_effect(path: str) -> bool:
    """字节码缓存不值得占父级的上下文;它们已经不会进入补丁。"""

    return "__pycache__" not in PurePosixPath(path).parts[:-1]


class ChildTestRecorder:
    """编码子回合的测试面:父级同一个运行器绑定在副本上,外加证据记录。"""

    def __init__(self, runner, workspace: ChildWorkspace, *, required_profiles=()) -> None:
        self._workspace = workspace
        self._required_profiles = tuple(required_profiles)
        self.runner = _EvidenceRunner(runner, workspace)
        self._verification = VerificationLedger(
            _CopyGitFacade(), profile_ids=runner.profile_ids,
        )

    def register(self, registry) -> None:
        register_test_tool(
            registry,
            runner=self.runner,
            git=_CopyGitFacade(),
            verification=self._verification,
            limits=D5ToolLimits(),
            release_contracts=getattr(self.runner, "release_contract", None),
        )

    def evidence(self) -> ChildTestEvidence:
        return ChildTestEvidence(
            runs=tuple(self.runner.runs),
            final_state_digest=self._workspace.state_digest(),
            side_effect_paths=tuple(
                path for path in sorted(self._workspace.test_side_effects)
                if _reportable_side_effect(path)
            ),
            baseline_sha256=_sha256(
                json.dumps(
                    self._workspace.manifest, sort_keys=True, separators=(",", ":")
                ).encode("utf-8")
            ),
            required_profiles=self._required_profiles,
        )


# ---------------------------------------------------------------- 子回合工具面

#: 编码子回合在副本里能用的工具:读三个 + apply_patch + run_test_profile
#: (测试面要父级配置了可用的测试 profile 才会登记)。没有 git 类工具
#: (repo_map/git_status/git_diff)——副本不带 .git,它们在副本上没有意义。
CODING_TOOLS: Final = frozenset(
    {"read_file", "list_files", "search_text", "apply_patch", "run_test_profile"}
)


def _scope_gate(change_scope: tuple[str, ...]):
    """子回合副本上的 apply_patch 范围门:声明范围外的路径在写入之前整份拒绝。

    只是即时反馈(子回合当场知道改错了地方,不必等整回合跑完);权威的
    范围核对在导出补丁时再做一次。
    """

    if not change_scope:
        return None

    def gate(path: str) -> ToolExecutionResult | None:
        if path_in_scope(path, change_scope):
            return None
        return tool_error_result(
            "delegation_patch_outside_scope", reason="path_outside_declared_scope",
        )

    return gate


def build_child_registry(
    root,
    *,
    change_scope: tuple[str, ...] = (),
    protected_patterns: tuple[str, ...] = (),
    repository_limits: RepositoryToolLimits | None = None,
    patch_limits: PatchLimits | None = None,
    test_recorder: ChildTestRecorder | None = None,
    disclosure_mode=None,
    recipient=None,
) -> RepositoryToolRegistry:
    """给副本配一份工具面:读三个 + apply_patch,全部绑定在副本目录上。

    与父级的 coding 注册表同一个构造方式(``build_coding_tool_registry``),
    多两样:父级配置里的保护模式照旧生效(子回合当场知道哪些路径不许改,
    而不是等父级落盘时才被拒),以及上面那个范围门。给了 ``test_recorder``
    时再加 ``run_test_profile``:测试跑在副本上,证据记在 recorder 里。
    """

    repository_limits = repository_limits or RepositoryToolLimits()
    patch_limits = patch_limits or PatchLimits()
    if not isinstance(repository_limits, RepositoryToolLimits):
        raise TypeError("repository_limits must be RepositoryToolLimits")
    if not isinstance(patch_limits, PatchLimits):
        raise TypeError("patch_limits must be PatchLimits")
    if patch_limits.max_file_bytes > repository_limits.max_file_bytes:
        raise ToolConfigurationError("incompatible_coding_tool_limits")
    resolver = WorkspacePathResolver(
        root,
        hard_max_read_bytes=max(
            repository_limits.max_file_bytes, patch_limits.max_file_bytes
        ),
        hard_max_directory_scan_entries=repository_limits.max_directory_scan_entries,
    )
    try:
        registry = RepositoryToolRegistry(resolver)
        register_kwargs = {"limits": repository_limits}
        if disclosure_mode is not None:
            register_kwargs["disclosure_mode"] = disclosure_mode
            register_kwargs["recipient"] = recipient
        register_repository_tools(registry, resolver, **register_kwargs)
        register_patch_tool(
            registry,
            root,
            resolver,
            limits=patch_limits,
            protected_patterns=tuple(protected_patterns),
            path_gate=_scope_gate(tuple(change_scope)),
        )
        if test_recorder is not None:
            test_recorder.register(registry)
        return registry
    except BaseException:
        resolver.close()
        raise


def parent_patch_limits(registry) -> PatchLimits:
    """导出补丁时沿用的限额:文档大小上限取父级 apply_patch 对外声明的那个。

    父级注册表用别的限额构造时,子回合导出的补丁不能大到父级自己都收不下。
    其余限额取默认值;父级没有 apply_patch(或声明不合法)时整体回落到默认。
    """

    default = PatchLimits()
    get_definitions = getattr(registry, "definitions", None)
    if not callable(get_definitions):
        return default
    try:
        definitions = get_definitions()
    except Exception:
        return default
    for definition in definitions:
        if getattr(definition, "name", None) != "apply_patch":
            continue
        try:
            declared = definition.input_schema["properties"]["patch_json"]["maxLength"]
            if (
                isinstance(declared, int)
                and not isinstance(declared, bool)
                and declared > 0
                and declared != default.max_patch_json_chars
            ):
                return replace(default, max_patch_json_chars=declared)
        except (AttributeError, KeyError, TypeError, ValueError, ToolConfigurationError):
            return default
    return default


__all__ = [
    "CODING_TOOLS",
    "ChildPatch",
    "ChildTestEvidence",
    "ChildTestRecorder",
    "ChildTestRun",
    "ChildWorkspace",
    "DEFAULT_MAX_SNAPSHOT_BYTES",
    "DEFAULT_MAX_SNAPSHOT_FILE_BYTES",
    "DEFAULT_MAX_SNAPSHOT_FILES",
    "build_child_registry",
    "export_child_patch",
    "open_child_workspace",
    "open_child_workspace_from_commit",
    "parent_patch_limits",
    "resolve_commit_ref",
]
