#!/usr/bin/env python3
"""Split iOSWorld's app list into N build shards, balancing by measured build time (longest-processing-time first).

Prints a GitHub Actions matrix `{"include": [{"shard": 0, "apps": "a,b,c", "weight": 9.5}, ...]}` on one line.
Weights are approximate minutes from a cold macos-26 run; unlisted apps weigh 1.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

WEIGHTS = {"stayfinder": 7.5, "cinephile": 4.5, "mybank": 3.5, "lockedin": 3.0}
DEFAULT_WEIGHT = 1.0


def app_names(repos_txt: str) -> list[str]:
    names = []
    for line in repos_txt.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        names.append(line.split("|", 1)[0].strip())
    return names


def plan(names: list[str], shards: int, weights: dict[str, float] | None = None) -> list[dict]:
    w = WEIGHTS if weights is None else weights
    if shards < 1:
        raise ValueError("shards must be >= 1")
    bins: list[dict] = [{"shard": i, "apps": [], "weight": 0.0} for i in range(min(shards, max(len(names), 1)))]
    for name in sorted(names, key=lambda n: (-w.get(n, DEFAULT_WEIGHT), n)):
        b = min(bins, key=lambda x: (x["weight"], x["shard"]))
        b["apps"].append(name)
        b["weight"] += w.get(name, DEFAULT_WEIGHT)
    return [{"shard": b["shard"], "apps": ",".join(sorted(b["apps"])), "weight": round(b["weight"], 1)} for b in bins]


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--repos", required=True, help="iphone/bootstrap/repos.txt")
    p.add_argument("--shards", type=int, default=5)
    ns = p.parse_args()
    names = app_names(Path(ns.repos).read_text(encoding="utf-8"))
    print(json.dumps({"include": plan(names, ns.shards)}, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
