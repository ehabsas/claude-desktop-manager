#!/usr/bin/env bash
set -euo pipefail

: "${COPR_CONFIG:?COPR_CONFIG is required}"
: "${PACKAGE_VERSION:?PACKAGE_VERSION is required}"
: "${PACKAGE_RELEASE:?PACKAGE_RELEASE is required}"

dnf -y install copr-cli curl jq
install -d -m0700 /root/.config
printf '%s\n' "$COPR_CONFIG" > /root/.config/copr
chmod 0600 /root/.config/copr

readonly expected="${PACKAGE_VERSION}-${PACKAGE_RELEASE}"
readonly api="https://copr.fedorainfracloud.org/api_3"
readonly project="ehabsas/claude-desktop-manager"
readonly expected_chroots=(
  "fedora-44-x86_64"
  "fedora-45-x86_64"
  "fedora-44-aarch64"
  "fedora-45-aarch64"
)

builds="$(curl --fail --silent --show-error \
  "$api/build/list/?ownername=ehabsas&projectname=claude-desktop-manager&limit=100")"
existing="$(jq -c --arg name "claude-desktop-manager" --arg expected "$expected" '
  [.builds[]? |
    select(.source_package.name == $name) |
    select(((.source_package.version // "") | sub("\\.fc[0-9]+$"; "")) == $expected)
  ] | sort_by(.id) | last // empty
' <<< "$builds")"

if [[ -n "$existing" ]]; then
  build_id="$(jq -r '.id // empty' <<< "$existing")"
  state="$(jq -r '.state // empty' <<< "$existing")"
  [[ "$build_id" =~ ^[0-9]+$ ]]
  case "$state" in
    succeeded|pending|starting|importing|running)
      echo "Found existing COPR build $build_id ($state); monitoring without resubmission."
      ;;
    failed|canceled|cancelled|skipped)
      echo "::error::Existing COPR build $build_id ended as $state. Refusing to resubmit the same SRPM; increment RPM Release before a new attempt."
      exit 1
      ;;
    *)
      echo "::error::Existing COPR build $build_id has unknown state '$state'; failing closed."
      exit 1
      ;;
  esac
else
  mapfile -t srpms < <(find /dist -maxdepth 1 -type f -name '*.src.rpm')
  [[ "${#srpms[@]}" -eq 1 ]]

  submit_log="$(mktemp)"
  build_args=()
  for chroot in "${expected_chroots[@]}"; do
    build_args+=(--chroot "$chroot")
  done
  if ! copr-cli build --nowait "${build_args[@]}" \
    "$project" "${srpms[0]}" 2>&1 | tee "$submit_log"; then
    rm -f "$submit_log"
    echo "::error::COPR submission failed."
    exit 1
  fi

  build_id="$(sed -nE 's/.*Created builds: ([0-9]+).*/\1/p' "$submit_log" | tail -n1)"
  rm -f "$submit_log"
  if [[ ! "$build_id" =~ ^[0-9]+$ ]]; then
    echo "::error::Could not determine COPR build ID. Submission state is unresolved; refusing to retry."
    exit 1
  fi
fi

echo "COPR build: https://copr.fedorainfracloud.org/coprs/build/$build_id"
consecutive_api_errors=0

for ((attempt = 1; attempt <= 600; attempt++)); do
  if (( attempt == 1 || attempt % 10 == 0 )); then
    echo "Waiting for COPR build $build_id (poll $attempt/600)."
  fi
  if response="$(curl --fail --silent --show-error \
    "$api/build-chroot/list/?build_id=$build_id" 2>/dev/null)"; then
    consecutive_api_errors=0
  else
    consecutive_api_errors=$((consecutive_api_errors + 1))
    echo "COPR API query failed ($consecutive_api_errors/5); build remains unresolved."
    if (( consecutive_api_errors >= 5 )); then
      echo "::error::Unable to query COPR reliably; failing closed."
      exit 1
    fi
    sleep 30
    continue
  fi

  chroots_json="$(jq -ce '
    if type == "array" then .
    elif (.build_chroots | type) == "array" then .build_chroots
    else error("missing build_chroots array")
    end
  ' <<< "$response")" || {
    echo "::error::Unexpected COPR build-chroot API response:"
    jq . <<< "$response" || true
    exit 1
  }

  echo "COPR build $build_id: observed $(jq 'length' <<< "$chroots_json") chroot result(s)."
  all_expected=true
  all_terminal=true
  all_succeeded=true

  for chroot in "${expected_chroots[@]}"; do
    item="$(jq -c --arg chroot "$chroot" '
      .[] | select((.chroot // .chrootname // "") == $chroot)
    ' <<< "$chroots_json" | tail -n1)"
    if [[ -z "$item" ]]; then
      all_expected=false
      all_terminal=false
      echo "  $chroot: waiting for COPR task creation"
      continue
    fi

    state="$(jq -r '.state // "unknown"' <<< "$item")"
    echo "  $chroot: $state"
    case "$state" in
      succeeded|failed|canceled|cancelled|skipped) ;;
      *) all_terminal=false ;;
    esac
    [[ "$state" == succeeded ]] || all_succeeded=false
  done

  if [[ "$all_expected" == true && "$all_terminal" == true ]]; then
    if [[ "$all_succeeded" == true ]]; then
      echo "All requested COPR chroots succeeded."
      download_root="$(mktemp -d)"
      trap 'rm -rf "$download_root"' EXIT
      for chroot in "${expected_chroots[@]}"; do
        fedora_version="${chroot#fedora-}"
        fedora_version="${fedora_version%%-*}"
        destination="$download_root/$chroot"
        install -d "$destination"
        echo "Verifying published RPM for $chroot."
        if ! copr-cli download-build "$build_id" --chroot "$chroot" --rpms --dest "$destination"; then
          echo "::error::Could not download COPR RPM results for $chroot."
          exit 1
        fi
        mapfile -t published_rpms < <(
          find "$destination" -type f -name 'claude-desktop-manager-*.rpm'
        )
        if [[ "${#published_rpms[@]}" -ne 1 ]]; then
          echo "::error::Expected exactly one downloadable claude-desktop-manager RPM for $chroot; found ${#published_rpms[@]}."
          exit 1
        fi
        if ! metadata="$(rpm -qp --qf '%{NAME}|%{VERSION}|%{RELEASE}|%{ARCH}' "${published_rpms[0]}")"; then
          echo "::error::RPM metadata query failed for the downloaded $chroot artifact."
          exit 1
        fi
        expected_release="${PACKAGE_RELEASE}.fc${fedora_version}"
        expected_metadata="claude-desktop-manager|${PACKAGE_VERSION}|${expected_release}|noarch"
        if [[ "$metadata" != "$expected_metadata" ]]; then
          echo "::error::Unexpected RPM metadata for $chroot: $metadata (expected $expected_metadata)."
          exit 1
        fi
        echo "Verified downloadable RPM: $chroot ($metadata)"
      done
      echo "All four COPR chroots built and published the expected downloadable RPM."
      exit 0
    fi

    echo "::error::At least one COPR chroot did not succeed:"
    for chroot in "${expected_chroots[@]}"; do
      item="$(jq -c --arg chroot "$chroot" '
        .[] | select((.chroot // .chrootname // "") == $chroot)
      ' <<< "$chroots_json" | tail -n1)"
      state="$(jq -r '.state // "unknown"' <<< "$item")"
      log_url="$(jq -r '.url_build_log // .url_backend_log // empty' <<< "$item")"
      echo "  $chroot: $state ${log_url}"
    done
    exit 1
  fi

  sleep 30
done

echo "::error::Timed out waiting for COPR build $build_id to reach terminal states."
exit 1
