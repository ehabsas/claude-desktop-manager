# SPDX-License-Identifier: GPL-3.0-only
# Copyright (C) 2026 Ehab El-Gedawy
import importlib.util
import unittest
from pathlib import Path

MODULE_PATH = Path(__file__).resolve().parents[1] / "scripts" / "local-repo.py"
SPEC = importlib.util.spec_from_file_location("local_repo", MODULE_PATH)
local_repo = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(local_repo)


class LocalRepositoryTests(unittest.TestCase):
    def test_rpm_evr_comparison_uses_rpm_semantics(self):
        older = ("0", "1.9", "99", "x86_64", Path("old.rpm"))
        newer = ("0", "1.10", "1", "x86_64", Path("new.rpm"))
        self.assertGreater(local_repo.compare(newer, older), 0)

    def test_release_comparison_is_not_lexical(self):
        older = ("0", "1.2", "9", "x86_64", Path("old.rpm"))
        newer = ("0", "1.2", "10", "x86_64", Path("new.rpm"))
        self.assertGreater(local_repo.compare(newer, older), 0)

    def test_equal_evr_compares_equal(self):
        first = ("0", "1.2", "1", "x86_64", Path("a.rpm"))
        second = ("0", "1.2", "1", "x86_64", Path("b.rpm"))
        self.assertEqual(local_repo.compare(first, second), 0)


if __name__ == "__main__":
    unittest.main()
