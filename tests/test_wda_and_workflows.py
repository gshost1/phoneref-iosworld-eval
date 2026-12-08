from __future__ import annotations

import argparse
import re
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import warm_wda  # noqa: E402


def ns(**kw) -> argparse.Namespace:
    base = dict(udid="U", device_name="iPhone 17 Pro", platform_version="26.5", launch_timeout_ms=180000,
                derived_data="", wda_url="")
    base.update(kw)
    return argparse.Namespace(**base)


class TestWarmWda(unittest.TestCase):
    def test_prebuilt_lookup(self) -> None:
        with tempfile.TemporaryDirectory() as t:
            self.assertIsNone(warm_wda.prebuilt_runner_app(t))
            app = Path(t) / "Build" / "Products" / "Debug-iphonesimulator" / "WebDriverAgentRunner-Runner.app"
            app.mkdir(parents=True)
            self.assertEqual(str(app), warm_wda.prebuilt_runner_app(t))

    def test_caps_keep_wda_alive_and_use_prebuilt(self) -> None:
        caps = warm_wda.build_caps(ns(derived_data="/x/wda-dd"))
        self.assertIs(caps["appium:useNewWDA"], False)  # quitting the session must not stop WDA
        self.assertIs(caps["appium:usePrebuiltWDA"], True)
        self.assertEqual("/x/wda-dd", caps["appium:derivedDataPath"])
        self.assertEqual(180000, caps["appium:wdaLaunchTimeout"])
        self.assertEqual("26.5", caps["appium:platformVersion"])

    def test_caps_attach_to_running_wda(self) -> None:
        caps = warm_wda.build_caps(ns(wda_url="http://127.0.0.1:8100", derived_data="/x"))
        self.assertEqual("http://127.0.0.1:8100", caps["appium:webDriverAgentUrl"])
        self.assertIs(caps["appium:isHeadless"], True)
        self.assertNotIn("appium:usePrebuiltWDA", caps)  # Appium must not build/launch anything itself

    def test_caps_without_prebuilt(self) -> None:
        caps = warm_wda.build_caps(ns(platform_version=""))
        self.assertNotIn("appium:usePrebuiltWDA", caps)
        self.assertNotIn("appium:derivedDataPath", caps)
        self.assertNotIn("appium:platformVersion", caps)

    def test_missing_prebuilt_fails_fast(self) -> None:
        with tempfile.TemporaryDirectory() as t:
            argv = ["warm_wda.py", "--udid", "U", "--derived-data", t]
            with unittest.mock.patch.object(sys, "argv", argv):
                self.assertEqual(3, warm_wda.main())  # before importing appium: no compile fallback

    def test_wda_not_listening(self) -> None:
        self.assertFalse(warm_wda.wda_alive(port=1, timeout=0.2))


class TestWorkflows(unittest.TestCase):
    def workflows(self):
        return sorted((ROOT / ".github" / "workflows").glob("*.yml"))

    def test_dispatch_only(self) -> None:
        self.assertGreaterEqual(len(self.workflows()), 4)
        for wf in self.workflows():
            text = wf.read_text(encoding="utf-8")
            self.assertRegex(text, r"(?m)^on:\n  workflow_dispatch:", wf.name)
            for bad in ("pull_request", "pull_request_target", "push:", "schedule:", "workflow_run", "issue_comment"):
                self.assertNotIn(bad, text, f"{wf.name} has trigger/term {bad}")

    def test_build_wda_builds_once_and_eval_uses_same_key_script(self) -> None:
        b = (ROOT / ".github/workflows/build-wda.yml").read_text()
        e = (ROOT / ".github/workflows/iosworld-eval.yml").read_text()
        self.assertIn("runs-on: macos-26", b)
        self.assertIn("scripts/build_wda.sh", b)
        self.assertIn("lookup-only: true", b)
        self.assertIn("scripts/wda_cache_key.sh", b)
        self.assertIn("scripts/wda_cache_key.sh", e)
        self.assertIn("actions/cache/restore@v4", e)
        self.assertIn("scripts/start_wda.sh", e)
        self.assertIn("webDriverAgentUrl", e)
        self.assertRegex(e, r"simctl bootstatus \"\$SIMCTL_UDID\" -b")
        # bootstatus must come after the fast bootstrap (daemon restart) and before WDA is started
        self.assertLess(e.index("Fast bootstrap"), e.index("simctl bootstatus"))
        self.assertLess(e.index("simctl bootstatus"), e.index("scripts/start_wda.sh"))
        self.assertLess(e.index("scripts/start_wda.sh"), e.index("scripts/warm_wda.py"))
        self.assertIn('--udid "$SIMCTL_UDID" --out "$OUT/shard"', e)

    def test_eval_workflow_probe_latency_and_missing_tree(self) -> None:
        e = (ROOT / ".github/workflows/iosworld-eval.yml").read_text()
        self.assertIn('--missing-tree "${MISSING_TREE:-ask}"', e)
        self.assertIn("scripts/source_probe.py", e)
        self.assertIn("if: ${{ inputs.source_probe != '' }}", e)
        self.assertIn("scripts/source_latency.py", e)
        # the probe input is validated in the plan job before it reaches a shell
        self.assertIn("IN_PROBE: ${{ inputs.source_probe }}", e)
        # probe runs after the tasks so it can never change what the benchmark run saw
        self.assertLess(e.index("Run this shard's tasks"), e.index("scripts/source_probe.py"))
        # benchmark-parity knobs stay at upstream values: no quiescence/depth overrides in the eval workflow
        for knob in ("waitForQuiescence", "waitForIdleTimeout", "animationCoolOffTimeout", "snapshotMaxDepth"):
            self.assertNotIn(knob, e)

    def test_no_secret_looking_strings(self) -> None:
        pat = re.compile("h" "f_[A-Za-z0-9]{10,}|gh" "p_|s" "k-[A-Za-z0-9]{10,}")
        for p in list((ROOT / ".github").rglob("*.yml")) + list((ROOT / "scripts").glob("*")):
            if p.is_file():
                self.assertIsNone(pat.search(p.read_text(errors="ignore")), p.name)


import unittest.mock  # noqa: E402

if __name__ == "__main__":
    unittest.main()
