# SPDX-License-Identifier: GPL-3.0-only
# Copyright (C) 2026 Ehab El-Gedawy
import hashlib
import importlib.util
import io
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from scripts import deb2rpm, fetch_deb

VERIFIER_PATH = Path(__file__).resolve().parents[1] / "scripts" / "verify-copr-repo.py"
VERIFIER_SPEC = importlib.util.spec_from_file_location("verify_copr_repo_security_tests", VERIFIER_PATH)
if VERIFIER_SPEC is None or VERIFIER_SPEC.loader is None:
    raise ImportError(f"Could not load COPR verifier from {VERIFIER_PATH}")
VERIFIER = importlib.util.module_from_spec(VERIFIER_SPEC)
VERIFIER_SPEC.loader.exec_module(VERIFIER)


class FakeResponse(io.BytesIO):
    def __init__(self, payload, url="https://repo.example/package"):
        super().__init__(payload)
        self.url = url
        self.headers = {}

    def geturl(self):
        return self.url

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()


class BoundedAptDownloadTests(unittest.TestCase):
    def test_metadata_download_rejects_response_over_configured_limit(self):
        with patch.object(fetch_deb.urllib.request, "urlopen", return_value=FakeResponse(b"1234")):
            with self.assertRaisesRegex(RuntimeError, "exceeds the 3-byte limit"):
                fetch_deb.download_bytes("https://example.invalid/Packages", max_bytes=3,
                                         deadline=time.monotonic() + 10)

    def test_metadata_download_enforces_wall_clock_deadline_during_trickle(self):
        class SlowResponse(FakeResponse):
            def read1(self, amount=-1):
                time.sleep(0.02)
                return super().read1(min(amount, 1))

        with patch.object(fetch_deb.urllib.request, "urlopen", return_value=SlowResponse(b"abcdef")):
            with self.assertRaisesRegex(TimeoutError, "deadline exceeded"):
                fetch_deb.download_bytes("https://example.invalid/Packages", max_bytes=64,
                                          deadline=time.monotonic() + 0.005)

    def test_deb_download_rejects_truncated_signed_size_and_cleans_partial_file(self):
        payload = b"short-deb"
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "package.deb"
            with patch.object(fetch_deb.urllib.request, "urlopen", return_value=FakeResponse(payload)):
                with self.assertRaisesRegex(RuntimeError, "size mismatch"):
                    fetch_deb.download_verified_package(
                        "https://example.invalid/package.deb", target,
                        hashlib.sha256(payload).hexdigest(), len(payload) + 1
                    )
            self.assertFalse(target.exists())
            self.assertEqual(list(Path(directory).glob("*.part")), [])

    def test_deb_download_rejects_bytes_beyond_signed_size(self):
        payload = b"too-large"
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "package.deb"
            with patch.object(fetch_deb.urllib.request, "urlopen", return_value=FakeResponse(payload)):
                with self.assertRaisesRegex(RuntimeError, "exceeds its signed Size"):
                    fetch_deb.download_verified_package(
                        "https://example.invalid/package.deb", target,
                        hashlib.sha256(payload).hexdigest(), len(payload) - 1
                    )
            self.assertFalse(target.exists())


class CompleteRpmVerificationTests(unittest.TestCase):
    RPM_BYTES = VERIFIER.RPM_MAGIC + b"rpm-payload-for-regression-test"
    IDENTITY = ("claude-desktop-manager", "1.0.0", "9.fc44", "noarch")

    def test_full_rpm_stream_checks_size_digest_and_header(self):
        expected_digest = hashlib.sha256(self.RPM_BYTES).hexdigest()
        response = FakeResponse(self.RPM_BYTES)
        with patch.object(VERIFIER.urllib.request, "urlopen", return_value=response),              patch.object(VERIFIER, "_verify_rpm_header") as verify_header:
            VERIFIER.verify_rpm_artifact(
                "https://repo.example/package.rpm", expected_digest,
                len(self.RPM_BYTES), self.IDENTITY
            )
        verify_header.assert_called_once()
        self.assertEqual(verify_header.call_args.args[1], self.IDENTITY)

    def test_rpm_truncated_after_valid_lead_is_rejected(self):
        expected_digest = hashlib.sha256(self.RPM_BYTES).hexdigest()
        with patch.object(VERIFIER.urllib.request, "urlopen", return_value=FakeResponse(self.RPM_BYTES)):
            with self.assertRaisesRegex(VERIFIER.RepositoryVerificationError, "size mismatch"):
                VERIFIER.verify_rpm_artifact(
                    "https://repo.example/package.rpm", expected_digest,
                    len(self.RPM_BYTES) + 1, self.IDENTITY
                )

    def test_rpm_download_checks_deadline_between_partial_reads(self):
        class SlowResponse(FakeResponse):
            def read1(self, amount=-1):
                time.sleep(0.02)
                return super().read1(min(amount, 1))

        with patch.object(
            VERIFIER.urllib.request, "urlopen",
            return_value=SlowResponse(self.RPM_BYTES),
        ):
            with self.assertRaises(VERIFIER.RepositoryDeadlineExceeded):
                VERIFIER.verify_rpm_artifact(
                    "https://repo.example/package.rpm",
                    hashlib.sha256(self.RPM_BYTES).hexdigest(),
                    len(self.RPM_BYTES),
                    self.IDENTITY,
                    deadline=time.monotonic() + 0.005,
                )

    def test_rpm_checksum_mismatch_is_rejected(self):
        with patch.object(VERIFIER.urllib.request, "urlopen", return_value=FakeResponse(self.RPM_BYTES)):
            with self.assertRaisesRegex(VERIFIER.RepositoryVerificationError, "SHA-256 checksum mismatch"):
                VERIFIER.verify_rpm_artifact(
                    "https://repo.example/package.rpm", "0" * 64,
                    len(self.RPM_BYTES), self.IDENTITY
                )

    def test_embedded_rpm_identity_mismatch_is_rejected(self):
        result = SimpleNamespace(returncode=0,
                                 stdout="different-name\t1.0.0\t9.fc44\tnoarch",
                                 stderr="")
        with tempfile.NamedTemporaryFile(suffix=".rpm") as rpm_file,              patch.object(VERIFIER.subprocess, "run", return_value=result):
            with self.assertRaisesRegex(VERIFIER.RepositoryVerificationError, "header identity mismatch"):
                VERIFIER._verify_rpm_header(rpm_file.name, self.IDENTITY)


class StreamingPrimaryMetadataTests(unittest.TestCase):
    def test_iterparse_checks_deadline_while_scanning_package_entries(self):
        common = "http://linux.duke.edu/metadata/common"
        entries = "".join(
            f"<package><name>other-{index}</name><arch>noarch</arch></package>"
            for index in range(300)
        )
        metadata = f'<metadata xmlns="{common}">{entries}</metadata>'.encode()
        with patch.object(VERIFIER, "_deadline_remaining",
                          side_effect=[None, VERIFIER.RepositoryDeadlineExceeded("deadline during XML scan")]):
            with self.assertRaisesRegex(VERIFIER.RepositoryDeadlineExceeded, "during XML scan"):
                VERIFIER.find_manager_packages(metadata, deadline=123)


class ArchiveResourceLimitTests(unittest.TestCase):
    def test_archive_decompression_timeout_is_enforced_and_partial_output_is_removed(self):
        with tempfile.TemporaryFile() as output, patch.object(
            deb2rpm.subprocess,
            "run",
            side_effect=subprocess.TimeoutExpired("zstd", deb2rpm.ARCHIVE_PROCESSING_TIMEOUT_SECONDS),
        ) as run:
            output.write(b"partial")
            output.seek(0)
            with self.assertRaisesRegex(RuntimeError, "300-second timeout"):
                deb2rpm.decompress_data_archive("payload.tar.zst", output)
            self.assertGreater(run.call_args.kwargs["timeout"], 0)
            self.assertLessEqual(
                run.call_args.kwargs["timeout"],
                deb2rpm.ARCHIVE_PROCESSING_TIMEOUT_SECONDS,
            )
            output.seek(0, 2)
            self.assertEqual(output.tell(), 0)

    def test_archive_decompressor_child_receives_hard_file_size_limit(self):
        def fake_run(command, **kwargs):
            kwargs["preexec_fn"]()
            return SimpleNamespace(returncode=0)

        with tempfile.TemporaryFile() as output, patch.object(
            deb2rpm.subprocess, "run", side_effect=fake_run
        ), patch.object(
            deb2rpm.resource,
            "getrlimit",
            return_value=(deb2rpm.resource.RLIM_INFINITY, deb2rpm.resource.RLIM_INFINITY),
        ), patch.object(deb2rpm.resource, "setrlimit") as setrlimit:
            deb2rpm.decompress_data_archive("payload.tar.zst", output)
        setrlimit.assert_called_once_with(
            deb2rpm.resource.RLIMIT_FSIZE,
            (deb2rpm.MAX_ARCHIVE_OUTPUT_SIZE, deb2rpm.MAX_ARCHIVE_OUTPUT_SIZE),
        )

    def test_archive_decompression_output_limit_failure_is_fatal(self):
        with tempfile.TemporaryFile() as output, patch.object(
            deb2rpm.subprocess, "run", return_value=SimpleNamespace(returncode=-1)
        ):
            with self.assertRaisesRegex(RuntimeError, "output limit"):
                deb2rpm.decompress_data_archive("payload.tar.zst", output)


class MainWorkflowConcurrencyTests(unittest.TestCase):
    def test_validation_jobs_cancel_superseded_runs_without_interrupting_copr_monitor(self):
        workflow = (Path(__file__).resolve().parents[1] / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
        self.assertIn("group: claude-desktop-manager-${{ github.ref }}-build", workflow)
        self.assertIn("group: claude-desktop-manager-${{ github.ref }}-integration-x86_64", workflow)
        self.assertIn("group: claude-desktop-manager-${{ github.ref }}-integration-aarch64", workflow)
        self.assertIn("group: claude-desktop-manager-${{ github.ref }}-publish-decision", workflow)
        self.assertEqual(workflow.count("cancel-in-progress: true"), 4)
        copr_job = workflow.split("  publish-copr:", 1)[1]
        self.assertIn("group: claude-desktop-manager-copr-publish", copr_job)
        self.assertIn("cancel-in-progress: false", copr_job)


if __name__ == "__main__":
    unittest.main()
