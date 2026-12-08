#!/usr/bin/env python3
"""A/B probe for iOSWorld's page-source fetch: same screen, several WDA settings, latency + @eN parity.

For each screen spec (`app` or `app:tapId1,tapId2`) it brings the app up, taps the given accessibility ids, then
fetches the tree exactly like iOSWorld's observe() does (`mobile: source`, xml, excludedAttributes=traits) once per
settings variant, in the order baseline, variants..., baseline (the second baseline catches screen drift).
Per fetch it records latency, XML size, node count, `visible="false"` count and the phoneref @eN snapshot
(ref count + sha1 of the rendered text), so a variant is only parity-safe if its sha equals the baseline's.

Sessions are opened with iOSWorld's own `appium_agent.connect_driver` (same capabilities as the benchmark).
Run with iOSWorld's venv python and PYTHONPATH=<this repo>. Writes JSON to --out and a table to stdout.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeout
from pathlib import Path
from typing import Any

# Settings each variant applies on top of the baseline. Baseline values are WDA's defaults, set explicitly so a
# variant never leaks into the next fetch.
BASELINE: dict[str, Any] = {"enforceCustomSnapshots": False}
VARIANTS: dict[str, dict[str, Any]] = {
    "custom_snapshots": {"enforceCustomSnapshots": True},
}
IOSWORLD_SOURCE_ARGS = {"format": "xml", "excludedAttributes": "traits"}  # appium_agent.observe(xml_agent=True)


def parse_screen_spec(spec: str) -> tuple[str, list[str]]:
    """'cityride:clock.arrow.circlepath,foo' -> ('cityride', ['clock.arrow.circlepath', 'foo'])."""
    app, _, taps = spec.strip().partition(":")
    if not app:
        raise ValueError(f"empty app in screen spec {spec!r}")
    return app.strip(), [t.strip() for t in taps.split(",") if t.strip()]


def tree_stats(xml_text: str) -> dict[str, Any]:
    """Size/visibility counts plus the phoneref @eN rendering (what the compact agent actually sees)."""
    from phoneref.iosworld_adapter import build_screen

    root = ET.fromstring(xml_text)
    nodes = list(root.iter())
    screen = build_screen(xml_text)
    return {
        "bytes": len(xml_text.encode("utf-8")),
        "nodes": len(nodes),
        "invisible": sum(1 for n in nodes if n.get("visible") == "false"),
        "refs": len(screen.snapshot.refs),
        "snapshot_sha1": hashlib.sha1(screen.text.encode("utf-8")).hexdigest()[:12],
        "app": screen.app_name,
    }


def variant_plan(names: list[str]) -> list[str]:
    return ["baseline", *names, "baseline"]


def settings_for(name: str) -> dict[str, Any]:
    return dict(BASELINE) if name == "baseline" else {**BASELINE, **VARIANTS[name]}


def summarize(rows: list[dict[str, Any]]) -> list[str]:
    """Markdown table + a parity verdict per (screen, variant) against that screen's first baseline."""
    out = ["| screen | variant | ms | nodes | invisible | @eN | sha | parity |", "|---|---|---|---|---|---|---|---|"]
    base: dict[str, str] = {}
    for r in rows:
        if r.get("error"):
            out.append(f"| {r['screen']} | {r['variant']} | {r.get('ms', '')} | | | | | error: {r['error'][:60]} |")
            continue
        base.setdefault(r["screen"], r["snapshot_sha1"])
        same = "same" if r["snapshot_sha1"] == base[r["screen"]] else "DIFF"
        out.append(f"| {r['screen']} | {r['variant']} | {r['ms']} | {r['nodes']} | {r['invisible']} | {r['refs']} "
                   f"| {r['snapshot_sha1']} | {same} |")
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--iosworld-root", required=True)
    ap.add_argument("--udid", required=True)
    ap.add_argument("--device-name", default="iPhone 17 Pro")
    ap.add_argument("--platform-version", default="")
    ap.add_argument("--appium-url", default="http://127.0.0.1:4723")
    ap.add_argument("--screens", required=True, help="';'-separated specs: app[:tapId,tapId]")
    ap.add_argument("--variants", default=",".join(VARIANTS), help=f"comma list from {sorted(VARIANTS)}")
    ap.add_argument("--fetch-timeout", type=float, default=150.0)
    ap.add_argument("--out", required=True)
    ns = ap.parse_args()

    names = [v.strip() for v in ns.variants.split(",") if v.strip()]
    unknown = [v for v in names if v not in VARIANTS]
    if unknown:
        raise SystemExit(f"unknown variants {unknown}; known: {sorted(VARIANTS)}")
    specs = [parse_screen_spec(s) for s in ns.screens.split(";") if s.strip()]

    sys.path.insert(0, str(Path(ns.iosworld_root).resolve() / "scripts"))
    import appium_agent  # type: ignore[import-not-found]
    from phoneref.iosworld_adapter import resolve_app_bundle

    manifest_path = Path(ns.iosworld_root) / "iphone" / "bootstrap" / ".app_manifest.json"
    manifest = json.loads(manifest_path.read_text()) if manifest_path.is_file() else None

    def connect():
        return appium_agent.connect_driver(ns.appium_url, ns.udid, ns.platform_version or None, ns.device_name)

    driver = connect()
    rows: list[dict[str, Any]] = []
    try:
        for app, taps in specs:
            label = app + (":" + ",".join(taps) if taps else "")
            bundle = resolve_app_bundle(app, manifest)
            try:
                driver.execute_script("mobile: launchApp", {"bundleId": bundle})
                time.sleep(2.0)
                for tid in taps:
                    driver.find_element("accessibility id", tid).click()
                    time.sleep(1.5)
            except Exception as exc:  # noqa: BLE001
                rows.append({"screen": label, "variant": "setup", "error": f"{type(exc).__name__}: {exc}"[:300]})
                continue
            for name in variant_plan(names):
                row: dict[str, Any] = {"screen": label, "variant": name, "settings": settings_for(name)}
                pool = ThreadPoolExecutor(1)
                try:
                    driver.update_settings(settings_for(name))
                    t0 = time.time()
                    fut = pool.submit(driver.execute_script, "mobile: source", dict(IOSWORLD_SOURCE_ARGS))
                    xml_text = fut.result(timeout=ns.fetch_timeout)
                    row["ms"] = int((time.time() - t0) * 1000)
                    row.update(tree_stats(xml_text))
                    pool.shutdown(wait=False)
                except FuturesTimeout:
                    row.update(ms=int(ns.fetch_timeout * 1000), error=f"timed out after {ns.fetch_timeout}s")
                    pool.shutdown(wait=False, cancel_futures=True)
                    appium_agent._quit_driver_with_timeout(driver)
                    driver = connect()
                except Exception as exc:  # noqa: BLE001
                    row["error"] = f"{type(exc).__name__}: {exc}"[:300]
                    pool.shutdown(wait=False)
                rows.append(row)
                print(json.dumps(row), flush=True)
    finally:
        try:
            driver.update_settings(dict(BASELINE))
        except Exception:  # noqa: BLE001
            pass
        appium_agent._quit_driver_with_timeout(driver)
        Path(ns.out).write_text(json.dumps(rows, indent=2), encoding="utf-8")
    print("\n".join(summarize(rows)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
