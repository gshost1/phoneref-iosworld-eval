#!/usr/bin/env bash
# Build one shard of iOSWorld's SwiftUI apps with the STOCK bootstrap script, without touching a simulator.
#
# usage: build_shard.sh <iosworld-root> <comma-separated app names> <out-dir> <shard-id>
# Stock bootstrap_ios_apps.sh also boots/erases a simulator, grants permissions and brew-installs applesimutils.
# None of that is needed to *build*, so a PATH shim turns every `xcrun simctl <mutating cmd>`, applesimutils and
# osascript into a no-op while real xcodebuild/xcrun/swiftc run untouched. Failed apps are retried once (bootstrap_apps.py).
set -euo pipefail

ROOT="$(cd "$1" && pwd)"; APPS="$2"; OUT="$3"; SHARD="$4"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BOOT="$ROOT/iphone/bootstrap"
mkdir -p "$OUT"; OUT="$(cd "$OUT" && pwd)"

SHIM="$(mktemp -d)"
cat > "$SHIM/xcrun" <<'SH'
#!/bin/bash
if [ "${1:-}" = simctl ]; then
  case "${2:-}" in
    list|help|--help) exec /usr/bin/xcrun "$@" ;;
    *) echo "[shim] skipped: xcrun $*" >&2; exit 0 ;;
  esac
fi
exec /usr/bin/xcrun "$@"
SH
printf '#!/bin/bash\nexit 0\n' > "$SHIM/applesimutils"
printf '#!/bin/bash\nexit 0\n' > "$SHIM/osascript"
chmod +x "$SHIM"/*

# Subset of repos.txt for this shard (original order kept).
# APP_BUILD_ARGS (optional env, JSON object): extra xcodebuild settings per app, e.g. {"quickchat": "SWIFT_USE_INTEGRATED_DRIVER=NO"}.
python3 - "$BOOT/repos.txt" "$BOOT/repos.shard.txt" "$APPS" "${APP_BUILD_ARGS:-}" <<'PY'
import json, sys
src, dst, apps = sys.argv[1], sys.argv[2], {a for a in sys.argv[3].split(",") if a}
extra = json.loads(sys.argv[4]) if sys.argv[4].strip() else {}
keep = []
for l in open(src, encoding="utf-8").read().splitlines():
    name = l.split("|", 1)[0].strip()
    if name in apps:
        keep.append(f"{l} | build_args={extra[name]}" if name in extra else l)
found = {l.split("|", 1)[0].strip() for l in keep}
if found != apps:
    raise SystemExit(f"error: apps not in repos.txt: {sorted(apps - found)}")
open(dst, "w", encoding="utf-8").write("\n".join(keep) + "\n")
print(f"shard repos: {sorted(found)}")
PY

# quickchat: its seedAppData() holds one ~2,150-line `chats = [...]` literal that swift-frontend cannot type-check in
# 7 GB (SIGKILL). Rewrite it as 36 `chats.append(...)` statements (same data) right before building.
case ",$APPS," in
  *,quickchat,*) python3 "$HERE/patch_quickchat_seed.py" "$ROOT" ;;
esac

T0=$(date +%s)
export HEADLESS_DEDICATED_SIMULATOR=true
# Memory sampler: swift-frontend gets SIGKILLed on the 7 GB runner for huge SwiftUI files; keep evidence.
{ sysctl hw.memsize hw.ncpu; df -h / | tail -1; } > "$OUT/mem.log" 2>&1 || true
( while true; do { date +%T; vm_stat | sed -n '2,4p;7p'; sysctl -n vm.swapusage; ps -axo rss=,vsz=,etime=,comm= | sort -rn | head -3 | cut -c1-150; echo; } >> "$OUT/mem.log" 2>&1; sleep 2; done ) &
SAMPLER=$!
trap 'kill $SAMPLER 2>/dev/null || true' EXIT
set +e
PATH="$SHIM:$PATH" python3 "$HERE/bootstrap_apps.py" --iosworld-root "$ROOT" --log "$OUT/build.log" -- \
  --repos "$BOOT/repos.shard.txt" --no-open-simulator --no-env-file > /dev/null
RC=$?
set -e
echo "build_seconds=$(( $(date +%s) - T0 )) rc=$RC" | tee "$OUT/timings.txt"
grep -E "Success: [0-9]+ \| Failed: [0-9]+" "$OUT/build.log" | tail -1 | tee "$OUT/build_summary.txt" || true
[ "$RC" -eq 0 ] || { echo "::error::shard $SHARD: build failed after retry (rc=$RC)"; exit 1; }

PACK="$OUT/pack"
python3 "$HERE/prebuilt_apps.py" pack-shard --boot-dir "$BOOT" --out "$PACK" --shard "$SHARD"
tar -C "$PACK" -czf "$OUT/apps-shard$SHARD.tar.gz" .
ls -l "$OUT/apps-shard$SHARD.tar.gz"
du -sh "$PACK"/apps/* | tee "$OUT/sizes.txt"
