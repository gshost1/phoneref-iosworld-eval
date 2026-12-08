#!/usr/bin/env python3
"""Run iOSWorld's bootstrap_ios_apps.sh and retry apps that failed to build (xcodebuild flakes happen).

Pass 1: the stock script on all apps. Pass 2 (only if some failed): the same script with `--repos <failed only>
--no-clear-simulator`, then the two `.app_manifest.json` files are merged (the script rewrites it each run).
Prints a final stock-format line `Success: N | Failed: M | Skipped: 0 | Total: T` and exits non-zero if M > 0.
Everything after `--` is passed through to the script (device / os flags).
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

FAILED_RE = re.compile(r"Failed to build/install (\S+?);")
SUMMARY_RE = re.compile(r"Success: (\d+) \| Failed: (\d+) \| Skipped: (\d+) \| Total: (\d+)")


def run(cmd: list[str], log: Path, cwd: Path) -> tuple[int, str]:
    text: list[str] = []
    with log.open("a", encoding="utf-8") as f, subprocess.Popen(
        cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace"
    ) as p:
        assert p.stdout is not None
        for line in p.stdout:
            sys.stdout.write(line)
            f.write(line)
            text.append(line)
        rc = p.wait()
    return rc, "".join(text)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--iosworld-root", required=True)
    ap.add_argument("--log", required=True)
    ap.add_argument("extra", nargs=argparse.REMAINDER)
    ns = ap.parse_args()
    extra = [a for a in ns.extra if a != "--"]
    root = Path(ns.iosworld_root).resolve()
    boot = root / "iphone" / "bootstrap"
    script = str(boot / "bootstrap_ios_apps.sh")
    log = Path(ns.log)

    rc, out = run([script, *extra], log, root)
    m = SUMMARY_RE.findall(out)
    ok, failed, skipped, total = (int(x) for x in m[-1]) if m else (0, -1, 0, 0)
    failed_apps = sorted(set(FAILED_RE.findall(out)))
    print(f"\n[bootstrap_apps] pass 1: ok={ok} failed={failed} apps={failed_apps} rc={rc}", flush=True)

    if failed_apps:
        manifest = boot / ".app_manifest.json"
        first = json.loads(manifest.read_text(encoding="utf-8")) if manifest.exists() else {}
        src_list = boot / "repos.txt"
        if "--repos" in extra and extra.index("--repos") + 1 < len(extra):
            src_list = Path(extra[extra.index("--repos") + 1])  # keeps per-app build_args of the caller's list
        repos = [ln for ln in src_list.read_text(encoding="utf-8").splitlines()
                 if ln.split("|", 1)[0].strip() in failed_apps]
        retry_list = boot / "repos.retry.txt"
        retry_list.write_text("\n".join(repos) + "\n", encoding="utf-8")
        # A transient swift-driver failure can leave a half-written DerivedData dir behind: rebuild from scratch.
        for app in failed_apps:
            shutil.rmtree(boot / ".derived_data" / app.replace(" ", "_").replace("/", "_"), ignore_errors=True)
        passthrough, skip = [], False
        for a in extra:  # drop a caller-supplied `--repos <file>`: the retry list must win
            if skip:
                skip = False
            elif a == "--repos":
                skip = True
            else:
                passthrough.append(a)
        rc2, out2 = run([script, "--repos", str(retry_list), "--no-clear-simulator", *passthrough], log, root)
        second = json.loads(manifest.read_text(encoding="utf-8")) if manifest.exists() else {}
        manifest.write_text(json.dumps({**first, **second}, indent=2), encoding="utf-8")
        still = sorted(set(FAILED_RE.findall(out2)))
        ok = total - len(still) if total else ok
        failed = len(still)
        print(f"[bootstrap_apps] pass 2 (retry {failed_apps}): still failing={still} rc={rc2}; "
              f"manifest merged ({len(first)}+{len(second)} -> {len({**first, **second})})", flush=True)

    final = f"Success: {ok} | Failed: {failed} | Skipped: {skipped} | Total: {total}"
    print(final, flush=True)
    with log.open("a", encoding="utf-8") as f:
        f.write(f"[bootstrap_apps] FINAL {final}\n")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
