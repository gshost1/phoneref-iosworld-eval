"""Offline tests for scripts/source_latency.py and the pure helpers of scripts/source_probe.py."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import source_latency  # noqa: E402
import source_probe  # noqa: E402

FIX = ROOT / "eval" / "fixtures" / "iosworld"

E = "\x1b[38;5;86m"
R = "\x1b[0m"
LOG = [
    f'{E}[HTTP]{R} --> POST /session {{"capabilities":{{}}}}',
    f'[s1][HTTP] --> POST /session/s1/execute/sync {{"script":"mobile: source","args":[{{"format":"xml"}}]}}',
    "[s1][HTTP] <-- POST /session/s1/execute/sync 200 3040 ms - 69232",
    '[s1][HTTP] --> POST /session/s1/execute/sync {"script":"mobile: activeAppInfo","args":[]}',
    "[s1][HTTP] <-- POST /session/s1/execute/sync 200 106 ms - 90",
    f'[s1]{E}[HTTP]{R} --> POST /session/s1/execute/sync {{"script":"mobile: source","args":[{{"format":"xml"}}]}}',
    "[s1][HTTP] --> DELETE /session/s1 ",
    "[s1][HTTP] <-- POST /session/s1/execute/sync 404 60257 ms - 2083",
    "[s1][HTTP] <-- DELETE /session/s1 200 33 ms - 14",
    "[s2][HTTP] --> GET /session/s2/screenshot ",
    "[s2][HTTP] <-- GET /session/s2/screenshot 200 223 ms - 10",
]


class TestSourceLatency(unittest.TestCase):
    def test_pairs_requests_with_responses_by_session_and_script(self) -> None:
        rows = source_latency.parse(LOG)
        self.assertEqual(
            [(r["path"], r["script"], r["status"], r["ms"]) for r in rows],
            [("/execute/sync", "mobile: source", 200, 3040), ("/execute/sync", "mobile: activeAppInfo", 200, 106),
             ("/execute/sync", "mobile: source", 404, 60257), ("", "", 200, 33), ("/screenshot", "", 200, 223)],
        )

    def test_summary_counts_client_timeouts(self) -> None:
        s = source_latency.summarize(source_latency.parse(LOG))
        self.assertEqual((s["source_ok"], s["source_failed"], s["source_client_timeouts"]), (1, 1, 1))
        self.assertEqual(s["source_p50_ms"], 3040)
        self.assertEqual(s["source_total_s"], 63.3)
        self.assertEqual(s["commands"]["POST /execute/sync [mobile: source] 404"]["ge_59s"], 1)


class TestSourceProbeHelpers(unittest.TestCase):
    def test_screen_spec(self) -> None:
        self.assertEqual(source_probe.parse_screen_spec("clock"), ("clock", []))
        self.assertEqual(source_probe.parse_screen_spec(" cityride:clock.arrow.circlepath, x "),
                         ("cityride", ["clock.arrow.circlepath", "x"]))
        with self.assertRaises(ValueError):
            source_probe.parse_screen_spec(":tap")

    def test_plan_brackets_variants_with_baselines_and_resets_settings(self) -> None:
        self.assertEqual(source_probe.variant_plan(["custom_snapshots"]), ["baseline", "custom_snapshots", "baseline"])
        self.assertEqual(source_probe.settings_for("baseline"), {"enforceCustomSnapshots": False})
        self.assertEqual(source_probe.settings_for("custom_snapshots"), {"enforceCustomSnapshots": True})

    def test_tree_stats_matches_adapter_rendering(self) -> None:
        st = source_probe.tree_stats((FIX / "clock_alarms.xml").read_text())
        self.assertEqual(st["refs"], 8)  # same @eN count the adapter test pins for this fixture
        self.assertEqual(st["app"], "Clock")
        self.assertGreater(st["invisible"], 0)
        self.assertEqual(len(st["snapshot_sha1"]), 12)

    def test_summary_flags_parity_diffs(self) -> None:
        rows = [
            {"screen": "a", "variant": "baseline", "ms": 3000, "nodes": 9, "invisible": 1, "refs": 8, "snapshot_sha1": "x"},
            {"screen": "a", "variant": "v", "ms": 900, "nodes": 9, "invisible": 1, "refs": 8, "snapshot_sha1": "x"},
            {"screen": "a", "variant": "w", "ms": 500, "nodes": 7, "invisible": 0, "refs": 6, "snapshot_sha1": "y"},
            {"screen": "b", "variant": "baseline", "ms": 150000, "error": "timed out after 150.0s"},
        ]
        table = source_probe.summarize(rows)
        self.assertTrue(table[3].endswith("| same |"))
        self.assertTrue(table[4].endswith("| DIFF |"))
        self.assertIn("error: timed out", table[5])


if __name__ == "__main__":
    unittest.main()
