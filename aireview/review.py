"""Send diff chunks to a model and turn its answers into clean findings."""

from __future__ import annotations

import json
import re
import threading
from concurrent.futures import ThreadPoolExecutor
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


_THINK_RE = re.compile(r"<think(?:ing)?>.*?</think(?:ing)?>", re.S | re.I)
_FENCE_RE = re.compile(r"```(?:json|JSON)?[ \t]*\n(.*?)\n[ \t]*```", re.S)


def _looks_like_answer(value) -> bool:
    return isinstance(value, list) or (isinstance(value, dict) and
                                       any(k in value for k in ("findings", "issues", "edits")))


def extract_json(text: str):
    """Parse the JSON answer from a model reply.

    Tolerates <think> blocks, prose before/after the JSON, and ```json fences, without being
    fooled by code fences *inside* the JSON (a suggested fix often contains one).
    """
    text = _THINK_RE.sub("", text or "").strip()
    # 1. the whole reply is the answer (the normal case)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    # 2. a fenced block that is itself valid JSON
    for block in _FENCE_RE.findall(text):
        try:
            value = json.loads(block)
        except json.JSONDecodeError:
            continue
        if _looks_like_answer(value):
            return value
    # 3. the first JSON object/array embedded in prose that looks like an answer
    decoder = json.JSONDecoder()
    fallback = None
    for i, ch in enumerate(text):
        if ch not in "{[":
            continue
        try:
            value, _ = decoder.raw_decode(text, i)
        except json.JSONDecodeError:
            continue
        if _looks_like_answer(value):
            return value
        if fallback is None and isinstance(value, dict):
            fallback = value
    if fallback is not None:
        return fallback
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


def build_system_prompt(rules: list[str] | None = None) -> str:
    """The reviewer prompt, plus the project's own rules from .aireview.toml."""
    if not rules:
        return SYSTEM_PROMPT
    listed = "\n".join(f"- {r.strip()}" for r in rules if r and r.strip())
    return (SYSTEM_PROMPT + "\n\nTEAM RULES for this project. A clear violation of one of these in the added "
            "lines is a finding: start its title with \"Rule: \", and use severity medium unless it is also a "
            "security or data-loss problem (then high). Don't report a rule when the code follows it.\n" + listed)


def review_chunks(chunks: list[Chunk], backend: Backend,
                  on_progress: Callable[..., None] | None = None,
                  context_for: Callable[[Chunk], tuple[str, int]] | None = None,
                  *, system_prompt: str | None = None, jobs: int = 1, cache=None) -> ReviewResult:
    """Review each chunk, `jobs` at a time.

    context_for(chunk) may return (related code, number of definitions).
    on_progress(i, total, chunk, n_related, cached=bool) is called as each chunk starts.
    cache (aireview.cache.Cache) skips chunks whose exact request was reviewed before.
    """
    system = system_prompt or SYSTEM_PROMPT
    lock = threading.Lock()
    counter = iter(range(1, len(chunks) + 1))

    def one(chunk: Chunk) -> tuple[list[Finding], list[str]]:
        context, n_related = context_for(chunk) if context_for else ("", 0)
        prompt = build_user_prompt(chunk, context)
        key = cache.key(system, prompt) if cache else None
        hit = cache.get(key) if cache else None
        with lock:
            i = next(counter)
            if on_progress:
                on_progress(i, len(chunks), chunk, n_related, cached=hit is not None)
        if hit is not None:
            return [Finding(**f) for f in hit], []
        for attempt in range(2):  # small models sometimes return broken JSON: retry once
            try:
                found = normalize(extract_json(backend.complete(system, prompt)), chunk)
            except ValueError:
                if attempt == 1:
                    return [], [f"{chunk.path}: model did not return valid JSON"]
                continue
            if cache:
                cache.put(key, [f.to_dict() for f in found])
            return found, []
        return [], []

    findings: list[Finding] = []
    errors: list[str] = []
    if jobs <= 1 or len(chunks) <= 1:
        results = [one(c) for c in chunks]
    else:
        with ThreadPoolExecutor(max_workers=jobs) as pool:
            results = list(pool.map(one, chunks))  # keeps chunk order; re-raises BackendError
    for found, errs in results:
        findings += found
        errors += errs
    seen = set()
    unique = []
    for f in findings:
        key = (f.file, f.line, f.title.lower())
        if key not in seen:
            seen.add(key)
            unique.append(f)
    return ReviewResult(sort_findings(unique), errors, len(chunks))


def sort_findings(findings: list[Finding]) -> list[Finding]:
    """Grouped by file; files with the most serious findings first; then by severity and line."""
    order = {s: i for i, s in enumerate(SEVERITIES)}
    worst: dict[str, int] = {}
    for f in findings:
        worst[f.file] = min(worst.get(f.file, 9), order[f.severity])
    return sorted(findings, key=lambda f: (worst[f.file], f.file, order[f.severity], f.line or 0))
