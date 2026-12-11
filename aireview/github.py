"""Post findings to a GitHub pull request as an inline review (used from GitHub Actions)."""

from __future__ import annotations

import hashlib
import json
import os
import re
import urllib.error
import urllib.request
from dataclasses import dataclass

from .review import SEVERITIES, Finding

MARKER = "<!-- aireview:{key} -->"
MARKER_RE = re.compile(r"<!-- aireview:([0-9a-f]{12}) -->")
# GitHub Markdown alert box per severity: red, yellow and blue, with GitHub's own icons
SEV_ALERT = {"high": "CAUTION", "medium": "WARNING", "low": "NOTE"}


class GitHubError(Exception):
    pass


@dataclass
class PRContext:
    repo: str        # "owner/name"
    number: int
    base_sha: str
    head_sha: str


def load_pr_context(event_path: str | None = None, repo: str | None = None) -> PRContext:
    """Read the pull request details GitHub Actions provides for pull_request events."""
    event_path = event_path or os.environ.get("GITHUB_EVENT_PATH")
    repo = repo or os.environ.get("GITHUB_REPOSITORY")
    if not event_path or not repo:
        raise GitHubError("--github-review only works inside GitHub Actions "
                          "(GITHUB_EVENT_PATH and GITHUB_REPOSITORY are not set)")
    with open(event_path, encoding="utf-8") as fh:
        event = json.load(fh)
    pr = event.get("pull_request")
    if not pr:
        raise GitHubError("this workflow run was not triggered by a pull_request event")
    return PRContext(repo, int(pr["number"]), pr["base"]["sha"], pr["head"]["sha"])


def finding_key(f: Finding) -> str:
    """Identity of a finding across runs. Models reword titles from run to run, so a
    finding on a line is keyed by file and line only (one aireview comment per line)."""
    raw = f"{f.file}|{f.line}" if f.line else f"{f.file}|?|{f.title.strip().lower()}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


def _quote(text: str) -> str:
    return "\n".join("> " + line if line else ">" for line in text.splitlines())


# Model output is untrusted: the diff it reads can tell it what to say. Everything it writes is
# made inert before it's posted under the bot's name, so it can't ping people with @mentions,
# show images or links, use raw HTML, or plant a hidden aireview marker.
_MENTION_RE = re.compile(r"@(?=[A-Za-z0-9_-])")


def _no_marker(text: str) -> str:
    return text.replace("<!--", "<!​--")


# `inline code` renders literally (no mentions, links or HTML), so it is left readable as is
_CODE_SPAN_RE = re.compile(r"(`+)(?:(?!\1).)+?\1", re.S)


def _inert(text: str) -> str:
    text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    text = text.replace("[", "\\[").replace("]", "\\]")
    return _MENTION_RE.sub("@​", text)


def _safe(text: str, one_line: bool = False) -> str:
    text = _no_marker(text)
    if one_line:
        text = " ".join(text.split())
    out, pos = [], 0
    for m in _CODE_SPAN_RE.finditer(text):
        out.append(_inert(text[pos:m.start()]))
        out.append(m.group(0))
        pos = m.end()
    out.append(_inert(text[pos:]))
    return "".join(out)


def _name(path: str) -> str:
    """A file path for inside `backticks`: one line, no backticks of its own."""
    return " ".join(path.replace("`", "'").split())


def _fence(code: str) -> str:
    """A code block whose fence is longer than any run of backticks inside it."""
    longest = max((len(m) for m in re.findall(r"`+", code)), default=0)
    ticks = "`" * max(3, longest + 1)
    return f"{ticks}\n{_no_marker(code.strip())}\n{ticks}"


def format_comment(f: Finding) -> str:
    head = f"[!{SEV_ALERT[f.severity]}]\n**{f.severity.capitalize()} · {_safe(f.title, one_line=True)}**"
    parts = [_quote(head + (f"\n{_safe(f.explanation)}" if f.explanation else ""))]
    if f.suggestion:
        fix = f.suggestion
        if "\n" in fix or any(c in fix for c in "()=;{}`"):
            fix = _fence(fix)
        else:
            fix = _safe(fix)
        parts.append(f"**Suggested fix**\n{fix}")
    parts.append(MARKER.format(key=finding_key(f)))
    return "\n\n".join(parts)


def format_summary(findings: list[Finding], model: str, unplaced: list[Finding],
                   errors: list[str]) -> str:
    if not findings:
        head = f"**aireview** found no problems in this pull request. Model: `{model}`."
    else:
        counts = ", ".join(f"{sum(1 for f in findings if f.severity == s)} {s}"
                           for s in SEVERITIES if any(f.severity == s for f in findings))
        head = f"**aireview** found {len(findings)} problem(s): {counts}. Model: `{model}`."
    lines = [head]
    if unplaced:
        lines.append("\nThese could not be attached to a specific line:")
        for f in unplaced:
            lines.append(f"- **{f.severity.upper()}** `{_name(f.file)}`: **{_safe(f.title, one_line=True)}**. "
                         f"{_safe(f.explanation, one_line=True)}".rstrip())
    for e in errors:
        lines.append("\n" + _quote(f"[!WARNING]\n{e}"))
    return "\n".join(lines)


def step_summary(findings: list[Finding], model: str) -> str:
    """Markdown table for the Actions run page ($GITHUB_STEP_SUMMARY)."""
    out = [f"## aireview ({model})", ""]
    if not findings:
        return "\n".join(out + ["No problems found."]) + "\n"
    out += ["| Severity | File | Line | Issue |", "|---|---|---|---|"]
    for f in findings:
        title = _safe(f.title, one_line=True).replace("|", "\\|")
        out.append(f"| **{f.severity.upper()}** | `{_name(f.file).replace('|', '/')}` | {f.line or '?'} | {title} |")
    return "\n".join(out) + "\n"


class GitHubClient:
    def __init__(self, token: str | None = None, api: str | None = None):
        self.token = token or os.environ.get("GITHUB_TOKEN")
        if not self.token:
            raise GitHubError("GITHUB_TOKEN is not set")
        self.api = (api or os.environ.get("GITHUB_API_URL", "https://api.github.com")).rstrip("/")

    def request(self, method: str, path: str, body: dict | None = None):
        req = urllib.request.Request(
            self.api + path, method=method,
            data=json.dumps(body).encode("utf-8") if body is not None else None,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "aireview",
                "Content-Type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")[:400]
            raise GitHubError(f"GitHub API {method} {path} failed: HTTP {e.code} {detail}") from e

    def own_login(self) -> str | None:
        """The account this token posts as, when GitHub will say (personal tokens). The
        Actions token can't read /user, and posts as a Bot account instead."""
        if not hasattr(self, "_login"):
            try:
                me = self.request("GET", "/user")
                self._login = me.get("login") if isinstance(me, dict) else None
            except GitHubError:
                self._login = None
        return self._login

    def _posted_by_us(self, comment: dict) -> bool:
        user = comment.get("user") or {}
        login = self.own_login()
        return user.get("type") == "Bot" or (login is not None and user.get("login") == login)

    def existing_keys(self, ctx: PRContext) -> set[str]:
        """Markers of findings already posted on this PR, so re-runs don't repeat them.
        Only aireview's own comments count: anyone can write a marker into a comment, and a
        trusted fake one would hide the real finding on that line."""
        keys: set[str] = set()
        for page in range(1, 11):
            items = self.request("GET", f"/repos/{ctx.repo}/pulls/{ctx.number}/comments?per_page=100&page={page}") or []
            for c in items:
                if self._posted_by_us(c):
                    keys.update(MARKER_RE.findall(c.get("body", "")))
            if len(items) < 100:
                break
        return keys

    def post_review(self, ctx: PRContext, findings: list[Finding], model: str,
                    errors: list[str] | None = None) -> dict:
        """Post one review with inline comments. Returns a small report of what happened."""
        errors = errors or []
        seen = self.existing_keys(ctx)
        new = [f for f in findings if finding_key(f) not in seen]
        inline = [f for f in new if f.line]
        unplaced = [f for f in new if not f.line]
        skipped = len(findings) - len(new)

        if not new:  # nothing new to say: don't spam the PR on every push
            return {"posted": 0, "skipped": skipped, "inline": 0}

        comments = [{"path": f.file, "line": f.line, "side": "RIGHT", "body": format_comment(f)}
                    for f in inline]
        body = format_summary(new, model, unplaced, errors)
        payload = {"commit_id": ctx.head_sha, "event": "COMMENT", "body": body, "comments": comments}
        path = f"/repos/{ctx.repo}/pulls/{ctx.number}/reviews"
        try:
            self.request("POST", path, payload)
        except GitHubError as e:
            if "HTTP 422" not in str(e) or not comments:
                raise
            # A line GitHub won't accept: fall back to listing everything in the review body.
            payload["comments"] = []
            payload["body"] = format_summary(new, model, new, errors)
            self.request("POST", path, payload)
            return {"posted": len(new), "skipped": skipped, "inline": 0}
        return {"posted": len(new), "skipped": skipped, "inline": len(comments)}
