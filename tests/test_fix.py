import json
import os
import shutil
import subprocess
import tempfile
import unittest

from aireview.backends import Backend
from aireview.fix import (Edit, apply_edits, insert_imports, parse_edits, read_source,
                          run_fix)
from aireview.review import Finding

CODE = [
    '"""Module doc."""',
    "import sqlite3",
    "",
    'KEY = "sk-live-123"',
    "",
    "def get(db, uid):",
    '    return db.execute(f"SELECT * FROM t WHERE id = {uid}")',
    "",
    "def avg(xs):",
    "    return sum(xs) / len(xs)",
]


def F(line, title="bug"):
    return Finding("app.py", line, "high", title, "", "")


class FakeBackend(Backend):
    name = "fake"

    def __init__(self, reply):
        super().__init__("m")
        self.reply = reply
        self.prompts = []

    def complete(self, system, user):
        self.prompts.append(user)
        return json.dumps(self.reply)


class ParseEditsTests(unittest.TestCase):
    def test_valid_edit(self):
        raw = {"edits": [{"finding": 0, "start_line": 4, "end_line": 4,
                          "replacement": 'KEY = os.environ["KEY"]', "imports": ["import os"]}]}
        edits, rejected = parse_edits(raw, CODE, [F(4)])
        self.assertEqual(rejected, [])
        self.assertEqual((edits[0].start, edits[0].end, edits[0].replacement, edits[0].imports),
                         (4, 4, ['KEY = os.environ["KEY"]'], ["import os"]))

    def test_rejects_unsafe_edits(self):
        raw = {"edits": [
            {"finding": 0, "start_line": 0, "end_line": 2, "replacement": "x"},     # outside file
            {"finding": 0, "start_line": 1, "end_line": 1, "replacement": "x"},     # OK: near line 4
            {"finding": 1, "start_line": 9, "end_line": 9, "replacement": "x"},     # too far from line 30
            {"finding": 5, "start_line": 4, "end_line": 4, "replacement": "x"},     # unknown finding
            {"finding": 0, "start_line": 4, "end_line": 4},                         # no replacement
            {"finding": 0, "start_line": "a", "end_line": 4, "replacement": "x"},   # bad number
        ]}
        edits, rejected = parse_edits(raw, CODE, [F(4), F(30)])
        self.assertEqual(len(edits), 1)  # only the line-1 edit is within reach of line 4
        self.assertEqual(len(rejected), 5)
        self.assertTrue(any("too far" in r for r in rejected))
        self.assertTrue(any("outside the file" in r for r in rejected))

    def test_multiline_and_noop(self):
        raw = {"edits": [
            {"finding": 0, "start_line": 10, "end_line": 10,
             "replacement": "    if not xs:\n        return 0.0\n    return sum(xs) / len(xs)\n"},
            {"finding": 0, "start_line": 9, "end_line": 9, "replacement": "def avg(xs):"},  # no-op
        ]}
        edits, _ = parse_edits(raw, CODE, [F(10)])
        self.assertEqual(len(edits), 1)
        self.assertEqual(len(edits[0].replacement), 3)


class ApplyTests(unittest.TestCase):
    def test_bottom_up_with_line_count_changes_and_imports(self):
        e1 = Edit(F(4), 4, 4, ['KEY = os.environ["KEY"]'], ["import os"])
        e2 = Edit(F(10), 10, 10, ["    if not xs:", "        return 0.0", "    return sum(xs) / len(xs)"])
        new, applied, dropped = apply_edits(CODE, [e2, e1])
        self.assertEqual(dropped, [])
        self.assertEqual(new[2], "import os")          # right after the last import
        self.assertEqual(new[4], 'KEY = os.environ["KEY"]')
        self.assertEqual(new[-3:], e2.replacement)

    def test_overlapping_edits_are_dropped(self):
        a = Edit(F(6), 6, 7, ["x"])
        b = Edit(F(7), 7, 7, ["y"])
        new, applied, dropped = apply_edits(CODE, [a, b])
        self.assertEqual(applied, [a])
        self.assertEqual(dropped, [b])

    def test_insert_imports(self):
        self.assertEqual(insert_imports(["import a", "x = 1"], ["import a"]), ["import a", "x = 1"])
        self.assertEqual(insert_imports(['"""doc', 'more"""', "x = 1"], ["import os"]),
                         ['"""doc', 'more"""', "import os", "x = 1"])
        self.assertEqual(insert_imports(["#!/usr/bin/env python", "x = 1"], ["import os"]),
                         ["#!/usr/bin/env python", "import os", "x = 1"])
        self.assertEqual(insert_imports(["from a import (", "    b,", ")", "x"], ["import os"]),
                         ["from a import (", "    b,", ")", "import os", "x"])


class RunFixTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, "app.py")
        with open(self.path, "w", encoding="utf-8", newline="") as fh:
            fh.write("\r\n".join(CODE) + "\r\n")  # Windows line endings must survive

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def _reply(self, *edits):
        return {"edits": list(edits)}

    def test_applies_accepted_and_skips_declined(self):
        backend = FakeBackend(self._reply(
            {"finding": 0, "start_line": 4, "end_line": 4, "replacement": 'KEY = os.environ["KEY"]', "imports": ["import os"]},
            {"finding": 1, "start_line": 10, "end_line": 10, "replacement": "    return sum(xs) / len(xs) if xs else 0.0"},
        ))
        answers = iter(["y", "n"])
        report = run_fix([F(4), F(10)], backend, self.dir, ask=lambda _: next(answers), out=lambda _: None)
        self.assertEqual((report.applied, report.declined, report.files), (1, 1, ["app.py"]))
        sf = read_source(self.path)
        self.assertEqual(sf.newline, "\r\n")
        self.assertTrue(sf.trailing_newline)
        self.assertIn('KEY = os.environ["KEY"]', sf.lines)
        self.assertIn("import os", sf.lines)
        self.assertEqual(sf.lines[-1], "    return sum(xs) / len(xs)")  # declined
        self.assertIn("    5  ", backend.prompts[0])  # model saw line numbers

    def test_all_and_quit(self):
        reply = self._reply(
            {"finding": 0, "start_line": 4, "end_line": 4, "replacement": "KEY = None"},
            {"finding": 1, "start_line": 10, "end_line": 10, "replacement": "    return 0"},
        )
        report = run_fix([F(4), F(10)], FakeBackend(reply), self.dir, ask=lambda _: "a", out=lambda _: None)
        self.assertEqual(report.applied, 2)

    def test_refuses_to_break_python_syntax(self):
        backend = FakeBackend(self._reply(
            {"finding": 0, "start_line": 10, "end_line": 10, "replacement": "    return (sum(xs"}))
        report = run_fix([F(10)], backend, self.dir, yes=True, out=lambda _: None)
        self.assertEqual(report.applied, 0)
        self.assertTrue(any("break the Python syntax" in n for n in report.notes))
        self.assertEqual(read_source(self.path).lines, CODE)

    def test_skips_file_changed_since_review(self):
        subprocess.run(["git", "init", "-q"], cwd=self.dir, check=True)
        subprocess.run(["git", "add", "."], cwd=self.dir, check=True)
        with open(self.path, "a", encoding="utf-8") as fh:
            fh.write("# edited after staging\n")
        backend = FakeBackend(self._reply())
        report = run_fix([F(4)], backend, self.dir, mode="staged", yes=True, out=lambda _: None)
        self.assertEqual(report.applied, 0)
        self.assertEqual(backend.prompts, [])
        self.assertTrue(any("changed since the reviewed version" in n for n in report.notes))

    def test_notes_findings_without_fix(self):
        report = run_fix([F(4), Finding("app.py", None, "low", "vague", "", "")],
                         FakeBackend(self._reply()), self.dir, yes=True, out=lambda _: None)
        self.assertEqual(report.applied, 0)
        self.assertTrue(any("no safe fix" in n for n in report.notes))
        self.assertTrue(any("no line number" in n for n in report.notes))


if __name__ == "__main__":
    unittest.main()
