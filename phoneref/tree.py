"""Parser and compact @eN-ref renderer grounded in real iOS 27.2.1 snapshots.

Parses raw `iphone_list_elements` output from `Derrors/iphone-control`:
    Kind "Label" [id="..."] [value="..."] @(x,y) WxH
and renders compact @eN-ref text for Inkling-2-Mini while retaining an exact
ref -> Element lookup table for execution on either the simulator or real iOS.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import os
import re
from typing import Iterable

from phoneref.schema import BUNDLE_TO_APP_NAME

# Matches lines emitted by `iphone-control`'s `iphone_list_elements`:
#   Button "Wi-Fi, HomeWiFi-5G" id="com.apple.settings.wifi" @(196,568) 361x51
#   Switch "Airplane Mode" id="com.apple.settings.airplaneMode" value="0" @(196,518) 361x51
#   StaticText "Settings" @(80,138) 129x40
# Some cloud-phone dumps give centers only and may carry
# `selected` / `disabled` flags:
#   Button "Done" disabled @(355,97)
# A missing size parses as 0x0, meaning unknown; a missing label parses as "".
RAW_LINE_RE = re.compile(
    r'^(?P<kind>[A-Za-z0-9_]+)(?:\s+"(?P<label>(?:[^"\\]|\\.)*)")?'
    r'(?:\s+id="(?P<element_id>(?:[^"\\]|\\.)*)")?'
    r'(?:\s+value="(?P<value>(?:[^"\\]|\\.)*)")?'
    r'(?P<flags>(?:\s+(?:selected|disabled))*)'
    r'\s+@\((?P<x>-?\d+),(?P<y>-?\d+)\)(?:\s+(?P<w>\d+)x(?P<h>\d+))?\s*$'
)

INTERACTIVE_KINDS = frozenset(
    {
        "Button",
        "Icon",
        "Switch",
        "TextField",
        "TextView",
        "SearchField",
        "Slider",
        "PickerWheel",
        "Cell",
        "Link",
    }
)

INPUT_KINDS = frozenset({"TextField", "TextView", "SearchField"})

# Keyboard / system chrome noise present in real iOS 27.2.1 dumps that bloats
# prompts without helping phone-use tasks.
NOISE_LABELS = frozenset(
    {
        "Activate to dismiss pop-up window.",
        "Sheet Grabber",
        "Next keyboard",
        "Dictate with Hex",
        "NOTIFICATION_LIST_DISPLAY_STYLE_CELL",
    }
)
NOISE_IDS = frozenset({"dictation"})
# Software keyboard keys (q..p, space, shift, return, ...). The agent never taps them: text goes through
# `type` (with submit=true to press Return), and the simulator has no keyboard, so dropping every Key keeps
# real and simulated screens identical (~30 lines per keyboard screen).
NOISE_KINDS = frozenset({"Key"})
KEYBOARD_SUGGESTIONS = frozenset({"I", "The", "I’m", "I'm"})


@dataclass(frozen=True)
class Element:
    """Single accessibility-tree element parsed from `iphone_list_elements`."""

    kind: str
    label: str
    x: int
    y: int
    w: int
    h: int
    element_id: str = ""
    value: str = ""
    ref: str = ""
    selected: bool = False
    disabled: bool = False

    @property
    def interactive(self) -> bool:
        if self.kind in INTERACTIVE_KINDS:
            return True
        if self.kind == "Other" and self.value in (
            "Off",
            "On",
            "0",
            "1",
            "Off, Collapsed",
            "On, Expanded",
            "Collapsed",
            "Expanded",
        ):
            return True
        return False

    @property
    def is_input(self) -> bool:
        return self.kind in INPUT_KINDS

    def to_raw_line(self) -> str:
        """Format back to canonical `iphone_list_elements` line syntax."""
        esc_label = self.label.replace('"', '\\"')
        parts = [f'{self.kind} "{esc_label}"']
        if self.element_id:
            esc_id = self.element_id.replace('"', '\\"')
            parts.append(f'id="{esc_id}"')
        if self.value != "":
            esc_val = self.value.replace('"', '\\"')
            parts.append(f'value="{esc_val}"')
        if self.selected:
            parts.append("selected")
        if self.disabled:
            parts.append("disabled")
        pos = f"@({self.x},{self.y})"
        parts.append(f"{pos} {self.w}x{self.h}" if self.w or self.h else pos)
        return " ".join(parts)


@dataclass
class Snapshot:
    """Parsed accessibility tree with assigned @eN refs and compact text rendering."""

    bundle_id: str
    screen: str
    elements: list[Element]
    refs: dict[str, Element] = field(default_factory=dict)
    text: str = ""
    scroll_hint: str = ""
    raw_text: str = ""

    def get(self, ref: str) -> Element:
        if ref not in self.refs:
            available = ", ".join(list(self.refs)[:10])
            suffix = "..." if len(self.refs) > 10 else ""
            raise KeyError(f"Unknown ref {ref!r} on screen {self.screen!r}. Available: {available}{suffix}")
        return self.refs[ref]


def _is_noise(el: Element) -> bool:
    if el.kind in NOISE_KINDS:
        return True
    if el.label in NOISE_LABELS:
        return True
    if el.element_id in NOISE_IDS:
        return True
    # Keyboard predictive text strip sits around y=540..560 on 393x852 iPhone 14 Pro
    if el.kind == "Button" and el.label in KEYBOARD_SUGGESTIONS and 520 <= el.y <= 575:
        return True
    # Standalone keyboard dictation button in search bars/keyboards
    if el.kind == "Button" and el.label == "Dictate" and el.w <= 70:
        return True
    return False


COMPACT_AX_ENV = "PHONEREF_COMPACT_AX"


def compact_ax_default() -> bool:
    """`--compact-ax` default: off, unless PHONEREF_COMPACT_AX is 1/true/yes/on."""
    return os.environ.get(COMPACT_AX_ENV, "").strip().lower() in ("1", "true", "yes", "on")


_DUP_PX = 12


def _fully_offscreen(el: Element, screen_w: int, screen_h: int) -> bool:
    half_w, half_h = el.w // 2, el.h // 2
    return (
        el.x + half_w < 0
        or el.x - half_w > screen_w
        or el.y + half_h < 0
        or el.y - half_h > screen_h
    )


def prune_noise_elements(
    elements: Iterable[Element],
    *,
    screen_w: int = 393,
    screen_h: int = 852,
) -> list[Element]:
    """Drop clearly-noise *non-interactive* nodes; every interactive element (every future @eN) is kept.

    Pruned: unlabeled+valueless text/containers, fully off-screen text, and static text that repeats an
    earlier text line or equals the label of the interactive element just before it. Ref numbering is
    unaffected because refs are only assigned to interactive elements.
    """
    out: list[Element] = []
    seen_text: dict[tuple[str, str, str], list[tuple[int, int]]] = {}
    prev_interactive_label = ""
    for el in elements:
        if el.interactive:
            out.append(el)
            prev_interactive_label = el.label
            continue
        if not el.label.strip() and not el.value.strip():
            continue
        if _fully_offscreen(el, screen_w, screen_h):
            continue
        key = (el.kind, el.label, el.value)
        # Duplicate = same node reported twice (same text at ~the same spot), not a repeated chat bubble/price.
        if any(abs(el.x - x) <= _DUP_PX and abs(el.y - y) <= _DUP_PX for x, y in seen_text.get(key, ())):
            continue
        if el.label and el.label == prev_interactive_label and not el.value:
            continue
        seen_text.setdefault(key, []).append((el.x, el.y))
        out.append(el)
        prev_interactive_label = ""
    return out


_LINE_START_RE = re.compile(r'^[A-Za-z0-9_]+\s+"')
_MAX_CONTINUATION_LINES = 10


def _unwrap(text: str) -> str:
    return text.replace('\\"', '"').replace("\n", " ")


def parse_raw_tree(raw_text: str) -> list[Element]:
    """Parse raw `iphone_list_elements` text into Element objects.

    A label or value can contain a line break (e.g. a Mail body "Sent from my iPhone\nOn Dec 3, ..."), which
    `iphone_list_elements` prints as-is. Such lines are joined until the element line is complete, and the
    break becomes a space, so one element always renders as one line.
    """
    elements: list[Element] = []
    pending: list[str] = []
    for raw_line in raw_text.splitlines():
        if pending and RAW_LINE_RE.match(raw_line.strip()):
            pending = []  # a complete element line: the pending one was never going to close
        if pending:
            pending.append(raw_line)
            line = "\n".join(pending).strip()
            if not RAW_LINE_RE.match(line) and len(pending) <= _MAX_CONTINUATION_LINES:
                continue
            pending = []
        else:
            line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith("["):
            continue
        m = RAW_LINE_RE.match(line)
        if not m:
            if _LINE_START_RE.match(line) and "\n" not in line:
                pending = [raw_line]
            continue
        elements.append(
            Element(
                kind=m.group("kind"),
                label=_unwrap(m.group("label") or ""),
                element_id=(m.group("element_id") or "").replace('\\"', '"'),
                value=_unwrap(m.group("value") or ""),
                x=int(m.group("x")),
                y=int(m.group("y")),
                w=int(m.group("w") or 0),
                h=int(m.group("h") or 0),
                selected="selected" in m.group("flags").split(),
                disabled="disabled" in m.group("flags").split(),
            )
        )
    return elements


def _format_flags(el: Element, rendered_value: str) -> str:
    """` [disabled]` / ` [selected]`, skipping `selected` when the value already rendered it."""
    out = ""
    if el.selected and "[selected]" not in rendered_value:
        out += " [selected]"
    if el.disabled:
        out += " [disabled]"
    return out


def _format_value(el: Element) -> str:
    val = el.value
    if val == "":
        return ""
    if el.kind == "Switch":
        if val in ("1", "true", "True", "On", "on"):
            return " [on]"
        if val in ("0", "false", "False", "Off", "off"):
            return " [off]"
        return f" [{val}]"
    if el.kind == "Button" and val in ("0", "1"):
        return " [selected]" if val == "1" else ""
    if el.kind in INPUT_KINDS:
        # Don't repeat placeholder if value == label
        if val == el.label:
            return ""
        return f' val="{val}"'
    return f' ({val})'


def render_snapshot(
    raw_text_or_elements: str | Iterable[Element],
    *,
    bundle_id: str = "unknown",
    screen: str = "",
    scroll_hint: str = "",
    filter_text: str = "",
    drop_noise: bool = True,
    include_debug_header: bool = False,
    compact: bool | None = None,
    screen_w: int = 393,
    screen_h: int = 852,
) -> Snapshot:
    """Build a Snapshot with sequential @eN refs and compact text output.

    By default emits only `app: <AppName>` so the Python simulator and real
    iOS `iphone-control` backend produce identical headers (zero train/serve skew).

    `compact=True` (`--compact-ax`) additionally prunes noise text nodes via `prune_noise_elements`;
    `None` follows PHONEREF_COMPACT_AX (default off), so base vs ablated runs stay comparable.
    """
    if isinstance(raw_text_or_elements, str):
        raw_text = raw_text_or_elements
        parsed = parse_raw_tree(raw_text)
    else:
        parsed = list(raw_text_or_elements)
        raw_text = "\n".join(el.to_raw_line() for el in parsed)

    flt = filter_text.strip().lower()
    app_name = BUNDLE_TO_APP_NAME.get(bundle_id, bundle_id)
    header_parts = [f"app: {app_name}"]
    if include_debug_header:
        if screen:
            header_parts.append(f"screen: {screen}")
        if scroll_hint:
            header_parts.append(f"scroll: {scroll_hint}")

    lines: list[str] = [" | ".join(header_parts)]
    refs: dict[str, Element] = {}
    out_elements: list[Element] = []
    next_ref = 1

    if compact is None:
        compact = compact_ax_default()
    if compact:
        kept = [el for el in parsed if not (drop_noise and _is_noise(el))]
        if flt:
            kept = [
                el for el in kept
                if flt in f"{el.kind} {el.label} {el.value} {el.element_id}".lower()
            ]
        parsed = prune_noise_elements(kept, screen_w=screen_w, screen_h=screen_h)

    for el in parsed:
        if drop_noise and _is_noise(el):
            continue
        if flt:
            hay = f"{el.kind} {el.label} {el.value} {el.element_id}".lower()
            if flt not in hay:
                continue
        if el.interactive:
            ref = f"@e{next_ref}"
            next_ref += 1
            el_with_ref = Element(
                kind=el.kind,
                label=el.label,
                x=el.x,
                y=el.y,
                w=el.w,
                h=el.h,
                element_id=el.element_id,
                value=el.value,
                ref=ref,
                selected=el.selected,
                disabled=el.disabled,
            )
            refs[ref] = el_with_ref
            out_elements.append(el_with_ref)
            val_s = _format_value(el)
            lines.append(f'{ref} {el.kind} "{el.label}"{val_s}{_format_flags(el, val_s)}')
        else:
            out_elements.append(el)
            val_s = _format_value(el)
            lines.append(f'text "{el.label}"{val_s}{_format_flags(el, val_s)}')

    return Snapshot(
        bundle_id=bundle_id,
        screen=screen or app_name,
        elements=out_elements,
        refs=refs,
        text="\n".join(lines),
        scroll_hint=scroll_hint,
        raw_text=raw_text,
    )
