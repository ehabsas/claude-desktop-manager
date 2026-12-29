#!/usr/bin/env bash
set -euo pipefail
readonly monitor="scripts/monitor-copr-build.sh"
temporary="$(mktemp -d)"
readonly temporary
trap 'rm -rf -- "$temporary"' EXIT
mkdir -p "$temporary/bin" "$temporary/home"
cat > "$temporary/bin/dnf" <<'STUB'
#!/usr/bin/env bash
exit 0
STUB
cat > "$temporary/bin/curl" <<'STUB'
#!/usr/bin/env bash
printf '%s' "$COPR_TEST_RESPONSE"
STUB
cat > "$temporary/bin/copr-cli" <<'STUB'
#!/usr/bin/env bash
: > "$COPR_SUBMISSION_MARKER"
exit 0
STUB
chmod +x "$temporary/bin/"*
for response in '{"status":"ok"}' '{"builds":{}}' '{"builds":null}' '{"items":{}}' 'not-json'; do
    marker="$temporary/submitted"
    rm -f "$marker"
    if PATH="$temporary/bin:$PATH" \
        HOME="$temporary/home" \
        COPR_CONFIG='[copr-cli]' \
        PACKAGE_VERSION='1.0.0' \
        PACKAGE_RELEASE='11' \
        COPR_TEST_RESPONSE="$response" \
        COPR_SUBMISSION_MARKER="$marker" \
        bash "$monitor" >"$temporary/output" 2>&1; then
        echo "Expected malformed COPR response to fail: $response" >&2
        exit 1
    fi
    if [[ -e "$marker" ]]; then
        echo "Malformed COPR response triggered a COPR submission: $response" >&2
        exit 1
    fi
done

marker="$temporary/submitted"
rm -f "$marker"
response='{"items":[{"id":123456,"state":"failed","source_package":{"name":"claude-desktop-manager","version":"1.0.0-11"}}],"meta":{"limit":100,"offset":0}}'
if PATH="$temporary/bin:$PATH" \
    HOME="$temporary/home" \
    COPR_CONFIG='[copr-cli]' \
    PACKAGE_VERSION='1.0.0' \
    PACKAGE_RELEASE='11' \
    COPR_TEST_RESPONSE="$response" \
    COPR_SUBMISSION_MARKER="$marker" \
    bash "$monitor" >"$temporary/output" 2>&1; then
    echo "Expected an existing failed COPR build to stop publication." >&2
    exit 1
fi
grep -Fq "Existing COPR build 123456 ended as failed" "$temporary/output"
if [[ -e "$marker" ]]; then
    echo "Existing COPR build triggered a duplicate submission." >&2
    exit 1
fi

echo "COPR build-list API response tests passed."
