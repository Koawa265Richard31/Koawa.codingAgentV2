"""交付门的文件快照：宿主身份摘要、限定路径遍历、有界哈希与读取。

本模块只做只读扫描与字节读取：不持锁、不写宿主、不生成审批视图。快照口径
是交付门的唯一标准——只收录普通文件，跳过任意层级的 ``.git`` 组件与链接/
reparse point，路径一律为相对 POSIX 路径；``deliver`` 用同一口径复核候选副本。

边界：依赖标准库、``..path_rules`` 的链接判定、同级 ``identity`` 的宿主身份
摘要与 ``snapshot`` 的快照模型；错误码与限额来自 ``delivery_models``。
"""

from __future__ import annotations

import errno
import hashlib
import os
import stat

from ..path_rules import is_link_or_reparse
from .delivery_models import (
    DeliveryChange,
    WorkspaceDeliveryError,
    _CHUNK_BYTES,
    _GIT_COMPONENT,
    _MAX_ENTRIES,
    _MAX_FILE_BYTES,
    _MAX_SNAPSHOT_BYTES,
    _WRITE_KINDS,
    _check_limit,
)
from .identity import canonical_digest, host_identity_document
from .snapshot import SnapshotEntry, SnapshotError, canonical_snapshot_path


def host_identity_digest(root: str | os.PathLike[str]) -> str:
    """目标目录的宿主身份：真实路径 + 设备 + 文件标识的规范摘要（schema v1）。

    普通文件夹没有 git 身份，交付锁与写前复核都绑定这个摘要；目录被替换或
    重建后摘要变化，A 版批准不能用于新的目录。摘要与 sandbox 候选副本的
    ``host_identity_digest`` 同口径，可直接互传。
    """

    return _identity_digest(_resolve_directory(root, "workspace_delivery_root_invalid"))


def capture_snapshot(
    root: str | os.PathLike[str],
    *,
    max_entries: int = _MAX_ENTRIES,
    max_total_bytes: int = _MAX_SNAPSHOT_BYTES,
) -> tuple[SnapshotEntry, ...]:
    """扫描 ``root`` 下的普通文件，返回按路径排序的快照。

    跳过任意层级的 ``.git`` 组件与链接/reparse point；无法用相对 POSIX 路径
    表达的文件名（非法 UTF-8、DOS 保留名等）不进入快照。超过条目/字节上限
    抛 ``workspace_delivery_too_large``。调用方拿到的结果必须原样交给
    :func:`prepare`，``deliver`` 会用同一口径复核候选目录。
    """

    _check_limit(max_entries, "workspace_delivery_request_invalid")
    _check_limit(max_total_bytes, "workspace_delivery_request_invalid")
    resolved = _resolve_directory(root, "workspace_delivery_root_invalid")
    entries: list[SnapshotEntry] = []
    total = 0
    pending: list[tuple[str, str]] = [(resolved, "")]
    while pending:
        directory, relative = pending.pop()
        try:
            with os.scandir(directory) as iterator:
                children = sorted(iterator, key=lambda item: item.name)
        except OSError:
            raise WorkspaceDeliveryError("workspace_delivery_snapshot_invalid") from None
        for child in children:
            name = child.name
            if name.casefold() == _GIT_COMPONENT:
                continue
            child_relative = name if not relative else f"{relative}/{name}"
            try:
                info = child.stat(follow_symlinks=False)
            except OSError:
                raise WorkspaceDeliveryError("workspace_delivery_snapshot_invalid") from None
            if is_link_or_reparse(info):
                continue
            if stat.S_ISDIR(info.st_mode):
                pending.append((child.path, child_relative))
                continue
            if not stat.S_ISREG(info.st_mode):
                continue
            try:
                path = canonical_snapshot_path(child_relative)
            except SnapshotError:
                continue
            if info.st_size > _MAX_FILE_BYTES:
                raise WorkspaceDeliveryError("workspace_delivery_too_large")
            if len(entries) + 1 > max_entries:
                raise WorkspaceDeliveryError("workspace_delivery_too_large")
            digest, size = _hash_file(child.path)
            total += size
            if total > max_total_bytes:
                raise WorkspaceDeliveryError("workspace_delivery_too_large")
            entries.append(
                SnapshotEntry(path, digest, size, stat.S_IMODE(info.st_mode))
            )
    entries.sort(key=lambda item: item.path)
    return tuple(entries)


def _required_bytes(
    changes: tuple[DeliveryChange, ...],
    base_index: dict[str, SnapshotEntry],
    candidate_index: dict[str, SnapshotEntry],
) -> int:
    required = 0
    for change in changes:
        key = os.path.normcase(change.path)
        if change.kind in _WRITE_KINDS:
            required += candidate_index[key].size
        if change.kind != "added":
            required += base_index[key].size
    return required


def _resolve_directory(
    root: str | os.PathLike[str], code: str
) -> str:
    try:
        raw = os.fspath(root)
    except TypeError:
        raise WorkspaceDeliveryError(code) from None
    if not isinstance(raw, str) or not raw or "\x00" in raw:
        raise WorkspaceDeliveryError(code)
    try:
        absolute = os.path.abspath(raw)
        info = os.lstat(absolute)
    except (OSError, ValueError):
        raise WorkspaceDeliveryError(code) from None
    if is_link_or_reparse(info) or not stat.S_ISDIR(info.st_mode):
        raise WorkspaceDeliveryError(code)
    try:
        resolved = os.path.realpath(absolute, strict=True)
        resolved_info = os.lstat(resolved)
    except (OSError, ValueError):
        raise WorkspaceDeliveryError(code) from None
    if is_link_or_reparse(resolved_info) or not stat.S_ISDIR(resolved_info.st_mode):
        raise WorkspaceDeliveryError(code)
    return resolved


def _identity_digest(resolved_root: str) -> str:
    """与沙箱候选副本、容器挂载摘要相同的宿主身份（schema v1）。"""

    try:
        info = os.stat(resolved_root)
    except OSError:
        raise WorkspaceDeliveryError("workspace_delivery_root_invalid") from None
    if not stat.S_ISDIR(info.st_mode):
        raise WorkspaceDeliveryError("workspace_delivery_root_invalid")
    return canonical_digest(host_identity_document(resolved_root, info))


def _walk_path(
    root: str,
    relative: str,
    *,
    missing_code: str,
    link_code: str,
    allow_missing_final: bool = False,
) -> tuple[str, os.stat_result | None]:
    """在 ``root`` 下逐组件 lstat；链接/reparse 一律按 ``link_code`` 拒绝。"""

    parts = relative.split("/")
    current = root
    info: os.stat_result | None = None
    for index, part in enumerate(parts):
        current = os.path.join(current, part)
        try:
            info = os.lstat(current)
        except FileNotFoundError:
            if allow_missing_final and index == len(parts) - 1:
                return current, None
            raise WorkspaceDeliveryError(missing_code) from None
        except OSError:
            raise WorkspaceDeliveryError(missing_code) from None
        if is_link_or_reparse(info):
            raise WorkspaceDeliveryError(link_code) from None
        if index < len(parts) - 1:
            if not stat.S_ISDIR(info.st_mode):
                raise WorkspaceDeliveryError(missing_code) from None
        elif not stat.S_ISREG(info.st_mode):
            raise WorkspaceDeliveryError(missing_code) from None
    return current, info


def _target_path(root: str, relative: str) -> str:
    return os.path.join(root, *relative.split("/"))


def _sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _hash_file(path: str) -> tuple[str, int]:
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
    no_follow = getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags | no_follow)
    except OSError:
        raise WorkspaceDeliveryError("workspace_delivery_snapshot_invalid") from None
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise WorkspaceDeliveryError("workspace_delivery_snapshot_invalid")
        digest = hashlib.sha256()
        size = 0
        while True:
            chunk = os.read(descriptor, _CHUNK_BYTES)
            if not chunk:
                break
            size += len(chunk)
            if size > _MAX_FILE_BYTES:
                raise WorkspaceDeliveryError("workspace_delivery_too_large")
            digest.update(chunk)
        return digest.hexdigest(), size
    except OSError:
        raise WorkspaceDeliveryError("workspace_delivery_snapshot_invalid") from None
    finally:
        os.close(descriptor)


def _read_expected(path: str, size: int, sha256: str, code: str) -> bytes:
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
    no_follow = getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags | no_follow)
    except OSError:
        raise WorkspaceDeliveryError(code) from None
    try:
        try:
            info = os.fstat(descriptor)
        except OSError:
            raise WorkspaceDeliveryError(code) from None
        if not stat.S_ISREG(info.st_mode) or info.st_size != size:
            raise WorkspaceDeliveryError(code)
        chunks: list[bytes] = []
        remaining = size
        while remaining > 0:
            chunk = os.read(descriptor, min(_CHUNK_BYTES, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        if remaining != 0:
            raise WorkspaceDeliveryError(code)
        if os.read(descriptor, 1):
            raise WorkspaceDeliveryError(code)
        data = b"".join(chunks)
        if _sha256_bytes(data) != sha256:
            raise WorkspaceDeliveryError(code)
        return data
    except OSError:
        raise WorkspaceDeliveryError(code) from None
    finally:
        os.close(descriptor)


def _read_bounded(path: str, limit: int) -> bytes:
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
    no_follow = getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags | no_follow)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise OSError(errno.EINVAL, "not a regular file")
        chunks: list[bytes] = []
        remaining = limit
        while remaining > 0:
            chunk = os.read(descriptor, min(_CHUNK_BYTES, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        if os.read(descriptor, 1):
            raise OSError(errno.EFBIG, "file grew beyond limit")
        return b"".join(chunks)
    finally:
        os.close(descriptor)
