"""工作区相对路径的词法规则：stdlib-only 的单点实现。

``tools.workspace`` 与 ``workspace.scope`` / ``workspace.entry`` 共用本模块，
避免各自维护一份长度、控制字符、UTF-8、盘符/UNC/根、``..``、组件规则与 DOS
保留名检查。:func:`is_within` / :func:`overlaps` 为宿主绝对路径的包含/重叠
判定提供同一口径；:func:`relative_is_within` 为工作区相对 POSIX 路径提供
同一口径，取代交付、候选、范围模型与模式层各自的私有副本。

这里只做纯词法判定，不访问文件系统、不携带宿主路径、不依赖运行时子系统；
调用方负责把 :class:`InvalidRelativePath` 翻译成各自层公开的稳定错误码。
"""

from __future__ import annotations

import os
import re
import stat
from pathlib import PurePosixPath, PureWindowsPath
from typing import Final

MAX_PATH_CHARS: Final[int] = 4096
MAX_PATH_COMPONENTS: Final[int] = 256
MAX_COMPONENT_CHARS: Final[int] = 255
DOS_RESERVED_NAMES: Final[frozenset[str]] = frozenset(
    {
        "CON", "PRN", "AUX", "NUL", "CLOCK$", "CONIN$", "CONOUT$",
        *(f"COM{index}" for index in range(1, 10)),
        *(f"LPT{index}" for index in range(1, 10)),
        *(f"COM{index}" for index in ("¹", "²", "³")),
        *(f"LPT{index}" for index in ("¹", "²", "³")),
    }
)


class InvalidRelativePath(ValueError):
    """路径违反共享词法规则；调用方翻译为各自层的稳定错误码。"""


def relative_parts(value: object) -> tuple[str, ...]:
    """校验并拆分 ``/`` 或 ``\\`` 分隔的相对路径；root 自身返回空元组。"""
    if not isinstance(value, str) or not value or len(value) > MAX_PATH_CHARS:
        raise InvalidRelativePath
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise InvalidRelativePath
    try:
        value.encode("utf-8", "strict")
    except UnicodeError:
        raise InvalidRelativePath from None
    windows = PureWindowsPath(value)
    posix = PurePosixPath(value)
    if windows.drive or windows.root or posix.root or value.startswith(("/", "\\")):
        raise InvalidRelativePath
    parts: list[str] = []
    for component in re.split(r"[\\/]+", value):
        if component in ("", "."):
            continue
        if component == "..":
            raise InvalidRelativePath
        validate_component(component)
        parts.append(component)
    if len(parts) > MAX_PATH_COMPONENTS:
        raise InvalidRelativePath
    return tuple(parts)


def validate_component(component: object) -> None:
    """校验单个路径组件，包含 Windows DOS 设备名保留检查。"""
    if (
        not isinstance(component, str)
        or not component
        or len(component) > MAX_COMPONENT_CHARS
        or component in (".", "..")
        or "/" in component
        or "\\" in component
        or ":" in component
        or component.endswith((".", " "))
        or any(ord(char) < 32 or ord(char) == 127 for char in component)
    ):
        raise InvalidRelativePath
    try:
        component.encode("utf-8", "strict")
    except UnicodeError:
        # POSIX scandir 会用 surrogateescape 表示非法字节文件名；它不能进入
        # JSON 结果，也不能等到下一轮 Provider UTF-8 序列化时才失败。
        raise InvalidRelativePath from None
    stem = component.split(".", 1)[0].upper()
    if stem in DOS_RESERVED_NAMES:
        raise InvalidRelativePath


def is_link_or_reparse(info: os.stat_result) -> bool:
    """符号链接或 reparse point（含 Windows junction）。"""
    if stat.S_ISLNK(info.st_mode):
        return True
    if getattr(info, "st_reparse_tag", 0):
        return True
    marker = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return bool(getattr(info, "st_file_attributes", 0) & marker)


def is_within(value: object, root: object) -> bool:
    """判断 ``value`` 是否等于或位于 ``root`` 之下（纯词法，不访问文件系统）。

    两侧先 ``os.path.normpath`` 去掉尾部分隔符、再 ``os.path.normcase`` 统一
    大小写与分隔符，最后用 ``os.path.commonpath`` 比较。Windows 上大小写不敏感
    （``SRC`` 与 ``src`` 视为同一路径），POSIX 上大小写敏感。等值算包含；同一
    UNC 共享根下的子路径也算包含（``ntpath.commonpath`` 对共享根会误抛，已
    单独兜底）。不同盘符、跨 UNC 共享、UNC 与本地路径混合、绝对/相对混合、
    空值或非字符串输入一律返回 ``False``，不抛异常。
    """
    if not isinstance(value, str) or not isinstance(root, str):
        return False
    if not value or not root:
        return False
    candidate = os.path.normcase(os.path.normpath(value))
    base = os.path.normcase(os.path.normpath(root))
    if candidate == base:
        return True
    try:
        common = os.path.commonpath([candidate, base])
    except (TypeError, ValueError):
        return _unc_share_root_within(candidate, base)
    return common == base


def _unc_share_root_within(candidate: str, base: str) -> bool:
    """UNC 共享根（``\\\\server\\share``）的包含兜底。

    ``ntpath.commonpath`` 对“UNC 共享根 + 其子路径”会抛 ``ValueError``，
    但子路径逻辑上仍在共享根内。这里只处理共享根这一种情形；不同共享、
    绝对/相对混合与其它异常仍返回 ``False``。
    """
    if os.name != "nt":
        return False
    try:
        value_drive, _ = os.path.splitdrive(candidate)
        base_drive, base_tail = os.path.splitdrive(base)
    except (TypeError, ValueError):
        return False
    return (
        bool(value_drive)
        and value_drive.lower() == base_drive.lower()
        and base_drive.startswith("\\\\")
        and base_tail in ("", "\\")
    )


def overlaps(first: object, second: object) -> bool:
    """两者相等或任一方包含另一方；任一侧非法输入时为 ``False``。"""
    return is_within(first, second) or is_within(second, first)


def relative_is_within(value: object, base: object) -> bool:
    """判断规范相对 POSIX 路径是否等于 ``base`` 或位于其下。

    ``base`` 为 ``"."`` 时匹配全部相对路径（root 自身语义）；两侧都必须是
    非空 POSIX 相对路径，绝对路径或含反斜杠的输入一律 ``False``。
    这里只做字符串前缀比较，不访问文件系统；调用方仍负责 ``kind``
    （文件/目录）语义。
    """
    if not isinstance(value, str) or not isinstance(base, str):
        return False
    if not value or not base:
        return False
    if "\\" in value or "\\" in base or value.startswith("/") or base.startswith("/"):
        return False
    if base == ".":
        return True
    return value == base or value.startswith(base + "/")
