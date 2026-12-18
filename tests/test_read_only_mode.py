"""read_only 模式验收：单工具 catalog、范围读取与 Git 摘要降级。

这是 lane 的命名验收模块：用真实的 ``ReadOnlyMode`` 打开普通文件夹与已有 Git
工作树，确认模型只拿到 ``read_file``、范围外路径被拒绝、Git 摘要失败时标
``unknown`` 且普通文件夹不产生 ``.git``。
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from koawa_agent_v2.execution.loop import ToolExecutionContext
from koawa_agent_v2.model.protocol import ModelCallRef, ToolCallItem
from koawa_agent_v2.runtime.modes import ReadOnlyMode, ReadOnlyModeError

GIT = shutil.which("git")
NOW = datetime(2026, 11, 21, 12, 0, 0, tzinfo=timezone.utc)


def _context() -> ToolExecutionContext:
    model_turn_id = uuid4()
    return ToolExecutionContext(
        run_id=uuid4(),
        model_turn_id=model_turn_id,
        model_round=1,
        call_ref=ModelCallRef(model_turn_id, "call-1"),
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
    registry,
    name: str,
    arguments: dict[str, object],
) -> tuple[object, dict[str, object]]:
    result = registry.execute(_call(name, arguments), context=_context())
    return result, json.loads(result.content)


def _read_arguments(path: str) -> dict[str, object]:
    return {"path": path, "start_line": 1, "max_lines": 20}


class ReadOnlyModeTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.root = Path(self._temp.name)

    def tearDown(self) -> None:
        self._temp.cleanup()

    def make_file(self, base: Path, relative: str, data: str = "x") -> Path:
        path = base.joinpath(*relative.split("/"))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(data, encoding="utf-8", newline="\n")
        return path


class ToolCatalogAcceptanceTest(ReadOnlyModeTestCase):
    def test_registry_exposes_only_read_file_and_reads_in_scope(self) -> None:
        self.make_file(self.root, "app.py", "print('ok')\n")
        self.make_file(self.root, "tests/test_app.py", "def test(): pass\n")

        mode = ReadOnlyMode.open(self.root)
        registry = mode.build_tool_registry()
        try:
            self.assertEqual(
                ("read_file",),
                tuple(definition.name for definition in registry.definitions()),
            )

            result, document = _execute(
                registry, "read_file", _read_arguments("app.py")
            )
            self.assertIs(False, result.is_error)
            self.assertEqual("print('ok')", document["content"])

            tests_result, tests_document = _execute(
                registry, "read_file", _read_arguments("tests/test_app.py")
            )
            self.assertIs(False, tests_result.is_error)
            self.assertEqual("def test(): pass", tests_document["content"])
        finally:
            registry.close()

    def test_scope_outside_and_excluded_paths_are_rejected(self) -> None:
        self.make_file(self.root, "app.py", "print('ok')\n")
        self.make_file(self.root, "docs/notes.md", "notes\n")
        self.make_file(self.root, ".env", "SECRET=1\n")

        mode = ReadOnlyMode.open(self.root)
        with self.assertRaises(ReadOnlyModeError) as caught:
            mode.check_read("docs/notes.md")
        self.assertEqual("scope_path_not_readable", caught.exception.code)

        registry = mode.build_tool_registry()
        try:
            for path, code in (
                ("docs/notes.md", "scope_path_not_readable"),
                (".env", "scope_path_excluded"),
                ("app.sqlite3", "scope_path_excluded"),
                (".git/config", "scope_path_excluded"),
            ):
                with self.subTest(path=path):
                    result, document = _execute(
                        registry, "read_file", _read_arguments(path)
                    )
                    self.assertIs(True, result.is_error)
                    self.assertEqual(code, document["error"]["code"])
                    self.assertNotIn(str(self.root), result.content)
        finally:
            registry.close()


class PlainFolderGitStatusTest(ReadOnlyModeTestCase):
    def test_plain_folder_status_is_unknown_and_creates_no_dot_git(self) -> None:
        self.make_file(self.root, "app.py", "print('ok')\n")
        self.make_file(self.root, "tests/test_app.py", "def test(): pass\n")

        mode = ReadOnlyMode.open(self.root)
        self.assertFalse((self.root / ".git").exists())

        summary = mode.collect_git_status(now=NOW)

        self.assertEqual("unknown", summary.status)
        self.assertEqual("git_status_unknown", summary.reason)
        self.assertEqual("2026-11-21T12:00:00Z", summary.captured_at)
        self.assertEqual((), summary.entries)
        self.assertIn("continue without git status", summary.render())
        self.assertFalse((self.root / ".git").exists())


@unittest.skipIf(GIT is None, "git is not installed")
class ExistingWorktreeGitStatusTest(ReadOnlyModeTestCase):
    def git(self, *args: str, cwd: Path) -> None:
        completed = subprocess.run(
            [
                str(GIT),
                "-c", "core.autocrlf=false",
                "-c", "user.email=test@example.com",
                "-c", "user.name=Test",
                *args,
            ],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        self.assertEqual(0, completed.returncode, completed.stderr)

    def test_summary_only_contains_changes_inside_the_selected_root(self) -> None:
        repo = self.root / "repo"
        repo.mkdir()
        self.make_file(repo, "pkg/app.py", "app\n")
        self.make_file(repo, "pkg/tests/test_app.py", "test\n")
        self.make_file(repo, "outside.py", "outside\n")
        self.git("init", "-q", ".", cwd=repo)
        self.git("add", "-A", cwd=repo)
        self.git("commit", "-qm", "init", cwd=repo)

        workspace = repo / "pkg"
        mode = ReadOnlyMode.open(workspace)
        self.assertEqual(
            ("app.py", "tests"),
            tuple(entry.value for entry in mode.scope.entries),
        )

        self.make_file(workspace, "app.py", "app changed\n")
        self.make_file(workspace, "tests/test_app.py", "test changed\n")
        self.make_file(workspace, "tests/new.py", "new\n")
        self.make_file(workspace, "secret.sqlite3", "db\n")
        self.make_file(workspace, ".env", "SECRET=1\n")
        self.make_file(repo, "outside.py", "outside changed\n")
        self.make_file(repo, "outside_new.py", "outside new\n")

        summary = mode.collect_git_status(now=NOW)

        self.assertEqual("available", summary.status)
        self.assertEqual("2026-11-21T12:00:00Z", summary.captured_at)
        paths = {entry.path for entry in summary.entries}
        self.assertEqual({"app.py", "tests/new.py", "tests/test_app.py"}, paths)
        self.assertNotIn("outside.py", paths)
        self.assertNotIn("outside_new.py", paths)
        self.assertFalse(any(path.startswith("pkg/") for path in paths))
        rendered = summary.render()
        for hidden in ("outside.py", "outside_new.py", ".env", "secret.sqlite3"):
            self.assertNotIn(hidden, rendered)
        self.assertNotIn(str(repo), rendered)


if __name__ == "__main__":
    unittest.main()
