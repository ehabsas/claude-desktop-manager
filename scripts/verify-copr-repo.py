#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
# Copyright (C) 2026 Ehab El-Gedawy
"""Verify the published manager RPM in each Fedora/architecture COPR repository."""

import argparse
import bz2
import gzip
import lzma
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

OWNER = "ehabsas"
PROJECT = "claude-desktop-manager"
FEDORA_VERSIONS = ("44", "45")
ARCHITECTURES = ("x86_64", "aarch64")
BASE = "https://download.copr.fedorainfracloud.org/results"


def fetch(url, method="GET"):
    request = urllib.request.Request(
        url, method=method, headers={"User-Agent": "claude-desktop-manager-copr-verifier/1"}
    )
    with urllib.request.urlopen(request, timeout=45) as response:
        return response.read()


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
        try:
            result = subprocess.run(
                ["zstd", "-q", "-d", "-c"],
                input=metadata,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=True,
            )
        except FileNotFoundError as exc:
            raise RuntimeError("zstd is required to verify .zst repository metadata") from exc
        except subprocess.CalledProcessError as exc:
            detail = exc.stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"Could not decompress zstd repository metadata: {detail}") from exc
        return result.stdout
    if suffix.endswith(".xml"):
        return metadata
    raise RuntimeError(f"Unsupported primary metadata compression: {suffix or 'unknown'}")


def verify_repository(fedora, architecture, version, release):
    base = f"{BASE}/{OWNER}/{PROJECT}/fedora-{fedora}-{architecture}/"
    repomd = ET.fromstring(fetch(urllib.parse.urljoin(base, "repodata/repomd.xml")))
    ns = {"r": "http://linux.duke.edu/metadata/repo"}
    primary = repomd.find("r:data[@type='primary']/r:location", ns)
    if primary is None or not primary.get("href"):
        raise RuntimeError(f"{fedora}/{architecture}: primary metadata location is missing")
    metadata_url = urllib.parse.urljoin(base, primary.get("href"))
    metadata = decompress_metadata(fetch(metadata_url), metadata_url)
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
    rpm_url = urllib.parse.urljoin(base, matches[0])
    fetch(rpm_url, method="HEAD")
    print(f"Verified Fedora {fedora} {architecture}: {rpm_url}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--version", required=True)
    parser.add_argument("--release", required=True)
    args = parser.parse_args()
    for fedora in FEDORA_VERSIONS:
        for architecture in ARCHITECTURES:
            verify_repository(fedora, architecture, args.version, args.release)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ET.ParseError, RuntimeError, urllib.error.URLError) as exc:
        print(f"[ERROR] COPR repository verification failed: {exc}", file=sys.stderr)
        sys.exit(1)
