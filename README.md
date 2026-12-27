# Claude Desktop Manager

A lightweight, architecture-independent Fedora RPM that installs and updates Claude Desktop from GitHub Releases published by ehabsas/claude-desktop.

## Supported platforms

- Fedora 44 and Fedora 45
- x86_64 and aarch64
- The manager RPM is noarch and selects the matching application RPM at runtime.

## Install

    sudo dnf copr enable ehabsas/claude-desktop-manager
    sudo dnf install claude-desktop-manager

The manager does not silently enable background updates.

## Commands

    sudo claude-desktop-manager install
    claude-desktop-manager check
    sudo claude-desktop-manager update

## Optional automatic updates

Enable the daily timer explicitly:

    sudo systemctl enable --now claude-desktop-manager.timer

Disable it:

    sudo systemctl disable --now claude-desktop-manager.timer

## Security

- Compares complete RPM Epoch-Version-Release labels, not lexical version strings, and refuses downgrades.
- Selects exactly one RPM matching Fedora and architecture, then verifies the RPM internal name, version, release, architecture, and Fedora target.
- Requires both a unique matching SHA256SUMS entry and the GitHub Releases API asset digest. If the API digest is missing or either digest differs, installation stops; SHA256SUMS alone is not treated as an independent trust anchor.
- Downloads into a private temporary directory and atomically moves the verified RPM into the cache.
- Uses connection/transfer timeouts and a shared advisory lock to prevent overlapping CLI and timer operations.
- Installs through DNF; application files are never unpacked manually.

## Tests

Run the regression suite on Fedora 44 or 45:

    sudo dnf install bash coreutils jq python3-rpm util-linux
    bash tests/test-manager.sh

This repository packages only the manager. The application RPMs are built and published by https://github.com/ehabsas/claude-desktop.
