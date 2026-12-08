#!/usr/bin/env python3
"""Pre-build / pre-launch WebDriverAgent once, with a long launch timeout, then quit the session.

iOSWorld's appium_agent connects with Appium's default 60 s WDA launch timeout, which a cold hosted runner exceeds
(WDA is compiled by xcodebuild on first use). One warm-up session with a generous `wdaLaunchTimeout` leaves the
products in DerivedData, so the real sessions start fast. Run with iOSWorld's venv python (has the Appium client).
"""

from __future__ import annotations

import argparse
import sys
import time


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--udid", required=True)
    ap.add_argument("--device-name", default="iPhone 17 Pro")
    ap.add_argument("--platform-version", default="")
    ap.add_argument("--appium-url", default="http://127.0.0.1:4723")
    ap.add_argument("--launch-timeout-ms", type=int, default=900_000)
    ap.add_argument("--attempts", type=int, default=2)
    ns = ap.parse_args()

    from appium import webdriver  # type: ignore[import-not-found]
    from appium.options.ios import XCUITestOptions  # type: ignore[import-not-found]

    for attempt in range(1, ns.attempts + 1):
        opts = XCUITestOptions()
        opts.platform_name = "iOS"
        opts.set_capability("appium:udid", ns.udid)
        opts.set_capability("appium:deviceName", ns.device_name)
        if ns.platform_version:
            opts.set_capability("appium:platformVersion", ns.platform_version)
        opts.set_capability("appium:wdaLaunchTimeout", ns.launch_timeout_ms)
        opts.set_capability("appium:wdaConnectionTimeout", ns.launch_timeout_ms)
        opts.set_capability("appium:showXcodeLog", True)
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
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
