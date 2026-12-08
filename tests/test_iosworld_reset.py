from __future__ import annotations

import json
import plistlib
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))
from phoneref import iosworld_reset as R  # noqa: E402
import run_shard  # noqa: E402

APPS = ["caltrack", "clock", "clouddocs", "clouddrive", "cloudsheets", "cloudslides", "mail", "quickchat"]


class FakeOps:
    """Simulator stand-in backed by real temp directories, so digests are real; reseed writes deterministic seeds."""

    def __init__(self, base: Path) -> None:
        self.base = base
        self.running: set[str] = set()
        self.calls: list[tuple] = []
        self.fail_reseed = False
        self.group = base / "group"
        self.group.mkdir()
        (self.group / ".com.apple.mobile_container_manager.metadata.plist").write_text("meta")
        for a in APPS:
            (base / a / "Library" / "Preferences").mkdir(parents=True)
            (base / a / "Documents").mkdir()

    def bundle_id(self, app): return f"com.iosworld.benchmark.{app}"
    def data_container(self, app): return str(self.base / app)
    def group_dirs(self): return [str(self.group)]
    def running_bundle_ids(self): return {self.bundle_id(a) for a in self.running}

    def terminate_many(self, apps):
        for app in apps:
            self.calls.append(("terminate", app))
            self.running.discard(app)

    def wipe_group(self):
        self.calls.append(("wipe_group",))
        for p in self.group.iterdir():
            if not p.name.startswith("."):
                p.unlink()

    def wipe_app(self, app):
        self.calls.append(("wipe", app))
        for rel in R.DATA_DIRS:
            d = self.base / app / rel
            if d.is_dir():
                for p in d.iterdir():
                    p.unlink()

    def reseed(self, apps):
        self.calls.append(("reseed", tuple(apps)))
        if self.fail_reseed:
            raise RuntimeError("no seed data")
        for a in apps:
            (self.base / a / "Documents" / "seed.json").write_text(f"seed-{a}")
        if any(a in R.GROUP_APPS for a in apps):
            (self.group / "workspace.sqlite").write_text("seed-group")

    # test helpers
    def user_edit(self, app, text="edited"):
        (self.base / app / "Documents" / "user.txt").write_text(text)

    def edit_group(self):
        (self.group / "workspace.sqlite").write_text("edited-group")

    def resets(self):
        return [c[1] for c in self.calls if c[0] == "wipe"]


class TestDigests(unittest.TestCase):
    def test_digest_tracks_content_not_mtime(self) -> None:
        with tempfile.TemporaryDirectory() as t:
            d = Path(t)
            (d / "Documents").mkdir()
            f = d / "Documents" / "a.txt"
            f.write_text("one")
            d1 = R.digest_dirs(d)
            f.touch()
            time.sleep(0.01)
            self.assertEqual(d1, R.digest_dirs(d))  # rewrite with same bytes / mtime-only change is benign
            f.write_text("two")
            self.assertNotEqual(d1, R.digest_dirs(d))
            f.unlink()
            self.assertEqual("", R.digest_dirs(d))

    def test_new_and_removed_files_and_ignored_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as t:
            d = Path(t)
            (d / "Library" / "Caches").mkdir(parents=True)
            (d / "Library" / "Logs").mkdir()
            (d / "Library" / "Caches" / "x").write_text("1")
            base = R.digest_dirs(d)
            (d / "Library" / "Logs" / "noise").write_text("ignored: not a wiped dir")
            self.assertEqual(base, R.digest_dirs(d))
            (d / "Library" / "Caches" / "y").write_text("2")
            self.assertNotEqual(base, R.digest_dirs(d))

    def test_missing_root(self) -> None:
        self.assertEqual("", R.digest_dirs(None))
        self.assertEqual("", R.digest_dirs("/nonexistent/path"))

    def test_find_group_dirs_by_plist_identifier(self) -> None:
        with tempfile.TemporaryDirectory() as t:
            ag = Path(t) / "Containers" / "Shared" / "AppGroup"
            for name, ident in (("AAA", "group.com.iosworld.benchmark.workspacesuite"), ("BBB", "group.other"),
                                ("CCC", None)):
                (ag / name).mkdir(parents=True)
                if ident:
                    with (ag / name / ".com.apple.mobile_container_manager.metadata.plist").open("wb") as f:
                        plistlib.dump({"MCMMetadataIdentifier": ident}, f)
            self.assertEqual([str(ag / "AAA")], R.find_group_dirs(t))
            self.assertEqual([], R.find_group_dirs(None))

    def test_digest_group_ignores_hidden_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as t:
            g = Path(t)
            (g / ".meta").write_text("a")
            empty = R.digest_group([str(g)])
            (g / ".meta").write_text("b")
            self.assertEqual(empty, R.digest_group([str(g)]))
            (g / "db.sqlite").write_text("x")
            self.assertNotEqual(empty, R.digest_group([str(g)]))
            (g / "sub").mkdir()
            (g / "sub" / "f").write_text("1")
            d1 = R.digest_group([str(g)])
            (g / "sub" / "f").write_text("2")
            self.assertNotEqual(d1, R.digest_group([str(g)]))

    def test_parse_running(self) -> None:
        out = ("123\t0\tUIKitApplication:com.iosworld.benchmark.clock[0xabc][rb-legacy]\n"
               "-\t0\tcom.apple.mobilesafari\n456\t0\tUIKitApplication:com.apple.Preferences[0x1][rb]\n")
        self.assertEqual({"com.iosworld.benchmark.clock", "com.apple.Preferences"}, R.parse_running_bundle_ids(out))
        self.assertEqual(set(), R.parse_running_bundle_ids(""))


class TestTargets(unittest.TestCase):
    def test_list_str_and_aliases(self) -> None:
        self.assertEqual({"clock"}, R.task_target_apps({"apps": ["clock"]}, APPS))
        self.assertEqual({"clock", "mail"}, R.task_target_apps({"apps": "['clock', 'mail']"}, APPS))
        self.assertEqual({"quickchat"}, R.task_target_apps({"apps": ["WhatsApp"]}, APPS))
        self.assertEqual(set(), R.task_target_apps({"apps": ["safari"]}, APPS))  # not a manifest app
        self.assertEqual(set(), R.task_target_apps({}, APPS))

    def test_plan_group_expansion(self) -> None:
        self.assertEqual((["clock"], False), R.plan_reset(APPS, dirty=["clock"], targets=[], running=[], group_dirty=False))
        apps, wipe = R.plan_reset(APPS, dirty=[], targets=["cloudsheets"], running=[], group_dirty=False)
        self.assertTrue(wipe)
        self.assertEqual(["clouddocs", "clouddrive", "cloudsheets", "cloudslides"], apps)
        apps, wipe = R.plan_reset(APPS, dirty=[], targets=[], running=[], group_dirty=True)  # group changed alone
        self.assertEqual((True, ["clouddocs", "clouddrive", "cloudsheets", "cloudslides"]), (wipe, apps))
        self.assertEqual(([], False), R.plan_reset(APPS, dirty=[], targets=[], running=[], group_dirty=False))
        # a manifest without some group apps only expands to the ones present
        apps, wipe = R.plan_reset(["clouddocs", "mail"], dirty=["clouddocs"], targets=[], running=[], group_dirty=False)
        self.assertEqual((["clouddocs"], True), (apps, wipe))


class TestResetAfterTask(unittest.TestCase):
    def setUp(self) -> None:
        self._t = tempfile.TemporaryDirectory()
        self.ops = FakeOps(Path(self._t.name))
        self.state = R.seed_all(self.ops, APPS)
        self.ops.calls.clear()

    def tearDown(self) -> None:
        self._t.cleanup()

    def run_after(self, task):
        return R.reset_after_task(self.ops, self.state, APPS, task, settle=0, sleep=lambda _s: None)

    def test_seed_all_wipes_group_and_everything_once(self) -> None:
        o = FakeOps(Path(tempfile.mkdtemp(dir=self._t.name)))
        R.seed_all(o, APPS)
        self.assertIn(("wipe_group",), o.calls)
        self.assertEqual(APPS, o.resets())
        self.assertEqual(1, len([c for c in o.calls if c[0] == "reseed"]))
        self.assertEqual(set(APPS), set(self.state.digests))
        self.assertTrue(all(self.state.digests[a] for a in APPS))  # every app has seed data on disk

    def test_clean_task_resets_only_its_target_app(self) -> None:
        rep = self.run_after({"apps": ["clock"]})
        self.assertEqual(["clock"], rep["reset"])
        self.assertEqual(["clock"], self.ops.resets())
        self.assertNotIn(("wipe_group",), self.ops.calls)
        self.assertEqual([], rep["dirty"])

    def test_dirty_apps_and_target_reset_others_untouched(self) -> None:
        self.ops.user_edit("mail")
        self.ops.user_edit("clock")
        rep = self.run_after({"apps": ["clock"]})
        self.assertEqual(["clock", "mail"], rep["reset"])
        self.assertEqual(["mail"], rep["dirty"] and [a for a in rep["dirty"] if a == "mail"])
        self.assertNotIn("quickchat", self.ops.resets())
        self.assertNotIn("caltrack", self.ops.resets())
        # the edits are gone and the baseline is the seeded state again
        self.assertFalse((self.ops.base / "mail" / "Documents" / "user.txt").exists())
        self.assertEqual(R.digest_dirs(self.ops.base / "mail"), self.state.digests["mail"])

    def test_unrelated_app_touched_by_agent_is_caught_by_digest(self) -> None:
        self.ops.user_edit("caltrack")  # task says clock, but the agent also changed caltrack
        rep = self.run_after({"apps": ["clock"]})
        self.assertEqual(["caltrack", "clock"], rep["reset"])

    def test_running_apps_are_terminated_and_reset(self) -> None:
        self.ops.running = {"quickchat"}
        rep = self.run_after({"apps": ["clock"]})
        self.assertEqual(["quickchat"], rep["running"])
        self.assertEqual(["clock", "quickchat"], rep["reset"])
        self.assertEqual(("terminate", "quickchat"), self.ops.calls[0])  # terminated before digesting
        self.assertNotIn("quickchat", self.ops.running)

    def test_group_app_dirty_wipes_group_and_reseeds_all_four(self) -> None:
        self.ops.user_edit("clouddocs")
        rep = self.run_after({"apps": ["clouddocs"]})
        self.assertTrue(rep["wipe_group"])
        self.assertEqual(["clouddocs", "clouddrive", "cloudsheets", "cloudslides"], rep["reset"])
        self.assertIn(("wipe_group",), self.ops.calls)
        self.assertNotIn("mail", self.ops.resets())
        self.assertEqual("seed-group", (self.ops.group / "workspace.sqlite").read_text())

    def test_group_container_changed_by_a_sibling_app_only(self) -> None:
        self.ops.edit_group()  # e.g. Drive wrote into the shared container; task names mail
        rep = self.run_after({"apps": ["mail"]})
        self.assertTrue(rep["group_dirty"] and rep["wipe_group"])
        self.assertEqual(["clouddocs", "clouddrive", "cloudsheets", "cloudslides", "mail"], rep["reset"])
        self.assertEqual("seed-group", (self.ops.group / "workspace.sqlite").read_text())

    def test_group_target_with_clean_disk_still_resets_group(self) -> None:
        rep = self.run_after({"apps": ["cloudslides"]})
        self.assertTrue(rep["wipe_group"])
        self.assertEqual(4, len(rep["reset"]))

    def test_non_group_task_never_wipes_group(self) -> None:
        self.ops.user_edit("mail")
        self.run_after({"apps": ["mail"]})
        self.assertNotIn(("wipe_group",), self.ops.calls)
        self.assertEqual("seed-group", (self.ops.group / "workspace.sqlite").read_text())

    def test_back_to_back_tasks_do_not_accumulate_state(self) -> None:
        self.ops.user_edit("mail")
        self.run_after({"apps": ["mail"]})
        self.ops.calls.clear()
        rep = self.run_after({"apps": ["clock"]})
        self.assertEqual(["clock"], rep["reset"])  # mail was re-baselined clean: not dirty again
        self.assertEqual([], rep["dirty"])

    def test_failed_reseed_raises_so_caller_can_fall_back(self) -> None:
        self.ops.fail_reseed = True
        with self.assertRaises(RuntimeError):
            self.run_after({"apps": ["clock"]})

    def test_state_json_roundtrip(self) -> None:
        self.state.containers = {"clock": "/sim/clock"}
        again = R.ResetState.from_json(self.state.to_json())
        self.assertEqual(self.state, again)


class TestRunShardOrchestration(unittest.TestCase):
    def setUp(self) -> None:
        self._t = tempfile.TemporaryDirectory()
        self.tmp = Path(self._t.name)
        root = self.tmp / "iosworld"
        root.mkdir()
        (root / "tasks.json").write_text(json.dumps([{"name": f"t{i}", "apps": ["clock"]} for i in range(3)]))
        self.root, self.out = root, self.tmp / "out"
        self.calls: list[list[str]] = []
        self.reseed_rc: list[int] = []

    def tearDown(self) -> None:
        self._t.cleanup()

    def fake_run(self, cmd, **kw):
        self.calls.append([str(c) for c in cmd])
        if "reseed_apps.py" in str(cmd[1]):
            rc = self.reseed_rc.pop(0) if self.reseed_rc else 0
        else:
            tid = cmd[cmd.index("--task") + 1]
            rd = Path(cmd[cmd.index("--run-dir") + 1])
            rd.mkdir(parents=True, exist_ok=True)
            (rd / "task.json").write_text(json.dumps([{"name": tid, "apps": ["clock"]}]))
            rc = 0
        return subprocess.CompletedProcess(cmd, rc)

    def run_main(self, *extra) -> int:
        argv = ["run_shard.py", "--iosworld-root", str(self.root), "--python", "py", "--out", str(self.out),
                "--model-label", "m", "--base-url", "http://x/v1", "--model-name", "phoneref-mock",
                "--udid", "UDID-1", *extra]
        with mock.patch.object(sys, "argv", argv), mock.patch.object(run_shard.subprocess, "run", self.fake_run):
            return run_shard.main()

    def kinds(self):
        return [("reseed:" + c[2]) if "reseed_apps.py" in c[1] else "task" for c in self.calls]

    def test_seed_once_then_targeted_between_tasks_not_after_last(self) -> None:
        self.assertEqual(0, self.run_main())
        self.assertEqual(["reseed:seed-all", "task", "reseed:after-task", "task", "reseed:after-task", "task"],
                         self.kinds())
        for c in self.calls:
            if "reseed_apps.py" not in c[1]:
                self.assertIn("--no-reinstall", c)
                self.assertIn("--no-reset", c)  # no per-task sim reboot: it would kill WebDriverAgent
        after = [c for c in self.calls if c[2:3] == ["after-task"]]
        self.assertTrue(all("--task-json" in c for c in after))
        s = json.loads((self.out / "shard_summary.json").read_text())
        self.assertTrue(s["targeted_reseed"])
        self.assertEqual("", s["aborted"])
        self.assertEqual([True, True, None], [t.get("reseed_ok") for t in s["tasks"]])

    def test_missing_tree_mode_passes_through(self) -> None:
        self.assertEqual(0, self.run_main())
        tasks = [c for c in self.calls if "reseed_apps.py" not in c[1]]
        self.assertTrue(all(c[c.index("--missing-tree") + 1] == "ask" for c in tasks))
        self.assertEqual("ask", json.loads((self.out / "shard_summary.json").read_text())["missing_tree"])
        self.calls.clear()
        self.assertEqual(0, self.run_main("--missing-tree", "wait"))
        tasks = [c for c in self.calls if "reseed_apps.py" not in c[1]]
        self.assertTrue(all(c[c.index("--missing-tree") + 1] == "wait" for c in tasks))

    def test_opt_out_leaves_ioswork_default_flow(self) -> None:
        self.assertEqual(0, self.run_main("--no-targeted-reseed"))
        self.assertEqual(["task"] * 3, self.kinds())
        self.assertFalse(any("--no-reinstall" in c or "--no-reset" in c for c in self.calls))

    def test_native_mode_is_untouched(self) -> None:
        self.assertEqual(0, self.run_main("--mode", "native"))
        self.assertEqual(["task"] * 3, self.kinds())
        self.assertFalse(any("--no-reinstall" in c for c in self.calls))

    def test_targeted_failure_falls_back_to_full_seed(self) -> None:
        self.reseed_rc = [0, 1, 0]  # seed-all ok, after-task fails, fallback seed-all ok
        self.assertEqual(0, self.run_main())
        self.assertEqual(["reseed:seed-all", "task", "reseed:after-task", "reseed:seed-all", "task",
                          "reseed:after-task", "task"], self.kinds())
        s = json.loads((self.out / "shard_summary.json").read_text())
        self.assertTrue(s["tasks"][0]["reseed_fallback_full"])

    def test_double_failure_aborts_remaining_tasks(self) -> None:
        self.reseed_rc = [0, 1, 1]
        self.assertEqual(1, self.run_main())
        s = json.loads((self.out / "shard_summary.json").read_text())
        self.assertEqual(1, len(s["tasks"]))
        self.assertIn("reseed failed after t0", s["aborted"])

    def test_initial_seed_failure_runs_no_tasks(self) -> None:
        self.reseed_rc = [1]
        self.assertEqual(1, self.run_main())
        self.assertEqual(["reseed:seed-all"], self.kinds())

    def test_missing_udid_is_an_error(self) -> None:
        argv = ["run_shard.py", "--iosworld-root", str(self.root), "--python", "py", "--out", str(self.out),
                "--model-label", "m", "--base-url", "http://x/v1", "--model-name", "phoneref-mock", "--udid", ""]
        with mock.patch.object(sys, "argv", argv), mock.patch.dict(run_shard.os.environ, {"SIMCTL_UDID": ""}):
            with self.assertRaises(SystemExit):
                run_shard.main()


if __name__ == "__main__":
    unittest.main()


class TestAdapterFlag(unittest.TestCase):
    def test_no_reinstall_passthrough(self) -> None:
        from phoneref import iosworld_adapter as A
        kw = dict(tasks_file="t.json", run_dir="r", udid="U", app_manifest="m.json")
        self.assertNotIn("--no-reinstall", A.compact_appium_args(**kw))
        self.assertIn("--no-reinstall", A.compact_appium_args(**kw, no_reinstall=True))
        self.assertNotIn("--no-reset", A.compact_appium_args(**kw))
        self.assertIn("--no-reset", A.compact_appium_args(**kw, no_reset=True))
        self.assertIn("--skip-erase", A.compact_appium_args(**kw, no_reinstall=True))
