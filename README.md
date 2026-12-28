# Claude Desktop Manager

A Fedora RPM manager that downloads Claude Desktop directly from Anthropic's official stable APT repository, verifies the signed upstream metadata, builds a native Fedora RPM on the user's machine, and installs it through DNF.

The manager is architecture-independent (noarch). The Claude Desktop application RPM is built locally for the machine's native architecture.

## Supported platforms

- Fedora 44 and Fedora 45 are the targeted Fedora releases.
- The manager RPM is architecture-independent (noarch).
- The local application build selects the host architecture; x86_64 and aarch64 are supported by the build logic. The end-to-end CI integration tests cover Fedora 45 on both x86_64 and aarch64. COPR publishes the noarch manager RPM into Fedora 44/45 repositories for both architectures.

## Install

    sudo dnf copr enable ehabsas/claude-desktop-manager
    sudo dnf install claude-desktop-manager

## Commands

Build and install Claude Desktop:

    sudo claude-desktop-manager install

Check the latest stable upstream version without building:

    claude-desktop-manager check

Build and install an update only when Anthropic has published a newer version:

    sudo claude-desktop-manager update

The manager installs the local RPM build dependencies on first use. It downloads only the official DEB package matching the current host architecture, generates a Fedora- and architecture-specific SPEC, and builds and installs that native RPM.

## Optional automatic updates

Automatic updates are disabled by default. To enable the daily timer explicitly:

    sudo systemctl enable --now claude-desktop-manager.timer

Disable it:

    sudo systemctl disable --now claude-desktop-manager.timer

The timer runs the same local build-and-update process as the update command.

## Upstream source and verification

The manager does not use this project's GitHub Releases or any private packaging repository to obtain Claude Desktop. It downloads the application directly from Anthropic's official stable APT repository:

- APT repository: https://downloads.claude.ai/claude-desktop/apt/stable/
- Signing key: https://downloads.claude.ai/claude-desktop/key.asc
- Pinned primary signing-key fingerprint: 31DDDE24DDFAB679F42D7BD2BAA929FF1A7ECACE

Before trusting package metadata, the downloader:

1. Checks the downloaded signing key against the pinned primary fingerprint.
2. Verifies Anthropic's signed InRelease metadata, or the independently signed Release.gpg fallback.
3. Checks the exact architecture-specific Packages index against the SHA-256 digest in the signed Release metadata.
4. Selects the actual package Filename, Architecture, Version, and SHA256 fields from that index. It does not guess package URLs by renaming architecture strings.
5. Downloads each DEB to a temporary file and promotes it only after its SHA-256 matches the signed index.

The converter validates DEB control metadata and the complete data archive before RPM extraction. It rejects unsafe archive paths, escaping links, duplicate/conflicting paths, special device entries, and unresolved or ambiguous Fedora dependencies. The generated RPM is checked for its name, version, release, architecture, and Fedora target; its requirements are checked against the enabled Fedora repositories before DNF installs it.

## Local build behavior

All build scripts are shipped inside the manager RPM under /usr/libexec/claude-desktop-manager. No source checkout, GitHub token, or access to the separate packaging repository is needed on the user's machine.

The build uses the upstream Debian changelog when available. RPM macro characters from downloaded changelog and description text are escaped before they enter the generated SPEC.

Build dependencies are installed through DNF when an install or update is requested. The build workspace is created below the root-owned manager cache and removed after the operation. The RPM build tree is handed to the unprivileged `nobody` account; only metadata verification and DNF package installation run as root. DNF transactions are not wrapped in an external kill timeout, avoiding forced interruption while RPM is modifying the package database.

## Security notes

- Installation and update require root; check is read-only and does not require root.
- Install/update operations are serialized using a root-owned lock file with mode 0600.
- The manager never downgrades an installed package.
- The downloaded DEBs are authenticated using Anthropic's signed APT metadata and SHA-256 digests.
- The manager validates the generated RPM and delegates installation to DNF. It does not unpack application files manually.
- The application payload is proprietary software supplied by Anthropic. This project's GPL license applies to the manager and its build scripts only; it does not relicense Claude Desktop or grant redistribution rights to Anthropic's application.
- This project is community-maintained and is not affiliated with or endorsed by Anthropic. Users remain subject to Anthropic's applicable terms when using Claude Desktop.

## Tests and development

On Fedora 44 or 45:

    sudo dnf install bash binutils coreutils dpkg findutils gnupg2 grep gzip jq make python3 python3-rpm rpm-build ShellCheck systemd-rpm-macros util-linux zstd zchunk xz bzip2
    python3 -m py_compile scripts/*.py tests/*.py
    python3 -m unittest discover -s tests -v
    bash tests/test-manager.sh
    bash tests/test-validate-rpm.sh
    bash tests/test-monitor-copr-build.sh
    shellcheck -S warning bin/claude-desktop-manager scripts/validate-rpm.sh scripts/monitor-copr-build.sh tests/test-manager.sh tests/test-validate-rpm.sh tests/test-monitor-copr-build.sh

Build the manager RPM and SRPM using the packaging SPEC in packaging/claude-desktop-manager.spec.

## Release workflow

The GitHub Actions release workflow validates the manager before publishing it. A push that changes the package Version or Release requests COPR publication automatically; other pushes run validation only. Manual runs can explicitly request COPR publication:

1. Builds the manager RPM and SRPM in Fedora 45 and runs the unit, shell, and packaging checks.
2. On pushes to `main`, installs the freshly built manager RPM in clean Fedora 45 x86_64 and aarch64 environments.
3. Runs the manager's real `install` command on both architectures, which downloads and verifies Anthropic's signed package metadata, builds the native Claude Desktop RPM, installs it with DNF, verifies that the package is installed, and removes it after the test.
4. Only after both end-to-end install tests succeed, submits the manager SRPM to COPR when publishing is requested.
5. Monitors all four COPR chroots: `fedora-44-x86_64`, `fedora-44-aarch64`, `fedora-45-x86_64`, and `fedora-45-aarch64`.
6. After every chroot succeeds, independently checks the public repository metadata for the exact noarch package version/release in all four repositories, then verifies the complete RPM download size and SHA-256 and queries its embedded name, version, release, and architecture.

The end-to-end application test currently covers Fedora 45 on x86_64 and aarch64. Passing it does not by itself certify every supported Fedora version or other Red Hat-family distribution. COPR build and repository-visibility coverage targets Fedora 44/45 on both architectures.

Pull requests and pushes to non-main branches run the unit/security checks and build/validate the SRPM only; they do not run the application integration tests or submit to COPR. A push to `main` runs the complete build, both architecture integration tests, and the version-gated publish workflow. APT index, signing-key, Release metadata, and DEB downloads have bounded sizes and a shared wall-clock deadline. The COPR verifier streams complete RPM downloads to a temporary file and checks the repository checksum, size, and embedded RPM header identity. Main-branch workflow runs are isolated by commit SHA so later pushes cannot cancel an in-progress COPR monitor. The COPR monitor does not resubmit an existing failed/canceled build using the same SRPM. A new attempt requires a newly built SRPM with an incremented RPM `Release`. If COPR credentials are missing during a requested publish, the workflow fails instead of silently reporting a successful publish.

## License

The manager, its packaging code, and the bundled build scripts are licensed under the GNU General Public License version 3 only. See LICENSE.

The Claude Desktop application downloaded by the manager is separate proprietary software and is not covered by this project's GPL license.
