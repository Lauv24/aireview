"""Send diff chunks to a model and turn its answers into clean findings."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, asdict
from typing import Callable

from .backends import Backend
from .diff import Chunk

SEVERITIES = ("high", "medium", "low")

SYSTEM_PROMPT = """You are a senior software engineer doing a careful code review.
You are shown a diff of ONE file. Each line starts with its line number in the new file,
then a marker: "+" added, " " unchanged context, "-" removed (removed lines have no number).

Review ONLY the added lines ("+"). Use context lines only to understand them.
Report real problems a good reviewer would block or flag:
bugs and wrong logic, crashes, unhandled errors, security issues (injection, secrets,
unsafe input), resource leaks, race conditions, serious performance problems,
and misleading names or code that will clearly cause mistakes.
Do NOT report: formatting, style preferences, missing comments, or praise.
If there are no real problems, return an empty list. Do not invent issues.

You may also be given RELATED CODE from elsewhere in the project: the definitions of
functions, classes and constants the changed lines use. Use it to check that the changed
lines use them correctly: argument order and count, units (e.g. cents vs dollars), types,
return values that must be checked, async functions that must be awaited, exceptions they
raise. Never report problems located inside the related code itself.

Respond with JSON only, in exactly this shape:
{"findings": [{"line": <number of the added line>,
               "severity": "high" | "medium" | "low",
               "title": "<short summary, under 80 characters>",
               "explanation": "<why this is a problem, 1-3 sentences>",
               "suggestion": "<concrete fix, may include a short code snippet>"}]}

severity: high = bug, crash, data loss or security hole; medium = likely problem
or fragile code; low = minor but worth fixing."""


@dataclass
class Finding:
    file: str
    line: int | None
    severity: str
    title: str
    explanation: str = ""
    suggestion: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


def build_user_prompt(chunk: Chunk, context: str = "") -> str:
    prompt = f"File: {chunk.path}\n\n```diff\n{chunk.text}\n```"
    if context:
        prompt += ("\n\nRELATED CODE from elsewhere in the project (read-only context; "
                   "report nothing inside it):\n```\n" + context + "\n```")
    return prompt


def extract_json(text: str):
    """Parse JSON from a model reply, tolerating code fences and extra prose."""
    text = (text or "").strip()
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if fence:
        text = fence.group(1).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    for open_c, close_c in (("{", "}"), ("[", "]")):
        start, end = text.find(open_c), text.rfind(close_c)
        if start != -1 and end > start:
            try:
                return json.loads(text[start:end + 1])
            except json.JSONDecodeError:
                continue
    raise ValueError("model reply was not valid JSON")


def _as_int(v) -> int | None:
    try:
        return int(str(v).strip().lstrip("L"))
    except (TypeError, ValueError):
        return None


def normalize(raw, chunk: Chunk) -> list[Finding]:
    items = raw.get("findings", raw.get("issues", [])) if isinstance(raw, dict) else raw
    if isinstance(items, dict):  # a single finding instead of a list
        items = [items]
    if not isinstance(items, list):
        return []
    out: list[Finding] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        title = str(it.get("title") or it.get("issue") or it.get("message") or "").strip()
        if not title:
            continue
        sev = str(it.get("severity", "medium")).lower().strip()
        sev = {"critical": "high", "error": "high", "major": "high", "warning": "medium",
               "minor": "low", "info": "low", "nit": "low"}.get(sev, sev)
        if sev not in SEVERITIES:
            sev = "medium"
        line = _as_int(it.get("line"))
        if line is not None and chunk.lines and line not in chunk.lines:
            line = None  # model pointed at a line it was not shown
        out.append(Finding(
            file=chunk.path, line=line, severity=sev, title=title[:200],
            explanation=str(it.get("explanation") or it.get("description") or "").strip(),
            suggestion=str(it.get("suggestion") or it.get("fix") or "").strip(),
        ))
    return out


@dataclass
class ReviewResult:
    findings: list[Finding]
    errors: list[str]
    chunks: int


def review_chunks(chunks: list[Chunk], backend: Backend,
                  on_progress: Callable[[int, int, Chunk, int], None] | None = None,
                  context_for: Callable[[Chunk], tuple[str, int]] | None = None) -> ReviewResult:
    """Review each chunk. `context_for(chunk)` may return (related code, number of definitions)."""
    findings: list[Finding] = []
    errors: list[str] = []
    for i, chunk in enumerate(chunks, 1):
        context, n_related = context_for(chunk) if context_for else ("", 0)
        if on_progress:
            on_progress(i, len(chunks), chunk, n_related)
        prompt = build_user_prompt(chunk, context)
        for attempt in range(2):  # small models sometimes return broken JSON: retry once
            try:
                findings += normalize(extract_json(backend.complete(SYSTEM_PROMPT, prompt)), chunk)
                break
            except ValueError:
                if attempt == 1:
                    errors.append(f"{chunk.path}: model did not return valid JSON")
    seen = set()
    unique = []
    for f in findings:
        key = (f.file, f.line, f.title.lower())
        if key not in seen:
            seen.add(key)
            unique.append(f)
    order = {s: i for i, s in enumerate(SEVERITIES)}
    unique.sort(key=lambda f: (order[f.severity], f.file, f.line or 0))
    return ReviewResult(unique, errors, len(chunks))
