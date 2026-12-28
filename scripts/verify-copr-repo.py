#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
# Copyright (C) 2026 Ehab El-Gedawy
"""Verify the published manager RPM in every Fedora/architecture COPR repository."""

import argparse
import http.client
import hashlib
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
USER_AGENT = "claude-desktop-manager-copr-verifier/3"
RETRYABLE_HTTP_CODES = {404, 408, 429, 500, 502, 503, 504}
RPM_MAGIC = b"\xed\xab\xee\xdb"


class RepositoryVerificationError(RuntimeError):
    """A permanent integrity, identity, or security failure."""


class RepositoryNotReady(RuntimeError):
    """COPR has not propagated the expected repository metadata/package yet."""


class TransientRepositoryError(RuntimeError):
    """A temporary network or repository availability failure."""


def _remaining(deadline):
    if deadline is None:
        return 45.0
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("COPR repository verification deadline exceeded")
    return min(45.0, remaining)


def _set_response_timeout(response, timeout):
    """Update the underlying HTTP socket timeout for the next blocking read."""
    candidates = (
        response,
        getattr(response, "fp", None),
        getattr(getattr(response, "fp", None), "fp", None),
    )
    for candidate in candidates:
        try:
            candidate.raw._sock.settimeout(timeout)
            return
        except AttributeError:
            continue


def _validate_response_url(response_url, repository_base):
    """Keep the final response URL inside the exact repository origin and path."""
    expected = urllib.parse.urlsplit(repository_base)
    actual = urllib.parse.urlsplit(response_url)
    try:
        same_origin = (actual.scheme == expected.scheme and actual.hostname == expected.hostname
                       and actual.port == expected.port)
    except ValueError as exc:
        raise RepositoryVerificationError("Invalid redirected repository URL") from exc
    decoded_path = actual.path
    for _ in range(5):
        decoded = urllib.parse.unquote(decoded_path)
        if decoded == decoded_path:
            break
        decoded_path = decoded
    escaped_path = (
        "\\" in decoded_path
        or not decoded_path.startswith(expected.path)
        or any(part in (".", "..") for part in decoded_path.split("/"))
    )
    if (
        not same_origin
        or actual.username is not None
        or actual.password is not None
        or actual.query
        or actual.fragment
        or escaped_path
    ):
        raise RepositoryVerificationError(
            f"Repository request redirected outside its allowed path: {response_url}"
        )


class _RepositoryRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Follow redirects only when the target remains inside the same COPR repository."""

    def __init__(self, repository_base):
        super().__init__()
        self.repository_base = repository_base

    def redirect_request(self, request, file_pointer, code, message, headers, new_url):
        _validate_response_url(new_url, self.repository_base)
        return super().redirect_request(
            request, file_pointer, code, message, headers, new_url
        )


def fetch(url, method="GET", headers=None, read_limit=None, deadline=None,
          repository_base=None):
    """Fetch a response while enforcing the deadline and repository URL confinement."""
    request_headers = {"User-Agent": USER_AGENT}
    if headers:
        request_headers.update(headers)
    request = urllib.request.Request(url, method=method, headers=request_headers)
    timeout = _remaining(deadline)
    if repository_base is None:
        response_context = urllib.request.urlopen(request, timeout=timeout)
    else:
        opener = urllib.request.build_opener(
            _RepositoryRedirectHandler(repository_base)
        )
        response_context = opener.open(request, timeout=timeout)
    with response_context as response:
        final_url = response.geturl()
        if repository_base is not None and isinstance(final_url, str):
            _validate_response_url(final_url, repository_base)
        if read_limit is not None:
            chunks = []
            remaining_bytes = read_limit
            while remaining_bytes:
                timeout = _remaining(deadline)
                _set_response_timeout(response, timeout)
                chunk = response.read(remaining_bytes)
                if not chunk:
                    break
                chunks.append(chunk)
                remaining_bytes -= len(chunk)
            _remaining(deadline)
            return b"".join(chunks)

        chunks = []
        while True:
            timeout = _remaining(deadline)
            _set_response_timeout(response, timeout)
            chunk = response.read(65536)
            if not chunk:
                break
            chunks.append(chunk)
        _remaining(deadline)
        return b"".join(chunks)


MAX_METADATA_SIZE = 256 * 1024 * 1024


MAX_METADATA_SIZE = 256 * 1024 * 1024


def decompress_metadata(metadata, metadata_url, deadline=None):
    """Decompress primary metadata in a bounded subprocess with a hard timeout."""
    suffix = urllib.parse.urlsplit(metadata_url).path.lower()
    if suffix.endswith(".gz"):
        command = ["gzip", "-d", "-c"]
    elif suffix.endswith(".xz"):
        command = ["xz", "-d", "-c"]
    elif suffix.endswith(".bz2"):
        command = ["bzip2", "-d", "-c"]
    elif suffix.endswith(".zst"):
        command = ["zstd", "-q", "-d", "-c"]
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
                    timeout=_remaining(deadline),
                )
        except FileNotFoundError as exc:
            raise RepositoryVerificationError(
                "zchunk is required to verify .zck repository metadata"
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise TimeoutError("Timed out decompressing zchunk repository metadata") from exc
        except subprocess.CalledProcessError as exc:
            detail = exc.stderr.decode("utf-8", errors="replace").strip()
            raise RepositoryVerificationError(
                f"Could not decompress zchunk repository metadata: {detail}"
            ) from exc
        output = result.stdout
        if len(output) > MAX_METADATA_SIZE:
            raise RepositoryVerificationError("Decompressed repository metadata is too large")
        _remaining(deadline)
        return output
    elif suffix.endswith(".xml"):
        if len(metadata) > MAX_METADATA_SIZE:
            raise RepositoryVerificationError("Repository metadata is too large")
        return metadata
    else:
        raise RepositoryVerificationError(
            f"Unsupported primary metadata compression: {suffix or 'unknown'}"
        )

    try:
        result = subprocess.run(
            command,
            input=metadata,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
            timeout=_remaining(deadline),
        )
    except FileNotFoundError as exc:
        raise RepositoryVerificationError(
            f"{command[0]} is required to verify repository metadata"
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise TimeoutError("Timed out decompressing repository metadata") from exc
    except subprocess.CalledProcessError as exc:
        detail = exc.stderr.decode("utf-8", errors="replace").strip()
        raise RepositoryVerificationError(
            f"Could not decompress repository metadata: {detail}"
        ) from exc
    if len(result.stdout) > MAX_METADATA_SIZE:
        raise RepositoryVerificationError("Decompressed repository metadata is too large")
    _remaining(deadline)
    return result.stdout


def repository_url(base, href):
    """Resolve a URL and confine it to the exact HTTPS COPR repository path."""
    expected = urllib.parse.urlsplit(base)
    reference = urllib.parse.urlsplit(href)
    if (
        expected.scheme != "https"
        or not expected.hostname
        or expected.username is not None
        or expected.password is not None
        or expected.query
        or expected.fragment
        or not expected.path.endswith("/")
    ):
        raise RepositoryVerificationError("Invalid COPR repository base URL")
    if (
        reference.scheme
        or reference.netloc
        or reference.query
        or reference.fragment
        or not reference.path
        or reference.path.startswith("/")
        or "\\" in reference.path
    ):
        raise RepositoryVerificationError(
            f"Repository metadata contains an unsafe URL: {href}"
        )

    decoded_path = reference.path
    for _ in range(5):
        decoded = urllib.parse.unquote(decoded_path)
        if decoded == decoded_path:
            break
        decoded_path = decoded
    if "\\" in decoded_path or any(
        segment in (".", "..") for segment in decoded_path.split("/")
    ):
        raise RepositoryVerificationError(
            f"Repository metadata contains a path traversal: {href}"
        )

    url = urllib.parse.urljoin(base, href)
    parsed = urllib.parse.urlsplit(url)
    try:
        same_origin = (
            parsed.scheme == expected.scheme
            and parsed.hostname == expected.hostname
            and parsed.port == expected.port
        )
    except ValueError as exc:
        raise RepositoryVerificationError(
            f"Repository metadata contains an invalid URL: {href}"
        ) from exc
    if (
        not same_origin
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or not parsed.path.startswith(expected.path)
    ):
        raise RepositoryVerificationError(
            f"Repository metadata URL escapes its COPR repository: {href}"
        )
    return url


def verify_metadata_checksum(repomd, metadata, metadata_url):
    """Verify checksum and optional size for the exact compressed metadata bytes."""
    ns = {"r": "http://linux.duke.edu/metadata/repo"}
    data = repomd.find("r:data[@type='primary']", ns)
    if data is None:
        raise RepositoryVerificationError("repomd.xml has no primary metadata entry")
    checksum = data.find("r:checksum", ns)
    if checksum is None or not checksum.text or not checksum.get("type"):
        raise RepositoryVerificationError(
            "repomd.xml primary metadata checksum is missing"
        )
    algorithm = checksum.get("type").lower().replace("-", "")
    try:
        digest = hashlib.new(algorithm, metadata).hexdigest()
    except ValueError as exc:
        raise RepositoryVerificationError(
            f"Unsupported primary metadata checksum algorithm: {algorithm}"
        ) from exc
    if digest.lower() != checksum.text.strip().lower():
        raise RepositoryVerificationError(
            f"Primary metadata checksum mismatch: {metadata_url}"
        )
    size = data.findtext("r:size", namespaces=ns)
    if size is not None:
        try:
            expected_size = int(size)
        except ValueError as exc:
            raise RepositoryVerificationError(
                f"Invalid primary metadata size: {size}"
            ) from exc
        if expected_size != len(metadata):
            raise RepositoryVerificationError(
                f"Primary metadata size mismatch: {metadata_url}"
            )


def check_rpm_download(url, deadline=None, repository_base=None):
    """Fetch and validate the RPM lead magic, including servers that ignore Range."""
    content = fetch(
        url,
        headers={"Range": "bytes=0-3"},
        read_limit=4,
        deadline=deadline,
        repository_base=repository_base,
    )
    if len(content) < len(RPM_MAGIC):
        raise RepositoryVerificationError(
            f"RPM download returned fewer than four bytes: {url}"
        )
    if content[:4] != RPM_MAGIC:
        raise RepositoryVerificationError(
            f"RPM download has invalid lead magic (not an RPM): {url}"
        )


def verify_repository(fedora, architecture, version, release, deadline=None):
    base = f"{BASE}/{OWNER}/{PROJECT}/fedora-{fedora}-{architecture}/"
    repomd_url = repository_url(base, "repodata/repomd.xml")
    repomd_data = fetch(repomd_url, deadline=deadline, repository_base=base)
    repomd = ET.fromstring(repomd_data)
    ns = {"r": "http://linux.duke.edu/metadata/repo"}
    primary = repomd.find("r:data[@type='primary']/r:location", ns)
    if primary is None or not primary.get("href"):
        raise RepositoryNotReady(
            f"{fedora}/{architecture}: primary metadata location is not published yet"
        )
    metadata_url = repository_url(base, primary.get("href"))
    compressed_metadata = fetch(metadata_url, deadline=deadline, repository_base=base)
    verify_metadata_checksum(repomd, compressed_metadata, metadata_url)
    metadata = decompress_metadata(compressed_metadata, metadata_url, deadline=deadline)
    root = ET.fromstring(metadata)
    common = {"c": "http://linux.duke.edu/metadata/common"}
    packages = []
    for package in root.findall("c:package", common):
        if package.findtext("c:name", namespaces=common) == "claude-desktop-manager":
            packages.append(package)
    if not packages:
        raise RepositoryNotReady(
            f"{fedora}/{architecture}: expected manager RPM is not in primary metadata yet"
        )
    if len(packages) != 1:
        raise RepositoryVerificationError(
            f"{fedora}/{architecture}: found {len(packages)} manager package entries"
        )

    package = packages[0]
    arch = package.findtext("c:arch", namespaces=common)
    version_node = package.find("c:version", common)
    location = package.find("c:location", common)
    expected_release = f"{release}.fc{fedora}"
    if (
        arch != "noarch"
        or version_node is None
        or version_node.get("ver") != version
        or version_node.get("rel") != expected_release
        or location is None
        or not location.get("href")
    ):
        raise RepositoryVerificationError(
            f"{fedora}/{architecture}: manager RPM metadata does not match "
            f"{version}-{expected_release}.noarch"
        )

    rpm_url = repository_url(base, location.get("href"))
    check_rpm_download(rpm_url, deadline=deadline, repository_base=base)
    print(f"Verified Fedora {fedora} {architecture}: {rpm_url}")


def verify_all(version, release, timeout=300, interval=15):
    """Retry only propagation/network failures within one shared wall-clock deadline."""
    deadline = time.monotonic() + timeout
    repositories = [(fedora, arch) for fedora in FEDORA_VERSIONS for arch in ARCHITECTURES]
    pending = set(repositories)
    last_errors = {}

    while pending:
        for fedora, architecture in tuple(pending):
            if time.monotonic() >= deadline:
                raise TimeoutError("COPR repository verification deadline exceeded")
            label = f"{fedora}/{architecture}"
            try:
                verify_repository(
                    fedora, architecture, version, release, deadline=deadline
                )
            except urllib.error.HTTPError as exc:
                try:
                    detail = f"HTTP {exc.code}: {exc.reason}"
                    if exc.code not in RETRYABLE_HTTP_CODES:
                        raise RepositoryVerificationError(
                            f"{label}: non-retryable repository HTTP error: {detail}"
                        ) from exc
                    last_errors[label] = detail
                finally:
                    exc.close()
            except TimeoutError:
                raise
            except (
                RepositoryNotReady,
                TransientRepositoryError,
                urllib.error.URLError,
                ConnectionError,
                http.client.HTTPException,
            ) as exc:
                last_errors[label] = str(exc)
            else:
                pending.remove((fedora, architecture))
                last_errors.pop(label, None)

            if time.monotonic() >= deadline and pending:
                break

        if not pending:
            if time.monotonic() >= deadline:
                raise TimeoutError("COPR repository verification deadline exceeded")
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            details = "; ".join(
                f"{name}: {last_errors.get(name, 'not verified')}"
                for name in sorted(last_errors)
            )
            raise TimeoutError(
                "Timed out waiting for COPR repository metadata/package propagation: "
                f"{details}"
            )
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
    if args.timeout <= 0 or args.interval <= 0:
        parser.error("--timeout and --interval must be positive")
    verify_all(args.version, args.release, args.timeout, args.interval)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ET.ParseError, RuntimeError, urllib.error.URLError) as exc:
        print(f"[ERROR] COPR repository verification failed: {exc}", file=sys.stderr)
        sys.exit(1)
