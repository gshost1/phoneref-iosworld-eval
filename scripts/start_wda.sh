#!/usr/bin/env bash
# usage: start_wda.sh <iosworld-root> <derived-data-dir> <udid> <log-file> [timeout-seconds]
# Starts the PREBUILT WebDriverAgent (xcodebuild test-without-building, no compile) as a background process on :8100
# and waits until it answers /status. Appium then attaches with `webDriverAgentUrl`, so it never builds, launches or
# kills WDA: task sessions attach in milliseconds and the simulator is never restarted for WDA.
set -euo pipefail
ROOT="$(cd "$1" && pwd)"; DD="$2"; UDID="$3"; LOG="$4"; WAIT="${5:-240}"
PROJ="$ROOT/node_modules/appium-xcuitest-driver/node_modules/appium-webdriveragent/WebDriverAgent.xcodeproj"
[ -d "$PROJ" ] || { echo "error: $PROJ not found"; exit 1; }
ls -d "$DD"/Build/Products/*-iphonesimulator/WebDriverAgentRunner-Runner.app >/dev/null 2>&1 \
  || { echo "error: no prebuilt WebDriverAgentRunner-Runner.app under $DD (run the build-wda workflow)"; exit 1; }
SDK="$(xcrun --sdk iphonesimulator --show-sdk-version)"
t0=$(date +%s)
nohup xcodebuild test-without-building -project "$PROJ" -scheme WebDriverAgentRunner -derivedDataPath "$DD" \
  -destination "id=$UDID" IPHONEOS_DEPLOYMENT_TARGET="$SDK" GCC_TREAT_WARNINGS_AS_ERRORS=0 \
  COMPILER_INDEX_STORE_ENABLE=NO > "$LOG" 2>&1 &
pid=$!
echo "xcodebuild test-without-building pid=$pid (log: $LOG)"
while true; do
  if curl -fsS --max-time 3 http://127.0.0.1:8100/status 2>/dev/null | grep -q '"value"'; then
    echo "WDA answering on :8100 after $(( $(date +%s) - t0 ))s"; exit 0
  fi
  if ! kill -0 "$pid" 2>/dev/null; then echo "error: xcodebuild exited before WDA came up"; tail -n 40 "$LOG"; exit 1; fi
  if [ $(( $(date +%s) - t0 )) -ge "$WAIT" ]; then echo "error: WDA not up after ${WAIT}s"; tail -n 40 "$LOG"; exit 1; fi
  sleep 2
done
