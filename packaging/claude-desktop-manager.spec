Name:           claude-desktop-manager
Version:        1.0.0
Release:        5%{?dist}
Summary:        Installer and updater for Claude Desktop
Packager:       Ehab El-Gedawy <ehabsas@gmail.com>
License:        MIT
URL:            https://github.com/ehabsas/claude-desktop-manager
BuildArch:      noarch

BuildRequires:  systemd-rpm-macros

Requires:       bash
Requires:       coreutils
Requires:       curl
Requires:       dnf
Requires:       jq
Requires:       python3
Requires:       python3-rpm
Requires:       rpm
Requires:       systemd

Source0:        claude-desktop-manager
Source1:        claude-desktop-manager.service
Source2:        claude-desktop-manager.timer
Source3:        claude-desktop-manager.conf

%description
Installs Claude Desktop when absent and updates it from verified GitHub
Release RPMs when a newer stable version is available.

%prep
%autosetup -c -T

%build

%install
install -Dpm0755 %{SOURCE0} %{buildroot}%{_bindir}/claude-desktop-manager
install -Dpm0644 %{SOURCE1} %{buildroot}%{_unitdir}/claude-desktop-manager.service
install -Dpm0644 %{SOURCE2} %{buildroot}%{_unitdir}/claude-desktop-manager.timer
install -Dpm0644 %{SOURCE3} %{buildroot}%{_tmpfilesdir}/claude-desktop-manager.conf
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
%dir %attr(0755,root,root) %{_localstatedir}/cache/claude-desktop-manager

%changelog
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
- Add regression tests for release selection, RPM ordering, checksums, and locking.

* Wed Dec 23 2026 Ehab El-Gedawy <ehabsas@gmail.com> - 1.0.0-2
- Add architecture-independent Claude Desktop installer and updater.
- Add optional systemd timer for automatic updates.
- Show package download size in check output and improve download progress reporting.
