"""ReadOnlyMode 验收：入口到范围、稳定错误码、目录清单与扩围。"""

from __future__ import annotations

import dataclasses
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from koawa_agent_v2.approval_decision import (
    ApprovalDecision,
    ApprovalSubjectKind,
)
from koawa_agent_v2.runtime.modes import ReadOnlyMode, ReadOnlyModeError
from koawa_agent_v2.workspace.entry import EntryScanLimits
from koawa_agent_v2.workspace.scope import ScopePathKind


def _decision(request, *, granted: bool = True) -> ApprovalDecision:
    from uuid import uuid4

    return ApprovalDecision(
        ApprovalSubjectKind.READ_EXPANSION,
        uuid4(),
        uuid4(),
        1,
        granted,
        request.as_dict(),
    )

# 冷导入探针：必须在全新进程里执行。工具与 Git 采集实现只在真正调用时才允许
# 被拉起，进程级 ``sys.modules`` 断言不能受同进程其它测试的导入顺序影响。
_COLD_IMPORT_PROBE = """
import sys
import tempfile
from pathlib import Path

import koawa_agent_v2.runtime.modes.read_only as read_only

with tempfile.TemporaryDirectory() as root:
    Path(root, "app.py").write_text("x", encoding="utf-8")
    read_only.ReadOnlyMode.open(Path(root))

for module_name in (
    "koawa_agent_v2.runtime.modes.read_only_tools",
    "koawa_agent_v2.runtime.modes.git_status",
):
    if module_name in sys.modules:
        raise SystemExit("unexpected module imported: " + module_name)
for attribute in ("read_only_tools", "git_status"):
    if hasattr(read_only, attribute):
        raise SystemExit("unexpected attribute exported: " + attribute)
"""


class ReadOnlyTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.root = Path(self._temp.name)

    def tearDown(self) -> None:
        self._temp.cleanup()

    def make_file(self, relative: str, data: str = "x") -> Path:
        path = self.root.joinpath(*relative.split("/"))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(data, encoding="utf-8")
        return path

    def error_code(self, action, *args, **kwargs) -> str:
        with self.assertRaises(ReadOnlyModeError) as caught:
            action(*args, **kwargs)
        return caught.exception.code

    def readable_values(self, mode: ReadOnlyMode) -> set[str]:
        return {path.value for path in mode.readable_paths()}


class EntryHandoffTest(ReadOnlyTestCase):
    def test_root_app_and_tests_directory_are_both_readable(self) -> None:
        self.make_file("app.py")
        self.make_file("tests/test_app.py")

        mode = ReadOnlyMode.open(self.root)

        self.assertFalse(mode.selection.fallback_all)
        self.assertFalse(mode.truncated)
        self.assertEqual(
            ("app.py", "tests"), tuple(p.value for p in mode.scope.entries)
        )
        self.assertEqual(ScopePathKind.FILE, self._kind(mode, "app.py"))
        self.assertEqual(ScopePathKind.FILE, self._kind(mode, "tests/test_app.py"))
        self.assertEqual({"app.py", "tests/test_app.py"}, self.readable_values(mode))

    def test_plain_folder_falls_back_to_whole_directory(self) -> None:
        self.make_file("notes.txt")
        self.make_file("data/readme.md")

        mode = ReadOnlyMode.open(self.root)

        self.assertTrue(mode.selection.fallback_all)
        self.assertEqual((".",), tuple(p.value for p in mode.scope.entries))
        self.assertEqual({"notes.txt", "data/readme.md"}, self.readable_values(mode))
        self.assertEqual("notes.txt", mode.check_read("notes.txt").value)

    def test_truncated_selection_is_forwarded(self) -> None:
        self.make_file("app.py")
        self.make_file("zzz.txt")

        mode = ReadOnlyMode.open(self.root, entry_limits=EntryScanLimits(max_entries=1))

        self.assertTrue(mode.selection.truncated)
        self.assertTrue(mode.truncated)
        self.assertFalse(ReadOnlyMode.open(self.root).truncated)

    @staticmethod
    def _kind(mode: ReadOnlyMode, relative: str) -> ScopePathKind:
        path = mode.check_read(relative)
        target = mode.root.joinpath(*path.parts)
        return ScopePathKind.DIRECTORY if target.is_dir() else ScopePathKind.FILE


class ScopeBoundaryTest(ReadOnlyTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.make_file("app.py")
        self.make_file("tests/test_app.py")
        self.make_file("docs/secret.md")
        self.mode = ReadOnlyMode.open(self.root)

    def test_path_outside_initial_entries_is_not_readable(self) -> None:
        self.assertEqual(
            "scope_path_not_readable",
            self.error_code(self.mode.check_read, "docs/secret.md"),
        )

    def test_excluded_paths_keep_stable_codes(self) -> None:
        self.make_file(".env", "TOKEN=1")
        self.make_file("app.sqlite3")
        self.make_file(".git/config")
        for relative in (".env", "app.sqlite3", ".git/x", ".git/config"):
            with self.subTest(relative=relative):
                self.assertEqual(
                    "scope_path_excluded",
                    self.error_code(self.mode.check_read, relative),
                )

    def test_parent_escape_is_rejected(self) -> None:
        code = self.error_code(self.mode.check_read, "../outside.txt")
        self.assertIn(code, {"invalid_scope_path", "scope_path_outside"})

    def test_error_body_never_contains_absolute_root(self) -> None:
        with self.assertRaises(ReadOnlyModeError) as caught:
            self.mode.check_read("docs/secret.md")
        message = str(caught.exception)
        self.assertEqual("scope_path_not_readable", message)
        self.assertNotIn(str(self.root), message)
        self.assertNotIn(self.root.as_posix(), message)


class OpenFailureTest(ReadOnlyTestCase):
    def test_missing_root_and_file_root_keep_entry_codes(self) -> None:
        missing = self.root / "missing-root"
        plain = self.make_file("plain.txt")

        self.assertEqual("entry_root_missing", self.error_code(ReadOnlyMode.open, missing))
        self.assertEqual(
            "entry_root_not_directory", self.error_code(ReadOnlyMode.open, plain)
        )

    def test_open_error_body_is_only_the_code(self) -> None:
        missing = self.root / "missing-root"
        with self.assertRaises(ReadOnlyModeError) as caught:
            ReadOnlyMode.open(missing)
        self.assertEqual("entry_root_missing", str(caught.exception))
        self.assertNotIn(str(missing), str(caught.exception))


class ErrorModelTest(unittest.TestCase):
    def test_error_body_is_only_the_code(self) -> None:
        error = ReadOnlyModeError("scope_path_not_readable")
        self.assertEqual("scope_path_not_readable", error.code)
        self.assertEqual("scope_path_not_readable", str(error))

    def test_invalid_codes_are_rejected(self) -> None:
        for code in ("", "A", "_abc", "1abc", "a-b", "a b", "a" * 97, 42, None):
            with self.subTest(code=code):
                with self.assertRaises(ValueError):
                    ReadOnlyModeError(code)


class CatalogTest(ReadOnlyTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.make_file("app.py")
        self.make_file("tests/test_app.py")
        self.make_file("tests/test_scope.py")
        self.mode = ReadOnlyMode.open(self.root)

    def test_catalog_lists_relative_paths_deterministically(self) -> None:
        first = self.mode.render_catalog()
        second = self.mode.render_catalog()

        self.assertEqual(first, second)
        self.assertIn("app.py", first)
        self.assertIn("tests/test_app.py", first)
        self.assertIn("entries:", first)
        self.assertIn("readable_files:", first)
        self.assertNotIn(str(self.root), first)
        self.assertNotIn(self.root.as_posix(), first)

    def test_catalog_respects_max_chars(self) -> None:
        for limit in (5, 40, 120):
            with self.subTest(limit=limit):
                text = self.mode.render_catalog(max_chars=limit)
                self.assertLessEqual(len(text), limit)
                self.assertNotIn(str(self.root), text)
        cut = self.mode.render_catalog(max_chars=40)
        self.assertIn("truncated", cut)

    def test_catalog_respects_max_paths(self) -> None:
        text = self.mode.render_catalog(max_paths=1)

        self.assertIn("truncated: readable_files shown=1 total=3", text)
        bullets = [line for line in text.splitlines() if line.startswith("- ")]
        self.assertEqual(3, len(bullets))  # 2 个入口 + 1 个文件

    def test_file_limit_failure_degrades_to_entry_list(self) -> None:
        plain_temp = tempfile.TemporaryDirectory()
        self.addCleanup(plain_temp.cleanup)
        plain = Path(plain_temp.name)
        for index in range(3):
            plain.joinpath(f"note{index}.txt").write_text("x", encoding="utf-8")
        mode = ReadOnlyMode.open(plain, max_readable_files=2)

        self.assertEqual(
            "scope_file_limit_exceeded",
            self.error_code(mode.readable_paths),
        )
        text = mode.render_catalog()

        self.assertIn("entries:", text)
        self.assertIn("- .", text)
        self.assertIn("scope_file_limit_exceeded", text)
        self.assertNotIn(str(plain), text)


class ExpansionTest(ReadOnlyTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.make_file("app.py")
        self.make_file("docs/billing.md")
        self.make_file("docs/other.md")
        self.mode = ReadOnlyMode.open(self.root)
        self.request = self.mode.request_expansion(
            "docs/billing.md", ScopePathKind.FILE, "inspect billing docs"
        )

    def test_expansion_target_is_unreadable_before_approval(self) -> None:
        self.assertIsNotNone(self.request)
        self.assertEqual(
            "scope_path_not_readable",
            self.error_code(self.mode.check_read, "docs/billing.md"),
        )

    def test_rejection_returns_the_original_instance(self) -> None:
        rejected = self.mode.apply_expansion(
            self.request, _decision(self.request, granted=False)
        )

        self.assertIs(self.mode, rejected)
        self.assertEqual(
            "scope_path_not_readable",
            self.error_code(rejected.check_read, "docs/billing.md"),
        )

    def test_approval_returns_a_new_mode_with_only_the_granted_path(self) -> None:
        approved = self.mode.apply_expansion(
            self.request, _decision(self.request)
        )

        self.assertIsNot(self.mode, approved)
        self.assertEqual(self.mode.root, approved.root)
        self.assertIs(self.mode.selection, approved.selection)
        self.assertEqual("docs/billing.md", approved.check_read("docs/billing.md").value)
        self.assertIn("docs/billing.md", self.readable_values(approved))
        self.assertEqual(
            "scope_path_not_readable",
            self.error_code(approved.check_read, "docs/other.md"),
        )
        self.assertEqual(
            "scope_path_not_readable",
            self.error_code(self.mode.check_read, "docs/billing.md"),
        )

    def test_already_readable_path_needs_no_request(self) -> None:
        self.assertIsNone(
            self.mode.request_expansion("app.py", ScopePathKind.FILE, "already in scope")
        )
        self.assertIs(
            self.mode,
            self.mode.apply_expansion(
                self.request, _decision(self.request, granted=False)
            ),
        )


class NoSideEffectTest(ReadOnlyTestCase):
    def test_plain_folder_never_creates_a_git_directory(self) -> None:
        self.make_file("notes.txt")
        self.make_file("data/readme.md")

        mode = ReadOnlyMode.open(self.root)
        mode.check_read("notes.txt")
        mode.readable_paths()
        mode.render_catalog()

        self.assertFalse((self.root / ".git").exists())
        git_dirs = [
            Path(directory)
            for directory, names, _ in os.walk(self.root)
            if ".git" in names
        ]
        self.assertEqual([], git_dirs)


class RootBindingTest(ReadOnlyTestCase):
    def test_open_binds_the_same_root_in_mode_and_scope(self) -> None:
        self.make_file("app.py")

        mode = ReadOnlyMode.open(self.root)

        self.assertEqual(mode.root, mode.scope.root)

    def test_direct_construction_rejects_a_root_from_another_scope(self) -> None:
        self.make_file("app.py")
        mode = ReadOnlyMode.open(self.root)
        other = tempfile.TemporaryDirectory()
        self.addCleanup(other.cleanup)
        other_root = Path(other.name)
        other_root.joinpath("outside.py").write_text("x", encoding="utf-8")

        with self.assertRaises(ReadOnlyModeError) as caught:
            ReadOnlyMode(other_root, mode.selection, mode.scope)

        self.assertEqual("scope_root_mismatch", caught.exception.code)


class ImmutabilityTest(ReadOnlyTestCase):
    def test_mode_is_frozen_and_slots(self) -> None:
        self.make_file("app.py")
        mode = ReadOnlyMode.open(self.root)

        self.assertTrue(ReadOnlyMode.__dataclass_params__.frozen)
        self.assertFalse(hasattr(mode, "__dict__"))
        with self.assertRaises(dataclasses.FrozenInstanceError):
            mode.root = self.root  # type: ignore[misc]
        with self.assertRaises(dataclasses.FrozenInstanceError):
            mode.scope.entries = ()  # type: ignore[misc]

    def test_tool_and_git_modules_are_not_imported_with_the_mode(self) -> None:
        repository_root = Path(__file__).resolve().parents[1]
        source_root = str(repository_root / "src")
        environment = dict(os.environ)
        existing = environment.get("PYTHONPATH")
        environment["PYTHONPATH"] = (
            source_root if not existing else source_root + os.pathsep + existing
        )
        environment["PYTHONDONTWRITEBYTECODE"] = "1"

        completed = subprocess.run(
            [sys.executable, "-B", "-c", _COLD_IMPORT_PROBE],
            cwd=str(repository_root),
            env=environment,
            shell=False,
            capture_output=True,
            text=True,
        )

        self.assertEqual(
            0,
            completed.returncode,
            msg=f"cold import probe failed: {completed.stderr}",
        )


if __name__ == "__main__":
    unittest.main()
