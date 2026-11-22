"""跨包共享的授权标识符正则：stdlib-only 的单点实现。

任务级授权（``workspace.task_grant_rules``）、策略引擎
（``authorization.policy``）与工作区效果账本（``workspace.effects`` /
``workspace.write_back_models``）此前各自复制同一批正则字面量。本模块提供
唯一来源，调用方只 import，不允许再出现第二份字面量。

只依赖标准库；不校验内容、不访问文件系统，只描述词法边界。
"""

from __future__ import annotations

import re
from typing import Final

#: 任务标识：字母或数字开头，允许 ``_.:@+-``，最长 128。
TASK_ID_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"[A-Za-z0-9][A-Za-z0-9_.:@+-]{0,127}"
)
#: 工具名：字母或数字开头，允许 ``_.:/-``，最长 256。
TOOL_NAME_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,255}"
)
#: 远端资源/动作：字母或数字开头，允许 ``_.:/@+-``，最长 256。
REMOTE_PART_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"[A-Za-z0-9][A-Za-z0-9_.:/@+-]{0,255}"
)
#: 出站数据类别：字母或数字开头，允许 ``_.:@+-``，最长 128。
DATA_CATEGORY_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"[A-Za-z0-9][A-Za-z0-9_.:@+-]{0,127}"
)
#: 主体/所有者标识：字母或数字开头，允许 ``_.:@/-``，最长 256。
PRINCIPAL_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"[A-Za-z0-9][A-Za-z0-9_.:@/-]{0,255}"
)

__all__ = [
    "DATA_CATEGORY_PATTERN",
    "PRINCIPAL_PATTERN",
    "REMOTE_PART_PATTERN",
    "TASK_ID_PATTERN",
    "TOOL_NAME_PATTERN",
]
