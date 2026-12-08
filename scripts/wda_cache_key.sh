#!/usr/bin/env bash
# usage: wda_cache_key.sh <iosworld-root> <iosworld-sha> [suffix]
# Prints the Actions cache key for the prebuilt WebDriverAgent DerivedData. Shared by build-wda and iosworld-eval so the
# two always agree: pinned iOSWorld commit + Xcode version/build + installed xcuitest driver + its WDA version.
set -euo pipefail
ROOT="$1"; SHA="$2"; SUFFIX="${3:-}"
DRV="$ROOT/node_modules/appium-xcuitest-driver"
WDA="$DRV/node_modules/appium-webdriveragent"
[ -f "$DRV/package.json" ] || { echo "error: xcuitest driver not found under $ROOT/node_modules (run iosworld/scripts/setup_env.sh)" >&2; exit 1; }
ver() { sed -n 's/.*"version": *"\([^"]*\)".*/\1/p' "$1" | head -1; }
xcode="$(xcodebuild -version | tr '\n' ' ' | tr -c 'A-Za-z0-9.\n' '-' | sed 's/--*/-/g; s/^-//; s/-$//')"
key="wda-v1-${SHA:0:12}-${xcode}-xcuitest$(ver "$DRV/package.json")-wda$(ver "$WDA/package.json")"
[ -n "$SUFFIX" ] && key="$key-$SUFFIX"
echo "$key"
