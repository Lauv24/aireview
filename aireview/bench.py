"""`aireview bench`: measure how well a model reviews code.

Each case in bench_cases/ is a small realistic change with known planted bugs (or none).
aireview reviews it exactly as it would a real change (git diff, project context, same prompt),
then the findings are scored:
  caught       a planted bug flagged on its line (within 2 lines)
  missed       a planted bug nobody flagged
  false alarm  a medium/high finding that matches no planted bug
  noise        a low-severity finding that matches no planted bug (not counted against the model)
"""

from __future__ import annotations

import os
import subprocess
import tempfile
import time
import tomllib
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from .backends import Backend, BackendError
from .context import ProjectIndex, build_context
from .diff import get_diff, parse_diff, to_chunks
from .review import Finding, build_system_prompt, review_chunks

CASES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bench_cases")
LINE_TOLERANCE = 2


@dataclass
class Expect:
    file: str
    line: int
    bug: str


@dataclass
class Case:
    name: str
    description: str
    base: dict[str, str]
    change: dict[str, str]
    expects: list[Expect]
    cross_file: bool = False


@dataclass
class CaseResult:
    name: str
    expected: int
    caught: list[str] = field(default_factory=list)
    missed: list[str] = field(default_factory=list)
    false_alarms: list[Finding] = field(default_factory=list)
    noise: int = 0
    seconds: float = 0.0
    error: str | None = None
    cross_file: bool = False


def _content(text: str) -> str:
    return text[1:] if text.startswith("\n") else text  # TOML ''' blocks start with a newline


def load_cases(directory: str = CASES_DIR, only: list[str] | None = None) -> list[Case]:
    cases = []
    for name in sorted(os.listdir(directory)):
        if not name.endswith(".toml"):
            continue
        with open(os.path.join(directory, name), "rb") as fh:
            data = tomllib.load(fh)
        if only and data["name"] not in only:
            continue
        base = {f["path"]: _content(f["content"]) for f in data.get("base", [])}
        change = {f["path"]: _content(f["content"]) for f in data.get("change", [])}
        expects = []
        for e in data.get("expect", []):
            lines = change[e["file"]].splitlines()
            line = next((i for i, text in enumerate(lines, 1) if e["contains"] in text), None)
            if line is None:
                raise ValueError(f"{name}: '{e['contains']}' not found in {e['file']}")
            expects.append(Expect(e["file"], line, e.get("bug", e["contains"])))
        cases.append(Case(data["name"], data.get("description", ""), base, change, expects,
                          bool(data.get("cross_file", False))))
    return cases


def _git(args: list[str], cwd: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def _write(root: str, files: dict[str, str]) -> None:
    for rel, text in files.items():
        path = os.path.join(root, rel)
        os.makedirs(os.path.dirname(path) or root, exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)


def score(case: Case, findings: list[Finding]) -> CaseResult:
    result = CaseResult(case.name, len(case.expects), cross_file=case.cross_file)
    used: set[int] = set()
    for e in case.expects:
        match = next((i for i, f in enumerate(findings) if i not in used and f.file == e.file
                      and f.line is not None and abs(f.line - e.line) <= LINE_TOLERANCE), None)
        if match is None:
            result.missed.append(e.bug)
        else:
            used.add(match)
            result.caught.append(e.bug)
    for i, f in enumerate(findings):
        if i in used:
            continue
        if f.severity == "low":
            result.noise += 1
        else:
            result.false_alarms.append(f)
    return result


def run_case(case: Case, backend: Backend, context: bool = True, rules: list[str] | None = None) -> CaseResult:
    start = time.time()
    with tempfile.TemporaryDirectory(prefix="aireview-bench-", ignore_cleanup_errors=True) as root:
        _git(["init", "-q"], root)
        _git(["config", "user.email", "bench@aireview.invalid"], root)
        _git(["config", "user.name", "aireview bench"], root)
        _git(["config", "core.autocrlf", "false"], root)
        _write(root, case.base or {".keep": ""})
        _git(["add", "-A"], root)
        _git(["commit", "-q", "-m", "base"], root)
        _write(root, case.change)
        _git(["add", "-A"], root)
        chunks = to_chunks(parse_diff(get_diff("staged", cwd=root)))
        context_for = None
        if context:
            index = ProjectIndex(root)
            context_for = lambda chunk: build_context(chunk, index)  # noqa: E731
        try:
            review = review_chunks(chunks, backend, context_for=context_for,
                                   system_prompt=build_system_prompt(rules))
        except BackendError as e:
            r = CaseResult(case.name, len(case.expects), missed=[e.bug for e in case.expects],
                           error=str(e).splitlines()[0][:200], cross_file=case.cross_file)
            r.seconds = time.time() - start
            return r
    result = score(case, review.findings)
    if review.errors:
        result.error = "; ".join(review.errors)
    result.seconds = time.time() - start
    return result


def run_benchmark(cases: list[Case], backend: Backend, context: bool = True, jobs: int = 2,
                  on_result=None) -> list[CaseResult]:
    def one(case: Case) -> CaseResult:
        r = run_case(case, backend, context)
        if on_result:
            on_result(r)
        return r
    if jobs <= 1:
        return [one(c) for c in cases]
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        return list(pool.map(one, cases))


@dataclass
class Summary:
    bugs: int
    caught: int
    cross_bugs: int
    cross_caught: int
    false_alarms: int
    clean_cases: int
    clean_quiet: int
    errors: int
    seconds: float

    @property
    def recall(self) -> float:
        return self.caught / self.bugs if self.bugs else 0.0


def summarize(results: list[CaseResult]) -> Summary:
    return Summary(
        bugs=sum(r.expected for r in results),
        caught=sum(len(r.caught) for r in results),
        cross_bugs=sum(r.expected for r in results if r.cross_file),
        cross_caught=sum(len(r.caught) for r in results if r.cross_file),
        false_alarms=sum(len(r.false_alarms) for r in results),
        clean_cases=sum(1 for r in results if r.expected == 0),
        clean_quiet=sum(1 for r in results if r.expected == 0 and not r.false_alarms and not r.error),
        errors=sum(1 for r in results if r.error),
        seconds=sum(r.seconds for r in results),
    )


def markdown_table(rows: list[tuple[str, Summary]]) -> str:
    out = ["| Setup | Bugs caught | Cross-file bugs | False alarms | Clean changes left alone | Errors |",
           "|---|---|---|---|---|---|"]
    for label, s in rows:
        out.append(f"| {label} | **{s.caught}/{s.bugs}** ({s.recall:.0%}) | {s.cross_caught}/{s.cross_bugs} | "
                   f"{s.false_alarms} | {s.clean_quiet}/{s.clean_cases} | {s.errors} |")
    return "\n".join(out)
