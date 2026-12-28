#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
# Copyright (C) 2026 Ehab El-Gedawy
"""Fetch Claude Desktop DEBs from Anthropic's architecture-specific APT indexes."""

import argparse
import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urljoin, urlparse

BASE = "https://downloads.claude.ai/claude-desktop/apt/stable/"
KEY_URL = "https://downloads.claude.ai/claude-desktop/key.asc"
KEY_FINGERPRINT = "31DDDE24DDFAB679F42D7BD2BAA929FF1A7ECACE"
SUPPORTED_ARCHES = {"amd64", "arm64"}
MAX_PACKAGES_INDEX_SIZE = 32 * 1024 * 1024
MAX_APT_METADATA_SIZE = 8 * 1024 * 1024
MAX_SIGNING_KEY_SIZE = 1024 * 1024
MAX_DEB_SIZE = 1024 * 1024 * 1024
FETCH_TOTAL_TIMEOUT = 300


def deadline_remaining(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Anthropic APT download deadline exceeded")
    return remaining


def run_gpg_command(command, *, deadline, **kwargs):
    """Run one GPG/GPGV process within the shared APT verification deadline."""
    timeout = deadline_remaining(deadline)
    try:
        result = subprocess.run(command, timeout=timeout, **kwargs)
    except subprocess.TimeoutExpired as exc:
        raise TimeoutError(
            f"Anthropic APT verification deadline exceeded while running {command[0]}"
        ) from exc
    deadline_remaining(deadline)
    return result


def set_response_timeout(response, timeout):
    """Set the timeout for the next blocking HTTP read when a socket is exposed."""
    candidates = (
        response,
        getattr(response, "fp", None),
        getattr(getattr(response, "fp", None), "fp", None),
    )
    for candidate in candidates:
        try:
            candidate.raw._sock.settimeout(timeout)
            return
        except (AttributeError, OSError):
            continue


def paragraphs(text):
    for block in text.split("\n\n"):
        fields = {}
        current = None
        for line in block.splitlines():
            if line.startswith((" ", "\t")) and current:
                fields[current] += "\n" + line[1:]
            elif ":" in line:
                current, value = line.split(":", 1)
                current = current.strip()
                fields[current] = value.strip()
            else:
                current = None
        if fields:
            yield fields



def read_response_chunk(response, amount):
    """Read at most one buffered/raw chunk so the overall deadline is rechecked frequently."""
    reader = getattr(response, "read1", None)
    if not callable(reader):
        reader = getattr(getattr(response, "fp", None), "read1", None)
    if not callable(reader):
        reader = response.read
    return reader(amount)


def download_bytes(url, timeout=60, *, max_bytes=MAX_APT_METADATA_SIZE, deadline=None):
    """Download bounded APT metadata while enforcing a total wall-clock deadline."""
    if max_bytes <= 0:
        raise ValueError("max_bytes must be positive")
    if deadline is None:
        deadline = time.monotonic() + timeout
    request = urllib.request.Request(
        url, headers={"User-Agent": "claude-desktop-fedora-rpm/1"}
    )
    remaining = deadline_remaining(deadline)
    try:
        response_context = urllib.request.urlopen(
            request, timeout=min(timeout, remaining)
        )
    except socket.timeout as exc:
        raise TimeoutError(f"Timed out connecting to APT metadata: {url}") from exc

    with response_context as response:
        headers = getattr(response, "headers", {})
        content_length = headers.get("Content-Length") if headers else None
        if content_length and content_length.isdigit() and int(content_length) > max_bytes:
            raise RuntimeError(
                f"APT response exceeds the {max_bytes}-byte limit: {url}"
            )
        chunks = []
        total = 0
        while True:
            remaining = deadline_remaining(deadline)
            set_response_timeout(response, min(timeout, remaining))
            try:
                chunk = read_response_chunk(response, min(65536, max_bytes + 1 - total))
            except socket.timeout as exc:
                raise TimeoutError(f"Timed out downloading APT metadata: {url}") from exc
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise RuntimeError(
                    f"APT response exceeds the {max_bytes}-byte limit: {url}"
                )
            chunks.append(chunk)
        deadline_remaining(deadline)
        return b"".join(chunks)


def download_verified_package(url, target, expected_sha256, expected_size, deadline=None):
    """Stream a signed-size-bounded DEB and publish it only after size and digest checks."""
    if not re.fullmatch(r"[0-9a-fA-F]{64}", expected_sha256):
        raise RuntimeError(f"Invalid SHA256 value for upstream DEB: {expected_sha256!r}")
    if (
        not isinstance(expected_size, int)
        or expected_size <= 0
        or expected_size > MAX_DEB_SIZE
    ):
        raise RuntimeError(f"Invalid or excessive signed DEB size: {expected_size!r}")
    if deadline is None:
        deadline = time.monotonic() + FETCH_TOTAL_TIMEOUT

    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".part", dir=target.parent
    )
    temporary_path = Path(temporary_name)
    digest = hashlib.sha256()
    total = 0
    try:
        with os.fdopen(descriptor, "wb") as output:
            request = urllib.request.Request(
                url, headers={"User-Agent": "claude-desktop-fedora-rpm/1"}
            )
            remaining = deadline_remaining(deadline)
            try:
                response_context = urllib.request.urlopen(
                    request, timeout=min(60, remaining)
                )
            except socket.timeout as exc:
                raise TimeoutError(
                    f"Timed out connecting to upstream DEB: {url}"
                ) from exc

            with response_context as response:
                while True:
                    remaining = deadline_remaining(deadline)
                    set_response_timeout(response, min(60, remaining))
                    try:
                        chunk = read_response_chunk(
                            response, min(1024 * 1024, expected_size + 1 - total)
                        )
                    except socket.timeout as exc:
                        raise TimeoutError(
                            f"Timed out downloading upstream DEB: {url}"
                        ) from exc
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > expected_size:
                        raise RuntimeError(
                            f"Downloaded DEB exceeds its signed Size ({expected_size} bytes)"
                        )
                    digest.update(chunk)
                    output.write(chunk)

        deadline_remaining(deadline)
        if total != expected_size:
            raise RuntimeError(
                f"Downloaded DEB size mismatch: expected {expected_size}, got {total}"
            )
        actual_sha256 = digest.hexdigest()
        if actual_sha256 != expected_sha256.lower():
            raise RuntimeError(
                f"SHA256 mismatch for {target.name}: "
                f"expected {expected_sha256.lower()}, got {actual_sha256}"
            )
        temporary_path.replace(target)
        return actual_sha256
    except BaseException:
        temporary_path.unlink(missing_ok=True)
        raise


def verify_signed_index(index_bytes, architecture, deadline=None):
    """Verify signed Anthropic APT metadata and the exact Packages index digest and size."""
    if deadline is None:
        deadline = time.monotonic() + FETCH_TOTAL_TIMEOUT
    inrelease_url = BASE + "dists/stable/InRelease"
    key_bytes = download_bytes(KEY_URL, max_bytes=MAX_SIGNING_KEY_SIZE, deadline=deadline)
    try:
        inrelease_bytes = download_bytes(inrelease_url, max_bytes=MAX_APT_METADATA_SIZE, deadline=deadline)
        inrelease_download_error = None
    except Exception as exc:
        inrelease_bytes = None
        inrelease_download_error = str(exc)
    metadata_bytes = None
    metadata_source = None
    with tempfile.TemporaryDirectory(prefix="claude-apt-trust-") as directory:
        directory = Path(directory)
        key_path = directory / "anthropic-key.asc"
        keyring_path = directory / "anthropic-keyring.gpg"
        inrelease_path = directory / "InRelease"
        key_path.write_bytes(key_bytes)
        if inrelease_bytes is not None:
            inrelease_path.write_bytes(inrelease_bytes)

        fingerprint = run_gpg_command(
            ["gpg", "--batch", "--with-colons", "--show-keys", str(key_path)],
            deadline=deadline,
            check=True, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        ).stdout
        primary_fingerprints = []
        expect_primary_fingerprint = False
        for line in fingerprint.splitlines():
            if line.startswith("pub:"):
                expect_primary_fingerprint = True
            elif line.startswith(("sub:", "uid:", "uat:")):
                expect_primary_fingerprint = False
            elif line.startswith("fpr:") and expect_primary_fingerprint:
                primary_fingerprints.append(line.split(":")[-2].upper())
                expect_primary_fingerprint = False
        if primary_fingerprints != [KEY_FINGERPRINT]:
            raise RuntimeError(
                "Anthropic APT signing-key primary fingerprint mismatch: "
                + (", ".join(primary_fingerprints) or "no primary fingerprint found")
            )

        gnupg_home = directory / "gnupg"
        gnupg_home.mkdir(mode=0o700)
        run_gpg_command(
            ["gpg", "--homedir", str(gnupg_home), "--batch", "--import", str(key_path)],
            deadline=deadline,
            check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        with keyring_path.open("wb") as keyring_file:
            run_gpg_command(
                ["gpg", "--homedir", str(gnupg_home), "--batch", "--export", KEY_FINGERPRINT],
                deadline=deadline,
                check=True, stdout=keyring_file, stderr=subprocess.PIPE,
            )
        if keyring_path.stat().st_size == 0:
            raise RuntimeError("Could not export the pinned Anthropic signing key")

        if inrelease_bytes is not None:
            verification = run_gpg_command(
                ["gpgv", "--keyring", str(keyring_path), str(inrelease_path)],
                deadline=deadline,
                check=False, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
        else:
            verification = None

        if verification is not None and verification.returncode == 0:
            metadata_bytes = inrelease_bytes
            metadata_source = "InRelease"
        else:
            inrelease_error = inrelease_download_error or (
                verification.stderr.strip() or verification.stdout.strip() or "no GPG diagnostic"
            )
            release_path = directory / "Release"
            signature_path = directory / "Release.gpg"
            try:
                release_bytes = download_bytes(BASE + "dists/stable/Release", max_bytes=MAX_APT_METADATA_SIZE, deadline=deadline)
                signature_bytes = download_bytes(BASE + "dists/stable/Release.gpg", max_bytes=MAX_SIGNING_KEY_SIZE, deadline=deadline)
                release_path.write_bytes(release_bytes)
                signature_path.write_bytes(signature_bytes)
                detached_verification = run_gpg_command(
                    ["gpgv", "--keyring", str(keyring_path), str(signature_path), str(release_path)],
                    deadline=deadline,
                    check=False, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                )
                if detached_verification.returncode != 0:
                    detached_error = (
                        detached_verification.stderr.strip()
                        or detached_verification.stdout.strip()
                        or "no GPG diagnostic"
                    )
                    raise RuntimeError(detached_error)
                metadata_bytes = release_bytes
                metadata_source = "Release.gpg"
            except Exception as exc:
                raise RuntimeError(
                    "Neither Anthropic InRelease nor detached Release.gpg metadata "
                    f"could be verified. InRelease: {inrelease_error}; detached fallback: {exc}"
                ) from exc

    if metadata_source == "InRelease":
        signed_text = metadata_bytes.decode("utf-8").replace("\r\n", "\n")
        if not signed_text.startswith("-----BEGIN PGP SIGNED MESSAGE-----"):
            raise RuntimeError("Anthropic InRelease is not an inline-signed cleartext document")
        try:
            body = signed_text.split("\n\n", 1)[1].split("-----BEGIN PGP SIGNATURE-----", 1)[0]
        except IndexError as exc:
            raise RuntimeError("Malformed Anthropic InRelease document") from exc
    else:
        print("[INFO] InRelease unavailable or unverifiable; using independently verified Release.gpg.", file=sys.stderr)
        body = metadata_bytes.decode("utf-8")

    release_fields = {}
    for line in body.splitlines():
        if line == "SHA256:":
            break
        if ":" in line and not line[0].isspace():
            name, value = line.split(":", 1)
            release_fields[name.strip()] = value.strip()
    if release_fields.get("Valid-Until"):
        try:
            valid_until = parsedate_to_datetime(release_fields["Valid-Until"])
            if valid_until.tzinfo is None:
                valid_until = valid_until.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError) as exc:
            raise RuntimeError("Signed InRelease has an invalid Valid-Until field") from exc
        if datetime.now(timezone.utc) > valid_until:
            raise RuntimeError("Anthropic signed InRelease metadata has expired")

    expected_path = f"main/binary-{architecture}/Packages"
    in_sha256 = False
    expected_digest = None
    expected_size = None
    for line in body.splitlines():
        if line == "SHA256:":
            in_sha256 = True
            continue
        if in_sha256 and re.match(r"^[A-Za-z][A-Za-z0-9-]*:$", line):
            break
        if in_sha256:
            match = re.fullmatch(r"\s*([0-9a-fA-F]{64})\s+(\d+)\s+(.+?)\s*", line)
            if match and match.group(3) == expected_path:
                expected_digest = match.group(1).lower()
                expected_size = int(match.group(2))
                break
    if not expected_digest or expected_size is None:
        raise RuntimeError(f"Signed APT Release metadata does not list SHA256 and size for {expected_path}")
    if len(index_bytes) != expected_size:
        raise RuntimeError(f"APT Packages index size mismatch: expected {expected_size}, got {len(index_bytes)}")
    actual_digest = hashlib.sha256(index_bytes).hexdigest()
    if actual_digest != expected_digest:
        raise RuntimeError(
            f"APT Packages index SHA256 mismatch: expected {expected_digest}, got {actual_digest}"
        )
    return metadata_source


def debian_version_gt(left, right):
    result = subprocess.run(
        ["dpkg", "--compare-versions", left, "gt", right],
        check=False,
    )
    if result.returncode == 0:
        return True
    if result.returncode == 1:
        return False
    raise RuntimeError(
        f"dpkg could not compare Debian versions {left!r} and {right!r} "
        f"(exit {result.returncode})"
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output-dir", default="dist")
    parser.add_argument("--github-output")
    parser.add_argument("--version")
    parser.add_argument("--architecture", choices=sorted(SUPPORTED_ARCHES), default="amd64")
    parser.add_argument("--metadata-only", action="store_true")
    args = parser.parse_args()

    deadline = time.monotonic() + FETCH_TOTAL_TIMEOUT
    index_url = BASE + f"dists/stable/main/binary-{args.architecture}/Packages"
    index_bytes = download_bytes(index_url, max_bytes=MAX_PACKAGES_INDEX_SIZE, deadline=deadline)
    metadata_source = verify_signed_index(index_bytes, args.architecture, deadline=deadline)
    index = index_bytes.decode("utf-8")

    packages = [
        item for item in paragraphs(index)
        if item.get("Package") == "claude-desktop"
        and item.get("Architecture") == args.architecture
        and item.get("Filename", "").endswith(".deb")
        and item.get("SHA256", "")
    ]
    if not packages:
        raise RuntimeError(
            f"No {args.architecture} claude-desktop package with SHA256 found in {index_url}"
        )

    if args.version:
        matches = [item for item in packages if item["Version"] == args.version]
        if not matches:
            raise RuntimeError(
                f"Requested upstream version {args.version} is unavailable for {args.architecture}"
            )
        latest = matches[0]
    else:
        latest = packages[0]
        for item in packages[1:]:
            if debian_version_gt(item["Version"], latest["Version"]):
                latest = item

    filename = latest["Filename"]
    parsed = urlparse(filename)
    if parsed.scheme or parsed.netloc or filename.startswith("/") or ".." in Path(filename).parts:
        raise RuntimeError(f"Unsafe upstream package path: {filename}")
    url = urljoin(BASE, filename)
    target_dir = Path(args.output_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / Path(filename).name
    expected = latest["SHA256"].lower()
    size_value = latest.get("Size", "")
    if not str(size_value).isdigit() or int(size_value) <= 0 or int(size_value) > MAX_DEB_SIZE:
        raise RuntimeError(
            f"Anthropic Packages index has a missing, invalid, or excessive package Size "
            f"(maximum {MAX_DEB_SIZE} bytes)"
        )
    if not re.fullmatch(r"[0-9a-f]{64}", expected):
        raise RuntimeError(f"Invalid SHA256 value in signed APT Packages index: {expected!r}")
    actual = expected
    if not args.metadata_only:
        actual = download_verified_package(url, target, expected, int(size_value), deadline=deadline)

    metadata = {
        "version": latest["Version"],
        "architecture": latest["Architecture"],
        "filename": Path(filename).name,
        "sha256": actual,
        "size": int(size_value),
        "url": url,
        "index_url": index_url,
        "inrelease_url": BASE + "dists/stable/InRelease",
        "release_url": BASE + "dists/stable/Release",
        "release_signature_url": BASE + "dists/stable/Release.gpg",
        "signing_key_fingerprint": KEY_FINGERPRINT,
        "signed_metadata_source": metadata_source,
    }
    (target_dir / "upstream.json").write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(metadata, sort_keys=True))
    if args.github_output:
        with open(args.github_output, "a", encoding="utf-8") as output:
            output.write(f"version={latest['Version']}\n")
            output.write(f"architecture={latest['Architecture']}\n")
            output.write(f"deb={target}\n")
            output.write(f"url={url}\n")
            output.write(f"sha256={expected}\n")


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, KeyError, subprocess.SubprocessError) as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        sys.exit(1)
