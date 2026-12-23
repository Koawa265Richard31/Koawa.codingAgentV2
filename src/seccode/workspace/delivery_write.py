"""交付写回：写前逐文件复核、临时文件、原子替换、删除与回滚。

任何复核不一致都在第一次写之前抛出；写入用同目录临时文件 + ``os.replace``，
删除用 ``os.remove``；中途失败时按已提交顺序逆序回滚。回滚不完整时显式抛
``workspace_delivery_outcome_unknown``，绝不伪装成功。

边界：依赖标准库、``..path_rules`` 的链接判定、``delivery_snapshot`` 的限定
路径/有界读取、``delivery_support`` 的小工具与 ``delivery_models`` 的值模型。
"""

from __future__ import annotations

import errno
import os
import stat
import tempfile
from dataclasses import dataclass

from ..path_rules import is_link_or_reparse
from .delivery_models import (
    DeliveryChange,
    DeliveryPlan,
    WorkspaceDeliveryError,
    _MAX_DELIVERY_BYTES,
    _MAX_FILE_BYTES,
    _TEMP_PREFIX,
    _WRITE_KINDS,
)
from .delivery_snapshot import (
    _read_bounded,
    _read_expected,
    _required_bytes,
    _sha256_bytes,
    _target_path,
    _walk_path,
)
from .delivery_support import _discard_temps, _file_mode, _unlink_quietly


@dataclass(frozen=True, slots=True)
class _PreparedWrites:
    candidate_data: dict[str, bytes]
    base_data: dict[str, bytes]
    base_modes: dict[str, int]


def _verify_and_collect(plan: DeliveryPlan, target: str) -> _PreparedWrites:
    """逐文件复核基线并预读候选字节；任何不一致都在首次写之前抛出。"""

    base_index = {os.path.normcase(item.path): item for item in plan.base_snapshot}
    candidate_index = {
        os.path.normcase(item.path): item for item in plan.candidate_snapshot
    }
    if _required_bytes(plan.changes, base_index, candidate_index) > _MAX_DELIVERY_BYTES:
        raise WorkspaceDeliveryError("workspace_delivery_too_large")

    candidate_data: dict[str, bytes] = {}
    base_data: dict[str, bytes] = {}
    base_modes: dict[str, int] = {}
    for change in plan.changes:
        key = os.path.normcase(change.path)
        target_path, info = _walk_path(
            target, change.path,
            missing_code="workspace_delivery_baseline_mismatch",
            link_code="workspace_delivery_baseline_mismatch",
            allow_missing_final=change.kind == "added",
        )
        if change.kind == "added":
            if info is not None:
                raise WorkspaceDeliveryError("workspace_delivery_baseline_mismatch")
        else:
            if info is None:
                raise WorkspaceDeliveryError("workspace_delivery_baseline_mismatch")
            base_entry = base_index[key]
            base_data[change.path] = _read_expected(
                target_path, base_entry.size, base_entry.sha256,
                "workspace_delivery_baseline_mismatch",
            )
            base_modes[change.path] = stat.S_IMODE(info.st_mode)
        if change.kind in _WRITE_KINDS:
            candidate_entry = candidate_index[key]
            candidate_path, _ = _walk_path(
                plan.candidate_root, change.path,
                missing_code="workspace_delivery_snapshot_changed",
                link_code="workspace_delivery_snapshot_changed",
            )
            candidate_data[change.path] = _read_expected(
                candidate_path, candidate_entry.size, candidate_entry.sha256,
                "workspace_delivery_snapshot_changed",
            )
    return _PreparedWrites(candidate_data, base_data, base_modes)


def _apply_writes(
    plan: DeliveryPlan, target: str, writes: _PreparedWrites
) -> None:
    temps: list[str] = []
    committed: list[DeliveryChange] = []
    mutated = False
    try:
        staged: list[tuple[DeliveryChange, str]] = []
        for change in plan.changes:
            if change.kind == "deleted":
                continue
            target_path = _target_path(target, change.path)
            mode = _file_mode(
                writes.base_modes.get(change.path, stat.S_IMODE(change.mode))
            )
            temp_path = _write_temp_file(
                os.path.dirname(target_path), writes.candidate_data[change.path], mode
            )
            temps.append(temp_path)
            staged.append((change, temp_path))
        for change, temp_path in staged:
            os.replace(temp_path, _target_path(target, change.path))
            temps.remove(temp_path)
            committed.append(change)
            mutated = True
        for change in plan.changes:
            if change.kind != "deleted":
                continue
            os.remove(_target_path(target, change.path))
            committed.append(change)
            mutated = True
        _verify_written(plan, target)
    except Exception:
        _discard_temps(temps)
        if not mutated:
            raise WorkspaceDeliveryError(
                "workspace_delivery_write_failed"
            ) from None
        if _rollback(committed, target, writes):
            raise WorkspaceDeliveryError(
                "workspace_delivery_write_failed"
            ) from None
        raise WorkspaceDeliveryError(
            "workspace_delivery_outcome_unknown"
        ) from None
    finally:
        _discard_temps(temps)


def _write_temp_file(parent: str, data: bytes, mode: int) -> str:
    descriptor, temp_path = tempfile.mkstemp(
        prefix=_TEMP_PREFIX, suffix=".tmp", dir=parent
    )
    try:
        view = memoryview(data)
        while view:
            written = os.write(descriptor, view)
            if written <= 0:
                raise OSError(errno.EIO, "short write")
            view = view[written:]
        os.fsync(descriptor)
    except Exception:
        try:
            os.close(descriptor)
        except OSError:
            pass
        _unlink_quietly(temp_path)
        raise
    os.close(descriptor)
    try:
        os.chmod(temp_path, mode)
    except OSError:
        _unlink_quietly(temp_path)
        raise
    return temp_path


def _verify_written(plan: DeliveryPlan, target: str) -> None:
    candidate_index = {
        os.path.normcase(item.path): item for item in plan.candidate_snapshot
    }
    for change in plan.changes:
        target_path = _target_path(target, change.path)
        if change.kind == "deleted":
            if os.path.lexists(target_path):
                raise WorkspaceDeliveryError("workspace_delivery_snapshot_changed")
            continue
        entry = candidate_index[os.path.normcase(change.path)]
        try:
            info = os.lstat(target_path)
        except OSError:
            raise WorkspaceDeliveryError(
                "workspace_delivery_snapshot_changed"
            ) from None
        if is_link_or_reparse(info) or not stat.S_ISREG(info.st_mode):
            raise WorkspaceDeliveryError("workspace_delivery_snapshot_changed")
        try:
            data = _read_bounded(target_path, entry.size + 1)
        except OSError:
            raise WorkspaceDeliveryError(
                "workspace_delivery_snapshot_changed"
            ) from None
        if len(data) != entry.size or _sha256_bytes(data) != entry.sha256:
            raise WorkspaceDeliveryError("workspace_delivery_snapshot_changed")


def _rollback(
    committed: list[DeliveryChange], target: str, writes: _PreparedWrites
) -> bool:
    succeeded = True
    for change in reversed(committed):
        try:
            target_path = _target_path(target, change.path)
            if change.kind == "added":
                try:
                    info = os.lstat(target_path)
                except FileNotFoundError:
                    continue
                except OSError:
                    succeeded = False
                    continue
                if is_link_or_reparse(info) or not stat.S_ISREG(info.st_mode):
                    succeeded = False
                    continue
                current = _read_bounded(target_path, _MAX_FILE_BYTES)
                if current != writes.candidate_data.get(change.path):
                    succeeded = False
                    continue
                os.remove(target_path)
                continue
            data = writes.base_data[change.path]
            mode = _file_mode(writes.base_modes[change.path])
            temp_path = _write_temp_file(os.path.dirname(target_path), data, mode)
            try:
                os.replace(temp_path, target_path)
            except OSError:
                _unlink_quietly(temp_path)
                raise
        except Exception:
            succeeded = False
    return succeeded
