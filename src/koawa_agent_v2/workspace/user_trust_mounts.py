"""user_trust 挂载授权模型：显式挂载树内读写，范围外读取先审批。

纯模型层，只依赖标准库、共享词法规则与 ``..approval_decision``（纯值对象）；
不读文件正文、不持久化、不实现审批引擎、不调用入口识别，也不套用低权限模式
的排除清单。挂载动作授予该目录树内
实际路径的读写授权，仍受宿主操作系统权限限制；边界一律按 ``Path.resolve``
得到的实际位置核对，链接与 junction 因此按目标落点判定。错误只含稳定错误码，
异常正文不回显宿主绝对路径。

路径解析/文本校验见 :mod:`.user_trust_paths`，值模型见
:mod:`.user_trust_models`，读取扩围见 :mod:`.user_trust_expansion`。
"""

from __future__ import annotations

import os
from collections.abc import Iterable
from pathlib import Path

from ..path_rules import InvalidRelativePath, is_within, validate_component
from .scope import ScopePathKind
from .user_trust_expansion import MountExpansionMixin
from .user_trust_models import (
    MountExpansionRequest,
    MountGrant,
    ReadTarget,
    UserTrustError,
    _ApprovedTarget,
)
from .user_trust_paths import (
    _actual_kind,
    _bind_mounts,
    _caller_text,
    _kind,
    _relative,
    _resolve_base,
    _resolve_existing,
)


class UserTrustMounts(MountExpansionMixin):
    """绑定 base 的挂载集合与读取扩围；不可变，扩围返回新实例或原实例。

    模型层不强制至少一个挂载：空声明列表合法，``user_trust_mounts_required``
    由模式激活方（E3）负责。已批准的读取目标只影响读取，绝不产生写权限。
    """

    __slots__ = ("_base", "_mounts", "_approved")

    def __init__(
        self, base: str | os.PathLike[str], declarations: Iterable[str]
    ) -> None:
        base_path = _resolve_base(base)
        object.__setattr__(self, "_base", base_path)
        object.__setattr__(self, "_mounts", _bind_mounts(base_path, declarations))
        object.__setattr__(self, "_approved", ())

    def __setattr__(self, name: str, value: object) -> None:
        # 与 frozen dataclass 对齐：构造完成后不接受任何状态写入。
        raise AttributeError("UserTrustMounts is immutable")

    def __repr__(self) -> str:
        return (
            f"UserTrustMounts(mounts={len(self._mounts)}, "
            f"approved={len(self._approved)})"
        )

    @property
    def base(self) -> Path:
        """绑定并解析后的 base；相对声明按它解析，工具 resolver 应与它同根。"""
        return self._base

    @property
    def mounts(self) -> tuple[MountGrant, ...]:
        """按 canonical 路径去重、确定性排序的挂载清单。"""
        return self._mounts

    @property
    def approved(self) -> tuple[MountExpansionRequest, ...]:
        """已批准的读取扩围，确定性排序。"""
        return tuple(item.request for item in self._approved)

    def authorize_read(
        self,
        path: str | os.PathLike[str],
        *,
        kind: ScopePathKind | str = ScopePathKind.FILE,
    ) -> ReadTarget:
        """校验实际路径落在挂载或已批准目标内，返回受限代读所需的 root/relative。"""
        display, parts = _caller_text(path, "invalid_user_trust_path")
        expected = _kind(kind, "invalid_user_trust_path")
        actual = _resolve_existing(self._candidate(display, parts))
        grant = self._mount_for(actual)
        root = grant.root if grant is not None else self._approved_read_root(actual)
        if root is None:
            raise UserTrustError("user_trust_path_outside_mount")
        actual_kind = _actual_kind(actual)
        if actual_kind is not expected:
            raise UserTrustError("user_trust_path_kind_mismatch")
        return ReadTarget(root, _relative(actual, root), display, actual_kind)

    def authorize_write(self, path: str | os.PathLike[str]) -> ReadTarget:
        """只认挂载：已批准的读取目标不产生写权限。"""
        display, parts = _caller_text(path, "invalid_user_trust_path")
        candidate, name = self._write_candidate(display, parts)
        try:
            actual = candidate.resolve(strict=True)
        except FileNotFoundError:
            if os.path.lexists(candidate):
                # 悬空链接等：位置已被占用但不能按“新文件”放行。
                raise UserTrustError("user_trust_path_not_found") from None
            return self._authorize_new_file(candidate.parent, name, display)
        except PermissionError:
            raise UserTrustError("user_trust_path_access_denied") from None
        except ValueError:
            raise UserTrustError("invalid_user_trust_path") from None
        except (OSError, RuntimeError):
            raise UserTrustError("user_trust_path_io_error") from None
        grant = self._mount_for(actual)
        if grant is None:
            raise UserTrustError("user_trust_path_outside_mount")
        if _actual_kind(actual) is not ScopePathKind.FILE:
            raise UserTrustError("user_trust_path_kind_mismatch")
        return ReadTarget(
            grant.root, _relative(actual, grant.root), display,
            ScopePathKind.FILE, exists=True,
        )

    def _candidate(self, display: str, parts: tuple[str, ...] | None) -> Path:
        return Path(display) if parts is None else self._base.joinpath(*parts)

    def _mount_for(self, actual: Path) -> MountGrant | None:
        best: MountGrant | None = None
        for grant in self._mounts:
            if is_within(os.fspath(actual), os.fspath(grant.root)) and (
                best is None or len(grant.root.parts) > len(best.root.parts)
            ):
                best = grant
        return best

    def _approved_read_root(self, actual: Path) -> Path | None:
        for target in self._approved:
            if target.kind is ScopePathKind.FILE and actual == target.path:
                return target.path.parent
        best: _ApprovedTarget | None = None
        for target in self._approved:
            if target.kind is ScopePathKind.DIRECTORY and is_within(
                os.fspath(actual), os.fspath(target.path)
            ) and (best is None or len(target.path.parts) > len(best.path.parts)):
                best = target
        return best.path if best is not None else None

    def _covered(self, actual: Path, kind: ScopePathKind) -> bool:
        if self._mount_for(actual) is not None:
            return True
        for target in self._approved:
            if target.kind is ScopePathKind.DIRECTORY and is_within(
                os.fspath(actual), os.fspath(target.path)
            ):
                return True
            if (
                kind is ScopePathKind.FILE
                and target.kind is ScopePathKind.FILE
                and actual == target.path
            ):
                return True
        return False

    def _write_candidate(
        self, display: str, parts: tuple[str, ...] | None
    ) -> tuple[Path, str]:
        if parts is None:
            name = Path(display).name
            if not name:
                raise UserTrustError("invalid_user_trust_path")
            try:
                validate_component(name)
            except InvalidRelativePath:
                raise UserTrustError("invalid_user_trust_path") from None
            return Path(display), name
        if not parts:
            raise UserTrustError("invalid_user_trust_path")
        return self._base.joinpath(*parts), parts[-1]

    def _authorize_new_file(
        self, parent: Path, name: str, display: str
    ) -> ReadTarget:
        resolved_parent = _resolve_existing(parent)
        grant = self._mount_for(resolved_parent)
        if grant is None:
            raise UserTrustError("user_trust_path_outside_mount")
        if _actual_kind(resolved_parent) is not ScopePathKind.DIRECTORY:
            raise UserTrustError("user_trust_path_kind_mismatch")
        target = resolved_parent / name
        return ReadTarget(
            grant.root, _relative(target, grant.root), display,
            ScopePathKind.FILE, exists=False,
        )

    def _derive(self, approved: tuple[_ApprovedTarget, ...]) -> UserTrustMounts:
        clone = object.__new__(type(self))
        object.__setattr__(clone, "_base", self._base)
        object.__setattr__(clone, "_mounts", self._mounts)
        object.__setattr__(clone, "_approved", approved)
        return clone


__all__ = [
    "MountExpansionRequest",
    "MountGrant",
    "ReadTarget",
    "UserTrustError",
    "UserTrustMounts",
]
