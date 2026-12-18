"""ReadScope 读取范围模型验收：入口并集、扩围、排除项与稳定错误码。"""

from __future__ import annotations

import dataclasses
import json
import os
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

from koawa_agent_v2.approval_decision import (
    ApprovalDecision,
    ApprovalSubjectKind,
)
from koawa_agent_v2.workspace.scope import (
    ReadScope,
    ScopeError,
    ScopeExpansionRequest,
    ScopePath,
    ScopePathKind,
)

FILE = ScopePathKind.FILE
DIRECTORY = ScopePathKind.DIRECTORY


def _decision(request, *, granted: bool = True) -> ApprovalDecision:
    """Typed decision for pure-model tests; production records come from D9."""

    return ApprovalDecision(
        ApprovalSubjectKind.READ_EXPANSION,
        uuid4(),
        uuid4(),
        1,
        granted,
        request.as_dict(),
    )


class ScopeTestCase(unittest.TestCase):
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

    def make_dir(self, relative: str) -> Path:
        path = self.root.joinpath(*relative.split("/"))
        path.mkdir(parents=True, exist_ok=True)
        return path

    def error_code(self, action, *args, **kwargs) -> str:
        with self.assertRaises(ScopeError) as caught:
            action(*args, **kwargs)
        return caught.exception.code

    def make_symlink(self, target: Path, link: Path) -> None:
        try:
            os.symlink(target, link, target_is_directory=target.is_dir())
        except (OSError, NotImplementedError):
            self.skipTest("symlink creation is not supported on this host")


class RootBindingTest(ScopeTestCase):
    def test_missing_root_is_rejected(self) -> None:
        self.assertEqual(
            "scope_root_not_found",
            self.error_code(ReadScope, self.root / "missing-root"),
        )

    def test_file_root_is_rejected(self) -> None:
        plain = self.make_file("plain.txt")
        self.assertEqual(
            "scope_root_not_directory", self.error_code(ReadScope, plain)
        )

    def test_bad_root_types_are_rejected(self) -> None:
        for value in (None, "", b"bytes", 42):
            with self.subTest(value=value):
                self.assertEqual(
                    "invalid_scope_root", self.error_code(ReadScope, value)
                )

    def test_root_may_be_a_resolved_symlink(self) -> None:
        self.make_file("a.txt")
        link = self.root.parent / f"{self.root.name}-root-link"
        self.make_symlink(self.root, link)
        try:
            scope = ReadScope(link, ["a.txt"])
            self.assertTrue(scope.contains("a.txt"))
        finally:
            for remove in (link.unlink, link.rmdir):
                try:
                    remove()
                    break
                except OSError:
                    continue

    def test_error_does_not_echo_host_path(self) -> None:
        missing = self.root / "no-such-root"
        with self.assertRaises(ScopeError) as caught:
            ReadScope(missing)
        error = caught.exception
        self.assertEqual("scope_root_not_found", error.code)
        self.assertEqual(error.code, str(error))
        self.assertNotIn(str(missing), str(error))
        self.assertTrue(
            all(c in "abcdefghijklmnopqrstuvwxyz0123456789_" for c in error.code)
        )


class ScopePathTest(unittest.TestCase):
    def test_paths_are_normalized_to_posix(self) -> None:
        self.assertEqual("src/a.py", ScopePath("./src//a.py").value)
        self.assertEqual("src/a.py", ScopePath("src\\a.py").value)
        self.assertEqual("a/b", ScopePath("a/./b/").value)
        self.assertEqual(".", ScopePath("./.").value)
        self.assertEqual((), ScopePath(".").parts)
        self.assertEqual(("src", "a.py"), ScopePath("src/a.py").parts)

    def test_invalid_relative_paths_are_rejected(self) -> None:
        invalid = (
            "", "/etc/passwd", "\\etc\\passwd", "C:\\x", "c:x",
            "//server/share", "..", "../x", "a/../../x", "a\\..\\b",
            "a\x00b", "a/b:c", "a/b.", "a/b ",
            "CON", "nul", "aux.txt", "nested/CON", "COM1.log", "LPT².txt",
            "a" * 256, "a/" * 300,
        )
        for value in invalid:
            with self.subTest(value=value):
                with self.assertRaises(ScopeError) as caught:
                    ScopePath(value)
                self.assertEqual("invalid_scope_path", caught.exception.code)

    def test_non_string_path_is_rejected(self) -> None:
        with self.assertRaises(ScopeError) as caught:
            ScopePath(None)  # type: ignore[arg-type]
        self.assertEqual("invalid_scope_path", caught.exception.code)

    def test_scope_path_is_frozen_and_hashable(self) -> None:
        first, second = ScopePath("a/b"), ScopePath("./a/b")
        self.assertEqual(first, second)
        self.assertEqual(1, len({first, second}))
        with self.assertRaises(dataclasses.FrozenInstanceError):
            first.value = "other"  # type: ignore[misc]


class ConstructionTest(ScopeTestCase):
    def test_initial_entries_form_a_union(self) -> None:
        self.make_file("src/app.py")
        self.make_file("src/util.py")
        self.make_file("tests/test_app.py")
        self.make_file("README.md")
        scope = ReadScope(self.root, ["src", "tests"])
        self.assertEqual((ScopePath("src"), ScopePath("tests")), scope.entries)
        self.assertTrue(scope.contains("src"))
        self.assertTrue(scope.contains("src/app.py"))
        self.assertTrue(scope.contains("tests/test_app.py"))
        self.assertFalse(scope.contains("README.md"))
        self.assertEqual(ScopePath("src/app.py"), scope.check("src/app.py"))

    def test_single_string_entry_and_duplicates(self) -> None:
        self.make_file("src/app.py")
        scope = ReadScope(self.root, "src")
        self.assertEqual((ScopePath("src"),), scope.entries)
        scope = ReadScope(self.root, ["src", "./src/", "src"])
        self.assertEqual((ScopePath("src"),), scope.entries)

    def test_ancestors_of_a_file_entry_are_not_readable(self) -> None:
        self.make_file("pkg/module.py")
        self.make_file("pkg/other.py")
        scope = ReadScope(self.root, ["pkg/module.py"])
        self.assertTrue(scope.contains("pkg/module.py"))
        self.assertFalse(scope.contains("pkg"))
        self.assertFalse(scope.contains("pkg/other.py"))

    def test_root_entry_covers_the_whole_selected_directory(self) -> None:
        self.make_file("ok.txt")
        self.make_file("nested/deep.txt")
        self.make_file(".env")
        scope = ReadScope(self.root, ["."])
        self.assertEqual(
            (ScopePath("nested/deep.txt"), ScopePath("ok.txt")),
            scope.readable_files(),
        )

    def test_excluded_initial_entries_fail_closed(self) -> None:
        self.make_dir(".git")
        self.make_dir("venv")
        self.make_dir("db")
        self.make_file(".env")
        self.make_file("app.db")
        for entry in (".git", "venv", "db", ".env", "app.db"):
            with self.subTest(entry=entry):
                self.assertEqual(
                    "scope_entry_excluded",
                    self.error_code(ReadScope, self.root, [entry]),
                )

    def test_entry_container_must_be_iterable(self) -> None:
        self.assertEqual(
            "invalid_scope_entry", self.error_code(ReadScope, self.root, 42)
        )

    def test_contains_is_a_quiet_boolean_query(self) -> None:
        self.make_file("src/app.py")
        scope = ReadScope(self.root, ["src"])
        for value in (
            "src/missing.py", "src/../escape", "/etc/passwd", ".git/config",
            "src/CON", "NUL",
        ):
            with self.subTest(value=value):
                self.assertFalse(scope.contains(value))

    def test_exclusion_matching_is_case_folded(self) -> None:
        self.make_file(".GIT/config")
        self.make_file("App.DB")
        self.make_file(".Env.Local")
        self.make_file("ok.txt")
        scope = ReadScope(self.root, ["."])
        for relative in (".GIT/config", "App.DB", ".Env.Local"):
            with self.subTest(relative=relative):
                self.assertFalse(scope.contains(relative))
        self.assertEqual((ScopePath("ok.txt"),), scope.readable_files())

    def test_all_exclusion_families_filter_children(self) -> None:
        for relative in (
            ".git/config", ".hg/state", ".svn/entries",
            ".venv/pyvenv.cfg", "venv/x", "env/x", "virtualenv/x",
            ".env", ".env.local", "settings.env", ".envrc",
            "app.db", "app.sqlite", "app.sqlite3", "app.sqlite3-wal",
            "app.db3", "app.mdb", "app.accdb", "app.db-wal", "app.db-shm",
            "app.db-journal", "db/x", "database/x", "databases/x",
            ".db/x", ".database/x",
        ):
            self.make_file(relative)
        self.make_file("ok.txt")
        scope = ReadScope(self.root, ["."])
        for relative in (
            ".git/config", ".hg/state", ".svn/entries",
            ".venv/pyvenv.cfg", "venv/x", "env/x", "virtualenv/x",
            ".env", ".env.local", "settings.env", ".envrc",
            "app.db", "app.sqlite3-wal", "db", "db/x", "database/x",
            ".database/x",
        ):
            with self.subTest(relative=relative):
                self.assertFalse(scope.contains(relative))
        self.assertEqual((ScopePath("ok.txt"),), scope.readable_files())


class ExpansionTest(ScopeTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.make_file("src/app.py")
        self.make_file("docs/billing.md")
        self.scope = ReadScope(self.root, ["src"])

    def test_denied_expansion_returns_the_original_scope(self) -> None:
        request = self.scope.request_expansion(
            "docs/billing.md", FILE, "  核对计费说明  "
        )
        self.assertIsNotNone(request)
        self.assertEqual(ScopePath("docs/billing.md"), request.path)
        self.assertEqual(FILE, request.kind)
        self.assertEqual("核对计费说明", request.purpose)
        json.dumps(request.as_dict(), ensure_ascii=False)
        self.assertEqual(
            {"path": "docs/billing.md", "kind": "file", "purpose": "核对计费说明"},
            request.as_dict(),
        )
        denied = self.scope.apply_expansion(
            request, _decision(request, granted=False)
        )
        self.assertIs(self.scope, denied)
        self.assertEqual(self.scope, denied)
        self.assertEqual(self.scope.entries, denied.entries)
        self.assertEqual(self.scope.approved, denied.approved)
        self.assertFalse(denied.contains("docs/billing.md"))
        self.assertFalse(self.scope.contains("docs/billing.md"))

    def test_approved_file_extends_the_scope(self) -> None:
        request = self.scope.request_expansion(
            "docs/billing.md", FILE, "核对计费说明"
        )
        approved = self.scope.apply_expansion(request, _decision(request))
        self.assertIsNot(self.scope, approved)
        self.assertEqual(self.scope.entries, approved.entries)
        self.assertEqual((request,), approved.approved)
        self.assertTrue(approved.contains("docs/billing.md"))
        self.assertEqual(ScopePath("docs/billing.md"), approved.check("docs/billing.md"))
        self.assertIn(ScopePath("docs/billing.md"), approved.readable_files())

    def test_already_readable_path_needs_no_request(self) -> None:
        self.assertIsNone(self.scope.request_expansion("src/app.py", FILE, "x"))
        self.assertIsNone(self.scope.request_expansion("src", DIRECTORY, "x"))

    def test_unrequestable_paths_raise_stable_codes(self) -> None:
        self.make_file("docs/.env")
        self.make_file("docs/notes.txt")
        cases = (
            ("docs/.env", FILE, "x", "scope_path_excluded"),
            ("docs/missing.md", FILE, "x", "scope_path_not_found"),
            ("docs/notes.txt", DIRECTORY, "x", "scope_path_kind_mismatch"),
            ("/absolute.txt", FILE, "x", "invalid_scope_path"),
            ("../outside.txt", FILE, "x", "invalid_scope_path"),
            ("docs/notes.txt", "socket", "x", "invalid_scope_kind"),
            ("docs/notes.txt", FILE, "   ", "invalid_scope_purpose"),
            ("docs/notes.txt", FILE, "a\nb", "invalid_scope_purpose"),
        )
        for path, kind, purpose, code in cases:
            with self.subTest(path=path, kind=kind):
                self.assertEqual(
                    code,
                    self.error_code(self.scope.request_expansion, path, kind, purpose),
                )

    def test_apply_requires_a_request_and_a_durable_decision(self) -> None:
        request = self.scope.request_expansion("docs/billing.md", FILE, "x")
        self.assertEqual(
            "invalid_scope_request",
            self.error_code(
                self.scope.apply_expansion, "docs/billing.md", _decision(request)
            ),
        )
        self.assertEqual(
            "invalid_scope_approval",
            self.error_code(self.scope.apply_expansion, request, "yes"),
        )
        self.assertEqual(
            "invalid_scope_approval",
            self.error_code(self.scope.apply_expansion, request, 1),
        )

    def test_approved_parent_keeps_directory_and_filters_children(self) -> None:
        for relative in (
            "docs/guide.md", "docs/.env", "docs/.git/config",
            "docs/db/app.sqlite", "docs/venv/x", "docs/settings.env",
        ):
            self.make_file(relative)
        request = self.scope.request_expansion("docs", DIRECTORY, "阅读文档")
        approved = self.scope.apply_expansion(request, _decision(request))
        self.assertTrue(approved.contains("docs"))
        self.assertTrue(approved.contains("docs/guide.md"))
        for relative in (
            "docs/.env", "docs/.git/config", "docs/db", "docs/db/app.sqlite",
            "docs/venv", "docs/settings.env",
        ):
            with self.subTest(relative=relative):
                self.assertFalse(approved.contains(relative))
        self.assertEqual(
            (
                ScopePath("docs/billing.md"),
                ScopePath("docs/guide.md"),
                ScopePath("src/app.py"),
            ),
            approved.readable_files(),
        )

    def test_parent_approval_converges_with_existing_child(self) -> None:
        self.make_file("docs/guide.md")
        self.make_file("docs/other.md")
        scope = ReadScope(self.root, ["docs/guide.md"])
        request = scope.request_expansion("docs", DIRECTORY, "阅读整个目录")
        approved = scope.apply_expansion(request, _decision(request))
        self.assertEqual((ScopePath("docs/guide.md"),), approved.entries)
        self.assertEqual(
            (
                ScopePath("docs/billing.md"),
                ScopePath("docs/guide.md"),
                ScopePath("docs/other.md"),
            ),
            approved.readable_files(),
        )
        self.assertEqual(
            approved, approved.apply_expansion(request, _decision(request))
        )

    def test_approval_revalidates_a_changed_target(self) -> None:
        request = self.scope.request_expansion("docs/billing.md", FILE, "x")
        (self.root / "docs" / "billing.md").unlink()
        self.assertEqual(
            "scope_path_not_found",
            self.error_code(self.scope.apply_expansion, request, _decision(request)),
        )

    def test_approval_rejects_a_changed_target_kind(self) -> None:
        request = self.scope.request_expansion("docs/billing.md", FILE, "x")
        target = self.root / "docs" / "billing.md"
        target.unlink()
        target.mkdir()
        self.assertEqual(
            "scope_path_kind_mismatch",
            self.error_code(self.scope.apply_expansion, request, _decision(request)),
        )

    def test_approval_rejects_a_target_replaced_by_link(self) -> None:
        request = self.scope.request_expansion("docs/billing.md", FILE, "x")
        target = self.root / "docs" / "billing.md"
        target.unlink()
        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        secret = Path(outside.name) / "secret.txt"
        secret.write_text("secret", encoding="utf-8")
        self.make_symlink(secret, target)
        self.assertEqual(
            "scope_path_link_forbidden",
            self.error_code(self.scope.apply_expansion, request, _decision(request)),
        )

    def test_request_construction_is_strict(self) -> None:
        with self.assertRaises(ScopeError) as caught:
            ScopeExpansionRequest("docs/billing.md", FILE, "x")  # type: ignore[arg-type]
        self.assertEqual("invalid_scope_request", caught.exception.code)
        request = ScopeExpansionRequest(ScopePath("docs/billing.md"), "file", "x")
        self.assertEqual(FILE, request.kind)


class ReadableFilesTest(ScopeTestCase):
    def test_files_are_sorted_deduplicated_and_bounded(self) -> None:
        self.make_file("b.txt")
        self.make_file("a.txt")
        self.make_file("nested/c.txt")
        scope = ReadScope(self.root, [".", "a.txt", "nested"])
        self.assertEqual(
            (ScopePath("a.txt"), ScopePath("b.txt"), ScopePath("nested/c.txt")),
            scope.readable_files(),
        )
        self.assertEqual(
            "scope_file_limit_exceeded",
            self.error_code(scope.readable_files, limit=2),
        )
        for bad in (0, -1, True, "3"):
            with self.subTest(limit=bad):
                self.assertEqual(
                    "invalid_scope_limit",
                    self.error_code(scope.readable_files, limit=bad),
                )

    def test_constructor_limit_is_validated(self) -> None:
        for bad in (0, -1, True, 100_001):
            with self.subTest(limit=bad):
                self.assertEqual(
                    "invalid_scope_limit",
                    self.error_code(ReadScope, self.root, max_readable_files=bad),
                )
        self.make_file("one.txt")
        self.make_file("two.txt")
        scope = ReadScope(self.root, ["."], max_readable_files=1)
        self.assertEqual(
            "scope_file_limit_exceeded", self.error_code(scope.readable_files)
        )


class SymlinkTest(ScopeTestCase):
    def test_symlink_entry_is_rejected(self) -> None:
        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        target = Path(outside.name) / "secret.txt"
        target.write_text("secret", encoding="utf-8")
        link = self.root / "link.txt"
        self.make_symlink(target, link)
        self.assertEqual(
            "scope_path_link_forbidden",
            self.error_code(ReadScope, self.root, ["link.txt"]),
        )

    def test_symlink_children_are_not_followed_or_readable(self) -> None:
        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        target = Path(outside.name) / "secret.txt"
        target.write_text("secret", encoding="utf-8")
        self.make_file("src/real.txt")
        link = self.root / "src" / "link.txt"
        self.make_symlink(target, link)
        scope = ReadScope(self.root, ["src"])
        self.assertFalse(scope.contains("src/link.txt"))
        self.assertEqual((ScopePath("src/real.txt"),), scope.readable_files())


class ImmutabilityTest(ScopeTestCase):
    def test_models_are_frozen_slots_dataclasses(self) -> None:
        self.make_file("src/app.py")
        scope = ReadScope(self.root, ["src"])
        request = ScopeExpansionRequest(ScopePath("docs/x.md"), FILE, "x")
        values = (ScopePath("."), request, scope)
        for value in values:
            with self.subTest(value=type(value).__name__):
                self.assertTrue(dataclasses.is_dataclass(value))
                self.assertTrue(value.__dataclass_params__.frozen)
                self.assertTrue(hasattr(type(value), "__slots__"))
        with self.assertRaises(dataclasses.FrozenInstanceError):
            request.purpose = "other"  # type: ignore[misc]
        with self.assertRaises(dataclasses.FrozenInstanceError):
            scope.entries = ()  # type: ignore[misc]
        with self.assertRaises(dataclasses.FrozenInstanceError):
            scope.approved = ()  # type: ignore[misc]

    def test_invalid_error_code_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            ScopeError("Not A Code")


if __name__ == "__main__":
    unittest.main()
