"""Compact 9-tool @eN-ref schema for phoneref (model-facing interface).

All 9 tools are designed to work identically against both the stateful Python
iPhone simulator (training/eval) and `Derrors/iphone-control` (real iPhone).
"""

from __future__ import annotations

import re
from typing import Any

REF_RE = re.compile(r"^@e[1-9]\d*$")
VALID_SWIPE_DIRECTIONS = ("up", "down", "left", "right")

APP_BUNDLES: dict[str, str] = {
    "home": "com.apple.springboard",
    "springboard": "com.apple.springboard",
    "messages": "com.apple.MobileSMS",
    "mail": "com.apple.mobilemail",
    "calendar": "com.apple.mobilecal",
    "contacts": "com.apple.MobileAddressBook",
    "notes": "com.apple.mobilenotes",
    "reminders": "com.apple.reminders",
    "settings": "com.apple.Preferences",
    "clock": "com.apple.mobiletimer",
    "phone": "com.apple.mobilephone",
    "weather": "com.apple.weather",
    "maps": "com.apple.Maps",
}

BUNDLE_TO_APP_NAME: dict[str, str] = {
    "com.apple.springboard": "Home",
    "com.apple.MobileSMS": "Messages",
    "com.apple.mobilemail": "Mail",
    "com.apple.mobilecal": "Calendar",
    "com.apple.MobileAddressBook": "Contacts",
    "com.apple.mobilenotes": "Notes",
    "com.apple.reminders": "Reminders",
    "com.apple.Preferences": "Settings",
    "com.apple.mobiletimer": "Clock",
    "com.apple.mobilephone": "Phone",
    "com.apple.weather": "Weather",
    "com.apple.Maps": "Maps",
}


def resolve_bundle_id(app: str) -> str:
    """Resolve a human app name or bundle ID to a canonical iOS bundle ID."""
    cleaned = app.strip()
    if not cleaned:
        raise ValueError("app must be a non-empty app name or bundle ID")
    lower = cleaned.lower()
    if lower in APP_BUNDLES:
        return APP_BUNDLES[lower]
    if cleaned in BUNDLE_TO_APP_NAME or "." in cleaned:
        return cleaned
    raise ValueError(
        f"Unknown app {app!r}. Known apps: {', '.join(sorted(k for k in APP_BUNDLES if k != 'springboard'))}"
    )


TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "snapshot",
            "description": "Return the current screen as a compact @eN-ref accessibility tree.",
            "parameters": {
                "type": "object",
                "properties": {
                    "filter": {
                        "type": "string",
                        "description": "Optional case-insensitive substring to filter elements.",
                    }
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "tap",
            "description": "Tap an interactive element by its @eN ref from the latest snapshot.",
            "parameters": {
                "type": "object",
                "properties": {
                    "ref": {
                        "type": "string",
                        "pattern": r"^@e[1-9]\d*$",
                        "description": "Element reference such as @e1 or @e12.",
                    }
                },
                "required": ["ref"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "type",
            "description": "Type text into an input element (@eN ref).",
            "parameters": {
                "type": "object",
                "properties": {
                    "ref": {
                        "type": "string",
                        "pattern": r"^@e[1-9]\d*$",
                        "description": "Input element reference such as @e3.",
                    },
                    "text": {
                        "type": "string",
                        "description": "Text to enter into the field.",
                    },
                    "clear": {
                        "type": "boolean",
                        "description": "If true, clear existing text before typing.",
                        "default": False,
                    },
                    "submit": {
                        "type": "boolean",
                        "description": "If true, press Return/Search after typing.",
                        "default": False,
                    },
                },
                "required": ["ref", "text"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "swipe",
            "description": "Scroll or swipe the current screen in a direction.",
            "parameters": {
                "type": "object",
                "properties": {
                    "direction": {
                        "type": "string",
                        "enum": list(VALID_SWIPE_DIRECTIONS),
                        "description": "Swipe direction: up (scroll down), down (scroll up), left, or right.",
                    }
                },
                "required": ["direction"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "open_app",
            "description": "Launch an iOS app by name (e.g. Messages, Settings, Calendar) or bundle ID.",
            "parameters": {
                "type": "object",
                "properties": {
                    "app": {
                        "type": "string",
                        "description": "App name or iOS bundle ID.",
                    }
                },
                "required": ["app"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "back",
            "description": "Navigate back to the previous screen in the current app.",
            "parameters": {
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "home",
            "description": "Return to the iOS Home Screen.",
            "parameters": {
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "ask_user",
            "description": (
                "Ask the user for missing information, disambiguation, or explicit confirmation "
                "before destructive, irreversible, or ambiguous actions."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "question": {
                        "type": "string",
                        "description": "Concise question for the user.",
                    }
                },
                "required": ["question"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "done",
            "description": "Complete the task and return a concise summary of what was done.",
            "parameters": {
                "type": "object",
                "properties": {
                    "summary": {
                        "type": "string",
                        "description": "Concise final summary for the caller.",
                    }
                },
                "required": ["summary"],
                "additionalProperties": False,
            },
        },
    },
]

TOOL_NAMES: tuple[str, ...] = tuple(t["function"]["name"] for t in TOOL_SCHEMAS)
_SCHEMA_BY_NAME: dict[str, dict[str, Any]] = {
    t["function"]["name"]: t["function"]["parameters"] for t in TOOL_SCHEMAS
}


class SchemaValidationError(ValueError):
    """Raised when a model tool call violates the phoneref @eN schema."""


def validate_tool_call(name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """Validate and normalize a tool call against the 9-tool @eN schema.

    Returns a clean copy of arguments with defaults applied.
    """
    if name not in _SCHEMA_BY_NAME:
        raise SchemaValidationError(f"Unknown tool {name!r}. Valid tools: {', '.join(TOOL_NAMES)}")
    args = dict(arguments or {})
    spec = _SCHEMA_BY_NAME[name]
    props = spec.get("properties", {})
    required = spec.get("required", [])

    unknown = sorted(set(args) - set(props))
    if unknown:
        raise SchemaValidationError(f"Tool {name!r} received unexpected arguments: {', '.join(unknown)}")
    for req in required:
        if req not in args or args[req] is None:
            raise SchemaValidationError(f"Tool {name!r} missing required argument {req!r}")

    if name == "snapshot":
        flt = args.get("filter", "")
        if not isinstance(flt, str):
            raise SchemaValidationError("snapshot.filter must be a string")
        return {"filter": flt} if flt else {}

    if name == "tap":
        ref = args["ref"]
        if not isinstance(ref, str) or not REF_RE.match(ref):
            raise SchemaValidationError(f"tap.ref must match @eN (e.g. @e1), got {ref!r}")
        return {"ref": ref}

    if name == "type":
        ref = args["ref"]
        text = args["text"]
        clear = args.get("clear", False)
        submit = args.get("submit", False)
        if not isinstance(ref, str) or not REF_RE.match(ref):
            raise SchemaValidationError(f"type.ref must match @eN (e.g. @e1), got {ref!r}")
        if not isinstance(text, str):
            raise SchemaValidationError("type.text must be a string")
        if not isinstance(clear, bool):
            raise SchemaValidationError("type.clear must be a boolean")
        if not isinstance(submit, bool):
            raise SchemaValidationError("type.submit must be a boolean")
        return {"ref": ref, "text": text, "clear": clear, "submit": submit}

    if name == "swipe":
        direction = args["direction"]
        if not isinstance(direction, str) or direction not in VALID_SWIPE_DIRECTIONS:
            raise SchemaValidationError(
                f"swipe.direction must be one of {VALID_SWIPE_DIRECTIONS}, got {direction!r}"
            )
        return {"direction": direction}

    if name == "open_app":
        app = args["app"]
        if not isinstance(app, str) or not app.strip():
            raise SchemaValidationError("open_app.app must be a non-empty string")
        return {"app": app.strip()}

    if name in ("back", "home"):
        return {}

    if name == "ask_user":
        q = args["question"]
        if not isinstance(q, str) or not q.strip():
            raise SchemaValidationError("ask_user.question must be a non-empty string")
        return {"question": q.strip()}

    if name == "done":
        s = args["summary"]
        if not isinstance(s, str) or not s.strip():
            raise SchemaValidationError("done.summary must be a non-empty string")
        return {"summary": s.strip()}

    return args
