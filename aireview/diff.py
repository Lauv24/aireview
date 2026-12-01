"""Read git diffs and turn them into line-numbered chunks a model can review."""

from __future__ import annotations

import fnmatch
import re
import subprocess
from dataclasses import dataclass, field


class GitError(Exception):
    pass


# Files that are noise for a code review.
DEFAULT_IGNORES = [
    "*.lock", "package-lock.json", "pnpm-lock.yaml", "yarn.lock", "poetry.lock",
    "*.min.js", "*.min.css", "*.map", "*.svg", "*.png", "*.jpg", "*.jpeg", "*.gif",
    "*.ico", "*.pdf", "*.woff", "*.woff2", "*.ttf", "dist/*", "build/*",
    ".aireview.toml", "aireview.toml",  # our own settings: nothing to review
]

HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def run_git(args: list[str], cwd: str | None = None) -> str:
    try:
        r = subprocess.run(
            ["git", *args], cwd=cwd, capture_output=True,
            text=True, encoding="utf-8", errors="replace",
        )
    except FileNotFoundError as e:
        raise GitError("git is not installed or not on PATH") from e
    if r.returncode != 0:
        raise GitError(r.stderr.strip() or f"git {' '.join(args)} failed")
    return r.stdout


def has_head(cwd: str | None = None) -> bool:
    try:
        run_git(["rev-parse", "--verify", "HEAD"], cwd)
        return True
    except GitError:
        return False


def get_diff(mode: str = "working", ref: str | None = None,
             paths: list[str] | None = None, cwd: str | None = None,
             context: int = 3) -> str:
    """Return a unified diff.

    mode: "working" (all uncommitted changes vs HEAD), "staged",
          "base" (current branch vs ref), "commit" (a single commit).
    """
    run_git(["rev-parse", "--is-inside-work-tree"], cwd)
    common = [f"-U{context}", "--no-color", "--no-ext-diff"]
    if mode == "commit":
        args = ["show", *common, "--format=", ref or "HEAD"]
    elif mode == "base":
        args = ["diff", *common, f"{ref}...HEAD"]
    elif mode == "staged" or not has_head(cwd):
        args = ["diff", *common, "--cached"]
    else:
        args = ["diff", *common, "HEAD"]
    if paths:
        args += ["--", *paths]
    return run_git(args, cwd)


@dataclass
class Chunk:
    path: str
    text: str                      # line-numbered diff shown to the model
    lines: set[int] = field(default_factory=set)  # new-file line numbers visible


@dataclass
class FileDiff:
    path: str
    hunks: list[tuple[str, set[int]]] = field(default_factory=list)


def _ignored(path: str, ignores: list[str]) -> bool:
    name = path.rsplit("/", 1)[-1]
    return any(fnmatch.fnmatch(path, p) or fnmatch.fnmatch(name, p) for p in ignores)


def parse_diff(diff: str, ignores: list[str] | None = None) -> list[FileDiff]:
    """Parse a unified diff into files and hunks, numbering lines of the new file.

    Added lines look like `   12 + code`, context lines `   12   code`,
    removed lines `      - code` (they have no line number in the new file).
    Deleted and binary files are skipped.
    """
    ignores = DEFAULT_IGNORES if ignores is None else ignores
    files: list[FileDiff] = []
    cur: FileDiff | None = None
    hunk: list[str] = []
    hunk_lines: set[int] = set()
    new_line = 0
    has_added = False

    def close_hunk():
        nonlocal hunk, hunk_lines, has_added
        # Only added lines get reviewed, so pure deletions are dropped.
        if cur is not None and hunk and has_added:
            cur.hunks.append(("\n".join(hunk), hunk_lines))
        hunk, hunk_lines, has_added = [], set(), False

    def close_file():
        nonlocal cur
        close_hunk()
        if cur is not None and cur.hunks:
            files.append(cur)
        cur = None

    for raw in diff.splitlines():
        if raw.startswith("diff --git "):
            close_file()
            continue
        if raw.startswith("+++ "):
            target = raw[4:].strip()
            if target == "/dev/null":
                cur = None  # deleted file: nothing to review
            else:
                path = target[2:] if target.startswith("b/") else target
                cur = None if _ignored(path, ignores) else FileDiff(path)
            continue
        if cur is None or raw.startswith(("--- ", "index ", "Binary files ", "new file", "deleted file", "similarity", "rename ", "old mode", "new mode")):
            continue
        m = HUNK_RE.match(raw)
        if m:
            close_hunk()
            new_line = int(m.group(1))
            hunk.append(raw)
            continue
        if not hunk:
            continue
        if raw.startswith("+"):
            hunk.append(f"{new_line:>5} + {raw[1:]}")
            hunk_lines.add(new_line)
            has_added = True
            new_line += 1
        elif raw.startswith("-"):
            hunk.append(f"      - {raw[1:]}")
        elif raw.startswith("\\"):
            continue
        else:
            hunk.append(f"{new_line:>5}   {raw[1:] if raw.startswith(' ') else raw}")
            hunk_lines.add(new_line)
            new_line += 1
    close_file()
    return files


def to_chunks(files: list[FileDiff], max_chars: int = 12000) -> list[Chunk]:
    """Group each file's hunks into chunks no bigger than max_chars (one file per chunk)."""
    chunks: list[Chunk] = []
    for f in files:
        buf: list[str] = []
        lines: set[int] = set()
        size = 0
        for text, hl in f.hunks:
            if buf and size + len(text) > max_chars:
                chunks.append(Chunk(f.path, "\n".join(buf), lines))
                buf, lines, size = [], set(), 0
            if len(text) > max_chars:  # one enormous hunk: truncate it
                text = text[:max_chars] + "\n      ... (hunk truncated)"
            buf.append(text)
            lines |= hl
            size += len(text)
        if buf:
            chunks.append(Chunk(f.path, "\n".join(buf), lines))
    return chunks
