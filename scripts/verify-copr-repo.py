#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
# Copyright (C) 2026 Ehab El-Gedawy
"""Verify the published manager RPM in every Fedora/architecture COPR repository."""

import argparse
import hashlib
import http.client
import io
import re
import os
import selectors
import socket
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


class RepositoryDeadlineExceeded(TimeoutError):
    """The shared wall-clock deadline for repository verification expired."""


def _deadline_remaining(deadline):
    """Return the full remaining budget, without the per-request socket cap."""
    if deadline is None:
        return None
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise RepositoryDeadlineExceeded(
            "COPR repository verification deadline exceeded"
        )
    return remaining


def _remaining(deadline):
    """Return a bounded socket timeout while preserving the shared deadline."""
    if deadline is None:
        return 45.0
    return min(45.0, _deadline_remaining(deadline))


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


def _fully_decode_path(path):
    """Decode nested percent-encoding until stable, bounded by input length."""
    decoded_path = path
    for _ in range(len(path) + 1):
        decoded = urllib.parse.unquote(decoded_path)
        if decoded == decoded_path:
            return decoded_path
        if len(decoded) >= len(decoded_path):
            raise RepositoryVerificationError(
                "Repository URL contains invalid nested path encoding"
            )
        decoded_path = decoded
    raise RepositoryVerificationError(
        "Repository URL contains excessive nested path encoding"
    )


def _safe_url_for_error(url):
    """Return a URL suitable for diagnostics without credentials or query secrets."""
    try:
        parts = urllib.parse.urlsplit(url)
        hostname = parts.hostname
        if not hostname:
            return "<invalid URL>"
        netloc = f"[{hostname}]" if ":" in hostname else hostname
        if parts.port is not None:
            netloc += f":{parts.port}"
        return urllib.parse.urlunsplit((parts.scheme, netloc, parts.path, "", ""))
    except ValueError:
        return "<invalid URL>"


def _is_signed_copr_s3_url(parts, decoded_path):
    """Recognize the exact COPR artifact bucket's legacy signed-URL format."""
    if (
        parts.scheme != "https"
        or parts.hostname != "copr-pulp-prod.s3.amazonaws.com"
        or parts.port is not None
        or parts.username is not None
        or parts.password is not None
        or parts.fragment
        or parts.path != decoded_path
        or not re.fullmatch(
            r"/artifact/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-"
            r"[0-9a-f]{12}/[0-9a-f]{2}/[0-9a-f]{64}",
            decoded_path,
        )
    ):
        return False

    try:
        pairs = urllib.parse.parse_qsl(
            parts.query, keep_blank_values=True, strict_parsing=True
        )
    except ValueError:
        return False

    values = {}
    for key, value in pairs:
        if key in values:
            return False
        values[key] = value

    required = {"AWSAccessKeyId", "Signature", "Expires"}
    allowed = required | {
        "response-content-disposition",
        "response-content-type",
        "response-cache-control",
    }
    if not required.issubset(values) or not set(values).issubset(allowed):
        return False
    if (
        not re.fullmatch(r"[A-Z0-9]{16,128}", values["AWSAccessKeyId"])
        or not re.fullmatch(r"[A-Za-z0-9+/=]+", values["Signature"])
        or not re.fullmatch(r"[0-9]{1,12}", values["Expires"])
    ):
        return False
    if "response-content-disposition" in values and not re.fullmatch(
        r"attachment;filename=[A-Za-z0-9._-]+",
        values["response-content-disposition"],
    ):
        return False
    if "response-content-type" in values and not re.fullmatch(
        r"(?:application|text)/[A-Za-z0-9.+-]+",
        values["response-content-type"],
    ):
        return False
    if (
        "response-cache-control" in values
        and values["response-cache-control"] != "no-cache"
    ):
        return False
    return True


def _validate_response_url(response_url, repository_base, *, previous_url=None):
    """Allow COPR, its exact Pulp mirror, and Pulp redirects to signed COPR artifacts."""
    expected = urllib.parse.urlsplit(repository_base)
    actual = urllib.parse.urlsplit(response_url)
    try:
        expected_path = _fully_decode_path(expected.path)
        decoded_path = _fully_decode_path(actual.path)
        same_copr_origin = (
            actual.scheme == expected.scheme
            and actual.hostname == expected.hostname
            and actual.port == expected.port
            and decoded_path.startswith(expected_path)
        )

        pulp_prefix = f"/api/pulp-content/public-copr/{OWNER}/{PROJECT}/"
        copr_prefix = f"/results/{OWNER}/{PROJECT}/"
        is_expected_copr_repository = (
            expected.scheme == "https"
            and expected.hostname == "download.copr.fedorainfracloud.org"
            and expected.port is None
            and expected_path.startswith(copr_prefix)
            and expected_path[len(copr_prefix):] in {
                f"fedora-{fedora}-{arch}/"
                for fedora in FEDORA_VERSIONS
                for arch in ARCHITECTURES
            }
        )
        pulp_repository_path = (
            pulp_prefix + expected_path[len(copr_prefix):]
            if is_expected_copr_repository else None
        )
        same_official_pulp_repository = (
            is_expected_copr_repository
            and actual.scheme == "https"
            and actual.hostname == "packages.redhat.com"
            and actual.port is None
            and decoded_path.startswith(pulp_repository_path)
        )

        trusted_pulp_source = False
        if previous_url is not None and is_expected_copr_repository:
            previous = urllib.parse.urlsplit(previous_url)
            previous_path = _fully_decode_path(previous.path)
            trusted_pulp_source = (
                previous.scheme == "https"
                and previous.hostname == "packages.redhat.com"
                and previous.port is None
                and previous.username is None
                and previous.password is None
                and not previous.query
                and not previous.fragment
                and previous.path == previous_path
                and previous_path.startswith(pulp_repository_path)
                and "\\" not in previous_path
                and "?" not in previous_path
                and "#" not in previous_path
                and not any(part in (".", "..") for part in previous_path.split("/"))
                and not any(
                    ord(char) < 32 or ord(char) == 127 for char in previous_path
                )
            )
        signed_copr_s3_artifact = (
            trusted_pulp_source and _is_signed_copr_s3_url(actual, decoded_path)
        )
    except ValueError as exc:
        raise RepositoryVerificationError("Invalid redirected repository URL") from exc

    escaped_path = (
        "\\" in decoded_path
        or "?" in decoded_path
        or "#" in decoded_path
        or any(ord(char) < 32 or ord(char) == 127 for char in decoded_path)
        or any(part in (".", "..") for part in decoded_path.split("/"))
    )
    if (
        not (same_copr_origin or same_official_pulp_repository or signed_copr_s3_artifact)
        or actual.username is not None
        or actual.password is not None
        or (actual.query and not signed_copr_s3_artifact)
        or actual.fragment
        or escaped_path
    ):
        raise RepositoryVerificationError(
            "Repository request redirected outside its allowed path: "
            + _safe_url_for_error(response_url)
        )

class _RepositoryRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Follow redirects only when the target remains inside the same COPR repository."""

    def __init__(self, repository_base):
        super().__init__()
        self.repository_base = repository_base
        self.redirect_sources = {}

    def redirect_request(self, request, file_pointer, code, message, headers, new_url):
        _validate_response_url(
            new_url, self.repository_base, previous_url=request.full_url
        )
        self.redirect_sources[new_url] = request.full_url
        return super().redirect_request(
            request, file_pointer, code, message, headers, new_url
        )


MAX_REPOMD_SIZE = 4 * 1024 * 1024
MAX_COMPRESSED_METADATA_SIZE = 64 * 1024 * 1024
MAX_METADATA_SIZE = 128 * 1024 * 1024
MAX_RPM_DOWNLOAD_SIZE = 256 * 1024 * 1024


def fetch(url, method="GET", headers=None, read_limit=None, deadline=None,
          repository_base=None, max_bytes=None):
    """Fetch a response with URL confinement, a deadline, and an optional byte cap."""
    if read_limit is not None and max_bytes is not None:
        raise ValueError("read_limit and max_bytes cannot be used together")
    if max_bytes is not None and max_bytes < 0:
        raise ValueError("max_bytes must not be negative")

    request_headers = {"User-Agent": USER_AGENT}
    if headers:
        request_headers.update(headers)
    request = urllib.request.Request(url, method=method, headers=request_headers)
    timeout = _remaining(deadline)
    try:
        redirect_handler = None
        if repository_base is None:
            response_context = urllib.request.urlopen(request, timeout=timeout)
        else:
            redirect_handler = _RepositoryRedirectHandler(repository_base)
            opener = urllib.request.build_opener(redirect_handler)
            response_context = opener.open(request, timeout=timeout)
    except socket.timeout as exc:
        raise TransientRepositoryError(
            f"Timed out waiting for repository response: {url}"
        ) from exc

    with response_context as response:
        final_url = response.geturl()
        if repository_base is not None and isinstance(final_url, str):
            previous_url = (
                redirect_handler.redirect_sources.get(final_url)
                if redirect_handler is not None else None
            )
            _validate_response_url(
                final_url, repository_base, previous_url=previous_url
            )

        if read_limit is not None:
            chunks = []
            remaining_bytes = read_limit
            while remaining_bytes:
                timeout = _remaining(deadline)
                _set_response_timeout(response, timeout)
                try:
                    chunk = _read_response_chunk(response, remaining_bytes)
                except socket.timeout as exc:
                    raise TransientRepositoryError(
                        f"Timed out reading repository response: {url}"
                    ) from exc
                if not chunk:
                    break
                chunks.append(chunk)
                remaining_bytes -= len(chunk)
            _remaining(deadline)
            return b"".join(chunks)

        chunks = []
        total_bytes = 0
        while True:
            timeout = _remaining(deadline)
            _set_response_timeout(response, timeout)
            amount = 65536
            if max_bytes is not None:
                amount = min(amount, max_bytes + 1 - total_bytes)
            try:
                chunk = _read_response_chunk(response, amount)
            except socket.timeout as exc:
                raise TransientRepositoryError(
                    f"Timed out reading repository response: {url}"
                ) from exc
            if not chunk:
                break
            total_bytes += len(chunk)
            if max_bytes is not None and total_bytes > max_bytes:
                raise RepositoryVerificationError(
                    f"Repository response exceeds the {max_bytes}-byte limit: {url}"
                )
            chunks.append(chunk)

        _remaining(deadline)
        return b"".join(chunks)


def _run_decompressor(command, metadata, deadline=None, *, input_suffix="",
                      input_path=False):
    """Run a decompressor while streaming stdout under a strict size/deadline cap."""
    process = None
    with tempfile.NamedTemporaryFile(dir="/tmp", suffix=input_suffix) as source:
        source.write(metadata)
        source.flush()
        if input_path:
            stdin = subprocess.DEVNULL
            command = [*command, source.name]
        else:
            source.seek(0)
            stdin = source

        try:
            try:
                process = subprocess.Popen(
                    command,
                    stdin=stdin,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                )
            except FileNotFoundError as exc:
                raise RepositoryVerificationError(
                    f"{command[0]} is required to verify repository metadata"
                ) from exc
            output = bytearray()
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ)
                while True:
                    remaining = _deadline_remaining(deadline)
                    events = selector.select(remaining)
                    if not events:
                        raise RepositoryDeadlineExceeded(
                            "Timed out decompressing repository metadata"
                        )
                    read_size = min(65536, MAX_METADATA_SIZE + 1 - len(output))
                    chunk = os.read(process.stdout.fileno(), read_size)
                    if not chunk:
                        break
                    output.extend(chunk)
                    if len(output) > MAX_METADATA_SIZE:
                        raise RepositoryVerificationError(
                            "Decompressed repository metadata exceeds the "
                            f"{MAX_METADATA_SIZE}-byte limit"
                        )

            try:
                process.wait(timeout=_deadline_remaining(deadline))
            except subprocess.TimeoutExpired as exc:
                raise RepositoryDeadlineExceeded(
                    "Timed out decompressing repository metadata"
                ) from exc
            if process.returncode != 0:
                raise RepositoryVerificationError(
                    f"Metadata decompressor {command[0]} exited with status "
                    f"{process.returncode}"
                )
            _deadline_remaining(deadline)
            return bytes(output)
        finally:
            if process is not None:
                if process.poll() is None:
                    process.kill()
                process.wait()
                if process.stdout is not None:
                    process.stdout.close()


def decompress_metadata(metadata, metadata_url, deadline=None):
    """Decompress metadata with bounded input, streamed output, and a hard deadline."""
    suffix = urllib.parse.urlsplit(metadata_url).path.lower()
    if suffix.endswith(".xml"):
        if len(metadata) > MAX_METADATA_SIZE:
            raise RepositoryVerificationError("Repository metadata is too large")
        return metadata
    if len(metadata) > MAX_COMPRESSED_METADATA_SIZE:
        raise RepositoryVerificationError(
            "Compressed repository metadata exceeds the "
            f"{MAX_COMPRESSED_METADATA_SIZE}-byte limit"
        )

    if suffix.endswith(".gz"):
        command = ["gzip", "-d", "-c"]
        input_path = False
    elif suffix.endswith(".xz"):
        command = ["xz", "-d", "-c"]
        input_path = False
    elif suffix.endswith(".bz2"):
        command = ["bzip2", "-d", "-c"]
        input_path = False
    elif suffix.endswith(".zst"):
        command = ["zstd", "-q", "-d", "-c"]
        input_path = False
    elif suffix.endswith(".zck"):
        command = ["unzck", "-c"]
        input_path = True
    else:
        raise RepositoryVerificationError(
            f"Unsupported primary metadata compression: {suffix or 'unknown'}"
        )

    return _run_decompressor(
        command,
        metadata,
        deadline,
        input_suffix="." + suffix.rsplit(".", 1)[-1],
        input_path=input_path,
    )

def repository_url(base, href):
    """Resolve a metadata URL and confine it to the exact HTTPS COPR repository."""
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

    decoded_path = _fully_decode_path(reference.path)
    if (
        decoded_path.startswith("/")
        or "\\" in decoded_path
        or "?" in decoded_path
        or "#" in decoded_path
        or any(ord(char) < 32 or ord(char) == 127 for char in decoded_path)
        or any(segment in (".", "..") for segment in decoded_path.split("/"))
    ):
        raise RepositoryVerificationError(
            f"Repository metadata contains a path traversal: {href}"
        )

    url = urllib.parse.urljoin(base, href)
    _validate_response_url(url, base)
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


def find_manager_packages(metadata, deadline=None):
    """Find manager records with iterparse and release completed package subtrees."""
    common_ns = "http://linux.duke.edu/metadata/common"
    package_tag = f"{{{common_ns}}}package"
    common = {"c": common_ns}
    matches = []
    stack = []
    event_count = 0

    for event, element in ET.iterparse(io.BytesIO(metadata), events=("start", "end")):
        if event == "start":
            stack.append(element)
            continue

        event_count += 1
        if event_count % 256 == 0:
            _deadline_remaining(deadline)

        if element.tag == package_tag:
            version_node = element.find("c:version", common)
            location = element.find("c:location", common)
            checksum = element.find("c:checksum", common)
            size = element.find("c:size", common)
            if element.findtext("c:name", namespaces=common) == "claude-desktop-manager":
                matches.append({
                    "arch": element.findtext("c:arch", namespaces=common),
                    "version": version_node.get("ver") if version_node is not None else None,
                    "release": version_node.get("rel") if version_node is not None else None,
                    "location": location.get("href") if location is not None else None,
                    "checksum_type": checksum.get("type") if checksum is not None else None,
                    "checksum": checksum.text.strip() if checksum is not None and checksum.text else None,
                    "size": size.get("package") if size is not None else None,
                })
            if len(stack) > 1:
                stack[-2].remove(element)
            element.clear()
        stack.pop()

    _deadline_remaining(deadline)
    return matches


def _read_response_chunk(response, amount):
    """Read one response chunk so the shared repository deadline is checked frequently."""
    reader = getattr(response, "read1", None)
    if not callable(reader):
        reader = getattr(getattr(response, "fp", None), "read1", None)
    if not callable(reader):
        reader = response.read
    return reader(amount)


def _verify_rpm_header(rpm_path, expected_identity, deadline=None):
    """Query the RPM's embedded header and compare it with repository metadata."""
    query_format = "%{NAME}\t%{VERSION}\t%{RELEASE}\t%{ARCH}"
    try:
        result = subprocess.run(
            ["rpm", "-qp", "--qf", query_format, str(rpm_path)],
            check=False,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=_remaining(deadline),
        )
    except subprocess.TimeoutExpired as exc:
        raise RepositoryDeadlineExceeded("Timed out querying downloaded RPM header") from exc
    except FileNotFoundError as exc:
        raise RepositoryVerificationError("rpm is required to verify the downloaded package header") from exc

    if result.returncode != 0:
        raise RepositoryVerificationError(
            "Downloaded file is not a queryable RPM package: "
            + (result.stderr.strip() or f"rpm exited with status {result.returncode}")
        )
    actual_identity = tuple(result.stdout.rstrip("\n").split("\t"))
    if actual_identity != tuple(expected_identity):
        raise RepositoryVerificationError(
            "Downloaded RPM header identity mismatch: expected "
            f"{tuple(expected_identity)!r}, got {actual_identity!r}"
        )


def verify_rpm_artifact(url, expected_sha256, expected_size, expected_identity,
                        deadline=None, repository_base=None):
    """Stream and verify complete RPM size, SHA-256, lead, and embedded header."""
    if (not isinstance(expected_size, int) or expected_size <= 0
            or expected_size > MAX_RPM_DOWNLOAD_SIZE):
        raise RepositoryVerificationError(f"Invalid or excessive RPM package size: {expected_size!r}")
    if (not isinstance(expected_sha256, str)
            or not re.fullmatch(r"[0-9a-fA-F]{64}", expected_sha256)):
        raise RepositoryVerificationError("Primary metadata has an invalid RPM SHA-256 checksum")

    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        if repository_base is None:
            response_context = urllib.request.urlopen(request, timeout=_remaining(deadline))
        else:
            opener = urllib.request.build_opener(_RepositoryRedirectHandler(repository_base))
            response_context = opener.open(request, timeout=_remaining(deadline))
    except socket.timeout as exc:
        raise TransientRepositoryError(f"Timed out downloading RPM: {url}") from exc

    digest = hashlib.sha256()
    total = 0
    with tempfile.NamedTemporaryFile(dir="/tmp", suffix=".rpm") as rpm_file:
        with response_context as response:
            final_url = response.geturl()
            if repository_base is not None and isinstance(final_url, str):
                _validate_response_url(final_url, repository_base)
            while True:
                timeout = _remaining(deadline)
                _set_response_timeout(response, timeout)
                try:
                    chunk = _read_response_chunk(response, min(65536, expected_size + 1 - total))
                except socket.timeout as exc:
                    raise TransientRepositoryError(f"Timed out reading downloaded RPM: {url}") from exc
                if not chunk:
                    break
                total += len(chunk)
                if total > expected_size:
                    raise RepositoryVerificationError(
                        f"RPM download exceeds its metadata package size ({expected_size} bytes): {url}"
                    )
                digest.update(chunk)
                rpm_file.write(chunk)

        _remaining(deadline)
        if total != expected_size:
            raise RepositoryVerificationError(
                f"RPM download size mismatch: expected {expected_size}, got {total}: {url}"
            )
        if digest.hexdigest() != expected_sha256.lower():
            raise RepositoryVerificationError(f"RPM SHA-256 checksum mismatch: {url}")
        rpm_file.flush()
        rpm_file.seek(0)
        if rpm_file.read(len(RPM_MAGIC)) != RPM_MAGIC:
            raise RepositoryVerificationError(f"RPM download has invalid lead magic: {url}")
        _verify_rpm_header(rpm_file.name, expected_identity, deadline=deadline)




def verify_repository(fedora, architecture, version, release, deadline=None):
    base = f"{BASE}/{OWNER}/{PROJECT}/fedora-{fedora}-{architecture}/"
    repomd_url = repository_url(base, "repodata/repomd.xml")
    repomd_data = fetch(
        repomd_url,
        deadline=deadline,
        repository_base=base,
        max_bytes=MAX_REPOMD_SIZE,
    )
    repomd = ET.fromstring(repomd_data)
    ns = {"r": "http://linux.duke.edu/metadata/repo"}
    primary = repomd.find("r:data[@type='primary']/r:location", ns)
    if primary is None or not primary.get("href"):
        raise RepositoryNotReady(
            f"{fedora}/{architecture}: primary metadata location is not published yet"
        )
    metadata_url = repository_url(base, primary.get("href"))
    compressed_metadata = fetch(
        metadata_url,
        deadline=deadline,
        repository_base=base,
        max_bytes=MAX_COMPRESSED_METADATA_SIZE,
    )
    verify_metadata_checksum(repomd, compressed_metadata, metadata_url)
    metadata = decompress_metadata(compressed_metadata, metadata_url, deadline=deadline)
    packages = find_manager_packages(metadata, deadline=deadline)
    if not packages:
        raise RepositoryNotReady(
            f"{fedora}/{architecture}: expected manager RPM is not in primary metadata yet"
        )
    if len(packages) != 1:
        raise RepositoryVerificationError(
            f"{fedora}/{architecture}: found {len(packages)} manager package entries"
        )

    package = packages[0]
    expected_release = f"{release}.fc{fedora}"
    if (
        package["arch"] != "noarch"
        or package["version"] != version
        or package["release"] != expected_release
        or not package["location"]
    ):
        raise RepositoryVerificationError(
            f"{fedora}/{architecture}: manager RPM metadata does not match "
            f"{version}-{expected_release}.noarch"
        )
    if package["checksum_type"] is None or package["checksum_type"].lower() != "sha256" or not package["checksum"]:
        raise RepositoryVerificationError(
            f"{fedora}/{architecture}: manager RPM SHA-256 checksum is missing or unsupported"
        )
    if not re.fullmatch(r"[0-9a-fA-F]{64}", package["checksum"]):
        raise RepositoryVerificationError(
            f"{fedora}/{architecture}: manager RPM SHA-256 checksum is malformed"
        )
    try:
        rpm_size = int(package["size"])
    except (TypeError, ValueError) as exc:
        raise RepositoryVerificationError(
            f"{fedora}/{architecture}: manager RPM package size is missing or invalid"
        ) from exc

    rpm_url = repository_url(base, package["location"])
    verify_rpm_artifact(
        rpm_url,
        package["checksum"],
        rpm_size,
        ("claude-desktop-manager", version, expected_release, "noarch"),
        deadline=deadline,
        repository_base=base,
    )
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
                raise RepositoryDeadlineExceeded("COPR repository verification deadline exceeded")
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
            except RepositoryDeadlineExceeded:
                raise
            except socket.timeout as exc:
                last_errors[label] = f"Repository request timed out: {exc}"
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
                raise RepositoryDeadlineExceeded("COPR repository verification deadline exceeded")
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            details = "; ".join(
                f"{name}: {last_errors.get(name, 'not verified')}"
                for name in sorted(last_errors)
            )
            raise RepositoryDeadlineExceeded(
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
