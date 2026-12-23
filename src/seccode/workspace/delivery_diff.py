"""交付门 diff 文本校验：只放行相对路径的差异头。

本模块只做文本检查，不解析补丁语义、不读文件、不触宿主。规则与写回侧一致：
拒绝绝对路径、Windows 盘符、含 ``..`` 的组件、NUL 字节与超限文本，避免审批
视图里夹带可以指向宿主任意位置的头。

边界：只依赖标准库与 ``delivery_models`` 的稳定错误码/限额。
"""

from __future__ import annotations

import re
import shlex
from pathlib import PureWindowsPath

from .delivery_models import WorkspaceDeliveryError, _MAX_DIFF_BYTES


def _validated_diff(diff_text: str | None) -> str:
    if diff_text is None:
        return ""
    if not isinstance(diff_text, str):
        raise WorkspaceDeliveryError("workspace_delivery_diff_invalid")
    try:
        encoded = diff_text.encode("utf-8", "strict")
    except UnicodeEncodeError:
        raise WorkspaceDeliveryError("workspace_delivery_diff_invalid") from None
    if b"\x00" in encoded:
        raise WorkspaceDeliveryError("workspace_delivery_diff_invalid")
    if len(encoded) > _MAX_DIFF_BYTES:
        raise WorkspaceDeliveryError("workspace_delivery_too_large")
    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            for token in _diff_arguments(line[len("diff --git "):]):
                _check_diff_path(token)
        elif line.startswith("--- ") or line.startswith("+++ "):
            _check_diff_path(line[4:].split("\t", 1)[0].strip())
        elif line.startswith(("rename from ", "rename to ", "copy from ", "copy to ")):
            _check_diff_path(line.split(" ", 2)[2].strip())
        elif line.startswith("Binary files "):
            body = line[len("Binary files "):]
            for piece in body.split(" and "):
                token = piece[:-len(" differ")] if piece.endswith(" differ") else piece
                _check_diff_path(token.strip())
    return diff_text


def _diff_arguments(value: str) -> list[str]:
    try:
        return shlex.split(value, posix=True)
    except ValueError:
        return value.split()


def _check_diff_path(token: str) -> None:
    if not token:
        raise WorkspaceDeliveryError("workspace_delivery_diff_invalid")
    if token in {"/dev/null", "dev/null"}:
        return
    if token.startswith('"') and token.endswith('"') and len(token) >= 2:
        token = token[1:-1]
    for prefix in ("a/", "b/"):
        if token.startswith(prefix):
            token = token[2:]
            break
    if not token:
        raise WorkspaceDeliveryError("workspace_delivery_diff_invalid")
    if token.startswith(("/", "\\")) or PureWindowsPath(token).drive:
        raise WorkspaceDeliveryError("workspace_delivery_diff_invalid")
    if any(part == ".." for part in re.split(r"[\\/]+", token)):
        raise WorkspaceDeliveryError("workspace_delivery_diff_invalid")
