# SPDX-License-Identifier: GPL-3.0-only
# Copyright (C) 2026 Ehab El-Gedawy
import importlib.util
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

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


    def test_copy_package_makes_rpm_readable_to_unprivileged_users(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source.rpm"
            destination = Path(directory) / "repo" / "package.rpm"
            destination.parent.mkdir()
            source.write_bytes(b"rpm")
            source.chmod(0o600)

            local_repo.copy_package(source, destination)

            self.assertEqual(destination.read_bytes(), b"rpm")
            self.assertEqual(destination.stat().st_mode & 0o777, 0o644)

    def test_interrupted_publish_cleanup_removes_abandoned_staging_directories(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "builds"
            repo.mkdir()
            staging = root / ".builds.new.abandoned"
            staging.mkdir()
            (staging / "partial.rpm").write_bytes(b"partial")

            with patch.object(local_repo, "CACHE_DIR", root), patch.object(local_repo, "REPO_DIR", repo):
                local_repo.cleanup_interrupted_publications()

            self.assertFalse(staging.exists())
            self.assertTrue(repo.is_dir())

    def test_interrupted_swap_restores_backup_when_repository_is_missing(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            backup = root / ".builds.previous"
            backup.mkdir()
            (backup / "old.rpm").write_bytes(b"old")
            repo = root / "builds"

            with patch.object(local_repo, "CACHE_DIR", root), patch.object(local_repo, "REPO_DIR", repo):
                local_repo.cleanup_interrupted_publications()

            self.assertTrue((repo / "old.rpm").is_file())
            self.assertFalse(backup.exists())

    def test_interrupted_swap_discards_backup_after_new_repository_is_present(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "builds"
            repo.mkdir()
            (repo / "new.rpm").write_bytes(b"new")
            backup = root / ".builds.previous"
            backup.mkdir()
            (backup / "old.rpm").write_bytes(b"old")

            with patch.object(local_repo, "CACHE_DIR", root), patch.object(local_repo, "REPO_DIR", repo):
                local_repo.cleanup_interrupted_publications()

            self.assertTrue((repo / "new.rpm").is_file())
            self.assertFalse(backup.exists())

    def test_failed_createrepo_keeps_current_repository_and_cleans_staging(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "builds"
            repo.mkdir()
            old_rpm = repo / "old.rpm"
            old_rpm.write_bytes(b"old")
            source = root / "new.rpm"
            source.write_bytes(b"new")

            def fake_package_info(path):
                path = Path(path)
                version = "2.0" if path == source else "1.0"
                return ("0", version, "1", "x86_64", path)

            with patch.object(local_repo, "CACHE_DIR", root), \
                 patch.object(local_repo, "REPO_DIR", repo), \
                 patch.object(local_repo, "ensure_repository", return_value="test-key"), \
                 patch.object(local_repo, "package_info", side_effect=fake_package_info), \
                 patch.object(local_repo, "sign_package"), \
                 patch.object(local_repo, "verify_signature"), \
                 patch.object(local_repo, "run", side_effect=subprocess.CalledProcessError(1, "createrepo_c")):
                with self.assertRaises(subprocess.CalledProcessError):
                    local_repo.publish(source)

            self.assertEqual(old_rpm.read_bytes(), b"old")
            self.assertFalse((repo / "new.rpm").exists())
            self.assertEqual(list(root.glob(".builds.new.*")), [])


if __name__ == "__main__":
    unittest.main()
