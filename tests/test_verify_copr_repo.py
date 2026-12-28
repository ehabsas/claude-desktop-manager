# SPDX-License-Identifier: GPL-3.0-only
# Copyright (C) 2026 Ehab El-Gedawy

import bz2
import gzip
import importlib.util
import lzma
import shutil
import subprocess
import unittest

from pathlib import Path

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "verify-copr-repo.py"
SPEC = importlib.util.spec_from_file_location("verify_copr_repo", SCRIPT_PATH)
if SPEC is None or SPEC.loader is None:
    raise ImportError(f"Could not load COPR verifier from {SCRIPT_PATH}")
VERIFIER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(VERIFIER)
decompress_metadata = VERIFIER.decompress_metadata


class PrimaryMetadataCompressionTests(unittest.TestCase):
    def setUp(self):
        self.xml = b"<?xml version='1.0'?><metadata/>"

    def test_gzip_metadata(self):
        self.assertEqual(decompress_metadata(gzip.compress(self.xml), "https://repo/primary.xml.gz"), self.xml)

    def test_xz_metadata(self):
        self.assertEqual(decompress_metadata(lzma.compress(self.xml), "https://repo/primary.xml.xz"), self.xml)

    def test_bzip2_metadata(self):
        self.assertEqual(decompress_metadata(bz2.compress(self.xml), "https://repo/primary.xml.bz2"), self.xml)

    def test_uncompressed_xml_metadata(self):
        self.assertEqual(decompress_metadata(self.xml, "https://repo/primary.xml"), self.xml)

    @unittest.skipUnless(shutil.which("zstd"), "zstd is not installed")
    def test_zstd_metadata(self):
        compressed = subprocess.run(
            ["zstd", "-q", "-c"], input=self.xml, stdout=subprocess.PIPE, check=True
        ).stdout
        self.assertEqual(decompress_metadata(compressed, "https://repo/primary.xml.zst"), self.xml)

    def test_unknown_compression_fails_clearly(self):
        with self.assertRaisesRegex(RuntimeError, "Unsupported primary metadata compression"):
            decompress_metadata(b"data", "https://repo/primary.xml.zck")


if __name__ == "__main__":
    unittest.main()
