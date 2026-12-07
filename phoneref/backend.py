"""Swappable PhoneBackend interface + real iOS `Derrors/iphone-control` adapter."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
import json
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
from typing import Any

from phoneref.schema import resolve_bundle_id, validate_tool_call
from phoneref.tree import INPUT_KINDS, Snapshot, parse_raw_tree, render_snapshot

logger = logging.getLogger(__name__)

DEFAULT_IPHONE_CONTROL_BIN = (
    os.environ.get("IPHONE_CONTROL_BIN")
    or shutil.which("iphone-control")
    or str(Path.home() / ".local/bin/iphone-control")
)


THEN_ELEMENTS_ENV = "PHONEREF_THEN_ELEMENTS"  # "off" forces the legacy status+list_elements path
_THEN_WORD = r"\bthen(?:_\w+)?\b"
_REJECT_WORD = r"(?:unknown|unexpected|invalid|unsupported|unrecognized|not supported|not allowed|not a valid)"
# Only an argument *rejection* mentioning `then` means the action never ran; any other error that happens to
# contain the word "then" is a real action failure and must not trigger the (re-executing) legacy fallback.
_THEN_ERROR_RE = re.compile(
    rf"{_REJECT_WORD}[^\n]*{_THEN_WORD}|{_THEN_WORD}[^\n]*{_REJECT_WORD}", re.IGNORECASE
)
_BUNDLE_ID_RE = re.compile(r"^[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+){2,}$")
_APP_SWITCHING_KINDS = frozenset({"Icon", "Link"})
_MAX_THEN_MISSES = 2  # unusable `then` responses tolerated before falling back for good


class BackendError(RuntimeError):
    """Raised when a backend action fails."""


@dataclass
class StepOutcome:
    """Result of executing one validated @eN tool call on a backend."""

    tool: str
    arguments: dict[str, Any]
    observation: str
    snapshot: Snapshot | None = None
    done: bool = False
    summary: str = ""
    asked_user: bool = False
    question: str = ""
    error: str = ""


class PhoneBackend(ABC):
    """Common interface implemented by both iPhoneSimulator and IphoneControlBackend."""

    @abstractmethod
    def snapshot(self, *, filter_text: str = "") -> Snapshot:
        """Return the current screen as a compact @eN Snapshot."""

    @abstractmethod
    def tap(self, ref: str) -> Snapshot:
        """Tap an interactive element by @eN ref and return the updated Snapshot."""

    @abstractmethod
    def type_text(
        self,
        ref: str,
        text: str,
        *,
        clear: bool = False,
        submit: bool = False,
    ) -> Snapshot:
        """Type text into an input element by @eN ref and return the updated Snapshot."""

    @abstractmethod
    def swipe(self, direction: str) -> Snapshot:
        """Swipe in one of ('up', 'down', 'left', 'right') and return updated Snapshot."""

    @abstractmethod
    def open_app(self, app: str) -> Snapshot:
        """Launch an app by name or bundle ID and return the updated Snapshot."""

    @abstractmethod
    def back(self) -> Snapshot:
        """Navigate back within the current app and return the updated Snapshot."""

    @abstractmethod
    def home(self) -> Snapshot:
        """Return to the Home Screen and return the updated Snapshot."""

    def execute(
        self,
        tool: str,
        arguments: dict[str, Any] | None = None,
        *,
        user_reply_fn: Any = None,
    ) -> StepOutcome:
        """Validate and dispatch any of the 9 phoneref @eN tools."""
        args = validate_tool_call(tool, arguments)
        if tool == "snapshot":
            snap = self.snapshot(filter_text=args.get("filter", ""))
            return StepOutcome(tool=tool, arguments=args, observation=snap.text, snapshot=snap)
        if tool == "tap":
            snap = self.tap(args["ref"])
            return StepOutcome(tool=tool, arguments=args, observation=snap.text, snapshot=snap)
        if tool == "type":
            snap = self.type_text(
                args["ref"],
                args["text"],
                clear=args.get("clear", False),
                submit=args.get("submit", False),
            )
            return StepOutcome(tool=tool, arguments=args, observation=snap.text, snapshot=snap)
        if tool == "swipe":
            snap = self.swipe(args["direction"])
            return StepOutcome(tool=tool, arguments=args, observation=snap.text, snapshot=snap)
        if tool == "open_app":
            snap = self.open_app(args["app"])
            return StepOutcome(tool=tool, arguments=args, observation=snap.text, snapshot=snap)
        if tool == "back":
            snap = self.back()
            return StepOutcome(tool=tool, arguments=args, observation=snap.text, snapshot=snap)
        if tool == "home":
            snap = self.home()
            return StepOutcome(tool=tool, arguments=args, observation=snap.text, snapshot=snap)
        if tool == "ask_user":
            question = args["question"]
            reply = user_reply_fn(question) if callable(user_reply_fn) else ""
            return StepOutcome(
                tool=tool,
                arguments=args,
                observation=f"USER_REPLY: {reply}" if reply else "WAITING_FOR_USER",
                asked_user=True,
                question=question,
            )
        if tool == "done":
            summary = args["summary"]
            return StepOutcome(
                tool=tool,
                arguments=args,
                observation=f"DONE: {summary}",
                done=True,
                summary=summary,
            )
        raise BackendError(f"Unhandled tool {tool!r}")


class IphoneControlBackend(PhoneBackend):
    """Real iPhone backend wrapping `Derrors/iphone-control mcp` over stdio."""

    def __init__(
        self,
        binary: str = DEFAULT_IPHONE_CONTROL_BIN,
        *,
        lang: str = "en",
        element_limit: int = 150,
        screen_w: int = 393,
        screen_h: int = 852,
        then_elements: str | None = None,
        settle: float = 0.4,
        launch_settle: float = 1.2,
        settle_polls: int = 2,
        settle_interval: float = 0.25,
        compact_ax: bool | None = None,
    ) -> None:
        """`then_elements`: "auto" (default) asks each action tool for the post-action element list via
        `then: "elements"` and falls back to status+list_elements when the server rejects it or returns nothing
        parseable; "off" (or env PHONEREF_THEN_ELEMENTS=off) always uses the legacy path.

        `settle` is the server-side `then_settle` (and the legacy pre-snapshot sleep). If the screen is still
        identical to the pre-action one afterwards, re-list up to `settle_polls` times, `settle_interval` apart.
        """
        self.binary = binary
        self.lang = lang
        self.element_limit = element_limit
        self.screen_w = screen_w
        self.screen_h = screen_h
        self._proc: subprocess.Popen[str] | None = None
        self._next_id = 1
        self._last_snapshot: Snapshot | None = None
        self._keyboard_visible = False
        self._last_typed_sig: tuple[str, str, str, str] | None = None
        mode = (then_elements or os.environ.get(THEN_ELEMENTS_ENV) or "auto").strip().lower()
        if mode in ("0", "false", "no"):
            mode = "off"
        if mode not in ("auto", "off"):
            raise ValueError(f"then_elements must be 'auto' or 'off', got {mode!r}")
        self._then_enabled = mode == "auto"
        self._then_misses = 0
        self.settle = settle
        self.launch_settle = launch_settle
        self.settle_polls = max(0, settle_polls)
        self.settle_interval = settle_interval
        self.compact_ax = compact_ax

    @property
    def then_elements_active(self) -> bool:
        """False once `then: "elements"` was disabled (config, or the server rejected/ignored it)."""
        return self._then_enabled

    def __enter__(self) -> "IphoneControlBackend":
        self.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def start(self) -> None:
        if self._proc is not None:
            return
        env = os.environ.copy()
        env["IPHONE_CONTROL_LANG"] = self.lang
        self._proc = subprocess.Popen(
            [self.binary, "mcp"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            env=env,
        )
        self._request(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "phoneref", "version": "0.1.0"},
            },
        )
        self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def close(self) -> None:
        if self._proc is not None:
            try:
                if self._proc.stdin:
                    self._proc.stdin.close()
                self._proc.wait(timeout=5)
            except Exception:
                self._proc.kill()
            finally:
                self._proc = None

    def _send(self, payload: dict[str, Any]) -> None:
        if self._proc is None or self._proc.stdin is None:
            self.start()
        assert self._proc is not None and self._proc.stdin is not None
        self._proc.stdin.write(json.dumps(payload) + "\n")
        self._proc.stdin.flush()

    def _request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        req_id = self._next_id
        self._next_id += 1
        self._send({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params or {}})
        assert self._proc is not None and self._proc.stdout is not None
        while True:
            line = self._proc.stdout.readline()
            if not line:
                err = self._proc.stderr.read() if self._proc.stderr else ""
                raise BackendError(f"iphone-control mcp exited unexpectedly: {err.strip()}")
            line = line.strip()
            if not line:
                continue
            msg = json.loads(line)
            if msg.get("id") == req_id:
                if "error" in msg:
                    raise BackendError(f"iphone-control error: {msg['error']}")
                return msg["result"]

    def _call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> str:
        res = self._request("tools/call", {"name": name, "arguments": arguments or {}})
        texts = [c.get("text", "") for c in res.get("content", []) if c.get("type") == "text"]
        combined = "\n".join(t for t in texts if t)
        if res.get("isError"):
            raise BackendError(f"{name} failed: {combined}")
        return combined

    def _foreground_bundle(self) -> str:
        raw = self._call_tool("iphone_status")
        for line in raw.splitlines():
            if line.lower().startswith("foreground app:"):
                return line.split(":", 1)[1].strip()
        return "unknown"

    def _build_snapshot(self, raw: str, fg: str, filter_text: str = "") -> Snapshot:
        has_keys = any(line.lstrip().startswith("Key ") for line in raw.splitlines())
        if not filter_text or has_keys:
            self._keyboard_visible = has_keys
        snap = render_snapshot(
            raw,
            bundle_id=fg,
            filter_text=filter_text,
            compact=self.compact_ax,
            screen_w=self.screen_w,
            screen_h=self.screen_h,
        )
        self._last_snapshot = snap
        return snap

    def _list_raw(self, filter_text: str = "") -> str:
        args: dict[str, Any] = {"limit": self.element_limit}
        if filter_text:
            args["filter"] = filter_text
        return self._call_tool("iphone_list_elements", args)

    def snapshot(self, *, filter_text: str = "") -> Snapshot:
        fg = self._foreground_bundle()
        return self._build_snapshot(self._list_raw(filter_text), fg, filter_text)

    def _disable_then(self, why: str) -> None:
        if self._then_enabled:
            logger.warning("iphone-control `then: elements` disabled: %s", why)
        self._then_enabled = False

    def _snapshot_from_then(self, out: str, bundle: str | None, refresh_bundle: bool = False) -> Snapshot | None:
        """Snapshot from a `then: "elements"` response, or None when it held no parseable elements."""
        elements = parse_raw_tree(out)
        if not elements:
            return None
        prev = None if refresh_bundle or not self._last_snapshot else self._last_snapshot.bundle_id
        fg = bundle or prev or self._foreground_bundle()
        if len(elements) > self.element_limit:
            has_keys = any(el.kind == "Key" for el in elements)
            out = "\n".join(el.to_raw_line() for el in elements[: self.element_limit])
            snap = self._build_snapshot(out, fg)
            self._keyboard_visible = has_keys
            return snap
        return self._build_snapshot(out, fg)

    def _act(
        self,
        tool: str,
        arguments: dict[str, Any],
        *,
        bundle: str | None = None,
        refresh_bundle: bool = False,
        settle: float | None = None,
        legacy_args: dict[str, Any] | None = None,
    ) -> Snapshot:
        """Run an action tool and return the settled post-action Snapshot.

        Fast path: one call with `then: "elements"` returns the new element list, so there is no
        iphone_status / iphone_list_elements round trip. `bundle` is the known foreground app after the action;
        when None the previous snapshot's app is assumed, or iphone_status is asked when `refresh_bundle`.
        `legacy_args` are extra arguments for the non-`then` path (open_app keeps its server-side launch settle).
        """
        settle = self.settle if settle is None else settle
        before = self._last_snapshot.text if self._last_snapshot else None
        snap: Snapshot | None = None
        sent = False
        if self._then_enabled:
            try:
                out = self._call_tool(tool, {**arguments, "then": "elements", "then_settle": settle})
                sent = True
            except BackendError as exc:
                if not _THEN_ERROR_RE.search(str(exc)):
                    raise
                # The server rejected the `then` argument itself, so the action did not run: use the legacy path.
                self._disable_then(str(exc))
            if sent:
                snap = self._snapshot_from_then(out, bundle, refresh_bundle)
                if snap is None:
                    self._then_misses += 1
                    if self._then_misses >= _MAX_THEN_MISSES:
                        self._disable_then("responses held no parseable elements")
                else:
                    self._then_misses = 0
        if not sent:
            self._call_tool(tool, {**arguments, **(legacy_args or {})})
            if not legacy_args:
                time.sleep(settle)
        if snap is None:
            snap = self.snapshot()
        return self._settled(snap, before)

    def _settled(self, snap: Snapshot, before: str | None) -> Snapshot:
        """Bounded re-poll while the screen is still identical to the pre-action one (animation not started)."""
        polls = 0
        while before is not None and snap.text == before and polls < self.settle_polls:
            time.sleep(self.settle_interval)
            snap = self._build_snapshot(self._list_raw(), snap.bundle_id)
            polls += 1
        return snap

    def _resolve_ref(self, ref: str):
        if self._last_snapshot is None:
            self.snapshot()
        assert self._last_snapshot is not None
        return self._last_snapshot.get(ref)

    def tap(self, ref: str) -> Snapshot:
        el = self._resolve_ref(ref)
        self._last_typed_sig = None
        # Taps on app icons/links (or anything from the Home Screen) can switch the foreground app.
        prev = self._last_snapshot.bundle_id if self._last_snapshot else ""
        switches = el.kind in _APP_SWITCHING_KINDS or prev == "com.apple.springboard"
        return self._act("iphone_tap", {"x": el.x, "y": el.y}, refresh_bundle=switches)

    def _field_has_typed(self, el: Any, text: str, clear: bool) -> bool:
        """True when a fresh tree shows `text` already typed into the field matching `el` (idempotent retry).

        Raises BackendError if the tree cannot be read: retyping blind could duplicate the text.
        """
        if not text:
            return False
        fresh = parse_raw_tree(self._list_raw())
        before = "" if el.value == el.label else el.value  # placeholder text is not typed content
        for cand in fresh:
            if cand.kind != el.kind or cand.kind not in INPUT_KINDS:
                continue
            if el.element_id and cand.element_id != el.element_id:
                continue
            if cand.label != el.label:
                continue
            if clear:
                return cand.value == text
            return cand.value.endswith(text) and cand.value != before
        return False

    def type_text(
        self,
        ref: str,
        text: str,
        *,
        clear: bool = False,
        submit: bool = False,
    ) -> Snapshot:
        el = self._resolve_ref(ref)
        snap = self._last_snapshot
        inputs_on_screen = [e for e in (snap.elements if snap else []) if e.kind in INPUT_KINDS]
        sig = (snap.bundle_id if snap else "", el.kind, el.label, el.element_id)
        already_focused = (
            not clear
            and self._keyboard_visible
            and el.kind in INPUT_KINDS
            and (len(inputs_on_screen) == 1 or self._last_typed_sig == sig)
        )
        tap_x, tap_y = el.x, el.y
        if not clear and el.value and el.w >= 40:
            # Avoid tapping dead center on non-empty fields: in rich-text composers (Slack @mentions,
            # Mail replies) a center tap selects an existing pill/word so the subsequent paste overwrites it.
            if el.kind in ("SearchField", "TextField"):
                # Single-line fields show a clear (x) button at the right edge; tap left of center instead.
                tap_x = el.x - int(el.w * 0.25)
            else:
                tap_x = el.x + min(el.w // 2 - 12, int(el.w * 0.42))

        # iphone-control has no key-press tool; replace=True empties the field first, submit=True presses Return.
        if already_focused:
            try:
                result = self._act("iphone_type_text", {"text": text, "replace": False, "submit": submit})
            except BackendError as first_error:
                # The failed call may still have typed: only retype when the field does not show the text yet.
                try:
                    typed_already = self._field_has_typed(el, text, clear=False)
                except BackendError:
                    raise first_error from None  # cannot tell: do not risk duplicating the text
                if typed_already:
                    if submit:
                        try:
                            self._call_tool("iphone_type_text", {"text": "", "replace": False, "submit": True})
                        except BackendError:
                            pass  # best effort: the model sees the screen and can press Return itself
                    result = self.snapshot()
                else:
                    self._call_tool("iphone_tap", {"x": tap_x, "y": tap_y})
                    time.sleep(0.3)
                    result = self._act("iphone_type_text", {"text": text, "replace": False, "submit": submit})
        else:
            # Tap to focus: iphone_type_text types into the focused field and fails when no keyboard is up.
            self._call_tool("iphone_tap", {"x": tap_x, "y": tap_y})
            time.sleep(0.3)
            result = self._act("iphone_type_text", {"text": text, "replace": clear, "submit": submit})
        self._last_typed_sig = None if submit else sig
        return result

    def swipe(self, direction: str) -> Snapshot:
        self._last_typed_sig = None
        cx, cy = self.screen_w // 2, self.screen_h // 2
        if direction == "up":
            coords = (cx, int(self.screen_h * 0.72), cx, int(self.screen_h * 0.28))
        elif direction == "down":
            coords = (cx, int(self.screen_h * 0.28), cx, int(self.screen_h * 0.72))
        elif direction == "left":
            coords = (int(self.screen_w * 0.82), cy, int(self.screen_w * 0.18), cy)
        else:
            coords = (int(self.screen_w * 0.18), cy, int(self.screen_w * 0.82), cy)
        return self._act(
            "iphone_swipe",
            {
                "from_x": coords[0],
                "from_y": coords[1],
                "to_x": coords[2],
                "to_y": coords[3],
                "seconds": 0.35,
            },
        )

    def open_app(self, app: str) -> Snapshot:
        if not isinstance(app, str):
            raise ValueError("app must be a non-empty app name or bundle ID")
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in app):
            raise ValueError("app must not contain control characters")
        cleaned = app.strip()
        if not cleaned or cleaned in (".", ".."):
            raise ValueError("app must be a non-empty app name or bundle ID")
        try:
            target = resolve_bundle_id(cleaned)
        except ValueError:
            # Third-party or non-simulated iOS apps (e.g. Slack, Gmail, News):
            # iphone_launch_app resolves display names natively on the device.
            target = cleaned
        if target == "com.apple.springboard":
            return self.home()
        self._last_typed_sig = None
        resolved = bool(_BUNDLE_ID_RE.match(target))
        # A resolved bundle ID is the foreground app afterwards; a display name needs one iphone_status call.
        return self._act(
            "iphone_launch_app",
            {"app": target},
            bundle=target if resolved else None,
            refresh_bundle=not resolved,
            settle=self.launch_settle,
            legacy_args={"then": "none", "then_settle": self.launch_settle},
        )

    def back(self) -> Snapshot:
        self._last_typed_sig = None
        if self._last_snapshot is None:
            self.snapshot()
        assert self._last_snapshot is not None
        for el in self._last_snapshot.refs.values():
            if el.element_id == "BackButton" or el.label in ("Back", "Cancel", "close"):
                return self._act("iphone_tap", {"x": el.x, "y": el.y}, refresh_bundle=True)
        # Fallback: iOS left-edge swipe back
        return self._act(
            "iphone_swipe",
            {"from_x": 10, "from_y": self.screen_h // 2, "to_x": 260, "to_y": self.screen_h // 2, "seconds": 0.3},
            refresh_bundle=True,
        )

    def home(self) -> Snapshot:
        self._last_typed_sig = None
        return self._act("iphone_press_button", {"button": "home"}, bundle="com.apple.springboard")
