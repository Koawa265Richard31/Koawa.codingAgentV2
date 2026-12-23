"""交付锁：全仓唯一的锁定位、锁位置安全判定与获取/释放实现。

锁文件必须落在宿主目标根与候选根之外、且路径不含 ``.git`` 组件；缺省位置是
候选根父目录下的 ``delivery.lock``（私有工作区）。真正的互斥语义来自同级
``descriptor_lock``，本模块只负责定位、安全检查与非阻塞获取/释放。

边界：只依赖标准库、``..path_rules`` 的路径判定、``descriptor_lock`` 与
``delivery_models`` 的稳定错误码。其它模块禁止复制本实现。
"""

from __future__ import annotations

import errno
import os
import stat
from pathlib import PurePath

from ..path_rules import is_link_or_reparse, is_within
from .delivery_models import WorkspaceDeliveryError, _GIT_COMPONENT, _LOCK_NAME
from .descriptor_lock import lock_descriptor, unlock_descriptor


def _resolve_lock_path(
    lock_path: str | os.PathLike[str] | None,
    candidate_root: str,
    target_root: str,
    identity: str,
) -> str:
    if lock_path is None:
        lock_path = os.path.join(os.path.dirname(candidate_root), _LOCK_NAME)
    try:
        raw = os.fspath(lock_path)
    except TypeError:
        raise WorkspaceDeliveryError("workspace_delivery_lock_unsafe") from None
    if not isinstance(raw, str) or not raw or "\x00" in raw:
        raise WorkspaceDeliveryError("workspace_delivery_lock_unsafe")
    path = os.path.abspath(raw)
    if not _lock_location_safe(path, candidate_root, target_root):
        raise WorkspaceDeliveryError("workspace_delivery_lock_unsafe")
    return path


def _lock_location_safe(path: str, candidate_root: str, target_root: str) -> bool:
    name = os.path.basename(path)
    if name in {"", ".", ".."}:
        return False
    if _has_git_component(path):
        return False
    parent = os.path.dirname(path)
    try:
        real_parent = os.path.realpath(parent, strict=True)
    except (OSError, ValueError):
        real_parent = os.path.abspath(parent)
    resolved = os.path.join(real_parent, name)
    if _has_git_component(resolved):
        return False
    if is_within(resolved, candidate_root) or is_within(resolved, target_root):
        return False
    try:
        info = os.lstat(resolved)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return not is_link_or_reparse(info) and stat.S_ISREG(info.st_mode)


def _has_git_component(path: str) -> bool:
    try:
        parts = PurePath(path).parts
    except (TypeError, ValueError):
        return True
    return any(
        part.rstrip(" .").casefold() == _GIT_COMPONENT for part in parts
    )


def _prepare_lock_directory(path: str) -> None:
    parent = os.path.dirname(path)
    if not parent:
        raise WorkspaceDeliveryError("workspace_delivery_lock_unsafe")
    try:
        info = os.lstat(parent)
    except FileNotFoundError:
        try:
            os.makedirs(parent, mode=0o700, exist_ok=True)
            info = os.lstat(parent)
        except OSError:
            raise WorkspaceDeliveryError(
                "workspace_delivery_lock_unsafe"
            ) from None
    except OSError:
        raise WorkspaceDeliveryError("workspace_delivery_lock_unsafe") from None
    if is_link_or_reparse(info) or not stat.S_ISDIR(info.st_mode):
        raise WorkspaceDeliveryError("workspace_delivery_lock_unsafe")


def _acquire_lock(path: str) -> int:
    _prepare_lock_directory(path)
    try:
        existing = os.lstat(path)
    except FileNotFoundError:
        existing = None
    except OSError:
        raise WorkspaceDeliveryError("workspace_delivery_lock_unsafe") from None
    if existing is not None and (
        is_link_or_reparse(existing) or not stat.S_ISREG(existing.st_mode)
    ):
        raise WorkspaceDeliveryError("workspace_delivery_lock_unsafe")
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_BINARY", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags, 0o600)
    except OSError as error:
        if getattr(error, "errno", None) == errno.ELOOP:
            raise WorkspaceDeliveryError("workspace_delivery_lock_unsafe") from None
        raise WorkspaceDeliveryError("workspace_delivery_locked") from None
    try:
        lock_descriptor(descriptor)
    except OSError:
        os.close(descriptor)
        raise WorkspaceDeliveryError("workspace_delivery_locked") from None
    return descriptor


def _release_lock(descriptor: int) -> None:
    try:
        unlock_descriptor(descriptor)
    except OSError:
        pass
    finally:
        os.close(descriptor)
