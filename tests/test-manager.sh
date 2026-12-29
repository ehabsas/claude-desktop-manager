#!/usr/bin/bash
# SPDX-License-Identifier: GPL-3.0-only
# Copyright (C) 2026 Ehab El-Gedawy
set -Eeuo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "$0")/.." && pwd)"
export CLAUDE_DESKTOP_MANAGER_LIBEXEC="$SCRIPT_DIR/scripts"
# shellcheck source=../bin/claude-desktop-manager
source "$SCRIPT_DIR/bin/claude-desktop-manager"

pass() { printf 'ok - %s\n' "$*"; }
fail() { printf 'not ok - %s\n' "$*" >&2; exit 1; }
assert_eq() { [[ "$1" == "$2" ]] || fail "$3 (expected $2, got $1)"; pass "$3"; }

captured="$(step "test progress channel" 2>/dev/null; printf 'version')"
assert_eq "$captured" "version" "progress output does not pollute captured command output"
captured="$(log "test log channel" 2>/dev/null; printf 'version')"
assert_eq "$captured" "version" "status output does not pollute captured command output"

assert_eq "$(rpm_evr_for_upstream '1.2.3-1' 45)" "0 1.2.3 1.1.fc45" "converts Debian version into Fedora RPM EVR"
assert_eq "$(deb_arch_for_rpm x86_64)" "amd64" "maps x86_64 to Anthropic amd64"
assert_eq "$(deb_arch_for_rpm aarch64)" "arm64" "maps aarch64 to Anthropic arm64"
assert_eq "$(rpm_evr_for_upstream '2:1.2.3-4' 44)" "2 1.2.3 4.1.fc44" "preserves Debian epoch and revision"

if [[ "$EUID" -eq 0 ]] && command -v runuser >/dev/null 2>&1; then
    build_tmp="$(mktemp -d)"
    chmod 0711 "$build_tmp"
    build_topdir="$build_tmp/rpmbuild"
    prepare_rpmbuild_workspace "$build_topdir"
    assert_eq "$(stat -c '%u' "$build_topdir")" "$(id -u nobody)" "RPM build tree is owned by the unprivileged account"
    assert_eq "$(runuser -u nobody -- env HOME="$build_topdir/HOME" TMPDIR="$build_topdir/tmp" id -u)" \
        "$(id -u nobody)" "build commands can execute as the unprivileged account"
    rm -rf -- "$build_tmp"
fi

if grep -Eq 'timeout[[:space:]]+[0-9]+s[[:space:]]+dnf' "$SCRIPT_DIR/bin/claude-desktop-manager"; then
    fail "DNF transactions must not be externally killed"
else
    pass "DNF transactions are not wrapped in an external kill timeout"
fi
assert_eq "$(rpm_label_compare 0 1.10 1 0 1.9 99)" "1" "RPM comparison handles numeric version segments"
assert_eq "$(rpm_label_compare 0 1.2 2 0 1.2 1)" "1" "RPM comparison includes release"
assert_eq "$(rpm_label_compare 1 1.0 1 0 99.0 99)" "1" "RPM comparison includes epoch"
assert_eq "$(rpm_label_compare 0 1.2 1 0 1.2 1)" "0" "RPM comparison detects equality"

tmp="$(mktemp -d)"
trap 'rm -rf -- "$tmp"' EXIT
mkdir -p "$tmp/debs"
printf 'fake deb\n' > "$tmp/debs/claude-desktop_1.2.3_amd64.deb"
assert_eq "$(select_deb "$tmp/debs")" "$tmp/debs/claude-desktop_1.2.3_amd64.deb" "selects one downloaded DEB"
printf 'second deb\n' > "$tmp/debs/claude-desktop_1.2.4_amd64.deb"
if (select_deb "$tmp/debs") >/dev/null 2>&1; then fail "rejects ambiguous DEB files"; else pass "rejects ambiguous DEB files"; fi

mkdir -p "$tmp/spec"
printf 'Source0: claude-desktop-data.tar.gz\n' > "$tmp/spec/claude-desktop.spec"
printf 'payload\n' > "$tmp/spec/claude-desktop-data.tar.gz"
assert_eq "$(select_payload_archive "$tmp/spec" "$tmp/spec/claude-desktop.spec")" \
    "$tmp/spec/claude-desktop-data.tar.gz" "selects the payload archive declared by SPEC Source0"
rm "$tmp/spec/claude-desktop-data.tar.gz"
if (select_payload_archive "$tmp/spec" "$tmp/spec/claude-desktop.spec") >/dev/null 2>&1; then
    fail "rejects a missing Source0 payload archive"
else
    pass "rejects a missing Source0 payload archive"
fi
printf 'payload\n' > "$tmp/spec/claude-desktop-data.tar.gz"
printf 'extra\n' > "$tmp/spec/extra.tar.xz"
if (select_payload_archive "$tmp/spec" "$tmp/spec/claude-desktop.spec") >/dev/null 2>&1; then
    fail "rejects multiple payload archives"
else
    pass "rejects multiple payload archives"
fi
rm "$tmp/spec/extra.tar.xz"
printf 'Source0: unexpected.tar.gz\n' > "$tmp/spec/claude-desktop.spec"
if (select_payload_archive "$tmp/spec" "$tmp/spec/claude-desktop.spec") >/dev/null 2>&1; then
    fail "rejects a payload archive that does not match SPEC Source0"
else
    pass "rejects a payload archive that does not match SPEC Source0"
fi

if [[ "$EUID" -eq 0 ]]; then
    require_tools() { :; }
    with_operation_lock() { DISPATCHED_MODE="$1"; DISPATCHED_CONFIRM="$2"; }
    DISPATCHED_MODE=""
    DISPATCHED_CONFIRM=""
    main install --confirm
    assert_eq "$DISPATCHED_MODE" "install" "CLI dispatch routes install"
    assert_eq "$DISPATCHED_CONFIRM" "true" "install --confirm enables confirmation"
    main update
    assert_eq "$DISPATCHED_MODE" "update" "CLI dispatch routes update"
    assert_eq "$DISPATCHED_CONFIRM" "false" "update is non-interactive by default"
    main build
    assert_eq "$DISPATCHED_MODE" "build" "CLI dispatch routes build"
    main rollback --confirm
    assert_eq "$DISPATCHED_MODE" "rollback" "CLI dispatch routes rollback"
    assert_eq "$DISPATCHED_CONFIRM" "true" "rollback --confirm enables confirmation"
    ensure_lock_file() { fail "check must not acquire the operation lock"; }
    show_status() { CHECK_CALLED=yes; }
    CHECK_CALLED=""
    main check
    assert_eq "$CHECK_CALLED" "yes" "check does not require the privileged operation lock"
fi

# Reuse an already-published RPM for build/install instead of rebuilding it.
reuse_libexec="$tmp/reuse-libexec"
mkdir -p "$reuse_libexec"
cat > "$reuse_libexec/local-repo.py" <<'PY'
import sys
if sys.argv[1:] != ["contains", "0", "1.2.3", "1.1.fc45", "x86_64"]:
    raise SystemExit(1)
PY
LIBEXEC_DIR="$reuse_libexec"
export LIBEXEC_DIR
installed_label() { return 0; }
rpm_evr_for_upstream() { printf '0 1.2.3 1.1.fc45\n'; }
ensure_build_dependencies() { fail "existing local RPM must be reused without rebuilding"; }
if build_and_publish build 45 x86_64 amd64 1.2.3 >/dev/null 2>&1; then
    pass "repeated build reuses the already-published RPM"
else
    fail "repeated build should reuse the already-published RPM"
fi
if build_and_publish install 45 x86_64 amd64 1.2.3 >/dev/null 2>&1; then
    pass "install reuses a previously built RPM when Claude is not installed"
else
    fail "install should reuse a previously built RPM"
fi

installed_label() { printf '0 9.9.9 1.fc45\n'; }
if build_and_publish install 45 x86_64 amd64 1.2.3 >/dev/null 2>&1; then
    fail "refuses to downgrade an installed newer package"
else
    status=$?
    assert_eq "$status" "2" "preserves downgrade protection when a local candidate exists"
fi

printf '\nAll Claude Desktop Manager shell tests passed.\n'
