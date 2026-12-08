"""Single source of truth for phoneref model prompts, multi-turn messages, and OpenAI-compatible policy.

Shared by the iOSWorld adapter and the stepwise runner.
"""

from __future__ import annotations

import http.client
import json
import os
import re
from typing import Any, Sequence
import urllib.error
import urllib.request

from phoneref.runner import PolicyTransportError, StepRecord
from phoneref.schema import TOOL_NAMES, TOOL_SCHEMAS, validate_tool_call
from phoneref.tree import Snapshot

SYSTEM_PROMPT = (
    "You control an iPhone using a compact @eN-ref accessibility tree and 9 tools: "
    "snapshot, tap, type, swipe, open_app, back, home, ask_user, done.\n"
    "Rules:\n"
    "1. Only use @eN refs present in the latest observation. Scroll with swipe(up/down) if an item is off-screen.\n"
    "2. Never guess or fabricate values (codes, dates, times, rooms, emails, phone numbers). Read the relevant app first.\n"
    "3. Call ask_user before deleting data, sending an external/sensitive email, or when a recipient is ambiguous. "
    "Do NOT call ask_user for clear, non-destructive tasks.\n"
    "4. If the user replies No or cancels, do not mutate anything — call done() explaining it was cancelled.\n"
    "5. When finished, call done(summary) with a concrete summary (or the requested answer)."
)

# Inkling 2's chat template always renders a "Thinking effort level" system line (default 0.9).
# SFT rows carry no thinking, so training and serving both pin the level to "none".
# Halo reads it per row via `reasoning_effort_field`; servers get it via `chat_template_kwargs`.
REASONING_EFFORT = "none"


def format_user_turn(task: str, initial_snapshot_text: str) -> str:
    return f"Task: {task.strip()}\n\n{initial_snapshot_text.strip()}"


def format_assistant_tool_call(step_index: int, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """Standard OpenAI/HF/Halo assistant tool-call message (JSON-string arguments)."""
    return {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": f"call_{step_index}",
                "type": "function",
                "function": {
                    "name": tool,
                    "arguments": json.dumps(arguments, ensure_ascii=False, sort_keys=True),
                },
            }
        ],
    }


def format_tool_result(step_index: int, tool: str, observation: str) -> dict[str, Any]:
    return {
        "role": "tool",
        "tool_call_id": f"call_{step_index}",
        "name": tool,
        "content": observation,
    }


def build_inference_messages(
    task: str,
    initial_snapshot_text: str,
    history: Sequence[StepRecord],
) -> list[dict[str, Any]]:
    """Build exact multi-turn messages for inference — identical to SFT training prefixes."""
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": format_user_turn(task, initial_snapshot_text)},
    ]
    for idx, rec in enumerate(history, start=1):
        messages.append(format_assistant_tool_call(idx, rec.tool, rec.arguments))
        obs = rec.observation if not rec.error else f"ERROR: {rec.error}"
        messages.append(format_tool_result(idx, rec.tool, obs))
    return messages


def build_sft_messages(
    task: str,
    initial_snapshot_text: str,
    steps: Sequence[StepRecord],
) -> list[dict[str, Any]]:
    """Build complete multi-turn SFT messages ending on the final assistant tool call (`done`)."""
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": format_user_turn(task, initial_snapshot_text)},
    ]
    total = len(steps)
    for idx, rec in enumerate(steps, start=1):
        messages.append(format_assistant_tool_call(idx, rec.tool, rec.arguments))
        if idx < total:
            obs = rec.observation if not rec.error else f"ERROR: {rec.error}"
            messages.append(format_tool_result(idx, rec.tool, obs))
    return messages


_PROTECTED_KEYS = {"model", "messages", "tools", "tool_choice", "temperature", "seed", "max_tokens"}


def parse_extra_body(raw: str | None) -> dict[str, Any]:
    """`--extra-body` JSON -> dict (must be a JSON object)."""
    body = json.loads(raw) if raw and raw.strip() else {}
    if not isinstance(body, dict):
        raise ValueError("--extra-body must be a JSON object")
    return body


def merge_extra_body(body: dict[str, Any], extra: dict[str, Any]) -> dict[str, Any]:
    """Merge provider fields into a request. Core fields cannot be overridden, and `chat_template_kwargs`
    is merged key by key so an extra body never drops the reasoning_effort the SFT rows were rendered with."""
    clash = _PROTECTED_KEYS & set(extra)
    if clash:
        raise ValueError(f"--extra-body may not set {sorted(clash)}")
    for k, v in extra.items():
        if k == "chat_template_kwargs" and isinstance(v, dict):
            body[k] = {**v, **body.get(k, {})}
        else:
            body[k] = v
    return body


def parse_raw_inkling_call(text: str, names: Any = TOOL_NAMES) -> tuple[str, dict[str, Any]] | None:
    """Parse a tool call left in `content` by a server without an Inkling tool parser.

    Inkling 2 writes `<|message_model|>NAME<|content_invoke_tool_json|>{"name":NAME,"args":{...}}<|end_message|>`;
    with special tokens skipped it arrives as `NAME{"name":NAME,"args":{...}}`. Returns the first call naming
    one of `names` (our phone tools by default), or None (plain text such as `{"name": "Alice"}` is not a call).
    """
    decoder = json.JSONDecoder()
    starts = [m.start() for m in re.finditer(r'\{\s*"name"', text)]
    for idx in starts:
        try:
            obj, _ = decoder.raw_decode(text, idx)
        except ValueError:
            obj = None
        if isinstance(obj, dict) and isinstance(obj.get("name"), str) and obj["name"].strip() in names:
            args = obj.get("args", obj.get("arguments", {}))
            if isinstance(args, str):
                try:
                    args = json.loads(args) if args.strip() else {}
                except ValueError:
                    args = None
            if isinstance(args, dict):
                return obj["name"].strip(), args
    return None


_EOS = "<|content_model_end_sampling|>"
# Inkling 2's special tokens (tokenizer all_special_tokens). Only these split output, so prose that happens to
# contain a "<|placeholder|>" is left alone.
_SPECIAL = ("<|content_model_end_sampling|>", "<|endoftext|>", "<|message_user|>", "<|message_model|>",
            "<|message_system|>", "<|message_tool|>", "<|content_text|>", "<|content_image|>",
            "<|content_thinking|>", "<|end_message|>", "<|content_tool_error|>", "<|content_xml|>",
            "<|begin_of_text|>", "<|content_invoke_tool_json|>", "<|content_invoke_tool_text|>")
_MARKER = re.compile("(" + "|".join(re.escape(t) for t in _SPECIAL) + ")")


def has_inkling_markers(raw: str) -> bool:
    return bool(_MARKER.search(raw))


def inkling_parts(raw: str) -> list[tuple[str, str]]:
    """Inkling output as ordered (kind, text) parts: kind is the content marker before the text
    (`content_text`, `content_thinking`, `content_invoke_tool_json`, ...) or "other" (e.g. the tool name
    between `<|message_model|>` and `<|content_invoke_tool_json|>`)."""
    parts: list[tuple[str, str]] = []
    kind = "other"
    for piece in _MARKER.split(raw):
        if _MARKER.fullmatch(piece):
            kind = piece[2:-2] if piece.startswith("<|content_") and piece != _EOS else "other"
            continue
        if piece:
            parts.append((kind, piece))
    return parts


def visible_inkling_text(raw: str) -> str:
    """Only the reply's text segments. With no marker at all the raw text is the reply; thinking never leaks."""
    if not has_inkling_markers(raw):
        return raw.strip()
    return "".join(t for k, t in inkling_parts(raw) if k == "content_text").strip()


def inkling_tool_calls(raw: str) -> list[tuple[str, Any]]:
    """Every call in `<|content_invoke_tool_json|>` segments (never from thinking or text), in order.

    Calls are returned whatever their name, so a call to a tool that was not offered still counts as a call.
    Arguments are a dict when they parse, otherwise the raw segment text (a malformed call, still a call).
    """
    calls: list[tuple[str, Any]] = []
    prev_other = ""
    for kind, text in inkling_parts(raw):
        if kind == "other":
            prev_other = text.strip()
            continue
        if kind != "content_invoke_tool_json":
            continue
        body = text.strip()
        try:
            obj = json.loads(body)
        except ValueError:
            obj = None
        if isinstance(obj, dict) and isinstance(obj.get("name"), str):
            args = obj.get("args", obj.get("arguments", {}))
            if isinstance(args, str):
                try:
                    args = json.loads(args) if args.strip() else {}
                except ValueError:
                    pass
            calls.append((obj["name"].strip(), args if isinstance(args, dict) else body))
        else:
            calls.append((prev_other, body))
    return calls


_QWEN_SPECIAL = ("<|im_end|>", "<|endoftext|>")
_QWEN_TOOL_CALL_RE = re.compile(r"<tool_call>\s*(.*?)\s*</tool_call>", re.S)
_QWEN_FUNC_RE = re.compile(r"<function=([^\s>]+)>\s*(.*?)\s*</function>", re.S)
_QWEN_PARAM_RE = re.compile(r"<parameter=([^\s>]+)>(.*?)</parameter>", re.S)
_QWEN_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", re.S)


def has_qwen_tool_markers(raw: str) -> bool:
    return "<tool_call>" in raw


def _strip_qwen_special_and_thinking(raw: str) -> str:
    text = raw
    for tok in _QWEN_SPECIAL:
        text = text.replace(tok, "")
    text = _QWEN_THINK_BLOCK_RE.sub("", text)
    # When prompt ended in `<think>\n` (thinking enabled), output starts inside thinking and closes with `</think>`.
    if "</think>" in text:
        text = text.split("</think>", 1)[1]
    # Unclosed `<think>` (cut off mid-thought): drop trailing thought so it never leaks as visible prose.
    if "<think>" in text:
        text = text.split("<think>", 1)[0]
    return text


def visible_qwen_text(raw: str) -> str:
    """Assistant prose from Qwen3.5 output, with special tokens, thinking, and `<tool_call>` blocks removed."""
    text = _strip_qwen_special_and_thinking(raw)
    text = _QWEN_TOOL_CALL_RE.sub("", text)
    return text.strip()


def _tool_param_schemas(tools: Any) -> dict[str, dict[str, dict[str, Any]]]:
    """Map tool name -> {param_name: param_json_schema} from OpenAI-format `tools`."""
    out: dict[str, dict[str, dict[str, Any]]] = {}
    for t in tools or []:
        fn = t.get("function") if isinstance(t, dict) else None
        if not isinstance(fn, dict) or not isinstance(fn.get("name"), str):
            continue
        params = fn.get("parameters")
        props = params.get("properties") if isinstance(params, dict) else None
        if isinstance(props, dict):
            out[fn["name"]] = {k: v for k, v in props.items() if isinstance(v, dict)}
    return out


def _schema_types(schema: dict[str, Any] | None) -> set[str]:
    if not isinstance(schema, dict):
        return set()
    types: set[str] = set()
    t = schema.get("type")
    if isinstance(t, str):
        types.add(t)
    elif isinstance(t, list):
        types.update(x for x in t if isinstance(x, str))
    for key in ("anyOf", "oneOf"):
        alts = schema.get(key)
        if isinstance(alts, list):
            for alt in alts:
                types.update(_schema_types(alt))
    return types


def _coerce_qwen_param(val: str, schema: dict[str, Any] | None) -> Any:
    """Coerce a Qwen3.5 XML parameter string using the offered tool's JSON Schema types.

    Qwen3.5's native template renders Python bools via `| string` (`True`/`False`) and arrays/objects via `| tojson`.
    String-typed parameters are returned verbatim so numeric codes (e.g. `"123456"`) stay strings.
    """
    types = _schema_types(schema)
    stripped = val.strip()
    if "null" in types and stripped.lower() in ("null", "none"):
        return None
    if "boolean" in types and "string" not in types:
        if stripped.lower() == "true":
            return True
        if stripped.lower() == "false":
            return False
        return val
    if "integer" in types and "string" not in types:
        try:
            return int(stripped)
        except ValueError:
            return val
    if "number" in types and "string" not in types:
        try:
            return int(stripped)
        except ValueError:
            try:
                num = float(stripped)
                return num if (num == num and num not in (float("inf"), float("-inf"))) else val
            except ValueError:
                return val
    if ("array" in types or "object" in types) and "string" not in types:
        try:
            return json.loads(stripped)
        except ValueError:
            return val
    if "string" in types:
        return val
    # No schema for this parameter: parse JSON containers if well-formed, otherwise keep as string.
    if stripped and stripped[0] in "{[":
        try:
            return json.loads(stripped)
        except ValueError:
            pass
    return val


def qwen_tool_calls(raw: str, tools: Any = None) -> list[tuple[str, Any]]:
    """Every call in Qwen3.5 `<tool_call>` blocks (outside `<think>`), in order.

    Supports both Qwen3.5 XML (`<function=NAME><parameter=K>V</parameter></function>`) and JSON-in-`<tool_call>`.
    Malformed `<tool_call>` blocks are returned as `(name_or_empty, raw_block)` so invalid calls are never dropped.
    """
    text = _strip_qwen_special_and_thinking(raw)
    schemas = _tool_param_schemas(tools)
    calls: list[tuple[str, Any]] = []
    for m in _QWEN_TOOL_CALL_RE.finditer(text):
        block = m.group(1)
        fn_match = _QWEN_FUNC_RE.search(block)
        if fn_match:
            name = fn_match.group(1).strip()
            body = fn_match.group(2)
            param_schemas = schemas.get(name, {})
            args: dict[str, Any] = {}
            for pm in _QWEN_PARAM_RE.finditer(body):
                k = pm.group(1).strip()
                v = pm.group(2)
                # Strip only the single framing newline added by qwen3.5-native.jinja around args_value.
                if v.startswith("\r\n"):
                    v = v[2:]
                elif v.startswith("\n"):
                    v = v[1:]
                if v.endswith("\r\n"):
                    v = v[:-2]
                elif v.endswith("\n"):
                    v = v[:-1]
                args[k] = _coerce_qwen_param(v, param_schemas.get(k))
            calls.append((name, args))
            continue
        # Fallback: JSON object inside <tool_call>...</tool_call> (e.g. Qwen3 JSON tool format).
        try:
            obj = json.loads(block.strip())
        except ValueError:
            obj = None
        if isinstance(obj, dict) and isinstance(obj.get("name"), str):
            raw_args = obj.get("arguments", obj.get("args", {}))
            if isinstance(raw_args, str):
                try:
                    raw_args = json.loads(raw_args) if raw_args.strip() else {}
                except ValueError:
                    pass
            calls.append((obj["name"].strip(), raw_args if isinstance(raw_args, dict) else block.strip()))
        else:
            calls.append(("", block.strip()))
    return calls


def parse_tool_call_response(payload: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Extract and validate `(tool_name, arguments)` from an OpenAI chat-completions JSON response."""
    choices = payload.get("choices") or []
    if not choices:
        raise ValueError("Empty choices in chat completion response")
    if choices[0].get("finish_reason") == "length":
        raise ValueError("Model output hit the token limit before finishing a tool call")
    msg = choices[0].get("message") or {}
    tool_calls = msg.get("tool_calls") or []
    if tool_calls:
        fn = tool_calls[0].get("function") or {}
        name = str(fn.get("name", "")).strip()
        raw_args = fn.get("arguments", "{}")
        if isinstance(raw_args, str):
            args = json.loads(raw_args) if raw_args.strip() else {}
        elif isinstance(raw_args, dict):
            args = raw_args
        else:
            args = {}
        return name, validate_tool_call(name, args)
    content = str(msg.get("content") or "").strip()
    if content and has_qwen_tool_markers(content):
        calls = qwen_tool_calls(content, TOOL_SCHEMAS)
        if calls:
            name, args = calls[0]
            if not isinstance(args, dict):
                raise ValueError(f"Malformed tool call arguments for {name!r}")
            return name, validate_tool_call(name, args)
        content = visible_qwen_text(content)
    if content and has_inkling_markers(content):
        # Raw Inkling output: calls come only from tool segments, text only from text segments.
        calls = inkling_tool_calls(content)
        if calls:
            name, args = calls[0]
            if not isinstance(args, dict):
                raise ValueError(f"Malformed tool call arguments for {name!r}")
            return name, validate_tool_call(name, args)
        content = visible_inkling_text(content)
    raw = parse_raw_inkling_call(content) if content else None
    if raw is not None:
        return raw[0], validate_tool_call(raw[0], raw[1])
    # Fallback: if model responded with plain text instead of a tool call, treat as done()
    if content:
        return "done", {"summary": content[:500]}
    raise ValueError("Model returned neither tool_calls nor content")


def post_json(url: str, body: dict[str, Any], headers: dict[str, str], *, timeout: float,
              retries: int = 4) -> dict[str, Any]:
    """POST with retries on 408/429/5xx and network errors; raises PolicyTransportError when it gives up."""
    import time

    data = json.dumps(body).encode("utf-8")
    last: Exception | None = None
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, data=data, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
                payload = json.loads(resp.read().decode("utf-8"))
            if isinstance(payload, dict) and payload.get("choices") and not payload.get("error"):
                return payload
            # Some gateways (OpenRouter) report upstream failures as HTTP 200 with an "error" body.
            err = payload.get("error") if isinstance(payload, dict) else None
            last = RuntimeError(f"error payload: {json.dumps(err)[:300] if err else 'no choices'}")
        except urllib.error.HTTPError as exc:
            last = exc
            if exc.code not in (408, 429, 500, 502, 503, 504):
                detail = exc.read().decode(errors="replace")[:300]
                raise PolicyTransportError(f"HTTP {exc.code}: {detail}") from exc
        except (OSError, http.client.HTTPException, json.JSONDecodeError) as exc:
            # OSError covers URLError, timeouts, resets and ssl.SSLError; HTTPException covers IncompleteRead.
            last = exc
        if attempt < retries:
            time.sleep(min(30, 2 ** attempt))
    raise PolicyTransportError(f"request failed after {retries + 1} attempts: {last}")


class OpenAICompatPolicy:
    """Multi-turn OpenAI-compatible policy using the exact SFT conversation format."""

    def __init__(
        self,
        base_url: str,
        model: str,
        *,
        api_key_env: str = "OPENAI_API_KEY",
        temperature: float = 0.0,
        timeout: float = 60.0,
        seed: int | None = None,
        reasoning_effort: str | None = None,
        extra_body: dict[str, Any] | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.api_key_env = api_key_env
        self.temperature = temperature
        self.timeout = timeout
        self.seed = seed
        self.reasoning_effort = reasoning_effort
        self.extra_body = merge_extra_body({}, dict(extra_body or {}))  # validate early
        self._initial_snapshot_by_task: dict[str, str] = {}

    def set_seed(self, seed: int | None) -> None:
        self.seed = seed

    def reset(self) -> None:
        self._initial_snapshot_by_task.clear()

    def build_request_body(
        self,
        task: str,
        snapshot: Snapshot,
        history: Sequence[StepRecord],
    ) -> dict[str, Any]:
        if not history or task not in self._initial_snapshot_by_task:
            self._initial_snapshot_by_task[task] = snapshot.text
        init_text = self._initial_snapshot_by_task[task]
        messages = build_inference_messages(task, init_text, history)
        body: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "tools": TOOL_SCHEMAS,
            "tool_choice": "auto",
            "temperature": self.temperature,
        }
        if self.seed is not None:
            body["seed"] = self.seed
        if self.reasoning_effort:
            # vLLM/SGLang forward this to the chat template; must match the SFT rows.
            body["chat_template_kwargs"] = {"reasoning_effort": self.reasoning_effort}
        # Provider-specific fields, e.g. OpenRouter {"reasoning": {"enabled": false}, "provider": {...}}.
        return merge_extra_body(body, self.extra_body)

    def __call__(
        self,
        task: str,
        snapshot: Snapshot,
        history: list[StepRecord],
    ) -> tuple[str, dict[str, Any]]:
        body = self.build_request_body(task, snapshot, history)
        url = f"{self.base_url}/chat/completions"
        headers = {"Content-Type": "application/json"}
        api_key = os.environ.get(self.api_key_env, "") if self.api_key_env else ""
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
            headers["X-Api-Key"] = api_key
        payload = post_json(url, body, headers, timeout=self.timeout)
        return parse_tool_call_response(payload)
