#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
# Copyright (C) 2026 Ehab El-Gedawy
"""Manage the per-device signed Claude Desktop DNF repository."""

import argparse
import functools
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import rpm

REPO_DIR = Path("/var/cache/claude-desktop-manager/builds")
CACHE_DIR = REPO_DIR.parent
GPG_HOME = Path("/etc/claude-desktop-manager/gnupg")
PUBLIC_KEY = Path("/etc/pki/rpm-gpg/RPM-GPG-KEY-CLAUDE-DESKTOP-MANAGER")
REPO_CONFIG = Path("/etc/yum.repos.d/claude-desktop-manager-local.repo")
REPO_ID = "claude-desktop-manager-local"
PACKAGE = "claude-desktop"


def run(args, *, capture=False):
    return subprocess.run(
        [str(item) for item in args],
        check=True,
        text=True,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.PIPE if capture else None,
    )

def refresh_repository_metadata():
    """Regenerate DNF metadata and make it readable to unprivileged DNF clients."""
    run(["createrepo_c", "--database", REPO_DIR])

    repodata = REPO_DIR / "repodata"
    if repodata.is_symlink() or not repodata.is_dir():
        raise RuntimeError(f"createrepo_c did not create a safe repodata directory: {repodata}")

    os.chmod(REPO_DIR, 0o755)
    for root, directories, files in os.walk(repodata, followlinks=False):
        root_path = Path(root)
        for name in directories:
            path = root_path / name
            if path.is_symlink():
                raise RuntimeError(f"Refusing symlink in repository metadata: {path}")
            os.chmod(path, 0o755)
        for name in files:
            path = root_path / name
            if path.is_symlink() or not path.is_file():
                raise RuntimeError(f"Refusing unsafe repository metadata entry: {path}")
            os.chmod(path, 0o644)
        os.chmod(root_path, 0o755)


def require_root():
    if os.geteuid() != 0:
        raise RuntimeError("This operation must run as root")


def safe_directory(path, mode):
    if path.exists() and (path.is_symlink() or not path.is_dir()):
        raise RuntimeError(f"Refusing unsafe directory: {path}")
    path.mkdir(parents=True, exist_ok=True, mode=mode)
    if path.is_symlink():
        raise RuntimeError(f"Refusing symlink directory: {path}")
    os.chown(path, 0, 0)
    os.chmod(path, mode)


def key_fingerprint():
    result = run(
        ["gpg", "--homedir", GPG_HOME, "--batch", "--with-colons", "--list-secret-keys"],
        capture=True,
    )
    fingerprints = [
        line.split(":")[9]
        for line in result.stdout.splitlines()
        if line.startswith("fpr:")
    ]
    if len(fingerprints) != 1:
        raise RuntimeError("Expected exactly one device-local RPM signing key")
    return fingerprints[0]


def atomic_write(path, content, mode):
    if path.exists() and path.is_symlink():
        raise RuntimeError(f"Refusing symlink configuration file: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(name, mode)
        os.chown(name, 0, 0)
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def ensure_repository():
    require_root()
    safe_directory(CACHE_DIR, 0o755)
    safe_directory(REPO_DIR, 0o755)
    safe_directory(GPG_HOME, 0o700)
    safe_directory(PUBLIC_KEY.parent, 0o755)
    safe_directory(REPO_CONFIG.parent, 0o755)

    secret_keys = run(
        ["gpg", "--homedir", GPG_HOME, "--batch", "--with-colons", "--list-secret-keys"],
        capture=True,
    ).stdout
    if not any(line.startswith("sec:") for line in secret_keys.splitlines()):
        run([
            "gpg", "--homedir", GPG_HOME, "--batch", "--pinentry-mode", "loopback",
            "--passphrase", "", "--quick-generate-key",
            f"Claude Desktop Manager local RPM signing key ({os.uname().nodename})",
            "rsa3072", "sign", "0",
        ])
    fingerprint = key_fingerprint()

    exported = subprocess.run(
        ["gpg", "--homedir", str(GPG_HOME), "--batch", "--armor", "--export", fingerprint],
        check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    ).stdout
    if not exported:
        raise RuntimeError("Could not export the local RPM signing public key")
    atomic_write(PUBLIC_KEY, exported.decode("ascii"), 0o644)
    run(["rpm", "--import", PUBLIC_KEY])

    config = (
        f"[{REPO_ID}]\n"
        "name=Claude Desktop Manager local repository\n"
        f"baseurl=file://{REPO_DIR}\n"
        "enabled=1\n"
        "gpgcheck=1\n"
        "repo_gpgcheck=0\n"
        f"gpgkey=file://{PUBLIC_KEY}\n"
        "metadata_expire=0\n"
    )
    atomic_write(REPO_CONFIG, config, 0o644)
    return fingerprint


def copy_package(source, destination):
    """Copy an RPM into the public repository with readable file permissions."""
    shutil.copy2(source, destination)
    os.chmod(destination, 0o644)


def package_info(path):
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        header = rpm.TransactionSet().hdrFromFdno(descriptor)
    finally:
        os.close(descriptor)
    name = header["name"]
    epoch = str(header["epoch"] or 0)
    version = header["version"]
    release = header["release"]
    arch = header["arch"]
    if name != PACKAGE or arch not in ("x86_64", "aarch64"):
        raise RuntimeError(f"Unexpected package identity in {path}: {name}.{arch}")
    return (epoch, version, release, arch, Path(path))


def compare(left, right):
    return rpm.labelCompare(left[:3], right[:3])


def verify_signature(path):
    run(["rpmkeys", "--checksig", "--verbose", path])


def sign_package(path, fingerprint):
    run([
        "rpmsign", "--define", f"_gpg_name {fingerprint}",
        "--define", f"_gpg_path {GPG_HOME}", "--addsign", path,
    ])
    verify_signature(path)


def publish(source):
    fingerprint = ensure_repository()
    source = Path(source)
    if not source.is_file() or source.is_symlink():
        raise RuntimeError(f"Built RPM is missing or unsafe: {source}")
    info = package_info(source)
    sign_package(source, fingerprint)

    destination = REPO_DIR / source.name
    if destination.exists() or destination.is_symlink():
        raise RuntimeError(f"Package already exists in local repository: {destination}")

    existing = []
    candidates = []
    for path in REPO_DIR.glob("*.rpm"):
        if path.is_symlink() or not path.is_file():
            raise RuntimeError(f"Unsafe entry in local repository: {path}")
        item = package_info(path)
        if item[3] == info[3]:
            verify_signature(path)
            existing.append(item)
            if item[:3] != info[:3]:
                candidates.append(item)

    copy_package(source, destination)
    try:
        refresh_repository_metadata()
    except (OSError, subprocess.CalledProcessError):
        destination.unlink(missing_ok=True)
        raise

    candidates.append(info)
    candidates.sort(key=functools.cmp_to_key(compare), reverse=True)
    keep = {item[4].name for item in candidates[:2]}
    pruned = [item[4] for item in existing if item[4].name not in keep]

    if pruned:
        staging = Path(tempfile.mkdtemp(prefix=".claude-desktop-manager-prune-", dir=CACHE_DIR))
        staged = []
        try:
            for path in pruned:
                staged_path = staging / path.name
                os.replace(path, staged_path)
                staged.append((staged_path, path))
            refresh_repository_metadata()
        except Exception:
            for staged_path, original_path in reversed(staged):
                if staged_path.exists():
                    os.replace(staged_path, original_path)
            shutil.rmtree(staging, ignore_errors=True)
            raise
        else:
            shutil.rmtree(staging, ignore_errors=True)

    print(f"Published signed {info[1]}-{info[2]}.{info[3]} to {REPO_DIR}")

def contains(epoch, version, release, arch):
    if not REPO_DIR.is_dir() or REPO_DIR.is_symlink():
        return False
    for path in REPO_DIR.glob("*.rpm"):
        if path.is_symlink() or not path.is_file():
            raise RuntimeError(f"Unsafe entry in local repository: {path}")
        info = package_info(path)
        if info[:4] == (epoch, version, release, arch):
            verify_signature(path)
            return True
    return False


def status():
    if not REPO_DIR.is_dir() or REPO_DIR.is_symlink():
        print("Local repository is not initialized.")
        return
    packages = [package_info(path) for path in REPO_DIR.glob("*.rpm")]
    packages.sort(key=functools.cmp_to_key(compare), reverse=True)
    print(f"Repository: {REPO_DIR}")
    print(f"DNF repo ID: {REPO_ID}")
    if not packages:
        print("No Claude Desktop RPMs are available.")
    for epoch, version, release, arch, path in packages:
        verify_signature(path)
        print(f"{epoch}:{version}-{release}.{arch}  {path.name}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("publish", "status", "init", "contains"))
    parser.add_argument("values", nargs="*")
    args = parser.parse_args()
    if args.command == "contains":
        if len(args.values) != 4:
            parser.error("contains requires EPOCH VERSION RELEASE ARCH")
        return 0 if contains(*args.values) else 1
    if args.command == "publish":
        if len(args.values) != 1:
            parser.error("publish requires an RPM path")
        publish(args.values[0])
    elif args.command == "init":
        print(f"Initialized local repository with GPG key {ensure_repository()}")
    else:
        status()


if __name__ == "__main__":
    try:
        sys.exit(main() or 0)
    except (OSError, RuntimeError, subprocess.CalledProcessError) as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        sys.exit(1)
