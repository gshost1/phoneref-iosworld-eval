from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import plan_build_shards as pbs  # noqa: E402
import prebuilt_apps as pa  # noqa: E402

REPOS = "\n".join(
    ["# comment"] + [f"{n} | ../apps/{n}/xproj" for n in
                     ["stayfinder", "cinephile", "mybank", "lockedin", "clock", "notes", "weather", "mail", "quickchat"]]
)


def make_app(root: Path, rel: str, bundle_id: str) -> Path:
    app = root / rel
    app.mkdir(parents=True)
    (app / "Info.plist").write_text(bundle_id)
    (app / "bin").write_text("x")
    return app


class TestPlan(unittest.TestCase):
    def test_every_app_exactly_once_and_heavy_apps_split(self) -> None:
        names = pbs.app_names(REPOS)
        self.assertEqual(len(names), 9)
        shards = pbs.plan(names, 3)
        seen = [a for s in shards for a in s["apps"].split(",")]
        self.assertEqual(sorted(seen), sorted(names))
        heavy = {"stayfinder", "cinephile", "mybank", "lockedin"}
        per = [heavy & set(s["apps"].split(",")) for s in shards]
        self.assertLessEqual(max(len(h) for h in per), 2)
        self.assertTrue(all(s["apps"] for s in shards))

    def test_more_shards_than_apps(self) -> None:
        self.assertEqual(len(pbs.plan(["a", "b"], 5)), 2)

    def test_real_app_list_has_26_and_balances(self) -> None:
        p = Path("/tmp/iosworld-ref/iphone/bootstrap/repos.txt")
        if not p.is_file():
            self.skipTest("iOSWorld checkout not present")
        shards = pbs.plan(pbs.app_names(p.read_text()), 5)
        self.assertEqual(sum(len(s["apps"].split(",")) for s in shards), 26)
        w = [s["weight"] for s in shards]
        self.assertLess(max(w) - min(w), 3.0)


class TestPack(unittest.TestCase):
    def _shard(self, tmp: Path, name: str, apps: list[str], importer: bool = True) -> Path:
        boot = tmp / name / "boot"
        manifest = {}
        for a in apps:
            app = make_app(tmp / name / "dd", f"{a}/Build/Products/Debug-iphonesimulator/{a.title()}.app", f"com.x.{a}")
            manifest[a] = {"bundle_id": f"com.x.{a}", "app_path": str(app), "git_commit": ""}
        boot.mkdir(parents=True)
        (boot / ".app_manifest.json").write_text(json.dumps(manifest))
        if importer:
            imp = boot / "ContactImporter" / "ContactImporter.app"
            imp.mkdir(parents=True)
            (imp / "ContactImporter").write_text("bin")
        out = tmp / name / "out"
        pa.pack_shard(boot, out, name)
        return out

    def test_pack_merge_resolve_roundtrip(self) -> None:
        names = pbs.app_names(REPOS)
        with tempfile.TemporaryDirectory() as t:
            tmp = Path(t)
            a = self._shard(tmp, "s0", names[:5])
            b = self._shard(tmp, "s1", names[5:])
            pack = tmp / "pack"
            for src in (a, b):
                import shutil
                shutil.copytree(src, pack, dirs_exist_ok=True)
            repos = tmp / "repos.txt"
            repos.write_text(REPOS)
            merged = pa.merge(pack, repos, expect=9)
            self.assertEqual(sorted(merged), sorted(names))
            resolved = pa.resolve(pack, tmp / "m.json", pack)
            for e in resolved.values():
                self.assertTrue(Path(e["app_path"]).is_absolute())
                self.assertTrue(Path(e["app_path"], "Info.plist").is_file())

    def test_merge_fails_on_missing_app_or_importer(self) -> None:
        names = pbs.app_names(REPOS)
        with tempfile.TemporaryDirectory() as t:
            tmp = Path(t)
            repos = tmp / "repos.txt"
            repos.write_text(REPOS)
            pack = self._shard(tmp, "s0", names[:5])
            with self.assertRaises(pa.PackError):
                pa.merge(pack, repos)
        with tempfile.TemporaryDirectory() as t:
            tmp = Path(t)
            repos = tmp / "repos.txt"
            repos.write_text(REPOS)
            pack = self._shard(tmp, "s0", names, importer=False)
            with self.assertRaises(pa.PackError):
                pa.merge(pack, repos)

    def test_pack_shard_rejects_bundle_without_plist(self) -> None:
        with tempfile.TemporaryDirectory() as t:
            tmp = Path(t)
            boot = tmp / "boot"
            boot.mkdir()
            bad = tmp / "X.app"
            bad.mkdir()
            (boot / ".app_manifest.json").write_text(json.dumps({"x": {"bundle_id": "b", "app_path": str(bad)}}))
            with self.assertRaises(pa.PackError):
                pa.pack_shard(boot, tmp / "out", "0")


if __name__ == "__main__":
    unittest.main()
