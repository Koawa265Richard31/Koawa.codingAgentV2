"""user_trust 挂载授权模型：显式挂载树内读写，范围外读取先审批。

纯模型层，只依赖标准库、共享词法规则与 ``..approval_decision``（纯值对象）；
不读文件正文、不持久化、不实现审批引擎、不调用入口识别，也不套用低权限模式
的排除清单。挂载动作授予该目录树内
实际路径的读写授权，仍受宿主操作系统权限限制；边界一律按 ``Path.resolve``
得到的实际位置核对，链接与 junction 因此按目标落点判定。错误只含稳定错误码，
异常正文不回显宿主绝对路径。
"""

from __future__ import annotations

import os
import stat
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

from ..approval_decision import ApprovalDecision, ApprovalSubjectKind
from ..path_rules import (
    MAX_PATH_CHARS,
    InvalidRelativePath,
    is_within,
    relative_parts,
    validate_component,
)
from .scope import ScopeError, ScopePathKind


_MAX_PURPOSE_CHARS: Final[int] = 500


class UserTrustError(ScopeError):
    """稳定、内容无关的 user_trust 错误；``str(error)`` 与 ``code`` 相同。"""


@dataclass(frozen=True, slots=True, repr=False)
class MountGrant:
    """一个用户显式声明的挂载；``declared`` 是声明原文，``root`` 是实际目录。"""

    declared: str
    root: Path = field(repr=False)

    def __repr__(self) -> str:
        # 不显示解析后的宿主绝对路径。
        return f"MountGrant(declared={self.declared!r})"


@dataclass(frozen=True, slots=True)
class MountExpansionRequest:
    """一次挂载范围外的读取扩围申请；字段均可直接 JSON 序列化。"""

    path: str
    kind: ScopePathKind
    purpose: str

    def __post_init__(self) -> None:
        display, _ = _caller_text(self.path, "invalid_user_trust_expansion")
        object.__setattr__(self, "path", display)
        if not isinstance(self.kind, ScopePathKind):
            try:
                object.__setattr__(self, "kind", ScopePathKind(self.kind))
            except (TypeError, ValueError):
                raise UserTrustError("invalid_user_trust_expansion") from None
        purpose = self.purpose.strip() if isinstance(self.purpose, str) else ""
        if (
            not purpose
            or len(purpose) > _MAX_PURPOSE_CHARS
            or any(ord(char) < 32 or ord(char) == 127 for char in purpose)
        ):
            raise UserTrustError("invalid_user_trust_purpose")
        object.__setattr__(self, "purpose", purpose)

    def as_dict(self) -> dict[str, str]:
        """返回可直接 JSON 序列化的字段视图。"""
        return {"path": self.path, "kind": self.kind.value, "purpose": self.purpose}


@dataclass(frozen=True, slots=True, repr=False)
class ReadTarget:
    """一次已授权读/写的目标；``root`` 可交给 ``WorkspacePathResolver`` 代读。"""

    root: Path = field(repr=False)
    relative: str
    display: str
    kind: ScopePathKind
    exists: bool = True

    def __repr__(self) -> str:
        # 不显示 root，避免宿主绝对路径进入日志。
        return (
            f"ReadTarget(relative={self.relative!r}, display={self.display!r}, "
            f"kind={self.kind.value!r}, exists={self.exists!r})"
        )


@dataclass(frozen=True, slots=True, repr=False)
class _ApprovedTarget:
    """已批准的读取目标（内部记录），绑定重新解析后的实际路径。"""

    path: Path
    kind: ScopePathKind
    request: MountExpansionRequest


class UserTrustMounts:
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

    def request_expansion(
        self,
        path: str | os.PathLike[str],
        kind: ScopePathKind | str,
        purpose: str,
    ) -> MountExpansionRequest | None:
        """申请读取扩围；已覆盖返回 None。只记录目标，不写审批记录。"""
        display, parts = _caller_text(path, "invalid_user_trust_path")
        request = MountExpansionRequest(display, kind, purpose)
        actual = _resolve_existing(self._candidate(display, parts))
        actual_kind = _actual_kind(actual)
        if actual_kind is not request.kind:
            raise UserTrustError("user_trust_path_kind_mismatch")
        return None if self._covered(actual, request.kind) else request

    def apply_expansion(
        self,
        request: MountExpansionRequest,
        decision: ApprovalDecision,
    ) -> UserTrustMounts:
        """拒绝时原样返回；批准时重新解析并只追加该目标，确定性去重。

        决定必须来自持久审批记录，且绑定到同一份扩围请求；裸布尔值或别的
        请求的决定一律拒绝。
        """
        if not isinstance(request, MountExpansionRequest):
            raise UserTrustError("invalid_user_trust_expansion")
        if (
            not isinstance(decision, ApprovalDecision)
            or decision.kind is not ApprovalSubjectKind.READ_EXPANSION
            or dict(decision.request) != request.as_dict()
        ):
            raise UserTrustError("invalid_user_trust_approval")
        if not decision.granted:
            return self
        display, parts = _caller_text(request.path, "invalid_user_trust_path")
        actual = _resolve_existing(self._candidate(display, parts))
        actual_kind = _actual_kind(actual)
        if actual_kind is not request.kind:
            raise UserTrustError("user_trust_path_kind_mismatch")
        if self._covered(actual, request.kind):
            return self
        target = _ApprovedTarget(actual, request.kind, request)
        items = {_target_key(item): item for item in self._approved}
        items.setdefault(_target_key(target), target)
        return self._derive(tuple(items[key] for key in sorted(items)))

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


def _resolve_base(base: object) -> Path:
    if isinstance(base, bytes):
        raise UserTrustError("invalid_user_trust_base")
    try:
        raw = base if isinstance(base, str) else os.fspath(base)  # type: ignore[arg-type]
    except TypeError:
        raise UserTrustError("invalid_user_trust_base") from None
    text = _checked_text(raw, "invalid_user_trust_base")
    try:
        resolved = Path(text).resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        raise UserTrustError("invalid_user_trust_base") from None
    if not resolved.is_dir():
        raise UserTrustError("invalid_user_trust_base")
    return resolved


def _bind_mounts(
    base: Path, declarations: Iterable[str]
) -> tuple[MountGrant, ...]:
    if declarations is None or isinstance(declarations, (str, bytes, bytearray)):
        raise UserTrustError("invalid_user_trust_mounts")
    try:
        items = tuple(declarations)
    except TypeError:
        raise UserTrustError("invalid_user_trust_mounts") from None
    grants: dict[str, MountGrant] = {}
    for item in items:
        grant = _bind_mount(base, item)
        grants.setdefault(_canonical_key(grant.root), grant)
    return tuple(grants[key] for key in sorted(grants))


def _bind_mount(base: Path, declared: object) -> MountGrant:
    text = _checked_text(declared, "invalid_user_trust_mounts")
    if not text.strip():
        raise UserTrustError("invalid_user_trust_mounts")
    # 相对项按 base 解析；绝对项原样（显式挂载可指向 base 外）。盘符相对形式
    # （如 Windows 的 ``C:foo``）既不是绝对路径也不按 base 解析，直接拒绝。
    if (
        os.name == "nt"
        and os.path.splitdrive(text)[0]
        and not os.path.isabs(text)
    ):
        raise UserTrustError("invalid_user_trust_mounts")
    candidate = Path(text) if os.path.isabs(text) else base / text
    root = _resolve_existing(
        candidate,
        not_found="user_trust_mount_not_found",
        denied="user_trust_mount_io_error",
        io_error="user_trust_mount_io_error",
        invalid="invalid_user_trust_mounts",
    )
    if not root.is_dir():
        raise UserTrustError("user_trust_mount_not_directory")
    return MountGrant(declared=text, root=root)


def _resolve_existing(
    candidate: Path,
    *,
    not_found: str = "user_trust_path_not_found",
    denied: str = "user_trust_path_access_denied",
    io_error: str = "user_trust_path_io_error",
    invalid: str = "invalid_user_trust_path",
) -> Path:
    try:
        return candidate.resolve(strict=True)
    except FileNotFoundError:
        raise UserTrustError(not_found) from None
    except PermissionError:
        raise UserTrustError(denied) from None
    except ValueError:
        raise UserTrustError(invalid) from None
    except (OSError, RuntimeError):
        raise UserTrustError(io_error) from None


def _actual_kind(path: Path) -> ScopePathKind | None:
    try:
        info = path.stat()
    except PermissionError:
        raise UserTrustError("user_trust_path_access_denied") from None
    except OSError:
        raise UserTrustError("user_trust_path_io_error") from None
    if stat.S_ISDIR(info.st_mode):
        return ScopePathKind.DIRECTORY
    if stat.S_ISREG(info.st_mode):
        return ScopePathKind.FILE
    return None


def _path_text(value: object, code: str) -> str:
    if isinstance(value, bytes):
        raise UserTrustError(code)
    try:
        raw = value if isinstance(value, str) else os.fspath(value)  # type: ignore[arg-type]
    except TypeError:
        raise UserTrustError(code) from None
    return _checked_text(raw, code)


def _checked_text(value: object, code: str) -> str:
    if not isinstance(value, str) or not value or len(value) > MAX_PATH_CHARS:
        raise UserTrustError(code)
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise UserTrustError(code)
    try:
        value.encode("utf-8", "strict")
    except UnicodeError:
        raise UserTrustError(code) from None
    return value


def _caller_text(
    value: object, code: str
) -> tuple[str, tuple[str, ...] | None]:
    """返回（规范化调用方路径，相对组件或 None 表示绝对路径）。"""
    raw = _path_text(value, code)
    if os.path.isabs(raw):
        return os.path.normpath(raw), None
    try:
        parts = relative_parts(raw)
    except InvalidRelativePath:
        raise UserTrustError(code) from None
    return ("/".join(parts) if parts else "."), parts


def _kind(value: object, code: str) -> ScopePathKind:
    if isinstance(value, ScopePathKind):
        return value
    try:
        return ScopePathKind(value)
    except (TypeError, ValueError):
        raise UserTrustError(code) from None


def _relative(path: Path, root: Path) -> str:
    try:
        relative = path.relative_to(root)
    except ValueError:
        raise UserTrustError("user_trust_path_outside_mount") from None
    text = relative.as_posix()
    return text or "."


def _canonical_key(path: Path) -> str:
    return os.path.normcase(os.fspath(path))


def _target_key(target: _ApprovedTarget) -> tuple[str, str]:
    return (_canonical_key(target.path), target.kind.value)


__all__ = [
    "MountExpansionRequest",
    "MountGrant",
    "ReadTarget",
    "UserTrustError",
    "UserTrustMounts",
]
