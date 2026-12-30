Name:           claude-desktop-manager
Version:        1.1.0
Release:        2%{?dist}
Summary:        Local builder and installer for Claude Desktop
Packager:       Ehab El-Gedawy <ehabsas@gmail.com>
License:        GPL-3.0-only
URL:            https://github.com/ehabsas/claude-desktop-manager
BuildArch:      noarch

BuildRequires:  systemd-rpm-macros

Requires:       bash
Requires:       ca-certificates
Requires:       coreutils
Requires:       createrepo_c
Requires:       dnf
Requires:       dpkg
Requires:       findutils
Requires:       gnupg2
Requires:       jq
Requires:       python3
Requires:       python3-rpm
Requires:       rpm
Requires:       rpm-build
Requires:       rpm-sign
Requires:       shadow-utils
Requires:       bash-completion
Requires:       systemd
Requires:       util-linux

Source0:        claude-desktop-manager
Source1:        claude-desktop-manager.service
Source2:        claude-desktop-manager.timer
Source3:        claude-desktop-manager.conf
Source4:        README.md
Source5:        LICENSE
Source6:        fetch_deb.py
Source7:        deb2rpm.py
Source8:        validate-rpm.sh
Source9:        local-repo.py
Source10:       claude-desktop-manager.bash-completion

%description
Downloads Claude Desktop from Anthropic's official signed APT repository,
builds and signs a native Fedora RPM locally, publishes it to a per-device
local DNF repository, and installs it through DNF.

%prep
%autosetup -c -T

%build

%install
install -Dpm0755 %{SOURCE0} %{buildroot}%{_bindir}/claude-desktop-manager
install -Dpm0644 %{SOURCE1} %{buildroot}%{_unitdir}/claude-desktop-manager.service
install -Dpm0644 %{SOURCE2} %{buildroot}%{_unitdir}/claude-desktop-manager.timer
install -Dpm0644 %{SOURCE3} %{buildroot}%{_tmpfilesdir}/claude-desktop-manager.conf
install -Dpm0644 %{SOURCE4} %{buildroot}%{_docdir}/%{name}/README.md
install -Dpm0644 %{SOURCE5} %{buildroot}%{_licensedir}/%{name}/LICENSE
install -Dpm0644 %{SOURCE6} %{buildroot}%{_libexecdir}/%{name}/fetch_deb.py
install -Dpm0644 %{SOURCE7} %{buildroot}%{_libexecdir}/%{name}/deb2rpm.py
install -Dpm0755 %{SOURCE8} %{buildroot}%{_libexecdir}/%{name}/validate-rpm.sh
install -Dpm0644 %{SOURCE9} %{buildroot}%{_libexecdir}/%{name}/local-repo.py
install -Dpm0644 %{SOURCE10} %{buildroot}%{_datadir}/bash-completion/completions/claude-desktop-manager
install -dpm0755 %{buildroot}%{_localstatedir}/cache/claude-desktop-manager

%post
%systemd_post claude-desktop-manager.service claude-desktop-manager.timer
%tmpfiles_create %{_tmpfilesdir}/claude-desktop-manager.conf

%preun
%systemd_preun claude-desktop-manager.service claude-desktop-manager.timer

%postun
%systemd_postun_with_restart claude-desktop-manager.service

%files
%{_bindir}/claude-desktop-manager
%{_unitdir}/claude-desktop-manager.service
%{_unitdir}/claude-desktop-manager.timer
%{_tmpfilesdir}/claude-desktop-manager.conf
%doc %{_docdir}/%{name}/README.md
%license %{_licensedir}/%{name}/LICENSE
%dir %{_libexecdir}/%{name}
%{_libexecdir}/%{name}/fetch_deb.py
%{_libexecdir}/%{name}/deb2rpm.py
%{_libexecdir}/%{name}/validate-rpm.sh
%{_libexecdir}/%{name}/local-repo.py
%{_datadir}/bash-completion/completions/claude-desktop-manager
%dir %attr(0755,root,root) %{_localstatedir}/cache/claude-desktop-manager

%changelog
* Wed Dec 30 2026 Ehab El-Gedawy <ehabsas@gmail.com> - 1.1.0-2
- Fix installed-version detection consistency across manager commands.
- Ensure local repository metadata remains readable after createrepo_c refreshes.
- Allow only the exact official COPR Pulp mirror redirect for repository verification.
- Add regression tests for repository permissions, installed detection, and redirect validation.

* Tue Dec 29 2026 Ehab El-Gedawy <ehabsas@gmail.com> - 1.1.0-1
- Improve COPR build-list API compatibility and fail-closed validation.
- Harden local repository publishing and retain the two newest successful Claude RPMs.
- Add build, repo, rollback, and optional confirmation commands.

* Tue Dec 29 2026 Ehab El-Gedawy <ehabsas@gmail.com> - 1.0.0-13
- Add a signed per-device local DNF repository retaining the two newest Claude RPMs.
- Add build, repo, rollback, and optional confirmation commands.
- Publish signed RPMs and install/update through the local repository.

* Tue Dec 29 2026 Ehab El-Gedawy <ehabsas@gmail.com> - 1.0.0-12
- Run the untrusted application RPM build as an unprivileged account.
- Avoid externally killing DNF transactions during dependency installation or package installation.

* Tue Dec 29 2026 Ehab El-Gedawy <ehabsas@gmail.com> - 1.0.0-11
- Remove the unused multi-architecture SPEC generator from the packaged scripts.
- Fail closed when the COPR build-list API response is malformed.
- Fix the publish job workspace so COPR helper scripts are mounted as files.

* Tue Dec 29 2026 Ehab El-Gedawy <ehabsas@gmail.com> - 1.0.0-10
- Match the native DEB payload archive to the generated SPEC Source0.
- Add regression coverage for missing, ambiguous, and mismatched payload archives.

* Mon Dec 28 2026 Ehab El-Gedawy <ehabsas@gmail.com> - 1.0.0-9
- Publish and verify the noarch manager RPM in all Fedora 44/45 COPR repositories.
- Validate repository metadata checksums and RPM download availability after propagation.

* Mon Dec 28 2026 Ehab El-Gedawy <ehabsas@gmail.com> - 1.0.0-8
- Download and build only the native host architecture package.
- Avoid cross-Fedora and cross-architecture dependency resolution during local installs.

* Mon Dec 28 2026 Ehab El-Gedawy <ehabsas@gmail.com> - 1.0.0-7
- Keep progress and status messages out of captured version and metadata output.

* Mon Dec 28 2026 Ehab El-Gedawy <ehabsas@gmail.com> - 1.0.0-6
- Move upstream DEB verification and local RPM build logic into the manager RPM.
- Build and install Claude Desktop locally from Anthropic's signed APT repository.
- License the manager and bundled build scripts under GPL-3.0-only.
- Update documentation and regression tests for the local build workflow.

* Sun Dec 27 2026 Ehab El-Gedawy <ehabsas@gmail.com> - 1.0.0-5
- Remove the temporary download directory after every operation.

* Sun Dec 27 2026 Ehab El-Gedawy <ehabsas@gmail.com> - 1.0.0-4
- Fix install/update release ordering and prevent downgrades.
- Validate root-owned cache and private root-only lock file.
- Keep downloaded RPMs in a private temporary directory and remove them after installation.
- Validate release and asset filenames before using them as paths.
- Expand regression coverage for install/update execution and no-op cases.

* Sun Dec 27 2026 Ehab El-Gedawy <ehabsas@gmail.com> - 1.0.0-3
- Compare complete RPM Epoch-Version-Release labels before updating.
- Discover the matching Fedora/architecture RPM and validate its metadata.
- Require matching SHA-256 checksums and GitHub API asset digests.
- Serialize operations and use bounded, atomic downloads.
- Add regression coverage for release selection, RPM ordering, checksums, and locking.

* Wed Dec 23 2026 Ehab El-Gedawy <ehabsas@gmail.com> - 1.0.0-2
- Add architecture-independent Claude Desktop installer and updater.
