import argparse
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock

from aireview.backends import Backend
from aireview.bench import Case, Expect, load_cases, run_case, score, summarize
from aireview.cache import Cache
from aireview.cli import main, resolve_settings
from aireview.config import ConfigError, load_config, validate, write_starter
from aireview.diff import parse_diff, to_chunks
from aireview.report import to_html, to_sarif
from aireview.review import Finding, SYSTEM_PROMPT, build_system_prompt, review_chunks


def git(*args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def make_repo() -> str:
    root = tempfile.mkdtemp(prefix="aireview-test-")
    git("init", "-q", cwd=root)
    git("config", "user.email", "t@t.invalid", cwd=root)
    git("config", "user.name", "t", cwd=root)
    return root


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.root = make_repo()

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def write(self, text):
        with open(os.path.join(self.root, ".aireview.toml"), "w", encoding="utf-8") as fh:
            fh.write(text)

    def test_starter_is_valid_and_not_overwritten(self):
        write_starter(self.root)
        cfg = load_config(self.root)
        self.assertEqual(cfg.get("min_severity"), "low")
        self.assertEqual(cfg.get("rules"), [])
        with self.assertRaises(FileExistsError):
            write_starter(self.root)

    def test_values_and_aireview_table(self):
        self.write('[aireview]\nrules = ["No print() in production", "  "]\njobs = 2\nignore = ["gen/*"]\n')
        cfg = load_config(self.root)
        self.assertEqual(cfg.get("rules"), ["No print() in production"])
        self.assertEqual((cfg.get("jobs"), cfg.get("ignore")), (2, ["gen/*"]))

    def test_errors_are_clear(self):
        for text, msg in [("jobz = 2", "unknown setting"), ("jobs = true", "must be int"),
                          ('min_severity = "huge"', "min_severity must be"), ("jobs = 0", "at least 1"),
                          ("rules = [1]", "must be a string"), ("rules = [", "not valid TOML")]:
            self.write(text)
            with self.assertRaisesRegex(ConfigError, msg):
                load_config(self.root)

    def test_precedence_flag_env_config_default(self):
        self.write('backend = "freellmapi"\nfail_on = "high"\njobs = 3\n')
        ns = lambda **kw: argparse.Namespace(**{**dict(  # noqa: E731
            cwd=self.root, backend=None, model=None, min_severity=None, fail_on=None, max_chars=None,
            no_cache=False, no_context=False, context_chars=None, timeout=None, jobs=None), **kw})
        with mock.patch.dict(os.environ, {"AIREVIEW_BACKEND": "", "AIREVIEW_MODEL": ""}):
            a = ns(); resolve_settings(a)
            self.assertEqual((a.backend, a.fail_on, a.jobs, a.min_severity), ("freellmapi", "high", 3, "low"))
        with mock.patch.dict(os.environ, {"AIREVIEW_BACKEND": "omniroute"}):
            a = ns(); resolve_settings(a)
            self.assertEqual(a.backend, "omniroute")             # env beats config
            a = ns(backend="gemini", jobs=1); resolve_settings(a)
            self.assertEqual((a.backend, a.jobs), ("gemini", 1))  # flag beats env and config


class CacheTests(unittest.TestCase):
    def test_round_trip_scope_and_expiry(self):
        d = tempfile.mkdtemp()
        try:
            c = Cache(d, scope="gemini|")
            k = c.key("sys", "prompt")
            self.assertIsNone(c.get(k))
            c.put(k, [{"file": "a.py", "line": 1, "severity": "high", "title": "t",
                       "explanation": "", "suggestion": ""}])
            self.assertEqual(c.get(k)[0]["title"], "t")
            self.assertNotEqual(Cache(d, scope="ollama|").key("sys", "prompt"), k)
            self.assertNotEqual(c.key("sys2", "prompt"), k)
            self.assertIsNone(Cache(d, ttl=-1).get(k))
            self.assertEqual(c.clear(), 1)
        finally:
            shutil.rmtree(d, ignore_errors=True)


DIFF = "".join(
    f"diff --git a/f{i}.py b/f{i}.py\n--- /dev/null\n+++ b/f{i}.py\n@@ -0,0 +1,1 @@\n+x = {i}\n" for i in range(6))


class CountingBackend(Backend):
    name = "fake"

    def __init__(self, delay=0.05):
        super().__init__("m")
        self.delay = delay
        self.calls = 0
        self.max_parallel = 0
        self._now = 0
        self._lock = threading.Lock()
        self.systems = []

    def complete(self, system, user):
        with self._lock:
            self.calls += 1
            self._now += 1
            self.max_parallel = max(self.max_parallel, self._now)
            self.systems.append(system)
        time.sleep(self.delay)
        with self._lock:
            self._now -= 1
        return json.dumps({"findings": [{"line": 1, "severity": "medium", "title": "x is magic"}]})


class ReviewV2Tests(unittest.TestCase):
    def test_parallel_keeps_order_and_uses_workers(self):
        chunks = to_chunks(parse_diff(DIFF))
        b = CountingBackend()
        result = review_chunks(chunks, b, jobs=4)
        self.assertEqual([f.file for f in result.findings], [f"f{i}.py" for i in range(6)])
        self.assertGreater(b.max_parallel, 1)

    def test_cache_skips_second_run(self):
        chunks = to_chunks(parse_diff(DIFF))
        d = tempfile.mkdtemp()
        try:
            b = CountingBackend(delay=0)
            seen = []
            review_chunks(chunks, b, cache=Cache(d), on_progress=lambda *a, **k: seen.append(k["cached"]))
            review_chunks(chunks, b, cache=Cache(d), on_progress=lambda *a, **k: seen.append(k["cached"]))
            self.assertEqual(b.calls, 6)
            self.assertEqual(seen, [False] * 6 + [True] * 6)
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_extract_json_real_world_replies(self):
        from aireview.review import extract_json
        # valid JSON whose suggestion contains a code fence (captured from a real FreeLLMAPI reply)
        inner_fence = json.dumps({"findings": [{"line": 4, "title": "XSS",
                                                "suggestion": "Use:\n```js\ndiv.textContent = x;\n```"}]}, indent=2)
        self.assertEqual(extract_json(inner_fence)["findings"][0]["line"], 4)
        # reasoning text before the answer, with braces in it
        thinking = 'Thinking: the {user} object... so I answer:\n{"findings": [{"line": 2, "title": "t"}]}\nDone.'
        self.assertEqual(extract_json(thinking)["findings"][0]["line"], 2)
        # <think> block and a ```json fence
        fenced = '<think>maybe {"findings": []}?</think>\nHere:\n```json\n{"findings": [{"line": 9, "title": "t"}]}\n```'
        self.assertEqual(extract_json(fenced)["findings"][0]["line"], 9)
        # fix replies use "edits"
        self.assertIn("edits", extract_json('ok {"edits": []} bye'))
        with self.assertRaises(ValueError):
            extract_json("no json at all")

    def test_findings_grouped_by_file_worst_first(self):
        from aireview.review import sort_findings
        fs = [Finding("b.py", 9, "low", "1"), Finding("a.py", 3, "medium", "2"),
              Finding("b.py", 2, "high", "3"), Finding("a.py", 1, "medium", "4")]
        self.assertEqual([(f.file, f.title) for f in sort_findings(fs)],
                         [("b.py", "3"), ("b.py", "1"), ("a.py", "4"), ("a.py", "2")])

    def test_rules_reach_the_prompt(self):
        self.assertEqual(build_system_prompt([]), SYSTEM_PROMPT)
        p = build_system_prompt(["Money is integer cents", " "])
        self.assertIn("TEAM RULES", p)
        self.assertIn("- Money is integer cents", p)
        self.assertIn('"Rule: "', p)


class ReportTests(unittest.TestCase):
    F = [Finding("src/a.py", 7, "high", "SQL <injection>", "bad & worse", "use params"),
         Finding("src\\b.js", None, "low", "nit", "", "")]

    def test_sarif(self):
        s = to_sarif(self.F, "gemini-x")
        run = s["runs"][0]
        self.assertEqual(s["version"], "2.1.0")
        self.assertEqual([r["id"] for r in run["tool"]["driver"]["rules"]],
                         ["aireview/high", "aireview/medium", "aireview/low"])
        r0, r1 = run["results"]
        self.assertEqual((r0["level"], r0["ruleId"]), ("error", "aireview/high"))
        loc = r0["locations"][0]["physicalLocation"]
        self.assertEqual((loc["artifactLocation"]["uri"], loc["region"]["startLine"]), ("src/a.py", 7))
        self.assertIn("Fix: use params", r0["message"]["text"])
        self.assertEqual(r1["locations"][0]["physicalLocation"]["artifactLocation"]["uri"], "src/b.js")
        self.assertEqual(r1["locations"][0]["physicalLocation"]["region"]["startLine"], 1)
        json.dumps(s)

    def test_html_escapes_and_summarises(self):
        h = to_html(self.F, "m", ["oops <b>"])
        self.assertIn("SQL &lt;injection&gt;", h)
        self.assertIn("bad &amp; worse", h)
        self.assertIn("oops &lt;b&gt;", h)
        self.assertNotIn("<injection>", h)
        self.assertIn("prefers-color-scheme: dark", h)
        self.assertIn("No problems found", to_html([]))

    def test_html_shows_flagged_code_from_the_diff(self):
        diff = ("diff --git a/src/a.py b/src/a.py\n--- a/src/a.py\n+++ b/src/a.py\n@@ -5,2 +5,4 @@\n"
                " keep = 1\n stay = 2\n+q = 'x' + name\n+db.run(q)\n"
                "diff --git a/src/ok.py b/src/ok.py\n--- a/src/ok.py\n+++ b/src/ok.py\n@@ -1 +1,2 @@\n x = 1\n+y = 2\n")
        chunks = to_chunks(parse_diff(diff))
        h = to_html(self.F[:1], "m", [], chunks=chunks, elapsed=1.5, cached=1, rules=2, source="--staged")
        self.assertIn('data-nos="01"', h)                 # line 7 is highlighted and tagged 01
        self.assertIn("db.run(q)", h)                     # code around it is shown
        self.assertIn('<span class="where">line 7 · 01</span>', h)
        self.assertIn('class="ln flag high"', h)          # the flagged line carries its severity
        self.assertIn('class="spec sev-high"', h)         # src/a.py is examined as high
        self.assertIn('<b>Clear</b><span>src/ok.py</span>', h)   # src/ok.py came back clear
        self.assertIn("1 from cache", h)
        self.assertIn("--staged", h)
        self.assertIn("2 team rules applied", h)
        self.assertIn("Treat the 1 high finding first.", h)
        self.assertIn("The examination", h)
        self.assertIn("function inspectFile(", h)         # motion script is embedded, no external files
        self.assertNotIn("<script src", h)

    def test_html_without_findings_or_chunks(self):
        h = to_html([], "m")
        self.assertNotIn('class="ring reveal', h)
        self.assertIn('<span class="wd">No</span>', h)
        h = to_html(self.F, "m")                          # old call style: findings only, no code windows
        self.assertNotIn('class="ln ', h)
        self.assertIn('<span class="where">line ? · 02</span>', h)

    def test_terminal_tags(self):
        import io
        from aireview.cli import Style, print_report
        from aireview.review import ReviewResult
        result = ReviewResult([Finding("a.py", 2, "high", "Boom", "why", "fix it"),
                               Finding("a.py", 5, "medium", "Meh")], [], 1)
        for on, expect in ((False, ["  [HIGH] line 2", "  [MED]  line 5", "2 to fix  [1 high] [1 med]"]),
                           (True, ["\033[1;38;5;203m HIGH \033[0m", "\033[1;38;5;178m MED  \033[0m"])):
            out = io.StringIO()
            with mock.patch("sys.stdout", out):
                print_report(result, Style(on), 1.0)
            for e in expect:
                self.assertIn(e, out.getvalue())
            self.assertTrue(out.getvalue().isascii())


class ScriptedBackend(Backend):
    """Flags whatever line holds `marker`, plus an optional extra finding."""
    name = "scripted"

    def __init__(self, marker, extra=None):
        super().__init__("m")
        self.marker, self.extra = marker, extra

    def complete(self, system, user):
        findings = []
        for line in user.splitlines():
            if self.marker in line and " + " in line[:9]:
                findings.append({"line": int(line[:5]), "severity": "high", "title": "found it"})
        if self.extra:
            findings.append(self.extra)
        return json.dumps({"findings": findings})


class BenchTests(unittest.TestCase):
    def test_cases_load_and_point_at_real_lines(self):
        cases = load_cases()
        self.assertEqual(len(cases), 14)
        self.assertEqual(sum(len(c.expects) for c in cases), 12)
        self.assertEqual(sum(1 for c in cases if c.cross_file), 5)

    def test_score(self):
        case = Case("c", "", {}, {"a.py": "x\n"}, [Expect("a.py", 10, "bug")])
        r = score(case, [Finding("a.py", 12, "high", "hit"), Finding("a.py", 1, "medium", "fa"),
                         Finding("a.py", 3, "low", "nit")])
        self.assertEqual((r.caught, r.missed, len(r.false_alarms), r.noise), (["bug"], [], 1, 1))
        r = score(case, [Finding("a.py", 13, "high", "too far"), Finding("b.py", 10, "high", "wrong file")])
        self.assertEqual((r.caught, r.missed, len(r.false_alarms)), ([], ["bug"], 2))

    def test_run_case_end_to_end_with_context(self):
        case = next(c for c in load_cases(only=["py-cross-file-arg-order"]))
        r = run_case(case, ScriptedBackend("ok = charge("), context=True)
        self.assertEqual((r.caught, r.missed, r.false_alarms, r.error), (["arguments swapped"], [], [], None))
        clean = next(c for c in load_cases(only=["js-clean-feature"]))
        r = run_case(clean, ScriptedBackend("@@never@@", extra={"line": 3, "severity": "medium", "title": "fa"}))
        s = summarize([r])
        self.assertEqual((s.bugs, s.false_alarms, s.clean_cases, s.clean_quiet), (0, 1, 1, 0))


class CliTests(unittest.TestCase):
    def test_init_command(self):
        root = make_repo()
        try:
            self.assertEqual(main(["init", "-C", root]), 0)
            self.assertTrue(os.path.isfile(os.path.join(root, ".aireview.toml")))
            self.assertEqual(main(["init", "-C", root]), 1)
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_bad_config_is_reported(self):
        root = make_repo()
        try:
            with open(os.path.join(root, ".aireview.toml"), "w") as fh:
                fh.write("nonsense = 1\n")
            self.assertEqual(main(["-C", root, "-b", "gemini"]), 2)
        finally:
            shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
