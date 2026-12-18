"""只读 Git 状态的解析与范围过滤：纯字节/字符串处理，不执行任何命令。

三件事，全部是纯函数：

- ``rev-parse --show-prefix`` 的仓库前缀解析；
- ``status --porcelain=v1 -z`` 的条目解析与词法规范化；
- 按 :class:`~koawa_agent_v2.workspace.scope.ReadScope` 过滤条目。

任何结构损坏都返回 ``None`` 或计数到 ``skipped``，由采集入口统一降级为
``unknown``；本模块不抛异常、不引入副作用。
"""

from __future__ import annotations

from collections.abc import Sequence

from ...path_rules import InvalidRelativePath, relative_is_within, relative_parts
from ...workspace.scope import ReadScope, ScopeError
from .git_status_model import GitStatusEntry, _STATUS_CHARS


def _parse_prefix(raw: bytes) -> str | None:
    """解析 ``rev-parse --show-prefix``；返回规范化的 ``pkg/sub/`` 形式。"""

    try:
        text = raw.decode("utf-8", "strict")
    except UnicodeDecodeError:
        return None
    text = text.rstrip("\r\n")
    if not text:
        return ""
    if not text.endswith("/"):
        return None
    try:
        parts = relative_parts(text[:-1])
    except InvalidRelativePath:
        return None
    if not parts:
        return None
    return "/".join(parts) + "/"


def _parse_status(
    raw: bytes,
    prefix: str,
) -> tuple[list[GitStatusEntry], int] | None:
    """解析 ``status --porcelain=v1 -z``；结构损坏返回 ``None``。"""

    if not isinstance(raw, bytes):
        return None
    fields = raw.split(b"\x00")
    if fields and fields[-1] == b"":
        fields.pop()

    entries: list[GitStatusEntry] = []
    skipped = 0
    index = 0
    while index < len(fields):
        field = fields[index]
        index += 1
        if len(field) < 4 or field[2:3] != b" ":
            return None
        try:
            status = field[:2].decode("ascii", "strict")
        except UnicodeDecodeError:
            return None
        if len(status) != 2 or any(char not in _STATUS_CHARS for char in status):
            return None

        old_raw: bytes | None = None
        if "R" in status or "C" in status:
            if index >= len(fields):
                return None
            old_raw = fields[index]
            index += 1

        try:
            raw_path = field[3:].decode("utf-8", "strict")
        except UnicodeDecodeError:
            skipped += 1
            continue
        path, invalid = _normalize_selected(raw_path, prefix)
        if invalid:
            skipped += 1
            continue
        if path is None:
            # 位于所选 root 之外；不生成摘要条目。
            continue

        old_path: str | None = None
        if old_raw is not None:
            try:
                old_text = old_raw.decode("utf-8", "strict")
            except UnicodeDecodeError:
                skipped += 1
            else:
                old_path, old_invalid = _normalize_selected(old_text, prefix)
                if old_invalid:
                    skipped += 1
                    old_path = None
        entries.append(GitStatusEntry(status=status, path=path, old_path=old_path))
    return entries, skipped


def _normalize_selected(
    raw_path: str,
    prefix: str,
) -> tuple[str | None, bool]:
    """剥掉仓库前缀并做共享词法校验；返回 ``(路径, 是否非法)``。"""

    if prefix:
        if not raw_path.startswith(prefix):
            return None, False
        raw_path = raw_path[len(prefix):]
    if not raw_path:
        return None, False
    try:
        parts = relative_parts(raw_path)
    except InvalidRelativePath:
        return None, True
    if not parts:
        return None, True
    return "/".join(parts), False


def _filter_entries(
    entries: Sequence[GitStatusEntry],
    scope: ReadScope,
) -> list[GitStatusEntry]:
    """按读取范围过滤；已删除但仍在范围内的路径按词法包含保留。"""

    kept: list[GitStatusEntry] = []
    for entry in entries:
        path_ok = _path_in_scope(entry.path, scope)
        if entry.old_path is None:
            if path_ok:
                kept.append(entry)
            continue
        old_ok = _path_in_scope(entry.old_path, scope)
        if path_ok:
            kept.append(
                GitStatusEntry(
                    entry.status,
                    entry.path,
                    entry.old_path if old_ok else None,
                )
            )
        elif old_ok:
            # 新路径在范围外、旧路径在范围内：对模型而言是范围内文件被删除。
            kept.append(GitStatusEntry("D ", entry.old_path, None))
    return kept


def _path_in_scope(path: str, scope: ReadScope) -> bool:
    try:
        scope.check(path)
    except ScopeError as error:
        if error.code != "scope_path_not_found":
            return False
        return _lexically_in_scope(path, scope)
    except Exception:
        return False
    return True


def _lexically_in_scope(path: str, scope: ReadScope) -> bool:
    """纯词法包含：等于入口或以「入口 + /」开头；``.`` 匹配全部。"""

    try:
        bases = [entry.value for entry in scope.entries]
        bases.extend(request.path.value for request in scope.approved)
    except Exception:
        return False
    return any(relative_is_within(path, base) for base in bases)
