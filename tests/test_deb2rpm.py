# SPDX-License-Identifier: GPL-3.0-only
# Copyright (C) 2026 Ehab El-Gedawy
import contextlib
import io
import tarfile
import tempfile
import subprocess
import shutil
import gzip
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from scripts.deb2rpm import (
    archive_listing_name,
    validate_archive_members,
    validate_data_archive,
    convert_debian_dependencies,
    control_fields,
    decompress_data_archive,
    extract_ar_member,
    extract_control_file,
    desktop_integration_targets,
    extract_changelog,
    filter_data_archive,
    resolve_fedora_package,
    rpm_architecture,
    rpm_changelog,
    rpm_file_entries,
    rpm_version,
    run,
    validate_tar_member,
)


class DebianMetadataTests(unittest.TestCase):
    def test_control_parser_keeps_multiline_description(self):
        fields = control_fields(
            "Package: claude-desktop\n"
            "Version: 1.2.3-1\n"
            "Description: Claude Desktop\n"
            " A desktop application\n"
        )
        self.assertEqual(fields["Package"], "claude-desktop")
        self.assertEqual(fields["Description"], "Claude Desktop\nA desktop application")

    def test_control_archive_member_extraction_enforces_size_limit(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            deb = root / "package.deb"
            destination = root / "control.tar.gz"
            deb.write_bytes(b"deb")

            def oversized_member(_command, **kwargs):
                kwargs["stdout"].write(b"12345")
                return SimpleNamespace(returncode=0)

            with patch("scripts.deb2rpm.MAX_CONTROL_ARCHIVE_SIZE", 4), \
                 patch("scripts.deb2rpm.subprocess.run", side_effect=oversized_member):
                with self.assertRaisesRegex(RuntimeError, "exceeds the 4-byte limit"):
                    extract_ar_member(
                        deb, "control.tar.gz", destination, max_size=4,
                        timeout_seconds=30, description="DEB control archive",
                    )
            self.assertFalse(destination.exists())

    def test_control_archive_member_extraction_enforces_timeout(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            deb = root / "package.deb"
            destination = root / "control.tar.gz"
            deb.write_bytes(b"deb")
            with patch(
                "scripts.deb2rpm.subprocess.run",
                side_effect=subprocess.TimeoutExpired(["ar", "p"], 30),
            ):
                with self.assertRaisesRegex(RuntimeError, "30-second timeout"):
                    extract_ar_member(
                        deb, "control.tar.gz", destination, max_size=16,
                        timeout_seconds=30, description="DEB control archive",
                    )
            self.assertFalse(destination.exists())

    def test_control_file_extraction_enforces_output_limit(self):
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "control.tar.gz"
            destination = Path(directory) / "control"

            def oversized_control(_command, **kwargs):
                kwargs["stdout"].write(b"12345")
                return SimpleNamespace(returncode=0)

            with patch("scripts.deb2rpm.MAX_CONTROL_FILE_SIZE", 4), \
                 patch("scripts.deb2rpm.subprocess.run", side_effect=oversized_control):
                with self.assertRaisesRegex(RuntimeError, "exceeds the 4-byte limit"):
                    extract_control_file(archive, destination)
            self.assertFalse(destination.exists())

    def test_control_file_extraction_enforces_timeout(self):
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "control.tar.gz"
            destination = Path(directory) / "control"
            with patch(
                "scripts.deb2rpm.subprocess.run",
                side_effect=subprocess.TimeoutExpired(["tar", "-xOf"], 30),
            ):
                with self.assertRaisesRegex(RuntimeError, "30-second timeout"):
                    extract_control_file(archive, destination)
            self.assertFalse(destination.exists())

    def test_supported_debian_architectures_map_to_rpm_architectures(self):
        self.assertEqual(rpm_architecture("amd64"), "x86_64")
        self.assertEqual(rpm_architecture("arm64"), "aarch64")

    def test_unsupported_debian_architecture_fails_closed(self):
        with self.assertRaisesRegex(RuntimeError, "Unsupported official Debian architecture"):
            rpm_architecture("i386")

    def test_debian_version_conversion(self):
        self.assertEqual(rpm_version("1:2.3.4-5"), ("Epoch: 1\n", "2.3.4", "5"))
        self.assertEqual(rpm_version("2:1.0-1"), ("Epoch: 2\n", "1.0", "1"))
        self.assertEqual(rpm_version("1.0-2"), ("", "1.0", "2"))
        self.assertEqual(rpm_version("2.3.4"), ("", "2.3.4", "1"))
        self.assertEqual(rpm_version("1.0~rc1-1"), ("", "1.0~rc1", "1"))
        self.assertEqual(rpm_version("1.2.3-4", "2"), ("", "1.2.3", "4.2"))
        with self.assertRaisesRegex(RuntimeError, "positive integer"):
            rpm_version("1.2.3-4", "0")

    def test_xz_archive_validation_uses_streaming_reader(self):
        with tempfile.TemporaryDirectory() as directory:
            archive_path = Path(directory) / "payload.tar.xz"
            with tarfile.open(archive_path, mode="w:xz") as archive:
                folder = tarfile.TarInfo("usr/share/claude-desktop")
                folder.type = tarfile.DIRTYPE
                archive.addfile(folder)
                payload = b"app"
                item = tarfile.TarInfo("usr/share/claude-desktop/app")
                item.size = len(payload)
                archive.addfile(item, io.BytesIO(payload))
            names = validate_data_archive(archive_path)
        self.assertIn("usr/share/claude-desktop/", names)
        self.assertIn("usr/share/claude-desktop/app", names)

    def test_supported_compressed_archive_formats_are_validated(self):
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            variants = (
                ("payload.tar.gz", "w:gz"),
                ("payload.tar.bz2", "w:bz2"),
                ("payload.tar.xz", "w:xz"),
            )
            for filename, mode in variants:
                archive_path = directory / filename
                with tarfile.open(archive_path, mode) as archive:
                    payload = b"bounded payload"
                    member = tarfile.TarInfo("usr/share/claude-desktop/readme")
                    member.size = len(payload)
                    archive.addfile(member, io.BytesIO(payload))
                with self.subTest(filename=filename):
                    self.assertIn(
                        "usr/share/claude-desktop/readme",
                        validate_data_archive(archive_path),
                    )

            raw_tar = directory / "payload.tar"
            with tarfile.open(raw_tar, "w") as archive:
                payload = b"lzma and zstd payload"
                member = tarfile.TarInfo("usr/share/claude-desktop/readme")
                member.size = len(payload)
                archive.addfile(member, io.BytesIO(payload))

            if shutil.which("xz"):
                lzma_archive = directory / "payload.tar.lzma"
                with lzma_archive.open("wb") as output:
                    subprocess.run(
                        ["xz", "--format=lzma", "-c", str(raw_tar)],
                        check=True,
                        stdout=output,
                    )
                self.assertIn(
                    "usr/share/claude-desktop/readme",
                    validate_data_archive(lzma_archive),
                )

            if shutil.which("zstd"):
                zstd_archive = directory / "payload.tar.zst"
                with zstd_archive.open("wb") as output:
                    subprocess.run(["zstd", "-q", "-c", str(raw_tar)], check=True, stdout=output)
                self.assertIn(
                    "usr/share/claude-desktop/readme",
                    validate_data_archive(zstd_archive),
                )

    def test_archive_decompression_enforces_output_limit_and_cleans_up(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "payload.tar.gz"
            source.write_bytes(b"compressed")
            with patch("scripts.deb2rpm.MAX_ARCHIVE_OUTPUT_SIZE", 4):
                def oversized_output(_command, **kwargs):
                    kwargs["stdout"].write(b"12345")
                    return SimpleNamespace(returncode=0)

                with tempfile.TemporaryFile() as destination:
                    with patch("scripts.deb2rpm.subprocess.run", side_effect=oversized_output):
                        with self.assertRaisesRegex(RuntimeError, "decompressed output exceeds"):
                            decompress_data_archive(source, destination)
                    destination.seek(0, 2)
                    self.assertEqual(destination.tell(), 0)

    def test_archive_decompression_timeout_cleans_up(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "payload.tar.xz"
            source.write_bytes(b"compressed")
            with tempfile.TemporaryFile() as destination:
                destination.write(b"stale")
                with patch(
                    "scripts.deb2rpm.subprocess.run",
                    side_effect=subprocess.TimeoutExpired(["xz", "-d"], 300),
                ):
                    with self.assertRaisesRegex(RuntimeError, "decompression exceeded"):
                        decompress_data_archive(source, destination)
                destination.seek(0, 2)
                self.assertEqual(destination.tell(), 0)

    def test_archive_member_count_is_limited(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "payload.tar"
            with tarfile.open(source, "w") as archive:
                for name in ("usr/share/one", "usr/share/two"):
                    member = tarfile.TarInfo(name)
                    archive.addfile(member, io.BytesIO(b""))
            with patch("scripts.deb2rpm.MAX_ARCHIVE_MEMBERS", 1):
                with self.assertRaisesRegex(RuntimeError, "exceeds the 1-member limit"):
                    validate_data_archive(source)

    def test_pax_extended_header_size_is_limited_before_reading(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "payload.tar"
            with tarfile.open(source, "w", format=tarfile.PAX_FORMAT) as archive:
                member = tarfile.TarInfo("usr/share/readme")
                member.pax_headers = {"comment": "x" * 512}
                archive.addfile(member)

            with patch("scripts.deb2rpm.MAX_ARCHIVE_METADATA_SIZE", 128):
                with self.assertRaisesRegex(RuntimeError, "extended header exceeds"):
                    validate_data_archive(source)

    def test_gnu_longname_header_size_is_limited_before_reading(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "payload.tar"
            with tarfile.open(source, "w", format=tarfile.GNU_FORMAT) as archive:
                archive.addfile(tarfile.TarInfo("a" * 300))

            with patch("scripts.deb2rpm.MAX_ARCHIVE_METADATA_SIZE", 128):
                with self.assertRaisesRegex(RuntimeError, "extended header exceeds"):
                    validate_data_archive(source)

    def test_archive_member_path_length_is_limited(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "payload.tar"
            with tarfile.open(source, "w", format=tarfile.PAX_FORMAT) as archive:
                archive.addfile(tarfile.TarInfo("usr/share/" + "a" * 40))

            with patch("scripts.deb2rpm.MAX_ARCHIVE_PATH_SIZE", 32):
                with self.assertRaisesRegex(RuntimeError, "member path exceeds"):
                    validate_data_archive(source)

    def test_compressed_changelog_output_is_limited(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "payload.tar.gz"
            compressed = gzip.compress(b"changelog entry " * 20)
            with tarfile.open(source, "w:gz") as archive:
                member = tarfile.TarInfo("usr/share/doc/claude-desktop/changelog.gz")
                member.size = len(compressed)
                archive.addfile(member, io.BytesIO(compressed))
            with patch("scripts.deb2rpm.MAX_CHANGELOG_SIZE", 128):
                with self.assertRaisesRegex(RuntimeError, "Decompressed DEB changelog exceeds"):
                    extract_changelog(source)

    def test_tar_directory_listing_keeps_trailing_slash(self):
        member = __import__("tarfile").TarInfo("usr/share")
        member.type = __import__("tarfile").DIRTYPE
        self.assertEqual(archive_listing_name(member), "usr/share/")

    def test_archive_rejects_files_nested_under_symlink_directories(self):
        tarfile = __import__("tarfile")
        link = tarfile.TarInfo("usr/lib/redirect")
        link.type = tarfile.SYMTYPE
        link.linkname = "../share"
        child = tarfile.TarInfo("usr/lib/redirect/payload")
        with self.assertRaisesRegex(RuntimeError, "nested under a symlink"):
            validate_archive_members([link, child])

    def test_archive_rejects_duplicate_file_paths(self):
        tarfile = __import__("tarfile")
        first = tarfile.TarInfo("usr/bin/claude")
        second = tarfile.TarInfo("usr/bin/claude")
        with self.assertRaisesRegex(RuntimeError, "Duplicate or conflicting path"):
            validate_archive_members([first, second])

    def test_archive_rejects_files_nested_under_regular_files(self):
        tarfile = __import__("tarfile")
        parent = tarfile.TarInfo("usr/lib/claude")
        child = tarfile.TarInfo("usr/lib/claude/payload")
        with self.assertRaisesRegex(RuntimeError, "non-directory parent"):
            validate_archive_members([parent, child])

    def test_archive_rejects_parent_directory_traversal(self):
        member = __import__("tarfile").TarInfo("../outside")
        with self.assertRaisesRegex(RuntimeError, "Unsafe path"):
            validate_tar_member(member)

    def test_archive_rejects_absolute_member_paths(self):
        member = __import__("tarfile").TarInfo("/etc/passwd")
        with self.assertRaisesRegex(RuntimeError, "Unsafe path"):
            validate_tar_member(member)

    def test_archive_rejects_symlinks_escaping_buildroot(self):
        member = __import__("tarfile").TarInfo("usr/bin/escape")
        member.type = __import__("tarfile").SYMTYPE
        member.linkname = "../../../../etc/passwd"
        with self.assertRaisesRegex(RuntimeError, "Symlink escapes"):
            validate_tar_member(member)

    def test_archive_allows_internal_relative_symlinks(self):
        member = __import__("tarfile").TarInfo("usr/bin/claude")
        member.type = __import__("tarfile").SYMTYPE
        member.linkname = "../lib/claude-desktop/claude"
        validate_tar_member(member)

    def test_archive_rejects_escaping_hardlinks(self):
        member = __import__("tarfile").TarInfo("usr/bin/escape")
        member.type = __import__("tarfile").LNKTYPE
        member.linkname = "../../etc/passwd"
        with self.assertRaisesRegex(RuntimeError, "Hardlink escapes"):
            validate_tar_member(member)

    def test_archive_rejects_special_device_entries(self):
        member = __import__("tarfile").TarInfo("dev/example")
        member.type = __import__("tarfile").CHRTYPE
        with self.assertRaisesRegex(RuntimeError, "Unsupported special file"):
            validate_tar_member(member)

    def test_filter_skips_macro_and_control_character_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source.tar"
            destination = Path(directory) / "filtered.tar.gz"
            unsafe_names = [
                "usr/share/%{danger}",
                "usr/share/%(touch /tmp/rpm-path-pwned)",
                "usr/share/bad\nname",
                "usr/share/bad\tname",
            ]
            with tarfile.open(source, "w") as archive:
                for name in unsafe_names:
                    payload = b"untrusted"
                    member = tarfile.TarInfo(name)
                    member.size = len(payload)
                    archive.addfile(member, io.BytesIO(payload))
                safe = tarfile.TarInfo("usr/share/claude-desktop/readme")
                safe.size = 4
                archive.addfile(safe, io.BytesIO(b"safe"))
            warning_output = io.StringIO()
            with contextlib.redirect_stderr(warning_output):
                listing = filter_data_archive(source, destination)
            self.assertIn("Skipping DEB archive entry", warning_output.getvalue())
            self.assertEqual(listing, ["usr/share/claude-desktop/readme"])
            with tarfile.open(destination, "r:gz") as archive:
                self.assertEqual(archive.getnames(), ["usr/share/claude-desktop/readme"])

    def test_filter_fails_closed_for_unsafe_usr_bin_symlink(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source.tar"
            destination = Path(directory) / "filtered.tar.gz"
            member = tarfile.TarInfo("usr/bin/bad%{launcher}")
            member.type = tarfile.SYMTYPE
            member.linkname = "../lib/claude-desktop/claude"
            with tarfile.open(source, "w") as archive:
                archive.addfile(member)
            with self.assertRaisesRegex(RuntimeError, "critical Claude Desktop payload"):
                filter_data_archive(source, destination)

    def test_filter_fails_closed_for_unsafe_usr_lib_symlink(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source.tar"
            destination = Path(directory) / "filtered.tar.gz"
            member = tarfile.TarInfo("usr/lib/claude-desktop/bad%{library-link}")
            member.type = tarfile.SYMTYPE
            member.linkname = "claude"
            with tarfile.open(source, "w") as archive:
                archive.addfile(member)
            with self.assertRaisesRegex(RuntimeError, "critical Claude Desktop payload"):
                filter_data_archive(source, destination)

    def test_filter_fails_closed_for_unsafe_desktop_entry_symlink(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source.tar"
            destination = Path(directory) / "filtered.tar.gz"
            member = tarfile.TarInfo("usr/share/applications/claude-desktop%{launcher}.desktop")
            member.type = tarfile.SYMTYPE
            member.linkname = "../../lib/claude-desktop/launcher.desktop"
            with tarfile.open(source, "w") as archive:
                archive.addfile(member)
            with self.assertRaisesRegex(RuntimeError, "critical Claude Desktop payload"):
                filter_data_archive(source, destination)

    def test_filter_fails_closed_for_unsafe_usr_lib_hardlink(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source.tar"
            destination = Path(directory) / "filtered.tar.gz"
            target = tarfile.TarInfo("usr/share/claude-desktop/target")
            target.size = 3
            link = tarfile.TarInfo("usr/lib/claude-desktop/bad%{hardlink}")
            link.type = tarfile.LNKTYPE
            link.linkname = "usr/share/claude-desktop/target"
            with tarfile.open(source, "w") as archive:
                archive.addfile(target, io.BytesIO(b"app"))
                archive.addfile(link)
            with self.assertRaisesRegex(RuntimeError, "critical Claude Desktop payload"):
                filter_data_archive(source, destination)

    def test_filter_fails_closed_for_unsafe_executable_payload(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source.tar"
            destination = Path(directory) / "filtered.tar.gz"
            member = tarfile.TarInfo("usr/lib/claude-desktop/%{main-binary}")
            member.mode = 0o755
            member.size = 3
            with tarfile.open(source, "w") as archive:
                archive.addfile(member, io.BytesIO(b"app"))
            with self.assertRaisesRegex(RuntimeError, "critical Claude Desktop payload"):
                filter_data_archive(source, destination)

    @unittest.skipUnless(shutil.which("rpmspec"), "rpmspec is not installed")
    def test_filtered_paths_cannot_execute_rpm_macros(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source.tar"
            destination = Path(directory) / "filtered.tar.gz"
            marker = Path(directory) / "macro-executed"
            member = tarfile.TarInfo(f"usr/share/%(touch {marker})")
            member.size = 1
            with tarfile.open(source, "w") as archive:
                archive.addfile(member, io.BytesIO(b"x"))
            listing = filter_data_archive(source, destination)
            spec = Path(directory) / "filtered.spec"
            files = "\n".join(rpm_file_entries(listing, "claude-desktop"))
            spec.write_text(
                "Name: filtered-test\nVersion: 1\nRelease: 1\nSummary: test\n"
                "License: MIT\n%description\nTest\n%prep\n%build\n"
                "%install\nmkdir -p %{buildroot}\n%files\n" + files + "\n",
                encoding="utf-8",
            )
            result = subprocess.run(
                ["rpmspec", "-P", str(spec)], check=False,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse(marker.exists())

    def test_desktop_integration_resources_are_installed_at_system_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source.tar"
            destination = Path(directory) / "filtered.tar.gz"
            resources = {
                "usr/lib/claude-desktop/resources/gnome-search-provider/com.anthropic.Claude.search-provider.ini":
                    b"[Shell Search Provider]\\n",
                "usr/lib/claude-desktop/resources/gnome-search-provider/com.anthropic.Claude.SearchProvider.service":
                    b"[D-BUS Service]\\n",
                "usr/lib/claude-desktop/resources/linux-mime/com.anthropic.Claude.xml":
                    b"<mime-info/>\\n",
            }
            with tarfile.open(source, "w") as archive:
                for name, content in resources.items():
                    member = tarfile.TarInfo(name)
                    member.mode = 0o600
                    member.size = len(content)
                    archive.addfile(member, io.BytesIO(content))

            listing = filter_data_archive(source, destination, require_desktop_integration=True)
            expected = {
                "usr/share/gnome-shell/search-providers/com.anthropic.Claude.search-provider.ini":
                    resources["usr/lib/claude-desktop/resources/gnome-search-provider/com.anthropic.Claude.search-provider.ini"],
                "usr/share/dbus-1/services/com.anthropic.Claude.SearchProvider.service":
                    resources["usr/lib/claude-desktop/resources/gnome-search-provider/com.anthropic.Claude.SearchProvider.service"],
                "usr/share/mime/packages/com.anthropic.Claude.xml":
                    resources["usr/lib/claude-desktop/resources/linux-mime/com.anthropic.Claude.xml"],
            }
            self.assertTrue(set(expected).issubset({name.removeprefix("./") for name in listing}))
            with tarfile.open(destination, "r:gz") as archive:
                for name, content in expected.items():
                    member = archive.getmember(name)
                    self.assertEqual(member.mode & 0o777, 0o644)
                    self.assertEqual(archive.extractfile(member).read(), content)

    def test_required_desktop_integration_resources_fail_closed_when_missing(self):
        with self.assertRaisesRegex(RuntimeError, "missing required desktop integration resources"):
            desktop_integration_targets(["usr/lib/claude-desktop/claude-desktop"], required=True)

    def test_desktop_integration_target_collision_fails_closed(self):
        listing = [
            "usr/lib/claude-desktop/resources/gnome-search-provider/com.anthropic.Claude.search-provider.ini",
            "usr/share/gnome-shell/search-providers/com.anthropic.Claude.search-provider.ini",
        ]
        with self.assertRaisesRegex(RuntimeError, "already contains generated desktop integration path"):
            desktop_integration_targets(listing)

    def test_chrome_sandbox_rpm_file_entry_forces_root_setuid_mode(self):
        entries = rpm_file_entries(
            [
                "usr/lib/claude-desktop/chrome-sandbox",
                "usr/lib/claude-desktop/claude-desktop",
            ],
            "claude-desktop",
        )
        self.assertIn(
            "%attr(4755,root,root) /usr/lib/claude-desktop/chrome-sandbox", entries
        )
        self.assertIn("/usr/lib/claude-desktop/claude-desktop", entries)

    def test_required_chrome_sandbox_rejects_missing_setuid_mode(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source.tar"
            destination = Path(directory) / "filtered.tar.gz"
            member = tarfile.TarInfo("usr/lib/claude-desktop/chrome-sandbox")
            member.mode = 0o755
            member.size = 1
            with tarfile.open(source, "w") as archive:
                archive.addfile(member, io.BytesIO(b"x"))
            with self.assertRaisesRegex(RuntimeError, "chrome-sandbox must have mode 4755"):
                filter_data_archive(source, destination, require_chrome_sandbox=True)

    def test_rpm_file_list_does_not_claim_shared_parent_directories(self):
        entries = rpm_file_entries(
            [
                "./usr/",
                "./usr/bin/",
                "./usr/bin/claude-desktop",
                "./usr/lib/",
                "./usr/lib/claude-desktop/",
                "./usr/lib/claude-desktop/resources/",
                "./usr/lib/claude-desktop-extra/",
                "./usr/lib/other-claude-desktop/",
                "./usr/share/applications/",
                "./usr/share/applications/claude-desktop.desktop",
            ],
            "claude-desktop",
        )
        self.assertNotIn("%dir /usr", entries)
        self.assertNotIn("%dir /usr/bin", entries)
        self.assertNotIn("%dir /usr/lib", entries)
        self.assertNotIn("%dir /usr/share/applications", entries)
        self.assertIn("%dir /usr/lib/claude-desktop", entries)
        self.assertIn("%dir /usr/lib/claude-desktop/resources", entries)
        self.assertNotIn("%dir /usr/lib/claude-desktop-extra", entries)
        self.assertNotIn("%dir /usr/lib/other-claude-desktop", entries)
        self.assertIn("/usr/bin/claude-desktop", entries)
        self.assertIn("/usr/share/applications/claude-desktop.desktop", entries)

    def test_known_debian_dependency_maps_to_fedora_name(self):
        result = convert_debian_dependencies({"Depends": "libasound2 (>= 1.0), xdg-utils"})
        self.assertIn("Requires: alsa-lib", result)
        self.assertIn("Requires: xdg-utils", result)
        self.assertNotIn("libasound2", "\n".join(result))

    def test_versioned_library_dependency_uses_unversioned_rpm_requirement(self):
        result = convert_debian_dependencies({"Depends": "libasound2 (>= 2:1.2.3-4)"})
        self.assertEqual(result, ["Requires: alsa-lib"])

    def test_versioned_non_library_dependency_fails_closed(self):
        with self.assertRaisesRegex(RuntimeError, "Debian and RPM package versions are not directly comparable"):
            convert_debian_dependencies({"Depends": "xdg-utils (>= 1.0)"})

    def test_reports_all_unmapped_dependencies_in_one_error(self):
        with self.assertRaises(RuntimeError) as raised:
            convert_debian_dependencies({"Depends": "libunknown0, libunknown1"})
        self.assertIn("libunknown0", str(raised.exception))
        self.assertIn("libunknown1", str(raised.exception))

    def test_or_dependency_keeps_all_mapped_alternatives(self):
        result = convert_debian_dependencies({"Depends": "xdg-utils | kde-cli-tools"})
        self.assertEqual(result, ["Requires: (xdg-utils or kde-cli-tools)"])

    def test_or_dependency_fails_when_an_alternative_cannot_be_mapped(self):
        with self.assertRaisesRegex(RuntimeError, "Cannot safely translate OR dependency"):
            convert_debian_dependencies({"Depends": "unknown-helper | libunknown0"})

    def test_kde_cli_tools_maps_to_fedora_package(self):
        result = convert_debian_dependencies({"Depends": "kde-cli-tools"})
        self.assertEqual(result, ["Requires: kde-cli-tools"])

    def test_fedora_provides_lookup_resolves_unique_provider(self):
        with patch("scripts.deb2rpm.run", return_value=SimpleNamespace(stdout="kde-runtime\n")):
            self.assertEqual(resolve_fedora_package("kde-runtime"), "kde-runtime")

    def test_fedora_provides_lookup_rejects_ambiguous_providers(self):
        with patch("scripts.deb2rpm.run", return_value=SimpleNamespace(stdout="provider-a\nprovider-b\n")):
            self.assertIsNone(resolve_fedora_package("virtual-feature"))

    def test_fedora_provides_lookup_targets_release_and_architecture(self):
        with patch("scripts.deb2rpm.run", return_value=SimpleNamespace(stdout="provider-a\n")) as mocked:
            self.assertEqual(
                resolve_fedora_package("virtual-feature", rpm_arch="aarch64", fedora_version="45"),
                "provider-a",
            )
        self.assertEqual(
            mocked.call_args.args[0],
            ["dnf", "--releasever", "45", "--forcearch", "aarch64", "-q", "repoquery",
             "--available", "--whatprovides", "virtual-feature", "--qf", "%{name}"],
        )

    def test_fedora_provides_lookup_rejects_unsupported_target(self):
        with self.assertRaisesRegex(RuntimeError, "Unsupported Fedora release"):
            resolve_fedora_package("virtual-feature", fedora_version="43")

    def test_converter_uses_automatic_fedora_provider_lookup(self):
        result = convert_debian_dependencies(
            {"Depends": "kde-runtime"},
            package_resolver=lambda name: "kde-runtime" if name == "kde-runtime" else None,
        )
        self.assertEqual(result, ["Requires: kde-runtime"])

    def test_unmapped_non_library_dependency_fails_closed(self):
        with self.assertRaisesRegex(RuntimeError, "No Fedora package mapping"):
            convert_debian_dependencies({"Depends": "unknown-helper-package"})

    def test_unmapped_library_dependency_fails_closed(self):
        with self.assertRaisesRegex(RuntimeError, "No Fedora package mapping"):
            convert_debian_dependencies({"Depends": "libunknown0"})

    @patch("scripts.deb2rpm.subprocess.run", side_effect=subprocess.TimeoutExpired("dnf", 120))
    def test_command_runner_reports_timeout(self, _run):
        with self.assertRaisesRegex(RuntimeError, "Command timed out after 120s"):
            run(["dnf", "repoquery"], capture=True, timeout=120)

    def test_libglib2_bin_maps_to_glib2(self):
        result = convert_debian_dependencies({"Depends": "libglib2.0-bin"})
        self.assertEqual(result, ["Requires: glib2"])

    def test_pipewire_runtime_library_maps_to_pipewire_libraries(self):
        result = convert_debian_dependencies({"Depends": "libpipewire-0.3-0"})
        self.assertEqual(result, ["Requires: pipewire-libs"])

    def test_versioned_glib2_bin_dependency_fails_closed(self):
        with self.assertRaisesRegex(RuntimeError, "Debian and RPM package versions are not directly comparable"):
            convert_debian_dependencies({"Depends": "libglib2.0-bin (>= 2.0)"})

    def test_untrusted_changelog_rpm_macros_are_escaped(self):
        source = (
            "claude-desktop (1.2.3-1) stable; urgency=medium\n\n"
            "  * Run %(touch /tmp/claude-rpm-macro-pwned) and %%{danger}\n\n"
            " -- Release Bot <release@example.com>  "
            "Tue, 01 Dec 2026 12:00:00 +0000\n"
        )
        result = rpm_changelog(source, "1.2.3", "1.1")
        self.assertIn("%%(touch /tmp/claude-rpm-macro-pwned)", result)
        self.assertIn("%%%%{danger}", result)

    @unittest.skipUnless(shutil.which("rpmspec"), "rpmspec is not installed")
    def test_changelog_macro_cannot_execute_during_spec_expansion(self):
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "executed"
            source = (
                "claude-desktop (1.2.3-1) stable; urgency=medium\n\n"
                f"  * %(touch {marker})\n\n"
                " -- Release Bot <release@example.com>  "
                "Tue, 01 Dec 2026 12:00:00 +0000\n"
            )
            changelog = rpm_changelog(source, "1.2.3", "1.1")
            spec = Path(directory) / "macro-test.spec"
            spec.write_text(
                "Name: macro-test\nVersion: 1.0\nRelease: 1\n"
                "Summary: macro test\nLicense: MIT\n"
                "%description\nTest\n%prep\n%build\n%install\n"
                "mkdir -p %{buildroot}\n%files\n%changelog\n" + changelog,
                encoding="utf-8",
            )
            expanded = subprocess.run(["rpmspec", "-P", str(spec)], check=False,
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            self.assertEqual(expanded.returncode, 0, expanded.stderr)
            self.assertFalse(marker.exists(), "RPM macro expansion executed untrusted changelog text")

    def test_debian_changelog_is_converted(self):
        source = (
            "claude-desktop (1.2.3-1) stable; urgency=medium\n\n"
            "  * Improve desktop integration.\n\n"
            " -- Anthropic Release Bot <release@example.com>  "
            "Tue, 01 Dec 2026 12:00:00 +0000\n"
        )
        result = rpm_changelog(source, "1.2.3", "1")
        self.assertIn("* Tue Dec 01 2026 Anthropic Release Bot <release@example.com> - 1.2.3-1", result)
        self.assertIn("- Improve desktop integration.", result)
        self.assertRegex(
            result,
            r"\* .* Ehab El-Gedawy <ehabsas@gmail\.com> - 1\.2\.3-1\n"
            r"- Build and package Claude Desktop for Fedora from Anthropic's official DEB\.",
        )


if __name__ == "__main__":
    unittest.main()
