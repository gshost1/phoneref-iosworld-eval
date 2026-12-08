#!/usr/bin/env python3
"""Run this shard's iOSWorld tasks through `phoneref.iosworld_adapter`, one subprocess per task.

Keeps going when a task errors; writes `<out>/shard_summary.json` (exit code, wall time, step/outcome hints per task).
Secrets are never passed on argv: the adapter only gets the *name* of the env var (`--api-key-env`).
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import shard_tasks  # noqa: E402

FORBIDDEN = ("qwen3.5", "qwen-vl", "qwen2-vl", "qwen2.5-vl", "qwen3-vl")


def check_model_name(name: str) -> None:
    low = name.lower()
    hit = next((t for t in FORBIDDEN if t in low), None)
    if hit:
        raise SystemExit(f"error: model name {name!r} contains {hit!r}; iOSWorld would switch to mobile_use mode. "
                         "Serve it as phoneref-4b / phoneref-inkling / phoneref-mock.")


def task_hints(run_dir: Path) -> dict:
    """Cheap facts from the run dir: trajectory length, final action, state-file count."""
    hints: dict = {"trajectory": False}
    for tj in sorted(run_dir.rglob("trajectory.json"))[:1]:
        try:
            data = json.loads(tj.read_text(encoding="utf-8"))
            steps = data if isinstance(data, list) else data.get("steps") or data.get("trajectory") or []
            hints.update(trajectory=True, trajectory_steps=len(steps) if hasattr(steps, "__len__") else None)
        except (OSError, ValueError):
            hints["trajectory_error"] = True
    hints["ui_xml_files"] = len(list(run_dir.rglob("ui.xml")))
    hints["phoneref_state_files"] = len(list(run_dir.rglob("phoneref_state/*.json")))
    return hints


def reseed_cmd(ns: argparse.Namespace, sub: str, *, state: Path, task_json: Path | None = None,
               report: Path | None = None) -> list[str]:
    """argv for scripts/reseed_apps.py (run with iOSWorld's venv python: it imports appium_agent)."""
    cmd = [ns.python, str(Path(__file__).resolve().parent / "reseed_apps.py"), sub, "--iosworld-root",
           str(Path(ns.iosworld_root).resolve()), "--udid", ns.udid, "--state", str(state),
           "--batch-size", str(ns.reseed_batch_size)]
    if task_json:
        cmd += ["--task-json", str(task_json)]
    if report:
        cmd += ["--report", str(report)]
    return cmd


def run_reseed(ns: argparse.Namespace, sub: str, *, state: Path, log: Path, task_json: Path | None = None,
               report: Path | None = None, timeout: int = 1200) -> tuple[bool, float]:
    """Run one reseed_apps.py step, appending its output to `log`. Returns (ok, seconds)."""
    t0 = time.time()
    with log.open("a", encoding="utf-8") as fh:
        fh.write(f"\n=== {sub} {time.strftime('%H:%M:%S')} ===\n")
        fh.flush()
        try:
            rc = subprocess.run(reseed_cmd(ns, sub, state=state, task_json=task_json, report=report),
                                cwd=Path(ns.iosworld_root).resolve(), stdout=fh, stderr=subprocess.STDOUT,
                                env=os.environ.copy(), timeout=timeout).returncode
        except subprocess.TimeoutExpired:
            rc = 124
    return rc == 0, round(time.time() - t0, 1)


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--iosworld-root", required=True)
    p.add_argument("--python", required=True, help="iOSWorld venv python (has the Appium client)")
    p.add_argument("--out", required=True)
    p.add_argument("--model-label", required=True)
    p.add_argument("--base-url", required=True)
    p.add_argument("--model-name", required=True)
    p.add_argument("--mode", choices=("compact", "native"), default="compact")
    p.add_argument("--max-steps", type=int, default=35)
    p.add_argument("--task-timeout", type=int, default=420)
    p.add_argument("--wall-timeout", type=int, default=900, help="hard per-task subprocess limit (s)")
    p.add_argument("--shard-index", type=int, default=0)
    p.add_argument("--shard-count", type=int, default=1)
    p.add_argument("--task-limit", default="0")
    p.add_argument("--task-ids", default="")
    p.add_argument("--api-key-env", default="")
    p.add_argument("--evaluate", action="store_true")
    p.add_argument("--udid", default=os.environ.get("SIMCTL_UDID", ""),
                   help="simulator UDID (default $SIMCTL_UDID); needed for the targeted reseed")
    p.add_argument("--no-targeted-reseed", action="store_true",
                   help="compact mode: let iOSWorld wipe+reseed all 26 apps before every task (~6.5 min each)")
    p.add_argument("--reseed-batch-size", type=int, default=5, help="apps launched in parallel per reseed batch")
    p.add_argument("--reasoning-effort", default="", help="compact mode: chat_template_kwargs.reasoning_effort")
    p.add_argument("--extra-body", default="", help="compact mode: JSON object merged into each request")
    p.add_argument("--missing-tree", choices=("ask", "wait"), default="ask",
                   help="compact mode: step with no page source -> ask the model (iOSWorld behaviour) or blind wait")
    ns = p.parse_args()

    check_model_name(ns.model_name)
    if ns.extra_body.strip():
        try:
            if not isinstance(json.loads(ns.extra_body), dict):
                raise ValueError("must be a JSON object")
        except ValueError as exc:
            raise SystemExit(f"error: --extra-body: {exc}")
    if ns.mode == "native" and (ns.reasoning_effort or ns.extra_body.strip()):
        raise SystemExit("error: --reasoning-effort/--extra-body only apply to compact mode "
                         "(native mode uses iOSWorld's own model client)")
    root = Path(ns.iosworld_root).resolve()
    out = Path(ns.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    tasks = json.loads((root / "tasks.json").read_text(encoding="utf-8"))
    ids = [i.strip() for i in ns.task_ids.split(",") if i.strip()]
    chosen = shard_tasks.select(tasks, shard_index=ns.shard_index, shard_count=ns.shard_count,
                                task_limit=int(ns.task_limit or 0), task_ids=ids or None)
    print(f"shard {ns.shard_index}/{ns.shard_count}: {len(chosen)} task(s): {chosen}", flush=True)

    # Targeted clean-slate reset (compact mode): seed all apps ONCE, then after each task reset+reseed only the apps
    # that changed (see phoneref/iosworld_reset.py). Native mode keeps iOSWorld's own per-task full reset.
    targeted = ns.mode == "compact" and not ns.no_targeted_reseed
    if targeted and not ns.udid:
        raise SystemExit("error: targeted reseed needs --udid (or $SIMCTL_UDID); pass --no-targeted-reseed to opt out")
    reseed_state, reseed_log = out / "reseed_state.json", out / "reseed.log"
    results = []
    started = time.time()
    aborted = ""
    shard_seed_seconds = 0.0
    if targeted and chosen:
        ok, shard_seed_seconds = run_reseed(ns, "seed-all", state=reseed_state, log=reseed_log)
        print(f"initial seed-all ok={ok} in {shard_seed_seconds}s", flush=True)
        if not ok:
            aborted = "initial seed-all failed"
            chosen = []
    for idx, tid in enumerate(chosen):
        run_dir = out / "runs" / tid
        run_dir.mkdir(parents=True, exist_ok=True)
        cmd = [ns.python, "-m", "phoneref.iosworld_adapter", ns.mode, "--iosworld-root", str(root),
               "--base-url", ns.base_url, "--model", ns.model_name, "--task", tid, "--max-steps", str(ns.max_steps)]
        if ns.mode == "compact":
            cmd += ["--run-dir", str(run_dir), "--task-timeout", str(ns.task_timeout)]
            if targeted:
                cmd += ["--no-reinstall", "--no-reset"]  # seeded once + targeted reset; sim stays up (WDA alive)
            if ns.evaluate:
                cmd.append("--evaluate")
            if ns.reasoning_effort:
                cmd += ["--reasoning-effort", ns.reasoning_effort]
            if ns.extra_body.strip():
                cmd += ["--extra-body", ns.extra_body]
            cmd += ["--missing-tree", ns.missing_tree]
        else:
            cmd += ["--run-dir", str(run_dir), "--run"]
        if ns.api_key_env:
            cmd += ["--api-key-env", ns.api_key_env]
        t0 = time.time()
        timed_out = False
        with (run_dir / "adapter.log").open("w", encoding="utf-8") as log:
            try:
                rc = subprocess.run(cmd, cwd=root, stdout=log, stderr=subprocess.STDOUT, env=os.environ.copy(),
                                    timeout=ns.wall_timeout).returncode
            except subprocess.TimeoutExpired:
                rc, timed_out = 124, True
        rec = {"task": tid, "exit_code": rc, "timed_out": timed_out, "seconds": round(time.time() - t0, 1),
               **task_hints(run_dir)}
        if targeted and idx < len(chosen) - 1:
            ok, secs = run_reseed(ns, "after-task", state=reseed_state, log=reseed_log,
                                  task_json=(run_dir / "task.json") if (run_dir / "task.json").is_file() else None,
                                  report=run_dir / "reseed_report.json")
            if not ok:  # targeted reset failed: fall back to a full re-seed before trusting the next task
                ok, secs2 = run_reseed(ns, "seed-all", state=reseed_state, log=reseed_log)
                secs += secs2
                rec["reseed_fallback_full"] = True
            rec.update(reseed_ok=ok, reseed_seconds=secs)
            if not ok:
                aborted = f"reseed failed after {tid}; remaining tasks skipped (state would be dirty)"
        results.append(rec)
        print(json.dumps(rec), flush=True)
        if aborted:
            break

    summary = {
        "model_label": ns.model_label, "model_name": ns.model_name, "mode": ns.mode,
        "shard_index": ns.shard_index, "shard_count": ns.shard_count, "max_steps": ns.max_steps,
        "evaluate": ns.evaluate, "targeted_reseed": targeted, "missing_tree": ns.missing_tree, "initial_seed_seconds": shard_seed_seconds,
        "aborted": aborted, "tasks": results, "total_seconds": round(time.time() - started, 1),
        "ok": sum(1 for r in results if r["exit_code"] == 0), "failed": sum(1 for r in results if r["exit_code"] != 0),
    }
    (out / "shard_summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(f"shard done: ok={summary['ok']} failed={summary['failed']}", flush=True)
    if aborted:
        print(f"shard ABORTED: {aborted}", flush=True)
        return 1
    return 0  # per-task failures are recorded, not fatal: the artifact is the product


if __name__ == "__main__":
    raise SystemExit(main())
