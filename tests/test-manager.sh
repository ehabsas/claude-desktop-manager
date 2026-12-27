#!/usr/bin/bash
set -Eeuo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "$0")/.." && pwd)"
# shellcheck source=../bin/claude-desktop-manager
source "$SCRIPT_DIR/bin/claude-desktop-manager"

pass() { printf 'ok - %s\n' "$*"; }
fail() { printf 'not ok - %s\n' "$*" >&2; exit 1; }
assert_eq() { [[ "$1" == "$2" ]] || fail "$3 (expected $2, got $1)"; pass "$3"; }

release_json='{"tag_name":"v1.2.3","assets":[{"name":"claude-desktop-1.2.3-7.fc45.x86_64.rpm","size":1234},{"name":"claude-desktop-1.2.3-7.fc44.x86_64.rpm","size":1200}]}'
asset="$(select_asset "$release_json" 1.2.3 45 x86_64)"
assert_eq "$(jq -r '.name' <<<"$asset")" "claude-desktop-1.2.3-7.fc45.x86_64.rpm" "selects Fedora and architecture asset"
assert_eq "$(asset_release "$(jq -r '.name' <<<"$asset")" 1.2.3 45 x86_64)" "7.fc45" "extracts full RPM Release dynamically"
if select_asset '{"assets":[]}' 1.2.3 45 x86_64 >/dev/null 2>&1; then fail "rejects missing asset"; else pass "rejects missing asset"; fi
duplicate='{"assets":[{"name":"claude-desktop-1.2.3-1.fc45.x86_64.rpm"},{"name":"claude-desktop-1.2.3-2.fc45.x86_64.rpm"}]}'
if select_asset "$duplicate" 1.2.3 45 x86_64 >/dev/null 2>&1; then fail "rejects ambiguous assets"; else pass "rejects ambiguous assets"; fi
if asset_release "claude-desktop-1.2.3-1.fc44.x86_64.rpm" 1.2.3 45 x86_64 >/dev/null 2>&1; then fail "rejects wrong Fedora filename"; else pass "rejects wrong Fedora filename"; fi

assert_eq "$(rpm_label_compare 0 1.10 1 0 1.9 99)" "1" "RPM version comparison handles numeric segments"
assert_eq "$(rpm_label_compare 0 1.2 2 0 1.2 1)" "1" "RPM comparison includes Release"
assert_eq "$(rpm_label_compare 1 1.0 1 0 99.0 99)" "1" "RPM comparison includes Epoch"
assert_eq "$(rpm_label_compare 0 1.2 1 0 1.2 1)" "0" "RPM comparison detects equality"

tmp="$(mktemp -d)"
trap 'rm -rf -- "$tmp"' EXIT
printf 'test payload\n' > "$tmp/payload.rpm"
sum="$(sha256sum "$tmp/payload.rpm" | awk '{print $1}')"
printf '%s  payload.rpm\n' "$sum" > "$tmp/SHA256SUMS"
verify_checksums "$tmp/payload.rpm" "$tmp/SHA256SUMS" payload.rpm "sha256:$sum"
pass "accepts matching SHA256SUMS and GitHub digest"
printf '%s  payload.rpm\n%s  payload.rpm\n' "$sum" "$sum" > "$tmp/SHA256SUMS"
if (verify_checksums "$tmp/payload.rpm" "$tmp/SHA256SUMS" payload.rpm "sha256:$sum") >/dev/null 2>&1; then fail "rejects duplicate checksum entries"; else pass "rejects duplicate checksum entries"; fi
printf '%s  payload.rpm\n' "$sum" > "$tmp/SHA256SUMS"
if (verify_checksums "$tmp/payload.rpm" "$tmp/SHA256SUMS" payload.rpm "") >/dev/null 2>&1; then fail "rejects missing API digest"; else pass "rejects missing API digest"; fi
bad_digest="$(printf '0%.0s' {1..64})"
if (verify_checksums "$tmp/payload.rpm" "$tmp/SHA256SUMS" payload.rpm "sha256:$bad_digest") >/dev/null 2>&1; then fail "rejects mismatched API digest"; else pass "rejects mismatched API digest"; fi

exec 8>"$tmp/manager.lock"
flock -n 8
if (exec 9>"$tmp/manager.lock"; flock -n 9) 2>/dev/null; then fail "exclusive lock blocks concurrent operations"; else pass "exclusive lock blocks concurrent operations"; fi
printf '\nAll Claude Desktop Manager tests passed.\n'
