"""``workspace.entry`` 入口识别测试。"""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from koawa_agent_v2.workspace.entry import (
    EntryDiscoveryError,
    EntryScanLimits,
    discover_entries,
)


def _write(path: Path, text: str = "x = 1\n") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _make_file_link(link: Path, target: Path) -> bool:
    try:
        os.symlink(target, link)
        return True
    except (OSError, NotImplementedError):
        return False


def _make_directory_link(link: Path, target: Path) -> bool:
    try:
        os.symlink(target, link, target_is_directory=True)
        return True
    except (OSError, NotImplementedError):
        pass
    if os.name == "nt":
        completed = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True,
            text=True,
        )
        return completed.returncode == 0
    return False


class EntryDiscoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="entry-")
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name)

    def _root(self, name: str = "repo") -> Path:
        root = self.base / name
        root.mkdir(parents=True, exist_ok=True)
        return root

    def assert_selection(
        self,
        root: Path,
        *,
        business: tuple[str, ...] = (),
        test: tuple[str, ...] = (),
        fallback_all: bool = False,
        truncated: bool = False,
        limits: EntryScanLimits | dict[str, int] | None = None,
    ) -> None:
        selection = discover_entries(root, limits)
        self.assertEqual(business, selection.business)
        self.assertEqual(test, selection.test)
        self.assertEqual(fallback_all, selection.fallback_all)
        self.assertEqual(truncated, selection.truncated)

    def assert_error(self, code: str, callback) -> None:
        with self.assertRaises(EntryDiscoveryError) as caught:
            callback()
        self.assertEqual(code, caught.exception.code)
        self.assertEqual(code, str(caught.exception))
        self.assertNotIn(str(self.base), str(caught.exception))

    def test_identifies_business_and_test_entries_at_root(self) -> None:
        root = self._root()
        _write(root / "app.py")
        _write(root / "tests" / "test_app.py")

        self.assert_selection(root, business=("app.py",), test=("tests",))

    def test_recognises_multiple_modules(self) -> None:
        root = self._root()
        _write(root / "services" / "a" / "main.py")
        _write(root / "services" / "a" / "tests" / "test_a.py")
        _write(root / "services" / "b" / "server.py")
        _write(root / "services" / "b" / "tests" / "unit" / "test_b.py")

        self.assert_selection(
            root,
            business=("services/a/main.py", "services/b/server.py"),
            test=("services/a/tests", "services/b/tests"),
        )

    def test_recognises_test_file_patterns_outside_test_directories(self) -> None:
        root = self._root()
        _write(root / "test_a.py")
        _write(root / "b_test.py")
        _write(root / "conftest.py")

        self.assert_selection(
            root, test=("b_test.py", "conftest.py", "test_a.py")
        )

    def test_business_entry_finds_sibling_test_entry(self) -> None:
        root = self._root()
        _write(root / "pkg" / "main.py")
        _write(root / "pkg" / "tests" / "test_unit.py")

        self.assert_selection(
            root, business=("pkg/main.py",), test=("pkg/tests",)
        )

    def test_test_entry_finds_sibling_business_entry(self) -> None:
        root = self._root()
        _write(root / "tests" / "test_unit.py")
        _write(root / "pkg" / "app.py")

        self.assert_selection(
            root, business=("pkg/app.py",), test=("tests",)
        )

    def test_both_classes_missing_falls_back_to_whole_root(self) -> None:
        root = self._root()
        _write(root / "notes.txt", "notes\n")
        _write(root / "pkg" / "util.py")

        self.assert_selection(root, fallback_all=True)

    def test_files_inside_test_directory_are_not_business_entries(self) -> None:
        root = self._root()
        _write(root / "tests" / "main.py")
        _write(root / "tests" / "conftest.py")

        self.assert_selection(root, test=("tests",))

    def test_selected_subdirectory_does_not_escape_root(self) -> None:
        project = self._root("project")
        _write(project / "app.py")
        _write(project / "tests" / "test_app.py")
        sub = project / "sub"
        _write(sub / "notes.txt", "notes\n")

        self.assert_selection(sub, fallback_all=True)

        _write(sub / "main.py")
        self.assert_selection(sub, business=("main.py",))

    def test_symlinked_file_is_skipped(self) -> None:
        root = self._root()
        outside = self.base / "outside"
        _write(outside / "main.py")
        _write(root / "app.py")
        if not _make_file_link(root / "main.py", outside / "main.py"):
            self.skipTest("file symlinks are unavailable")

        self.assert_selection(root, business=("app.py",))

    def test_junction_directory_is_skipped(self) -> None:
        root = self._root()
        outside = self.base / "outside"
        _write(outside / "main.py")
        _write(root / "app.py")
        if not _make_directory_link(root / "vendor", outside):
            self.skipTest("directory links are unavailable")

        self.assert_selection(root, business=("app.py",))

    def test_excluded_directories_are_skipped(self) -> None:
        root = self._root()
        _write(root / "app.py")
        _write(root / "node_modules" / "main.py")
        _write(root / ".git" / "tests" / "test_x.py")
        _write(root / "__pycache__" / "server.py")

        self.assert_selection(root, business=("app.py",))

    def test_limits_are_deterministic_and_mark_truncation(self) -> None:
        root = self._root()
        for name in ("main.py", "app.py", "server.py", "cli.py"):
            _write(root / name)

        limits = EntryScanLimits(max_entries=2)
        first = discover_entries(root, limits)
        second = discover_entries(root, limits)
        self.assertTrue(first.truncated)
        self.assertEqual(("app.py", "cli.py"), first.business)
        self.assertEqual(first, second)

        nested = self._root("nested")
        _write(nested / "pkg" / "main.py")
        self.assert_selection(
            nested, fallback_all=True, truncated=True, limits={"max_depth": 0}
        )

    def test_invalid_limits_are_rejected(self) -> None:
        root = self._root()
        for limits in (
            {"max_depth": -1},
            {"max_entries": 0},
            {"max_depth": True},
            {"unknown": 1},
            EntryScanLimits(max_depth=-1),
            [],
        ):
            with self.subTest(limits=limits):
                self.assert_error(
                    "entry_limits_invalid",
                    lambda limits=limits: discover_entries(root, limits),
                )

    def test_root_errors_are_stable_and_do_not_echo_paths(self) -> None:
        self.assert_error(
            "entry_root_missing", lambda: discover_entries(self.base / "missing")
        )
        self.assert_error("entry_root_invalid", lambda: discover_entries(""))

        file_root = self.base / "file.txt"
        _write(file_root)
        self.assert_error(
            "entry_root_not_directory", lambda: discover_entries(file_root)
        )

        root = self._root()
        link = self.base / "root-link"
        if not _make_directory_link(link, root):
            self.skipTest("directory links are unavailable")
        self.assert_error("entry_root_symlink", lambda: discover_entries(link))

    def test_invalid_error_code_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            EntryDiscoveryError("Not A Code")

    def test_source_root_fallback_requires_python(self) -> None:
        root = self._root()
        _write(root / "src" / "pkg" / "module.py")
        _write(root / "tests" / "test_x.py")
        self.assert_selection(root, business=("src",), test=("tests",))

        other = self._root("other")
        _write(other / "src" / "readme.md", "docs\n")
        _write(other / "tests" / "test_x.py")
        self.assert_selection(other, test=("tests",))

    def test_root_named_tests_is_a_single_test_entry(self) -> None:
        root = self._root("tests")
        _write(root / "app.py")
        _write(root / "test_x.py")

        self.assert_selection(root, test=(".",))

    def test_root_named_source_directory_uses_dot(self) -> None:
        root = self._root("app")
        _write(root / "pkg" / "module.py")

        self.assert_selection(root, business=(".",))

    def test_paths_are_sorted_posix_and_relative(self) -> None:
        root = self._root()
        _write(root / "z" / "main.py")
        _write(root / "a" / "main.py")
        (root / "b" / "tests").mkdir(parents=True)
        (root / "a" / "tests").mkdir()

        selection = discover_entries(root)
        self.assertEqual(("a/main.py", "z/main.py"), selection.business)
        self.assertEqual(("a/tests", "b/tests"), selection.test)
        for path in selection.business + selection.test:
            self.assertNotIn("\\", path)
            self.assertFalse(os.path.isabs(path))


if __name__ == "__main__":
    unittest.main()
