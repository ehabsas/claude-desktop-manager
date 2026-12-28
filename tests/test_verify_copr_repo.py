# SPDX-License-Identifier: GPL-3.0-only
# Copyright (C) 2026 Ehab El-Gedawy

import bz2
import gzip
import hashlib
import importlib.util
import lzma
import unittest
import urllib.error
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import MagicMock, patch

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "verify-copr-repo.py"
SPEC = importlib.util.spec_from_file_location("verify_copr_repo", SCRIPT_PATH)
if SPEC is None or SPEC.loader is None:
    raise ImportError(f"Could not load COPR verifier from {SCRIPT_PATH}")
VERIFIER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(VERIFIER)

REPO_NS = "http://linux.duke.edu/metadata/repo"
COMMON_NS = "http://linux.duke.edu/metadata/common"


def make_repository_documents(version="1.0.0", release="9.fc44", arch="noarch"):
    primary = (
        f'<metadata xmlns="{COMMON_NS}"><package type="rpm">'
        "<name>claude-desktop-manager</name>"
        f'<arch>{arch}</arch><version epoch="0" ver="{version}" rel="{release}"/>'
        '<location href="Packages/c/claude-desktop-manager.rpm"/>'
        "</package></metadata>"
    ).encode()
    digest = hashlib.sha256(primary).hexdigest()
    repomd = (
        f'<repomd xmlns="{REPO_NS}"><data type="primary">'
        f'<checksum type="sha256">{digest}</checksum><size>{len(primary)}</size>'
        '<location href="repodata/primary.xml"/></data></repomd>'
    ).encode()
    return repomd, primary


class PrimaryMetadataCompressionTests(unittest.TestCase):
    def setUp(self):
        self.xml = b"<?xml version='1.0'?><metadata/>"

    def test_gzip_metadata(self):
        self.assertEqual(VERIFIER.decompress_metadata(gzip.compress(self.xml), "https://repo/primary.xml.gz"), self.xml)

    def test_xz_metadata(self):
        self.assertEqual(VERIFIER.decompress_metadata(lzma.compress(self.xml), "https://repo/primary.xml.xz"), self.xml)

    def test_bzip2_metadata(self):
        self.assertEqual(VERIFIER.decompress_metadata(bz2.compress(self.xml), "https://repo/primary.xml.bz2"), self.xml)

    def test_uncompressed_xml_metadata(self):
        self.assertEqual(VERIFIER.decompress_metadata(self.xml, "https://repo/primary.xml"), self.xml)

    @patch("subprocess.run")
    def test_zstd_metadata(self, run):
        run.return_value.stdout = self.xml
        self.assertEqual(VERIFIER.decompress_metadata(b"compressed", "https://repo/primary.xml.zst"), self.xml)
        run.assert_called_once()

    @patch("subprocess.run")
    @patch("tempfile.NamedTemporaryFile")
    def test_zchunk_metadata(self, temporary_file, run):
        temporary_file.return_value.__enter__.return_value.name = "/tmp/primary.xml.zck"
        run.return_value.stdout = self.xml
        self.assertEqual(VERIFIER.decompress_metadata(b"compressed", "https://repo/primary.xml.zck"), self.xml)
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0][:2], ["unzck", "-c"])

    def test_unknown_compression_fails_clearly(self):
        with self.assertRaisesRegex(RuntimeError, "Unsupported primary metadata compression"):
            VERIFIER.decompress_metadata(b"data", "https://repo/primary.xml.unknown")


class RepositoryIntegrityTests(unittest.TestCase):
    def test_checksum_and_size_are_verified(self):
        repomd, primary = make_repository_documents()
        VERIFIER.verify_metadata_checksum(ET.fromstring(repomd), primary, "https://repo/primary.xml")

    def test_checksum_mismatch_fails(self):
        repomd, primary = make_repository_documents()
        with self.assertRaisesRegex(RuntimeError, "checksum mismatch"):
            VERIFIER.verify_metadata_checksum(ET.fromstring(repomd), primary + b"!", "https://repo/primary.xml")

    def test_size_mismatch_fails(self):
        repomd, primary = make_repository_documents()
        root = ET.fromstring(repomd)
        root.find(f"{{{REPO_NS}}}data/{{{REPO_NS}}}size").text = str(len(primary) + 1)
        with self.assertRaisesRegex(RuntimeError, "size mismatch"):
            VERIFIER.verify_metadata_checksum(root, primary, "https://repo/primary.xml")

    def test_missing_checksum_fails(self):
        root = ET.fromstring(f'<repomd xmlns="{REPO_NS}"><data type="primary"><location href="p.xml"/></data></repomd>')
        with self.assertRaisesRegex(RuntimeError, "checksum is missing"):
            VERIFIER.verify_metadata_checksum(root, b"data", "https://repo/p.xml")

    def test_unsupported_checksum_fails(self):
        root = ET.fromstring(
            f'<repomd xmlns="{REPO_NS}"><data type="primary"><checksum type="madeup">abc</checksum></data></repomd>'
        )
        with self.assertRaisesRegex(RuntimeError, "Unsupported primary metadata checksum"):
            VERIFIER.verify_metadata_checksum(root, b"data", "https://repo/p.xml")

    def test_external_repository_url_is_rejected(self):
        with self.assertRaisesRegex(RuntimeError, "unsafe external URL"):
            VERIFIER.repository_url("https://repo.example/results/", "https://evil.example/package.rpm")


class RepositoryPackageVerificationTests(unittest.TestCase):
    def run_repository(self, *, version="1.0.0", release="9.fc44", arch="noarch"):
        repomd, primary = make_repository_documents(version, release, arch)

        def fake_fetch(url, method="GET", headers=None, read_limit=None):
            if url.endswith("repomd.xml"):
                return repomd
            if "primary.xml" in url:
                return primary
            if url.endswith(".rpm"):
                return b"R"[:read_limit] if read_limit is not None else b"R"
            raise AssertionError(f"Unexpected URL: {url}")

        with patch.object(VERIFIER, "fetch", side_effect=fake_fetch):
            VERIFIER.verify_repository("44", "x86_64", "1.0.0", "9")

    def test_exact_package_and_get_download_are_verified(self):
        repomd, primary = make_repository_documents()
        seen = []

        def fake_fetch(url, method="GET", headers=None, read_limit=None):
            seen.append((url, method, headers, read_limit))
            if url.endswith("repomd.xml"):
                return repomd
            if "primary.xml" in url:
                return primary
            return b"R"

        with patch.object(VERIFIER, "fetch", side_effect=fake_fetch):
            VERIFIER.verify_repository("44", "x86_64", "1.0.0", "9")
        self.assertEqual(seen[-1][1], "GET")
        self.assertEqual(seen[-1][2]["Range"], "bytes=0-0")
        self.assertEqual(seen[-1][3], 1)

    def test_wrong_version_fails(self):
        with self.assertRaisesRegex(RuntimeError, "found 0"):
            self.run_repository(version="2.0.0")

    def test_wrong_release_fails(self):
        with self.assertRaisesRegex(RuntimeError, "found 0"):
            self.run_repository(release="8.fc44")

    def test_wrong_architecture_fails(self):
        with self.assertRaisesRegex(RuntimeError, "found 0"):
            self.run_repository(arch="x86_64")

    def test_duplicate_package_fails(self):
        repomd, primary = make_repository_documents()
        package = primary.split(b"<package", 1)[1].split(b"</package>", 1)[0]
        duplicated = primary.replace(b"</metadata>", b"<package" + package + b"</package></metadata>")
        repomd = repomd.replace(hashlib.sha256(primary).hexdigest().encode(), hashlib.sha256(duplicated).hexdigest().encode())
        repomd = repomd.replace(f"<size>{len(primary)}</size>".encode(), f"<size>{len(duplicated)}</size>".encode())

        def fake_fetch(url, method="GET", headers=None, read_limit=None):
            if url.endswith("repomd.xml"):
                return repomd
            return duplicated

        with patch.object(VERIFIER, "fetch", side_effect=fake_fetch):
            with self.assertRaisesRegex(RuntimeError, "found 2"):
                VERIFIER.verify_repository("44", "x86_64", "1.0.0", "9")

    def test_empty_rpm_response_fails(self):
        with patch.object(VERIFIER, "fetch", return_value=b""):
            with self.assertRaisesRegex(RuntimeError, "empty response"):
                VERIFIER.check_rpm_download("https://repo/package.rpm")


class FetchBehaviorTests(unittest.TestCase):
    @patch("urllib.request.urlopen")
    def test_fetch_uses_get_range_and_standard_redirect_handler(self, urlopen):
        response = MagicMock()
        response.__enter__.return_value.read.return_value = b"R"
        urlopen.return_value = response
        result = VERIFIER.fetch(
            "https://repo.example/package.rpm",
            headers={"Range": "bytes=0-0"},
            read_limit=1,
        )
        self.assertEqual(result, b"R")
        request = urlopen.call_args.args[0]
        self.assertEqual(request.get_method(), "GET")
        self.assertEqual(request.get_header("Range"), "bytes=0-0")


class RepositoryPropagationTests(unittest.TestCase):
    def test_missing_metadata_retries_then_succeeds(self):
        calls = []

        def verify(fedora, architecture, version, release):
            calls.append((fedora, architecture))
            if len(calls) <= 2:
                raise urllib.error.HTTPError("https://repo", 404, "not ready", {}, None)

        with patch.object(VERIFIER, "verify_repository", side_effect=verify), patch.object(VERIFIER.time, "sleep"):
            VERIFIER.verify_all("1.0.0", "9", timeout=30, interval=1)
        self.assertEqual(len(calls), 6)

    def test_non_retryable_http_error_fails_immediately(self):
        error = urllib.error.HTTPError("https://repo", 403, "forbidden", {}, None)
        with patch.object(VERIFIER, "verify_repository", side_effect=error):
            with self.assertRaisesRegex(RuntimeError, "non-retryable"):
                VERIFIER.verify_all("1.0.0", "9", timeout=30, interval=1)

    def test_timeout_reports_unavailable_repositories(self):
        with patch.object(VERIFIER, "verify_repository", side_effect=RuntimeError("metadata missing")), patch.object(
            VERIFIER.time, "monotonic", side_effect=[0, 0, 2]
        ), patch.object(VERIFIER.time, "sleep"):
            with self.assertRaisesRegex(RuntimeError, "Timed out"):
                VERIFIER.verify_all("1.0.0", "9", timeout=1, interval=1)


if __name__ == "__main__":
    unittest.main()
