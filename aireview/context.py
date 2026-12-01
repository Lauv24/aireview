"""Project-aware context: find the functions, classes and constants the changed lines use,
and give the model their definitions so it can catch bugs that span files
(wrong argument order, wrong units, ignored return values, missing awaits ...).

How it works:
1. Index the definitions in every tracked source file (`git ls-files`) with a few regexes.
2. For each chunk, collect the names the *added* lines call or mention.
3. Look each name up and extract its definition: exact function/class bounds for Python
   (via `ast`), brace matching for C-like languages. Generic names defined in many places
   are skipped, and everything fits within a character budget.
Context is read from the working tree.
"""

from __future__ import annotations

import ast
import bisect
import builtins
import keyword
import os
import re

from .diff import DEFAULT_IGNORES, Chunk, _ignored, run_git

CODE_EXTS = {
    ".py", ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".go", ".java", ".kt", ".cs",
    ".rb", ".php", ".rs", ".swift", ".c", ".h", ".cc", ".cpp", ".hpp", ".scala",
}
SKIP_DIRS = ("node_modules/", "vendor/", "dist/", "build/", ".venv/", "venv/",
             "site-packages/", "third_party/", "__pycache__/")
MAX_FILE_BYTES = 300_000
MAX_FILES = 5_000
MAX_SNIPPET_LINES = 40
MAX_DEFS_PER_NAME = 4   # a name defined in more places than this is too generic to be useful

# def / class / function / fn / func / interface / type / struct NAME  (any indentation)
DEF_RE = re.compile(
    r"^[ \t]*(?:export[ \t]+)?(?:default[ \t]+)?(?:pub(?:\([^)]*\))?[ \t]+)?(?:async[ \t]+)?"
    r"(?:def|class|function\*?|fn|func(?:[ \t]*\([^)]*\))?|interface|type|struct)[ \t]+(?P<name>[A-Za-z_]\w*)",
    re.M)
# top-level constants/variables: Python `NAME = ...` (upper case) and JS `const/let/var NAME`
TOP_VAR_RE = re.compile(
    r"^(?:(?:export[ \t]+)?(?:const|let|var)[ \t]+(?P<js>[A-Za-z_$][\w$]*)|(?P<py>[A-Z][A-Z0-9_]{2,})[ \t]*(?::[^=\n]+)?=(?!=))",
    re.M)

ADDED_RE = re.compile(r"^\s*\d+ \+ (.*)$")
STRING_RE = re.compile(r"\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|`[^`]*`")
CALL_RE = re.compile(r"(?<![\w$])([A-Za-z_]\w*)\s*\(")
METHOD_RE = re.compile(r"\.([A-Za-z_]\w*)\s*\(")
TYPE_RE = re.compile(r"(?<![\w.])([A-Z][A-Za-z0-9_]*[a-z][A-Za-z0-9_]*)\b")  # CamelCase
CONST_RE = re.compile(r"(?<![\w.])([A-Z][A-Z0-9_]{2,})\b")                  # UPPER_CASE

COMMON = set(keyword.kwlist) | set(dir(builtins)) | {
    "if", "for", "while", "switch", "return", "function", "catch", "typeof", "new", "await",
    "async", "require", "console", "func", "make", "append", "super", "self", "this", "fmt",
    "String", "Number", "Object", "Array", "Promise", "JSON", "Math", "Date", "Error", "Map",
    "Set", "Optional", "List", "Dict", "Any", "Union", "Tuple", "TODO", "FIXME", "NOTE",
    "GET", "POST", "PUT", "DELETE", "HTTP", "URL", "API", "JSON", "UTF",
}


def _code(line: str) -> str:
    """The source text of a line from a numbered diff chunk ('   12 + code')."""
    return "" if line.startswith("@@") else line[8:]


def referenced_names(chunk_text: str) -> list[str]:
    """Names called or mentioned on added lines, in order of first appearance."""
    names: dict[str, None] = {}
    for raw in chunk_text.splitlines():
        m = ADDED_RE.match(raw)
        if not m:
            continue
        code = STRING_RE.sub('""', m.group(1))
        if code.lstrip().startswith(("#", "//", "*", "/*")):
            continue
        code = re.split(r"\s#\s|//", code)[0]
        for rx in (CALL_RE, METHOD_RE, TYPE_RE, CONST_RE):
            for n in rx.findall(code):
                if n not in COMMON and len(n) > 2:
                    names.setdefault(n, None)
    return list(names)


def defined_names(chunk_text: str) -> set[str]:
    """Names defined inside the chunk itself (the model already sees those)."""
    out = set()
    for raw in chunk_text.splitlines():
        code = _code(raw)
        m = DEF_RE.match(code)
        if m:
            out.add(m.group("name"))
            continue
        m = TOP_VAR_RE.match(code)
        if m:
            out.add(m.group("js") or m.group("py"))
    return out


def _skip_path(rel: str) -> bool:
    if os.path.splitext(rel)[1].lower() not in CODE_EXTS:
        return True
    padded = "/" + rel
    return any(f"/{d}" in padded for d in SKIP_DIRS) or _ignored(rel, DEFAULT_IGNORES)


class ProjectIndex:
    """Definitions across the repository: name -> [(path, line), ...]."""

    def __init__(self, root: str, files: list[str] | None = None):
        self.root = root
        self.defs: dict[str, list[tuple[str, int]]] = {}
        self._lines: dict[str, list[str]] = {}
        self._trees: dict[str, ast.AST | None] = {}
        if files is None:
            files = [f for f in run_git(["ls-files", "-z"], root).split("\0") if f]
        indexed = 0
        for rel in files:
            if _skip_path(rel):
                continue
            text = self._read(rel)
            if text is None:
                continue
            indexed += 1
            if indexed > MAX_FILES:
                break
            starts = [0] + [i + 1 for i, ch in enumerate(text) if ch == "\n"]
            for rx in (DEF_RE, TOP_VAR_RE):
                for m in rx.finditer(text):
                    name = next((g for g in m.groupdict().values() if g), None)
                    if name:
                        line = bisect.bisect_right(starts, m.start())
                        self.defs.setdefault(name, []).append((rel, line))
        self.files_indexed = min(indexed, MAX_FILES)

    def _read(self, rel: str) -> str | None:
        full = os.path.join(self.root, rel)
        try:
            if os.path.getsize(full) > MAX_FILE_BYTES:
                return None
            with open(full, encoding="utf-8", errors="replace") as fh:
                return fh.read()
        except OSError:
            return None

    def lines(self, rel: str) -> list[str]:
        if rel not in self._lines:
            self._lines[rel] = (self._read(rel) or "").splitlines()
        return self._lines[rel]

    def _tree(self, rel: str):
        if rel not in self._trees:
            try:
                self._trees[rel] = ast.parse("\n".join(self.lines(rel)))
            except (SyntaxError, ValueError):
                self._trees[rel] = None
        return self._trees[rel]

    def snippet(self, rel: str, line: int) -> tuple[int, int, list[str]]:
        """(first line, last line, source lines) of the definition starting at `line`."""
        lines = self.lines(rel)
        if not 1 <= line <= len(lines):
            return line, line, []
        if rel.endswith(".py"):
            tree = self._tree(rel)
            if tree is not None:
                for node in ast.walk(tree):
                    if getattr(node, "lineno", None) != line:
                        continue
                    if isinstance(node, ast.ClassDef):
                        return _class_outline(lines, node)
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        start = min([d.lineno for d in node.decorator_list] + [node.lineno])
                        return _cap(start, lines[start - 1:node.end_lineno])
                    if isinstance(node, (ast.Assign, ast.AnnAssign)):
                        return _cap(node.lineno, lines[node.lineno - 1:node.end_lineno])
            return _indent_block(lines, line)
        return _brace_block(lines, line)


def _cap(start: int, body: list[str]) -> tuple[int, int, list[str]]:
    end = start + len(body) - 1
    if len(body) > MAX_SNIPPET_LINES:
        body = body[:MAX_SNIPPET_LINES] + ["    ... (truncated)"]
    return start, end, body


def _class_outline(lines: list[str], node: ast.ClassDef) -> tuple[int, int, list[str]]:
    """Class header, class attributes and method signatures (not bodies)."""
    out = [lines[node.lineno - 1]]
    for child in node.body:
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
            sig_end = child.body[0].lineno - 1 if child.body else child.lineno
            out += lines[child.lineno - 1:max(sig_end, child.lineno)]
            out.append(" " * (child.col_offset + 4) + "...")
        elif isinstance(child, (ast.Assign, ast.AnnAssign)):
            out += lines[child.lineno - 1:child.end_lineno]
    if len(out) > MAX_SNIPPET_LINES:
        out = out[:MAX_SNIPPET_LINES] + ["    ... (truncated)"]
    return node.lineno, node.end_lineno, out


def _indent_block(lines: list[str], line: int) -> tuple[int, int, list[str]]:
    first = lines[line - 1]
    indent = len(first) - len(first.lstrip())
    out = [first]
    for s in lines[line:]:
        if s.strip() and len(s) - len(s.lstrip()) <= indent:
            break
        out.append(s)
    while out and not out[-1].strip():
        out.pop()
    return _cap(line, out)


def _brace_block(lines: list[str], line: int) -> tuple[int, int, list[str]]:
    depth, seen, out = 0, False, []
    for i in range(line - 1, min(len(lines), line - 1 + MAX_SNIPPET_LINES * 2)):
        s = lines[i]
        out.append(s)
        clean = STRING_RE.sub('""', s)
        depth += clean.count("{") - clean.count("}")
        seen = seen or "{" in clean
        if seen and depth <= 0:
            break
        if not seen and (clean.rstrip().endswith(";") or i >= line + 1):
            break
    return _cap(line, out)


def build_context(chunk: Chunk, index: ProjectIndex, budget: int = 8000) -> tuple[str, int]:
    """Related definitions for one chunk, within `budget` characters. Returns (text, count)."""
    local = defined_names(chunk.text)
    chunk_dir = os.path.dirname(chunk.path)
    parts: list[str] = []
    used = 0
    seen: set[tuple[str, int]] = set()
    for name in referenced_names(chunk.text):
        if name in local:
            continue
        locs = index.defs.get(name)
        if not locs or len(locs) > MAX_DEFS_PER_NAME:
            continue
        locs = sorted(locs, key=lambda pl: (pl[0] != chunk.path,
                                            os.path.dirname(pl[0]) != chunk_dir, pl))
        for rel, line in locs[:2]:
            if (rel, line) in seen or (rel == chunk.path and line in chunk.lines):
                continue
            seen.add((rel, line))
            start, end, body = index.snippet(rel, line)
            if not body:
                continue
            block = f"# {rel}:{start}-{end}  (defines {name})\n" + "\n".join(body)
            if used + len(block) > budget:
                continue
            parts.append(block)
            used += len(block) + 2
    return "\n\n".join(parts), len(parts)
