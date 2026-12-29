#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
# Copyright (C) 2026 Ehab El-Gedawy
"""Convert Anthropic's official Claude Desktop DEB into an RPM SPEC."""

import argparse
import copy
import gzip
import io
import posixpath
import re
import resource
import subprocess
import sys
import tarfile
import tempfile
import time
from typing import NamedTuple
from email.utils import parsedate_to_datetime
from pathlib import Path

ARCHIVE_SUFFIXES = (".tar.zst", ".tar.xz", ".tar.gz", ".tar.bz2", ".tar.lzma", ".tar")
MAX_DEB_FILE_SIZE = 1024 * 1024 * 1024
MAX_CONTROL_ARCHIVE_SIZE = 16 * 1024 * 1024
MAX_CONTROL_FILE_SIZE = 1024 * 1024
CONTROL_ARCHIVE_TIMEOUT_SECONDS = 30
MAX_ARCHIVE_OUTPUT_SIZE = 2 * 1024 * 1024 * 1024
MAX_ARCHIVE_MEMBERS = 100_000
MAX_ARCHIVE_METADATA_SIZE = 64 * 1024
MAX_ARCHIVE_PATH_SIZE = 4096
ARCHIVE_PROCESSING_TIMEOUT_SECONDS = 300
ARCHIVE_READ_CHUNK_SIZE = 1024 * 1024
MAX_CHANGELOG_SIZE = 4 * 1024 * 1024
CHANGELOG_TIMEOUT_SECONDS = 30

DESKTOP_INTEGRATION_FILES = {
    "usr/lib/claude-desktop/resources/gnome-search-provider/com.anthropic.Claude.search-provider.ini":
        "usr/share/gnome-shell/search-providers/com.anthropic.Claude.search-provider.ini",
    "usr/lib/claude-desktop/resources/gnome-search-provider/com.anthropic.Claude.SearchProvider.service":
        "usr/share/dbus-1/services/com.anthropic.Claude.SearchProvider.service",
    "usr/lib/claude-desktop/resources/linux-mime/com.anthropic.Claude.xml":
        "usr/share/mime/packages/com.anthropic.Claude.xml",
}
MAX_DESKTOP_INTEGRATION_FILE_SIZE = 64 * 1024
CHROME_SANDBOX_PATH = "usr/lib/claude-desktop/chrome-sandbox"


ARCHIVE_DECOMPRESSORS = {
    ".tar.zst": ("zstd", "-q", "-d", "-c"),
    ".tar.xz": ("xz", "-d", "-c"),
    ".tar.gz": ("gzip", "-d", "-c"),
    ".tar.bz2": ("bzip2", "-d", "-c"),
    ".tar.lzma": ("xz", "--format=lzma", "-d", "-c"),
}


class BoundedTarInfo(tarfile.TarInfo):
    """Reject oversized extension headers before tarfile reads them into memory."""

    def _check_metadata_size(self):
        if self.size > MAX_ARCHIVE_METADATA_SIZE:
            raise RuntimeError(
                "DEB archive extended header exceeds the "
                f"{MAX_ARCHIVE_METADATA_SIZE}-byte limit"
            )

    def _proc_pax(self, archive):
        self._check_metadata_size()
        return super()._proc_pax(archive)

    def _proc_gnulong(self, archive):
        self._check_metadata_size()
        return super()._proc_gnulong(archive)


class ArchiveMember(NamedTuple):
    name: str
    linkname: str
    symlink: bool
    hardlink: bool
    directory: bool
    regular: bool

    def issym(self):
        return self.symlink

    def islnk(self):
        return self.hardlink

    def isdir(self):
        return self.directory

    def isfile(self):
        return self.regular


class DeadlineReader:
    def __init__(self, stream, deadline, timeout_seconds, operation):
        self.stream = stream
        self.deadline = deadline
        self.timeout_seconds = timeout_seconds
        self.operation = operation

    def read(self, size=-1):
        check_deadline(self.deadline, self.timeout_seconds, self.operation)
        data = self.stream.read(size)
        check_deadline(self.deadline, self.timeout_seconds, self.operation)
        return data


def check_deadline(deadline, timeout_seconds, operation):
    if deadline is not None and time.monotonic() >= deadline:
        raise RuntimeError(f"{operation} exceeded the {timeout_seconds}-second timeout")


def set_file_size_limit(limit):
    _, hard_limit = resource.getrlimit(resource.RLIMIT_FSIZE)
    output_limit = limit
    if hard_limit != resource.RLIM_INFINITY:
        output_limit = min(output_limit, hard_limit)
    resource.setrlimit(resource.RLIMIT_FSIZE, (output_limit, output_limit))


def set_archive_output_limit():
    set_file_size_limit(MAX_ARCHIVE_OUTPUT_SIZE)


def extract_ar_member(deb, member, destination, *, max_size, timeout_seconds, description):
    """Extract one ar member with a hard output-size limit and wall-clock timeout."""
    destination = Path(destination)
    try:
        with destination.open("wb") as stream:
            subprocess.run(
                ["ar", "p", str(deb), member],
                check=True,
                stdout=stream,
                stderr=subprocess.DEVNULL,
                timeout=timeout_seconds,
                preexec_fn=lambda: set_file_size_limit(max_size),
            )
        if destination.stat().st_size > max_size:
            raise RuntimeError(f"{description} exceeds the {max_size}-byte limit")
    except subprocess.TimeoutExpired as exc:
        destination.unlink(missing_ok=True)
        raise RuntimeError(
            f"{description} exceeded the {timeout_seconds}-second timeout"
        ) from exc
    except subprocess.CalledProcessError as exc:
        destination.unlink(missing_ok=True)
        raise RuntimeError(f"{description} extraction failed or exceeded its output limit") from exc
    except Exception:
        destination.unlink(missing_ok=True)
        raise


def extract_control_file(control_archive, destination):
    """Extract the Debian control file without unbounded subprocess capture."""
    destination = Path(destination)
    try:
        with destination.open("wb") as stream:
            subprocess.run(
                ["tar", "-xOf", str(control_archive), "./control"],
                check=True,
                stdout=stream,
                stderr=subprocess.DEVNULL,
                timeout=CONTROL_ARCHIVE_TIMEOUT_SECONDS,
                preexec_fn=lambda: set_file_size_limit(MAX_CONTROL_FILE_SIZE),
            )
        if destination.stat().st_size > MAX_CONTROL_FILE_SIZE:
            raise RuntimeError(
                f"DEB control file exceeds the {MAX_CONTROL_FILE_SIZE}-byte limit"
            )
        return destination.read_text(encoding="utf-8")
    except subprocess.TimeoutExpired as exc:
        destination.unlink(missing_ok=True)
        raise RuntimeError(
            f"DEB control archive extraction exceeded the "
            f"{CONTROL_ARCHIVE_TIMEOUT_SECONDS}-second timeout"
        ) from exc
    except subprocess.CalledProcessError as exc:
        destination.unlink(missing_ok=True)
        raise RuntimeError("Could not extract the DEB control file") from exc
    except Exception:
        destination.unlink(missing_ok=True)
        raise


def decompress_data_archive(
    source,
    destination,
    *,
    deadline=None,
    timeout_seconds=ARCHIVE_PROCESSING_TIMEOUT_SECONDS,
):
    """Decompress any supported data archive with one output and wall-clock limit."""
    source = Path(source)
    if deadline is None:
        deadline = time.monotonic() + timeout_seconds
    suffix = next((item for item in ARCHIVE_SUFFIXES if source.name.endswith(item)), None)
    if suffix is None:
        raise RuntimeError(f"Unsupported data archive format: {source.name}")

    destination.seek(0)
    destination.truncate(0)
    try:
        if suffix == ".tar":
            total = 0
            with source.open("rb") as input_stream:
                while True:
                    check_deadline(deadline, timeout_seconds, "DEB data archive processing")
                    chunk = input_stream.read(
                        min(ARCHIVE_READ_CHUNK_SIZE, MAX_ARCHIVE_OUTPUT_SIZE + 1 - total)
                    )
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > MAX_ARCHIVE_OUTPUT_SIZE:
                        raise RuntimeError(
                            f"DEB data archive exceeds the {MAX_ARCHIVE_OUTPUT_SIZE}-byte output limit: {source}"
                        )
                    destination.write(chunk)
        else:
            command = [*ARCHIVE_DECOMPRESSORS[suffix], str(source)]
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                check_deadline(deadline, timeout_seconds, "DEB data archive decompression")
            result = subprocess.run(
                command,
                check=False,
                stdout=destination,
                stderr=subprocess.DEVNULL,
                timeout=remaining,
                preexec_fn=set_archive_output_limit,
            )
            if result.returncode != 0:
                raise RuntimeError(
                    "DEB data archive decompression failed or exceeded the "
                    f"{MAX_ARCHIVE_OUTPUT_SIZE}-byte output limit: {source}"
                )

        destination.flush()
        check_deadline(deadline, timeout_seconds, "DEB data archive decompression")
        destination.seek(0, 2)
        output_size = destination.tell()
        if output_size > MAX_ARCHIVE_OUTPUT_SIZE:
            raise RuntimeError(
                f"DEB data archive decompressed output exceeds the "
                f"{MAX_ARCHIVE_OUTPUT_SIZE}-byte limit: {source}"
            )
        destination.seek(0)
    except subprocess.TimeoutExpired as exc:
        destination.seek(0)
        destination.truncate(0)
        raise RuntimeError(
            f"DEB data archive decompression exceeded the {timeout_seconds}-second timeout: {source}"
        ) from exc
    except FileNotFoundError as exc:
        destination.seek(0)
        destination.truncate(0)
        raise RuntimeError(f"Required command not found: {exc.filename}") from exc
    except Exception:
        destination.seek(0)
        destination.truncate(0)
        raise


def read_limited_stream(stream, limit, deadline, timeout_seconds, operation):
    chunks = []
    total = 0
    while True:
        check_deadline(deadline, timeout_seconds, operation)
        chunk = stream.read(min(65536, limit + 1 - total))
        check_deadline(deadline, timeout_seconds, operation)
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            raise RuntimeError(f"{operation} exceeds the {limit}-byte limit")
        chunks.append(chunk)
    return b"".join(chunks)


def run(args, *, capture=False, binary=False, timeout=None):
    try:
        return subprocess.run(args, check=True, text=(capture and not binary), stdout=subprocess.PIPE if capture else None, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"Command timed out after {exc.timeout}s: {args[0]}") from exc
    except FileNotFoundError as exc:
        raise RuntimeError(f"Required command not found: {args[0]}") from exc
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(f"Command failed ({exc.returncode}): {' '.join(args)}") from exc


def control_fields(text):
    fields = {}
    current = None
    for line in text.splitlines():
        if line.startswith((" ", "\t")) and current:
            fields[current] += "\n" + line[1:]
        elif ":" in line:
            current, value = line.split(":", 1)
            current = current.strip()
            fields[current] = value.strip()
        else:
            current = None
    return fields


def safe_rpm_path(name):
    name = name.removeprefix("./").rstrip("/")
    if not name or name == ".":
        return None
    if name.startswith("/") or any(part in ("", ".", "..") for part in name.split("/")):
        raise RuntimeError(f"Unsafe path in DEB data archive: {name}")
    if "%" in name or any(ord(char) < 32 or ord(char) == 127 for char in name):
        return None
    path = "/" + name
    return '"' + path.replace("\\", "\\\\").replace('"', '\\"') + '"' if any(c.isspace() for c in path) else path

def validate_tar_member(member):
    """Reject unsafe paths and archive entries that can escape the RPM buildroot."""
    linkname = member.linkname if member.issym() or member.islnk() else ""
    for value in (member.name, linkname):
        if len(value.encode("utf-8", errors="surrogateescape")) > MAX_ARCHIVE_PATH_SIZE:
            raise RuntimeError(
                f"DEB archive member path exceeds the {MAX_ARCHIVE_PATH_SIZE}-byte limit"
            )
    safe_rpm_path(member.name)
    if member.issym():
        target = member.linkname
        if not target or target.startswith("/"):
            raise RuntimeError(f"Unsafe absolute or empty symlink target: {member.name} -> {target}")
        resolved = posixpath.normpath(posixpath.join(posixpath.dirname(member.name), target))
        if resolved == ".." or resolved.startswith("../"):
            raise RuntimeError(f"Symlink escapes DEB data archive: {member.name} -> {target}")
    elif member.islnk():
        target = member.linkname
        if not target or target.startswith("/"):
            raise RuntimeError(f"Unsafe absolute or empty hardlink target: {member.name} -> {target}")
        resolved = posixpath.normpath(target)
        if resolved == ".." or resolved.startswith("../"):
            raise RuntimeError(f"Hardlink escapes DEB data archive: {member.name} -> {target}")
    elif not (member.isfile() or member.isdir()):
        raise RuntimeError(f"Unsupported special file in DEB data archive: {member.name}")


def validate_archive_members(members, *, deadline=None):
    """Reject duplicate paths and paths that traverse symlink/non-directory parents."""
    path_types = {}
    symlink_paths = set()
    for member in members:
        check_deadline(deadline, ARCHIVE_PROCESSING_TIMEOUT_SECONDS, "DEB data archive validation")
        path = posixpath.normpath(member.name)
        if path in ("", "."):
            continue
        if member.issym():
            entry_type = "symlink"
            symlink_paths.add(path)
        elif member.islnk():
            entry_type = "hardlink"
        elif member.isdir():
            entry_type = "directory"
        else:
            entry_type = "file"

        previous = path_types.get(path)
        if previous:
            if previous == "directory" and entry_type == "directory":
                continue
            raise RuntimeError(f"Duplicate or conflicting path in DEB data archive: {path}")
        path_types[path] = entry_type

    for member in members:
        check_deadline(deadline, ARCHIVE_PROCESSING_TIMEOUT_SECONDS, "DEB data archive validation")
        path = posixpath.normpath(member.name)
        if path in ("", "."):
            continue
        parent = posixpath.dirname(path)
        while parent not in ("", "."):
            if parent in symlink_paths:
                raise RuntimeError(
                    f"Archive member is nested under a symlink: {member.name} (parent {parent})"
                )
            parent_type = path_types.get(parent)
            if parent_type and parent_type != "directory":
                raise RuntimeError(
                    f"Archive member has a non-directory parent: {member.name} (parent {parent})"
                )
            parent = posixpath.dirname(parent)

        if member.islnk():
            target = posixpath.normpath(member.linkname)
            if path_types.get(target) != "file":
                raise RuntimeError(
                    f"Hardlink target is missing or not a regular file: {member.name} -> {member.linkname}"
                )


def archive_listing_name(member):
    """Keep GNU tar's trailing-slash convention for directory entries."""
    return member.name.rstrip("/") + "/" if member.isdir() else member.name


def validate_decompressed_archive(decompressed, deadline, *, require_chrome_sandbox=False):
    """Validate a bounded tar stream and the privileged Chromium sandbox helper."""
    members = []
    chrome_sandbox_found = False
    decompressed.seek(0)
    with tarfile.open(
        fileobj=DeadlineReader(
            decompressed,
            deadline,
            ARCHIVE_PROCESSING_TIMEOUT_SECONDS,
            "DEB data archive validation",
        ),
        mode="r|",
        tarinfo=BoundedTarInfo,
    ) as archive:
        for member in archive:
            check_deadline(
                deadline, ARCHIVE_PROCESSING_TIMEOUT_SECONDS, "DEB data archive validation"
            )
            if len(members) >= MAX_ARCHIVE_MEMBERS:
                raise RuntimeError(
                    f"DEB data archive exceeds the {MAX_ARCHIVE_MEMBERS}-member limit"
                )
            validate_tar_member(member)
            normalized_name = member.name.removeprefix("./").rstrip("/")
            if normalized_name == CHROME_SANDBOX_PATH:
                if not member.isfile():
                    raise RuntimeError("Claude Desktop chrome-sandbox must be a regular file")
                if (member.mode & 0o4755) != 0o4755:
                    raise RuntimeError("Claude Desktop chrome-sandbox must have mode 4755")
                chrome_sandbox_found = True
            members.append(
                ArchiveMember(
                    member.name,
                    member.linkname,
                    member.issym(),
                    member.islnk(),
                    member.isdir(),
                    member.isfile(),
                )
            )
    validate_archive_members(members, deadline=deadline)
    if require_chrome_sandbox and not chrome_sandbox_found:
        raise RuntimeError("DEB payload is missing the required chrome-sandbox helper")
    return [archive_listing_name(member) for member in members]


def validate_data_archive(data_archive, *, deadline=None):
    """Validate every tar member after bounded decompression and before extraction."""
    if deadline is None:
        deadline = time.monotonic() + ARCHIVE_PROCESSING_TIMEOUT_SECONDS
    with tempfile.TemporaryFile() as decompressed:
        decompress_data_archive(data_archive, decompressed, deadline=deadline)
        return validate_decompressed_archive(decompressed, deadline)


def is_critical_payload_member(member, normalized):
    """Never drop executables, launchers, or links in application-critical locations."""
    if member.isfile() and bool(member.mode & 0o111):
        return True
    if normalized.startswith("usr/share/applications/") and normalized.endswith(".desktop"):
        return True
    critical_roots = ("usr/bin", "usr/lib/claude-desktop")
    return any(normalized == root or normalized.startswith(root + "/") for root in critical_roots)


def desktop_integration_targets(archive_listing, *, required=False):
    """Map upstream integration resources to their system registration paths."""
    available = {
        name.removeprefix("./").rstrip("/")
        for name in archive_listing
    }
    targets = {}
    missing = []
    for source, target in DESKTOP_INTEGRATION_FILES.items():
        if source not in available:
            missing.append(source)
            continue
        if target in available:
            raise RuntimeError(
                f"DEB payload already contains generated desktop integration path: {target}"
            )
        targets[source] = target
    if required and missing:
        raise RuntimeError(
            "DEB payload is missing required desktop integration resources: "
            + ", ".join(missing)
        )
    return targets


def filter_data_archive(
    source, destination, *, require_desktop_integration=False, require_chrome_sandbox=False
):
    """Repack the bounded, validated DEB payload without RPM-unsafe filenames."""
    destination = Path(destination)
    deadline = time.monotonic() + ARCHIVE_PROCESSING_TIMEOUT_SECONDS
    skipped = []
    integration_targets = {}

    def copy_members(archive, output):
        for member in archive:
            check_deadline(
                deadline, ARCHIVE_PROCESSING_TIMEOUT_SECONDS, "DEB data archive filtering"
            )
            if safe_rpm_path(member.name) is None:
                normalized = member.name.removeprefix("./").rstrip("/")
                if is_critical_payload_member(member, normalized):
                    raise RuntimeError(
                        f"Unsafe filename belongs to a critical Claude Desktop payload path: {member.name!r}"
                    )
                skipped.append(member.name)
                print(
                    f"[WARNING] Skipping DEB archive entry with RPM-unsafe filename: {member.name!r}",
                    file=sys.stderr,
                )
                continue
            if member.isfile():
                payload = archive.extractfile(member)
                if payload is None:
                    raise RuntimeError(f"Could not read regular DEB archive member: {member.name}")
                normalized = member.name.removeprefix("./").rstrip("/")
                if normalized in integration_targets:
                    with payload:
                        content = read_limited_stream(
                            payload,
                            MAX_DESKTOP_INTEGRATION_FILE_SIZE,
                            deadline,
                            ARCHIVE_PROCESSING_TIMEOUT_SECONDS,
                            "Desktop integration resource",
                        )
                    output.addfile(member, io.BytesIO(content))
                    generated = copy.copy(member)
                    generated.name = integration_targets[normalized]
                    generated.mode = 0o644
                    generated.uid = 0
                    generated.gid = 0
                    generated.uname = "root"
                    generated.gname = "root"
                    generated.type = tarfile.REGTYPE
                    generated.linkname = ""
                    generated.size = len(content)
                    generated.pax_headers = {}
                    output.addfile(generated, io.BytesIO(content))
                else:
                    with payload:
                        output.addfile(
                            member,
                            DeadlineReader(
                                payload,
                                deadline,
                                ARCHIVE_PROCESSING_TIMEOUT_SECONDS,
                                "DEB data archive filtering",
                            ),
                        )
            else:
                output.addfile(member, None)

    try:
        with tempfile.TemporaryFile() as decompressed:
            decompress_data_archive(source, decompressed, deadline=deadline)
            original_listing = validate_decompressed_archive(
                decompressed, deadline, require_chrome_sandbox=require_chrome_sandbox
            )
            integration_targets = desktop_integration_targets(
                original_listing, required=require_desktop_integration
            )
            decompressed.seek(0)
            with tarfile.open(
                fileobj=DeadlineReader(
                    decompressed,
                    deadline,
                    ARCHIVE_PROCESSING_TIMEOUT_SECONDS,
                    "DEB data archive filtering",
                ),
                mode="r|",
                tarinfo=BoundedTarInfo,
            ) as archive:
                with tarfile.open(destination, mode="w:gz", format=tarfile.PAX_FORMAT) as output:
                    copy_members(archive, output)
            check_deadline(
                deadline, ARCHIVE_PROCESSING_TIMEOUT_SECONDS, "DEB data archive filtering"
            )
        if not skipped:
            print("[INFO] No RPM-unsafe filenames found in the DEB payload.", file=sys.stderr)
        return validate_data_archive(destination, deadline=deadline)
    except Exception:
        destination.unlink(missing_ok=True)
        raise


def rpm_file_entries(archive_listing, package_name):
    """List payload files, but claim only package-specific directories."""
    entries = []
    for name in archive_listing:
        is_dir = name.endswith("/")
        path = safe_rpm_path(name)
        if not path:
            continue
        normalized_name = name.removeprefix("./").rstrip("/")
        if is_dir and package_name not in normalized_name.split("/"):
            continue
        if normalized_name == CHROME_SANDBOX_PATH:
            entries.append("%attr(4755,root,root) " + path)
        else:
            entries.append(("%dir " if is_dir else "") + path)
    return sorted(set(entries))


def rpm_architecture(deb_arch):
    mapping = {"amd64": "x86_64", "arm64": "aarch64"}
    if deb_arch not in mapping:
        raise RuntimeError(f"Unsupported official Debian architecture: {deb_arch!r}")
    return mapping[deb_arch]

def parse_debian_version(deb_version):
    """Split a Debian version into epoch, upstream version, and optional revision."""
    epoch = "0"
    if ":" in deb_version:
        epoch, deb_version = deb_version.split(":", 1)
        if not epoch.isdigit():
            raise RuntimeError(f"Invalid Debian epoch: {epoch}")
    if "-" in deb_version:
        version, revision = deb_version.rsplit("-", 1)
    else:
        version, revision = deb_version, None
    allowed = re.compile(r"^[A-Za-z0-9.+~^]+$")
    if not allowed.fullmatch(version) or (revision is not None and not allowed.fullmatch(revision)):
        raise RuntimeError(f"Version cannot safely be represented in RPM: {deb_version}")
    return epoch, version, revision


def rpm_version(deb_version, packaging_release=None):
    """Convert Debian EVR and optionally append an independent packaging revision."""
    epoch, version, revision = parse_debian_version(deb_version)
    epoch_field = f"Epoch: {epoch}\n" if epoch != "0" else ""
    release = revision or "1"
    if packaging_release is not None:
        if not re.fullmatch(r"[1-9][0-9]*", str(packaging_release)):
            raise RuntimeError("Packaging release must be a positive integer")
        release = f"{release}.{packaging_release}"
    return epoch_field, version, release



FEDORA_PACKAGE_MAP = {
    "libc6": "glibc",
    "libuuid1": "libuuid",
    "libatspi2.0-0": "at-spi2-core",
    "libdrm2": "libdrm",
    "libgbm1": "mesa-libgbm",
    "libgtk-3-0": "gtk3",
    "libnotify4": "libnotify",
    "libnss3": "nss",
    "libsecret-1-0": "libsecret",
    "libxcb-dri3-0": "libxcb",
    "libxtst6": "libXtst",
    "libasound2": "alsa-lib",
    "libasound2t64": "alsa-lib",
    "libatk1.0-0": "atk",
    "libatk-bridge2.0-0": "at-spi2-atk",
    "libcairo2": "cairo",
    "libdbus-1-3": "dbus-libs",
    "libexpat1": "expat",
    "libglib2.0-0": "glib2",
    "libglib2.0-bin": "glib2",
    "libpipewire-0.3-0": "pipewire-libs",
    "libnspr4": "nspr",
    "libpango-1.0-0": "pango",
    "libx11-6": "libX11",
    "libxcomposite1": "libXcomposite",
    "libxdamage1": "libXdamage",
    "libxext6": "libXext",
    "libxfixes3": "libXfixes",
    "libxkbcommon0": "libxkbcommon",
    "libxrandr2": "libXrandr",
    "libxshmfence1": "libxshmfence",
    "libxss1": "libXScrnSaver",
    "libxcb1": "libxcb",
    "libxrender1": "libXrender",
    "libxinerama1": "libXinerama",
    "libxcursor1": "libXcursor",
    "libxi6": "libXi",
    "libfontconfig1": "fontconfig",
    "libfreetype6": "freetype",
    "libstdc++6": "libstdc++",
    "libgcc-s1": "libgcc",
    "libz1": "zlib",
    "libudev1": "systemd-libs",
    "libsystemd0": "systemd-libs",
    "libwayland-client0": "libwayland-client",
    "libwayland-cursor0": "libwayland-cursor",
    "libwayland-egl1": "libwayland-egl",
    "libwayland-server0": "libwayland-server",
    "libappindicator3-1": "libappindicator-gtk3",
    "xdg-utils": "xdg-utils",
    "dbus": "dbus",
    "dbus-session-bus": "dbus",
    "default-dbus-session-bus": "dbus",
    "kde-cli-tools": "kde-cli-tools",
}

SHARED_LIBRARY_DEBIAN_PACKAGES = {
    "libc6", "libuuid1", "libatspi2.0-0", "libdrm2", "libgbm1", "libgtk-3-0",
    "libnotify4", "libnss3", "libsecret-1-0", "libxcb-dri3-0", "libxtst6",
    "libasound2", "libasound2t64", "libatk1.0-0", "libatk-bridge2.0-0",
    "libcairo2", "libdbus-1-3", "libexpat1", "libglib2.0-0", "libnspr4",
    "libpango-1.0-0", "libx11-6", "libxcomposite1", "libxdamage1", "libxext6",
    "libxfixes3", "libxkbcommon0", "libxrandr2", "libxshmfence1", "libxss1",
    "libxcb1", "libxrender1", "libxinerama1", "libxcursor1", "libxi6",
    "libfontconfig1", "libfreetype6", "libstdc++6", "libgcc-s1", "libz1",
    "libudev1", "libsystemd0", "libwayland-client0", "libwayland-cursor0",
    "libwayland-egl1", "libwayland-server0", "libappindicator3-1", "libpipewire-0.3-0",
}



def resolve_fedora_package(debian_name, rpm_arch=None, fedora_version=None):
    """Resolve a Debian dependency against the requested Fedora release and architecture."""
    command = ["dnf"]
    if fedora_version:
        if str(fedora_version) not in {"44", "45"}:
            raise RuntimeError(f"Unsupported Fedora release for dependency lookup: {fedora_version}")
        command.extend(["--releasever", str(fedora_version)])
    if rpm_arch:
        if rpm_arch not in {"x86_64", "aarch64"}:
            raise RuntimeError(f"Unsupported RPM architecture for dependency lookup: {rpm_arch}")
        command.extend(["--forcearch", rpm_arch])
    command.extend(["-q", "repoquery", "--available", "--whatprovides", debian_name, "--qf", "%{name}"])
    result = run(command, capture=True, timeout=120)
    candidates = sorted({line.strip() for line in result.stdout.splitlines() if line.strip()})
    if debian_name in candidates:
        return debian_name
    if len(candidates) == 1:
        print(f"[INFO] Resolved Debian dependency {debian_name} via Fedora Provides to {candidates[0]}", file=sys.stderr)
        return candidates[0]
    if len(candidates) > 1:
        print(f"[WARNING] Ambiguous Fedora providers for {debian_name}: " + ", ".join(candidates), file=sys.stderr)
    return None


def split_dependency_groups(value, separator):
    result, current, depth = [], [], 0
    for char in value:
        if char == "(":
            depth += 1
        elif char == ")":
            depth = max(0, depth - 1)
        if char == separator and depth == 0:
            item = "".join(current).strip()
            if item:
                result.append(item)
            current = []
        else:
            current.append(char)
    item = "".join(current).strip()
    if item:
        result.append(item)
    return result


def convert_debian_dependencies(fields, package_resolver=None):
    lines = []
    errors = []
    for field_name, rpm_tag in (("Pre-Depends", "Requires(pre)"), ("Depends", "Requires")):
        for group in split_dependency_groups(fields.get(field_name, ""), ","):
            alternatives = []
            group_errors = []
            atoms = split_dependency_groups(group, "|")
            for atom in atoms:
                atom = re.sub(r"\s*\[[^\]]*\]", "", atom)
                atom = re.sub(r"\s*<[^>]*>", "", atom).strip()
                match = re.fullmatch(
                    r"([A-Za-z0-9][A-Za-z0-9+.-]*)(?::[A-Za-z0-9_-]+)?"
                    r"(?:\s*\(\s*(<<|<=|=|>=|>>)\s*([^)]+)\s*\))?",
                    atom,
                )
                if not match:
                    group_errors.append(f"Unsupported Debian dependency expression: {atom}")
                    continue
                deb_name, operator, deb_version = match.groups()
                fedora_name = FEDORA_PACKAGE_MAP.get(deb_name)
                if not fedora_name and package_resolver:
                    fedora_name = package_resolver(deb_name)
                if not fedora_name:
                    if len(atoms) > 1:
                        group_errors.append(
                            f"Cannot safely translate OR dependency group {group!r}: "
                            f"no Fedora mapping for alternative {deb_name!r}."
                        )
                    else:
                        group_errors.append(
                            f"No Fedora package mapping for Debian dependency {deb_name}; "
                            "add an explicit mapping instead of emitting a Debian package name."
                        )
                    continue
                if operator:
                    if deb_name not in SHARED_LIBRARY_DEBIAN_PACKAGES:
                        group_errors.append(
                            f"Cannot safely translate versioned Debian dependency {deb_name} "
                            f"({operator} {deb_version.strip()}) to a Fedora RPM version; "
                            "Debian and RPM package versions are not directly comparable."
                        )
                        continue
                    print(
                        f"[INFO] Keeping {fedora_name} as an unversioned requirement for "
                        f"{deb_name}; RPM's ELF dependency generator enforces the required ABI.",
                        file=sys.stderr,
                    )
                alternatives.append(fedora_name)
            if group_errors:
                errors.extend(f"{field_name}: {error}" for error in group_errors)
                continue
            if alternatives:
                expression = alternatives[0] if len(alternatives) == 1 else "(" + " or ".join(alternatives) + ")"
                lines.append(f"{rpm_tag}: {expression}")
    if errors:
        raise RuntimeError("Debian dependency conversion failed:\n" + "\n".join(f"- {error}" for error in errors))
    return lines


def extract_changelog(data_archive):
    """Return a size- and time-bounded Debian changelog from the validated payload."""
    deadline = time.monotonic() + CHANGELOG_TIMEOUT_SECONDS
    compressed_changelog = None
    plain_changelog = None
    member_count = 0
    compressed_pattern = re.compile(
        r"(?:^|/)usr/share/doc/claude-desktop/changelog(?:\.Debian)?\.gz$"
    )
    plain_pattern = re.compile(
        r"(?:^|/)usr/share/doc/claude-desktop/changelog(?:\.Debian)?$"
    )

    with tempfile.TemporaryFile() as decompressed:
        decompress_data_archive(
            data_archive,
            decompressed,
            deadline=deadline,
            timeout_seconds=CHANGELOG_TIMEOUT_SECONDS,
        )
        with tarfile.open(
            fileobj=DeadlineReader(
                decompressed,
                deadline,
                CHANGELOG_TIMEOUT_SECONDS,
                "DEB changelog extraction",
            ),
            mode="r|",
            tarinfo=BoundedTarInfo,
        ) as archive:
            for member in archive:
                check_deadline(deadline, CHANGELOG_TIMEOUT_SECONDS, "DEB changelog extraction")
                member_count += 1
                if member_count > MAX_ARCHIVE_MEMBERS:
                    raise RuntimeError(
                        f"DEB changelog archive exceeds the {MAX_ARCHIVE_MEMBERS}-member limit"
                    )
                if not member.isfile():
                    continue
                is_compressed = bool(compressed_pattern.search(member.name))
                is_plain = bool(plain_pattern.search(member.name))
                if not is_compressed and not is_plain:
                    continue
                if (is_compressed and compressed_changelog is not None) or (
                    is_plain and plain_changelog is not None
                ):
                    continue
                if member.size > MAX_CHANGELOG_SIZE:
                    raise RuntimeError(
                        f"DEB changelog member exceeds the {MAX_CHANGELOG_SIZE}-byte limit"
                    )
                payload = archive.extractfile(member)
                if payload is None:
                    continue
                with payload:
                    content = read_limited_stream(
                        payload,
                        MAX_CHANGELOG_SIZE,
                        deadline,
                        CHANGELOG_TIMEOUT_SECONDS,
                        "DEB changelog member",
                    )
                if is_compressed:
                    compressed_changelog = content
                else:
                    plain_changelog = content

    if compressed_changelog is not None:
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(compressed_changelog), mode="rb") as changelog:
                raw = read_limited_stream(
                    changelog,
                    MAX_CHANGELOG_SIZE,
                    deadline,
                    CHANGELOG_TIMEOUT_SECONDS,
                    "Decompressed DEB changelog",
                )
        except (OSError, EOFError) as exc:
            raise RuntimeError(f"Could not safely decompress the DEB changelog: {exc}") from exc
        return raw.decode("utf-8", errors="replace")
    if plain_changelog is not None:
        return plain_changelog.decode("utf-8", errors="replace")
    return None


def rpm_changelog(debian_text, version, release):
    from datetime import datetime

    maintainer_entry = (
        f"* {datetime.now().strftime('%a %b %d %Y')} "
        "Ehab El-Gedawy <ehabsas@gmail.com> - "
        f"{version}-{release}\n"
        "- Build and package Claude Desktop for Fedora from Anthropic's official DEB.\n\n"
    )
    if not debian_text:
        return maintainer_entry + (
            "- Package imported from Anthropic's official Debian binary package.\n"
            "- The upstream DEB did not contain a Debian changelog file.\n"
        )
    # Changelog text comes from the downloaded DEB; escape RPM macros before parsing.
    debian_text = debian_text.replace("%", "%%")
    blocks = re.split(r"(?m)^(?=[^\s].+\s\([^\n]+\)\s)", debian_text.strip())
    output = []
    for block in blocks:
        if not block.strip():
            continue
        header = re.match(r"([^\s]+)\s+\(([^)]+)\)", block)
        footer = re.search(r"^\s*--\s*(.*?)\s+<([^>]+)>\s+(.+)$", block, re.M)
        if not header:
            continue
        entry_version = header.group(2)
        epoch, ver, rel = rpm_version(entry_version)
        if footer:
            author, email, date_text = footer.groups()
            try:
                date = parsedate_to_datetime(date_text).strftime("%a %b %d %Y")
            except (TypeError, ValueError):
                date = __import__('datetime').datetime.now().strftime("%a %b %d %Y")
        else:
            author, email = "Claude Desktop Fedora Maintainers", "noreply@example.invalid"
            date = __import__('datetime').datetime.now().strftime("%a %b %d %Y")
        output.append(f"* {date} {author} <{email}> - {ver}-{rel}")
        for line in block.splitlines()[1:]:
            line = line.strip()
            if line.startswith("--"):
                break
            if line.startswith("*"):
                line = "- " + line.lstrip("* ").strip()
            elif line:
                line = "  " + line
            if line:
                output.append(line)
        output.append("")
    if not output:
        raise RuntimeError("The DEB changelog exists but could not be parsed")
    return maintainer_entry + "\n".join(output).rstrip() + "\n"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("deb")
    parser.add_argument("-o", "--output-dir", default="dist")
    parser.add_argument("--fedora-version", choices=("44", "45"))
    parser.add_argument("--packaging-release", default="1",
                        help="Independent positive integer RPM packaging revision")
    args = parser.parse_args()
    deb = Path(args.deb).resolve()
    out = Path(args.output_dir).resolve()
    out.mkdir(parents=True, exist_ok=True)
    if not deb.is_file():
        parser.error(f"DEB not found: {deb}")
    if deb.stat().st_size > MAX_DEB_FILE_SIZE:
        raise RuntimeError(f"DEB exceeds the {MAX_DEB_FILE_SIZE}-byte input limit: {deb}")

    with tempfile.TemporaryDirectory(prefix="claude-deb2rpm-") as tmp:
        tmp = Path(tmp)
        members = run(["ar", "t", str(deb)], capture=True).stdout.splitlines()
        control_members = [m for m in members if re.fullmatch(r"control\.tar(?:\.(?:xz|gz|bz2|zst|lzma))?", m)]
        data_members = [m for m in members if re.fullmatch(r"data\.tar(?:\.(?:xz|gz|bz2|zst|lzma))?", m)]
        if len(control_members) != 1 or len(data_members) != 1:
            raise RuntimeError("DEB must contain exactly one control.tar.* and one data.tar.* member")
        control_archive = tmp / control_members[0]
        data_archive = out / data_members[0]
        extract_ar_member(
            deb, control_members[0], control_archive,
            max_size=MAX_CONTROL_ARCHIVE_SIZE,
            timeout_seconds=CONTROL_ARCHIVE_TIMEOUT_SECONDS,
            description="DEB control archive",
        )
        extract_ar_member(
            deb, data_members[0], data_archive,
            max_size=MAX_DEB_FILE_SIZE,
            timeout_seconds=ARCHIVE_PROCESSING_TIMEOUT_SECONDS,
            description="DEB data archive member",
        )
        control_name = extract_control_file(control_archive, tmp / "control")
        fields = control_fields(control_name)

    if fields.get("Package") != "claude-desktop":
        raise RuntimeError(f"Unexpected Debian package name: {fields.get('Package')!r}")
    rpm_arch = rpm_architecture(fields.get("Architecture"))
    epoch, version, release = rpm_version(fields["Version"], args.packaging_release)
    description = fields.get("Description", "Claude Desktop").splitlines()
    summary = description[0].replace("%", "%%")[:200]
    long_description = "\n".join(description[1:]).strip() or summary
    long_description = long_description.replace("%", "%%")
    if not data_archive.name.endswith(ARCHIVE_SUFFIXES):
        raise RuntimeError(f"Unsupported data archive format: {data_archive.name}")
    filtered_archive = out / "claude-desktop-data.tar.gz"
    listing = filter_data_archive(
        data_archive,
        filtered_archive,
        require_desktop_integration=True,
        require_chrome_sandbox=True,
    )
    data_archive.unlink()
    data_archive = filtered_archive
    archive_name = data_archive.name
    extract = "tar -xzf %{SOURCE0} -C %{buildroot}"
    files = rpm_file_entries(listing, fields["Package"])
    if not files:
        raise RuntimeError("Could not derive a non-empty RPM %files list from data.tar")

    changelog = rpm_changelog(extract_changelog(data_archive), version, release)
    (out / "claude-desktop.changes").write_text(changelog, encoding="utf-8")
    dependency_lines = "\n".join(
        convert_debian_dependencies(
            fields,
            package_resolver=lambda name: resolve_fedora_package(
                name, rpm_arch=rpm_arch, fedora_version=args.fedora_version
            ),
        )
    )
    spec = f"""Name:           claude-desktop
Version:        {version}
Release:        {release}%{{?dist}}
Packager:       Ehab El-Gedawy <ehabsas@gmail.com>
{epoch}Summary:        {summary}
License:        LicenseRef-proprietary
URL:            https://claude.ai/
ExclusiveArch:  {rpm_arch}
Source0:        {archive_name}
{dependency_lines}
AutoReqProv:    yes
Requires(post): shared-mime-info
Requires(postun): shared-mime-info

%description
{long_description}

%prep

%build

%install
mkdir -p %{{buildroot}}
{extract}

%post
/usr/bin/update-mime-database /usr/share/mime >/dev/null 2>&1 || :

%postun
/usr/bin/update-mime-database /usr/share/mime >/dev/null 2>&1 || :

%files
""" + "\n".join(sorted(set(files))) + f"""

%changelog
{changelog}
"""
    spec_path = out / "claude-desktop.spec"
    spec_path.write_text(spec, encoding="utf-8")
    print(f"SPEC={spec_path}")
    print(f"SOURCE={data_archive}")
    print(f"VERSION={version}")
    print(f"RELEASE={release}")
    print(f"CHANGELOG={out / 'claude-desktop.changes'}")


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, OSError, subprocess.CalledProcessError, tarfile.TarError) as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        sys.exit(1)
