#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-only
# Copyright (C) 2026 Ehab El-Gedawy
set -euo pipefail

root_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
temporary_dir="$(mktemp -d)"
trap 'rm -rf "${temporary_dir}"' EXIT
mkdir -p "${temporary_dir}/bin"
printf '%s\n' 'fake RPM payload' > "${temporary_dir}/package.rpm"

cat > "${temporary_dir}/bin/rpm" <<'RPM'
#!/usr/bin/env bash
set -euo pipefail

case "$*" in
    "-qp --qf %{ARCH} "*) query=arch ;;
    "-qip "*) query=metadata ;;
    "-qp --requires "*) query=requires ;;
    "-qp --provides "*) query=provides ;;
    *) echo "Unexpected rpm invocation: $*" >&2; exit 2 ;;
esac

if [[ "${RPM_QUERY_FAIL:-}" == "$query" ]]; then
    echo "simulated $query query failure" >&2
    exit 1
fi

case "$query" in
    arch) printf '%s' x86_64 ;;
    metadata) printf '%s\n' 'Name : test-package' ;;
    requires|provides) : ;;
esac
RPM
chmod 0755 "${temporary_dir}/bin/rpm"

PATH="${temporary_dir}/bin:$PATH" \
    bash "${root_dir}/scripts/validate-rpm.sh" "${temporary_dir}/package.rpm" x86_64 >/dev/null

assert_query_failure() {
    local query="$1"
    local expected="$2"
    local output

    if output="$(RPM_QUERY_FAIL="$query" PATH="${temporary_dir}/bin:$PATH" \
        bash "${root_dir}/scripts/validate-rpm.sh" "${temporary_dir}/package.rpm" x86_64 2>&1)"; then
        echo "Expected the $query RPM query to fail." >&2
        exit 1
    fi
    if ! grep -Fq "$expected" <<< "$output"; then
        printf 'Unexpected diagnostic for %s query:\n%s\n' "$query" "$output" >&2
        exit 1
    fi
}

assert_query_failure arch "RPM metadata query failed"
assert_query_failure metadata "RPM metadata query failed"
assert_query_failure requires "RPM requirements query failed"
assert_query_failure provides "RPM provides query failed"

echo "RPM query failure diagnostics passed."
