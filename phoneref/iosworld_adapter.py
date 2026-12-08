"""Adapter between phoneref's compact @eN-ref interface and ljang0/iOSWorld (Appium/XCUITest).

Two ways to run a phoneref-served model on iOSWorld's simulator benchmark:

1. **Compact mode** (our interface, same prompt/tools the model was trained on):
   - `parse_page_source` / `build_screen` turn an XCUITest XML page source into a phoneref `Snapshot`
     (`@eN` refs, `text "..."` lines) via `phoneref.tree.render_snapshot`;
   - `tool_call_to_actions` maps one validated phoneref tool call back to iOSWorld action dicts
     (`tap`, `tap_xy`, `type`, `swipe`, `launch_app`, `home`, `wait`, `stop`) that
     `scripts/appium_agent.py::perform_action` executes;
   - `compact` (CLI) runs iOSWorld's `appium_agent.py` in-process with our loop swapped in
     (`make_inprocess_generator`), driving any OpenAI-compatible endpoint with phoneref's tool schema;
     `agent-cmd` is the same loop as a stateless-process `--agent-cmd` (note: ui.xml then lacks rects,
     see `run_compact`; kept for debugging and replay).
2. **Native bridge**: `NativeBridgeConfig` builds the command/env that runs iOSWorld's *own*
   `--xml-agent --xml-no-screenshot` agent against our endpoint (JSON-action prompt, no tools).

No simulator, Appium, or network is needed to import or test this module. iOSWorld source is only
ever read by the helpers that build commands; nothing here executes it.

CLI:  python -m phoneref.iosworld_adapter {convert-xml,compact,agent-cmd,native,collect} ...
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import sys
import tarfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Sequence

from phoneref.schema import TOOL_SCHEMAS, resolve_bundle_id, validate_tool_call
from phoneref.tree import Element, Snapshot, render_snapshot

# --------------------------------------------------------------------------------------------------
# iOSWorld constants (ljang0/iOSWorld @ c59287b): 26 SwiftUI apps, bundle ids com.iosworld.benchmark.<app>
# --------------------------------------------------------------------------------------------------

IOSWORLD_BUNDLE_PREFIX = "com.iosworld.benchmark."
IOSWORLD_APPS: tuple[str, ...] = (
    "caltrack", "cinephile", "cityride", "clock", "clouddocs", "clouddrive", "cloudsheets", "cloudslides",
    "dinespot", "freshcart", "lockedin", "mail", "megamart", "mybank", "notes", "quickbite", "quickchat",
    "scorezone", "skytrip", "splitpay", "stayfinder", "tasterank", "teamchat", "ticketbox", "trailblaze",
    "weather",
)
SPRINGBOARD_BUNDLE = "com.apple.springboard"
XCUI_PREFIX = "XCUIElementType"
# iOSWorld's coordinate space for tap_xy / swipe origins.
NORM = 1000
DEFAULT_WINDOW = (393, 852)  # iPhone logical points, iOSWorld's fallback

# Kinds whose subtree is dropped (software keyboard; phoneref also never shows keys).
_SKIP_SUBTREE = frozenset({"Keyboard"})
# Pure layout containers: never emitted themselves, children are promoted.
_CONTAINER_KINDS = frozenset({"Application", "Window", "ScrollView", "Table", "CollectionView", "TabBar", "Toolbar"})
# XCUITest kind -> phoneref kind (phoneref tree.py INTERACTIVE_KINDS / INPUT_KINDS vocabulary).
_KIND_MAP = {"SecureTextField": "TextField", "Toggle": "Switch", "Tab": "Button"}


class AdapterError(ValueError):
    """Raised when an iOSWorld artifact or a phoneref tool call cannot be mapped."""


# --------------------------------------------------------------------------------------------------
# XCUITest XML -> phoneref Snapshot
# --------------------------------------------------------------------------------------------------


@dataclass
class IOSWorldScreen:
    """A parsed iOSWorld observation: phoneref snapshot plus what's needed to act back on it."""

    snapshot: Snapshot
    width: int
    height: int
    app_name: str
    bundle_id: str
    back_candidate: Element | None = None
    id_counts: dict[str, int] = field(default_factory=dict)

    @property
    def text(self) -> str:
        return self.snapshot.text


def _int(value: str | None, default: int = 0) -> int:
    try:
        return int(float(value)) if value not in (None, "") else default
    except ValueError:
        return default


def _strip_kind(tag_or_type: str) -> str:
    return tag_or_type[len(XCUI_PREFIX):] if tag_or_type.startswith(XCUI_PREFIX) else tag_or_type


def _kind_of(node: ET.Element) -> str:
    return _strip_kind(node.get("type") or node.tag)


def bundle_for_app_name(name: str) -> str:
    """Best-effort bundle id for the Application element's name (page source carries no bundle id)."""
    lower = name.strip().lower()
    if lower in IOSWORLD_APPS:
        return IOSWORLD_BUNDLE_PREFIX + lower
    if lower in ("springboard", "home"):
        return SPRINGBOARD_BUNDLE
    try:
        return resolve_bundle_id(name)
    except ValueError:
        return name


_BACK_LABELS = frozenset({"back", "cancel", "close"})


def _looks_like_back(el: Element) -> bool:
    """Same convention as backend.py: UIKit `BackButton`, or a Back/Cancel/Close label.

    A leading nav-bar button like Settings/Edit/Menu is an action, not a way back, so it is not matched;
    `back` then falls through to the left-edge swipe.
    """
    return el.element_id == "BackButton" or el.label.strip().lower() in _BACK_LABELS or "back" in el.label.lower()


def _find_application(root: ET.Element) -> ET.Element | None:
    for node in root.iter():
        if _kind_of(node) == "Application":
            return node
    return None


def _make_element(node: ET.Element, kind: str) -> Element:
    name = node.get("name") or ""
    label = node.get("label") or name
    value = node.get("value") or ""
    x, y = _int(node.get("x")), _int(node.get("y"))
    w, h = _int(node.get("width")), _int(node.get("height"))
    if kind == "StaticText" and value and value == label:
        value = ""  # XCUITest repeats the text in value; phoneref prints `text "..."` once
    return Element(
        kind=_KIND_MAP.get(kind, kind),
        label=label,
        element_id=name,
        value=value,
        x=x + w // 2,  # phoneref uses centre points, XCUITest gives the top-left frame
        y=y + h // 2,
        w=w,
        h=h,
        disabled=node.get("enabled") == "false",
    )


def parse_page_source(
    xml_text: str, *, include_hidden: bool = False
) -> tuple[list[Element], dict[str, Any]]:
    """Convert an Appium/XCUITest page source into phoneref `Element`s.

    Returns `(elements, meta)` where meta has app_name, width, height, back_candidate.
    Collapses empty layout wrappers, drops the keyboard subtree and invisible nodes (unless
    `include_hidden`), and de-duplicates the StaticText children a Cell already summarises in its label.
    """
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise AdapterError(f"invalid XCUITest XML: {exc}") from exc
    app = _find_application(root)
    width, height = DEFAULT_WINDOW
    app_name = ""
    if app is not None:
        w, h = _int(app.get("width")), _int(app.get("height"))
        if w > 0 and h > 0:
            width, height = w, h
        app_name = app.get("name") or app.get("label") or ""

    elements: list[Element] = []
    meta: dict[str, Any] = {"back_candidate": None, "id_counts": {}}
    # Count ids over EVERY control in the tree, hidden nodes and keyboard keys included: Appium resolves an
    # accessibility id to the first match anywhere, so an invisible twin makes an id unsafe to tap by.
    for node in (start_root := (app if app is not None else root)).iter():
        k = _kind_of(node)
        nm = node.get("name") or ""
        if nm and k not in ("StaticText", "Image", "Other", "Application", "Window"):
            meta["id_counts"][nm] = meta["id_counts"].get(nm, 0) + 1

    def walk(node: ET.Element, ancestors: tuple[str, ...], cell_text: str) -> None:
        kind = _kind_of(node)
        if kind in _SKIP_SUBTREE:
            return
        if not include_hidden and node.get("visible") == "false":
            return
        if kind == "Application" and node is not app:
            return
        label = node.get("label") or node.get("name") or ""
        value = node.get("value") or ""
        emit = True
        if kind in _CONTAINER_KINDS:
            emit = False
        elif kind == "Other":
            # Pure wrappers (no text) carry nothing; value-bearing Others (expand/toggle state) do.
            emit = bool(label or value)
        elif kind == "Image" and ancestors and ancestors[-1] in ("Button", "Cell", "Link"):
            emit = False  # SF-symbol icon duplicating its parent's label
        elif kind == "StaticText" and cell_text and label and label in cell_text:
            emit = False  # already part of the enclosing Cell's combined label
        elif not (label or value or node.get("name")) and kind not in ("TextField", "TextView", "SearchField", "SecureTextField", "Switch", "Slider"):
            emit = False
        if emit:
            el = _make_element(node, kind)
            elements.append(el)
            if (
                meta["back_candidate"] is None
                and el.kind == "Button"
                and "NavigationBar" in ancestors
                and el.x < width * 0.4
                and not el.disabled
                and _looks_like_back(el)
            ):
                meta["back_candidate"] = el
        child_cell_text = label if kind == "Cell" and label else cell_text
        for child in node:
            walk(child, ancestors + (kind,), child_cell_text)

    start = app if app is not None else root
    for child in (start if app is not None else [root]):
        walk(child, (), "")
    if app is not None and app_name == "":
        app_name = "Application"
    meta.update(app_name=app_name, width=width, height=height)
    return elements, meta


def build_screen(xml_text: str, *, include_hidden: bool = False) -> IOSWorldScreen:
    """XCUITest page source -> `IOSWorldScreen` (phoneref Snapshot with @eN refs + action context)."""
    elements, meta = parse_page_source(xml_text, include_hidden=include_hidden)
    bundle = bundle_for_app_name(meta["app_name"]) if meta["app_name"] else "unknown"
    # render_snapshot titles the header via BUNDLE_TO_APP_NAME; unknown (iOSWorld) bundles fall through
    # to the raw string, so hand it the display name and restore the real bundle id afterwards.
    snap = render_snapshot(elements, bundle_id=meta["app_name"] or bundle, screen=meta["app_name"])
    snap.bundle_id = bundle
    counts: dict[str, int] = meta["id_counts"]
    return IOSWorldScreen(
        snapshot=snap,
        width=meta["width"],
        height=meta["height"],
        app_name=meta["app_name"],
        bundle_id=bundle,
        back_candidate=meta["back_candidate"],
        id_counts=counts,
    )


def build_screen_from_file(path: str | os.PathLike[str], **kw: Any) -> IOSWorldScreen:
    return build_screen(Path(path).read_text(encoding="utf-8"), **kw)


# --------------------------------------------------------------------------------------------------
# phoneref tool call -> iOSWorld action dicts
# --------------------------------------------------------------------------------------------------


@dataclass
class ActionPlan:
    """iOSWorld actions for one phoneref tool call, plus control signals for the loop driver."""

    actions: list[dict[str, Any]]
    terminal: bool = False  # `done`: the `stop` action ends the iOSWorld task
    ask_user: str | None = None  # `ask_user`: no device action; driver supplies a reply


def _norm(value: float, extent: int) -> int:
    return max(0, min(NORM, round(value / max(extent, 1) * NORM)))


def resolve_app_bundle(app: str, manifest: dict[str, dict[str, str]] | None = None) -> str:
    """App name/bundle id -> bundle id, preferring iOSWorld's `.app_manifest.json` then the 26 apps."""
    cleaned = app.strip()
    key = cleaned.lower()
    if manifest:
        entry = manifest.get(key) or manifest.get(cleaned)
        if entry and entry.get("bundle_id"):
            return entry["bundle_id"]
    if key in IOSWORLD_APPS:
        return IOSWORLD_BUNDLE_PREFIX + key
    try:
        return resolve_bundle_id(cleaned)
    except ValueError as exc:
        raise AdapterError(str(exc)) from exc


def _tap_action(el: Element, screen: IOSWorldScreen, prefer_ids: bool) -> dict[str, Any]:
    if prefer_ids and el.element_id and screen.id_counts.get(el.element_id) == 1:
        return {"type": "tap", "using": "accessibility id", "value": el.element_id}
    return {"type": "tap_xy", "x": _norm(el.x, screen.width), "y": _norm(el.y, screen.height)}


def tool_call_to_actions(
    tool: str,
    arguments: dict[str, Any] | None,
    screen: IOSWorldScreen,
    *,
    manifest: dict[str, dict[str, str]] | None = None,
    prefer_ids: bool = True,
    settle_seconds: float = 0.8,
) -> ActionPlan:
    """Map one phoneref tool call (validated here) to iOSWorld actions for the current screen."""
    args = validate_tool_call(tool, arguments)
    if tool == "snapshot":
        return ActionPlan([{"type": "wait", "duration": 0.5}])
    if tool == "tap":
        return ActionPlan([_tap_action(_ref(screen, args["ref"]), screen, prefer_ids)])
    if tool == "type":
        el = _ref(screen, args["ref"])
        actions: list[dict[str, Any]] = [_tap_action(el, screen, prefer_ids), {"type": "wait", "duration": settle_seconds}]
        if args["clear"] and el.value and el.value != el.label:
            # Best effort: one backspace per existing char. Unverified on the simulator (HANDOFF V3).
            actions.append({"type": "type", "text": "\b" * len(el.value)})
        text = args["text"] + ("\n" if args["submit"] else "")  # "\n" = Return (unverified, HANDOFF V3)
        actions.append({"type": "type", "text": text})
        return ActionPlan(actions)
    if tool == "swipe":
        return ActionPlan([{"type": "swipe", "direction": args["direction"]}])
    if tool == "open_app":
        return ActionPlan([{"type": "launch_app", "bundle_id": resolve_app_bundle(args["app"], manifest)}])
    if tool == "back":
        if screen.back_candidate is not None:
            return ActionPlan([_tap_action(screen.back_candidate, screen, prefer_ids)])
        # No nav-bar back button: iOS interactive-pop edge swipe, same fallback as backend.py.
        return ActionPlan([{"type": "swipe", "direction": "right", "x": 5, "y": 500}])
    if tool == "home":
        return ActionPlan([{"type": "home"}])
    if tool == "ask_user":
        return ActionPlan([{"type": "wait", "duration": 0.5}], ask_user=args["question"])
    if tool == "done":
        return ActionPlan([{"type": "stop", "answer": args["summary"]}], terminal=True)
    raise AdapterError(f"unmapped tool {tool!r}")


def _ref(screen: IOSWorldScreen, ref: str) -> Element:
    try:
        return screen.snapshot.get(ref)
    except KeyError as exc:
        raise AdapterError(str(exc.args[0])) from exc


# --------------------------------------------------------------------------------------------------
# Native bridge: iOSWorld's own --xml-agent --xml-no-screenshot agent against our endpoint
# --------------------------------------------------------------------------------------------------

# llm_action_generator.is_qwen_cu_model(): these substrings force iOSWorld's Qwen mobile_use path,
# silently bypassing the plain JSON xml-agent path. Serve under a different --served-model-name.
QWEN_CU_TRIGGERS = ("qwen3.5", "qwen-vl", "qwen2-vl", "qwen2.5-vl", "qwen3-vl")
DEFAULT_ENDPOINT_KEY_ENV = "VLLM_API_KEY"


@dataclass(frozen=True)
class NativeBridgeConfig:
    """Config for iOSWorld's native xml-agent runner pointed at an OpenAI-compatible endpoint."""

    iosworld_root: Path
    base_url: str  # e.g. http://127.0.0.1:8080/v1 (llama-server) or https://<hf-endpoint>/v1
    model: str  # the *served* model name; must not trip QWEN_CU_TRIGGERS
    api_key_env: str | None = None  # env var holding the key; None/unset -> "EMPTY"
    max_steps: int = 50
    temperature: float = 0.0
    seed: int | None = 42
    exclude_hidden: bool = False
    allow_qwen_cu: bool = False
    extra_args: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.base_url.startswith(("http://", "https://")):
            raise AdapterError(f"base_url must be http(s), got {self.base_url!r}")
        low = self.model.lower()
        hit = next((t for t in QWEN_CU_TRIGGERS if t in low), None)
        if hit and not self.allow_qwen_cu:
            raise AdapterError(
                f"model name {self.model!r} contains {hit!r}: iOSWorld auto-selects its Qwen mobile_use "
                "mode instead of --xml-agent. Serve it under another name (e.g. --served-model-name "
                "phoneref-4b) or pass allow_qwen_cu=True to run that mode on purpose."
            )

    @property
    def endpoint(self) -> str:
        return self.base_url.rstrip("/")

    def env(self, base: dict[str, str] | None = None) -> dict[str, str]:
        """Process env for the run. Contains the API key if one is configured: never print it."""
        env = dict(os.environ if base is None else base)
        key = env.get(self.api_key_env, "") if self.api_key_env else ""
        env.update(
            LLM_PROVIDER="vllm",
            LLM_MODEL=self.model,
            VLLM_BASE_URL=self.endpoint,
            VLLM_API_KEY=key or "EMPTY",
            LLM_TEMPERATURE=str(self.temperature),
        )
        if self.seed is not None:
            env["LLM_SEED"] = str(self.seed)
        return env

    def _xml_flags(self) -> list[str]:
        flags = ["--xml-agent", "--xml-no-screenshot"]
        if self.exclude_hidden:
            flags.append("--xml-exclude-hidden")
        return flags

    def task_command(self, task_id: str, run_dir: str | None = None) -> list[str]:
        """argv for `scripts/run_task_by_id.sh <id> ...` (single task, scored by iOSWorld's judge)."""
        cmd = [
            str(self.iosworld_root / "scripts" / "run_task_by_id.sh"), task_id,
            "--provider", "vllm", "--model", self.model, "--max-steps", str(self.max_steps),
            *self._xml_flags(),
        ]
        if run_dir:
            cmd += ["--run-dir", run_dir]
        return cmd + list(self.extra_args)

    def suite_command(self, tasks_file: str = "tasks.json", run_dir: str | None = None, evaluate: bool = False) -> list[str]:
        """argv for the sequential full-suite runner `scripts/bootstrap_release.sh --target phone`."""
        cmd = [
            str(self.iosworld_root / "scripts" / "bootstrap_release.sh"), "--target", "phone",
            "--tasks", tasks_file, "--skip-setup", "--max-steps", str(self.max_steps), *self._xml_flags(),
        ]
        if not evaluate:
            cmd.append("--no-evaluate")
        if run_dir:
            cmd += ["--run-dir", run_dir]
        return cmd + list(self.extra_args)

    def describe(self, task_id: str | None = None) -> str:
        """Human-readable shell block with secrets redacted (safe to paste into logs)."""
        env_lines = [
            "export LLM_PROVIDER=vllm",
            f"export LLM_MODEL={shlex.quote(self.model)}",
            f"export VLLM_BASE_URL={shlex.quote(self.endpoint)}",
            f"export VLLM_API_KEY=\"${{{self.api_key_env}:-EMPTY}}\"" if self.api_key_env else "export VLLM_API_KEY=EMPTY",
            f"export LLM_TEMPERATURE={self.temperature}",
        ]
        if self.seed is not None:
            env_lines.append(f"export LLM_SEED={self.seed}")
        cmd = self.task_command(task_id) if task_id else self.suite_command()
        return "\n".join(env_lines + [" ".join(shlex.quote(c) for c in cmd)])


# --------------------------------------------------------------------------------------------------
# Compact-mode --agent-cmd driver (stateful across subprocess calls via a JSON state file)
# --------------------------------------------------------------------------------------------------

ASK_USER_REPLY = (
    "No user is available in this benchmark. If the action is clearly requested by the task, "
    "proceed with the most reasonable interpretation."
)

# iOSWorld's observe() gives up on getPageSource after 60 s and hands the agent a step with no `source`. Its own
# xml-agent then tells the model "Accessibility tree unavailable this step (timed out)" and still asks it for an
# action (llm_action_generator.py, build_user_message). We do the same instead of a blind wait, so the model can
# leave a screen whose tree never loads (back/home/swipe/open_app/done) instead of re-reading it until the timeout.
TREE_UNAVAILABLE_TEXT = (
    "Accessibility tree unavailable this step (timed out). No @eN refs on this screen: "
    "use back, home, swipe, open_app or done."
)
MISSING_TREE_MODES = ("ask", "wait")


def unavailable_screen() -> IOSWorldScreen:
    """Placeholder observation for a step whose page source timed out: no refs, just the notice."""
    snap = Snapshot(bundle_id="unknown", screen="", elements=[], text=TREE_UNAVAILABLE_TEXT)
    w, h = DEFAULT_WINDOW
    return IOSWorldScreen(snapshot=snap, width=w, height=h, app_name="", bundle_id="unknown")


def load_manifest(path: str | os.PathLike[str] | None) -> dict[str, dict[str, str]] | None:
    if not path:
        return None
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return data if isinstance(data, dict) else None


def _state_path(state_dir: Path, payload: dict[str, Any]) -> Path:
    task = payload.get("task") if isinstance(payload.get("task"), dict) else {}
    name = str(task.get("name") or task.get("id") or "task")
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", name)
    return state_dir / f"{safe}.iter{int(payload.get('iteration') or 0)}.json"


def agent_step(
    payload: dict[str, Any],
    *,
    call_model: Any,
    state_dir: Path,
    manifest: dict[str, dict[str, str]] | None = None,
    prefer_ids: bool = True,
    ask_user_reply: str = ASK_USER_REPLY,
    note: str | None = None,
    on_missing_tree: str = "ask",
) -> dict[str, Any]:
    """One iOSWorld agent turn: payload (stdin JSON) -> `{"actions": [...], "summary": ...}`.

    Used by `--agent-cmd` (stdin/stdout JSON) and by the in-process `compact` launcher.
    `call_model(messages) -> (tool, arguments)` is injected (see `make_model_caller`) so tests need no network.
    With no page source this step (iOSWorld's 60 s getPageSource timeout), `on_missing_tree="ask"` sends the model
    `TREE_UNAVAILABLE_TEXT` like iOSWorld's own xml-agent; `"wait"` keeps the old blind `wait(1.0)` (no model call).
    The phoneref multi-turn message list (exact SFT/inference format from `phoneref.chat`) is persisted in
    `state_dir/<task>.iter<N>.json`; it doubles as the phoneref-format trace to copy back into the repo.
    """
    from phoneref import chat  # local import: keeps module import cheap and tool-schema-only

    obs = payload.get("observation") or {}
    source = obs.get("source")
    if source and Path(source).exists():
        screen = build_screen_from_file(source)
    elif on_missing_tree == "wait":
        return {"actions": [{"type": "wait", "duration": 1.0}], "summary": "no accessibility tree this step"}
    else:
        screen = unavailable_screen()
    state_dir.mkdir(parents=True, exist_ok=True)
    path = _state_path(state_dir, payload)
    step = int(payload.get("step") or 1)
    state: dict[str, Any] = {"messages": [], "pending_ask": None, "pending_error": None}
    if step > 1 and path.exists():
        state = json.loads(path.read_text(encoding="utf-8"))
    messages: list[dict[str, Any]] = state["messages"]
    goal = str(payload.get("goal") or (payload.get("task") or {}).get("goal") or "")
    calls = sum(1 for m in messages if m["role"] == "assistant")
    action_error = payload.get("last_action_error")

    if not messages:
        messages += [
            {"role": "system", "content": chat.SYSTEM_PROMPT},
            {"role": "user", "content": chat.format_user_turn(goal, screen.text)},
        ]
    elif messages[-1]["role"] == "assistant":
        # Deliver the previous call's result: fresh screen, or why it failed.
        prev_tool = messages[-1]["tool_calls"][0]["function"]["name"]
        prefix = ""
        if state.get("pending_error"):
            prefix = f"ERROR: {state['pending_error']}\n\n"
        elif action_error:
            prefix = f"ERROR: {action_error}\n\n"
        if note:
            prefix = f"NOTE: {note}\n\n" + prefix
        if state.get("pending_ask"):
            prefix = f"{ask_user_reply}\n\n" + prefix
        state["last_prefix"] = prefix  # re-applied if the model call fails and we refresh next turn
        messages.append(chat.format_tool_result(calls, prev_tool, prefix + screen.text))
    else:
        # The model call failed last turn before producing a tool call: just refresh the observation.
        if messages[-1]["role"] == "user":
            messages[-1]["content"] = chat.format_user_turn(goal, screen.text)
        else:
            messages[-1]["content"] = state.get("last_prefix", "") + screen.text
    state["pending_error"] = state["pending_ask"] = None

    try:
        tool, args = call_model(messages)
    except ValueError as exc:  # unparsable / schema-violating model output: let it retry next turn
        path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        return {"actions": [{"type": "wait", "duration": 0.5}], "summary": f"unusable model output: {exc}"}
    except Exception:  # endpoint down / transport failure: keep the trace, fail the step loudly
        path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        raise
    messages.append(chat.format_assistant_tool_call(calls + 1, tool, args))
    try:
        plan = tool_call_to_actions(tool, args, screen, manifest=manifest, prefer_ids=prefer_ids)
    except AdapterError as exc:  # e.g. unknown @eN ref: feed the error back as the tool result
        state["pending_error"] = str(exc)
        plan = ActionPlan([{"type": "wait", "duration": 0.5}])
    state["pending_ask"] = plan.ask_user
    path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    out: dict[str, Any] = {"actions": plan.actions, "summary": f"{tool} {json.dumps(args, sort_keys=True)}"}
    if screen.snapshot.text == TREE_UNAVAILABLE_TEXT:
        out["tree_unavailable"] = True
    return out


def make_model_caller(base_url: str, model: str, *, api_key_env: str | None = None, temperature: float = 0.0,
                      timeout: float = 120.0, seed: int | None = None, reasoning_effort: str | None = None,
                      extra_body: dict[str, Any] | None = None) -> Any:
    """OpenAI-compatible chat-completions caller using phoneref's tool schema and parser.

    `reasoning_effort` is sent as `chat_template_kwargs.reasoning_effort` (same as phoneref.chat / bench.py: servers
    forward it to the chat template). `extra_body` is merged like `chat.merge_extra_body`: core fields (model,
    messages, tools, tool_choice, temperature, seed, max_tokens) can't be overridden and `chat_template_kwargs` is
    merged key by key. Both are validated here, before any request is made.
    """
    from phoneref import chat

    url = base_url.rstrip("/") + "/chat/completions"
    try:
        chat.merge_extra_body({}, dict(extra_body or {}))  # validate early (raises ValueError on protected keys)
    except ValueError as exc:
        raise AdapterError(str(exc)) from exc
    extra = dict(extra_body or {})
    effort = (reasoning_effort or "").strip() or None

    def call(messages: list[dict[str, Any]]) -> tuple[str, dict[str, Any]]:
        body: dict[str, Any] = {
            "model": model, "messages": messages, "tools": TOOL_SCHEMAS, "tool_choice": "auto",
            "temperature": temperature,
        }
        if seed is not None:
            body["seed"] = seed
        if effort:
            body["chat_template_kwargs"] = {"reasoning_effort": effort}
        body = chat.merge_extra_body(body, extra)
        headers = {"Content-Type": "application/json"}
        key = os.environ.get(api_key_env, "") if api_key_env else ""
        if key:
            headers["Authorization"] = f"Bearer {key}"
            headers["X-Api-Key"] = key
        return chat.parse_tool_call_response(chat.post_json(url, body, headers, timeout=timeout))

    return call


# --------------------------------------------------------------------------------------------------
# Compact mode, in-process: run iOSWorld's appium_agent.py with our @eN loop swapped in
# --------------------------------------------------------------------------------------------------
# Why not `--agent-cmd`: appium_agent only records element rects/visibility in ui.xml with --xml-agent, and
# --xml-agent forces --inprocess, which bypasses --agent-cmd. So we import appium_agent in-process and replace
# llm_action_generator.generate_actions_inprocess. iOSWorld's repo is never modified.

_CU_DETECTORS = ("is_qwen_cu_model", "is_cua_model", "is_claude_cu_model", "is_gemini_cu_model")


def make_inprocess_generator(
    call_model: Any, state_dir: Path, *, manifest: dict[str, dict[str, str]] | None = None, prefer_ids: bool = True,
    on_missing_tree: str = "ask",
) -> Any:
    """Drop-in for `llm_action_generator.generate_actions_inprocess` (same kwargs / 5-tuple return)."""

    def generate(payload: dict[str, Any], *, stuck_hint: str | None = None, app_manifest: Any = None,
                 conversation: list[dict[str, Any]] | None = None, **_ignored: Any) -> tuple[Any, ...]:
        p = dict(payload)
        if conversation is None:
            p["step"] = 1  # iOSWorld starts a fresh conversation per task: reset our state too
        out = agent_step(
            p, call_model=call_model, state_dir=state_dir, manifest=app_manifest or manifest,
            prefer_ids=prefer_ids, note=stuck_hint, on_missing_tree=on_missing_tree,
        )
        # iOSWorld logs `conversation` as [{"role","text"}]; mirror a readable transcript.
        conv = list(conversation or [])
        conv.append({"role": "assistant", "text": out["summary"] or ""})
        return out["actions"], out["summary"], out, json.dumps(out), conv

    return generate


def compact_appium_args(
    *, tasks_file: str, run_dir: str, udid: str, app_manifest: str, device_name: str = "iPhone 17 Pro",
    platform_version: str = "", max_steps: int = 50, task_timeout: int = 360, evaluate: bool = False, no_reinstall: bool = False,
    no_reset: bool = False,
) -> list[str]:
    """argv for appium_agent.main(), mirroring scripts/run_task_by_id.sh plus --xml-agent (needed for rects)."""
    args = [
        "--tasks", tasks_file, "--udid", udid, "--device-name", device_name,
        "--app-manifest", app_manifest, "--inprocess", "--skip-erase", "--action-mode", "step",
        "--max-steps", str(max_steps), "--task-timeout", str(task_timeout), "--run-dir", run_dir,
        "--xml-agent", "--xml-no-screenshot",
    ]
    if platform_version:
        args += ["--platform-version", platform_version]
    if evaluate:
        args.append("--evaluate")
    if no_reinstall:  # caller (run_shard) resets only the changed apps between tasks; keys are still injected
        args.append("--no-reinstall")
    if no_reset:  # skip the per-task simulator shutdown+boot (kills WDA, ~2 min); app data is reset separately
        args.append("--no-reset")
    return args


def extract_task(tasks_json: str | os.PathLike[str], task_id: str, out_path: str | os.PathLike[str]) -> dict[str, Any]:
    """Write a one-task tasks file (same shape as run_task_by_id.sh does) and return the task."""
    data = json.loads(Path(tasks_json).read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise AdapterError(f"expected {tasks_json} to be a JSON array of tasks")
    task = next((t for t in data if t.get("name") == task_id or t.get("id") == task_id), None)
    if task is None:
        raise AdapterError(f"task id {task_id!r} not found in {tasks_json}")
    Path(out_path).write_text(json.dumps([task], indent=2), encoding="utf-8")
    return task


def harden_task_timeout(agent: Any) -> type[BaseException]:
    """Make iOSWorld's per-task timeout impossible to swallow.

    appium_agent arms `signal.alarm(--task-timeout)` and raises `TaskTimeout(Exception)`. When the alarm fires inside
    one of its broad `except Exception` blocks (e.g. observe() around the 60 s getPageSource wait) the timeout is logged
    as "getPageSource failed ... exceeded 420s timeout" and dropped; the alarm is one-shot, so the task then runs on
    until run_shard's wall-clock kill and leaves no trajectory.json. The handler raises, and `except TaskTimeout`
    catches, the module-global name, so rebinding it to a BaseException subclass routes every timeout to iOSWorld's
    own task_timeout path (status failed, trajectory + task.json written) without editing iOSWorld.
    """
    original = getattr(agent, "TaskTimeout", None)
    if isinstance(original, type) and not issubclass(original, Exception):
        return original  # already hardened
    doc = (original.__doc__ if isinstance(original, type) else None) or "Raised when a single task exceeds its timeout."
    hardened = type("TaskTimeout", (BaseException,), {"__doc__": doc, "__module__": getattr(agent, "__name__", None)})
    agent.TaskTimeout = hardened
    return hardened


def run_compact(iosworld_root: str | os.PathLike[str], appium_argv: Sequence[str], generator: Any) -> int:
    """Import iOSWorld's appium_agent, patch in `generator`, run it. Needs iOSWorld's own Python env."""
    import importlib

    scripts = str(Path(iosworld_root).resolve() / "scripts")
    if not Path(scripts, "appium_agent.py").is_file():
        raise AdapterError(f"{scripts}/appium_agent.py not found: is --iosworld-root an iOSWorld checkout?")
    sys.path.insert(0, scripts)
    lag = importlib.import_module("llm_action_generator")
    for name in _CU_DETECTORS:  # never divert into a CU/mobile_use path: our loop owns the model call
        if hasattr(lag, name):
            setattr(lag, name, lambda *_a, **_k: False)
    lag.generate_actions_inprocess = generator
    agent = importlib.import_module("appium_agent")
    harden_task_timeout(agent)
    sys.argv = ["appium_agent.py", *appium_argv]
    return int(agent.main() or 0)


def detect_booted_udid() -> str:
    """UDID of the first booted iPhone simulator (macOS only); '' if none/not available."""
    import subprocess

    try:
        out = subprocess.run(["xcrun", "simctl", "list", "devices", "booted", "-j"], capture_output=True,
                             text=True, check=True, timeout=30).stdout
        for devs in json.loads(out).get("devices", {}).values():
            for d in devs:
                if d.get("state") == "Booted" and "iPhone" in d.get("name", ""):
                    return str(d["udid"])
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return ""


# --------------------------------------------------------------------------------------------------
# Result collection (traces back into this repo)
# --------------------------------------------------------------------------------------------------

_KEEP_NAMES = ("trajectory.json", "events.jsonl", "ui.xml", "evaluation.json", "mcp_trajectory.json")
_SKIP_SUFFIXES = (".png", ".jpg", ".jpeg", ".mp4", ".mov")


def collect_results(run_dir: str | os.PathLike[str], out_tar: str | os.PathLike[str], *,
                    include_screenshots: bool = False, include_state: bool = True) -> list[str]:
    """Pack an iOSWorld results dir (+ phoneref agent-cmd state) into a .tar.gz; returns member names."""
    root = Path(run_dir).resolve()
    if not root.is_dir():
        raise AdapterError(f"run dir not found: {root}")
    members: list[Path] = []
    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        if p.suffix.lower() in _SKIP_SUFFIXES:
            if include_screenshots:
                members.append(p)
            continue
        if p.name in _KEEP_NAMES or p.suffix in (".json", ".jsonl", ".xml", ".txt", ".md"):
            if not include_state and "phoneref_state" in p.parts:
                continue
            members.append(p)
    names: list[str] = []
    with tarfile.open(out_tar, "w:gz") as tar:
        for p in members:
            arc = str(Path(root.name) / p.relative_to(root))
            tar.add(p, arcname=arc)
            names.append(arc)
    return names


# --------------------------------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------------------------------


def _caller_from_ns(ns: argparse.Namespace) -> Any:
    from phoneref import chat

    try:
        extra = chat.parse_extra_body(ns.extra_body)
    except ValueError as exc:  # includes json.JSONDecodeError
        raise AdapterError(f"--extra-body: {exc}") from exc
    return make_model_caller(ns.base_url, ns.model, api_key_env=ns.api_key_env, temperature=ns.temperature,
                             timeout=ns.timeout, seed=ns.seed, reasoning_effort=ns.reasoning_effort, extra_body=extra)


def _add_model_flags(p: argparse.ArgumentParser) -> None:
    p.add_argument("--missing-tree", choices=MISSING_TREE_MODES, default="ask",
                   help="step with no page source (iOSWorld's 60 s getPageSource timeout): ask = tell the model the "
                        "tree is unavailable, like iOSWorld's xml-agent (default); wait = blind wait(1.0), no model call")
    p.add_argument("--reasoning-effort", default="",
                   help="sent as chat_template_kwargs.reasoning_effort (e.g. none); default: not sent")
    p.add_argument("--extra-body", default="",
                   help='JSON object merged into every request, e.g. \'{"chat_template_kwargs":{"enable_thinking":false}}\'; '
                        "core fields (model/messages/tools/...) are protected")


def _cmd_convert_xml(ns: argparse.Namespace) -> int:
    screen = build_screen_from_file(ns.xml, include_hidden=ns.include_hidden)
    print(screen.text)
    return 0


def _cmd_agent_cmd(ns: argparse.Namespace) -> int:
    raw = sys.stdin.read()
    if not raw.strip():
        raise SystemExit("agent-cmd: no JSON payload on stdin")
    payload = json.loads(raw)
    caller = _caller_from_ns(ns)
    out = agent_step(payload, call_model=caller, state_dir=Path(ns.state_dir),
                     manifest=load_manifest(ns.app_manifest), prefer_ids=not ns.no_ids,
                     on_missing_tree=ns.missing_tree)
    sys.stdout.write(json.dumps(out) + "\n")
    return 0


def _cmd_native(ns: argparse.Namespace) -> int:
    cfg = NativeBridgeConfig(
        iosworld_root=Path(ns.iosworld_root), base_url=ns.base_url, model=ns.model,
        api_key_env=ns.api_key_env, max_steps=ns.max_steps, exclude_hidden=ns.exclude_hidden,
        allow_qwen_cu=ns.allow_qwen_cu,
    )
    print(cfg.describe(ns.task))
    if ns.run:
        import subprocess

        cmd = cfg.task_command(ns.task, ns.run_dir) if ns.task else cfg.suite_command(run_dir=ns.run_dir)
        return subprocess.call(cmd, env=cfg.env(), cwd=str(cfg.iosworld_root))  # noqa: S603
    return 0


def _cmd_compact(ns: argparse.Namespace) -> int:
    root = Path(ns.iosworld_root).resolve()
    run_dir = Path(ns.run_dir).resolve()
    run_dir.mkdir(parents=True, exist_ok=True)
    task_file = run_dir / "task.json"
    extract_task(ns.tasks_file or root / "tasks.json", ns.task, task_file)
    manifest_path = ns.app_manifest or str(root / "iphone" / "bootstrap" / ".app_manifest.json")
    udid = ns.udid or os.environ.get("SIMCTL_UDID") or detect_booted_udid()
    if not udid:
        raise AdapterError("no booted iPhone simulator found; boot one or pass --udid")
    argv = compact_appium_args(
        tasks_file=str(task_file), run_dir=str(run_dir), udid=udid, app_manifest=manifest_path,
        device_name=ns.device_name or os.environ.get("DEVICE_NAME", "iPhone 17 Pro"),
        platform_version=ns.platform_version or os.environ.get("PLATFORM_VERSION", ""),
        max_steps=ns.max_steps, task_timeout=ns.task_timeout, evaluate=ns.evaluate,
        no_reinstall=ns.no_reinstall, no_reset=ns.no_reset,
    )
    state_dir = Path(ns.state_dir) if ns.state_dir else run_dir / "phoneref_state"
    print(f"appium_agent.py {' '.join(shlex.quote(a) for a in argv)}")
    print(f"endpoint={ns.base_url} model={ns.model} state_dir={state_dir}")
    caller = _caller_from_ns(ns)  # validates --extra-body even for --print-only
    if ns.print_only:
        return 0
    gen = make_inprocess_generator(caller, state_dir, manifest=load_manifest(manifest_path), prefer_ids=not ns.no_ids,
                                   on_missing_tree=ns.missing_tree)
    return run_compact(root, argv, gen)


def _cmd_collect(ns: argparse.Namespace) -> int:
    names = collect_results(ns.run_dir, ns.out, include_screenshots=ns.screenshots)
    print(f"wrote {ns.out} ({len(names)} files)")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m phoneref.iosworld_adapter", description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("convert-xml", help="print the compact @eN snapshot for an XCUITest XML file")
    c.add_argument("xml")
    c.add_argument("--include-hidden", action="store_true")
    c.set_defaults(fn=_cmd_convert_xml)

    a = sub.add_parser("agent-cmd", help="stateful --agent-cmd for iOSWorld appium_agent.py (compact @eN mode)")
    a.add_argument("--base-url", required=True)
    a.add_argument("--model", required=True)
    a.add_argument("--api-key-env", default=None, help="name of env var holding the bearer token")
    a.add_argument("--state-dir", required=True)
    a.add_argument("--app-manifest", default=None, help="iOSWorld iphone/bootstrap/.app_manifest.json")
    a.add_argument("--temperature", type=float, default=0.0)
    a.add_argument("--seed", type=int, default=None)
    a.add_argument("--timeout", type=float, default=120.0)
    a.add_argument("--no-ids", action="store_true", help="always tap_xy instead of accessibility ids")
    _add_model_flags(a)
    a.set_defaults(fn=_cmd_agent_cmd)

    n = sub.add_parser("native", help="env + command for iOSWorld's own --xml-agent --xml-no-screenshot agent")
    n.add_argument("--iosworld-root", required=True)
    n.add_argument("--base-url", required=True)
    n.add_argument("--model", required=True)
    n.add_argument("--api-key-env", default=None)
    n.add_argument("--task", default=None, help="task id (e.g. clock-001); omit for the full suite")
    n.add_argument("--max-steps", type=int, default=50)
    n.add_argument("--run-dir", default=None)
    n.add_argument("--exclude-hidden", action="store_true")
    n.add_argument("--allow-qwen-cu", action="store_true")
    n.add_argument("--run", action="store_true", help="actually run it (default: just print)")
    n.set_defaults(fn=_cmd_native)

    m = sub.add_parser("compact", help="run one iOSWorld task with phoneref's compact @eN loop (in-process)")
    m.add_argument("--iosworld-root", required=True)
    m.add_argument("--task", required=True, help="task id, e.g. clock-001")
    m.add_argument("--tasks-file", default=None, help="default: <iosworld-root>/tasks.json")
    m.add_argument("--base-url", required=True)
    m.add_argument("--model", required=True)
    m.add_argument("--api-key-env", default=None)
    m.add_argument("--run-dir", required=True)
    m.add_argument("--state-dir", default=None, help="default: <run-dir>/phoneref_state (phoneref-format traces)")
    m.add_argument("--app-manifest", default=None)
    m.add_argument("--udid", default=None, help="default: $SIMCTL_UDID or first booted iPhone sim")
    m.add_argument("--device-name", default=None)
    m.add_argument("--platform-version", default=None)
    m.add_argument("--max-steps", type=int, default=50)
    m.add_argument("--task-timeout", type=int, default=360)
    m.add_argument("--evaluate", action="store_true", help="run iOSWorld's rubric judge (needs its judge key)")
    m.add_argument("--no-reinstall", action="store_true",
                   help="skip iOSWorld's per-task wipe+reseed of all 26 apps (run_shard resets only changed apps)")
    m.add_argument("--no-reset", action="store_true",
                   help="skip iOSWorld's per-task simulator shutdown+boot (keeps WebDriverAgent alive)")
    m.add_argument("--temperature", type=float, default=0.0)
    m.add_argument("--seed", type=int, default=None)
    m.add_argument("--timeout", type=float, default=120.0)
    m.add_argument("--no-ids", action="store_true")
    m.add_argument("--print-only", action="store_true")
    _add_model_flags(m)
    m.set_defaults(fn=_cmd_compact)

    k = sub.add_parser("collect", help="tar.gz an iOSWorld results dir (no screenshots by default)")
    k.add_argument("run_dir")
    k.add_argument("--out", required=True)
    k.add_argument("--screenshots", action="store_true")
    k.set_defaults(fn=_cmd_collect)
    return p


def main(argv: Sequence[str] | None = None) -> int:
    ns = build_parser().parse_args(argv)
    try:
        return int(ns.fn(ns))
    except AdapterError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
