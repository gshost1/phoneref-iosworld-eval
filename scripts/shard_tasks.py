#!/usr/bin/env python3
"""Deterministic sharding of iOSWorld tasks.json.

Order of operations: explicit --task-ids filter (order of tasks.json kept) -> round-robin shard
(`index % shard_count == shard_index`, so each shard gets a similar easy/medium/hard mix) -> --task-limit (0 = all).
Prints one task id (the `name` field) per line, or a JSON array with --json.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def select(tasks: list[dict], *, shard_index: int, shard_count: int, task_limit: int = 0,
           task_ids: list[str] | None = None) -> list[str]:
    if shard_count < 1 or not 0 <= shard_index < shard_count:
        raise ValueError(f"bad shard {shard_index}/{shard_count}")
    names = [str(t["name"]) for t in tasks]
    if task_ids:
        missing = [i for i in task_ids if i not in names]
        if missing:
            raise ValueError(f"unknown task ids: {missing}")
        wanted = set(task_ids)
        names = [n for n in names if n in wanted]
    names = [n for i, n in enumerate(names) if i % shard_count == shard_index]
    return names[:task_limit] if task_limit > 0 else names


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--tasks", required=True)
    p.add_argument("--shard-index", type=int, default=0)
    p.add_argument("--shard-count", type=int, default=1)
    p.add_argument("--task-limit", default="0", help="int; empty or 0 = all")
    p.add_argument("--task-ids", default="", help="comma-separated explicit ids")
    p.add_argument("--json", action="store_true")
    ns = p.parse_args(argv)
    tasks = json.loads(Path(ns.tasks).read_text(encoding="utf-8"))
    ids = [i.strip() for i in ns.task_ids.split(",") if i.strip()]
    try:
        out = select(tasks, shard_index=ns.shard_index, shard_count=ns.shard_count,
                     task_limit=int(ns.task_limit or 0), task_ids=ids or None)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(out) if ns.json else "\n".join(out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
