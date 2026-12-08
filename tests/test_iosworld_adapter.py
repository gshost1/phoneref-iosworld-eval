"""Tests for phoneref/iosworld_adapter.py using synthetic XCUITest XML (no simulator, no network)."""

from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import tarfile
import tempfile
import unittest

from phoneref import iosworld_adapter as ia
from phoneref.schema import TOOL_NAMES

FIX = Path(__file__).resolve().parent.parent / "eval" / "fixtures" / "iosworld"


def _screen(name: str = "clock_alarms.xml", **kw) -> ia.IOSWorldScreen:
    return ia.build_screen_from_file(FIX / name, **kw)


class TestXmlToCompact(unittest.TestCase):
    def test_alarm_list_snapshot(self) -> None:
        s = _screen()
        self.assertEqual(s.app_name, "Clock")
        self.assertEqual(s.bundle_id, "com.iosworld.benchmark.clock")
        self.assertEqual((s.width, s.height), (393, 852))
        lines = s.text.splitlines()
        self.assertEqual(lines[0], "app: Clock")
        self.assertIn('@e3 Cell "6:45 AM, Gym"', lines)
        self.assertIn('@e4 Switch "Gym alarm" [on]', lines)
        self.assertIn('@e6 Switch "Work alarm" [off]', lines)
        self.assertIn('@e7 Button "Alarms" [selected]', lines)
        # Cell children summarised by the Cell label are dropped; hidden rows are dropped.
        self.assertNotIn('text "6:45 AM"', lines)
        self.assertNotIn("Offscreen", s.text)
        self.assertEqual(len(s.snapshot.refs), 8)

    def test_include_hidden_keeps_invisible_rows(self) -> None:
        self.assertIn("Offscreen hidden row", _screen(include_hidden=True).text)

    def test_keyboard_dropped_inputs_kept(self) -> None:
        s = _screen("alarm_detail_keyboard.xml")
        self.assertNotIn("return", s.text)
        self.assertNotIn("Dictate", s.text)
        self.assertIn('@e3 TextField "Label" val="Gym"', s.text)
        # SecureTextField maps to TextField so phoneref's `type` treats it as an input.
        self.assertIn('@e4 TextField "PIN"', s.text)
        self.assertTrue(s.snapshot.refs["@e4"].is_input)
        self.assertIn('@e2 Button "Save" [disabled]', s.text)

    def test_centres_and_ids(self) -> None:
        el = _screen().snapshot.refs["@e2"]  # nav-bar Add button: frame x=337,y=63,w=44,h=44
        self.assertEqual((el.x, el.y, el.w, el.h), (359, 85, 44, 44))
        self.assertEqual(el.element_id, "add-alarm")
        self.assertEqual(el.label, "Add")

    def test_back_candidate(self) -> None:
        self.assertEqual(_screen("alarm_detail_keyboard.xml").back_candidate.element_id, "BackButton")
        # Alarm list is a root screen: its leading "Settings" button is an action, not a way back.
        self.assertIsNone(_screen().back_candidate)
        self.assertEqual(ia.tool_call_to_actions("back", {}, _screen()).actions,
                         [{"type": "swipe", "direction": "right", "x": 5, "y": 500}])

    def test_invalid_xml(self) -> None:
        with self.assertRaises(ia.AdapterError):
            ia.build_screen("<not xml")

    def test_bundle_for_app_name(self) -> None:
        self.assertEqual(ia.bundle_for_app_name("CalTrack"), "com.iosworld.benchmark.caltrack")
        self.assertEqual(ia.bundle_for_app_name("Settings"), "com.apple.Preferences")
        self.assertEqual(ia.bundle_for_app_name("SpringBoard"), ia.SPRINGBOARD_BUNDLE)
        self.assertEqual(ia.bundle_for_app_name("Mystery"), "Mystery")

    def test_all_26_apps_resolve(self) -> None:
        self.assertEqual(len(ia.IOSWORLD_APPS), 26)
        tasks = json.loads((FIX / "tasks_sample.json").read_text())
        for t in tasks:
            self.assertTrue(set(t["apps"]) <= set(ia.IOSWORLD_APPS))


class TestToolMapping(unittest.TestCase):
    def setUp(self) -> None:
        self.screen = _screen()
        self.detail = _screen("alarm_detail_keyboard.xml")

    def test_tap_prefers_unique_id(self) -> None:
        plan = ia.tool_call_to_actions("tap", {"ref": "@e2"}, self.screen)
        self.assertEqual(plan.actions, [{"type": "tap", "using": "accessibility id", "value": "add-alarm"}])

    def test_tap_xy_when_no_ids_or_disabled_ids(self) -> None:
        plan = ia.tool_call_to_actions("tap", {"ref": "@e2"}, self.screen, prefer_ids=False)
        self.assertEqual(plan.actions, [{"type": "tap_xy", "x": 913, "y": 100}])  # 359/393, 85/852 in 0-1000

    def test_tap_duplicate_id_falls_back_to_xy(self) -> None:
        xml = (
            '<AppiumAUT><XCUIElementTypeApplication type="XCUIElementTypeApplication" name="Mail" width="393" height="852" x="0" y="0">'
            '<XCUIElementTypeButton type="XCUIElementTypeButton" name="Reply" label="Reply" visible="true" x="0" y="0" width="100" height="50"/>'
            '<XCUIElementTypeButton type="XCUIElementTypeButton" name="Reply" label="Reply" visible="true" x="0" y="100" width="100" height="50"/>'
            "</XCUIElementTypeApplication></AppiumAUT>"
        )
        plan = ia.tool_call_to_actions("tap", {"ref": "@e2"}, ia.build_screen(xml))
        self.assertEqual(plan.actions[0]["type"], "tap_xy")

    def test_hidden_or_keyboard_twin_makes_id_unsafe(self) -> None:
        xml = (
            '<AppiumAUT><XCUIElementTypeApplication type="XCUIElementTypeApplication" name="Mail" width="393" height="852" x="0" y="0">'
            '<XCUIElementTypeButton type="XCUIElementTypeButton" name="Save" label="Save" visible="false" x="0" y="900" width="100" height="50"/>'
            '<XCUIElementTypeButton type="XCUIElementTypeButton" name="Save" label="Save" visible="true" x="0" y="100" width="100" height="50"/>'
            "</XCUIElementTypeApplication></AppiumAUT>"
        )
        plan = ia.tool_call_to_actions("tap", {"ref": "@e1"}, ia.build_screen(xml))
        self.assertEqual(plan.actions[0]["type"], "tap_xy")

    def test_unknown_ref(self) -> None:
        with self.assertRaises(ia.AdapterError):
            ia.tool_call_to_actions("tap", {"ref": "@e99"}, self.screen)

    def test_schema_violation_propagates(self) -> None:
        with self.assertRaises(ValueError):
            ia.tool_call_to_actions("tap", {"ref": "e1"}, self.screen)

    def test_type_taps_waits_then_types(self) -> None:
        plan = ia.tool_call_to_actions("type", {"ref": "@e3", "text": "Work", "clear": True, "submit": True}, self.detail)
        kinds = [a["type"] for a in plan.actions]
        self.assertEqual(kinds, ["tap", "wait", "type", "type"])
        self.assertEqual(plan.actions[0]["value"], "alarm-label-field")
        self.assertEqual(plan.actions[2]["text"], "\b\b\b")  # len("Gym") backspaces
        self.assertEqual(plan.actions[3]["text"], "Work\n")

    def test_type_without_clear_or_submit(self) -> None:
        plan = ia.tool_call_to_actions("type", {"ref": "@e4", "text": "1234"}, self.detail)
        self.assertEqual([a["type"] for a in plan.actions], ["tap", "wait", "type"])
        self.assertEqual(plan.actions[-1]["text"], "1234")

    def test_swipe_open_home(self) -> None:
        self.assertEqual(ia.tool_call_to_actions("swipe", {"direction": "up"}, self.screen).actions,
                         [{"type": "swipe", "direction": "up"}])
        self.assertEqual(ia.tool_call_to_actions("home", {}, self.screen).actions, [{"type": "home"}])
        self.assertEqual(ia.tool_call_to_actions("open_app", {"app": "Clock"}, self.screen).actions,
                         [{"type": "launch_app", "bundle_id": "com.iosworld.benchmark.clock"}])
        self.assertEqual(ia.tool_call_to_actions("open_app", {"app": "settings"}, self.screen).actions,
                         [{"type": "launch_app", "bundle_id": "com.apple.Preferences"}])

    def test_open_app_manifest_wins_and_unknown_errors(self) -> None:
        manifest = json.loads((FIX / "app_manifest_sample.json").read_text())
        manifest["clock"]["bundle_id"] = "com.example.clock"
        plan = ia.tool_call_to_actions("open_app", {"app": "clock"}, self.screen, manifest=manifest)
        self.assertEqual(plan.actions[0]["bundle_id"], "com.example.clock")
        with self.assertRaises(ia.AdapterError):
            ia.tool_call_to_actions("open_app", {"app": "NoSuchApp"}, self.screen)

    def test_back(self) -> None:
        plan = ia.tool_call_to_actions("back", {}, self.detail)
        self.assertEqual(plan.actions, [{"type": "tap", "using": "accessibility id", "value": "BackButton"}])
        bare = ia.build_screen(
            '<AppiumAUT><XCUIElementTypeApplication type="XCUIElementTypeApplication" name="Notes" width="393" height="852" x="0" y="0"/></AppiumAUT>'
        )
        self.assertEqual(ia.tool_call_to_actions("back", {}, bare).actions,
                         [{"type": "swipe", "direction": "right", "x": 5, "y": 500}])

    def test_control_tools(self) -> None:
        done = ia.tool_call_to_actions("done", {"summary": "Alarm set"}, self.screen)
        self.assertTrue(done.terminal)
        self.assertEqual(done.actions, [{"type": "stop", "answer": "Alarm set"}])
        ask = ia.tool_call_to_actions("ask_user", {"question": "Delete it?"}, self.screen)
        self.assertEqual(ask.ask_user, "Delete it?")
        self.assertEqual(ask.actions[0]["type"], "wait")
        self.assertEqual(ia.tool_call_to_actions("snapshot", {}, self.screen).actions[0]["type"], "wait")

    def test_every_phoneref_tool_is_mapped(self) -> None:
        samples = {
            "snapshot": {}, "tap": {"ref": "@e1"}, "type": {"ref": "@e1", "text": "x"}, "swipe": {"direction": "down"},
            "open_app": {"app": "mail"}, "back": {}, "home": {}, "ask_user": {"question": "q"}, "done": {"summary": "s"},
        }
        self.assertEqual(set(samples), set(TOOL_NAMES))
        for tool, args in samples.items():
            self.assertTrue(ia.tool_call_to_actions(tool, args, self.screen).actions, tool)


class TestNativeBridge(unittest.TestCase):
    def cfg(self, **kw) -> ia.NativeBridgeConfig:
        base = dict(iosworld_root=Path("/opt/iOSWorld"), base_url="http://127.0.0.1:8080/v1/", model="phoneref-4b")
        base.update(kw)
        return ia.NativeBridgeConfig(**base)

    def test_task_command_and_env(self) -> None:
        c = self.cfg(api_key_env="HF_TOKEN_TEST", max_steps=30)
        cmd = c.task_command("clock-001", "/tmp/run")
        self.assertEqual(cmd[:2], ["/opt/iOSWorld/scripts/run_task_by_id.sh", "clock-001"])
        for flag in ("--xml-agent", "--xml-no-screenshot"):
            self.assertIn(flag, cmd)
        self.assertEqual(cmd[cmd.index("--model") + 1], "phoneref-4b")
        self.assertEqual(cmd[cmd.index("--max-steps") + 1], "30")
        self.assertEqual(cmd[cmd.index("--run-dir") + 1], "/tmp/run")
        env = c.env({"HF_TOKEN_TEST": "sekrit", "PATH": "/bin"})
        self.assertEqual(env["VLLM_BASE_URL"], "http://127.0.0.1:8080/v1")
        self.assertEqual(env["VLLM_API_KEY"], "sekrit")
        self.assertEqual(env["LLM_PROVIDER"], "vllm")
        self.assertEqual(env["LLM_MODEL"], "phoneref-4b")
        self.assertEqual(env["LLM_SEED"], "42")

    def test_default_key_is_empty_and_never_printed(self) -> None:
        c = self.cfg(api_key_env="HF_TOKEN_TEST")
        self.assertEqual(self.cfg().env({})["VLLM_API_KEY"], "EMPTY")
        text = c.describe("clock-001")
        self.assertIn("${HF_TOKEN_TEST:-EMPTY}", text)
        self.assertNotIn("sekrit", c.describe())

    def test_suite_command(self) -> None:
        cmd = self.cfg(exclude_hidden=True).suite_command("tasks.json", "/tmp/r")
        self.assertEqual(cmd[0], "/opt/iOSWorld/scripts/bootstrap_release.sh")
        self.assertIn("--no-evaluate", cmd)
        self.assertIn("--xml-exclude-hidden", cmd)
        self.assertNotIn("--no-evaluate", self.cfg().suite_command(evaluate=True))

    def test_qwen_cu_names_rejected(self) -> None:
        for bad in ("qwen3.5-4b", "Qwen3.5-35B-A3B", "my-Qwen2.5-VL-7b"):
            with self.assertRaises(ia.AdapterError, msg=bad):
                self.cfg(model=bad)
        self.assertEqual(self.cfg(model="qwen3.5-4b", allow_qwen_cu=True).model, "qwen3.5-4b")
        self.cfg(model="inkling-2-mini")  # ok

    def test_bad_url(self) -> None:
        with self.assertRaises(ia.AdapterError):
            self.cfg(base_url="localhost:8080")


class TestAgentCmd(unittest.TestCase):
    """End-to-end --agent-cmd loop with a scripted model (no network)."""

    def run_steps(self, calls: list[tuple[str, dict]], xmls: list[str], extra: dict | None = None):
        seen: list[list[dict]] = []
        it = iter(calls)

        def model(messages):
            seen.append(json.loads(json.dumps(messages)))
            return next(it)

        outs = []
        with tempfile.TemporaryDirectory() as tmp:
            for i, x in enumerate(xmls, start=1):
                payload = {
                    "task": {"name": "clock-001", "goal": "Set an alarm"}, "goal": "Set an alarm",
                    "iteration": 1, "step": i, "observation": {"source": str(FIX / x)},
                    **(extra or {}),
                }
                outs.append(ia.agent_step(payload, call_model=model, state_dir=Path(tmp)))
            state = json.loads((Path(tmp) / "clock-001.iter1.json").read_text())
        return outs, seen, state

    def test_two_step_loop_builds_phoneref_messages(self) -> None:
        outs, seen, state = self.run_steps(
            [("tap", {"ref": "@e2"}), ("done", {"summary": "ok"})],
            ["clock_alarms.xml", "alarm_detail_keyboard.xml"],
        )
        self.assertEqual(outs[0]["actions"][0]["value"], "add-alarm")
        self.assertEqual(outs[1]["actions"], [{"type": "stop", "answer": "ok"}])
        first = seen[0]
        self.assertEqual([m["role"] for m in first], ["system", "user"])
        self.assertIn("Task: Set an alarm", first[1]["content"])
        self.assertIn('@e2 Button "Add"', first[1]["content"])
        second = seen[1]
        self.assertEqual([m["role"] for m in second], ["system", "user", "assistant", "tool"])
        self.assertIn("Edit Alarm", second[3]["content"])
        self.assertEqual(second[3]["tool_call_id"], "call_1")
        self.assertEqual(second[2]["tool_calls"][0]["function"]["name"], "tap")
        self.assertEqual([m["role"] for m in state["messages"]][-1], "assistant")

    def test_bad_ref_is_fed_back_as_error(self) -> None:
        outs, seen, _ = self.run_steps(
            [("tap", {"ref": "@e99"}), ("done", {"summary": "x"})], ["clock_alarms.xml", "clock_alarms.xml"]
        )
        self.assertEqual(outs[0]["actions"][0]["type"], "wait")
        self.assertTrue(seen[1][3]["content"].startswith("ERROR: Unknown ref '@e99'"))

    def test_ask_user_gets_canned_reply(self) -> None:
        _, seen, _ = self.run_steps(
            [("ask_user", {"question": "Delete?"}), ("done", {"summary": "x"})], ["clock_alarms.xml", "clock_alarms.xml"]
        )
        self.assertIn("No user is available", seen[1][3]["content"])

    def test_last_action_error_reaches_model(self) -> None:
        _, seen, _ = self.run_steps(
            [("tap", {"ref": "@e1"}), ("done", {"summary": "x"})], ["clock_alarms.xml", "clock_alarms.xml"],
        )
        # step 2 payload without error: no ERROR prefix
        self.assertFalse(seen[1][3]["content"].startswith("ERROR"))

    def test_model_value_error_is_retried_next_turn(self) -> None:
        calls = iter([ValueError("garbled"), ("done", {"summary": "ok"})])

        def model(messages):
            c = next(calls)
            if isinstance(c, Exception):
                raise c
            return c

        with tempfile.TemporaryDirectory() as tmp:
            base = {"task": {"name": "t"}, "goal": "g", "iteration": 0, "observation": {"source": str(FIX / "clock_alarms.xml")}}
            o1 = ia.agent_step({**base, "step": 1}, call_model=model, state_dir=Path(tmp))
            o2 = ia.agent_step({**base, "step": 2}, call_model=model, state_dir=Path(tmp))
        self.assertEqual(o1["actions"][0]["type"], "wait")
        self.assertEqual(o2["actions"], [{"type": "stop", "answer": "ok"}])

    def test_transport_error_propagates_but_state_is_saved(self) -> None:
        def boom(messages):
            raise RuntimeError("endpoint down")

        with tempfile.TemporaryDirectory() as tmp:
            payload = {"task": {"name": "t"}, "goal": "g", "iteration": 0, "step": 1,
                       "observation": {"source": str(FIX / "clock_alarms.xml")}}
            with self.assertRaises(RuntimeError):
                ia.agent_step(payload, call_model=boom, state_dir=Path(tmp))
            self.assertTrue((Path(tmp) / "t.iter0.json").exists())

    def test_error_and_ask_survive_a_failed_model_call(self) -> None:
        calls = iter([("ask_user", {"question": "Sure?"}), ValueError("garbled"), ("done", {"summary": "x"})])
        seen = []

        def model(messages):
            seen.append(messages[-1]["content"])
            c = next(calls)
            if isinstance(c, Exception):
                raise c
            return c

        with tempfile.TemporaryDirectory() as tmp:
            base = {"task": {"name": "t"}, "goal": "g", "iteration": 0, "observation": {"source": str(FIX / "clock_alarms.xml")}}
            for i in (1, 2, 3):
                ia.agent_step({**base, "step": i}, call_model=model, state_dir=Path(tmp))
        self.assertIn("No user is available", seen[1])
        self.assertIn("No user is available", seen[2])  # still there after the garbled turn

    def test_missing_source_wait_mode_is_blind_wait(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = ia.agent_step({"step": 1, "observation": {}}, call_model=lambda m: self.fail("no model call"),
                                state_dir=Path(tmp), on_missing_tree="wait")
        self.assertEqual(out["actions"], [{"type": "wait", "duration": 1.0}])

    def test_missing_source_first_step_asks_model_like_iosworld(self) -> None:
        seen: list = []

        def model(messages):
            seen.append(json.loads(json.dumps(messages)))
            return ("home", {})

        with tempfile.TemporaryDirectory() as tmp:
            out = ia.agent_step({"task": {"name": "t"}, "goal": "Set an alarm", "step": 1, "observation": {}},
                                call_model=model, state_dir=Path(tmp))
        self.assertEqual(out["actions"], [{"type": "home"}])
        self.assertTrue(out["tree_unavailable"])
        self.assertEqual([m["role"] for m in seen[0]], ["system", "user"])
        self.assertIn("Task: Set an alarm", seen[0][1]["content"])
        self.assertIn(ia.TREE_UNAVAILABLE_TEXT, seen[0][1]["content"])

    def test_missing_source_mid_task_feeds_notice_then_recovers(self) -> None:
        """Tree times out on steps 2-3: the model gets the notice as its tool result and can go back; the real
        tree returns on step 4. Refs from a ref-less step are rejected (no stale taps)."""
        calls = iter([("tap", {"ref": "@e2"}), ("tap", {"ref": "@e2"}), ("back", {}), ("done", {"summary": "ok"})])
        seen: list = []

        def model(messages):
            seen.append(json.loads(json.dumps(messages)))
            return next(calls)

        base = {"task": {"name": "clock-001", "goal": "g"}, "goal": "g", "iteration": 1}
        srcs = [str(FIX / "clock_alarms.xml"), None, None, str(FIX / "alarm_detail_keyboard.xml")]
        outs = []
        with tempfile.TemporaryDirectory() as tmp:
            for i, src in enumerate(srcs, start=1):
                obs = {"source": src or str(Path(tmp) / "missing.xml")}
                outs.append(ia.agent_step({**base, "step": i, "observation": obs}, call_model=model,
                                          state_dir=Path(tmp)))
        self.assertEqual(outs[0]["actions"][0]["value"], "add-alarm")
        # step 2: notice delivered as the tool result of call 1; the stale @e2 tap is an AdapterError -> wait
        self.assertEqual(seen[1][-1]["role"], "tool")
        self.assertIn(ia.TREE_UNAVAILABLE_TEXT, seen[1][-1]["content"])
        self.assertEqual(outs[1]["actions"], [{"type": "wait", "duration": 0.5}])
        self.assertTrue(outs[1]["tree_unavailable"])
        # step 3: the ref error is reported; back on a ref-less screen = edge swipe
        self.assertIn("ERROR: Unknown ref '@e2'", seen[2][-1]["content"])
        self.assertEqual(outs[2]["actions"], [{"type": "swipe", "direction": "right", "x": 5, "y": 500}])
        # step 4: real tree again, no notice
        self.assertNotIn(ia.TREE_UNAVAILABLE_TEXT, seen[3][-1]["content"])
        self.assertIn("@e3 TextField", seen[3][-1]["content"])
        self.assertNotIn("tree_unavailable", outs[3])

    def test_missing_tree_cli_flag(self) -> None:
        p = ia.build_parser()
        for sub in (["agent-cmd", "--base-url", "http://x/v1", "--model", "m", "--state-dir", "s"],
                    ["compact", "--iosworld-root", "r", "--task", "t", "--base-url", "http://x/v1", "--model", "m",
                     "--run-dir", "d"]):
            self.assertEqual(p.parse_args(sub).missing_tree, "ask")
            self.assertEqual(p.parse_args(sub + ["--missing-tree", "wait"]).missing_tree, "wait")
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                p.parse_args(sub + ["--missing-tree", "skip"])


_UPSTREAM_TIMEOUT_SHAPE = '''
class TaskTimeout(Exception):
    """Raised when a single task exceeds the configured timeout."""

def observe():
    try:
        raise TaskTimeout("exceeded 420s")  # the SIGALRM handler firing during the 60 s getPageSource wait
    except Exception as e:
        return "swallowed: " + str(e)

def run_task():
    try:
        return observe()
    except TaskTimeout as exc:
        return "task_timeout: " + str(exc)
    except (Exception, SystemExit) as exc:
        return "task_error: " + str(exc)
'''


class TestTaskTimeoutHardening(unittest.TestCase):
    """iOSWorld's TaskTimeout(Exception) is swallowed by observe()'s `except Exception`; rebinding fixes that."""

    def _agent(self):
        import types

        mod = types.ModuleType("appium_agent")
        exec(_UPSTREAM_TIMEOUT_SHAPE, mod.__dict__)  # noqa: S102 - fixed test source
        return mod

    def test_upstream_shape_swallows_timeout(self) -> None:
        self.assertEqual(self._agent().run_task(), "swallowed: exceeded 420s")

    def test_hardened_timeout_reaches_task_timeout_path(self) -> None:
        agent = self._agent()
        cls = ia.harden_task_timeout(agent)
        self.assertIs(agent.TaskTimeout, cls)
        self.assertTrue(issubclass(cls, BaseException))
        self.assertFalse(issubclass(cls, Exception))
        self.assertEqual(cls.__name__, "TaskTimeout")  # mcp_agent_runner recognises it by class name
        self.assertIn("timeout", cls.__doc__)
        self.assertEqual(agent.run_task(), "task_timeout: exceeded 420s")
        self.assertIs(ia.harden_task_timeout(agent), cls)  # idempotent

    def test_missing_attribute_is_tolerated(self) -> None:
        import types

        cls = ia.harden_task_timeout(types.ModuleType("appium_agent"))
        self.assertFalse(issubclass(cls, Exception))


class TestCompactInProcess(unittest.TestCase):
    """The in-process launcher against a stub iOSWorld checkout (no Appium, no real iOSWorld code)."""

    def _stub_root(self, tmp: str) -> Path:
        root = Path(tmp) / "iOSWorld"
        (root / "scripts").mkdir(parents=True)
        (root / "scripts" / "appium_agent.py").write_text(
            "import sys, json, llm_action_generator as lag\n"
            "class TaskTimeout(Exception): pass\n"
            "def main():\n"
            "    payload = {'task': {'name': 't1', 'goal': 'g'}, 'iteration': 0, 'step': 1,\n"
            "               'observation': {'source': sys.argv[sys.argv.index('--tasks') + 1]}}\n"
            "    out = lag.generate_actions_inprocess(payload, xml_agent=True, conversation=None)\n"
            "    print('ACTIONS', json.dumps(out[0]), 'QWEN', lag.is_qwen_cu_model('qwen3.5-4b'),\n"
            "          'TIMEOUT_IS_EXCEPTION', issubclass(TaskTimeout, Exception))\n"
            "    return 0\n"
        )
        (root / "scripts" / "llm_action_generator.py").write_text(
            "def generate_actions_inprocess(*a, **k): raise RuntimeError('unpatched')\n"
            "def is_qwen_cu_model(m): return True\n"
        )
        return root

    def test_run_compact_patches_generator_and_cu_detectors(self) -> None:
        import contextlib
        import sys as _sys

        with tempfile.TemporaryDirectory() as tmp:
            root = self._stub_root(tmp)
            fix = str(FIX / "clock_alarms.xml")  # the stub passes --tasks value as the ui.xml path
            gen = ia.make_inprocess_generator(lambda m: ("tap", {"ref": "@e2"}), Path(tmp) / "state")
            buf = io.StringIO()
            saved = (list(_sys.path), dict(_sys.modules), list(_sys.argv))
            try:
                with contextlib.redirect_stdout(buf):
                    rc = ia.run_compact(root, ["--tasks", fix], gen)
            finally:
                _sys.path[:] = saved[0]
                for k in list(_sys.modules):
                    if k not in saved[1]:
                        del _sys.modules[k]
                _sys.argv[:] = saved[2]
            self.assertEqual(rc, 0)
            self.assertIn('"value": "add-alarm"', buf.getvalue())
            self.assertIn("QWEN False", buf.getvalue())
            self.assertIn("TIMEOUT_IS_EXCEPTION False", buf.getvalue())

    def test_run_compact_rejects_non_checkout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ia.AdapterError):
                ia.run_compact(tmp, [], lambda *a, **k: None)

    def test_generator_resets_on_new_conversation_and_returns_5_tuple(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            seen = []

            def model(messages):
                seen.append(len(messages))
                return ("done", {"summary": "ok"})

            gen = ia.make_inprocess_generator(model, Path(tmp))
            payload = {"task": {"name": "t"}, "goal": "g", "iteration": 0, "step": 3,
                       "observation": {"source": str(FIX / "clock_alarms.xml")}}
            actions, summary, raw, raw_text, conv = gen(payload, stuck_hint=None, app_manifest=None, conversation=None)
            self.assertEqual(actions, [{"type": "stop", "answer": "ok"}])
            self.assertEqual(seen, [2])  # conversation=None -> fresh messages even though payload step was 3
            self.assertEqual(conv[-1]["role"], "assistant")
            self.assertEqual(json.loads(raw_text)["actions"], actions)

    def test_stuck_hint_reaches_model(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            got = []
            calls = iter([("swipe", {"direction": "up"}), ("done", {"summary": "x"})])

            def model(messages):
                got.append(messages[-1]["content"])
                return next(calls)

            gen = ia.make_inprocess_generator(model, Path(tmp))
            p = {"task": {"name": "t"}, "goal": "g", "iteration": 0, "observation": {"source": str(FIX / "clock_alarms.xml")}}
            _, _, _, _, conv = gen({**p, "step": 1}, conversation=None)
            gen({**p, "step": 2}, stuck_hint="same action 3x", conversation=conv)
            self.assertTrue(got[1].startswith("NOTE: same action 3x"))

    def test_appium_args_and_extract_task(self) -> None:
        argv = ia.compact_appium_args(tasks_file="/t.json", run_dir="/r", udid="U", app_manifest="/m.json",
                                      platform_version="26.2", evaluate=True)
        for flag in ("--xml-agent", "--xml-no-screenshot", "--inprocess", "--skip-erase", "--evaluate"):
            self.assertIn(flag, argv)
        self.assertEqual(argv[argv.index("--action-mode") + 1], "step")
        self.assertEqual(argv[argv.index("--platform-version") + 1], "26.2")
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "one.json"
            task = ia.extract_task(FIX / "tasks_sample.json", "mail-002", out)
            self.assertEqual(task["apps"], ["mail", "quickchat"])
            self.assertEqual(json.loads(out.read_text())[0]["name"], "mail-002")
            with self.assertRaises(ia.AdapterError):
                ia.extract_task(FIX / "tasks_sample.json", "nope-1", out)

    def test_cli_compact_print_only(self) -> None:
        import contextlib

        with tempfile.TemporaryDirectory() as tmp:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = ia.main(["compact", "--iosworld-root", tmp, "--tasks-file", str(FIX / "tasks_sample.json"),
                              "--task", "clock-001", "--base-url", "http://h/v1", "--model", "phoneref-4b",
                              "--run-dir", str(Path(tmp) / "run"), "--udid", "UDID-1", "--print-only"])
            self.assertEqual(rc, 0)
            self.assertIn("--udid UDID-1", buf.getvalue())
            self.assertIn("--xml-agent", buf.getvalue())
            self.assertTrue((Path(tmp) / "run" / "task.json").exists())


class TestCollectAndCli(unittest.TestCase):
    def test_collect_excludes_screenshots(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp) / "single-task-1-clock-001"
            (run / "step_01").mkdir(parents=True)
            (run / "trajectory.json").write_text("{}")
            (run / "events.jsonl").write_text("{}\n")
            (run / "step_01" / "ui.xml").write_text("<a/>")
            (run / "step_01" / "screenshot.png").write_bytes(b"\x89PNG")
            out = Path(tmp) / "out.tar.gz"
            names = ia.collect_results(run, out)
            self.assertEqual(sorted(Path(n).name for n in names), ["events.jsonl", "trajectory.json", "ui.xml"])
            with tarfile.open(out) as tar:
                self.assertEqual(len(tar.getnames()), 3)
            names = ia.collect_results(run, out, include_screenshots=True)
            self.assertIn("screenshot.png", [Path(n).name for n in names])
        with self.assertRaises(ia.AdapterError):
            ia.collect_results("/nonexistent/dir", "/tmp/x.tgz")

    def test_cli_convert_and_native(self) -> None:
        buf = io.StringIO()
        import contextlib

        with contextlib.redirect_stdout(buf):
            self.assertEqual(ia.main(["convert-xml", str(FIX / "clock_alarms.xml")]), 0)
        self.assertTrue(buf.getvalue().startswith("app: Clock"))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = ia.main(["native", "--iosworld-root", "/opt/iOSWorld", "--base-url", "http://h/v1",
                          "--model", "phoneref-4b", "--task", "clock-001"])
        self.assertEqual(rc, 0)
        self.assertIn("run_task_by_id.sh clock-001", buf.getvalue())
        self.assertEqual(ia.main(["native", "--iosworld-root", "/x", "--base-url", "http://h/v1", "--model", "qwen3.5-4b"]), 2)


class TestReasoningFlags(unittest.TestCase):
    """--reasoning-effort / --extra-body reach the /chat/completions body (same convention as phoneref.chat)."""

    RESP = {"choices": [{"finish_reason": "tool_calls", "message": {"tool_calls": [
        {"function": {"name": "home", "arguments": "{}"}}]}}]}

    def _body(self, **kw: object) -> dict:
        from unittest import mock

        from phoneref import chat

        seen: list[dict] = []

        def fake_post(url: str, body: dict, headers: dict, **_k: object) -> dict:
            seen.append(body)
            return self.RESP

        with mock.patch.object(chat, "post_json", fake_post):
            caller = ia.make_model_caller("http://h/v1", "phoneref-4b", **kw)  # type: ignore[arg-type]
            caller([{"role": "user", "content": "hi"}])
        return seen[0]

    def test_default_sends_neither(self) -> None:
        body = self._body()
        self.assertNotIn("chat_template_kwargs", body)
        self.assertEqual(body["model"], "phoneref-4b")

    def test_reasoning_effort_none(self) -> None:
        body = self._body(reasoning_effort="none")
        self.assertEqual(body["chat_template_kwargs"], {"reasoning_effort": "none"})

    def test_extra_body_enable_thinking_false(self) -> None:
        body = self._body(extra_body={"chat_template_kwargs": {"enable_thinking": False}})
        self.assertEqual(body["chat_template_kwargs"], {"enable_thinking": False})

    def test_both_merge_key_by_key_and_effort_wins(self) -> None:
        body = self._body(reasoning_effort="none", extra_body={
            "chat_template_kwargs": {"enable_thinking": False, "reasoning_effort": "high"}, "top_p": 0.5})
        self.assertEqual(body["chat_template_kwargs"], {"enable_thinking": False, "reasoning_effort": "none"})
        self.assertEqual(body["top_p"], 0.5)

    def test_extra_body_top_level_reasoning_effort_passthrough(self) -> None:
        self.assertEqual(self._body(extra_body={"reasoning_effort": "none"})["reasoning_effort"], "none")

    def test_protected_keys_rejected_at_construction(self) -> None:
        for key in ("model", "messages", "tools", "tool_choice", "temperature", "seed", "max_tokens"):
            with self.assertRaises(ia.AdapterError):
                ia.make_model_caller("http://h/v1", "m", extra_body={key: 1})

    def test_api_key_sends_both_authorization_and_x_api_key(self) -> None:
        import os
        from unittest import mock
        from phoneref import chat

        seen_headers: list[dict] = []

        def fake_post(url: str, body: dict, headers: dict, **_k: object) -> dict:
            seen_headers.append(dict(headers))
            return self.RESP

        with mock.patch.dict(os.environ, {"TEST_IOSW_KEY": "tok-abc"}, clear=False), \
             mock.patch.object(chat, "post_json", fake_post):
            caller = ia.make_model_caller("http://h/v1", "phoneref-4b", api_key_env="TEST_IOSW_KEY")
            caller([{"role": "user", "content": "hi"}])
        self.assertEqual(seen_headers[0]["Authorization"], "Bearer tok-abc")
        self.assertEqual(seen_headers[0]["X-Api-Key"], "tok-abc")

    def test_cli_flags_parse_on_agent_cmd_and_compact(self) -> None:
        p = ia.build_parser()
        ns = p.parse_args(["agent-cmd", "--base-url", "http://h/v1", "--model", "m", "--state-dir", "/x",
                           "--reasoning-effort", "none", "--extra-body", '{"a": 1}'])
        self.assertEqual((ns.reasoning_effort, ns.extra_body), ("none", '{"a": 1}'))
        ns = p.parse_args(["compact", "--iosworld-root", "/r", "--task", "t", "--base-url", "http://h/v1",
                           "--model", "m", "--run-dir", "/o", "--extra-body", '{"b": 2}'])
        self.assertEqual((ns.reasoning_effort, ns.extra_body), ("", '{"b": 2}'))

    def test_cli_rejects_invalid_extra_body(self) -> None:
        import contextlib

        base = ["compact", "--iosworld-root", "/r", "--tasks-file", str(FIX / "tasks_sample.json"), "--task",
                "clock-001", "--base-url", "http://h/v1", "--model", "m", "--udid", "U", "--print-only"]
        for bad in ("{not json", "[1, 2]", '"str"', '{"model": "x"}', '{"messages": []}'):
            with tempfile.TemporaryDirectory() as tmp:
                err = io.StringIO()
                with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
                    rc = ia.main([*base, "--run-dir", str(Path(tmp) / "run"), "--extra-body", bad])
                self.assertEqual(rc, 2, bad)
                self.assertIn("error:", err.getvalue())

    def test_cli_valid_extra_body_print_only(self) -> None:
        import contextlib

        with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(io.StringIO()):
            rc = ia.main(["compact", "--iosworld-root", tmp, "--tasks-file", str(FIX / "tasks_sample.json"),
                          "--task", "clock-001", "--base-url", "http://h/v1", "--model", "m", "--udid", "U",
                          "--run-dir", str(Path(tmp) / "run"), "--print-only", "--reasoning-effort", "none",
                          "--extra-body", '{"chat_template_kwargs":{"enable_thinking":false}}'])
        self.assertEqual(rc, 0)


if __name__ == "__main__":
    unittest.main()
