"""模式装配的结构化事实源：每个档位声明自己的生产调用点。

``WIRING_REQUIREMENTS`` 是给人读的装配说明；本模块提供机器可校验的同一事实：
每个档位用 :class:`ModeWiring` 列出「源符号 → 生产调用方」的对应关系，
守卫测试据此解析生产源码的 AST，确保声明过的符号确实被生产代码引用，
避免再次出现「测试里有、生产里没有」的接线缺口。

本模块只依赖标准库，不 import 任何档位、装配或应用层模块；解析符号时才按需
``importlib.import_module``，因此可以被任一模式模块安全导入而不产生循环。
所有错误码稳定、内容无关，异常正文只含错误码。
"""

from __future__ import annotations

import importlib
import re
from dataclasses import dataclass
from typing import Final

_MODULE_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)+$"
)
_SYMBOL_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*$"
)
_MODE_PATTERN: Final[re.Pattern[str]] = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


class WiringError(ValueError):
    """稳定、内容无关的 wiring 校验错误；正文只含错误码。"""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


@dataclass(frozen=True, slots=True)
class WiringCall:
    """一条「源符号 ← 生产调用方」声明。

    ``source_module`` 是符号真实所在的模块（可以是定义类的方法的模块），
    ``symbol`` 支持 ``Class.method`` 形式的点路径；``caller_module`` 是生产
    代码中应出现该符号引用的模块，只按源码解析，不要求 import。
    """

    source_module: str
    symbol: str
    caller_module: str

    def __post_init__(self) -> None:
        """构造即校验模块路径、符号路径与自证引用。"""
        _require_module(self.source_module, "invalid_wiring_source_module")
        _require_module(self.caller_module, "invalid_wiring_caller_module")
        _require_symbol(self.symbol)
        if self.source_module == self.caller_module:
            raise WiringError("wiring_self_reference")

    @property
    def leaf_symbol(self) -> str:
        """符号路径的最后一段；AST 的 ``Name``/``Attribute`` 按它匹配。"""
        return self.symbol.rsplit(".", 1)[-1]


@dataclass(frozen=True, slots=True)
class ModeWiring:
    """一个档位的完整装配声明；``production_calls`` 不得为空。"""

    mode: str
    production_calls: tuple[WiringCall, ...]

    def __post_init__(self) -> None:
        """构造即校验；单点规则由 :func:`validate_wiring` 提供。"""
        validate_wiring(self)


def validate_wiring(wiring: object) -> ModeWiring:
    """校验声明形状、唯一性与自证约束；返回原对象，失败抛稳定错误码。"""

    if not isinstance(wiring, ModeWiring):
        raise WiringError("invalid_mode_wiring")
    if not isinstance(wiring.mode, str) or not _MODE_PATTERN.fullmatch(wiring.mode):
        raise WiringError("invalid_wiring_mode")
    if not isinstance(wiring.production_calls, tuple):
        raise WiringError("invalid_wiring_calls")
    if not wiring.production_calls:
        raise WiringError("mode_wiring_empty")

    seen: set[tuple[str, str]] = set()
    for call in wiring.production_calls:
        if not isinstance(call, WiringCall):
            raise WiringError("invalid_wiring_call")
        if call.source_module == call.caller_module:
            raise WiringError("wiring_self_reference")
        key = (call.source_module, call.symbol)
        if key in seen:
            raise WiringError("duplicate_wiring_symbol")
        seen.add(key)
    return wiring


def render_wiring(wiring: ModeWiring) -> str:
    """把声明渲染成确定性的文本清单；顺序与声明顺序一致。"""

    validate_wiring(wiring)
    lines = [f"mode: {wiring.mode}", "production_calls:"]
    for call in wiring.production_calls:
        lines.append(
            f"- {call.source_module}.{call.symbol} <- {call.caller_module}"
        )
    return "\n".join(lines) + "\n"


def resolve_symbol(module_name: str, symbol: str) -> object:
    """按声明解析真实符号；仅标准库 importlib，失败抛稳定错误码。

    调用方（守卫测试）负责把 :class:`WiringError` 映射回具体的声明条目，
    因此这里不回显模块名或符号名。
    """

    _require_module(module_name, "invalid_wiring_source_module")
    _require_symbol(symbol)
    try:
        target: object = importlib.import_module(module_name)
    except Exception:  # pragma: no cover - 仅防御异常类型，不吞语义
        raise WiringError("wiring_source_import_failed") from None
    for part in symbol.split("."):
        try:
            target = getattr(target, part)
        except AttributeError:
            raise WiringError("wiring_symbol_missing") from None
    return target


def _require_module(value: object, code: str) -> None:
    if not isinstance(value, str) or not _MODULE_PATTERN.fullmatch(value):
        raise WiringError(code)


def _require_symbol(value: object) -> None:
    if not isinstance(value, str) or not _SYMBOL_PATTERN.fullmatch(value):
        raise WiringError("invalid_wiring_symbol")


__all__ = [
    "ModeWiring",
    "WiringCall",
    "WiringError",
    "render_wiring",
    "resolve_symbol",
    "validate_wiring",
]
