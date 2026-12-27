# Claude Desktop Manager

A lightweight, architecture-independent Fedora RPM that installs and updates Claude Desktop from GitHub Releases published by ehabsas/claude-desktop.

## Supported platforms

- Fedora 44 and Fedora 45
- x86_64 and aarch64 for runtime application RPM selection.
- The manager RPM is noarch.
- The current COPR publishing workflow builds x86_64 chroots only. aarch64 COPR publishing is not enabled until those chroots are activated in the COPR project.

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

- Compares complete RPM Epoch-Version-Release labels before deciding whether an update is needed. Equal or newer installed builds are left unchanged; downgrades are never attempted.
- Selects exactly one RPM matching Fedora and architecture, validates its filename before using it as a path, then verifies the RPM internal name, version, release, architecture, and Fedora target.
- Requires both a unique matching SHA256SUMS entry and the GitHub Releases API asset digest. These checks detect corruption and mismatches, but because both values come from the same GitHub release/account they are not an independent authenticity guarantee against account compromise. GPG signing is not configured yet.
- Downloads only inside the root-owned, non-group/world-writable cache directory and a private temporary subdirectory. The downloaded RPM is removed after DNF completes.
- Requires the operation lock to be a regular root:root file with mode 0600. The read-only `check` command does not acquire the lock.
- Installs through DNF; application files are never unpacked manually.

## Tests

Run the regression suite on Fedora 44 or 45:

    sudo dnf install bash coreutils jq python3-rpm util-linux
    bash tests/test-manager.sh

This repository packages only the manager. The application RPMs are built and published by https://github.com/ehabsas/claude-desktop.
