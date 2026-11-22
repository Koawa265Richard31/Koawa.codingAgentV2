"""只读 Git 状态采集验收：固定参数、前缀裁剪、范围过滤与 unknown 降级。"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from koawa_agent_v2.approval_decision import (
    ApprovalDecision,
    ApprovalSubjectKind,
)
from koawa_agent_v2.runtime.modes import git_status as git_status_module
from koawa_agent_v2.runtime.modes.git_status import (
    GitStatusEntry,
    GitStatusLimits,
    GitStatusSummary,
    collect_git_status,
)
from koawa_agent_v2.workspace.scope import ReadScope, ScopePathKind

FILE = ScopePathKind.FILE
GIT = shutil.which("git")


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


@dataclass
class FakeResult:
    """``verification.runner`` 结果的测试替身（字段结构与私有类型一致）。"""

    exit_code: int | None = 0
    timed_out: bool = False
    start_failed: bool = False
    stdout: bytes = b""
    stderr: bytes = b""
    stdout_bytes: int | None = None
    stderr_bytes: int = 0
    duration_ms: int = 0

    def __post_init__(self) -> None:
        if self.stdout_bytes is None:
            self.stdout_bytes = len(self.stdout)


@dataclass
class FakeCall:
    cwd: str
    argv: tuple[str, ...]
    kwargs: dict[str, object]


class FakeRunner:
    """按调用顺序返回预置结果，并记录 cwd/argv/关键字参数。"""

    def __init__(self, responses: list[FakeResult]) -> None:
        self._responses = list(responses)
        self.calls: list[FakeCall] = []

    def __call__(self, cwd, argv, **kwargs) -> FakeResult:
        self.calls.append(FakeCall(str(cwd), tuple(argv), dict(kwargs)))
        if not self._responses:
            raise AssertionError("unexpected extra git invocation")
        return self._responses.pop(0)


def ok(stdout: bytes = b"") -> FakeResult:
    return FakeResult(stdout=stdout)


class GitStatusTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.root = Path(self._temp.name)

    def tearDown(self) -> None:
        self._temp.cleanup()

    def make_file(self, relative: str, data: str = "x") -> Path:
        path = self.root.joinpath(*relative.split("/"))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(data, encoding="utf-8", newline="\n")
        return path

    def make_dir(self, relative: str) -> Path:
        path = self.root.joinpath(*relative.split("/"))
        path.mkdir(parents=True, exist_ok=True)
        return path

    def root_scope(self) -> ReadScope:
        return ReadScope(self.root, ["."])

    def collect(
        self,
        responses: list[FakeResult],
        *,
        scope: ReadScope | None = None,
        now: datetime | None = None,
        limits: GitStatusLimits | None = None,
    ) -> tuple[GitStatusSummary, FakeRunner]:
        runner = FakeRunner(responses)
        with mock.patch.object(
            git_status_module, "run_bounded_process", runner
        ), mock.patch.object(
            git_status_module.shutil, "which", return_value="git"
        ):
            summary = collect_git_status(
                self.root, scope or self.root_scope(), now=now, limits=limits
            )
        return summary, runner

    def status_responses(self, status: bytes, prefix: bytes = b"") -> list[FakeResult]:
        return [ok(b"true\n"), ok(prefix + b"\n"), ok(status)]


class FixedArgumentsTest(GitStatusTestCase):
    def test_argv_pins_read_only_flags_and_environment(self) -> None:
        self.make_file("src/a.py")
        summary, runner = self.collect(
            self.status_responses(b" M pkg/src/a.py\x00", b"pkg/"),
            scope=ReadScope(self.root, ["src"]),
        )

        self.assertEqual("available", summary.status)
        self.assertEqual(("src/a.py",), tuple(entry.path for entry in summary.entries))
        self.assertEqual(3, len(runner.calls))

        preflight = runner.calls[0].argv
        self.assertIn("--no-optional-locks", preflight)
        self.assertIn("rev-parse", preflight)
        self.assertIn("--is-inside-work-tree", preflight)
        self.assertEqual("--show-prefix", runner.calls[1].argv[-1])
        self.assertEqual("rev-parse", runner.calls[1].argv[-2])
        self.assertEqual(str(self.root), runner.calls[1].argv[-3])

        status_call = runner.calls[2]
        argv = status_call.argv
        for flag in (
            "--no-optional-locks",
            "status",
            "--porcelain=v1",
            "-z",
            "--untracked-files=all",
            "--ignore-submodules=all",
            "--",
            ".",
        ):
            with self.subTest(flag=flag):
                self.assertIn(flag, argv)
        for forbidden in ("init", "add", "commit", "checkout", "reset", "stash", "clean"):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, argv)

        self.assertEqual(str(self.root), status_call.cwd)
        environment = status_call.kwargs["environment"]
        self.assertEqual("0", environment["GIT_OPTIONAL_LOCKS"])
        self.assertEqual("1", environment["GIT_CONFIG_NOSYSTEM"])
        self.assertEqual(os.devnull, environment["GIT_CONFIG_GLOBAL"])
        self.assertEqual(os.devnull, environment["GIT_CONFIG_SYSTEM"])
        self.assertEqual("", environment["GIT_EXTERNAL_DIFF"])
        self.assertEqual("cat", environment["GIT_PAGER"])
        self.assertEqual("0", environment["GIT_TERMINAL_PROMPT"])

    def test_root_level_repo_strips_nothing(self) -> None:
        self.make_file("a.py")
        summary, runner = self.collect(self.status_responses(b" M a.py\x00"))
        self.assertEqual("available", summary.status)
        self.assertEqual(("a.py",), tuple(entry.path for entry in summary.entries))
        self.assertEqual("--show-prefix", runner.calls[1].argv[-1])


class RootBindingTest(GitStatusTestCase):
    def test_scope_for_another_root_yields_unknown_without_git_calls(self) -> None:
        other = tempfile.TemporaryDirectory()
        self.addCleanup(other.cleanup)
        other_root = Path(other.name)
        other_root.joinpath("outside.py").write_text("x", encoding="utf-8")

        summary, runner = self.collect([], scope=ReadScope(other_root, ["."]))

        self.assertEqual("unknown", summary.status)
        self.assertEqual("git_status_unknown", summary.reason)
        self.assertEqual([], runner.calls)


class ParsingTest(GitStatusTestCase):
    def test_show_prefix_is_stripped_from_paths(self) -> None:
        self.make_file("sub/a.txt")
        summary, _ = self.collect(
            self.status_responses(b" M pkg/sub/a.txt\x00", b"pkg/")
        )
        self.assertEqual("sub/a.txt", summary.entries[0].path)

    def test_rename_consumes_old_path(self) -> None:
        self.make_file("old.txt")
        self.make_file("new.txt")
        summary, _ = self.collect(
            self.status_responses(b"R  pkg/new.txt\x00pkg/old.txt\x00", b"pkg/")
        )
        entry = summary.entries[0]
        self.assertEqual("R ", entry.status)
        self.assertEqual("new.txt", entry.path)
        self.assertEqual("old.txt", entry.old_path)

    def test_rename_keeps_old_path_only_when_both_sides_are_readable(self) -> None:
        self.make_file("src/new.py")
        self.make_file("outside.py")
        summary, _ = self.collect(
            self.status_responses(
                b"R  pkg/src/new.py\x00pkg/outside.py\x00", b"pkg/"
            ),
            scope=ReadScope(self.root, ["src"]),
        )
        entry = summary.entries[0]
        self.assertEqual("src/new.py", entry.path)
        self.assertIsNone(entry.old_path)

    def test_rename_from_readable_to_outside_reports_old_path_as_deleted(self) -> None:
        self.make_file("src/old.py")
        self.make_file("outside.py")
        summary, _ = self.collect(
            self.status_responses(
                b"R  pkg/outside.py\x00pkg/src/old.py\x00", b"pkg/"
            ),
            scope=ReadScope(self.root, ["src"]),
        )
        entry = summary.entries[0]
        self.assertEqual("D ", entry.status)
        self.assertEqual("src/old.py", entry.path)
        self.assertIsNone(entry.old_path)

    def test_invalid_utf8_is_skipped(self) -> None:
        self.make_file("good.txt")
        summary, _ = self.collect(
            self.status_responses(
                b" M pkg/good.txt\x00 M pkg/\xff.txt\x00", b"pkg/"
            )
        )
        self.assertEqual("available", summary.status)
        self.assertEqual(("good.txt",), tuple(entry.path for entry in summary.entries))
        self.assertEqual(1, summary.skipped)

    def test_absolute_and_parent_paths_are_rejected(self) -> None:
        summary, _ = self.collect(
            self.status_responses(b" M /etc/passwd\x00 M ../escape\x00")
        )
        self.assertEqual("available", summary.status)
        self.assertEqual((), summary.entries)
        self.assertEqual(2, summary.skipped)

    def test_entries_are_sorted_and_deduplicated(self) -> None:
        self.make_file("a.txt")
        self.make_file("b.txt")
        summary, _ = self.collect(
            self.status_responses(
                b" M pkg/b.txt\x00 M pkg/a.txt\x00 M pkg/b.txt\x00", b"pkg/"
            )
        )
        self.assertEqual(
            ("a.txt", "b.txt"), tuple(entry.path for entry in summary.entries)
        )

    def test_max_entries_truncates_and_marks_summary(self) -> None:
        for name in ("a.txt", "b.txt", "c.txt"):
            self.make_file(name)
        summary, _ = self.collect(
            self.status_responses(
                b" M pkg/a.txt\x00 M pkg/b.txt\x00 M pkg/c.txt\x00", b"pkg/"
            ),
            limits=GitStatusLimits(max_entries=2),
        )
        self.assertTrue(summary.truncated)
        self.assertEqual(("a.txt", "b.txt"), tuple(entry.path for entry in summary.entries))
        self.assertIn("truncated", summary.render())

    def test_limits_accept_a_read_only_mapping(self) -> None:
        self.make_file("a.txt")
        self.make_file("b.txt")
        summary, _ = self.collect(
            self.status_responses(b" M pkg/a.txt\x00 M pkg/b.txt\x00", b"pkg/"),
            limits={"max_entries": 1},  # type: ignore[arg-type]
        )
        self.assertTrue(summary.truncated)
        self.assertEqual(("a.txt",), tuple(entry.path for entry in summary.entries))


class ScopeFilteringTest(GitStatusTestCase):
    def test_out_of_scope_and_excluded_paths_are_dropped(self) -> None:
        self.make_file("src/a.py")
        self.make_file("outside.py")
        summary, _ = self.collect(
            self.status_responses(
                b" M pkg/src/a.py\x00"
                b" M pkg/outside.py\x00"
                b"?? pkg/.env\x00"
                b"?? pkg/app.sqlite3\x00"
                b"?? pkg/.git/config\x00",
                b"pkg/",
            ),
            scope=ReadScope(self.root, ["src"]),
        )
        self.assertEqual(("src/a.py",), tuple(entry.path for entry in summary.entries))

    def test_deleted_path_inside_scope_is_kept_lexically(self) -> None:
        self.make_dir("src")
        self.make_file("src/present.py")
        summary, _ = self.collect(
            self.status_responses(b" D pkg/src/deleted.py\x00", b"pkg/"),
            scope=ReadScope(self.root, ["src"]),
        )
        self.assertEqual(
            ("src/deleted.py",), tuple(entry.path for entry in summary.entries)
        )

    def test_approved_expansion_is_readable(self) -> None:
        self.make_dir("src")
        self.make_file("src/a.py")
        self.make_file("docs/readme.md")
        scope = ReadScope(self.root, ["src"])
        request = scope.request_expansion("docs/readme.md", FILE, "need the doc")
        self.assertIsNotNone(request)
        approved = scope.apply_expansion(request, _decision(request))

        summary, _ = self.collect(
            self.status_responses(b" M pkg/docs/readme.md\x00", b"pkg/"),
            scope=approved,
        )
        self.assertEqual(
            ("docs/readme.md",), tuple(entry.path for entry in summary.entries)
        )

    def test_unapproved_path_inside_root_is_dropped(self) -> None:
        self.make_dir("src")
        self.make_file("src/a.py")
        self.make_file("docs/readme.md")
        summary, _ = self.collect(
            self.status_responses(b" M pkg/docs/readme.md\x00", b"pkg/"),
            scope=ReadScope(self.root, ["src"]),
        )
        self.assertEqual((), summary.entries)


class UnknownFallbackTest(GitStatusTestCase):
    def test_missing_git_is_unknown(self) -> None:
        with mock.patch.object(
            git_status_module.shutil, "which", return_value=None
        ), mock.patch.object(
            git_status_module, "run_bounded_process", side_effect=AssertionError
        ):
            summary = collect_git_status(self.root, self.root_scope())
        self.assertEqual("unknown", summary.status)
        self.assertEqual("git_status_unknown", summary.reason)
        self.assertTrue(summary.captured_at.endswith("Z"))

    def test_start_failure_timeout_and_nonzero_exit_are_unknown(self) -> None:
        cases = {
            "start_failed": FakeResult(start_failed=True),
            "timed_out": FakeResult(timed_out=True),
            "exit_code": FakeResult(exit_code=128),
        }
        for name, result in cases.items():
            with self.subTest(name=name):
                summary, runner = self.collect([result])
                self.assertEqual("unknown", summary.status)
                self.assertEqual("git_status_unknown", summary.reason)
                self.assertEqual((), summary.entries)
                self.assertTrue(summary.captured_at.endswith("Z"))
                self.assertEqual(1, len(runner.calls))

    def test_plain_folder_preflight_failure_is_unknown(self) -> None:
        self.make_file("app.py")
        summary, _ = self.collect([FakeResult(exit_code=128, stderr=b"fatal")])
        self.assertEqual("unknown", summary.status)
        self.assertEqual("git_status_unknown", summary.reason)
        self.assertFalse((self.root / ".git").exists())

    def test_truncated_stdout_is_unknown(self) -> None:
        summary, _ = self.collect(
            [FakeResult(stdout=b"true\n", stdout_bytes=len(b"true\n") + 1)]
        )
        self.assertEqual("unknown", summary.status)

    def test_parse_failure_is_unknown(self) -> None:
        summary, _ = self.collect(self.status_responses(b"garbage"))
        self.assertEqual("unknown", summary.status)

    def test_unknown_summary_renders_continuation_text(self) -> None:
        summary = GitStatusSummary(
            captured_at="2026-11-21T12:00:00Z",
            status="unknown",
            reason="git_status_unknown",
        )
        text = summary.render()
        self.assertEqual(
            "Git status unknown at 2026-11-21T12:00:00Z "
            "(git_status_unknown); continue without git status.",
            text,
        )


class TimestampAndRenderTest(GitStatusTestCase):
    def test_injected_now_changes_captured_at(self) -> None:
        first, _ = self.collect(
            [FakeResult(start_failed=True)],
            now=datetime(2026, 11, 21, 12, 0, 0, tzinfo=timezone.utc),
        )
        second, _ = self.collect(
            [FakeResult(start_failed=True)],
            now=datetime(2026, 11, 21, 12, 0, 1, tzinfo=timezone.utc),
        )
        self.assertEqual("2026-11-21T12:00:00Z", first.captured_at)
        self.assertEqual("2026-11-21T12:00:01Z", second.captured_at)
        self.assertNotEqual(first.captured_at, second.captured_at)
        self.assertTrue(first.captured_at.endswith("Z"))

    def test_render_is_bounded_and_free_of_root_or_file_content(self) -> None:
        self.make_file("src/secret.txt", "TOP-SECRET-BODY")
        summary = GitStatusSummary(
            captured_at="2026-11-21T12:00:00Z",
            status="available",
            entries=(GitStatusEntry(" M", "src/secret.txt"),),
        )
        text = summary.render()
        self.assertIn(
            "Git status captured at 2026-11-21T12:00:00Z "
            "(read_only; only readable paths):",
            text,
        )
        self.assertIn(" M src/secret.txt", text)
        self.assertNotIn("TOP-SECRET-BODY", text)
        self.assertNotIn(str(self.root), text)
        for cap in (0, 10, 30, 60, 200, 4000):
            with self.subTest(cap=cap):
                self.assertLessEqual(len(summary.render(max_chars=cap)), cap)

    def test_as_dict_is_json_serializable(self) -> None:
        summary = GitStatusSummary(
            captured_at="2026-11-21T12:00:00Z",
            status="available",
            entries=(GitStatusEntry("R ", "new.txt", "old.txt"),),
            truncated=True,
            skipped=2,
            reason=None,
        )
        document = summary.as_dict()
        self.assertEqual("read_only_git_status", document["kind"])
        self.assertEqual("available", document["status"])
        self.assertEqual(
            [
                {"status": "R ", "path": "new.txt", "old_path": "old.txt"}
            ],
            document["entries"],
        )
        self.assertEqual(2, document["skipped"])
        self.assertTrue(document["truncated"])
        json.dumps(document, ensure_ascii=False)


class PlainFolderRealGitTest(GitStatusTestCase):
    def test_plain_folder_stays_unknown_and_gets_no_dot_git(self) -> None:
        if GIT is None:
            self.skipTest("git is not installed")
        self.make_file("app.py")
        self.make_file("tests/test_app.py")
        summary = collect_git_status(self.root, ReadScope(self.root, ["."]))
        self.assertEqual("unknown", summary.status)
        self.assertEqual("git_status_unknown", summary.reason)
        self.assertTrue(summary.captured_at.endswith("Z"))
        self.assertFalse((self.root / ".git").exists())


@unittest.skipIf(GIT is None, "git is not installed")
class RealGitIntegrationTest(GitStatusTestCase):
    def git(self, *args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
        completed = subprocess.run(
            [
                str(GIT),
                "-c", "core.autocrlf=false",
                "-c", "user.email=test@example.com",
                "-c", "user.name=Test",
                *args,
            ],
            cwd=str(cwd or self.root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        self.assertEqual(0, completed.returncode, completed.stderr)
        return completed

    def commit_all(self, cwd: Path) -> None:
        self.git("add", "-A", cwd=cwd)
        self.git("commit", "-qm", "init", cwd=cwd)

    def test_repository_root_only_reports_readable_changes(self) -> None:
        self.make_file("app.py", "app\n")
        self.make_file("tests/test_app.py", "test\n")
        self.make_file("outside.py", "outside\n")
        self.git("init", "-q", ".")
        self.commit_all(self.root)

        self.make_file("app.py", "app changed\n")
        self.make_file("tests/test_app.py", "test changed\n")
        self.make_file("tests/new.py", "new\n")
        self.make_file("outside.py", "outside changed\n")
        self.make_file("outside_new.py", "outside new\n")
        self.make_file(".env", "SECRET=1\n")
        self.make_file("app.sqlite3", "db\n")

        scope = ReadScope(self.root, ["app.py", "tests"])
        summary = collect_git_status(self.root, scope)

        self.assertEqual("available", summary.status)
        self.assertEqual(
            {"app.py", "tests/new.py", "tests/test_app.py"},
            {entry.path for entry in summary.entries},
        )
        rendered = summary.render()
        for hidden in ("outside.py", "outside_new.py", ".env", "app.sqlite3"):
            self.assertNotIn(hidden, rendered)
        self.assertNotIn(str(self.root), rendered)

    def test_subdirectory_root_strips_repository_prefix_and_hides_outside(self) -> None:
        self.make_file("pkg/app.py", "app\n")
        self.make_file("pkg/tests/test_app.py", "test\n")
        self.make_file("outside.py", "outside\n")
        self.git("init", "-q", ".")
        self.commit_all(self.root)

        pkg_root = self.root / "pkg"
        self.git("mv", "pkg/app.py", "pkg/renamed.py", cwd=self.root)
        self.make_file("outside.py", "outside changed\n")
        self.make_file("pkg/new.py", "new\n")

        summary = collect_git_status(pkg_root, ReadScope(pkg_root, ["."]))

        self.assertEqual("available", summary.status)
        paths = {entry.path for entry in summary.entries}
        self.assertEqual({"renamed.py", "new.py"}, paths)
        rename = next(entry for entry in summary.entries if entry.path == "renamed.py")
        self.assertEqual("app.py", rename.old_path)
        self.assertFalse(any(path.startswith("pkg/") for path in paths))
        self.assertNotIn("outside.py", paths)


if __name__ == "__main__":
    unittest.main()
