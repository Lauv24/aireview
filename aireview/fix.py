"""`aireview --fix`: ask the model for small, exact edits for each finding,
show each one as a diff, and apply the ones you accept.

Safety rails, because a model is editing your files:
- an edit may only touch a few lines close to the line its finding is on
- overlapping edits are dropped instead of being merged
- the file must be exactly the version that was reviewed
- Python files must still compile after the change, otherwise nothing is written
"""

from __future__ import annotations

import difflib
import os
import re
from dataclasses import dataclass, field
from typing import Callable

from .backends import Backend
from .diff import GitError, run_git
from .review import Finding, extract_json

MAX_FILE_CHARS = 60_000   # bigger files are skipped rather than sent whole
NEAR = 12                 # an edit must be within this many lines of its finding
MAX_EDIT_LINES = 40       # and may replace at most this many lines

FIX_SYSTEM_PROMPT = """You are fixing problems a code reviewer found in ONE file.
The file is shown with a line number before each line. Fix each finding you can fix
safely by replacing a small range of lines.

Respond with JSON only, in exactly this shape:
{"edits": [{"finding": <number of the finding you are fixing>,
            "start_line": <first line to replace>,
            "end_line": <last line to replace, inclusive>,
            "replacement": "<the complete new text for those lines, without line numbers>",
            "imports": ["<a top-level import line the fix needs, if any>"]}]}

Rules:
- Change as little as possible: replace only the lines that must change, at the finding's line.
- Keep the file's exact indentation and style. Separate lines in "replacement" with \\n.
- The replacement must be complete, working code: no placeholders, no "...", no line numbers.
- Put any new top-level import in "imports" (e.g. "import os"); never edit the import lines yourself.
- Keep behaviour the same apart from fixing the problem. For a hard-coded secret,
  read it from an environment variable named after the constant.
- If a finding cannot be fixed safely in a few lines, leave it out."""


@dataclass
class Edit:
    finding: Finding
    start: int                 # 1-based, inclusive
    end: int                   # 1-based, inclusive
    replacement: list[str]
    imports: list[str] = field(default_factory=list)


@dataclass
class SourceFile:
    path: str
    lines: list[str]
    newline: str
    trailing_newline: bool

    @property
    def text(self) -> str:
        return self.render(self.lines)

    def render(self, lines: list[str]) -> str:
        return self.newline.join(lines) + (self.newline if self.trailing_newline and lines else "")


def read_source(path: str) -> SourceFile:
    with open(path, encoding="utf-8", newline="") as fh:
        text = fh.read()
    newline = "\r\n" if "\r\n" in text else "\n"
    return SourceFile(path, text.splitlines(), newline, text.endswith(("\n", "\r")))


def write_source(sf: SourceFile, lines: list[str]) -> None:
    with open(sf.path, "w", encoding="utf-8", newline="") as fh:
        fh.write(sf.render(lines))


# ---------- talking to the model ----------

def build_fix_prompt(path: str, lines: list[str], findings: list[Finding]) -> str:
    numbered = "\n".join(f"{i:>5}  {line}" for i, line in enumerate(lines, 1))
    items = []
    for i, f in enumerate(findings):
        item = f"{i}. line {f.line} [{f.severity}] {f.title}."
        if f.explanation:
            item += f" {f.explanation}"
        if f.suggestion:
            item += f" Reviewer's suggestion: {f.suggestion}"
        items.append(item)
    return f"File: {path}\n\n```\n{numbered}\n```\n\nFindings to fix:\n" + "\n".join(items)


def parse_edits(raw, lines: list[str], findings: list[Finding]) -> tuple[list[Edit], list[str]]:
    """Turn the model's JSON into validated edits. Returns (edits, reasons for rejected ones)."""
    items = raw.get("edits", []) if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        return [], ["the model returned no edits"]
    edits: list[Edit] = []
    rejected: list[str] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        try:
            idx, start, end = int(it.get("finding")), int(it.get("start_line")), int(it.get("end_line"))
        except (TypeError, ValueError):
            rejected.append("an edit without valid line numbers")
            continue
        if not 0 <= idx < len(findings):
            rejected.append(f"an edit for unknown finding #{idx}")
            continue
        f = findings[idx]
        repl = it.get("replacement")
        if not isinstance(repl, str):
            rejected.append(f"line {f.line}: edit has no replacement text")
            continue
        if not 1 <= start <= end <= len(lines):
            rejected.append(f"line {f.line}: edit points outside the file ({start}-{end})")
            continue
        if end - start + 1 > MAX_EDIT_LINES:
            rejected.append(f"line {f.line}: edit too large ({end - start + 1} lines)")
            continue
        if f.line and (end < f.line - NEAR or start > f.line + NEAR):
            rejected.append(f"line {f.line}: edit is too far from the problem (lines {start}-{end})")
            continue
        new_lines = repl.replace("\r\n", "\n").split("\n") if repl else []
        if repl.endswith("\n"):
            new_lines = new_lines[:-1]
        imports = [s.strip() for s in (it.get("imports") or []) if isinstance(s, str) and s.strip()]
        if new_lines == lines[start - 1:end] and not imports:
            continue  # no-op
        edits.append(Edit(f, start, end, new_lines, imports))
    return edits, rejected


# ---------- applying edits ----------

IMPORT_RE = re.compile(r"^(import\s|from\s+\S+\s+import\s|#include\s|using\s+[\w.]+;|const\s+\w+\s*=\s*require\()")


def insert_imports(lines: list[str], imports: list[str]) -> list[str]:
    existing = {line.strip() for line in lines}
    new = [i for i in dict.fromkeys(imports) if i not in existing]
    if not new:
        return lines
    last = max((i for i, line in enumerate(lines) if IMPORT_RE.match(line)), default=None)
    if last is not None:
        # don't split a parenthesised multi-line import
        if "(" in lines[last] and ")" not in lines[last]:
            while last + 1 < len(lines) and ")" not in lines[last]:
                last += 1
        return lines[:last + 1] + new + lines[last + 1:]
    pos = 0
    while pos < len(lines) and lines[pos].startswith("#"):  # shebang / encoding / header comments
        pos += 1
    if pos < len(lines) and lines[pos].lstrip().startswith(('"""', "'''")):  # module docstring
        quote = lines[pos].lstrip()[:3]
        if lines[pos].count(quote) >= 2:
            pos += 1
        else:
            pos += 1
            while pos < len(lines) and quote not in lines[pos]:
                pos += 1
            pos += 1
    return lines[:pos] + new + lines[pos:]


def apply_edits(lines: list[str], edits: list[Edit]) -> tuple[list[str], list[Edit], list[Edit]]:
    """Apply non-overlapping edits. Returns (new lines, applied edits, dropped overlapping edits)."""
    applied, dropped, taken = [], [], []
    for e in sorted(edits, key=lambda e: e.start):
        if any(not (e.end < s or e.start > t) for s, t in taken):
            dropped.append(e)
            continue
        taken.append((e.start, e.end))
        applied.append(e)
    out = list(lines)
    for e in sorted(applied, key=lambda e: e.start, reverse=True):  # bottom-up keeps numbers valid
        out[e.start - 1:e.end] = e.replacement
    return insert_imports(out, [i for e in applied for i in e.imports]), applied, dropped


def preview(path: str, lines: list[str], edit: Edit) -> list[str]:
    new, _, _ = apply_edits(lines, [edit])
    return list(difflib.unified_diff(lines, new, f"a/{path}", f"b/{path}", n=2, lineterm=""))


def python_compiles(text: str, path: str) -> bool:
    try:
        compile(text, path, "exec")
        return True
    except (SyntaxError, ValueError):
        return False


# ---------- the interactive driver ----------

@dataclass
class FixReport:
    applied: int = 0
    declined: int = 0
    files: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def reviewed_version(root: str, path: str, mode: str, ref: str | None) -> str | None:
    """Text of the file as it was reviewed, or None if that is simply the working tree."""
    spec = {"staged": f":{path}", "base": f"HEAD:{path}", "commit": f"{ref}:{path}"}.get(mode)
    return None if spec is None else run_git(["show", spec], root)


def run_fix(findings: list[Finding], backend: Backend, root: str, mode: str = "working",
            ref: str | None = None, ask: Callable[[str], str] = input,
            out: Callable[[str], None] = print, style=lambda code, text: text,
            yes: bool = False) -> FixReport:
    report = FixReport()
    state = {"all": yes, "quit": False}
    by_file: dict[str, list[Finding]] = {}
    for f in findings:
        if f.line:
            by_file.setdefault(f.file, []).append(f)
        else:
            report.notes.append(f"{f.file}: '{f.title}' has no line number, not auto-fixable")

    for path, fs in by_file.items():
        if state["quit"]:
            break
        full = os.path.join(root, path)
        try:
            sf = read_source(full)
        except FileNotFoundError:
            report.notes.append(f"{path}: file not found in the working tree, skipped")
            continue
        except UnicodeDecodeError:
            report.notes.append(f"{path}: not UTF-8 text, skipped")
            continue
        try:
            reviewed = reviewed_version(root, path, mode, ref)
        except GitError:
            reviewed = ""
        if reviewed is not None and reviewed.replace("\r\n", "\n") != sf.text.replace("\r\n", "\n"):
            report.notes.append(f"{path}: changed since the reviewed version, skipped (review your working tree to fix it)")
            continue
        if len(sf.text) > MAX_FILE_CHARS:
            report.notes.append(f"{path}: too large for --fix ({len(sf.text)} characters), skipped")
            continue

        out(style("2", f"asking {backend.name} for fixes in {path} ..."))
        edits: list[Edit] = []
        rejected: list[str] = []
        for attempt in range(2):
            try:
                raw = extract_json(backend.complete(FIX_SYSTEM_PROMPT, build_fix_prompt(path, sf.lines, fs)))
                edits, rejected = parse_edits(raw, sf.lines, fs)
                break
            except ValueError:
                if attempt == 1:
                    report.notes.append(f"{path}: the model did not return valid JSON for fixes")
        report.notes += [f"{path}: rejected {r}" for r in rejected]
        fixed_lines = {e.finding.line for e in edits}
        for f in fs:
            if f.line not in fixed_lines:
                report.notes.append(f"{path}:{f.line}: no safe fix proposed for '{f.title}'")

        chosen: list[Edit] = []
        for e in sorted(edits, key=lambda e: e.start):
            f = e.finding
            out("")
            out(style("1", f"{path}:{f.line}  [{f.severity.upper()}] {f.title}"))
            for line in preview(path, sf.lines, e):
                if line.startswith(("---", "+++")):
                    continue
                color = "32" if line.startswith("+") else "31" if line.startswith("-") else "36" if line.startswith("@@") else ""
                out(style(color, line) if color else line)
            if state["all"]:
                chosen.append(e)
                continue
            answer = ask("Apply this fix? [y]es / [n]o / [a]ll remaining / [q]uit: ").strip().lower()
            if answer in ("a", "all"):
                state["all"] = True
                chosen.append(e)
            elif answer in ("y", "yes"):
                chosen.append(e)
            elif answer in ("q", "quit"):
                state["quit"] = True
                break
            else:
                report.declined += 1

        if not chosen:
            continue
        new_lines, applied, dropped = apply_edits(sf.lines, chosen)
        for d in dropped:
            report.notes.append(f"{path}:{d.finding.line}: fix overlaps another fix, not applied")
        new_text = sf.render(new_lines)
        if path.endswith(".py") and python_compiles(sf.text, path) and not python_compiles(new_text, path):
            report.notes.append(f"{path}: the fixes would break the Python syntax, nothing written")
            continue
        write_source(sf, new_lines)
        report.applied += len(applied)
        report.files.append(path)
    return report
