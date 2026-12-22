"""编码子回合的隔离副本(#36):快照、导出补丁、试放验证。

核心性质(下面的随机对照反复验的就是它):子回合在副本里改完之后,导出的
补丁文档放回快照时的原目录,得到的文件必须与副本逐字节一致——父级用自己的
apply_patch 落盘时看到的正是这个结果。
"""

from __future__ import annotations

import hashlib
import json
import random
import shutil
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

from koawa_agent_v2.agents.graph import AgentError
from koawa_agent_v2.editing.protocol import (
    PatchLimits,
    TextDocument,
    decode_text_document,
    parse_patch_document,
)
from koawa_agent_v2.editing.transaction import AtomicPatchWorkspace
from koawa_agent_v2.execution.loop import ToolExecutionContext
from koawa_agent_v2.model.protocol import ModelCallRef
from koawa_agent_v2.runtime.child_workspace import (
    DEFAULT_MAX_SNAPSHOT_FILES,
    ChildTestRecorder,
    build_child_registry,
    export_child_patch,
    open_child_workspace,
    parent_patch_limits,
)
from koawa_agent_v2.tools.workspace import WorkspacePathResolver
from koawa_agent_v2.verification.runner import (
    CommandProfile,
    RepositoryTrust,
    TrustedCommandRunner,
)
from koawa_agent_v2.verification.tools import RunTestArguments


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _git(cwd: Path, *args: str) -> None:
    executable = shutil.which("git")
    if executable is None:
        raise unittest.SkipTest("git is not installed")
    subprocess.run(
        [executable, "-C", str(cwd), *args],
        check=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _apply(root: Path, patch_json: str) -> dict:
    """在 ``root`` 上用真正的补丁执行器放一份文档,返回模型可见结果。"""

    resolver = WorkspacePathResolver(root)
    try:
        result = AtomicPatchWorkspace(root, resolver).apply(
            parse_patch_document(patch_json),
        )
        return json.loads(result.to_tool_content(max_chars=100_000))
    finally:
        resolver.close()


class _WorkspaceCase(unittest.TestCase):
    """临时目录 + 一个被测工作区;``parent_dir`` 用来核对有没有留下半份副本。"""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="koawa-child-ws-")
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.source = self.base / "source"
        self.source.mkdir()
        self.copies = self.base / "copies"
        self.copies.mkdir()

    def write(self, name: str, data: bytes | str) -> Path:
        path = self.source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data if isinstance(data, bytes) else data.encode("utf-8"))
        return path

    def open(self, **limits):
        workspace = open_child_workspace(self.source, parent_dir=self.copies, **limits)
        self.addCleanup(workspace.close)
        return workspace

    def code(self, code: str) -> None:
        with self.assertRaises(AgentError) as raised:
            export_child_patch(self.open())
        self.assertEqual(code, raised.exception.code)


class SnapshotTest(_WorkspaceCase):
    def test_a_git_directory_copies_tracked_and_unignored_untracked_files(self) -> None:
        _git(self.source, "init", "-q", "-b", "main")
        self.write(".gitignore", "ignored.txt\nsecret_dir/\n__pycache__/\n")
        self.write("pkg/a.py", "A = 1\n")
        _git(self.source, "add", "--all")
        _git(self.source, "-c", "user.email=t@example.invalid", "-c",
             "user.name=T", "commit", "-qm", "baseline")
        self.write("pkg/new.py", "NEW = 1\n")          # 未跟踪、未被忽略
        self.write("ignored.txt", "ignored\n")          # 被忽略
        self.write("secret_dir/token.txt", "token\n")   # 被忽略的目录
        self.write("pkg/__pycache__/a.cpython-313.pyc", "x")

        workspace = self.open()

        copied = sorted(
            path.relative_to(workspace.root).as_posix()
            for path in workspace.root.rglob("*")
            if path.is_file()
        )
        self.assertEqual(
            [".gitignore", "pkg/a.py", "pkg/new.py"],
            copied,
        )
        self.assertEqual(
            {"pkg/a.py": _sha(b"A = 1\n"), "pkg/new.py": _sha(b"NEW = 1\n"),
             ".gitignore": _sha(b"ignored.txt\nsecret_dir/\n__pycache__/\n")},
            workspace.manifest,
        )
        self.assertFalse((workspace.root / ".git").exists())

    def test_a_plain_directory_is_walked_and_noise_directories_are_skipped(self) -> None:
        self.write("src/a.py", "A = 1\n")
        self.write("node_modules/x/index.js", "x")
        self.write("__pycache__/a.pyc", "x")
        self.write("docs/deep/deep/deep/note.md", "note\n")

        workspace = self.open()

        copied = sorted(
            path.relative_to(workspace.root).as_posix()
            for path in workspace.root.rglob("*")
            if path.is_file()
        )
        self.assertEqual(
            ["docs/deep/deep/deep/note.md", "src/a.py"],
            copied,
        )

    def test_the_source_directory_is_never_modified(self) -> None:
        # 反向对照:子回合在副本里增删改,原目录一个字节都不动。
        self.write("a.txt", "one\ntwo\n")
        workspace = self.open()
        (workspace.root / "a.txt").write_bytes(b"one\nTWO\n")
        (workspace.root / "added.txt").write_bytes(b"added\n")
        export_child_patch(workspace)

        self.assertEqual({"a.txt": _sha(b"one\ntwo\n")}, _tree(self.source))

    def test_file_count_and_size_caps_refuse_without_leaving_a_copy(self) -> None:
        for index in range(4):
            self.write(f"f{index}.txt", "x" * 10)

        with self.assertRaises(AgentError) as raised:
            open_child_workspace(
                self.source, parent_dir=self.copies, max_files=3,
            )
        self.assertEqual("delegation_workspace_too_large", raised.exception.code)
        with self.assertRaises(AgentError) as raised:
            open_child_workspace(
                self.source, parent_dir=self.copies, max_total_bytes=39,
            )
        self.assertEqual("delegation_workspace_too_large", raised.exception.code)
        with self.assertRaises(AgentError) as raised:
            open_child_workspace(
                self.source, parent_dir=self.copies, max_file_bytes=9,
            )
        self.assertEqual("delegation_workspace_too_large", raised.exception.code)
        self.assertEqual([], list(self.copies.iterdir()))

    def test_the_default_caps_are_large_enough_for_a_real_repository(self) -> None:
        self.assertGreaterEqual(DEFAULT_MAX_SNAPSHOT_FILES, 20_000)

    def test_a_missing_root_is_refused(self) -> None:
        with self.assertRaises(AgentError) as raised:
            open_child_workspace(
                self.base / "missing", parent_dir=self.copies,
            )
        self.assertEqual("delegation_workspace_root_invalid", raised.exception.code)
        self.assertEqual([], list(self.copies.iterdir()))

    def test_close_removes_the_copy_and_is_idempotent(self) -> None:
        self.write("a.txt", "a\n")
        workspace = open_child_workspace(self.source, parent_dir=self.copies)
        root = workspace.root
        self.assertTrue(root.is_dir())

        workspace.close()
        workspace.close()

        self.assertFalse(root.exists())
        self.assertEqual([], list(self.copies.iterdir()))


class ExportTest(_WorkspaceCase):
    def test_no_change_exports_an_empty_patch(self) -> None:
        self.write("a.txt", "a\n")
        patch = export_child_patch(self.open())

        self.assertEqual((), patch.changed_files)
        self.assertEqual("", patch.patch_json)
        self.assertEqual("", patch.patch_sha256)
        self.assertEqual({"schema_version": 1, "changes": []}, patch.document)

    def test_a_file_the_parent_changed_since_the_snapshot_is_reported_as_a_conflict(self) -> None:
        self.write("a.txt", "one\n")
        workspace = self.open()
        (workspace.root / "a.txt").write_bytes(b"one\nchild\n")
        (self.source / "a.txt").write_bytes(b"one\nsomeone else\n")

        patch = export_child_patch(workspace)

        # #49 冲突流:不再整份拒绝。冲突条目带子回合想改成的内容,父级据此
        # 判断重叠后决定抛弃、覆盖还是重新派单。
        self.assertEqual((), patch.changed_files)
        self.assertEqual("", patch.patch_json)
        self.assertEqual(
            ({"path": "a.txt", "reason": "candidate_changed", "operation": "update",
              "content": "one\nchild\n"},),
            patch.conflicts,
        )

    def test_a_file_the_parent_deleted_since_the_snapshot_is_a_conflict(self) -> None:
        self.write("a.txt", "one\n")
        workspace = self.open()
        (workspace.root / "a.txt").write_bytes(b"one\nchild\n")
        (self.source / "a.txt").unlink()

        patch = export_child_patch(workspace)

        self.assertEqual(
            ({"path": "a.txt", "reason": "candidate_deleted", "operation": "update",
              "content": "one\nchild\n"},),
            patch.conflicts,
        )
        self.assertEqual((), patch.changed_files)

    def test_a_file_both_sides_deleted_is_not_a_conflict(self) -> None:
        # 父级也把它删了:结局与子回合的意图一致,不冲突也不交回。
        self.write("a.txt", "one\n")
        self.write("keep.txt", "keep\n")
        workspace = self.open()
        (workspace.root / "a.txt").unlink()
        (self.source / "a.txt").unlink()

        patch = export_child_patch(workspace)

        self.assertEqual((), patch.changed_files)
        self.assertEqual((), patch.conflicts)

    def test_an_added_file_that_already_exists_in_the_candidate_is_a_conflict(self) -> None:
        self.write("a.txt", "a\n")
        workspace = self.open()
        (workspace.root / "fresh.txt").write_bytes(b"fresh\n")
        (self.source / "fresh.txt").write_bytes(b"parent added it first\n")

        patch = export_child_patch(workspace)

        self.assertEqual(
            ({"path": "fresh.txt", "reason": "candidate_exists", "operation": "add",
              "content": "fresh\n"},),
            patch.conflicts,
        )
        self.assertEqual((), patch.changed_files)

    def test_a_conflicting_file_is_left_out_and_the_rest_still_lands(self) -> None:
        self.write("conflict.txt", "original\n")
        self.write("clean.txt", "clean\n")
        workspace = self.open()
        (workspace.root / "conflict.txt").write_bytes(b"original\nchild\n")
        (workspace.root / "clean.txt").write_bytes(b"clean\nchild\n")
        # 父级只动了其中一个:另一个照常交付,并且真的能在父级候选上落盘。
        (self.source / "conflict.txt").write_bytes(b"original\nparent\n")

        patch = export_child_patch(workspace)

        self.assertEqual(("clean.txt",), patch.changed_files)
        self.assertEqual(
            ({"path": "conflict.txt", "reason": "candidate_changed", "operation": "update",
              "content": "original\nchild\n"},),
            patch.conflicts,
        )
        self.assertTrue(patch.preview["ok"])
        applied = _apply(self.source, patch.patch_json)
        self.assertTrue(applied["ok"])
        self.assertEqual(b"clean\nchild\n", (self.source / "clean.txt").read_bytes())
        self.assertEqual(b"original\nparent\n", (self.source / "conflict.txt").read_bytes())

    def test_a_conflicted_binary_file_reports_itself_without_content(self) -> None:
        self.write("blob.bin", b"\x00\x01")
        workspace = self.open()
        (workspace.root / "blob.bin").write_bytes(b"\x00\x02")
        (self.source / "blob.bin").write_bytes(b"\x00\x03")

        patch = export_child_patch(workspace)

        self.assertEqual(
            ({"path": "blob.bin", "reason": "candidate_changed", "operation": "update",
              "binary": True},),
            patch.conflicts,
        )

    def test_conflicts_are_stable_when_the_parent_undoes_its_change(self) -> None:
        self.write("a.txt", "a\n")
        workspace = self.open()
        (workspace.root / "a.txt").write_bytes(b"a\nchild\n")
        # 父级改了又改回快照的内容:字节一致,补丁照常交付,不算冲突。
        (self.source / "a.txt").write_bytes(b"b\n")
        self.assertEqual(
            ("a.txt",),
            tuple(entry["path"] for entry in export_child_patch(workspace).conflicts),
        )
        (self.source / "a.txt").write_bytes(b"a\n")
        patch = export_child_patch(workspace)
        self.assertEqual((), patch.conflicts)
        self.assertEqual(("a.txt",), patch.changed_files)

    def test_add_update_and_delete_round_trip_through_the_real_applier(self) -> None:
        self.write("keep.txt", "keep\n")
        self.write("edit.txt", "one\ntwo\nthree\nfour\n")
        self.write("gone.txt", "gone\n")
        (self.source / "new").mkdir()
        (self.source / "new" / "nested.py").write_bytes(b"print(1)\n")
        workspace = self.open()
        (workspace.root / "edit.txt").write_bytes(b"one\nTWO\nthree\nfour\nfive\n")
        (workspace.root / "gone.txt").unlink()
        (workspace.root / "new" / "added.py").write_bytes(b"added = 1\n")

        patch = export_child_patch(workspace)

        self.assertEqual(
            ("edit.txt", "gone.txt", "new/added.py"), patch.changed_files,
        )
        parsed = parse_patch_document(patch.patch_json)
        self.assertEqual(parsed.document_sha256, patch.patch_sha256)
        self.assertEqual(
            {"edit.txt": "update", "gone.txt": "delete", "new/added.py": "add"},
            {change.path: change.operation.value for change in parsed.changes},
        )
        # 父级视角:同一份文档放回原目录,得到的正是子回合副本的样子。
        outcome = _apply(self.source, patch.patch_json)
        self.assertTrue(outcome["ok"])
        self.assertEqual(_tree(workspace.root), _tree(self.source))
        self.assertTrue(patch.preview["ok"])
        self.assertEqual(sorted(patch.changed_files), sorted(
            item["path"] for item in patch.preview["changes"]
        ))

    def test_the_update_keeps_the_parents_newline_style_bom_and_final_newline(self) -> None:
        original = b"\xef\xbb\xbfone\r\ntwo\r\n"
        self.write("crlf.txt", original)
        workspace = self.open()
        (workspace.root / "crlf.txt").write_bytes(b"\xef\xbb\xbfone\r\nTWO\r\n")

        patch = export_child_patch(workspace)

        _apply(self.source, patch.patch_json)
        self.assertEqual(b"\xef\xbb\xbfone\r\nTWO\r\n", (self.source / "crlf.txt").read_bytes())

    def test_a_file_whose_format_changed_cannot_be_expressed(self) -> None:
        self.write("crlf.txt", b"one\r\ntwo\r\n")
        workspace = self.open()
        (workspace.root / "crlf.txt").write_bytes(b"one\ntwo\n")

        with self.assertRaises(AgentError) as raised:
            export_child_patch(workspace)
        self.assertEqual("delegation_patch_unsupported_file", raised.exception.code)

    def test_a_binary_edit_is_refused(self) -> None:
        self.write("blob.bin", b"\x00\x01\x02")
        workspace = self.open()
        (workspace.root / "blob.bin").write_bytes(b"\x00\x01\x03")

        with self.assertRaises(AgentError) as raised:
            export_child_patch(workspace)
        self.assertEqual("delegation_patch_unsupported_file", raised.exception.code)

    def test_changes_outside_the_declared_scope_are_refused_as_a_whole(self) -> None:
        self.write("src/a.py", "a = 1\n")
        self.write("docs/readme.md", "readme\n")
        workspace = self.open()
        (workspace.root / "src/a.py").write_bytes(b"a = 2\n")
        (workspace.root / "docs/readme.md").write_bytes(b"changed\n")

        with self.assertRaises(AgentError) as raised:
            export_child_patch(workspace, change_scope=("src/",))
        self.assertEqual("delegation_patch_outside_scope", raised.exception.code)

    def test_changes_inside_the_declared_scope_are_exported(self) -> None:
        self.write("src/a.py", "a = 1\n")
        self.write("src/new.py", "n = 1\n")   # 子回合新增
        workspace = self.open()
        (workspace.root / "src/a.py").write_bytes(b"a = 2\n")
        (workspace.root / "src/new.py").write_bytes(b"n = 2\n")

        patch = export_child_patch(workspace, change_scope=("src/",))

        self.assertEqual(("src/a.py", "src/new.py"), patch.changed_files)

    def test_no_scope_means_unrestricted(self) -> None:
        self.write("docs/readme.md", "readme\n")
        workspace = self.open()
        (workspace.root / "docs/readme.md").write_bytes(b"changed\n")

        self.assertEqual(("docs/readme.md",), export_child_patch(workspace).changed_files)

    def test_too_many_files_are_refused_as_too_large(self) -> None:
        self.write("a.txt", "a\n")
        self.write("b.txt", "b\n")
        workspace = self.open()
        (workspace.root / "a.txt").write_bytes(b"a2\n")
        (workspace.root / "b.txt").write_bytes(b"b2\n")

        with self.assertRaises(AgentError) as raised:
            export_child_patch(workspace, limits=replace(PatchLimits(), max_files=1))
        self.assertEqual("delegation_patch_too_large", raised.exception.code)

    def test_a_failed_dry_run_never_hands_over_the_patch(self) -> None:
        # 试放是最后一道闸:解析通过了但放出来与副本不一致,就什么都不交。
        self.write("a.txt", "one\n")
        workspace = self.open()
        (workspace.root / "a.txt").write_bytes(b"one\nchild\n")
        from unittest import mock

        import koawa_agent_v2.runtime.child_workspace as module

        real_apply = AtomicPatchWorkspace.apply
        with mock.patch.object(
            AtomicPatchWorkspace,
            "apply",
            lambda self, patch, **kwargs: real_apply(self, patch, **kwargs),
        ), mock.patch.object(
            module,
            "_dry_run",
            side_effect=AgentError("delegation_patch_verification_failed"),
        ):
            with self.assertRaises(AgentError) as raised:
                export_child_patch(workspace)
        self.assertEqual("delegation_patch_verification_failed", raised.exception.code)


class HunkPartitionTest(_WorkspaceCase):
    """一份改动超过单个 hunk 上限时被切块;切出来的块放回去必须还是原样。"""

    _LIMITS = replace(PatchLimits(), max_lines_per_hunk=4, max_hunks_per_file=64)

    def _export(self, workspace):
        return export_child_patch(workspace, limits=self._LIMITS)

    def test_one_large_replacement_is_split_into_several_hunks(self) -> None:
        self.write("a.txt", "".join(f"old {index}\n" for index in range(6)))
        workspace = self.open()
        (workspace.root / "a.txt").write_bytes(
            "".join(f"new {index}\n" for index in range(23)).encode("utf-8"),
        )

        patch = self._export(workspace)

        change = parse_patch_document(patch.patch_json, self._LIMITS).changes[0]
        self.assertGreater(len(change.hunks), 1)
        for hunk in change.hunks:
            self.assertLessEqual(len(hunk.old_lines), 4)
            self.assertLessEqual(len(hunk.new_lines), 4)
            self.assertTrue(hunk.old_lines)
        starts = [hunk.old_start for hunk in change.hunks]
        self.assertEqual(starts, sorted(set(starts)))
        _apply(self.source, patch.patch_json)
        self.assertEqual(_tree(workspace.root), _tree(self.source))

    def test_a_large_pure_insertion_borrows_nearby_lines_as_anchors(self) -> None:
        self.write("a.txt", "head\n" + "filler\n" * 12 + "tail\n")
        workspace = self.open()
        text = (workspace.root / "a.txt").read_text(encoding="utf-8")
        (workspace.root / "a.txt").write_bytes(
            text.replace("filler\n", "inserted\n" * 1 + "filler\n", 1).encode("utf-8")
        )

        patch = self._export(workspace)

        _apply(self.source, patch.patch_json)
        self.assertEqual(_tree(workspace.root), _tree(self.source))

    def test_seeded_random_edits_round_trip(self) -> None:
        rng = random.Random(20261211)
        seen = {"round_trip": 0, "format_changed": 0, "too_large": 0}
        for case in range(240):
            with self.subTest(case=case):
                root = self.base / f"case-{case}"
                root.mkdir()
                old = [
                    "".join(rng.choice("abcdefghij ") for _ in range(rng.randint(0, 12)))
                    for _ in range(rng.randint(0, 40))
                ]
                source = root / "source"
                (source / "d").mkdir(parents=True)
                final_newline = rng.choice([True, False])
                # 子回合的编辑:若干次插入/替换/删除。
                new = list(old)
                for _ in range(rng.randint(1, 6)):
                    if not new or rng.random() < 0.3:
                        position = rng.randint(0, len(new))
                        new[position:position] = [
                            f"+{rng.randint(0, 99)}" for _ in range(rng.randint(1, 11))
                        ]
                    else:
                        start = rng.randint(0, len(new) - 1)
                        stop = min(len(new), start + rng.randint(1, 6))
                        new[start:stop] = [
                            f"={rng.randint(0, 99)}" for _ in range(rng.randint(0, 9))
                        ]

                def encode(lines: list[str]) -> bytes:
                    return (
                        "\n".join(lines) + ("\n" if final_newline and lines else "")
                    ).encode("utf-8")

                before, after = encode(old), encode(new)
                (source / "d" / "f.txt").write_bytes(before)
                copies = self.copies / "c"
                copies.mkdir(exist_ok=True)
                workspace = open_child_workspace(source, parent_dir=copies)
                try:
                    (workspace.root / "d" / "f.txt").write_bytes(after)
                    if before == after:
                        continue
                    # 判据按"解码后的事实"算,不按上面的参数算:末行是空行时,
                    # 拼出来的字节与 (行列表, 有无末行换行) 并不是一一对应。
                    old_document = decode_text_document(before)
                    new_document = decode_text_document(after)
                    # 子回合唯一能写副本的工具是 apply_patch,它的 UPDATE 保留
                    # 原文件的换行风格、BOM 与末行换行。这些变了,就是子回合
                    # 做不出来、补丁也表达不了的改动,必须明确拒绝。
                    if _format(old_document) != _format(new_document):
                        seen["format_changed"] += 1
                        with self.assertRaises(AgentError) as raised:
                            export_child_patch(workspace, limits=self._LIMITS)
                        self.assertEqual(
                            "delegation_patch_unsupported_file", raised.exception.code,
                        )
                        continue
                    # 协议容量:有旧行的 hunk 占掉一段区间,没有旧行的只占一个
                    # 起点,所以 L 行的文件最多切出 L + 1 个 hunk,每个至多 4 行
                    # 新行。放得下的必须往返一致;放不下的必须明确拒绝。
                    if len(new_document.lines) > (len(old_document.lines) + 1) * 4:
                        seen["too_large"] += 1
                        with self.assertRaises(AgentError) as raised:
                            export_child_patch(workspace, limits=self._LIMITS)
                        self.assertEqual(
                            "delegation_patch_too_large", raised.exception.code,
                        )
                        continue
                    seen["round_trip"] += 1
                    patch = export_child_patch(workspace, limits=self._LIMITS)
                    _apply(source, patch.patch_json)
                    self.assertEqual(
                        (workspace.root / "d" / "f.txt").read_bytes(),
                        (source / "d" / "f.txt").read_bytes(),
                    )
                finally:
                    workspace.close()
        # 三种结果都真的出现过:判据的每一边都不是空的。
        self.assertGreater(seen["round_trip"], 100)
        self.assertGreater(seen["format_changed"], 0)
        self.assertGreater(seen["too_large"], 0)


class ChildRegistryTest(_WorkspaceCase):
    """子回合的工具面:读工具 + apply_patch,都绑定在副本上,范围外当场拒绝。"""

    def setUp(self) -> None:
        super().setUp()
        self.write("src/a.py", "a = 1\n")
        self.write("secret.txt", "s3cret\n")
        self.workspace = self.open()

    def _call(self, name: str, arguments) -> object:
        """直接调注册表里的 handler(策略链路由真实路径测试覆盖)。"""

        from uuid import uuid4

        ref = ModelCallRef(uuid4(), "call-1")
        context = ToolExecutionContext(
            run_id=uuid4(), model_turn_id=ref.model_turn_id, model_round=1,
            call_ref=ref, turn_id=uuid4(), turn_version=1,
        )
        return self.registry._entries[name].handler(arguments, context=context)

    def test_exactly_the_coding_tools_are_registered(self) -> None:
        registry = build_child_registry(self.workspace.root)
        self.addCleanup(registry.close)

        self.assertEqual(
            ["apply_patch", "list_files", "read_file", "search_text"],
            sorted(item.name for item in registry.definitions()),
        )

    def test_apply_patch_writes_into_the_copy_only(self) -> None:
        registry = build_child_registry(self.workspace.root)
        self.addCleanup(registry.close)
        self.registry = registry
        document = {
            "schema_version": 1,
            "changes": [{
                "operation": "update", "path": "src/a.py",
                "base_sha256": _sha(b"a = 1\n"),
                "hunks": [{"old_start": 1, "old_lines": ["a = 1"], "new_lines": ["a = 2"]}],
            }],
        }

        result = self._call(
            "apply_patch",
            type("Arguments", (), {"patch_json": json.dumps(document)})(),
        )

        self.assertFalse(result.is_error, result.content)
        self.assertEqual(b"a = 2\n", (self.workspace.root / "src/a.py").read_bytes())
        self.assertEqual(b"a = 1\n", (self.source / "src/a.py").read_bytes())

    def test_a_path_outside_the_scope_is_refused_before_any_write(self) -> None:
        registry = build_child_registry(
            self.workspace.root, change_scope=("src/",),
        )
        self.addCleanup(registry.close)
        self.registry = registry
        document = {
            "schema_version": 1,
            "changes": [{
                "operation": "add", "path": "elsewhere.txt",
                "content": "nope\n", "newline": "lf", "utf8_bom": False,
            }],
        }

        result = self._call(
            "apply_patch",
            type("Arguments", (), {"patch_json": json.dumps(document)})(),
        )

        self.assertTrue(result.is_error)
        self.assertIn("delegation_patch_outside_scope", result.content)
        self.assertFalse((self.workspace.root / "elsewhere.txt").exists())

    def test_the_parents_protected_patterns_apply_in_the_copy(self) -> None:
        registry = build_child_registry(
            self.workspace.root, protected_patterns=("secret",),
        )
        self.addCleanup(registry.close)
        self.registry = registry
        document = {
            "schema_version": 1,
            "changes": [{
                "operation": "delete", "path": "secret.txt",
                "base_sha256": _sha(b"s3cret\n"),
            }],
        }

        result = self._call(
            "apply_patch",
            type("Arguments", (), {"patch_json": json.dumps(document)})(),
        )

        self.assertTrue(result.is_error)
        self.assertIn("protected_path_forbidden", result.content)
        self.assertEqual(b"s3cret\n", (self.workspace.root / "secret.txt").read_bytes())


class ChildTestEvidenceTest(_WorkspaceCase):
    """编码子回合在副本上跑测试:证据对上被测的那一版,测试副作用不进补丁。"""

    #: 跑测试的进程往工作目录里写两样东西:一个产物、一个字节码缓存。
    _ARTIFACT_SCRIPT = (
        "import pathlib; pathlib.Path('artifact.txt').write_text('x'); "
        "pathlib.Path('__pycache__').mkdir(); "
        "pathlib.Path('__pycache__/m.pyc').write_bytes(b'\\x00')"
    )

    def setUp(self) -> None:
        super().setUp()
        self.write("app.py", "def add(left, right):\n    return left - right\n")
        self.write(
            "test_app.py",
            "import unittest\nfrom app import add\n\n"
            "class AppTest(unittest.TestCase):\n"
            "    def test_add(self):\n        self.assertEqual(5, add(2, 3))\n",
        )
        self.workspace = self.open()

    def _registry(self, *, script: str | None = None, required_profiles: tuple[str, ...] = ()):
        argv = (
            (sys.executable, "-B", "-c", script) if script
            else (sys.executable, "-B", "-m", "unittest", "test_app")
        )
        profile = CommandProfile("unit", argv, timeout_seconds=30, profile_version="v1")
        runner = TrustedCommandRunner(
            self.workspace.root, (profile,), trust=RepositoryTrust.BUILTIN_FIXTURE,
        )
        recorder = ChildTestRecorder(
            runner, self.workspace, required_profiles=required_profiles,
        )
        registry = build_child_registry(self.workspace.root, test_recorder=recorder)
        self.addCleanup(registry.close)
        return registry, recorder

    def _run(self, registry, profile_id: str = "unit"):
        ref = ModelCallRef(uuid4(), "call-test")
        context = ToolExecutionContext(
            run_id=uuid4(), model_turn_id=ref.model_turn_id, model_round=1,
            call_ref=ref, turn_id=uuid4(), turn_version=1, execution_id=uuid4(),
        )
        return registry._entries["run_test_profile"].handler(
            RunTestArguments(profile_id=profile_id), context=context,
        )

    def _fix_the_copy(self, registry) -> None:
        document = {
            "schema_version": 1,
            "changes": [{
                "operation": "update", "path": "app.py",
                "base_sha256": _sha(b"def add(left, right):\n    return left - right\n"),
                "hunks": [{
                    "old_start": 2,
                    "old_lines": ["    return left - right"],
                    "new_lines": ["    return left + right"],
                }],
            }],
        }
        ref = ModelCallRef(uuid4(), "call-patch")
        context = ToolExecutionContext(
            run_id=uuid4(), model_turn_id=ref.model_turn_id, model_round=1,
            call_ref=ref, turn_id=uuid4(), turn_version=1,
        )
        result = registry._entries["apply_patch"].handler(
            type("Arguments", (), {"patch_json": json.dumps(document)})(),
            context=context,
        )
        self.assertFalse(result.is_error, result.content)

    def test_the_copy_gets_a_test_tool_and_the_evidence_names_the_tested_version(self) -> None:
        registry, recorder = self._registry()

        self.assertIn("run_test_profile", [item.name for item in registry.definitions()])
        broken = self._run(registry)
        self._fix_the_copy(registry)
        fixed = self._run(registry)

        # 回执按父级同一条规则出具:profile 不声明发布契约时,子回合模型看到的
        # 是扣留(与父级一样);证据里的结论取自运行器的可信事实。
        self.assertEqual("withheld", json.loads(broken.content)["verdict"])
        self.assertEqual("withheld", json.loads(fixed.content)["verdict"])
        evidence = recorder.evidence()
        self.assertEqual(("failed", "passed"), tuple(run.outcome for run in evidence.runs))
        self.assertEqual((1, 0), tuple(run.exit_code for run in evidence.runs))
        # 通过的那一版就是副本现在的样子。
        self.assertTrue(evidence.current_candidate_passed)
        self.assertEqual((), evidence.side_effect_paths)
        # 反向对照:真实目录里的 app.py 没修,同一个测试在那里会失败。
        self.assertIn("left - right", (self.source / "app.py").read_text(encoding="utf-8"))

    def test_an_edit_after_the_last_passing_run_stales_the_evidence(self) -> None:
        registry, recorder = self._registry()
        self._fix_the_copy(registry)
        self._run(registry)
        self.assertTrue(recorder.evidence().current_candidate_passed)

        (self.workspace.root / "app.py").write_text("def add(left, right):\n    return 0\n")

        evidence = recorder.evidence()
        self.assertFalse(evidence.current_candidate_passed)
        document = evidence.to_document()
        self.assertEqual(1, document["run_count"])
        self.assertIs(False, document["current_candidate_passed"])
        self.assertEqual(("unit", "passed", False), (
            document["runs"][0]["profile_id"],
            document["runs"][0]["outcome"],
            document["runs"][0]["inputs_changed"],
        ))

    def test_files_written_by_the_test_process_stay_out_of_the_patch(self) -> None:
        registry, recorder = self._registry(script=self._ARTIFACT_SCRIPT)

        result = self._run(registry)

        self.assertFalse(result.is_error, result.content)
        evidence = recorder.evidence()
        # 产物报给父级;字节码缓存不值得占父级的上下文。
        self.assertEqual(("artifact.txt",), evidence.side_effect_paths)
        self.assertTrue(evidence.current_candidate_passed)
        # 测试进程写的东西不是子回合的改动:导出的补丁里没有它们。
        self.assertEqual((), export_child_patch(self.workspace).changed_files)
        document = evidence.to_document()
        self.assertEqual(
            {"run_count": 1, "current_candidate_passed": True,
             "runs": [{"profile_id": "unit", "outcome": "passed", "exit_code": 0,
                       "inputs_changed": False}],
             "side_effect_paths": ["artifact.txt"],
             "required_profiles": [], "required_profiles_passed": None},
            {key: document[key] for key in (
                "run_count", "current_candidate_passed", "runs", "side_effect_paths",
                "required_profiles", "required_profiles_passed",
            )},
        )

    def test_the_evidence_ties_the_baseline_to_the_handed_over_candidate(self) -> None:
        registry, recorder = self._registry()

        # 基线 = 快照的内容摘要;候选摘要按同一种算法算,所以没改过时两者相同。
        self.assertEqual(recorder.evidence().baseline_sha256, recorder.evidence().final_state_digest)
        self._fix_the_copy(registry)

        evidence = recorder.evidence()
        document = evidence.to_document()
        self.assertEqual(evidence.baseline_sha256, document["baseline_sha256"])
        self.assertEqual(evidence.final_state_digest, document["candidate_sha256"])
        self.assertNotEqual(document["baseline_sha256"], document["candidate_sha256"])
        # 基线 + 补丁 = 被测的那一版:补丁放回快照得到的就是副本现在的样子
        # (导出时的试放验证),所以三者可以互相对照。
        patch = export_child_patch(self.workspace)
        self.assertEqual(64, len(patch.patch_sha256))
        # 这次没有运行过测试:证据不替任何版本背书。
        self.assertIs(False, document["current_candidate_passed"])

    def test_the_required_profiles_must_each_pass_on_the_handed_over_version(self) -> None:
        registry, recorder = self._registry(required_profiles=("unit",))

        document = recorder.evidence().to_document()
        # 规定测试一次都没跑:不算通过;没有规定测试时不适用(上一个用例)。
        self.assertEqual(["unit"], document["required_profiles"])
        self.assertIs(False, document["required_profiles_passed"])

        self._fix_the_copy(registry)
        self._run(registry)
        self.assertIs(True, recorder.evidence().to_document()["required_profiles_passed"])

        (self.workspace.root / "app.py").write_text("def add(left, right):\n    return 0\n")
        # 通过之后又改过:规定测试的结论不再替交回的这一版背书。
        self.assertIs(False, recorder.evidence().to_document()["required_profiles_passed"])

    def test_a_required_profile_that_was_never_run_cannot_be_vouched_for(self) -> None:
        registry, recorder = self._registry(required_profiles=("unit", "other"))

        self._fix_the_copy(registry)
        self._run(registry)

        # unit 在交回的这一版上通过了,但另一个规定测试没有跑:整体不算通过。
        self.assertTrue(recorder.evidence().current_candidate_passed)
        self.assertIs(False, recorder.evidence().to_document()["required_profiles_passed"])

    def test_a_profile_the_parent_did_not_configure_is_refused(self) -> None:
        registry, recorder = self._registry()

        result = self._run(registry, profile_id="other")

        self.assertTrue(result.is_error)
        self.assertIn("unknown_command_profile", result.content)
        self.assertEqual((), recorder.evidence().runs)


class ParentPatchLimitsTest(_WorkspaceCase):
    def test_the_parents_declared_document_limit_is_reused(self) -> None:
        self.write("a.txt", "a\n")
        registry = build_child_registry(self.open().root)
        self.addCleanup(registry.close)

        limits = parent_patch_limits(registry)

        self.assertEqual(PatchLimits().max_patch_json_chars, limits.max_patch_json_chars)
        self.assertEqual(PatchLimits(), limits)

    def test_a_registry_without_apply_patch_falls_back_to_the_defaults(self) -> None:
        class _Empty:
            def definitions(self):
                return ()

        self.assertEqual(PatchLimits(), parent_patch_limits(_Empty()))


def _format(document: TextDocument) -> tuple[str, bool, bool]:
    """apply_patch 的 UPDATE 会保留的三样格式事实:换行风格、BOM、末行换行。"""

    return (document.newline, document.utf8_bom, document.final_newline)


def _tree(root: Path) -> dict[str, str]:
    return {
        path.relative_to(root).as_posix(): _sha(path.read_bytes())
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


if __name__ == "__main__":
    unittest.main()
