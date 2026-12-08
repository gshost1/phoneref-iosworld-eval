from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import patch_quickchat_seed as pq  # noqa: E402

SYNTH = '''import UIKit
final class VC {
    private func seedAppData() {
        let maya = Contact(name: "Maya, \\(1 + (2))")
        let ref = Date()

        chats = [
            // 1. first (has a comma, ] and ) in comments)
            ChatThread(
                id: a,
                title: maya.name,
                messages: [
                    ChatMessage(text: "he said \\"hi\\" ), ] ,"), // trailing, comment
                    ChatMessage(text: "x")
                ]
            ),

            /* block, comment */
            ChatThread(
                id: b,
                title: "multi \\(maya.name) ,,"
            )
        ]

        communities = [
            Community(id: c)
        ]
    }
}
'''


def _ref() -> Path | None:
    cands = [os.environ.get("QUICKCHAT_VC", "")]
    for var in ("IOSWORLD_ROOT",):
        if os.environ.get(var):
            cands.append(str(Path(os.environ[var]) / pq.REL_PATH))
    here = Path(__file__).resolve().parent.parent
    cands += [str(here / "iosworld" / pq.REL_PATH), str(Path("/tmp/iosworld-ref") / pq.REL_PATH)]
    return next((Path(c) for c in cands if c and Path(c).is_file()), None)


class SyntheticTests(unittest.TestCase):
    def test_rewrites_literal(self):
        out = pq.patch(SYNTH, expect=2)
        self.assertIn("chats = []", out)
        self.assertEqual(out.count("chats.append(ChatThread("), 2)
        self.assertNotIn("chats = [\n", out)
        self.assertIn("// 1. first (has a comma, ] and ) in comments)", out)
        self.assertIn("/* block, comment */", out)
        self.assertIn('let maya = Contact(name: "Maya, \\(1 + (2))")', out)
        self.assertIn("communities = [\n            Community(id: c)\n        ]", out)

    def test_no_comma_between_appends(self):
        out = pq.patch(SYNTH, expect=2)
        self.assertNotIn("),\n\n            /*", out)
        self.assertIn("))\n\n            /* block", out)

    def test_idempotent(self):
        once = pq.patch(SYNTH, expect=2)
        self.assertEqual(pq.patch(once, expect=2), once)

    def test_wrong_count_fails(self):
        with self.assertRaises(pq.PatchError):
            pq.patch(SYNTH, expect=3)
        with self.assertRaises(pq.PatchError):
            pq.patch(pq.patch(SYNTH, expect=2), expect=3)

    def test_trailing_comma_after_last_element(self):
        src = SYNTH.replace("            )\n        ]\n\n        communities", "            ),\n            // tail\n        ]\n\n        communities")
        out = pq.patch(src, expect=2)
        self.assertEqual(out.count("chats.append(ChatThread("), 2)
        self.assertIn("// tail", out)

    def test_missing_literal_fails(self):
        with self.assertRaises(pq.PatchError):
            pq.patch("private func seedAppData() {\n    let x = 1\n}\n")

    def test_non_chatthread_element_fails(self):
        with self.assertRaises(pq.PatchError):
            pq.patch(SYNTH.replace("ChatThread(\n                id: b", "Other(\n                id: b"), expect=2)


@unittest.skipUnless(_ref(), "iOSWorld quickchat ViewController.swift not available (set QUICKCHAT_VC or IOSWORLD_ROOT)")
class ReferenceFileTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.src = _ref().read_text(encoding="utf-8")
        cls.out = pq.patch(cls.src)

    def test_36_appends_and_no_literal(self):
        self.assertEqual(self.out.count("chats.append(ChatThread("), 36)
        self.assertIn("        chats = []\n", self.out)
        self.assertNotIn("chats = [\n", self.out)

    def test_idempotent(self):
        self.assertEqual(pq.patch(self.out), self.out)

    def test_only_delimiters_changed(self):
        import difflib

        old, new = self.src.splitlines(), self.out.splitlines()
        self.assertEqual(len(old) - 1, len(new))  # only the closing `]` line disappears
        changed = 0
        for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, old, new, autojunk=False).get_opcodes():
            if tag == "equal":
                continue
            o, n = [x.strip() for x in old[i1:i2]], [x.strip() for x in new[j1:j2]]
            for x in o:
                self.assertIn(x, ("chats = [", "ChatThread(", "),", ")", "]"), (tag, o, n))
            for x in n:
                self.assertIn(x, ("chats = []", "chats.append(ChatThread(", "))"), (tag, o, n))
            changed += max(len(o), len(n))
        self.assertEqual(changed, 1 + 36 + 36 + 1)  # header, 36 starts, 36 ends, closing `]`

    def test_elements_identical(self):
        lb = self.src.index("chats = [\n")
        lb = self.src.index("[", lb)
        rb = pq._matching(self.src, lb)
        orig = [self.src[a:b] for a, b in (pq._expr_span(self.src, s, e) for s, e in pq._split(self.src, lb, rb))]
        fo, fc = pq._function_body(self.out)
        self.assertEqual(pq._appended_exprs(self.out[fo:fc]), orig)
        self.assertEqual(len(orig), 36)

    def test_locals_stay_in_scope(self):
        import re

        def locals_before(text: str) -> list[str]:
            fo, fc = pq._function_body(text)
            head = text[fo:fc].split("chats = []" if "chats = []" in text[fo:fc] else "chats = [")[0]
            return re.findall(r"^\s*let (\w+)", head, re.M)

        before, after = locals_before(self.src), locals_before(self.out)
        self.assertEqual(before, after)
        self.assertIn("mayaThreadID", after)

    def test_elements_equal_and_balanced(self):
        fo, fc = pq._function_body(self.out)
        self.assertEqual(len(pq._appended_exprs(self.out[fo:fc])), 36)
        pq._matching(self.out, fo)  # balanced braces for the whole function body
        self.assertEqual(self.out.count("(") - self.out.count(")"), self.src.count("(") - self.src.count(")"))
        self.assertEqual(self.out.count("{"), self.src.count("{"))


if __name__ == "__main__":
    unittest.main()
