#!/usr/bin/env bash
# usage: build_wda.sh <iosworld-root> <derived-data-dir>
# Builds Appium's bundled WebDriverAgentRunner once (no simulator needed) so eval runs can use `usePrebuiltWDA`.
set -euo pipefail
ROOT="$(cd "$1" && pwd)"; DD="$2"
PROJ="$ROOT/node_modules/appium-xcuitest-driver/node_modules/appium-webdriveragent/WebDriverAgent.xcodeproj"
[ -d "$PROJ" ] || { echo "error: $PROJ not found"; exit 1; }
SDK="$(xcrun --sdk iphonesimulator --show-sdk-version)"
echo "building WDA: sdk=$SDK project=$PROJ derivedData=$DD"
mkdir -p "$DD"
xcodebuild build-for-testing -project "$PROJ" -scheme WebDriverAgentRunner \
  -destination 'generic/platform=iOS Simulator' -derivedDataPath "$DD" \
  IPHONEOS_DEPLOYMENT_TARGET="$SDK" ARCHS=arm64 ONLY_ACTIVE_ARCH=NO GCC_TREAT_WARNINGS_AS_ERRORS=0 \
  COMPILER_INDEX_STORE_ENABLE=NO
app="$(ls -d "$DD"/Build/Products/*-iphonesimulator/WebDriverAgentRunner-Runner.app 2>/dev/null | head -1)"
[ -n "$app" ] || { echo "error: no WebDriverAgentRunner-Runner.app produced"; find "$DD/Build/Products" -maxdepth 2; exit 1; }
ls "$DD"/Build/Products/*.xctestrun >/dev/null 2>&1 || { echo "error: no .xctestrun produced"; exit 1; }
echo "ok: $app"; du -sh "$DD"
