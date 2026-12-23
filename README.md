# Claude Desktop Manager

A lightweight, architecture-independent Fedora RPM that installs and updates Claude Desktop from GitHub Releases published by ehabsas/claude-desktop.

## Supported platforms

- Fedora 44 and Fedora 45
- x86_64 and aarch64
- The manager RPM is noarch and selects the matching application RPM at runtime.

## Install

Enable the COPR repository, then install the manager:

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

The manager queries the latest stable GitHub Release, selects the RPM matching Fedora and CPU architecture, verifies SHA256SUMS and the GitHub asset digest when available, then installs through DNF. It does not unpack application files manually.

This repository packages only the manager. The application RPMs are built and published by https://github.com/ehabsas/claude-desktop.
