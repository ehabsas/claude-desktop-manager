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
    ensure_build_user
    prepare_rpmbuild_workspace "$build_topdir"
    assert_eq "$(stat -c '%u' "$build_topdir")" "$(id -u "$BUILD_USER")" "RPM build tree is owned by the dedicated unprivileged account"
    assert_eq "$(runuser -u "$BUILD_USER" -- env HOME="$build_topdir/HOME" TMPDIR="$build_topdir/tmp" id -u)" \
        "$(id -u "$BUILD_USER")" "build commands can execute as the dedicated unprivileged account"
    if (getent() {
        if [[ "$1" == passwd ]]; then
            printf '%s:x:0:0:unsafe:/:/usr/sbin/nologin\n' "$BUILD_USER"
        else
            printf '%s:x:0:\n' "$BUILD_USER"
        fi
    }; ensure_build_user) >/dev/null 2>&1; then
        fail "rejects a build account with UID/GID zero"
    else
        pass "rejects a build account with UID/GID zero"
    fi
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
assert_eq "$(rollback_exclusion_spec 2 1.2.3 1.fc45 x86_64)" "claude-desktop-2:1.2.3-1.fc45.x86_64" "preserves a non-zero epoch in the DNF package spec"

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
    main b
    assert_eq "$DISPATCHED_MODE" "build" "CLI dispatch routes build alias"
    main i
    assert_eq "$DISPATCHED_MODE" "install" "CLI dispatch routes install alias"
    main u
    assert_eq "$DISPATCHED_MODE" "update" "CLI dispatch routes update alias"
    main rb
    assert_eq "$DISPATCHED_MODE" "rollback" "CLI dispatch routes rollback alias"
    main ux
    assert_eq "$DISPATCHED_MODE" "clear-exclusion" "CLI dispatch routes clear-exclusion alias"
    ensure_lock_file() { fail "check must not acquire the operation lock"; }
    show_status() { CHECK_CALLED=yes; }
    CHECK_CALLED=""
    main check
    assert_eq "$CHECK_CALLED" "yes" "check does not require the privileged operation lock"
    CHECK_CALLED=""
    main c
    assert_eq "$CHECK_CALLED" "yes" "CLI dispatch routes check alias"
    show_rollback_exclusion() { EXCLUSION_CALLED=yes; }
    EXCLUSION_CALLED=""
    main x
    assert_eq "$EXCLUSION_CALLED" "yes" "CLI dispatch routes exclusion alias"
    python3() { REPO_CALLED="$*"; }
    REPO_CALLED=""
    main r
    assert_eq "$REPO_CALLED" "$LIBEXEC_DIR/local-repo.py status" "CLI dispatch routes repo alias"
    unset -f python3
    help_output="$(main h)"
    [[ "$help_output" == *"Commands and aliases"* ]] || fail "CLI dispatch routes help alias"
    pass "CLI dispatch routes help alias"

    WORK_DIR="$tmp/versionlock-cache"
    mkdir -m0700 "$WORK_DIR"
    DNF_LOCKS=()
    dnf() {
        if [[ "$1 $2" == "versionlock list" ]]; then
            local entry package_spec entry_arch entry_evr
            for entry in "${DNF_LOCKS[@]}"; do
                [[ "$entry" == "$PACKAGE_NAME"-* ]] || continue
                package_spec="${entry#"$PACKAGE_NAME"-}"
                entry_arch="${package_spec##*.}"
                entry_evr="${package_spec%.$entry_arch}"
                entry_evr="${entry_evr#0:}"
                printf 'Package name: %s\nevr != %s\narch = %s\n\n' \
                    "$PACKAGE_NAME" "$entry_evr" "$entry_arch"
            done
        elif [[ "$1 $2 $3" == "-y versionlock exclude" ]]; then
            DNF_LOCKS+=("$4")
        elif [[ "$1 $2 $3" == "-y versionlock delete" ]]; then
            local entry
            local -a remaining=()
            for entry in "${DNF_LOCKS[@]}"; do
                [[ "$entry" == "$4" ]] || remaining+=("$entry")
            done
            DNF_LOCKS=("${remaining[@]}")
        else
            fail "unexpected DNF versionlock invocation: $*"
        fi
    }
    set_rollback_exclusion 0 1.2.3 1.fc45 x86_64 >/dev/null
    assert_eq "${DNF_LOCKS[0]}" "claude-desktop-0:1.2.3-1.fc45.x86_64" "adds an exact DNF version exclusion"
    dnf_versionlock_list_contains "claude-desktop-0:1.2.3-1.fc45.x86_64"
    pass "Manager detects its exact DNF version exclusion"
    read_rollback_exclusion
    assert_eq "$ROLLBACK_EXCLUSION_OWNED" "true" "records ownership of a new DNF exclusion"
    clear_rollback_exclusion >/dev/null
    assert_eq "${#DNF_LOCKS[@]}" "0" "clears only the Manager-owned DNF exclusion"
    if dnf_versionlock_list_contains "claude-desktop-0:1.2.3-1.fc45.x86_64"; then
        fail "Manager must detect that the cleared DNF exclusion is absent"
    else
        status=$?
        assert_eq "$status" "1" "Manager detects a cleared DNF version exclusion"
    fi
    [[ ! -e "$WORK_DIR/rollback-exclusion" ]] || fail "removes rollback state after clearing"

    DNF_LOCKS=("claude-desktop-0:1.2.3-1.fc45.x86_64")
    set_rollback_exclusion 0 1.2.3 1.fc45 x86_64 >/dev/null
    read_rollback_exclusion
    assert_eq "$ROLLBACK_EXCLUSION_OWNED" "false" "records a pre-existing user-owned DNF exclusion"
    clear_rollback_exclusion >/dev/null
    assert_eq "${DNF_LOCKS[0]}" "claude-desktop-0:1.2.3-1.fc45.x86_64" "preserves a pre-existing user-owned DNF exclusion"

    DNF_LOCKS=("claude-desktop-0:1.2.3-1.fc45.*")
    set_rollback_exclusion 0 1.2.3 1.fc45 x86_64 >/dev/null
    read_rollback_exclusion
    assert_eq "$ROLLBACK_EXCLUSION_OWNED" "false" "recognizes a pre-existing wildcard-architecture DNF exclusion"
    clear_rollback_exclusion >/dev/null
    assert_eq "${DNF_LOCKS[0]}" "claude-desktop-0:1.2.3-1.fc45.*" "preserves a pre-existing wildcard-architecture DNF exclusion"

    source "$SCRIPT_DIR/packaging/claude-desktop-manager.bash-completion"
    COMP_WORDS=(claude-desktop-manager re)
    COMP_CWORD=1
    _claude_desktop_manager_completions
    assert_eq "${COMPREPLY[*]}" "repo" "Bash completion suggests matching commands"
    COMP_WORDS=(claude-desktop-manager update -)
    COMP_CWORD=2
    _claude_desktop_manager_completions
    assert_eq "${COMPREPLY[*]}" "--confirm --help -h" "Bash completion suggests command options"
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

installed_label() { printf '0 20.3155.1 1.fc45\\n'; }
captured="$(build_and_publish build 45 x86_64 amd64 1.2.3 2>&1)"
[[ "$captured" == *"Claude Desktop is installed (0 20.3155.1 1.fc45)"* ]] \
    || fail "build detects the installed Claude Desktop RPM"
[[ "$captured" != *"Claude Desktop is not installed"* ]] \
    || fail "build does not report an installed package as missing"
pass "build uses the shared installed-RPM detection"
installed_label() { return 0; }

installed_label() { printf '0 9.9.9 1.fc45\n'; }
if build_and_publish install 45 x86_64 amd64 1.2.3 >/dev/null 2>&1; then
    fail "refuses to downgrade an installed newer package"
else
    status=$?
    assert_eq "$status" "2" "preserves downgrade protection when a local candidate exists"
fi

# Regression tests for fail-closed install/update build and publish handling.
failure_libexec="$tmp/failure-libexec"
mkdir -p "$failure_libexec"
cat > "$failure_libexec/local-repo.py" <<'PY'
import os
import sys
if sys.argv[1] == "contains":
    raise SystemExit(1)
if sys.argv[1] == "publish":
    raise SystemExit(int(os.environ.get("TEST_PUBLISH_STATUS", "0")))
raise SystemExit(99)
PY
LIBEXEC_DIR="$failure_libexec"
export LIBEXEC_DIR
WORK_DIR="$tmp/failure-cache"
mkdir -p "$WORK_DIR"
TEMP_DIR=""
platform() { printf '45 x86_64\n'; }
validate_cache_dir() { :; }
create_workspace() { TEMP_DIR="$tmp/failure-work"; mkdir -p "$TEMP_DIR"; }
load_upstream_metadata() { printf '1.2.3\n'; }
installed_label() { return 0; }
rpm_evr_for_upstream() { printf '0 1.2.3 1.1.fc45\n'; }
ensure_build_dependencies() { :; }
total_download_size() { printf '1024\n'; }
numfmt() { printf '1KiB\n'; }
python3() {
    case "$1" in
        "$LIBEXEC_DIR/fetch_deb.py")
            mkdir -p "$7"
            printf 'deb\n' > "$7/claude-desktop_1.2.3_amd64.deb"
            ;;
        "$LIBEXEC_DIR/deb2rpm.py")
            mkdir -p "$8"
            printf 'Source0: payload.tar.gz\n' > "$8/claude-desktop.spec"
            printf 'payload\n' > "$8/payload.tar.gz"
            ;;
        "$LIBEXEC_DIR/local-repo.py")
            if [[ "$2" == publish ]]; then
                return "${TEST_PUBLISH_STATUS:-0}"
            fi
            return 1
            ;;
        *) fail "unexpected python3 invocation: $*" ;;
    esac
}
prepare_rpmbuild_workspace() {
    mkdir -p "$1/RPMS" "$1/SPECS" "$1/SOURCES"
}
run_unprivileged_rpmbuild() {
    printf 'fake rpm\n' > "$1/RPMS/claude-desktop.rpm"
}
VALIDATE_STATUS=23
validate_built_rpm() { return "$VALIDATE_STATUS"; }
DNF_CALLED=""
dnf() { DNF_CALLED=yes; return 0; }
if install_or_update install false >/dev/null 2>&1; then
    fail "install propagates RPM validation failure"
else
    status=$?
    assert_eq "$status" "23" "install returns the RPM validation failure status"
fi
assert_eq "$DNF_CALLED" "" "DNF is not called after RPM validation fails"

VALIDATE_STATUS=0
TEST_PUBLISH_STATUS=19
export TEST_PUBLISH_STATUS
if install_or_update install false >/dev/null 2>&1; then
    fail "install propagates local repository publish failure"
else
    status=$?
    assert_eq "$status" "19" "install returns the local repository publish failure status"
fi
assert_eq "$DNF_CALLED" "" "DNF is not called after local repository publishing fails"

printf '\nAll Claude Desktop Manager shell tests passed.\n'
