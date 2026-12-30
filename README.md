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

Build the latest Claude Desktop RPM and publish it locally without installing:

    sudo claude-desktop-manager build

Build and publish the signed Claude Desktop RPM to the local DNF repository, then let DNF select the install candidate according to your enabled repositories:

    sudo claude-desktop-manager install

Ask before the DNF transaction (the default answer is No):

    sudo claude-desktop-manager install --confirm

Check the latest stable upstream version without building:

    claude-desktop-manager check

Build and update only when Anthropic has published a newer version:

    sudo claude-desktop-manager update

Ask before updating:

    sudo claude-desktop-manager update --confirm

Inspect the local repository and retained versions:

    claude-desktop-manager repo

Ask DNF to downgrade Claude Desktop to an available lower version:

    sudo claude-desktop-manager rollback

Rollback automatically excludes the exact version you rolled back from using DNF5
versionlock. Only that NEVRA is excluded, so newer Claude Desktop versions remain
available to normal DNF transactions. Manager update also skips that exact version
and accepts a newer upstream version automatically.

Inspect the active rollback exclusion:

    claude-desktop-manager exclusion

Remove the Manager-owned exclusion manually:

    sudo claude-desktop-manager clear-exclusion

A DNF exclusion that existed before rollback is treated as user-managed and is
never removed by Manager. If DNF versionlock cannot be enabled, the command warns
that the downgrade succeeded without system-wide protection. DNF5 versionlock
exclusions apply to transactions, not read-only queries such as repoquery or list.

Short aliases are available: `b` (build), `i` (install), `u` (update),
`r` (repo), `rb` (rollback), `c` (check), `x` (exclusion), `ux`
(clear-exclusion), and `h` (help). Bash completion is installed for the full
command and its options.

The local repository retains the two newest successfully published versions, including a previous version as a rollback candidate. DNF still selects among all enabled repositories according to the system's configuration.

The manager installs the local RPM build dependencies on first use. It downloads only the official DEB package matching the current host architecture, generates a Fedora- and architecture-specific SPEC, and builds and signs that native RPM. Install and update use the same build-and-publish path, then install through DNF's local repository.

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

Build dependencies are installed through DNF when a build, install, or update is requested. The temporary build workspace is removed after the operation. The RPM build tree is handed to the dedicated non-login `claude-desktop-build`
system account, created on first build and validated to ensure it is not root. Successfully validated RPMs are signed with a device-local GPG key and published to `/var/cache/claude-desktop-manager/builds/`, which is configured as an enabled local DNF repository. The repository retains the two newest successfully published versions; old entries are pruned only after `createrepo_c` exits successfully for the replacement metadata. Install and update publish to this local repository before invoking DNF; DNF retains its normal repository-selection behavior across all enabled repositories.

## Uninstall

Before removing the manager, clear its rollback exclusion while the command is
still installed. This prevents a Manager-owned DNF versionlock rule from being
left behind:

    sudo systemctl disable --now claude-desktop-manager.timer
    sudo claude-desktop-manager clear-exclusion

If you also want to remove Claude Desktop, remove it before removing the manager:

    sudo dnf remove claude-desktop

Then remove the manager package:

    sudo dnf remove claude-desktop-manager

The RPM removal does not delete the device-local repository, signing key, cached
application RPMs, or the dedicated build account. To remove those remaining
manager-created resources permanently, run:

    sudo rm -f /etc/yum.repos.d/claude-desktop-manager-local.repo
    sudo rm -f /etc/pki/rpm-gpg/RPM-GPG-KEY-CLAUDE-DESKTOP-MANAGER
    sudo rm -rf /etc/claude-desktop-manager /var/cache/claude-desktop-manager
    sudo userdel claude-desktop-build
    sudo groupdel claude-desktop-build

This final cleanup deletes the private signing key and all cached local RPMs.
Back up the key first if you may need to verify or reinstall previously built
packages. If the build account or group was already removed, skip the
corresponding command.

## Security notes

- Build, install, update, and rollback require root; check and repo are read-only and do not require root.
- Install, update, build, and rollback operations are serialized using a root-owned lock file with mode 0600.
- The manager never downgrades an installed package during update; rollback is an explicit command.
- The downloaded DEBs are authenticated using Anthropic's signed APT metadata and SHA-256 digests.
- Each device creates and retains its own root-only GPG private key under `/etc/claude-desktop-manager/gnupg/`; the public key is installed under `/etc/pki/rpm-gpg/`.
- Back up the private key securely if you need to preserve trust across a system reinstall. If it is lost, previously signed local RPMs cannot be verified with a newly generated key.
- Every locally built RPM is signed and signature-checked before it enters the local repository. DNF enforces `gpgcheck=1`; repository metadata itself is not separately signed.
- The manager validates the generated RPM and delegates installation to DNF. It does not unpack application files manually.
- The application payload is proprietary software supplied by Anthropic. This project's GPL license applies to the manager and its build scripts only; it does not relicense Claude Desktop or grant redistribution rights to Anthropic's application.
- This project is community-maintained and is not affiliated with or endorsed by Anthropic. Users remain subject to Anthropic's applicable terms when using Claude Desktop.

## Tests and development

On Fedora 44 or 45:

    sudo dnf install bash binutils coreutils dpkg findutils gnupg2 grep gzip jq make python3 python3-rpm shadow-utils ShellCheck systemd-rpm-macros util-linux zstd zchunk xz bzip2
    python3 -m py_compile scripts/*.py tests/*.py
    python3 -m unittest discover -s tests -v
    bash tests/test-manager.sh
    bash tests/test-validate-rpm.sh
    bash tests/test-monitor-copr-build.sh
    shellcheck -S warning bin/claude-desktop-manager scripts/validate-rpm.sh scripts/monitor-copr-build.sh tests/test-manager.sh tests/test-validate-rpm.sh tests/test-monitor-copr-build.sh

Build the manager RPM and SRPM using the packaging SPEC in packaging/claude-desktop-manager.spec.

## Release workflow

The GitHub Actions release workflow validates the manager before publishing it. Superseded build, integration, and publish-decision jobs are cancelled per branch; a COPR submission/monitor that has already started is deliberately isolated so a later push cannot interrupt an in-flight COPR build. A push that changes the package Version or Release requests COPR publication automatically; other pushes run validation only. Manual runs can explicitly request COPR publication:

1. Builds the manager RPM and SRPM in Fedora 45 and runs the unit, shell, and packaging checks.
2. On pushes to `main`, installs the freshly built manager RPM in clean Fedora 44 and 45 x86_64 and aarch64 environments.
3. Runs the manager's real `install` command on both architectures, which downloads and verifies Anthropic's signed package metadata, builds and GPG-signs the native Claude Desktop RPM, publishes it to the local DNF repository, installs it through DNF, verifies the installed package and sandbox permissions, and removes it after the test.
4. Only after all four end-to-end install tests succeed, submits the manager SRPM to COPR when publishing is requested.
5. Monitors all four COPR chroots: `fedora-44-x86_64`, `fedora-44-aarch64`, `fedora-45-x86_64`, and `fedora-45-aarch64`.
6. After every chroot succeeds, independently checks the public repository metadata for the exact noarch package version/release in all four repositories, then verifies the complete RPM download size and SHA-256 and queries its embedded name, version, release, and architecture.

The end-to-end application test covers Fedora 44 and 45 on x86_64 and aarch64. Passing it does not by itself certify every supported Fedora version or other Red Hat-family distribution. COPR build and repository-visibility coverage targets Fedora 44/45 on both architectures.

Pull requests targeting `main` and pushes to `main` run the application integration tests. Other non-main branch pushes run the unit/security checks and build/validate the SRPM only. Non-main branches never submit to COPR. A push to `main` runs the complete build, both architecture integration tests, and the version-gated publish workflow. APT index, signing-key, Release metadata, and DEB downloads have bounded sizes and a shared wall-clock deadline. The COPR verifier streams complete RPM downloads to a temporary file and checks the repository checksum, size, and embedded RPM header identity. Main-branch validation jobs cancel superseded jobs of the same type on that branch. An in-progress COPR monitor is not placed in those cancellation groups. The COPR monitor does not resubmit an existing failed/canceled build using the same SRPM. A new attempt requires a newly built SRPM with an incremented RPM `Release`. If COPR credentials are missing during a requested publish, the workflow fails instead of silently reporting a successful publish.

## License

The manager, its packaging code, and the bundled build scripts are licensed under the GNU General Public License version 3 only. See LICENSE.

The Claude Desktop application downloaded by the manager is separate proprietary software and is not covered by this project's GPL license.
