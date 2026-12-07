#!/usr/bin/env python3
"""Pick (or create) an iPhone simulator on the newest installed iOS 26.x runtime and print `KEY=value` lines.

Prefers "iPhone 17 Pro"; if that device type exists but no such device does, creates it; otherwise falls back to
any available iPhone on the runtime. Prints SIM_UDID, SIM_DEVICE_NAME, SIM_OS (e.g. 26.2). macOS only.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys

WANT = "iPhone 17 Pro"
WANT_TYPE = "com.apple.CoreSimulator.SimDeviceType.iPhone-17-Pro"
MAJOR = 26


def simctl(*args: str) -> str:
    return subprocess.run(["xcrun", "simctl", *args], capture_output=True, text=True, check=True).stdout


def version_of(runtime_id: str) -> tuple[int, ...] | None:
    m = re.search(r"iOS-([0-9-]+)$", runtime_id)
    return tuple(int(p) for p in m.group(1).split("-")) if m else None


def main() -> int:
    devices = json.loads(simctl("list", "devices", "available", "-j"))["devices"]
    runtimes = sorted(
        ((version_of(r), r) for r in devices if version_of(r) and version_of(r)[0] == MAJOR), reverse=True
    )
    if not runtimes:
        print(f"error: no iOS {MAJOR}.x simulator runtime installed", file=sys.stderr)
        print(simctl("list", "runtimes"), file=sys.stderr)
        return 1
    ver, runtime = runtimes[0]
    pool = [d for d in devices[runtime] if d.get("isAvailable", True)]
    pick = next((d for d in pool if d["name"] == WANT), None)
    if pick is None:
        try:
            udid = simctl("create", WANT, WANT_TYPE, runtime).strip()
            pick = {"udid": udid, "name": WANT}
        except subprocess.CalledProcessError as exc:
            print(f"warn: could not create {WANT}: {exc.stderr.strip()}", file=sys.stderr)
            pick = next((d for d in pool if d["name"].startswith("iPhone")), None)
    if pick is None:
        print("error: no iPhone simulator available", file=sys.stderr)
        return 1
    print(f"SIM_UDID={pick['udid']}")
    print(f"SIM_DEVICE_NAME={pick['name']}")
    print(f"SIM_OS={'.'.join(str(p) for p in ver)}")
    print(f"SIM_RUNTIME={runtime}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
