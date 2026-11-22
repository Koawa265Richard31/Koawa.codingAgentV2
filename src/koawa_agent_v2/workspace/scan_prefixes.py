"""Bounded repository-scan prefix filtering.

把 ``capture_repository`` 的可选路径前缀规范化并用于目录剪枝；放在独立模块
里，内容扫描器本身保持单一职责。错误以稳定 ``AgentError`` 码上抛。
"""

from __future__ import annotations

import os
from collections.abc import Iterable

from ..errors import AgentError

__all__ = ["join_relative", "normalize_prefixes", "prefix_allows"]


def normalize_prefixes(
    value: Iterable[str | bytes] | None,
) -> tuple[bytes, ...] | None:
    """Normalize the optional scan prefixes; ``None`` or ``.`` means whole repo."""

    if value is None:
        return None
    if isinstance(value, (str, bytes)):
        raise AgentError("workspace_prefix_invalid")
    try:
        items = list(value)
    except TypeError:
        raise AgentError("workspace_prefix_invalid") from None
    normalized: set[bytes] = set()
    for item in items:
        if isinstance(item, str):
            try:
                raw = os.fsencode(item)
            except (UnicodeError, ValueError):
                raise AgentError("workspace_prefix_invalid") from None
        elif isinstance(item, bytes):
            raw = item
        else:
            raise AgentError("workspace_prefix_invalid")
        raw = raw.replace(b"\\", b"/").strip(b"/")
        if raw in (b"", b"."):
            return None
        normalized.add(raw)
    return tuple(sorted(normalized))


def join_relative(directory: bytes, name: str) -> bytes:
    try:
        encoded = os.fsencode(name)
    except (UnicodeError, ValueError):
        raise AgentError("workspace_path_unrepresentable") from None
    return encoded if not directory else directory + b"/" + encoded


def prefix_allows(
    relative: bytes,
    prefixes: tuple[bytes, ...] | None,
    *,
    directory: bool,
) -> bool:
    """Whether a scanned path can contribute to the requested prefixes.

    A directory is kept when it is an ancestor of a prefix or lies inside one;
    a file is kept only when it equals a prefix or lies inside one.  The whole
    repository is scanned when ``prefixes`` is ``None``.
    """

    if prefixes is None:
        return True
    for prefix in prefixes:
        if directory:
            if (
                prefix == relative
                or prefix.startswith(relative + b"/")
                or relative.startswith(prefix + b"/")
            ):
                return True
        elif prefix == relative or relative.startswith(prefix + b"/"):
            return True
    return False
