"""共享路径包含/重叠判定的定向测试。

覆盖平台大小写差异（Windows 不敏感、POSIX 敏感）、前缀陷阱（``/src2`` 不是
``/src`` 的子路径）、不同盘符/UNC、等值包含、非法输入与非存在路径。
"""

from __future__ import annotations

import os
import unittest

from koawa_agent_v2.path_rules import is_within, overlaps, relative_is_within


class PathContainmentTests(unittest.TestCase):
    def test_case_sensitivity_follows_platform(self) -> None:
        value = "C:/Project/SRC/main.py"
        root = "C:/Project/src"
        self.assertEqual(os.name == "nt", is_within(value, root))
        self.assertEqual(os.name == "nt", overlaps(value, root))

    def test_equality_counts_as_containment(self) -> None:
        self.assertTrue(is_within("/repo/src", "/repo/src"))
        self.assertTrue(is_within("/repo/src/", "/repo/src"))
        self.assertTrue(is_within("/repo/src", "/repo/src/"))
        self.assertTrue(overlaps("/repo/src", "/repo/src/"))

    def test_prefix_trap_is_not_containment(self) -> None:
        self.assertFalse(is_within("/repo/src2/file.py", "/repo/src"))
        self.assertFalse(is_within("/repo/source/file.py", "/repo/src"))
        self.assertFalse(overlaps("/repo/src", "/repo/src2"))

    def test_nested_paths_overlap_symmetrically(self) -> None:
        parent = "/repo/src"
        child = "/repo/src/nested/file.py"
        self.assertTrue(is_within(child, parent))
        self.assertFalse(is_within(parent, child))
        self.assertTrue(overlaps(parent, child))
        self.assertTrue(overlaps(child, parent))
        self.assertFalse(overlaps("/repo/src", "/repo/tests"))

    @unittest.skipUnless(os.name == "nt", "Windows 盘符/UNC 语义")
    def test_windows_drive_and_unc_boundaries(self) -> None:
        self.assertFalse(is_within("C:\\repo\\file.py", "D:\\repo"))
        self.assertFalse(overlaps("C:\\repo", "D:\\repo"))
        self.assertFalse(is_within("\\\\server\\share\\x", "C:\\repo"))
        self.assertFalse(is_within("C:\\repo\\x", "\\\\server\\share"))
        self.assertFalse(is_within("\\\\server\\share\\x", "\\\\other\\share"))

    @unittest.skipUnless(os.name == "nt", "ntpath UNC 共享根语义")
    def test_unc_share_root_contains_its_children(self) -> None:
        root = "\\\\server\\share"
        self.assertTrue(is_within(root + "\\x", root))
        self.assertTrue(is_within(root + "\\x", root + "\\"))
        self.assertTrue(is_within(root + "\\", root))
        self.assertFalse(is_within(root, root + "\\x"))
        self.assertFalse(is_within("\\\\server\\share2\\x", root))

    def test_mixed_absolute_and_relative_is_not_containment(self) -> None:
        self.assertFalse(is_within("repo/file.py", "/repo"))
        self.assertFalse(is_within("/repo/file.py", "repo"))

    def test_invalid_inputs_return_false(self) -> None:
        for bad in (None, 1, object(), b"/repo", [], ""):
            self.assertFalse(is_within(bad, "/repo"))
            self.assertFalse(is_within("/repo", bad))
            self.assertFalse(overlaps(bad, "/repo"))

    def test_nonexistent_paths_are_purely_lexical(self) -> None:
        root = "/koawa-nonexistent-root-7f3a/src"
        value = root + "/nested/file.py"
        self.assertTrue(is_within(value, root))
        self.assertTrue(overlaps(root, value))
        self.assertFalse(is_within(root + "2/file.py", root))


class RelativeContainmentTests(unittest.TestCase):
    """工作区相对 POSIX 路径的同一份包含口径。"""

    def test_equality_and_descendants(self) -> None:
        self.assertTrue(relative_is_within("a/b", "a"))
        self.assertTrue(relative_is_within("a", "a"))
        self.assertTrue(relative_is_within("a/b/c", "a/b"))
        self.assertFalse(relative_is_within("a", "a/b"))

    def test_root_dot_matches_every_relative_path(self) -> None:
        self.assertTrue(relative_is_within(".", "."))
        self.assertTrue(relative_is_within("a", "."))
        self.assertTrue(relative_is_within("a/b", "."))

    def test_prefix_trap_is_not_containment(self) -> None:
        self.assertFalse(relative_is_within("abc", "a"))
        self.assertFalse(relative_is_within("a2/b", "a"))

    def test_absolute_and_invalid_inputs_return_false(self) -> None:
        for bad in (None, 1, object(), b"a", "", "/a", "\\a"):
            self.assertFalse(relative_is_within(bad, "a"))
            self.assertFalse(relative_is_within("a", bad))
        self.assertFalse(relative_is_within("a\\b", "a"))
        self.assertFalse(relative_is_within("a\\b", "a\\b"))


if __name__ == "__main__":
    unittest.main()
