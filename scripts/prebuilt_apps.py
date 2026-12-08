#!/usr/bin/env python3
"""Pack / merge / resolve prebuilt iOSWorld `.app` bundles so eval runs skip the 54-minute Xcode build.

  pack-shard  one build shard: copy the built .app of each manifest entry into <out>/apps/<name>/ (+ ContactImporter.app)
              and write <out>/manifest.partial.<shard>.json with RELATIVE app paths.
  merge       merge shard dirs into one pack dir with manifest.json; fails unless every expected app is present.
  resolve     turn <pack>/manifest.json into iOSWorld's `.app_manifest.json` with absolute app paths.

Bundles are moved around inside tar archives by the workflows (zip artifacts would drop exec bits and symlinks).
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from plan_build_shards import app_names  # noqa: E402

IMPORTER_REL = Path("ContactImporter") / "ContactImporter.app"


class PackError(Exception):
    pass


def _copy_tree(src: Path, dst: Path) -> None:
    if dst.exists():
        shutil.rmtree(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(src, dst, symlinks=True)


def pack_shard(boot_dir: Path, out: Path, shard: str) -> dict:
    manifest_path = boot_dir / ".app_manifest.json"
    if not manifest_path.is_file():
        raise PackError(f"{manifest_path} missing: no app was built")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    partial: dict[str, dict] = {}
    for name, entry in manifest.items():
        src = Path(entry["app_path"])
        if not (src / "Info.plist").is_file():
            raise PackError(f"{name}: built bundle {src} has no Info.plist")
        rel = Path("apps") / name / src.name
        _copy_tree(src, out / rel)
        partial[name] = {"bundle_id": entry["bundle_id"], "app_path": rel.as_posix(),
                         "git_commit": entry.get("git_commit", "")}
    importer = boot_dir / IMPORTER_REL
    if (importer / "ContactImporter").is_file():
        _copy_tree(importer, out / IMPORTER_REL)
    out.mkdir(parents=True, exist_ok=True)
    (out / f"manifest.partial.{shard}.json").write_text(json.dumps(partial, indent=2, sort_keys=True), encoding="utf-8")
    return partial


def merge(pack: Path, repos_txt: Path, expect: int | None = None) -> dict:
    merged: dict[str, dict] = {}
    for part in sorted(pack.glob("manifest.partial.*.json")):
        for name, entry in json.loads(part.read_text(encoding="utf-8")).items():
            if name in merged and merged[name] != entry:
                raise PackError(f"{name} built in two shards with different results")
            merged[name] = entry
    wanted = app_names(repos_txt.read_text(encoding="utf-8"))
    missing = sorted(set(wanted) - set(merged))
    if missing:
        raise PackError(f"missing apps: {missing}")
    if expect is not None and len(merged) != expect:
        raise PackError(f"expected {expect} apps, found {len(merged)}")
    for name, e in merged.items():
        if not (pack / e["app_path"] / "Info.plist").is_file():
            raise PackError(f"{name}: bundle {e['app_path']} not in pack")
    if not (pack / IMPORTER_REL / "ContactImporter").is_file():
        raise PackError("ContactImporter.app missing from pack")
    (pack / "manifest.json").write_text(json.dumps(merged, indent=2, sort_keys=True), encoding="utf-8")
    return merged


def resolve(pack: Path, out_manifest: Path, install_root: Path) -> dict:
    """Write iOSWorld's manifest with absolute paths under `install_root` (where the pack was extracted)."""
    merged = json.loads((pack / "manifest.json").read_text(encoding="utf-8"))
    resolved = {n: {**e, "app_path": str((install_root / e["app_path"]).resolve())} for n, e in merged.items()}
    for n, e in resolved.items():
        if not Path(e["app_path"], "Info.plist").is_file():
            raise PackError(f"{n}: {e['app_path']} not found")
    out_manifest.write_text(json.dumps(resolved, indent=2), encoding="utf-8")
    return resolved


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("pack-shard")
    a.add_argument("--boot-dir", required=True)
    a.add_argument("--out", required=True)
    a.add_argument("--shard", required=True)
    b = sub.add_parser("merge")
    b.add_argument("--pack", required=True)
    b.add_argument("--repos", required=True)
    b.add_argument("--expect", type=int, default=None)
    c = sub.add_parser("resolve")
    c.add_argument("--pack", required=True)
    c.add_argument("--out-manifest", required=True)
    ns = p.parse_args(argv)
    try:
        if ns.cmd == "pack-shard":
            res = pack_shard(Path(ns.boot_dir), Path(ns.out), ns.shard)
        elif ns.cmd == "merge":
            res = merge(Path(ns.pack), Path(ns.repos), ns.expect)
        else:
            res = resolve(Path(ns.pack), Path(ns.out_manifest), Path(ns.pack))
    except (PackError, OSError, KeyError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"{ns.cmd}: {len(res)} app(s): {sorted(res)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
