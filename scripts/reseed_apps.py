#!/usr/bin/env python3
"""Targeted iOSWorld app reset, run with iOSWorld's venv python (imports its `appium_agent`).

  seed-all    wipe + reseed every manifest app once (shard start) and write the baseline state file
  after-task  reset + reseed only the apps the finished task changed (see phoneref/iosworld_reset.py)

Exit 0 on success, 1 when a reset/reseed fails (run_shard falls back to a full seed-all, then stops the shard).
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from phoneref import iosworld_reset as R  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("cmd", choices=("seed-all", "after-task"))
    p.add_argument("--iosworld-root", required=True)
    p.add_argument("--udid", required=True)
    p.add_argument("--manifest", default=None, help="default: <root>/iphone/bootstrap/.app_manifest.json")
    p.add_argument("--state", required=True, help="baseline state JSON (written by seed-all, updated by after-task)")
    p.add_argument("--task-json", default=None, help="after-task: the finished task's one-task tasks file")
    p.add_argument("--report", default=None, help="write the JSON report here too")
    p.add_argument("--batch-size", type=int, default=5)
    ns = p.parse_args(argv)

    root = Path(ns.iosworld_root).resolve()
    manifest = json.loads(Path(ns.manifest or root / "iphone" / "bootstrap" / ".app_manifest.json").read_text("utf-8"))
    apps = sorted(manifest)
    t0 = time.time()
    state_path = Path(ns.state)
    try:
        prior = R.ResetState.from_json(state_path.read_text("utf-8")) if state_path.is_file() else R.ResetState()
        ops = R.IOSWorldOps(str(root), ns.udid, manifest, batch_size=ns.batch_size, containers=prior.containers)
        ops.prefetch_containers(apps)
        if ns.cmd == "seed-all":
            state = R.seed_all(ops, apps)
            report = {"cmd": "seed-all", "apps": apps}
        else:
            state = R.ResetState.from_json(state_path.read_text("utf-8"))
            task: dict = {}
            if ns.task_json:
                data = json.loads(Path(ns.task_json).read_text("utf-8"))
                task = data[0] if isinstance(data, list) and data else (data if isinstance(data, dict) else {})
            report = {"cmd": "after-task", **R.reset_after_task(ops, state, apps, task)}
        state.containers = dict(ops.containers)
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(state.to_json(), encoding="utf-8")
    except Exception as exc:  # noqa: BLE001
        print(f"reseed_apps {ns.cmd} FAILED: {exc}", flush=True)
        return 1
    report["seconds"] = round(time.time() - t0, 1)
    print("reseed_report " + json.dumps(report), flush=True)
    if ns.report:
        Path(ns.report).write_text(json.dumps(report, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
