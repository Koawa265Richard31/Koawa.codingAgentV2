"""工作区模式配置面测试：workspace_mode 的严格解析与默认行为。

覆盖验收点：
- 不配置 workspace_mode → None，且既有字段保持原值；
- 四个档位字符串逐个解析为枚举；
- null / bool / int / list / dict / 未知字符串 / 大小写变体 → invalid_workspace_mode；
- 直接构造 RuntimeConfig 时只接受枚举实例或 None；
- 未知顶层键仍为 config_unknown_field，重复键仍为 config_duplicate_key；
- v1 与 v3 文档均可缺省加载；
- 授权词法边界（task_id / tools / remote / outbound_data）在配置面与
  ``workspace.task_grant_rules`` 之间逐值一致。
"""

from __future__ import annotations

import ast
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from koawa_agent_v2.authorization.policy import Decision
from koawa_agent_v2.runtime.config import (
    DEFAULT_SYSTEM_PROMPT,
    RuntimeConfigError,
    SandboxRunner,
    WorkspaceMode,
    WorkspaceWriteConfig,
    load_runtime_config,
)
from koawa_agent_v2.workspace.task_grant_rules import (
    normalize_outbound_data,
    normalize_remote_operations,
    normalize_task_id,
    normalize_tool_names,
)
from koawa_agent_v2.workspace.write_scope_model import TaskGrantError


def _write_config(root: Path, document: dict) -> Path:
    path = root / "config.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


class WorkspaceModeConfigTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        (self.root / "repo").mkdir()

    def _base_document(self) -> dict:
        return {
            "repo": "repo",
            "db": "agent.sqlite3",
            "provider": {
                "base_url": "https://api.siliconflow.cn/v1",
                "api_key_env": "SF_CodingAgentTestKey",
                "model": "Qwen/Qwen3-8B",
            },
            "sandbox": {
                "runner": "docker",
                "image_id": "sha256:" + "a" * 64,
            },
            "test_profiles": [
                {
                    "profile_id": "python_unittest",
                    "argv": ["/usr/local/bin/python", "-m", "unittest"],
                }
            ],
            "policy": {"patch_decision": "ask"},
        }

    def _assert_invalid(self, value: object) -> None:
        document = self._base_document()
        document["workspace_mode"] = value
        with self.assertRaises(RuntimeConfigError) as raised:
            load_runtime_config(_write_config(self.root, document))
        self.assertEqual("invalid_workspace_mode", raised.exception.code)
        # 错误正文只有稳定错误码，不回显触发值的原始内容。
        self.assertEqual("invalid_workspace_mode", str(raised.exception))

    def test_missing_mode_is_none_and_existing_fields_unchanged(self) -> None:
        config = load_runtime_config(_write_config(self.root, self._base_document()))
        self.assertIsNone(config.workspace_mode)
        # 既有解析结果与默认值不受新字段影响。
        self.assertEqual((self.root / "repo").resolve(), config.repo)
        self.assertEqual((self.root / "agent.sqlite3").resolve(), config.db)
        self.assertEqual("Qwen/Qwen3-8B", config.provider.model)
        self.assertEqual(SandboxRunner.DOCKER, config.sandbox.runner)
        self.assertEqual(Decision.ASK, config.policy.patch_decision)
        self.assertEqual(DEFAULT_SYSTEM_PROMPT, config.system_prompt)
        self.assertEqual("runtime-cli", config.owner_id)
        self.assertEqual(30, config.lease_seconds)
        self.assertEqual(32, config.model_rounds)
        self.assertEqual(128, config.max_tool_calls)
        self.assertEqual(1, config.config_schema_version)
        self.assertEqual((("root", 20),), config.budget_action_limits)

    def test_each_canonical_mode_parses(self) -> None:
        for mode in WorkspaceMode:
            with self.subTest(mode=mode.value):
                document = self._base_document()
                document["workspace_mode"] = mode.value
                config = load_runtime_config(_write_config(self.root, document))
                self.assertIsInstance(config.workspace_mode, WorkspaceMode)
                self.assertEqual(mode, config.workspace_mode)

    def test_no_implicit_conversion_from_host_trust(self) -> None:
        # sandbox.host_trust 是另一套信任词汇，绝不能自动映射成档位。
        for host_trust in ("untrusted", "builtin_fixture", "user_confirmed"):
            with self.subTest(host_trust=host_trust):
                document = self._base_document()
                document["sandbox"]["host_trust"] = host_trust
                config = load_runtime_config(_write_config(self.root, document))
                self.assertIsNone(config.workspace_mode)

    def test_mode_values_are_exactly_four_without_aliases(self) -> None:
        self.assertEqual(
            ["read_only", "sandbox_write", "workspace_write", "user_trust"],
            [mode.value for mode in WorkspaceMode],
        )
        self.assertEqual(4, len(WorkspaceMode))
        # __members__ 包含别名项；四个成员名与四值一一对应才算“无别名”。
        self.assertEqual(
            ["READ_ONLY", "SANDBOX_WRITE", "WORKSPACE_WRITE", "USER_TRUST"],
            list(WorkspaceMode.__members__),
        )
        self.assertEqual(4, len(WorkspaceMode.__members__))

    def test_rejects_null_bool_int_list_dict(self) -> None:
        for value in (
            None,
            True,
            False,
            0,
            1,
            1.5,
            [],
            ["read_only"],
            {},
            {"mode": "read_only"},
        ):
            with self.subTest(value=value):
                self._assert_invalid(value)

    def test_rejects_unknown_and_case_variants(self) -> None:
        for value in (
            "",
            "read-only",
            "READ_ONLY",
            "Read_Only",
            "sandbox",
            "workspace-write",
            "user trust",
            " user_trust",
            "user_trust ",
            "read_only\n",
        ):
            with self.subTest(value=value):
                self._assert_invalid(value)

    def test_direct_construction_rejects_string_mode(self) -> None:
        config = load_runtime_config(_write_config(self.root, self._base_document()))
        for value in ("read_only", "user_trust", True, 1):
            with self.subTest(value=value):
                with self.assertRaises(RuntimeConfigError) as raised:
                    replace(config, workspace_mode=value)
                self.assertEqual("invalid_workspace_mode", raised.exception.code)
        accepted = replace(config, workspace_mode=WorkspaceMode.USER_TRUST)
        self.assertEqual(WorkspaceMode.USER_TRUST, accepted.workspace_mode)
        explicit_none = replace(config, workspace_mode=None)
        self.assertIsNone(explicit_none.workspace_mode)

    def test_unknown_top_level_field_still_rejected(self) -> None:
        document = self._base_document()
        document["unknown_option"] = 1
        with self.assertRaises(RuntimeConfigError) as raised:
            load_runtime_config(_write_config(self.root, document))
        self.assertEqual("config_unknown_field", raised.exception.code)

    def test_duplicate_workspace_mode_key_still_rejected(self) -> None:
        document = self._base_document()
        text = json.dumps(document)
        # 在顶层对象中插入重复的 workspace_mode 键：严格解析器必须在键折叠前拒绝。
        duplicated = (
            text[:-1]
            + ',"workspace_mode":"read_only","workspace_mode":"user_trust"}'
        )
        path = self.root / "duplicate.json"
        path.write_text(duplicated, encoding="utf-8")
        with self.assertRaises(RuntimeConfigError) as raised:
            load_runtime_config(path)
        self.assertEqual("config_duplicate_key", raised.exception.code)

    def test_v1_and_v3_documents_load_without_mode(self) -> None:
        legacy = load_runtime_config(_write_config(self.root, self._base_document()))
        self.assertIsNone(legacy.workspace_mode)
        self.assertEqual(1, legacy.config_schema_version)

        document = self._base_document()
        document["config_schema_version"] = 3
        v3 = load_runtime_config(_write_config(self.root, document))
        self.assertIsNone(v3.workspace_mode)
        self.assertEqual(3, v3.config_schema_version)

    def test_mode_vocabulary_lives_only_in_config_assembly_and_facade(self) -> None:
        source_root = Path(__file__).resolve().parents[1] / "src" / "koawa_agent_v2"
        hits = sorted(
            path.relative_to(source_root).as_posix()
            for path in source_root.rglob("*.py")
            if "workspace_mode" in path.read_text(encoding="utf-8")
        )
        # 架构约束 b：模式词汇只允许出现在 config 解析、assembly 分派与
        # runtime.modes 门面。config 在 main 上拆成了 config_models（类型与
        # 构造期校验）和 config_loading（解析），两处都算 config 解析层。
        self.assertIn("runtime/config_models.py", hits)
        self.assertIn("runtime/config_loading.py", hits)
        self.assertEqual(
            set(),
            set(hits)
            - {
                "runtime/config_models.py",
                "runtime/config_loading.py",
                "runtime/assembly.py",
                "runtime/modes/facade.py",
            },
        )

    def test_app_has_no_mode_object_branches_or_mode_specific_methods(self) -> None:
        source_root = Path(__file__).resolve().parents[1] / "src" / "koawa_agent_v2"
        app_path = source_root / "runtime" / "app.py"
        app_tree = ast.parse(app_path.read_text(encoding="utf-8"))
        forbidden_attributes = {
            "read_only_mode",
            "user_trust_mode",
            "sandbox_write_mode",
            "workspace_write_session",
            "workspace_write_candidate",
            "workspace_write_agent_id",
            "workspace_write_run_id",
            "sandbox_private_root",
            "user_trust_gate",
        }
        forbidden_methods = {
            "_read_only_context",
            "_pending_delivery_documents",
        }
        forbidden_imports = {
            "refresh_read_only_mode",
            "refresh_user_trust_mode",
        }
        allowed_mode_objects = {
            "runtime/assembly.py",
            "runtime/config.py",
            "runtime/modes/facade.py",
        }
        offenders: list[str] = []

        def scan(tree, label: str) -> None:
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Attribute)
                    and node.attr in forbidden_attributes
                ):
                    offenders.append(
                        f"{label}:attribute:{node.attr}@{node.lineno}"
                    )
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name)
                    and node.func.id == "getattr"
                    and len(node.args) >= 2
                    and isinstance(node.args[1], ast.Constant)
                    and node.args[1].value in forbidden_attributes
                ):
                    offenders.append(
                        f"{label}:getattr:{node.args[1].value}@{node.lineno}"
                    )

        for path in source_root.rglob("*.py"):
            relative = path.relative_to(source_root).as_posix()
            if relative in allowed_mode_objects:
                continue
            scan(
                ast.parse(path.read_text(encoding="utf-8")),
                relative,
            )
        for node in ast.walk(app_tree):
            if (
                isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                and node.name in forbidden_methods
            ):
                offenders.append(
                    f"runtime/app.py:method:{node.name}@{node.lineno}"
                )
            if isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    if alias.name in forbidden_imports:
                        offenders.append(
                            "runtime/app.py:import:"
                            f"{alias.name}@{node.lineno}"
                        )
        # 约束 b：模式对象分支只允许 config 解析、assembly 分派与 facade；
        # app 专属方法/刷新函数也不得回流。错误码字符串（如
        # sandbox_write_mode_required）不是模式对象分支，不在扫描范围内。
        self.assertEqual([], offenders)


class ToolSurfaceRootTest(unittest.TestCase):
    """父回合工具面读写的目录随档位不同;这个判断只住在门面里。

    各档位按装配结果的形状回答:哪个档位对象在,就用它的目录。这里用替身
    对象逐个形状验;默认档的真实装配由编码子回合的真实路径测试覆盖。
    """

    def test_each_mode_answers_with_its_own_directory(self) -> None:
        from types import SimpleNamespace

        from koawa_agent_v2.runtime.modes.facade import tool_surface_root

        config = SimpleNamespace(repo=Path("repo"))
        # 默认档与 user_trust:配置里的仓库。
        self.assertEqual(Path("repo"), tool_surface_root(SimpleNamespace(config=config)))
        # workspace_write:候选 worktree。
        self.assertEqual(
            Path("candidate"),
            tool_surface_root(
                SimpleNamespace(config=config, workspace_write_candidate=Path("candidate")),
            ),
        )
        # sandbox_write:私有副本(经档位对象的工具绑定拿,不看宿主仓库)。
        sandbox = SimpleNamespace(
            tool_binding=lambda: SimpleNamespace(workspace_root=Path("private")),
        )
        self.assertEqual(
            Path("private"),
            tool_surface_root(SimpleNamespace(config=config, sandbox_write_mode=sandbox)),
        )
        # read_only:没有写工具面。
        self.assertIsNone(
            tool_surface_root(SimpleNamespace(config=config, read_only_mode=object())),
        )

    def test_the_delegation_layer_never_touches_mode_objects_itself(self) -> None:
        # 委派层要父级工具面的目录时只能问门面;直接去读档位对象是被约束 b
        # 禁止的(上面的 AST 扫描对 delegation.py 同样生效)。这里再钉一次
        # 调用方向,免得以后有人把分支抄回委派层。
        source_root = Path(__file__).resolve().parents[1] / "src" / "koawa_agent_v2"
        delegation = (source_root / "runtime" / "delegation.py").read_text(encoding="utf-8")
        self.assertIn("tool_surface_root", delegation)
        for name in (
            "sandbox_write_mode", "workspace_write_candidate", "read_only_mode",
            "user_trust_mode", "sandbox_private_root",
        ):
            self.assertNotIn(name, delegation)


# 同一组边界字符串：配置面（runtime.config）与授权规则层
# （workspace.task_grant_rules）必须给出相同的接受/拒绝结论。两侧共用同一份
# 正则来源，本测试只比较结论，不断言对象身份。
_BOUNDARY_CASES: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "task_id": (
        ("a", "A0", "0abc", "task-1_2", "a.b:c@d+e-f", "a" * 128),
        (
            "", "-a", ".a", ":a", "@a", "+a", "_a", "/a", "a/b",
            "a b", "a\n", "a\r", "ä", "a" * 129,
        ),
    ),
    "tools": (
        ("read_file", "a/b", "a.b:c-d_e", "mcp.tool/name", "a" * 256),
        (
            "", "/a", ".a", "-a", ":a", "a b", "a\\b", "a\n", "ä",
            "a" * 257,
        ),
    ),
    "remote_resource": (
        ("repo", "org/repo", "a.b:c@d+e-f", "a" * 256),
        ("", "-a", "/a", ":a", "@a", "a b", "a\\b", "ä", "a" * 257),
    ),
    "remote_action": (
        ("rpc", "read/write", "a.b:c@d+e-f", "a" * 256),
        ("", "-a", "/a", ":a", "@a", "a b", "a\\b", "ä", "a" * 257),
    ),
    "outbound_data": (
        ("pii", "logs", "a.b:c@d+e-f", "a" * 128),
        ("", "-a", ".a", "/a", "a b", "a\n", "ä", "a" * 129),
    ),
}


def _config_accepts(category: str, value: str) -> bool:
    """在配置面构造 workspace_write 声明，返回是否被接受。"""

    try:
        if category == "task_id":
            WorkspaceWriteConfig(write_paths=(), task_id=value)
        elif category == "tools":
            WorkspaceWriteConfig(write_paths=(), tools=(value,))
        elif category == "remote_resource":
            WorkspaceWriteConfig(
                write_paths=(), remote_operations=((value, "rpc"),)
            )
        elif category == "remote_action":
            WorkspaceWriteConfig(
                write_paths=(), remote_operations=(("rpc", value),)
            )
        elif category == "outbound_data":
            WorkspaceWriteConfig(write_paths=(), outbound_data=(value,))
        else:  # pragma: no cover - 防止新增类别时静默通过
            raise AssertionError(f"unknown category: {category}")
    except RuntimeConfigError:
        return False
    return True


def _rules_accept(category: str, value: str) -> bool:
    """在授权规则层做同样的规范化，返回是否被接受。"""

    try:
        if category == "task_id":
            normalize_task_id(value)
        elif category == "tools":
            normalize_tool_names((value,))
        elif category == "remote_resource":
            normalize_remote_operations(((value, "rpc"),))
        elif category == "remote_action":
            normalize_remote_operations((("rpc", value),))
        elif category == "outbound_data":
            normalize_outbound_data((value,))
        else:  # pragma: no cover - 防止新增类别时静默通过
            raise AssertionError(f"unknown category: {category}")
    except TaskGrantError:
        return False
    return True


class AuthorizationPatternRegressionTest(unittest.TestCase):
    """授权词法边界的配置面/规则层一致性回归。"""

    def test_both_layers_agree_on_every_boundary_value(self) -> None:
        for category, (accepted, rejected) in _BOUNDARY_CASES.items():
            cases = [(True, value) for value in accepted]
            cases += [(False, value) for value in rejected]
            for expected, value in cases:
                with self.subTest(category=category, value=value[:16]):
                    self.assertEqual(
                        expected,
                        _rules_accept(category, value),
                        msg=f"rules/{category} disagreed on length {len(value)}",
                    )
                    self.assertEqual(
                        expected,
                        _config_accepts(category, value),
                        msg=f"config/{category} disagreed on length {len(value)}",
                    )
                    self.assertEqual(
                        _config_accepts(category, value),
                        _rules_accept(category, value),
                        msg=f"layers disagreed on {category}",
                    )

    def test_case_sets_are_not_vacuous(self) -> None:
        for category, (accepted, rejected) in _BOUNDARY_CASES.items():
            with self.subTest(category=category):
                self.assertTrue(accepted)
                self.assertTrue(rejected)
                self.assertTrue(any(_config_accepts(category, v) for v in accepted))
                self.assertFalse(any(_config_accepts(category, v) for v in rejected))


if __name__ == "__main__":
    unittest.main()
