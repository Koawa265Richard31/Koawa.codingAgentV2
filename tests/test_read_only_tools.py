"""read_only 工具绑定层：单工具 catalog、scope gate 与依赖方向。"""

from __future__ import annotations

import ast
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from uuid import uuid4

from koawa_agent_v2.execution.loop import ToolExecutionContext, ToolExecutionResult
from koawa_agent_v2.model.protocol import ModelCallRef, ToolCallItem
from koawa_agent_v2.runtime.modes import read_only_tools as read_only_tools_module
from koawa_agent_v2.runtime.modes.read_only_tools import (
    build_read_only_registry,
    register_read_only_tools,
)
from koawa_agent_v2.tools import repository as repository_module
from koawa_agent_v2.tools.errors import ToolRegistryError
from koawa_agent_v2.tools.registry import ToolRegistry
from koawa_agent_v2.tools.repository import (
    RepositoryToolLimits,
    RepositoryToolRegistry,
    register_read_file_tool,
)
from koawa_agent_v2.tools.workspace import WorkspacePathResolver
from koawa_agent_v2.workspace.scope import ReadScope

_UNREGISTERED_TOOL_NAMES = (
    "list_files",
    "search_text",
    "apply_patch",
    "run_test_profile",
    "git_diff",
    "git_status",
    "update_plan",
    "finalize_task",
    "repo_map",
    "shell",
)

_FORBIDDEN_READ_ONLY_TOOLS_IMPORTS = (
    "koawa_agent_v2.mcp",
    "koawa_agent_v2.editing",
    "koawa_agent_v2.verification",
    "koawa_agent_v2.sandbox",
    "koawa_agent_v2.ledger",
    "koawa_agent_v2.plan",
    "koawa_agent_v2.agents",
    "koawa_agent_v2.runtime.assembly",
    "koawa_agent_v2.runtime.config",
    "koawa_agent_v2.runtime.cli",
)

_FORBIDDEN_REPOSITORY_IMPORTS = (
    "koawa_agent_v2.workspace",
    "koawa_agent_v2.runtime",
)


def _context(call_id: str = "call-1") -> ToolExecutionContext:
    model_turn_id = uuid4()
    return ToolExecutionContext(
        run_id=uuid4(),
        model_turn_id=model_turn_id,
        model_round=1,
        call_ref=ModelCallRef(model_turn_id, call_id),
    )


def _call(name: str, arguments: dict[str, object]) -> ToolCallItem:
    return ToolCallItem(
        0,
        "tool-item",
        "call-1",
        name,
        json.dumps(arguments, ensure_ascii=False, separators=(",", ":")),
    )


def _execute(
    registry: ToolRegistry,
    name: str,
    arguments: dict[str, object],
) -> tuple[ToolExecutionResult, dict[str, object]]:
    result = registry.execute(_call(name, arguments), context=_context())
    return result, json.loads(result.content)


def _read_arguments(path: str, start_line: int = 1, max_lines: int = 5) -> dict[str, object]:
    return {"path": path, "start_line": start_line, "max_lines": max_lines}


def _resolve_import(module: str | None, level: int, package: str) -> str:
    """把 ``ast.ImportFrom`` 的相对导入还原成绝对模块名。"""
    if level == 0:
        return module or ""
    parts = package.split(".")
    base = parts[: len(parts) - (level - 1)]
    if module:
        return ".".join([*base, module])
    return ".".join(base)


def _import_targets(source: str, package: str) -> list[str]:
    tree = ast.parse(source)
    targets: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            targets.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            resolved = _resolve_import(node.module, node.level, package)
            if not resolved:
                continue
            targets.append(resolved)
            targets.extend(
                f"{resolved}.{alias.name}"
                for alias in node.names
                if alias.name != "*"
            )
    return targets


class ReadOnlyToolRegistryTest(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory()
        self.base = Path(self._temporary.name)
        self.root = self.base / "root"
        self.root.mkdir()
        (self.root / "src").mkdir()
        (self.root / "docs").mkdir()
        self.entry_text = "alpha\nbeta\ngamma\ndelta\n"
        (self.root / "src" / "app.py").write_bytes(self.entry_text.encode("utf-8"))
        self.docs_secret = "DOCS-SECRET-CONTENT"
        (self.root / "docs" / "notes.md").write_text(self.docs_secret, encoding="utf-8")
        (self.root / ".env").write_text("TOKEN=ENV-SECRET", encoding="utf-8")
        (self.root / "app.sqlite3").write_bytes(b"SQLite format 3\x00DB-SECRET")
        (self.root / ".git").mkdir()
        (self.root / ".git" / "config").write_text(
            "[core]\n\trepositoryformatversion = 0\n", encoding="utf-8"
        )
        (self.base / "outside.txt").write_text(
            "OUTSIDE-SECRET", encoding="utf-8"
        )
        self.scope = ReadScope(self.root, ["src"])

    def tearDown(self) -> None:
        self._temporary.cleanup()

    def test_catalog_snapshot_is_exactly_read_file_and_every_other_name_is_unknown(
        self,
    ) -> None:
        with build_read_only_registry(self.root, self.scope) as registry:
            # 先取真实快照，再做否定断言，避免空 registry 造成的假阴性。
            snapshot = registry.definitions()
            names = tuple(definition.name for definition in snapshot)
            self.assertEqual(("read_file",), names)
            self.assertIs(True, registry.sealed)

            for name in _UNREGISTERED_TOOL_NAMES:
                with self.subTest(name=name):
                    self.assertNotIn(name, names)
                    prepared = registry.prepare(_call(name, {}))
                    self.assertIsNone(prepared.spec)
                    self.assertIsNone(prepared.arguments)
                    early = prepared.early_result
                    self.assertIsNotNone(early)
                    assert early is not None  # for type checkers
                    self.assertIs(True, early.is_error)
                    self.assertEqual(
                        "unknown_tool",
                        json.loads(early.content)["error"]["code"],
                    )

    def test_in_scope_read_returns_slice_and_truncation_metadata(self) -> None:
        with build_read_only_registry(self.root, self.scope) as registry:
            sliced, sliced_document = _execute(
                registry, "read_file", _read_arguments("src/app.py", 2, 2)
            )
            full, full_document = _execute(
                registry, "read_file", _read_arguments("src/app.py", 1, 500)
            )

        self.assertIs(False, sliced.is_error)
        self.assertEqual("beta\ngamma", sliced_document["content"])
        self.assertEqual("src/app.py", sliced_document["path"])
        self.assertEqual(2, sliced_document["start_line"])
        self.assertEqual(3, sliced_document["end_line"])
        self.assertEqual(4, sliced_document["total_lines"])
        self.assertIs(True, sliced_document["truncated"])
        self.assertEqual(
            len(self.entry_text.encode("utf-8")),
            sliced_document["byte_length"],
        )
        self.assertEqual(64, len(sliced_document["sha256"]))

        self.assertIs(False, full.is_error)
        self.assertEqual(self.entry_text.rstrip("\n"), full_document["content"])
        self.assertEqual(4, full_document["end_line"])
        self.assertIs(False, full_document["truncated"])

    def test_scope_violations_return_stable_codes_without_content_or_root(self) -> None:
        expected_codes = {
            "docs/notes.md": {"scope_path_not_readable"},
            ".env": {"scope_path_excluded"},
            "app.sqlite3": {"scope_path_excluded"},
            ".git/config": {"scope_path_excluded"},
            "../outside.txt": {"invalid_scope_path", "scope_path_outside"},
        }
        with build_read_only_registry(self.root, self.scope) as registry:
            for path, allowed_codes in expected_codes.items():
                with self.subTest(path=path):
                    result, document = _execute(
                        registry, "read_file", _read_arguments(path)
                    )
                    self.assertIs(True, result.is_error)
                    self.assertIn(document["error"]["code"], allowed_codes)
                    self.assertNotIn(self.docs_secret, result.content)
                    self.assertNotIn("ENV-SECRET", result.content)
                    self.assertNotIn("OUTSIDE-SECRET", result.content)
                    self.assertNotIn(str(self.root), result.content)
                    self.assertNotIn(str(self.base), result.content)
                    self.assertNotIn("content", document)

        # .git/config 同时是工具层控制路径：gate 先返回 scope 错误。
        with build_read_only_registry(self.root, self.scope) as registry:
            _, control_document = _execute(
                registry, "read_file", _read_arguments(".git/config")
            )
        self.assertEqual("scope_path_excluded", control_document["error"]["code"])
        self.assertNotEqual(
            "repository_control_path_forbidden", control_document["error"]["code"]
        )

    def test_gate_rejects_before_the_resolver_can_read_anything(self) -> None:
        blocked = (
            "docs/notes.md",
            ".env",
            "app.sqlite3",
            ".git/config",
            "../outside.txt",
        )
        with build_read_only_registry(self.root, self.scope) as registry:
            with mock.patch.object(
                WorkspacePathResolver,
                "read_bytes",
                side_effect=AssertionError("must not read"),
            ) as read_bytes:
                for path in blocked:
                    with self.subTest(path=path):
                        result, _ = _execute(
                            registry, "read_file", _read_arguments(path)
                        )
                        self.assertIs(True, result.is_error)
                        self.assertNotIn("must not read", result.content)
                self.assertEqual(0, read_bytes.call_count)

    def test_gate_result_is_returned_verbatim_by_the_tool_handler(self) -> None:
        sentinel = ToolExecutionResult('{"gated":true}')
        resolver = WorkspacePathResolver(self.root)
        registry = RepositoryToolRegistry(resolver)
        try:
            register_read_file_tool(
                registry, resolver, path_gate=lambda path: sentinel
            )
            result, document = _execute(
                registry, "read_file", _read_arguments("src/app.py")
            )
        finally:
            registry.close()

        self.assertIs(sentinel, result)
        self.assertEqual({"gated": True}, document)

    def test_gate_must_return_a_tool_result_or_none(self) -> None:
        resolver = WorkspacePathResolver(self.root)
        registry = RepositoryToolRegistry(resolver)
        try:
            register_read_file_tool(
                registry, resolver, path_gate=lambda path: "not-a-result"
            )
            with self.assertRaises(ToolRegistryError) as raised:
                _execute(registry, "read_file", _read_arguments("src/app.py"))
        finally:
            registry.close()

        self.assertEqual("invalid_tool_handler_result", raised.exception.code)

    def test_register_read_only_tools_reuses_a_caller_owned_resolver(self) -> None:
        resolver = WorkspacePathResolver(self.root)
        registry = RepositoryToolRegistry(resolver)
        try:
            register_read_only_tools(registry, resolver, scope=self.scope)
            snapshot = registry.definitions()
            self.assertEqual(
                ("read_file",), tuple(definition.name for definition in snapshot)
            )
            result, document = _execute(
                registry, "read_file", _read_arguments("src/app.py", 1, 1)
            )
            self.assertIs(False, result.is_error)
            self.assertEqual("alpha", document["content"])

            denied, denied_document = _execute(
                registry, "read_file", _read_arguments("docs/notes.md")
            )
            self.assertIs(True, denied.is_error)
            self.assertEqual(
                "scope_path_not_readable", denied_document["error"]["code"]
            )
        finally:
            registry.close()

    def test_limits_are_wired_into_the_resolver_hard_budget(self) -> None:
        limits = RepositoryToolLimits(max_file_bytes=8)
        with build_read_only_registry(
            self.root, self.scope, limits=limits
        ) as registry:
            result, document = _execute(
                registry, "read_file", _read_arguments("src/app.py")
            )

        self.assertIs(True, result.is_error)
        self.assertEqual("workspace_file_too_large", document["error"]["code"])

    def test_invalid_configuration_is_rejected_before_building(self) -> None:
        with self.assertRaises(TypeError):
            build_read_only_registry(self.root, object())  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            build_read_only_registry(
                self.root, self.scope, limits=object()  # type: ignore[arg-type]
            )

        resolver = WorkspacePathResolver(self.root)
        try:
            with self.assertRaises(TypeError):
                register_read_only_tools(
                    ToolRegistry(), resolver, scope=object()  # type: ignore[arg-type]
                )
        finally:
            resolver.close()

    def test_root_and_scope_must_share_the_same_bound_root(self) -> None:
        other = self.base / "other-root"
        other.mkdir()
        (other / "outside.py").write_text("OTHER-SECRET", encoding="utf-8")

        with self.assertRaises(ValueError):
            build_read_only_registry(other, self.scope)

        resolver = WorkspacePathResolver(other)
        try:
            with self.assertRaises(ValueError):
                register_read_only_tools(
                    ToolRegistry(), resolver, scope=self.scope
                )
        finally:
            resolver.close()

    def test_build_failure_closes_the_resolver_and_registry_close_releases_it(
        self,
    ) -> None:
        original_close = WorkspacePathResolver.close
        closed: list[WorkspacePathResolver] = []

        def recording_close(resolver: WorkspacePathResolver) -> None:
            closed.append(resolver)
            original_close(resolver)

        with mock.patch.object(
            read_only_tools_module,
            "register_read_file_tool",
            side_effect=RuntimeError("boom"),
        ), mock.patch.object(WorkspacePathResolver, "close", recording_close):
            with self.assertRaises(RuntimeError):
                build_read_only_registry(self.root, self.scope)
        self.assertEqual(1, len(closed))

        registry = build_read_only_registry(self.root, self.scope)
        self.assertIsInstance(registry, RepositoryToolRegistry)
        with mock.patch.object(WorkspacePathResolver, "close", recording_close):
            registry.close()
        self.assertEqual(2, len(closed))

    def test_module_imports_stay_below_the_runtime_assembly_layer(self) -> None:
        module_path = Path(read_only_tools_module.__file__).resolve()
        source = module_path.read_text(encoding="utf-8")
        targets = _import_targets(source, "koawa_agent_v2.runtime.modes")

        # 先证明解析确实取到了导入节点，避免空转的否定断言。
        self.assertIn("koawa_agent_v2.tools.repository", targets)
        self.assertIn("koawa_agent_v2.workspace.scope", targets)
        self.assertIn("koawa_agent_v2.tools.errors", targets)
        self.assertGreaterEqual(len(targets), 6)

        for target in targets:
            for forbidden in _FORBIDDEN_READ_ONLY_TOOLS_IMPORTS:
                with self.subTest(target=target, forbidden=forbidden):
                    self.assertFalse(
                        target == forbidden or target.startswith(forbidden + "."),
                        f"{target} must not be imported by read_only_tools",
                    )

        # AST 解析的文件就是实际导入的模块；真实执行再取一次 definitions 快照。
        self.assertIs(read_only_tools_module.build_read_only_registry, build_read_only_registry)
        with build_read_only_registry(self.root, self.scope) as registry:
            self.assertEqual(
                ("read_file",),
                tuple(definition.name for definition in registry.definitions()),
            )

    def test_repository_tool_layer_keeps_its_dependency_direction(self) -> None:
        module_path = Path(repository_module.__file__).resolve()
        source = module_path.read_text(encoding="utf-8")
        targets = _import_targets(source, "koawa_agent_v2.tools")

        self.assertIn("koawa_agent_v2.execution.loop", targets)
        self.assertIn("koawa_agent_v2.tools.registry", targets)

        for target in targets:
            for forbidden in _FORBIDDEN_REPOSITORY_IMPORTS:
                with self.subTest(target=target, forbidden=forbidden):
                    self.assertFalse(
                        target == forbidden or target.startswith(forbidden + "."),
                        f"{target} must not be imported by tools.repository",
                    )


if __name__ == "__main__":
    unittest.main()
