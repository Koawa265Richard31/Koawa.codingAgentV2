"""跨包共享的稳定错误类型：stdlib-only 的单点实现。

``agents.graph`` 原本定义 :class:`AgentError`，导致 ``workspace`` 等下层模块
反向 import ``agents``。本模块把错误类型下沉到与 ``path_rules`` 同级的纯层，
上层（``agents.graph``）改为从这里 import 并再导出，外部引用路径保持不变。

只依赖标准库；错误正文与 ``str(error)`` 都只含稳定错误码，不回显内容。
"""

from __future__ import annotations

import re

_STABLE_CODE = re.compile(r"[a-z][a-z0-9_.:-]{0,127}")


class AgentError(RuntimeError):
    """稳定、内容无关的控制面失败；``str(error)`` 恒等于错误码。"""

    def __init__(self, code: str) -> None:
        if not isinstance(code, str) or _STABLE_CODE.fullmatch(code) is None:
            raise ValueError("invalid agent error code")
        self.code = code
        super().__init__(code)


__all__ = ["AgentError"]
