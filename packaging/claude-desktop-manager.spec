Name:           claude-desktop-manager
Version:        1.0.0
Release:        2%{?dist}
Summary:        Installer and updater for Claude Desktop
Packager:        Ehab El-Gedawy <ehabsas@gmail.com>
License:        MIT
URL:            https://github.com/ehabsas/claude-desktop-manager
BuildArch:      noarch

BuildRequires:  systemd-rpm-macros

Requires:       bash
Requires:       coreutils
Requires:       curl
Requires:       dnf
Requires:       jq
Requires:       rpm
Requires:       systemd

Source0:        claude-desktop-manager
Source1:        claude-desktop-manager.service
Source2:        claude-desktop-manager.timer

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

%post
%systemd_post claude-desktop-manager.service claude-desktop-manager.timer

%preun
%systemd_preun claude-desktop-manager.service claude-desktop-manager.timer

%postun
%systemd_postun_with_restart claude-desktop-manager.service

%files
%{_bindir}/claude-desktop-manager
%{_unitdir}/claude-desktop-manager.service
%{_unitdir}/claude-desktop-manager.timer

%changelog
* Wed Dec 23 2026 Ehab El-Gedawy <ehabsas@gmail.com> - 1.0.0-2
- Add architecture-independent Claude Desktop installer and updater.
- Add optional systemd timer for automatic updates.
- Show package download size in check output and improve download progress reporting.
