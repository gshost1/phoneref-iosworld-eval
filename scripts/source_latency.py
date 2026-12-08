#!/usr/bin/env python3
"""Per-command latency summary from an Appium server log (stdlib only).

Pairs each `--> METHOD /session/<id>/<path>` request with its `<-- ... <status> <ms> ms` response (Appium serialises
commands per session) and groups by (method, path, `mobile:` script, status). The `mobile: source` rows are iOSWorld's
page-source fetches; a 404 at ~60 s is iOSWorld's client timeout + session teardown (see observe() in appium_agent.py).

usage: source_latency.py <appium_stdout.log> [--json out.json]
"""

from __future__ import annotations

import argparse
import json
import re
from collections import defaultdict
from pathlib import Path
from typing import Any, Iterable

ANSI = re.compile(r"\x1b\[[0-9;]*m")
REQ = re.compile(r"--> (POST|GET|DELETE) /session/([^/ ]+)(/\S*)?\s*(.*)$")
RESP = re.compile(r"<-- (POST|GET|DELETE) /session/([^/ ]+)(/\S*)? (\d+) (\d+) ms")
SCRIPT = re.compile(r'"script":"([^"]+)"')
CLIENT_TIMEOUT_MS = 59_000


def parse(lines: Iterable[str]) -> list[dict[str, Any]]:
    pending: dict[tuple[str, str, str], str] = {}
    out: list[dict[str, Any]] = []
    for raw in lines:
        line = ANSI.sub("", raw)
        m = REQ.search(line)
        if m:
            sm = SCRIPT.search(m.group(4))
            pending[(m.group(2), m.group(1), m.group(3) or "")] = sm.group(1) if sm else ""
            continue
        m = RESP.search(line)
        if m:
            key = (m.group(2), m.group(1), m.group(3) or "")
            out.append({"method": m.group(1), "path": key[2], "script": pending.pop(key, ""),
                        "status": int(m.group(4)), "ms": int(m.group(5))})
    return out


def _pct(sorted_ms: list[int], q: float) -> int:
    return sorted_ms[min(len(sorted_ms) - 1, int(len(sorted_ms) * q))]


def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    groups: dict[str, list[int]] = defaultdict(list)
    for r in rows:
        name = f"{r['method']} {r['path']}" + (f" [{r['script']}]" if r["script"] else "") + f" {r['status']}"
        groups[name].append(r["ms"])
    table = {}
    for name, ms in sorted(groups.items(), key=lambda kv: -sum(kv[1])):
        s = sorted(ms)
        table[name] = {"n": len(s), "p50_ms": _pct(s, 0.5), "p90_ms": _pct(s, 0.9), "max_ms": s[-1],
                       "total_s": round(sum(s) / 1000, 1), "ge_59s": sum(1 for x in s if x >= CLIENT_TIMEOUT_MS)}
    src = [r for r in rows if r["script"] == "mobile: source"]
    ok = sorted(r["ms"] for r in src if r["status"] == 200)
    return {
        "source_ok": len(ok),
        "source_failed": sum(1 for r in src if r["status"] != 200),
        "source_client_timeouts": sum(1 for r in src if r["status"] != 200 and r["ms"] >= CLIENT_TIMEOUT_MS),
        "source_p50_ms": _pct(ok, 0.5) if ok else None,
        "source_p90_ms": _pct(ok, 0.9) if ok else None,
        "source_total_s": round(sum(r["ms"] for r in src) / 1000, 1),
        "sessions_created": 0,
        "commands": table,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("log")
    ap.add_argument("--json", default="")
    ns = ap.parse_args()
    text = Path(ns.log).read_text(encoding="utf-8", errors="replace")
    summary = summarize(parse(text.splitlines()))
    summary["sessions_created"] = sum(1 for line in text.splitlines() if "--> POST /session " in ANSI.sub("", line))
    if ns.json:
        Path(ns.json).write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(json.dumps({k: v for k, v in summary.items() if k != "commands"}))
    for name, st in list(summary["commands"].items())[:12]:
        print(f"{name:60s} {st}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
