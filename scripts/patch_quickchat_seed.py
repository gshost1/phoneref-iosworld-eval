#!/usr/bin/env python3
"""Split quickchat's giant `chats = [ ... ]` literal into `chats = []` + one `chats.append(...)` per element.

Why: iOSWorld's quickchat ViewController.seedAppData() assigns ONE ~2,150-line nested array literal of 36
`ChatThread(...)` values. swift-frontend type-checks/lowers that single expression in one shot and gets OOM-killed on a
7 GB macos runner. The same data as 36 separate statements is checked statement by statement and fits in memory.

The rewrite is purely syntactic: only `chats = [`, the closing `]` and the commas between elements change. Every other
character (element bodies, comments, locals such as `maya`, `referenceNow`) is kept byte for byte, in the same order.

usage: patch_quickchat_seed.py <ViewController.swift | iosworld-root> [--expect 36] [--check]
Idempotent: an already patched file is left untouched (exit 0).
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

EXPECTED_ELEMENTS = 36
REL_PATH = Path("iphone/apps/quickchat/xproj/QuickChat/ViewController.swift")
FUNC_RE = re.compile(r"^[ \t]*private func seedAppData\(\)[^{\n]*\{", re.M)
LITERAL_RE = re.compile(r"^([ \t]*)chats = \[[ \t]*$", re.M)
OPEN, CLOSE = "([{", ")]}"


class PatchError(Exception):
    pass


# ---------------------------------------------------------------- tokenizer
def _skip_string(t: str, i: int) -> int:
    # t[i] == '"'. Return the index just past the string literal (handles triple quotes and interpolation).
    hashes = 0
    j = i
    while j > 0 and t[j - 1] == "#":  # raw string prefix, e.g. #"..."#
        hashes += 1
        j -= 1
    multi = t.startswith('"""', i)
    q = '"""' if multi else '"'
    i += len(q)
    closer = q + "#" * hashes
    esc = "\\" + "#" * hashes
    while i < len(t):
        if t.startswith(esc + "(", i):
            i = _skip_code_group(t, i + len(esc) + 1)
        elif t.startswith(esc, i):
            i += len(esc) + 1
        elif t.startswith(closer, i):
            return i + len(closer)
        elif not multi and t[i] == "\n":
            raise PatchError("unterminated string literal")
        else:
            i += 1
    raise PatchError("unterminated string literal")


def _skip_code_group(t: str, i: int) -> int:
    """Inside an interpolation after the opening paren: return the index past the matching close paren."""
    depth = 1
    for kind, s, e in tokens(t, i):
        if kind == "code":
            c = t[s]
            if c == "(":
                depth += 1
            elif c == ")":
                depth -= 1
                if depth == 0:
                    return e
    raise PatchError("unterminated string interpolation")


def tokens(t: str, i: int = 0, end: int | None = None):
    """Yield (kind, start, end); kind in ws | comment | string | code (one char)."""
    end = len(t) if end is None else end
    while i < end:
        c = t[i]
        if c.isspace():
            j = i + 1
            while j < end and t[j].isspace():
                j += 1
            yield "ws", i, j
            i = j
        elif t.startswith("//", i):
            j = t.find("\n", i)
            j = end if j < 0 else j
            yield "comment", i, j
            i = j
        elif t.startswith("/*", i):
            depth, j = 1, i + 2
            while depth and j < end:
                if t.startswith("/*", j):
                    depth, j = depth + 1, j + 2
                elif t.startswith("*/", j):
                    depth, j = depth - 1, j + 2
                else:
                    j += 1
            if depth:
                raise PatchError("unterminated block comment")
            yield "comment", i, j
            i = j
        elif c == '"':
            j = _skip_string(t, i)
            yield "string", i, j
            i = j
        else:
            yield "code", i, i + 1
            i += 1


def _matching(t: str, i: int) -> int:
    """t[i] is an opener; return the index of its matching closer, verifying balance."""
    stack: list[str] = []
    for kind, s, _ in tokens(t, i):
        if kind != "code":
            continue
        c = t[s]
        if c in OPEN:
            stack.append(CLOSE[OPEN.index(c)])
        elif c in CLOSE:
            if not stack or stack.pop() != c:
                raise PatchError(f"unbalanced {c!r} at offset {s}")
            if not stack:
                return s
    raise PatchError("unterminated bracket group")


# ---------------------------------------------------------------- locate / split
def _function_body(t: str) -> tuple[int, int]:
    ms = list(FUNC_RE.finditer(t))
    if len(ms) != 1:
        raise PatchError(f"expected exactly one seedAppData(), found {len(ms)}")
    open_idx = ms[0].end() - 1
    return open_idx, _matching(t, open_idx)


def _split(t: str, lb: int, rb: int) -> list[tuple[int, int]]:
    """Element chunks (start, end) of the array literal t[lb] == '[' .. t[rb] == ']' split on depth-1 commas."""
    chunks, start, depth = [], lb + 1, 0
    for kind, s, _ in tokens(t, lb, rb + 1):
        if kind != "code":
            continue
        c = t[s]
        if c in OPEN:
            depth += 1
        elif c in CLOSE:
            depth -= 1
        elif c == "," and depth == 1:
            chunks.append((start, s))
            start = s + 1
    chunks.append((start, rb))
    return chunks


def _expr_span(t: str, s: int, e: int) -> tuple[int, int] | None:
    """Span of the code between comments/whitespace in t[s:e], or None if the chunk is only trivia."""
    first = last = None
    for kind, a, b in tokens(t, s, e):
        if kind in ("code", "string"):
            first = a if first is None else first
            last = b
    return None if first is None else (first, last)


def _comments(t: str, s: int, e: int) -> list[str]:
    return [t[a:b] for k, a, b in tokens(t, s, e) if k == "comment"]


def _appended_exprs(body: str) -> list[str]:
    """Expressions passed to `chats.append(<expr>)` statements at statement level of an already patched region."""
    out, i = [], 0
    while True:
        j = body.find("chats.append(", i)
        if j < 0:
            return out
        lp = j + len("chats.append")
        rp = _matching(body, lp)
        out.append(body[lp + 1 : rp])
        i = rp + 1


# ---------------------------------------------------------------- patch
def patch(text: str, expect: int = EXPECTED_ELEMENTS) -> str:
    """Return the patched source (== `text` when already patched). Raises PatchError on anything unexpected."""
    fo, fc = _function_body(text)
    body_start = fo + 1
    ms = [m for m in LITERAL_RE.finditer(text, body_start, fc)]
    if not ms:
        # Idempotent path: already `chats = []` + appends.
        region = text[body_start:fc]
        if re.search(r"^[ \t]*chats = \[\][ \t]*$", region, re.M):
            n = len(_appended_exprs(region))
            if n != expect:
                raise PatchError(f"already patched but {n} appends found, expected {expect}")
            return text
        raise PatchError("no `chats = [` literal in seedAppData() (and not patched)")
    if len(ms) != 1:
        raise PatchError(f"expected exactly one `chats = [` literal, found {len(ms)}")
    m = ms[0]
    indent = m.group(1)
    lb = text.index("[", m.start(), m.end())
    rb = _matching(text, lb)
    if not (lb < rb < fc):
        raise PatchError("literal escapes seedAppData()")
    chunks = _split(text, lb, rb)

    parts: list[str] = [f"{indent}chats = []"]
    exprs: list[str] = []
    for s, e in chunks:
        span = _expr_span(text, s, e)
        if span is None:  # trailing comma then only trivia (comments kept, blank tail dropped)
            tail = text[s:e]
            if _comments(text, s, e):
                parts.append(tail.rstrip())
            continue
        a, b = span
        expr = text[a:b]
        exprs.append(expr)
        trailing = text[b:e]
        parts.append(text[s:a] + f"chats.append({expr})" + (trailing if trailing.strip() else ""))
    if len(exprs) != expect:
        raise PatchError(f"found {len(exprs)} elements in `chats = [...]`, expected {expect}")
    if any(not x.startswith("ChatThread(") for x in exprs):
        raise PatchError("every element must be a ChatThread(...) call")

    new_region = "".join(parts)
    out = text[: m.start()] + new_region + text[rb + 1 :]
    _verify(text, out, m.start(), rb + 1, new_region, exprs, expect)
    return out


def _verify(old: str, new: str, lo: int, hi: int, region: str, exprs: list[str], expect: int) -> None:
    # 1. nothing outside the literal changed
    if new[:lo] != old[:lo] or not new.endswith(old[hi:]):
        raise PatchError("verify: text outside the literal changed")
    # 2. the new region contains exactly the original element expressions, in order
    if _appended_exprs(region) != exprs or region.count("chats.append(ChatThread(") != expect:
        raise PatchError("verify: appended elements differ from the original elements")
    # 3. balanced + comments/strings preserved + zero lines lost
    _matching("(" + region + "\n)", 0)
    if _comments(old, lo, hi) != _comments(new, lo, lo + len(region)):
        raise PatchError("verify: comments changed")
    nonblank = lambda x: [l for l in x.splitlines() if l.strip()]  # noqa: E731
    ol, nl = nonblank(old[lo:hi]), nonblank(region)
    # Only `chats = [` and the closing `]` go away; only the `chats = []` header is new. Every other line survives
    # (element lines just gain `chats.append(` / `)` and lose the separating comma).
    if len(nl) != len(ol) - 1:
        raise PatchError(f"verify: non-blank line count {len(ol)} -> {len(nl)}, expected {len(ol) - 1}")
    if ol[0].strip() != "chats = [" or ol[-1].strip() != "]":
        raise PatchError("verify: unexpected literal delimiters")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("path", help="ViewController.swift or an iOSWorld checkout root")
    ap.add_argument("--expect", type=int, default=EXPECTED_ELEMENTS)
    ap.add_argument("--check", action="store_true", help="only report whether patching is needed (exit 1 if so)")
    a = ap.parse_args(argv)
    p = Path(a.path)
    if p.is_dir():
        p = p / REL_PATH
    try:
        old = p.read_text(encoding="utf-8")
        new = patch(old, a.expect)
    except (PatchError, OSError) as e:
        print(f"error: patch_quickchat_seed: {p}: {e}", file=sys.stderr)
        return 2
    if new == old:
        print(f"patch_quickchat_seed: already patched ({a.expect} chats.append)")
        return 0
    if a.check:
        print("patch_quickchat_seed: needs patching")
        return 1
    p.write_text(new, encoding="utf-8")
    print(f"patch_quickchat_seed: {p}: {a.expect} elements -> chats.append ({old.count(chr(10))} -> {new.count(chr(10))} newlines)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
