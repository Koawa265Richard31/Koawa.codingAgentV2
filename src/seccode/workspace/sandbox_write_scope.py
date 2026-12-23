"""`sandbox_write` 可读范围枚举与有界源字节读取。

把 ``ReadScope`` 的可读文件摊平成相对组件列表，并在读取源文件时同时拒绝
链接/reparse point、限制单文件大小、检测读取期间的身份变化。宿主目录只读。

边界：只依赖标准库、``..path_rules`` 的路径词法与链接判定、同级 ``scope``
的 ``ReadScope`` 与 ``sandbox_write_models`` 的稳定错误码。
"""

from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import Sequence

from ..path_rules import (
    InvalidRelativePath,
    is_link_or_reparse,
    is_within,
    relative_parts,
)
from .sandbox_write_models import SandboxWriteError, _GIT_DIRECTORY
from .scope import ReadScope


def _enumerate_scope(scope: ReadScope) -> list[tuple[tuple[str, ...], str]]:
    try:
        readable = scope.readable_files()
    except Exception as error:  # ScopeError is translated without importing it.
        code = getattr(error, "code", None)
        if code == "scope_file_limit_exceeded":
            raise SandboxWriteError(
                "sandbox_scope_file_count_exceeded"
            ) from None
        if isinstance(code, str) and code.startswith("scope_"):
            raise SandboxWriteError("sandbox_scope_unreadable") from None
        raise
    entries: dict[str, tuple[tuple[str, ...], str]] = {}
    for item in readable:
        value = getattr(item, "value", None)
        if not isinstance(value, str) or not value:
            raise SandboxWriteError("sandbox_workspace_corrupt")
        try:
            parts = relative_parts(value)
        except InvalidRelativePath:
            raise SandboxWriteError("sandbox_scope_path_forbidden") from None
        if not parts:
            continue
        relative = "/".join(parts)
        if any(part.casefold() == _GIT_DIRECTORY for part in parts):
            raise SandboxWriteError("sandbox_scope_path_forbidden")
        entries[relative] = (parts, relative)
    return [entries[key] for key in sorted(entries)]


def _source_size(
    host: Path, parts: Sequence[str], file_limit: int
) -> int:
    current = host
    for index, part in enumerate(parts):
        current = current / part
        try:
            info = current.lstat()
        except OSError:
            raise SandboxWriteError("sandbox_input_unreadable") from None
        if is_link_or_reparse(info):
            raise SandboxWriteError("sandbox_input_link_forbidden") from None
        if index < len(parts) - 1:
            if not stat.S_ISDIR(info.st_mode):
                raise SandboxWriteError("sandbox_input_unreadable") from None
        elif not stat.S_ISREG(info.st_mode):
            raise SandboxWriteError("sandbox_input_link_forbidden") from None
    try:
        resolved = current.resolve(strict=True)
    except OSError:
        raise SandboxWriteError("sandbox_scope_path_forbidden") from None
    if not is_within(os.fspath(resolved), os.fspath(host)):
        raise SandboxWriteError("sandbox_scope_path_forbidden")
    if info.st_size > file_limit:
        raise SandboxWriteError("sandbox_input_too_large")
    return int(info.st_size)


def _read_regular_file(
    path: Path,
    *,
    link_code: str,
    io_code: str,
    changed_code: str,
) -> tuple[bytes, os.stat_result]:
    """读取普通文件，拒绝链接/重解析点，并检测读取期间的身份变化。"""

    try:
        before = path.lstat()
    except OSError:
        raise SandboxWriteError(io_code) from None
    if is_link_or_reparse(before) or not stat.S_ISREG(before.st_mode):
        raise SandboxWriteError(link_code) from None
    flags = (
        os.O_RDONLY
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )
    try:
        descriptor = os.open(path, flags)
    except OSError:
        raise SandboxWriteError(io_code) from None
    try:
        opened = os.fstat(descriptor)
        if not stat.S_ISREG(opened.st_mode):
            raise SandboxWriteError(link_code)
        if (before.st_dev, before.st_ino) != (opened.st_dev, opened.st_ino):
            raise SandboxWriteError(changed_code)
        chunks: list[bytes] = []
        while True:
            chunk = os.read(descriptor, 1 << 20)
            if not chunk:
                break
            chunks.append(chunk)
        final = os.fstat(descriptor)
    except SandboxWriteError:
        raise
    except OSError:
        raise SandboxWriteError(io_code) from None
    finally:
        os.close(descriptor)
    try:
        after = path.lstat()
    except OSError:
        raise SandboxWriteError(changed_code) from None
    if is_link_or_reparse(after) or not stat.S_ISREG(after.st_mode):
        raise SandboxWriteError(changed_code) from None
    identity = lambda info: (  # noqa: E731 - local one-liner
        info.st_dev,
        info.st_ino,
        info.st_size,
        info.st_mtime_ns,
    )
    if identity(opened) != identity(final) or identity(final) != identity(after):
        raise SandboxWriteError(changed_code)
    data = b"".join(chunks)
    if len(data) != final.st_size:
        raise SandboxWriteError(changed_code)
    return data, final
