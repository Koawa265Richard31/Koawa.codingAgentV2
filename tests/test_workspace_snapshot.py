"""共享快照模型与身份摘要的定向测试。"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import unittest

from koawa_agent_v2.workspace.identity import (
    canonical_digest,
    canonical_mode,
    host_identity_document,
)
from koawa_agent_v2.workspace.snapshot import (
    SnapshotEntry,
    SnapshotError,
    canonical_snapshot_path,
)

_DIGEST = "a" * 64


class SnapshotEntryTests(unittest.TestCase):
    def assert_error(self, code: str, callback) -> SnapshotError:
        with self.assertRaises(SnapshotError) as caught:
            callback()
        self.assertEqual(code, caught.exception.code)
        self.assertEqual(code, str(caught.exception))
        return caught.exception

    def test_valid_entry_and_document(self) -> None:
        entry = SnapshotEntry("src/main.py", _DIGEST, 12, 0o600)
        self.assertEqual("src/main.py", entry.path)
        self.assertEqual(0o644, entry.mode)
        self.assertEqual(
            {"path": "src/main.py", "sha256": _DIGEST, "size": 12, "mode": 0o644},
            entry.to_document(),
        )

    def test_executable_bit_normalizes_to_755(self) -> None:
        self.assertEqual(0o755, SnapshotEntry("bin/run", _DIGEST, 0, 0o700).mode)
        self.assertEqual(0o755, SnapshotEntry("bin/run", _DIGEST, 0, 0o111).mode)
        self.assertEqual(0o644, SnapshotEntry("doc.txt", _DIGEST, 0, 0o600).mode)
        self.assertEqual(0o644, SnapshotEntry("doc.txt", _DIGEST, 0, 0).mode)

    def test_unicode_path_is_preserved(self) -> None:
        entry = SnapshotEntry("文档/说明.md", _DIGEST, 1, 0o644)
        self.assertEqual("文档/说明.md", entry.to_document()["path"])

    def test_invalid_paths_raise_path_code(self) -> None:
        cases = (
            "",
            "/absolute/file.py",
            "src\\main.py",
            "src/main.py/",
            "../escape.py",
            "src/../escape.py",
            ".git/config",
            "nested/.GIT/config",
            "C:/drive/file.py",
            "//unc/share/file.py",
        )
        for path in cases:
            with self.subTest(path=path):
                self.assert_error(
                    "snapshot_path_invalid",
                    lambda path=path: SnapshotEntry(path, _DIGEST, 0, 0o644),
                )
                self.assert_error(
                    "snapshot_path_invalid", lambda path=path: canonical_snapshot_path(path)
                )

    def test_non_string_path_raises_path_code(self) -> None:
        for path in (None, 1, b"src/main.py", object()):
            self.assert_error(
                "snapshot_path_invalid",
                lambda path=path: canonical_snapshot_path(path),
            )

    def test_invalid_digest_raises_entry_code(self) -> None:
        for digest in (None, "", "A" * 64, "a" * 63, "a" * 65, 1, b"a" * 64):
            with self.subTest(digest=digest):
                self.assert_error(
                    "snapshot_entry_invalid",
                    lambda digest=digest: SnapshotEntry("src/main.py", digest, 0, 0o644),
                )

    def test_invalid_size_raises_entry_code(self) -> None:
        for size in (-1, 1.5, "1", True, None):
            with self.subTest(size=size):
                self.assert_error(
                    "snapshot_entry_invalid",
                    lambda size=size: SnapshotEntry("src/main.py", _DIGEST, size, 0o644),
                )

    def test_invalid_mode_raises_entry_code(self) -> None:
        for mode in (-1, 1.5, "0o644", True, None):
            with self.subTest(mode=mode):
                self.assert_error(
                    "snapshot_entry_invalid",
                    lambda mode=mode: SnapshotEntry("src/main.py", _DIGEST, 0, mode),
                )

    def test_entry_is_frozen_and_slotted(self) -> None:
        entry = SnapshotEntry("src/main.py", _DIGEST, 0, 0o644)
        with self.assertRaises(AttributeError):
            entry.path = "other.py"  # type: ignore[misc]
        self.assertFalse(hasattr(entry, "__dict__"))


class IdentityTests(unittest.TestCase):
    def test_schema_v1_document(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            info = os.stat(root)
            document = host_identity_document(root, info)
        self.assertEqual(
            {
                "schema_version": 1,
                "canonical_path": os.path.normcase(root),
                "device": info.st_dev,
                "inode": info.st_ino,
            },
            document,
        )

    def test_canonical_digest_is_utf8_and_key_order_independent(self) -> None:
        document = {"path": "目录/文件.py", "sha256": _DIGEST}
        expected = hashlib.sha256(
            json.dumps(
                {"path": "目录/文件.py", "sha256": _DIGEST},
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            ).encode("utf-8")
        ).hexdigest()
        self.assertEqual(expected, canonical_digest(document))
        self.assertEqual(
            canonical_digest(document), canonical_digest({"sha256": _DIGEST, "path": "目录/文件.py"})
        )
        escaped = hashlib.sha256(
            json.dumps(document, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode(
                "utf-8"
            )
        ).hexdigest()
        self.assertNotEqual(escaped, canonical_digest(document))

    def test_canonical_mode(self) -> None:
        self.assertEqual(0o755, canonical_mode(0o700))
        self.assertEqual(0o755, canonical_mode(0o755))
        self.assertEqual(0o644, canonical_mode(0o600))
        self.assertEqual(0o644, canonical_mode(0))


if __name__ == "__main__":
    unittest.main()
