import json
import unittest

from aireview.backends import Backend
from aireview.diff import parse_diff, to_chunks
from aireview.review import extract_json, normalize, review_chunks

SAMPLE_DIFF = """\
diff --git a/app.py b/app.py
index 1111111..2222222 100644
--- a/app.py
+++ b/app.py
@@ -1,4 +1,5 @@
 import os
-def load(p):
+def load(path):
+    return open(path).read()

 x = 1
diff --git a/package-lock.json b/package-lock.json
--- a/package-lock.json
+++ b/package-lock.json
@@ -1 +1 @@
-{}
+{"a": 1}
diff --git a/gone.py b/gone.py
deleted file mode 100644
--- a/gone.py
+++ /dev/null
@@ -1 +0,0 @@
-print("bye")
diff --git a/logo.png b/logo.png
Binary files a/logo.png and b/logo.png differ
"""


class FakeBackend(Backend):
    name = "fake"

    def __init__(self, replies):
        super().__init__("fake-model")
        self.replies = list(replies)
        self.calls = 0

    def complete(self, system, user):
        self.calls += 1
        return self.replies.pop(0)


class DiffTests(unittest.TestCase):
    def test_parse_numbers_new_lines_and_skips_noise(self):
        files = parse_diff(SAMPLE_DIFF)
        self.assertEqual([f.path for f in files], ["app.py"])
        text, lines = files[0].hunks[0]
        self.assertIn("    2 + def load(path):", text)
        self.assertIn("    3 +     return open(path).read()", text)
        self.assertIn("      - def load(p):", text)
        self.assertIn("    1   import os", text)
        self.assertEqual(lines, {1, 2, 3, 4, 5})

    def test_pure_deletion_hunk_is_dropped(self):
        d = "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1,2 +1,1 @@\n keep\n-drop\n"
        self.assertEqual(parse_diff(d), [])

    def test_chunks_split_large_files(self):
        hunks = "".join(f"@@ -{i},1 +{i},1 @@\n+line {i} " + "x" * 50 + "\n" for i in range(1, 41))
        d = "diff --git a/big.py b/big.py\n--- a/big.py\n+++ b/big.py\n" + hunks
        chunks = to_chunks(parse_diff(d), max_chars=500)
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(c.path == "big.py" for c in chunks))
        self.assertEqual(set().union(*(c.lines for c in chunks)), set(range(1, 41)))


class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.chunk = to_chunks(parse_diff(SAMPLE_DIFF))[0]

    def test_extract_json_handles_fences_and_prose(self):
        self.assertEqual(extract_json('Sure!\n```json\n{"findings": []}\n```'), {"findings": []})
        self.assertEqual(extract_json('here: {"findings": [1]} hope it helps'), {"findings": [1]})
        with self.assertRaises(ValueError):
            extract_json("no json here")

    def test_normalize_cleans_model_output(self):
        raw = {"findings": [
            {"line": "3", "severity": "CRITICAL", "title": "File never closed", "fix": "use with"},
            {"line": 99, "severity": "weird", "title": "Line not in diff"},
            {"line": 2, "title": ""},
            "garbage",
        ]}
        out = normalize(raw, self.chunk)
        self.assertEqual(len(out), 2)
        self.assertEqual((out[0].line, out[0].severity, out[0].suggestion), (3, "high", "use with"))
        self.assertEqual((out[1].line, out[1].severity), (None, "medium"))
        self.assertTrue(all(f.file == "app.py" for f in out))

    def test_review_retries_bad_json_then_sorts_and_dedupes(self):
        good = json.dumps({"findings": [
            {"line": 2, "severity": "low", "title": "Rename"},
            {"line": 3, "severity": "high", "title": "Leak"},
            {"line": 3, "severity": "high", "title": "leak"},
        ]})
        backend = FakeBackend(["not json", good])
        result = review_chunks([self.chunk], backend)
        self.assertEqual(backend.calls, 2)
        self.assertEqual([f.title for f in result.findings], ["Leak", "Rename"])
        self.assertEqual(result.errors, [])

    def test_review_reports_persistent_bad_json(self):
        result = review_chunks([self.chunk], FakeBackend(["nope", "still nope"]))
        self.assertEqual(result.findings, [])
        self.assertEqual(len(result.errors), 1)


class GeminiFallbackTests(unittest.TestCase):
    def _backend(self, outcomes, model=None):
        from aireview.backends import BackendError, GeminiBackend
        b = GeminiBackend(model)
        tried = []

        def fake_call(m, system, user, waits, timeout=90):
            tried.append(m)
            result = outcomes.get(m, "ok")
            if isinstance(result, int):
                raise BackendError(f"HTTP {result}", result)
            return result
        b._call = fake_call
        return b, tried

    def test_steps_down_when_busy_and_sticks(self):
        b, tried = self._backend({"gemini-3.8-flash": 503, "gemini-3.7-flash": 429})
        self.assertEqual(b.complete("s", "u"), "ok")
        self.assertEqual(tried, ["gemini-3.8-flash", "gemini-3.7-flash", "gemini-3.5-flash"])
        self.assertEqual(b.model, "gemini-3.5-flash")
        tried.clear()
        b.complete("s", "u")
        self.assertEqual(tried, ["gemini-3.5-flash"])  # remembered the working model

    def test_auth_errors_do_not_fall_back(self):
        from aireview.backends import BackendError
        b, tried = self._backend({"gemini-3.8-flash": 403})
        with self.assertRaises(BackendError):
            b.complete("s", "u")
        self.assertEqual(tried, ["gemini-3.8-flash"])

    def test_explicit_model_has_no_chain(self):
        b, tried = self._backend({}, model="gemini-3.5-flash-lite")
        b.complete("s", "u")
        self.assertEqual(tried, ["gemini-3.5-flash-lite"])


if __name__ == "__main__":
    unittest.main()
