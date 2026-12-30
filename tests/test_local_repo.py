# SPDX-License-Identifier: GPL-3.0-only
# Copyright (C) 2026 Ehab El-Gedawy
import importlib.util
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


    def test_repository_metadata_is_readable_to_unprivileged_users(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory) / "builds"
            repodata = repo / "repodata"
            repodata.mkdir(parents=True, mode=0o700)
            metadata = repodata / "repomd.xml"
            metadata.write_text("metadata", encoding="utf-8")
            metadata.chmod(0o600)
            repodata.chmod(0o700)
            repo.chmod(0o700)

            with patch.object(local_repo, "REPO_DIR", repo), \
                 patch.object(local_repo, "run") as run:
                local_repo.refresh_repository_metadata()

            run.assert_called_once_with(["createrepo_c", "--database", repo])
            self.assertEqual(repo.stat().st_mode & 0o777, 0o755)
            self.assertEqual(repodata.stat().st_mode & 0o777, 0o755)
            self.assertEqual(metadata.stat().st_mode & 0o777, 0o644)

    def test_failed_createrepo_removes_only_the_new_package(self):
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
                version = "2.0" if path == source or path.name == "new.rpm" else "1.0"
                return ("0", version, "1", "x86_64", path)

            with patch.object(local_repo, "REPO_DIR", repo), \
                 patch.object(local_repo, "ensure_repository", return_value="test-key"), \
                 patch.object(local_repo, "package_info", side_effect=fake_package_info), \
                 patch.object(local_repo, "sign_package"), \
                 patch.object(local_repo, "verify_signature"), \
                 patch.object(local_repo, "run", side_effect=subprocess.CalledProcessError(1, "createrepo_c")):
                with self.assertRaises(subprocess.CalledProcessError):
                    local_repo.publish(source)

            self.assertEqual(old_rpm.read_bytes(), b"old")
            self.assertFalse((repo / "new.rpm").exists())

    def test_failed_metadata_refresh_after_pruning_restores_older_packages(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "builds"
            repo.mkdir()
            old_rpms = []
            for version in ("1.0", "2.0"):
                path = repo / f"claude-{version}.rpm"
                path.write_bytes(version.encode())
                old_rpms.append(path)
            source = root / "claude-3.0.rpm"
            source.write_bytes(b"3.0")

            def fake_package_info(path):
                path = Path(path)
                version = path.name.split("-")[1].removesuffix(".rpm")
                return ("0", version, "1", "x86_64", path)

            def createrepo(command):
                if createrepo.call_count == 1:
                    createrepo.call_count += 1
                    raise subprocess.CalledProcessError(1, command)
                createrepo.call_count += 1
                repodata = repo / "repodata"
                repodata.mkdir(exist_ok=True)
                (repodata / "repomd.xml").write_text("metadata", encoding="utf-8")
            createrepo.call_count = 0

            with patch.object(local_repo, "REPO_DIR", repo), \
                 patch.object(local_repo, "CACHE_DIR", root), \
                 patch.object(local_repo, "ensure_repository", return_value="test-key"), \
                 patch.object(local_repo, "package_info", side_effect=fake_package_info), \
                 patch.object(local_repo, "sign_package"), \
                 patch.object(local_repo, "verify_signature"), \
                 patch.object(local_repo, "run", side_effect=createrepo):
                with self.assertRaises(subprocess.CalledProcessError):
                    local_repo.publish(source)

            self.assertTrue(all(path.is_file() for path in old_rpms))
            self.assertTrue((repo / source.name).is_file())
            self.assertEqual(sorted(path.name for path in repo.glob("*.rpm")),
                             ["claude-1.0.rpm", "claude-2.0.rpm", "claude-3.0.rpm"])
            self.assertEqual(list(root.glob(".claude-desktop-manager-prune-*")), [])

    def test_successful_publish_keeps_latest_two_and_refreshes_metadata_after_pruning(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "builds"
            repo.mkdir()
            old_rpms = []
            for version in ("1.0", "2.0"):
                path = repo / f"claude-{version}.rpm"
                path.write_bytes(version.encode())
                old_rpms.append(path)
            source = root / "claude-3.0.rpm"
            source.write_bytes(b"3.0")

            def fake_package_info(path):
                path = Path(path)
                version = path.name.split("-")[1].removesuffix(".rpm")
                return ("0", version, "1", "x86_64", path)

            def createrepo(command):
                repodata = repo / "repodata"
                repodata.mkdir(exist_ok=True)
                (repodata / "repomd.xml").write_text("metadata", encoding="utf-8")

            with patch.object(local_repo, "REPO_DIR", repo), \
                 patch.object(local_repo, "CACHE_DIR", root), \
                 patch.object(local_repo, "ensure_repository", return_value="test-key"), \
                 patch.object(local_repo, "package_info", side_effect=fake_package_info), \
                 patch.object(local_repo, "sign_package"), \
                 patch.object(local_repo, "verify_signature"), \
                 patch.object(local_repo, "run", side_effect=createrepo) as run:
                local_repo.publish(source)

            self.assertFalse(old_rpms[0].exists())
            self.assertTrue(old_rpms[1].exists())
            self.assertTrue((repo / "claude-3.0.rpm").is_file())
            self.assertEqual(run.call_count, 2)
            self.assertEqual(run.call_args_list[0].args[0], ["createrepo_c", "--database", repo])
            self.assertEqual(run.call_args_list[1].args[0], ["createrepo_c", "--database", repo])


if __name__ == "__main__":
    unittest.main()
