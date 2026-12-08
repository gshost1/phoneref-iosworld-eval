#!/usr/bin/env python3
"""Start WebDriverAgent once (from a prebuilt DerivedData when given) and leave it running on port 8100.

Why: iOSWorld's appium_agent connects with Appium's default 60 s WDA launch timeout and, without a prebuilt WDA, Appium
runs `xcodebuild build-for-testing` from scratch (17 min on a hosted runner). Here ONE warm-up session starts WDA with a
generous launch timeout; with `--derived-data` it uses `usePrebuiltWDA` (no build at all). `useNewWDA=false` means that
quitting the session does NOT stop WDA, so appium_agent's later sessions log "Will reuse previously cached WDA instance
at http://127.0.0.1:8100" and attach in ~100 ms. We check that WDA is still answering after the session is closed.
Run with iOSWorld's venv python (has the Appium client).
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import sys
import time
import urllib.request

WDA_PORT = 8100


def prebuilt_runner_app(derived_data: str) -> str | None:
    """Path of the prebuilt WebDriverAgentRunner-Runner.app inside a DerivedData dir, or None."""
    hits = sorted(glob.glob(os.path.join(derived_data, "Build", "Products", "*-iphonesimulator",
                                         "WebDriverAgentRunner-Runner.app")))
    return hits[0] if hits else None


def wda_alive(port: int = WDA_PORT, timeout: float = 5.0) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/status", timeout=timeout) as r:  # noqa: S310
            return r.status == 200 and "value" in json.loads(r.read().decode("utf-8", "replace"))
    except (OSError, ValueError):
        return False


def build_caps(ns: argparse.Namespace) -> dict:
    caps = {
        "platformName": "iOS", "appium:automationName": "XCUITest", "appium:udid": ns.udid,
        "appium:deviceName": ns.device_name, "appium:wdaLaunchTimeout": ns.launch_timeout_ms,
        "appium:wdaConnectionTimeout": ns.launch_timeout_ms, "appium:showXcodeLog": True,
        "appium:useNewWDA": False,  # session delete must leave WDA running for the real task sessions
        "appium:newCommandTimeout": 300,
    }
    if ns.platform_version:
        caps["appium:platformVersion"] = ns.platform_version
    if ns.wda_url:  # WDA is already running (start_wda.sh): Appium only attaches, it never builds/launches/kills it
        caps["appium:webDriverAgentUrl"] = ns.wda_url
        caps["appium:isHeadless"] = True  # else Appium reboots the simulator "with its window visible" (~110 s)
    elif ns.derived_data:
        caps["appium:derivedDataPath"] = ns.derived_data
        caps["appium:usePrebuiltWDA"] = True
    return caps


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--udid", required=True)
    ap.add_argument("--device-name", default="iPhone 17 Pro")
    ap.add_argument("--platform-version", default="")
    ap.add_argument("--appium-url", default="http://127.0.0.1:4723")
    ap.add_argument("--launch-timeout-ms", type=int, default=900_000, help="use ~180000 with --derived-data")
    ap.add_argument("--attempts", type=int, default=2)
    ap.add_argument("--derived-data", default="", help="prebuilt WDA DerivedData dir (build-wda workflow cache)")
    ap.add_argument("--wda-url", default="", help="attach to an already-running WDA (e.g. http://127.0.0.1:8100)")
    ap.add_argument("--require-alive", action="store_true", help="fail if WDA is not left running on :8100")
    ns = ap.parse_args()

    if ns.derived_data and not ns.wda_url:
        app = prebuilt_runner_app(ns.derived_data)
        if not app:  # fail in seconds instead of silently compiling WDA for 17 minutes
            print(f"warm_wda: no prebuilt WebDriverAgentRunner-Runner.app under {ns.derived_data}/Build/Products "
                  "(run the build-wda workflow)", flush=True)
            return 3
        print(f"warm_wda: using prebuilt WDA {app}", flush=True)

    from appium import webdriver  # type: ignore[import-not-found]
    from appium.options.common import AppiumOptions  # type: ignore[import-not-found]

    for attempt in range(1, ns.attempts + 1):
        opts = AppiumOptions().load_capabilities(build_caps(ns))
        t0 = time.time()
        try:
            driver = webdriver.Remote(ns.appium_url, options=opts)
        except Exception as exc:  # noqa: BLE001
            print(f"warm_wda attempt {attempt}/{ns.attempts} failed after {time.time() - t0:.0f}s: "
                  f"{str(exc)[:400]}", flush=True)
            continue
        print(f"warm_wda attempt {attempt}: session up in {time.time() - t0:.0f}s", flush=True)
        try:
            src = driver.page_source
            print(f"warm_wda: page_source ok ({len(src)} bytes)", flush=True)
        finally:
            driver.quit()
        alive = wda_alive()
        print(f"warm_wda: WDA still answering on :{WDA_PORT} after session close: {alive}", flush=True)
        if ns.require_alive and not alive:
            return 4
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
