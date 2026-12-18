"""模式结构化 wiring 的生产调用点守卫。

本测试只做字符串、AST 与 importlib 校验，不 import 装配层或应用层业务对象，
因此不会与运行时装配形成循环依赖。它钉死三件事：

1. 每个档位模块都声明了类型正确、非空、来源可解析的 :class:`ModeWiring`；
2. 每条声明里的 ``source_module.symbol`` 真实存在，且调用方不是符号自己的模块；
3. ``caller_module`` 的生产源码里确实出现该符号的 ``Name``/``Attribute`` 引用，
   或把符号名作为字符串实参传给可执行调用（本仓的 ``_require_callable(session,
   "write_back")`` / ``getattr(facade, "finalize_workspace_write")`` 动态分派
   写法）。后者仍要求出现在调用实参里，因此不会把 docstring/注释当成接线；
   只读 ``src/koawa_agent_v2``，排除 ``tests/``，防止「测试有、生产没有」。

``workspace_write`` 的交付三件套（``prepare_child`` / ``write_back`` /
``egress_policy``）另有单独断言；缺失时直接列出缺失符号，便于接线单定位。
"""

from __future__ import annotations

import ast
import importlib
import inspect
import unittest
from pathlib import Path

from koawa_agent_v2.runtime.modes import (
    read_only,
    sandbox_write,
    user_trust,
    workspace_write,
)
from koawa_agent_v2.runtime.modes.wiring import (
    ModeWiring,
    WiringCall,
    WiringError,
    render_wiring,
    resolve_symbol,
    validate_wiring,
)

SOURCE_ROOT = Path(__file__).resolve().parents[1] / "src"
PACKAGE_ROOT = SOURCE_ROOT / "koawa_agent_v2"

#: 档位模块与其唯一类：类上必须有只读 ``wiring`` property。
MODE_MODULES = (
    ("read_only", read_only, read_only.ReadOnlyMode),
    ("sandbox_write", sandbox_write, sandbox_write.SandboxWriteMode),
    ("workspace_write", workspace_write, workspace_write.WorkspaceWriteSession),
    ("user_trust", user_trust, user_trust.UserTrustMode),
)

#: workspace_write 交付链的三个方法必须已有生产调用点。
WORKSPACE_WRITE_DELIVERY_SYMBOLS = ("prepare_child", "write_back", "egress_policy")


def _module_source_path(module_name: str) -> Path | None:
    """把点分模块名映射到 ``src/`` 下的生产源文件；不存在返回 ``None``。"""

    parts = module_name.split(".")
    if not parts or parts[0] != PACKAGE_ROOT.name:
        return None
    base = SOURCE_ROOT.joinpath(*parts)
    for candidate in (base.with_suffix(".py"), base / "__init__.py"):
        if candidate.is_file():
            resolved = candidate.resolve()
            if PACKAGE_ROOT.resolve() in resolved.parents:
                return resolved
    return None


def _call_argument_literal(node: ast.AST, leaf: str) -> bool:
    """节点是否是等于 ``leaf`` 的字符串常量（动态分派的符号实参）。"""

    return (
        isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and node.value == leaf
    )


def _references_symbol(path: Path, leaf: str) -> bool:
    """生产源码是否引用 ``leaf``：Name/Attribute 载入或可执行调用实参。"""

    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id == leaf:
            if isinstance(node.ctx, ast.Load):
                return True
        elif isinstance(node, ast.Attribute) and node.attr == leaf:
            if isinstance(node.ctx, ast.Load):
                return True
    # 动态分派：``_require_callable(session, "write_back")`` 与
    # ``getattr(facade, "finalize_workspace_write")`` 把符号名作为调用实参。
    # 只接受调用实参中的字符串常量，docstring 与裸表达式不算接线。
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        arguments = (*node.args, *(kw.value for kw in node.keywords))
        if any(_call_argument_literal(arg, leaf) for arg in arguments):
            return True
    return False


def _caller_problem(call: WiringCall) -> str | None:
    """返回调用方接线问题描述；已接线返回 ``None``。"""

    if call.caller_module == call.source_module:
        return "caller_module equals source_module"
    path = _module_source_path(call.caller_module)
    if path is None:
        return f"caller source module not found: {call.caller_module}"
    if not _references_symbol(path, call.leaf_symbol):
        return (
            f"symbol {call.leaf_symbol!r} not referenced in "
            f"{call.caller_module}"
        )
    return None


class ModeWiringDeclarationTest(unittest.TestCase):
    """声明本身是否成立：类型、非空、来源可解析、类 property 同源。"""

    def test_every_mode_declares_valid_structured_wiring(self) -> None:
        for expected_mode, module, _ in MODE_MODULES:
            with self.subTest(mode=expected_mode):
                wiring = getattr(module, "WIRING", None)
                self.assertIsInstance(wiring, ModeWiring)
                self.assertIs(wiring, validate_wiring(wiring))
                self.assertEqual(expected_mode, wiring.mode)
                self.assertTrue(wiring.production_calls)
                self.assertEqual(
                    len(wiring.production_calls),
                    len(set(wiring.production_calls)),
                    "duplicate WiringCall entries",
                )
                self.assertEqual(
                    expected_mode,
                    ModeWiring(
                        mode=wiring.mode,
                        production_calls=wiring.production_calls,
                    ).mode,
                )
                # 渲染函数必须能处理每一条已声明 wiring。
                self.assertIn(expected_mode, render_wiring(wiring))

    def test_mode_class_exposes_same_wiring_object(self) -> None:
        for expected_mode, module, mode_class in MODE_MODULES:
            with self.subTest(mode=expected_mode):
                prop = inspect.getattr_static(mode_class, "wiring")
                self.assertIsInstance(prop, property)
                # property 只读：返回模块级同一事实源，不按实例复制。
                self.assertIs(module.WIRING, prop.fget(object()))

    def test_every_declared_source_symbol_exists(self) -> None:
        unresolved: list[str] = []
        for expected_mode, module, _ in MODE_MODULES:
            wiring = module.WIRING
            self.assertEqual(expected_mode, wiring.mode)
            for call in wiring.production_calls:
                try:
                    resolve_symbol(call.source_module, call.symbol)
                except WiringError as error:
                    unresolved.append(
                        f"{call.source_module}.{call.symbol}: {error.code}"
                    )
        self.assertFalse(
            unresolved,
            "declared wiring symbols do not exist: " + ", ".join(unresolved),
        )

    def test_caller_module_never_self_certifies(self) -> None:
        offenders = [
            f"{call.source_module}.{call.symbol}"
            for _, module, _ in MODE_MODULES
            for call in module.WIRING.production_calls
            if call.caller_module == call.source_module
        ]
        self.assertFalse(
            offenders, "wiring must not self-certify: " + ", ".join(offenders)
        )


class ModeWiringProductionCallerTest(unittest.TestCase):
    """生产源码里必须真实引用每个声明过的符号。"""

    def test_every_declared_symbol_has_a_production_reference(self) -> None:
        problems: list[str] = []
        for expected_mode, module, _ in MODE_MODULES:
            for call in module.WIRING.production_calls:
                problem = _caller_problem(call)
                if problem is not None:
                    problems.append(
                        f"{expected_mode}: {call.source_module}.{call.symbol} "
                        f"<- {call.caller_module}: {problem}"
                    )
        self.assertFalse(
            problems,
            "mode wiring lacks production call sites: " + "; ".join(problems),
        )

    def test_workspace_write_delivery_symbols_have_production_callers(
        self,
    ) -> None:
        wired = {
            call.leaf_symbol: call
            for call in workspace_write.WIRING.production_calls
            if call.leaf_symbol in WORKSPACE_WRITE_DELIVERY_SYMBOLS
        }
        missing = sorted(
            set(WORKSPACE_WRITE_DELIVERY_SYMBOLS) - set(wired)
        )
        self.assertFalse(
            missing,
            "workspace_write wiring does not declare: " + ", ".join(missing),
        )

        problems: list[str] = []
        for symbol in WORKSPACE_WRITE_DELIVERY_SYMBOLS:
            problem = _caller_problem(wired[symbol])
            if problem is not None:
                problems.append(f"{symbol}: {problem}")
        self.assertFalse(
            problems,
            "workspace_write delivery has no production call site: "
            + "; ".join(problems),
        )


class WiringValidationTest(unittest.TestCase):
    """纯校验函数的稳定错误码（不依赖任何档位模块）。"""

    def _call(self) -> WiringCall:
        return WiringCall(
            source_module="koawa_agent_v2.runtime.modes.read_only",
            symbol="ReadOnlyMode",
            caller_module="koawa_agent_v2.runtime.assembly",
        )

    def test_self_reference_is_rejected(self) -> None:
        with self.assertRaises(WiringError) as raised:
            WiringCall(
                source_module="koawa_agent_v2.runtime.modes.read_only",
                symbol="ReadOnlyMode",
                caller_module="koawa_agent_v2.runtime.modes.read_only",
            )
        self.assertEqual("wiring_self_reference", raised.exception.code)

    def test_empty_wiring_is_rejected(self) -> None:
        with self.assertRaises(WiringError) as raised:
            ModeWiring(mode="read_only", production_calls=())
        self.assertEqual("mode_wiring_empty", raised.exception.code)

    def test_duplicate_symbol_is_rejected(self) -> None:
        call = self._call()
        with self.assertRaises(WiringError) as raised:
            ModeWiring(mode="read_only", production_calls=(call, call))
        self.assertEqual("duplicate_wiring_symbol", raised.exception.code)

    def test_invalid_symbol_paths_are_rejected(self) -> None:
        for symbol in ("", "ReadOnlyMode..open", "ReadOnlyMode()", "1bad"):
            with self.subTest(symbol=symbol):
                with self.assertRaises(WiringError) as raised:
                    WiringCall(
                        source_module="koawa_agent_v2.runtime.modes.read_only",
                        symbol=symbol,
                        caller_module="koawa_agent_v2.runtime.assembly",
                    )
                self.assertEqual("invalid_wiring_symbol", raised.exception.code)


if __name__ == "__main__":
    unittest.main()
