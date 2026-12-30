# SPDX-License-Identifier: GPL-3.0-only
# Copyright (C) 2026 Ehab El-Gedawy

import bz2
import gzip
import hashlib
import importlib.util
import io
import lzma
import socket
import time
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
RPM_MAGIC = b"\xed\xab\xee\xdb"
SAMPLE_XML = b"<?xml version='1.0'?><metadata/>"
RPM_FIXTURE = RPM_MAGIC + b"fixture-rpm"
RPM_FIXTURE_SHA256 = hashlib.sha256(RPM_FIXTURE).hexdigest()


def make_repository_documents(version="1.0.0", release="9.fc44", arch="noarch"):
    primary = (
        f'<metadata xmlns="{COMMON_NS}"><package type="rpm">'
        "<name>claude-desktop-manager</name>"
        f'<arch>{arch}</arch><version epoch="0" ver="{version}" rel="{release}"/>'
        '<location href="Packages/c/claude-desktop-manager.rpm"/>'
        f'<checksum type="sha256">{RPM_FIXTURE_SHA256}</checksum>'
        f'<size package="{len(RPM_FIXTURE)}" installed="{len(RPM_FIXTURE)}" archive="{len(RPM_FIXTURE)}"/>'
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
        self.xml = SAMPLE_XML

    def test_gzip_metadata(self):
        self.assertEqual(
            VERIFIER.decompress_metadata(gzip.compress(self.xml), "https://repo/primary.xml.gz"),
            self.xml,
        )

    def test_gzip_decompression_ignores_stale_default_tempdir(self):
        with patch.object(VERIFIER.tempfile, "tempdir", "/tmp/nonexistent-copr-test-dir"):
            self.assertEqual(
                VERIFIER.decompress_metadata(
                    gzip.compress(self.xml), "https://repo/primary.xml.gz"
                ),
                self.xml,
            )

    def test_xz_metadata(self):
        self.assertEqual(
            VERIFIER.decompress_metadata(lzma.compress(self.xml), "https://repo/primary.xml.xz"),
            self.xml,
        )

    def test_bzip2_metadata(self):
        self.assertEqual(
            VERIFIER.decompress_metadata(bz2.compress(self.xml), "https://repo/primary.xml.bz2"),
            self.xml,
        )

    def test_uncompressed_xml_metadata(self):
        self.assertEqual(
            VERIFIER.decompress_metadata(self.xml, "https://repo/primary.xml"),
            self.xml,
        )

    def test_zstd_metadata(self):
        with patch.object(VERIFIER, "_run_decompressor", return_value=self.xml) as run:
            self.assertEqual(
                VERIFIER.decompress_metadata(b"compressed", "https://repo/primary.xml.zst"),
                self.xml,
            )
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0], ["zstd", "-q", "-d", "-c"])

    def test_zchunk_metadata(self):
        with patch.object(VERIFIER, "_run_decompressor", return_value=self.xml) as run:
            self.assertEqual(
                VERIFIER.decompress_metadata(b"compressed", "https://repo/primary.xml.zck"),
                self.xml,
            )
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0], ["unzck", "-c"])
        self.assertTrue(run.call_args.kwargs["input_path"])

    def test_decompressed_output_limit_is_enforced_during_streaming(self):
        payload = b"metadata payload larger than configured test limit"
        compressed = gzip.compress(payload)
        with patch.object(VERIFIER, "MAX_METADATA_SIZE", 8):
            with self.assertRaisesRegex(
                VERIFIER.RepositoryVerificationError, "exceeds the"
            ):
                VERIFIER.decompress_metadata(
                    compressed, "https://repo/primary.xml.gz"
                )

    def test_compressed_input_limit_is_enforced_before_decompression(self):
        with patch.object(VERIFIER, "MAX_COMPRESSED_METADATA_SIZE", 4):
            with self.assertRaisesRegex(
                VERIFIER.RepositoryVerificationError, "Compressed repository metadata"
            ):
                VERIFIER.decompress_metadata(
                    b"12345", "https://repo/primary.xml.gz"
                )

    def test_unknown_compression_fails_clearly(self):
        with self.assertRaises(VERIFIER.RepositoryVerificationError):
            VERIFIER.decompress_metadata(b"data", "https://repo/primary.xml.unknown")


class RepositoryIntegrityTests(unittest.TestCase):
    def test_checksum_and_size_are_verified(self):
        repomd, primary = make_repository_documents()
        VERIFIER.verify_metadata_checksum(
            ET.fromstring(repomd), primary, "https://repo/primary.xml"
        )

    def test_checksum_mismatch_fails(self):
        repomd, primary = make_repository_documents()
        with self.assertRaisesRegex(VERIFIER.RepositoryVerificationError, "checksum mismatch"):
            VERIFIER.verify_metadata_checksum(
                ET.fromstring(repomd), primary + b"!", "https://repo/primary.xml"
            )

    def test_size_mismatch_fails(self):
        repomd, primary = make_repository_documents()
        root = ET.fromstring(repomd)
        root.find(f"{{{REPO_NS}}}data/{{{REPO_NS}}}size").text = str(len(primary) + 1)
        with self.assertRaisesRegex(VERIFIER.RepositoryVerificationError, "size mismatch"):
            VERIFIER.verify_metadata_checksum(root, primary, "https://repo/primary.xml")

    def test_missing_checksum_fails(self):
        root = ET.fromstring(
            f'<repomd xmlns="{REPO_NS}"><data type="primary"><location href="p.xml"/></data></repomd>'
        )
        with self.assertRaises(VERIFIER.RepositoryVerificationError):
            VERIFIER.verify_metadata_checksum(root, b"data", "https://repo/p.xml")

    def test_unsupported_checksum_fails(self):
        root = ET.fromstring(
            f'<repomd xmlns="{REPO_NS}"><data type="primary">'
            '<checksum type="madeup">abc</checksum></data></repomd>'
        )
        with self.assertRaises(VERIFIER.RepositoryVerificationError):
            VERIFIER.verify_metadata_checksum(root, b"data", "https://repo/p.xml")


class RepositoryUrlValidationTests(unittest.TestCase):
    BASE = "https://repo.example/results/ehabsas/project/fedora-44-x86_64/"

    def test_legitimate_relative_paths(self):
        self.assertEqual(
            VERIFIER.repository_url(self.BASE, "repodata/primary.xml"),
            self.BASE + "repodata/primary.xml",
        )
        self.assertEqual(
            VERIFIER.repository_url(self.BASE, "Packages/c/manager.rpm"),
            self.BASE + "Packages/c/manager.rpm",
        )

    def test_rejects_parent_traversal(self):
        for href in ("../other/file.rpm", "../../project/file.rpm", "%2e%2e/other/file.rpm"):
            with self.subTest(href=href), self.assertRaises(VERIFIER.RepositoryVerificationError):
                VERIFIER.repository_url(self.BASE, href)

    def test_rejects_encoded_traversal_and_separators(self):
        for href in ("%252e%252e/other/file.rpm", "%2e%2e%2fother/file.rpm"):
            with self.subTest(href=href), self.assertRaises(VERIFIER.RepositoryVerificationError):
                VERIFIER.repository_url(self.BASE, href)

    def test_rejects_deeply_nested_encoded_traversal(self):
        encoded_parent = "%2e%2e%2f"
        for _ in range(12):
            encoded_parent = encoded_parent.replace("%", "%25")
        with self.assertRaises(VERIFIER.RepositoryVerificationError):
            VERIFIER.repository_url(self.BASE, encoded_parent + "outside/file.rpm")

    def test_rejects_absolute_same_host_path(self):
        with self.assertRaises(VERIFIER.RepositoryVerificationError):
            VERIFIER.repository_url(self.BASE, "https://repo.example/other-project/file.rpm")
        with self.assertRaises(VERIFIER.RepositoryVerificationError):
            VERIFIER.repository_url(self.BASE, "/results/other-project/file.rpm")

    def test_rejects_similar_repository_prefix(self):
        with self.assertRaises(VERIFIER.RepositoryVerificationError):
            VERIFIER.repository_url(
                self.BASE,
                "https://repo.example/results/ehabsas/project/fedora-44-x86_64-evil/file.rpm",
            )

    def test_rejects_wrong_origin_port_and_userinfo(self):
        for href in (
            "https://evil.example/file.rpm",
            "https://repo.example:444/file.rpm",
            "//repo.example:444/file.rpm",
            "https://user@repo.example/file.rpm",
        ):
            with self.subTest(href=href), self.assertRaises(VERIFIER.RepositoryVerificationError):
                VERIFIER.repository_url(self.BASE, href)

    def test_rejects_query_fragment_and_backslash(self):
        for href in ("file.rpm?download=1", "file.rpm#fragment", "folder\\file.rpm"):
            with self.subTest(href=href), self.assertRaises(VERIFIER.RepositoryVerificationError):
                VERIFIER.repository_url(self.BASE, href)


class RepositoryPackageVerificationTests(unittest.TestCase):
    def run_repository(self, *, version="1.0.0", release="9.fc44", arch="noarch"):
        repomd, primary = make_repository_documents(version, release, arch)

        def fake_fetch(url, method="GET", headers=None, read_limit=None, deadline=None, repository_base=None, max_bytes=None):
            return repomd if url.endswith("repomd.xml") else primary

        with patch.object(VERIFIER, "fetch", side_effect=fake_fetch), patch.object(
            VERIFIER, "verify_rpm_artifact"
        ):
            VERIFIER.verify_repository("44", "x86_64", "1.0.0", "9")

    def test_exact_package_checksum_size_and_header_identity_are_verified(self):
        repomd, primary = make_repository_documents()
        base = (
            "https://download.copr.fedorainfracloud.org/results/"
            "ehabsas/claude-desktop-manager/fedora-44-x86_64/"
        )
        expected_url = base + "Packages/c/claude-desktop-manager.rpm"

        def fake_fetch(url, method="GET", headers=None, read_limit=None, deadline=None, repository_base=None, max_bytes=None):
            return repomd if url.endswith("repomd.xml") else primary

        with patch.object(VERIFIER, "fetch", side_effect=fake_fetch), patch.object(
            VERIFIER, "verify_rpm_artifact"
        ) as verify_rpm:
            VERIFIER.verify_repository("44", "x86_64", "1.0.0", "9", deadline=9999999999)

        verify_rpm.assert_called_once_with(
            expected_url,
            RPM_FIXTURE_SHA256,
            len(RPM_FIXTURE),
            ("claude-desktop-manager", "1.0.0", "9.fc44", "noarch"),
            deadline=9999999999,
            repository_base=base,
        )

    def test_wrong_version_fails_as_permanent_identity_error(self):
        with self.assertRaises(VERIFIER.RepositoryVerificationError):
            self.run_repository(version="2.0.0")

    def test_wrong_release_fails_as_permanent_identity_error(self):
        with self.assertRaises(VERIFIER.RepositoryVerificationError):
            self.run_repository(release="8.fc44")

    def test_wrong_architecture_fails_as_permanent_identity_error(self):
        with self.assertRaises(VERIFIER.RepositoryVerificationError):
            self.run_repository(arch="x86_64")

    def test_duplicate_package_fails(self):
        repomd, primary = make_repository_documents()
        package = primary.split(b"<package", 1)[1].split(b"</package>", 1)[0]
        duplicated = primary.replace(
            b"</metadata>", b"<package" + package + b"</package></metadata>"
        )
        repomd = repomd.replace(
            hashlib.sha256(primary).hexdigest().encode(),
            hashlib.sha256(duplicated).hexdigest().encode(),
        )
        repomd = repomd.replace(
            f"<size>{len(primary)}</size>".encode(),
            f"<size>{len(duplicated)}</size>".encode(),
        )

        def fake_fetch(url, method="GET", headers=None, read_limit=None, deadline=None, repository_base=None, max_bytes=None):
            return repomd if url.endswith("repomd.xml") else duplicated

        with patch.object(VERIFIER, "fetch", side_effect=fake_fetch):
            with self.assertRaises(VERIFIER.RepositoryVerificationError):
                VERIFIER.verify_repository("44", "x86_64", "1.0.0", "9")

    def test_missing_package_is_retryable(self):
        empty_primary = f'<metadata xmlns="{COMMON_NS}"/>'.encode()
        digest = hashlib.sha256(empty_primary).hexdigest()
        repomd = (
            f'<repomd xmlns="{REPO_NS}"><data type="primary">'
            f'<checksum type="sha256">{digest}</checksum><size>{len(empty_primary)}</size>'
            '<location href="repodata/primary.xml"/></data></repomd>'
        ).encode()

        def fake_fetch(url, method="GET", headers=None, read_limit=None, deadline=None, repository_base=None, max_bytes=None):
            return repomd if url.endswith("repomd.xml") else empty_primary

        with patch.object(VERIFIER, "fetch", side_effect=fake_fetch):
            with self.assertRaises(VERIFIER.RepositoryNotReady):
                VERIFIER.verify_repository("44", "x86_64", "1.0.0", "9")


class FetchBehaviorTests(unittest.TestCase):
    @patch("urllib.request.urlopen")
    def test_fetch_uses_get_range_and_deadline_timeout(self, urlopen):
        response = MagicMock()
        response.__enter__.return_value.read1.side_effect = [RPM_MAGIC, b""]
        urlopen.return_value = response
        with patch.object(VERIFIER.time, "monotonic", return_value=100):
            result = VERIFIER.fetch(
                "https://repo.example/package.rpm",
                headers={"Range": "bytes=0-3"},
                read_limit=4,
                deadline=103,
            )
        self.assertEqual(result, RPM_MAGIC)
        request = urlopen.call_args.args[0]
        self.assertEqual(request.get_method(), "GET")
        self.assertEqual(request.get_header("Range"), "bytes=0-3")
        self.assertEqual(urlopen.call_args.kwargs["timeout"], 3)

    @patch("urllib.request.urlopen")
    def test_fetch_refuses_to_start_after_deadline(self, urlopen):
        with patch.object(VERIFIER.time, "monotonic", return_value=200):
            with self.assertRaises(TimeoutError):
                VERIFIER.fetch("https://repo.example/file", deadline=199)
        urlopen.assert_not_called()

    @patch("urllib.request.urlopen")
    def test_fetch_rejects_response_over_byte_limit(self, urlopen):
        response = MagicMock()
        response.__enter__.return_value.read1.side_effect = [b"1234"]
        urlopen.return_value = response
        with self.assertRaisesRegex(
            VERIFIER.RepositoryVerificationError, "exceeds the 3-byte limit"
        ):
            VERIFIER.fetch("https://repo.example/file", max_bytes=3)



    def test_fetch_enforces_deadline_between_trickled_metadata_chunks(self):
        class SlowResponse(io.BytesIO):
            def geturl(self):
                return "https://repo.example/repodata/primary.xml"

            def read1(self, amount=-1):
                time.sleep(0.02)
                return super().read1(min(amount, 1))

            def read(self, *args, **kwargs):
                raise AssertionError("fetch() must use partial response reads")

        for read_options in ({"max_bytes": 64}, {"read_limit": 64}):
            with self.subTest(read_options=read_options), patch(
                "urllib.request.urlopen",
                return_value=SlowResponse(b"abcdef"),
            ):
                deadline = time.monotonic() + 0.005
                with self.assertRaises(VERIFIER.RepositoryDeadlineExceeded):
                    VERIFIER.fetch(
                        "https://repo.example/repodata/primary.xml",
                        deadline=deadline,
                        **read_options,
                    )

class RepositoryPropagationTests(unittest.TestCase):
    def test_missing_metadata_retries_then_succeeds(self):
        calls = []

        def verify(fedora, architecture, version, release, deadline=None):
            calls.append((fedora, architecture, deadline))
            if len(calls) <= 2:
                raise urllib.error.HTTPError("https://repo", 404, "not ready", {}, None)

        with patch.object(VERIFIER, "verify_repository", side_effect=verify), patch.object(
            VERIFIER.time, "sleep"
        ):
            VERIFIER.verify_all("1.0.0", "9", timeout=30, interval=1)
        self.assertEqual(len(calls), 6)
        self.assertTrue(all(call[2] is not None for call in calls))

    def test_http_error_response_is_closed_and_permanent_http_fails(self):
        error = urllib.error.HTTPError(
            "https://repo", 403, "forbidden", {}, io.BytesIO(b"forbidden")
        )
        with patch.object(VERIFIER, "verify_repository", side_effect=error):
            with self.assertRaises(VERIFIER.RepositoryVerificationError):
                VERIFIER.verify_all("1.0.0", "9", timeout=30, interval=1)
        self.assertIsNotNone(error.fp)
        self.assertTrue(error.fp.closed)

    def test_integrity_failure_fails_immediately_without_sleep(self):
        error = VERIFIER.RepositoryVerificationError("checksum mismatch")
        with patch.object(VERIFIER, "verify_repository", side_effect=error), patch.object(
            VERIFIER.time, "sleep"
        ) as sleep:
            with self.assertRaisesRegex(VERIFIER.RepositoryVerificationError, "checksum mismatch"):
                VERIFIER.verify_all("1.0.0", "9", timeout=30, interval=1)
        sleep.assert_not_called()

    def test_transient_failure_retries_then_succeeds(self):
        calls = []

        def verify(fedora, architecture, version, release, deadline=None):
            calls.append((fedora, architecture))
            if len(calls) == 1:
                raise VERIFIER.RepositoryNotReady("metadata not propagated")

        with patch.object(VERIFIER, "verify_repository", side_effect=verify), patch.object(
            VERIFIER.time, "sleep"
        ):
            VERIFIER.verify_all("1.0.0", "9", timeout=30, interval=1)
        self.assertEqual(len(calls), 5)

    def test_socket_timeout_is_retryable_not_a_shared_deadline_failure(self):
        calls = []

        def verify(fedora, architecture, version, release, deadline=None):
            calls.append((fedora, architecture))
            if len(calls) == 1:
                raise socket.timeout("single request timed out")

        with patch.object(VERIFIER, "verify_repository", side_effect=verify), patch.object(
            VERIFIER.time, "sleep"
        ):
            VERIFIER.verify_all("1.0.0", "9", timeout=30, interval=1)
        self.assertEqual(len(calls), 5)


    def test_corrupt_xml_and_compression_fail_without_retry(self):
        for error in (ET.ParseError("bad xml"), gzip.BadGzipFile("bad gzip")):
            with self.subTest(error=type(error).__name__), patch.object(
                VERIFIER, "verify_repository", side_effect=error
            ), patch.object(VERIFIER.time, "sleep") as sleep:
                with self.assertRaises(type(error)):
                    VERIFIER.verify_all("1.0.0", "9", timeout=30, interval=1)
                sleep.assert_not_called()

    def test_deadline_is_checked_before_starting_each_repository(self):
        with patch.object(VERIFIER.time, "monotonic", side_effect=[10, 12]), patch.object(
            VERIFIER, "verify_repository"
        ) as verify:
            with self.assertRaises(TimeoutError):
                VERIFIER.verify_all("1.0.0", "9", timeout=1, interval=1)
        verify.assert_not_called()

    def test_redirect_handler_allows_same_repository_target(self):
        base = "https://repo.example/results/project/fedora-44-x86_64/"
        handler = VERIFIER._RepositoryRedirectHandler(base)
        request = handler.redirect_request(
            VERIFIER.urllib.request.Request(base + "file"),
            MagicMock(), 302, "Found", {}, base + "redirected/file"
        )
        self.assertEqual(request.full_url, base + "redirected/file")

    def test_redirect_handler_allows_official_copr_pulp_mirror(self):
        base = (
            "https://download.copr.fedorainfracloud.org/results/"
            "ehabsas/claude-desktop-manager/fedora-45-aarch64/"
        )
        target = (
            "https://packages.redhat.com/api/pulp-content/public-copr/"
            "ehabsas/claude-desktop-manager/fedora-45-aarch64/repodata/repomd.xml"
        )
        handler = VERIFIER._RepositoryRedirectHandler(base)
        request = handler.redirect_request(
            VERIFIER.urllib.request.Request(base + "repodata/repomd.xml"),
            MagicMock(), 302, "Found", {}, target
        )
        self.assertEqual(request.full_url, target)

    def test_redirect_handler_rejects_untrusted_pulp_targets(self):
        base = (
            "https://download.copr.fedorainfracloud.org/results/"
            "ehabsas/claude-desktop-manager/fedora-45-aarch64/"
        )
        handler = VERIFIER._RepositoryRedirectHandler(base)
        targets = (
            "https://evil.example/api/pulp-content/public-copr/"
            "ehabsas/claude-desktop-manager/fedora-45-aarch64/file",
            "https://packages.redhat.com/api/pulp-content/public-copr/"
            "other/project/fedora-45-aarch64/file",
            "https://packages.redhat.com/api/pulp-content/public-copr/"
            "ehabsas/claude-desktop-manager/fedora-44-aarch64/file",
            "https://packages.redhat.com:444/api/pulp-content/public-copr/"
            "ehabsas/claude-desktop-manager/fedora-45-aarch64/file",
            "https://packages.redhat.com.evil.example/api/pulp-content/public-copr/"
            "ehabsas/claude-desktop-manager/fedora-45-aarch64/file",
        )
        for target in targets:
            with self.subTest(target=target), self.assertRaises(
                VERIFIER.RepositoryVerificationError
            ):
                handler.redirect_request(
                    VERIFIER.urllib.request.Request(base + "file"),
                    MagicMock(), 302, "Found", {}, target
                )

    def test_redirect_handler_rejects_external_or_out_of_path_target(self):
        base = "https://repo.example/results/project/fedora-44-x86_64/"
        handler = VERIFIER._RepositoryRedirectHandler(base)
        deeply_encoded_parent = "%2e%2e%2f"
        for _ in range(12):
            deeply_encoded_parent = deeply_encoded_parent.replace("%", "%25")
        for target in (
            "https://evil.example/results/project/fedora-44-x86_64/file",
            "https://repo.example/results/other-project/file",
            "https://repo.example/results/project/fedora-44-x86_64/%2e%2e/other/file",
            "https://repo.example/results/project/fedora-44-x86_64/%252e%252e/other/file",
            "https://repo.example/results/project/fedora-44-x86_64/" + deeply_encoded_parent + "other/file",
        ):
            with self.subTest(target=target), self.assertRaises(
                VERIFIER.RepositoryVerificationError
            ):
                handler.redirect_request(
                    VERIFIER.urllib.request.Request(base + "file"),
                    MagicMock(), 302, "Found", {}, target
                )

    def test_zstd_decompression_receives_shared_deadline(self):
        with patch.object(VERIFIER, "_run_decompressor", return_value=SAMPLE_XML) as run:
            self.assertEqual(
                VERIFIER.decompress_metadata(
                    b"compressed", "https://repo/primary.xml.zst", deadline=123
                ),
                SAMPLE_XML,
            )
        self.assertEqual(run.call_args.args[2], 123)

    def test_zstd_decompression_timeout_is_reported(self):
        with patch.object(
            VERIFIER, "_run_decompressor",
            side_effect=VERIFIER.RepositoryDeadlineExceeded("expired"),
        ):
            with self.assertRaises(TimeoutError):
                VERIFIER.decompress_metadata(
                    b"compressed", "https://repo/primary.xml.zst", deadline=123
                )

    def test_timeout_is_shared_with_each_repository(self):
        deadlines = []

        def verify(fedora, architecture, version, release, deadline=None):
            deadlines.append(deadline)
            raise VERIFIER.RepositoryNotReady("not ready")

        with patch.object(VERIFIER, "verify_repository", side_effect=verify), patch.object(
            VERIFIER.time, "monotonic", side_effect=[10, 10, 12, 12]
        ), patch.object(VERIFIER.time, "sleep"):
            with self.assertRaises(TimeoutError):
                VERIFIER.verify_all("1.0.0", "9", timeout=1, interval=1)
        self.assertEqual(deadlines, [11])



class SignedCoprPulpRedirectTests(unittest.TestCase):
    BASE = (
        "https://download.copr.fedorainfracloud.org/results/"
        "ehabsas/claude-desktop-manager/fedora-45-aarch64/"
    )
    PULP_URL = (
        "https://packages.redhat.com/api/pulp-content/public-copr/"
        "ehabsas/claude-desktop-manager/fedora-45-aarch64/repodata/repomd.xml"
    )
    S3_URL = (
        "https://copr-pulp-prod.s3.amazonaws.com/artifact/"
        "0192c408-7ef8-7dbc-8f58-7f9fcd26a040/8d/"
        "b95f28cd8f46225f8f27cd648cb4a3bbd21f136f974a47de5f8b95effcde83"
        "?response-content-disposition=attachment%3Bfilename%3Drepomd.xml"
        "&response-content-type=text%2Fxml"
        "&response-cache-control=no-cache"
        "&AWSAccessKeyId=AKIATESTACCESSKEY123"
        "&Signature=dGVzdC1zaWduYXR1cmU%3D"
        "&Expires=1798644516"
    )

    def test_allows_pulp_redirect_to_the_exact_signed_copr_s3_artifact(self):
        handler = VERIFIER._RepositoryRedirectHandler(self.BASE)
        request = handler.redirect_request(
            VERIFIER.urllib.request.Request(self.PULP_URL),
            MagicMock(), 302, "Found", {}, self.S3_URL,
        )
        self.assertEqual(request.full_url, self.S3_URL)
        self.assertEqual(handler.redirect_sources[self.S3_URL], self.PULP_URL)
        VERIFIER._validate_response_url(
            self.S3_URL, self.BASE, previous_url=self.PULP_URL
        )

    def test_fetch_accepts_signed_s3_final_url_after_trusted_pulp_redirect(self):
        handler_instances = []
        pulp_url = self.PULP_URL
        s3_url = self.S3_URL

        class RedirectedResponse(io.BytesIO):
            def __init__(self, payload, final_url):
                super().__init__(payload)
                self.final_url = final_url

            def geturl(self):
                return self.final_url

        class FakeOpener:
            def __init__(self, handler):
                self.handler = handler

            def open(self, request, timeout):
                pulp_request = self.handler.redirect_request(
                    request, MagicMock(), 302, "Found", {}, pulp_url
                )
                self.handler.redirect_request(
                    pulp_request, MagicMock(), 302, "Found", {}, s3_url
                )
                return RedirectedResponse(b"test", s3_url)

        def build_opener(handler):
            handler_instances.append(handler)
            return FakeOpener(handler)

        with patch.object(
            VERIFIER.urllib.request, "build_opener", side_effect=build_opener
        ):
            result = VERIFIER.fetch(
                self.BASE + "repodata/repomd.xml",
                read_limit=4,
                repository_base=self.BASE,
            )
        self.assertEqual(result, b"test")
        self.assertEqual(
            handler_instances[0].redirect_sources[s3_url], pulp_url
        )

    def test_rejects_direct_s3_redirect_without_a_trusted_pulp_hop(self):
        handler = VERIFIER._RepositoryRedirectHandler(self.BASE)
        with self.assertRaises(VERIFIER.RepositoryVerificationError):
            handler.redirect_request(
                VERIFIER.urllib.request.Request(self.BASE + "repodata/repomd.xml"),
                MagicMock(), 302, "Found", {}, self.S3_URL,
            )
        with self.assertRaises(VERIFIER.RepositoryVerificationError):
            VERIFIER._validate_response_url(self.S3_URL, self.BASE)

    def test_rejects_s3_redirect_from_another_pulp_repository(self):
        wrong_pulp_url = (
            "https://packages.redhat.com/api/pulp-content/public-copr/"
            "ehabsas/claude-desktop-manager/fedora-44-aarch64/repodata/repomd.xml"
        )
        for source in (wrong_pulp_url, self.PULP_URL + "?unexpected=1"):
            with self.subTest(source=source), self.assertRaises(
                VERIFIER.RepositoryVerificationError
            ):
                VERIFIER._validate_response_url(
                    self.S3_URL, self.BASE, previous_url=source
                )

    def test_rejects_malformed_signed_s3_urls(self):
        invalid_urls = (
            self.S3_URL.replace("&Signature=dGVzdC1zaWduYXR1cmU%3D", ""),
            self.S3_URL + "&Signature=duplicate",
            self.S3_URL + "&unexpected=https%3A%2F%2Fevil.example",
            self.S3_URL.replace(
                "copr-pulp-prod.s3.amazonaws.com",
                "other-bucket.s3.amazonaws.com",
            ),
            self.S3_URL.replace(
                "/artifact/0192c408-7ef8-7dbc-8f58-7f9fcd26a040/8d/",
                "/artifact/../8d/",
            ),
            self.S3_URL.replace(
                "https://copr-pulp-prod.s3.amazonaws.com/",
                "http://copr-pulp-prod.s3.amazonaws.com/",
            ),
            self.S3_URL.replace(
                "https://copr-pulp-prod.s3.amazonaws.com/",
                "https://copr-pulp-prod.s3.amazonaws.com:444/",
            ),
        )
        for target in invalid_urls:
            with self.subTest(target=target.split("?", 1)[0]), self.assertRaises(
                VERIFIER.RepositoryVerificationError
            ):
                VERIFIER._validate_response_url(
                    target, self.BASE, previous_url=self.PULP_URL
                )

    def test_signed_query_is_redacted_from_redirect_errors(self):
        handler = VERIFIER._RepositoryRedirectHandler(self.BASE)
        with self.assertRaises(VERIFIER.RepositoryVerificationError) as raised:
            handler.redirect_request(
                VERIFIER.urllib.request.Request(self.BASE + "repodata/repomd.xml"),
                MagicMock(), 302, "Found", {}, self.S3_URL,
            )
        self.assertNotIn("dGVzdC1zaWduYXR1cmU", str(raised.exception))
        self.assertNotIn("AWSAccessKeyId", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
