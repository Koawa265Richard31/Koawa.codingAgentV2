"""user_trust 的挂载解析与路径文本校验辅助。

全部路径包含/重叠判定复用 :mod:`koawa_agent_v2.path_rules`，本模块只做
调用方文本规范化、实际路径解析与稳定错误码映射；不读文件正文、不持久化、
不感知运行时档位。
"""

from __future__ import annotations

import os
import stat
from collections.abc import Iterable
from pathlib import Path

from ..path_rules import (
    MAX_PATH_CHARS,
    InvalidRelativePath,
    relative_parts,
    validate_component,
)
from .scope import ScopePathKind
from .user_trust_models import (
    MountGrant,
    UserTrustError,
    _ApprovedTarget,
)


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
