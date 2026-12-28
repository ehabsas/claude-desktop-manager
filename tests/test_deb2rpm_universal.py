# SPDX-License-Identifier: GPL-3.0-only
# Copyright (C) 2026 Ehab El-Gedawy
import importlib.util
import unittest
from pathlib import Path

MODULE_PATH = Path(__file__).resolve().parents[1] / "scripts" / "deb2rpm-universal.py"
SPEC = importlib.util.spec_from_file_location("deb2rpm_universal", MODULE_PATH)
module = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(module)


class UniversalSpecTests(unittest.TestCase):
    def test_parse_spec_extracts_metadata_sources_and_dependencies(self):
        spec = """Name: claude-desktop
Version: 1.2.3
Release: 1.1%{?dist}
Summary: Claude Desktop
License: LicenseRef-proprietary
URL: https://claude.ai/
ExclusiveArch: x86_64
Source0: payload.tar.xz
Requires: gtk3

%description
Claude Desktop

%prep

%build

%install
tar -xJf %{SOURCE0} -C %{buildroot}

%files
/usr/bin/claude-desktop

%changelog
* Mon Dec 28 2026 Test <test@example.invalid> - 1.2.3-1
- Test
"""
        parsed = module.parse_spec(spec)
        self.assertEqual(parsed["source"], "payload.tar.xz")
        self.assertEqual(parsed["metadata"]["Version"], "1.2.3")
        self.assertEqual(parsed["dependencies"], ["Requires: gtk3"])
        self.assertIn("/usr/bin/claude-desktop", parsed["files"])

    def test_architecture_block_is_scoped(self):
        self.assertEqual(
            module.architecture_block("x86_64", ["Requires: gtk3"]),
            "%ifarch x86_64\nRequires: gtk3\n%endif",
        )

    def test_fedora_dependency_blocks_keep_each_architecture_separate(self):
        parsed = {}
        for fedora in ("44", "45"):
            parsed[(fedora, "x86_64")] = {"dependencies": ["Requires: gtk3"]}
            parsed[(fedora, "aarch64")] = {"dependencies": ["Requires: gtk3-libs"]}
        result = module.fedora_dependency_blocks(parsed)
        self.assertIn("%if 0%{?fedora} == 44", result)
        self.assertIn("%if 0%{?fedora} == 45", result)
        self.assertIn("%ifarch x86_64\nRequires: gtk3\n%endif", result)
        self.assertIn("%ifarch aarch64\nRequires: gtk3-libs\n%endif", result)


if __name__ == "__main__":
    unittest.main()
