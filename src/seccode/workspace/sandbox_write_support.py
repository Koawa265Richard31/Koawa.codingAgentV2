"""`sandbox_write` 的路径/目录/限额/哈希/JSON 小工具。

只做无副作用的词法与字节处理（``_parts`` / ``_sha256`` / ``_canonical_json`` /
限额校验）以及私有副本的目录权限调整；不解析业务状态、不读宿主内容、不做
链接判定。

边界：只依赖标准库与 ``sandbox_write_models`` 的稳定错误码/常量。
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

from .sandbox_write_models import SandboxWriteError, _GIT_DIRECTORY, _MARKER_NAME


def _parts(path: str) -> tuple[str, ...]:
    return tuple(path.split("/"))


def _ensure_directory(path: Path) -> None:
    try:
        path.mkdir(parents=True, exist_ok=True)
        os.chmod(path, 0o777)
    except OSError:
        raise SandboxWriteError("sandbox_write_failed") from None


def _chmod_directories(root: Path) -> None:
    """Make the private copy's directories writable by container user 65532."""

    try:
        os.chmod(root, 0o777)
        for directory, _names, _files in os.walk(root):
            if Path(directory).name == _GIT_DIRECTORY:
                continue
            os.chmod(directory, 0o777)
    except OSError:
        raise SandboxWriteError("sandbox_write_failed") from None


def _chmod_private_git(root: Path) -> None:
    """Private Git metadata is writable only inside the isolated copy."""

    dot_git = root / _GIT_DIRECTORY
    try:
        for directory, _names, files in os.walk(dot_git):
            os.chmod(directory, 0o777)
            for name in files:
                if Path(directory) == dot_git and name == _MARKER_NAME:
                    # The host owns the candidate's state marker and gives it
                    # its final permissions when publishing it.
                    continue
                os.chmod(Path(directory) / name, 0o666)
    except OSError:
        raise SandboxWriteError("sandbox_write_failed") from None


def _positive_limit(value: object, code: str) -> int:
    if (
        not isinstance(value, int)
        or isinstance(value, bool)
        or value <= 0
    ):
        raise SandboxWriteError(code)
    return value


def _sha256(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _canonical_json(value: object) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
