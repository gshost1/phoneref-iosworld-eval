#!/usr/bin/env python3
"""Tiny deterministic OpenAI-compatible /v1/chat/completions server for $0 smoke tests (stdlib only).

It never calls a model. It reads the latest @eN accessibility snapshot out of the conversation and replies with a
fixed tool-call script, so the real adapter paths run against a real simulator:

    step 0 snapshot  ->  step 1 tap (first button-ish ref)  ->  step 2 swipe up  ->  step 3 back  ->  step 4 done

The step number is the count of assistant messages already in the conversation. No auth, binds loopback only.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

REF_LINE = re.compile(r"^(@e\d+)\s+(\w+)", re.M)
PREFERRED = ("Button", "Cell", "Link", "Switch", "Tab")


def latest_snapshot_text(messages: list[dict]) -> str:
    for m in reversed(messages):
        if m.get("role") in ("tool", "user") and isinstance(m.get("content"), str) and "@e" in m["content"]:
            return m["content"]
    return ""


def pick_ref(text: str) -> str | None:
    refs = REF_LINE.findall(text)
    for ref, kind in refs:
        if kind in PREFERRED:
            return ref
    return refs[0][0] if refs else None


def script_step(messages: list[dict]) -> tuple[str, dict]:
    step = sum(1 for m in messages if m.get("role") == "assistant")
    ref = pick_ref(latest_snapshot_text(messages))
    if step == 0:
        return "snapshot", {}
    if step == 1 and ref:
        return "tap", {"ref": ref}
    if step == 2:
        return "swipe", {"direction": "up"}
    if step == 3:
        return "back", {}
    return "done", {"summary": "mock smoke run finished (no model was called)"}


class Handler(BaseHTTPRequestHandler):
    def _json(self, code: int, obj: dict) -> None:
        raw = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:  # noqa: N802
        if self.path.rstrip("/").endswith("/models"):
            self._json(200, {"object": "list", "data": [{"id": "phoneref-mock", "object": "model"}]})
        else:
            self._json(200, {"status": "ok"})

    def do_POST(self) -> None:  # noqa: N802
        if not self.path.rstrip("/").endswith("/chat/completions"):
            self._json(404, {"error": "not found"})
            return
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}")
        tool, args = script_step(body.get("messages") or [])
        print(f"mock: step -> {tool} {json.dumps(args)}", file=sys.stderr, flush=True)
        self._json(200, {
            "id": "mock-1", "object": "chat.completion", "model": body.get("model", "phoneref-mock"),
            "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {
                "role": "assistant", "content": "",
                "tool_calls": [{"id": "call_mock", "type": "function",
                                "function": {"name": tool, "arguments": json.dumps(args)}}]}}],
            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
        })

    def log_message(self, *_a: object) -> None:  # quiet access log
        return


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--port", type=int, default=18080)
    ns = p.parse_args()
    srv = ThreadingHTTPServer(("127.0.0.1", ns.port), Handler)
    print(f"mock openai server on http://127.0.0.1:{ns.port}/v1", file=sys.stderr, flush=True)
    srv.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
