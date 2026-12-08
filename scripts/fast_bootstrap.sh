#!/usr/bin/env bash
# Fast replacement for iOSWorld's bootstrap_ios_apps.sh: same simulator preparation, but installs PREBUILT .app bundles.
#
# usage: fast_bootstrap.sh <iosworld-root> <pack-dir> <device-name> <os>
# Re-uses the stock script's own functions (boot_simulator, grant_all_permissions, populate_contacts, ...) by sourcing a
# copy with its final `main "$@"` removed, so permissions / contacts / cloud-off setup stay identical. Only the
# per-app xcodebuild + install + launch loop (and the brew install of applesimutils when it was prebuilt) is replaced.
# Writes <root>/iphone/bootstrap/.app_manifest.json (absolute paths into the pack) and .last_bootstrap_state.env.
set -euo pipefail

ROOT="$(cd "$1" && pwd)"; PACK="$(cd "$2" && pwd)"; DEVICE="${3:-}"; OS="${4:-latest}"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BOOT="$ROOT/iphone/bootstrap"
T0=$(date +%s)

LIB="$BOOT/.fast_bootstrap_lib.sh"
grep -v '^main "\$@"$' "$BOOT/bootstrap_ios_apps.sh" > "$LIB"
if grep -q '^main "\$@"$' "$LIB"; then echo "error: could not strip main from stock script"; exit 1; fi
# shellcheck disable=SC1090
source "$LIB"

SIM_DEVICE_NAME="$DEVICE"; SIM_OS="$OS"
OPEN_SIMULATOR=false
CLEAR_SIMULATOR=false   # fresh runner image: nothing to erase, and skipping it saves a reboot
HEADLESS_DEDICATED_SIMULATOR=true

ensure_brew_path || true
if ! command -v applesimutils >/dev/null 2>&1; then
  log "applesimutils not prebuilt: falling back to brew (slow)"
  brew tap wix/brew 2>/dev/null || true
  brew trust wix/brew 2>/dev/null || true   # newer Homebrew refuses untrusted taps
  ensure_applesimutils || log "WARNING: applesimutils unavailable; notification permissions may be incomplete"
fi

# ContactImporter.app comes prebuilt; make its binary newer than main.swift so populate_contacts does not rebuild it.
mkdir -p "$BOOT/ContactImporter"
rm -rf "$BOOT/ContactImporter/ContactImporter.app"
cp -R "$PACK/ContactImporter/ContactImporter.app" "$BOOT/ContactImporter/ContactImporter.app"
touch "$BOOT/ContactImporter/ContactImporter.app/ContactImporter"

python3 "$HERE/prebuilt_apps.py" resolve --pack "$PACK" --out-manifest "$BOOT/.app_manifest.json"

udid="$(boot_simulator)"
log "Using simulator UDID: $udid"
populate_contacts "$udid"

total=0; ok=0; failed=0
BIDS=()
while IFS=$'\t' read -r name bid app; do
  total=$((total + 1))
  if xcrun simctl install "$udid" "$app"; then ok=$((ok + 1)); BIDS+=("$bid"); log "installed $name ($bid)"
  else failed=$((failed + 1)); log "FAILED to install $name"; fi
done < <(jq -r 'to_entries | sort_by(.key)[] | [.key, .value.bundle_id, .value.app_path] | @tsv' "$BOOT/.app_manifest.json")

log "Granting permissions for custom apps (post-install)..."
for bid in ${BIDS[@]+"${BIDS[@]}"}; do
  xcrun simctl privacy "$udid" grant all "$bid" 2>/dev/null || true
  if command -v applesimutils >/dev/null 2>&1; then
    applesimutils --byId "$udid" --bundle "$bid" --setPermissions "notifications=YES" 2>/dev/null || true
  fi
done
log "Restarting daemons to apply post-install permissions..."
xcrun simctl spawn "$udid" killall -9 tccd 2>/dev/null || true
xcrun simctl spawn "$udid" killall -9 usernoted 2>/dev/null || true
sleep 2
xcrun simctl location "$udid" set -- 37.3349 -122.0090 2>/dev/null || true
sleep 3
write_last_bootstrap_state "$udid"

# Verify every manifest bundle id resolves to an installed app container.
missing=0
for bid in ${BIDS[@]+"${BIDS[@]}"}; do
  xcrun simctl get_app_container "$udid" "$bid" >/dev/null 2>&1 || { log "NOT INSTALLED: $bid"; missing=$((missing + 1)); }
done
log "fast_bootstrap_seconds=$(( $(date +%s) - T0 )) installed=$((ok - missing))/$total"
log "Success: $((ok - missing)) | Failed: $((failed + missing)) | Skipped: 0 | Total: $total"
[ "$failed" -eq 0 ] && [ "$missing" -eq 0 ]
