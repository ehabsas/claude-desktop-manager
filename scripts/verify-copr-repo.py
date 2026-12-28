#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
# Copyright (C) 2026 Ehab El-Gedawy
"""Verify the published manager RPM in every Fedora/architecture COPR repository."""

import argparse
import bz2
import gzip
import hashlib
import lzma
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

OWNER = "ehabsas"
PROJECT = "claude-desktop-manager"
FEDORA_VERSIONS = ("44", "45")
ARCHITECTURES = ("x86_64", "aarch64")
BASE = "https://download.copr.fedorainfracloud.org/results"
USER_AGENT = "claude-desktop-manager-copr-verifier/2"
RETRYABLE_HTTP_CODES = {404, 408, 429, 500, 502, 503, 504}


def fetch(url, method="GET", headers=None, read_limit=None):
    request_headers = {"User-Agent": USER_AGENT}
    if headers:
        request_headers.update(headers)
    request = urllib.request.Request(url, method=method, headers=request_headers)
    with urllib.request.urlopen(request, timeout=45) as response:
        return response.read() if read_limit is None else response.read(read_limit)


def decompress_metadata(metadata, metadata_url):
    """Decompress primary metadata according to its URL suffix."""
    suffix = urllib.parse.urlsplit(metadata_url).path.lower()
    if suffix.endswith(".gz"):
        return gzip.decompress(metadata)
    if suffix.endswith(".xz"):
        return lzma.decompress(metadata)
    if suffix.endswith(".bz2"):
        return bz2.decompress(metadata)
    if suffix.endswith(".zst"):
        command = ["zstd", "-q", "-d", "-c"]
        error_name = "zstd"
    elif suffix.endswith(".zck"):
        try:
            with tempfile.NamedTemporaryFile(suffix=".zck") as stream:
                stream.write(metadata)
                stream.flush()
                result = subprocess.run(
                    ["unzck", "-c", stream.name],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    check=True,
                )
        except FileNotFoundError as exc:
            raise RuntimeError("zchunk is required to verify .zck repository metadata") from exc
        except subprocess.CalledProcessError as exc:
            detail = exc.stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"Could not decompress zchunk repository metadata: {detail}") from exc
        return result.stdout
    elif suffix.endswith(".xml"):
        return metadata
    else:
        raise RuntimeError(f"Unsupported primary metadata compression: {suffix or 'unknown'}")

    try:
        result = subprocess.run(
            command,
            input=metadata,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
        )
    except FileNotFoundError as exc:
        raise RuntimeError(f"{error_name} is required to verify repository metadata") from exc
    except subprocess.CalledProcessError as exc:
        detail = exc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"Could not decompress repository metadata: {detail}") from exc
    return result.stdout


def repository_url(base, href):
    """Resolve repository-relative URLs without allowing metadata to redirect off-host."""
    url = urllib.parse.urljoin(base, href)
    parsed = urllib.parse.urlsplit(url)
    expected = urllib.parse.urlsplit(base)
    if parsed.scheme != "https" or parsed.hostname != expected.hostname:
        raise RuntimeError(f"Repository metadata contains an unsafe external URL: {href}")
    return url


def verify_metadata_checksum(repomd, metadata, metadata_url):
    """Verify checksum and optional size for the exact compressed metadata bytes."""
    ns = {"r": "http://linux.duke.edu/metadata/repo"}
    data = repomd.find("r:data[@type='primary']", ns)
    if data is None:
        raise RuntimeError("repomd.xml has no primary metadata entry")
    checksum = data.find("r:checksum", ns)
    if checksum is None or not checksum.text or not checksum.get("type"):
        raise RuntimeError("repomd.xml primary metadata checksum is missing")
    algorithm = checksum.get("type").lower().replace("-", "")
    try:
        digest = hashlib.new(algorithm, metadata).hexdigest()
    except ValueError as exc:
        raise RuntimeError(f"Unsupported primary metadata checksum algorithm: {algorithm}") from exc
    if digest.lower() != checksum.text.strip().lower():
        raise RuntimeError(f"Primary metadata checksum mismatch: {metadata_url}")
    size = data.findtext("r:size", namespaces=ns)
    if size is not None and int(size) != len(metadata):
        raise RuntimeError(f"Primary metadata size mismatch: {metadata_url}")


def check_rpm_download(url):
    """Follow HTTP redirects and verify a real RPM GET returns at least one byte."""
    content = fetch(url, headers={"Range": "bytes=0-0"}, read_limit=1)
    if not content:
        raise RuntimeError(f"RPM download returned an empty response: {url}")


def verify_repository(fedora, architecture, version, release):
    base = f"{BASE}/{OWNER}/{PROJECT}/fedora-{fedora}-{architecture}/"
    repomd_url = urllib.parse.urljoin(base, "repodata/repomd.xml")
    repomd = ET.fromstring(fetch(repomd_url))
    ns = {"r": "http://linux.duke.edu/metadata/repo"}
    primary = repomd.find("r:data[@type='primary']/r:location", ns)
    if primary is None or not primary.get("href"):
        raise RuntimeError(f"{fedora}/{architecture}: primary metadata location is missing")
    metadata_url = repository_url(base, primary.get("href"))
    compressed_metadata = fetch(metadata_url)
    verify_metadata_checksum(repomd, compressed_metadata, metadata_url)
    metadata = decompress_metadata(compressed_metadata, metadata_url)
    root = ET.fromstring(metadata)
    common = {"c": "http://linux.duke.edu/metadata/common"}
    matches = []
    for package in root.findall("c:package", common):
        name = package.findtext("c:name", namespaces=common)
        arch = package.findtext("c:arch", namespaces=common)
        version_node = package.find("c:version", common)
        location = package.find("c:location", common)
        if name == "claude-desktop-manager" and version_node is not None and location is not None:
            if arch == "noarch" and version_node.get("ver") == version and version_node.get("rel") == f"{release}.fc{fedora}":
                matches.append(location.get("href"))
    if len(matches) != 1 or not matches[0]:
        raise RuntimeError(
            f"{fedora}/{architecture}: expected exactly one "
            f"claude-desktop-manager-{version}-{release}.fc{fedora}.noarch RPM; found {len(matches)}"
        )
    rpm_url = repository_url(base, matches[0])
    check_rpm_download(rpm_url)
    print(f"Verified Fedora {fedora} {architecture}: {rpm_url}")


def verify_all(version, release, timeout=300, interval=15):
    """Retry repository propagation failures for a bounded period."""
    deadline = time.monotonic() + timeout
    repositories = [(f, a) for f in FEDORA_VERSIONS for a in ARCHITECTURES]
    pending = set(repositories)
    last_errors = {}
    while pending:
        for fedora, architecture in tuple(pending):
            label = f"{fedora}/{architecture}"
            try:
                verify_repository(fedora, architecture, version, release)
            except urllib.error.HTTPError as exc:
                try:
                    last_errors[label] = f"HTTP {exc.code}: {exc.reason}"
                    if exc.code not in RETRYABLE_HTTP_CODES:
                        raise RuntimeError(
                            f"{label}: non-retryable repository HTTP error: {last_errors[label]}"
                        ) from exc
                finally:
                    exc.close()
            except (urllib.error.URLError, TimeoutError, ET.ParseError, OSError, RuntimeError, ValueError) as exc:
                last_errors[label] = str(exc)
            else:
                pending.remove((fedora, architecture))
                last_errors.pop(label, None)
        if not pending:
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            details = "; ".join(f"{name}: {last_errors.get(name, 'not verified')}" for name in sorted(last_errors))
            raise RuntimeError(f"Timed out waiting for COPR repository metadata/package propagation: {details}")
        print(
            f"Waiting for COPR repository propagation ({len(pending)} repository/repositories remain; "
            f"{int(remaining)}s left).",
            file=sys.stderr,
        )
        time.sleep(min(interval, remaining))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--version", required=True)
    parser.add_argument("--release", required=True)
    parser.add_argument("--timeout", type=int, default=300)
    parser.add_argument("--interval", type=int, default=15)
    args = parser.parse_args()
    if args.timeout < 0 or args.interval <= 0:
        parser.error("--timeout must be non-negative and --interval must be positive")
    verify_all(args.version, args.release, args.timeout, args.interval)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ET.ParseError, RuntimeError, urllib.error.URLError) as exc:
        print(f"[ERROR] COPR repository verification failed: {exc}", file=sys.stderr)
        sys.exit(1)
