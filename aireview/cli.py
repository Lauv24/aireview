"""Command line entry point: `aireview`."""

from __future__ import annotations

import argparse
import json
import os
import sys
import textwrap
import time

from . import __version__
from .backends import BACKENDS, BackendError, default_backend, make_backend
from .diff import GitError, get_diff, parse_diff, to_chunks
from .review import SEVERITIES, review_chunks

# ---------- terminal colours ----------

def _use_color(stream) -> bool:
    if os.environ.get("NO_COLOR") or not hasattr(stream, "isatty") or not stream.isatty():
        return False
    if os.name == "nt":
        os.system("")  # turns on ANSI escape handling in Windows consoles
    return True


class Style:
    def __init__(self, on: bool):
        self.on = on

    def __call__(self, code: str, text: str) -> str:
        return f"\033[{code}m{text}\033[0m" if self.on else text


SEV_STYLE = {"high": "1;31", "medium": "1;33", "low": "1;36"}
SEV_ICON = {"high": "x", "medium": "!", "low": "i"}


def print_report(result, s: Style, elapsed: float) -> None:
    out = sys.stdout
    if not result.findings:
        out.write(s("1;32", "No problems found.") + f"  ({result.chunks} chunk(s), {elapsed:.1f}s)\n")
    current = None
    for f in result.findings:
        if f.file != current:
            current = f.file
            out.write("\n" + s("1;4", f.file) + "\n")
        loc = f"line {f.line}" if f.line else "line ?"
        tag = s(SEV_STYLE[f.severity], f"[{SEV_ICON[f.severity]} {f.severity.upper()}]")
        out.write(f"  {tag} {s('2', loc)}  {s('1', f.title)}\n")
        for para, label in ((f.explanation, ""), (f.suggestion, "Fix: ")):
            if para:
                body = textwrap.indent(textwrap.fill(label + para, width=88, replace_whitespace=False), "      ") \
                    if "\n" not in para else textwrap.indent(label + para, "      ")
                out.write((s("32", body) if label else body) + "\n")
    for e in result.errors:
        out.write(s("2", f"\nwarning: {e}") + "\n")
    if result.findings:
        counts = {sev: sum(1 for f in result.findings if f.severity == sev) for sev in SEVERITIES}
        summary = ", ".join(s(SEV_STYLE[k], f"{v} {k}") for k, v in counts.items() if v)
        out.write(f"\n{len(result.findings)} finding(s): {summary}  ({result.chunks} chunk(s), {elapsed:.1f}s)\n")


# ---------- commands ----------

def cmd_doctor(args) -> int:
    s = Style(_use_color(sys.stdout))
    selected = [n.strip() for n in args.backend.split(",") if n.strip()]
    try:
        get_diff("working", cwd=args.cwd)
        print(s("32", "ok  ") + "inside a git repository")
    except GitError as e:
        print(s("33", "--  ") + f"git: {e}")
    ready = []
    for name in BACKENDS:
        b = make_backend(name, args.model if selected and name == selected[0] else None)
        try:
            msg = b.check()
            print(s("32", "ok  ") + f"{name}: {msg}")
            if name in selected:
                ready.append(name)
        except BackendError as e:
            mark = s("31", "x   ") if name in selected else s("2", "--  ")
            print(mark + f"{name}: {str(e).splitlines()[0]}")
    ok = bool(ready)
    status = f"ready ({', '.join(ready)})" if ok else "NOT ready"
    print(f"\nselected backend: {args.backend}  {status}")
    return 0 if ok else 2


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="aireview",
        description="Free AI code review for your git changes, in the terminal.",
        epilog=textwrap.dedent("""\
            examples:
              aireview                      review all uncommitted changes
              aireview --staged             review only staged changes (good before commit)
              aireview --base main          review your branch against main
              aireview --commit HEAD        review the last commit
              aireview --fix                review, then apply fixes one by one (you approve each)
              aireview --fix --yes          review and apply every proposed fix
              aireview -b ollama            use a local Ollama model instead of Gemini
              aireview doctor               check that everything is set up
            """),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("paths", nargs="*", help="only review these files or folders")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--staged", action="store_true", help="review staged changes only")
    g.add_argument("--base", metavar="REF", help="review the current branch against REF (e.g. main)")
    g.add_argument("--commit", metavar="SHA", help="review a single commit")
    p.add_argument("-b", "--backend", default=default_backend(), metavar="NAME[,NAME...]",
                   help=f"model provider: {', '.join(BACKENDS)}; several comma-separated = fallback chain, "
                        "e.g. gemini,freellmapi (default: $AIREVIEW_BACKEND, else picked from the keys you have set)")
    p.add_argument("-m", "--model", default=os.environ.get("AIREVIEW_MODEL"),
                   help="model name (default depends on backend, or $AIREVIEW_MODEL)")
    p.add_argument("--fail-on", choices=[*SEVERITIES, "never"], default="never",
                   help="exit with code 1 if a finding at this severity or worse exists")
    p.add_argument("--min-severity", choices=SEVERITIES, default="low",
                   help="hide findings below this severity")
    p.add_argument("--max-chars", type=int, default=None,
                   help="max diff characters per model request (default: 6000 for ollama, 24000 otherwise)")
    p.add_argument("--json", action="store_true", help="print findings as JSON")
    p.add_argument("--github-review", action="store_true",
                   help="inside GitHub Actions: review the pull request and post inline comments")
    p.add_argument("--fix", action="store_true",
                   help="after the review, propose a fix for each finding as a diff and apply the ones you accept")
    p.add_argument("-y", "--yes", action="store_true", help="with --fix: apply every proposed fix without asking")
    p.add_argument("--no-context", action="store_true",
                   help="don't send definitions of the functions/classes the changes use (project-aware context)")
    p.add_argument("--context-chars", type=int, default=None, metavar="N",
                   help="max characters of related code per request (default: 2000 for ollama, 8000 otherwise)")
    p.add_argument("--timeout", type=float, default=None, metavar="SECONDS",
                   help="seconds to wait for each model response (default: 60, 90 for the last Gemini fallback)")
    p.add_argument("-C", dest="cwd", default=None, help="run as if started in this directory")
    p.add_argument("-V", "--version", action="version", version=f"aireview {__version__}")
    return p


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    parser = build_parser()
    if argv[:1] == ["doctor"]:
        return cmd_doctor(parser.parse_args(argv[1:]))
    args = parser.parse_args(argv)
    err = Style(_use_color(sys.stderr))

    if args.fix and (args.json or args.github_review):
        parser.error("--fix can't be combined with --json or --github-review")
    if args.yes and not args.fix:
        parser.error("--yes only makes sense with --fix")
    if args.fix and not args.yes and not sys.stdin.isatty():
        parser.error("--fix asks before each change; in a non-interactive shell add --yes")

    mode, ref = "working", None
    if args.staged:
        mode = "staged"
    elif args.base:
        mode, ref = "base", args.base
    elif args.commit:
        mode, ref = "commit", args.commit

    pr = gh = None
    if args.github_review:
        from .github import GitHubClient, GitHubError, load_pr_context
        try:
            pr = load_pr_context()
            gh = GitHubClient()
        except (GitHubError, OSError, KeyError, ValueError) as e:
            print(err("31", f"error: {e}"), file=sys.stderr)
            return 2
        mode, ref = "base", pr.base_sha
        print(f"Reviewing pull request #{pr.number} in {pr.repo} ({pr.base_sha[:7]}...{pr.head_sha[:7]})", file=sys.stderr)

    try:
        diff = get_diff(mode, ref, args.paths or None, cwd=args.cwd)
    except GitError as e:
        print(err("31", f"error: {e}"), file=sys.stderr)
        return 2

    max_chars = args.max_chars or (6000 if args.backend.split(",")[0] == "ollama" else 24000)
    chunks = to_chunks(parse_diff(diff), max_chars=max_chars)
    if not chunks:
        if args.json:
            print(json.dumps({"findings": [], "errors": [], "chunks": 0}))
        else:
            print("Nothing to review: no changes found." +
                  ("" if mode != "working" else " (New untracked files need `git add` first.)"))
        return 0

    try:
        backend = make_backend(args.backend, args.model)
    except BackendError as e:
        print(err("31", f"error: {e}"), file=sys.stderr)
        return 2
    backend.timeout = args.timeout

    context_for = None
    if not args.no_context:
        from .context import ProjectIndex, build_context
        from .diff import run_git
        try:
            index = ProjectIndex(run_git(["rev-parse", "--show-toplevel"], args.cwd).strip())
            budget = args.context_chars or (2000 if args.backend.split(",")[0] == "ollama" else 8000)
            context_for = lambda chunk: build_context(chunk, index, budget)  # noqa: E731
        except GitError as e:
            print(err("2", f"note: project context unavailable ({e})"), file=sys.stderr)

    def progress(i, n, chunk, n_related=0):
        if not args.json:
            extra = f" (+{n_related} related definition{'s' if n_related != 1 else ''})" if n_related else ""
            print(err("2", f"[{i}/{n}] reviewing {chunk.path}{extra} with {backend.name}:{backend.model} ..."), file=sys.stderr)

    start = time.time()
    try:
        result = review_chunks(chunks, backend, progress, context_for)
    except BackendError as e:
        print(err("31", f"error: {e}"), file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\ncancelled", file=sys.stderr)
        return 130

    keep = SEVERITIES[: SEVERITIES.index(args.min_severity) + 1]
    result.findings = [f for f in result.findings if f.severity in keep]

    if args.json:
        print(json.dumps({"findings": [f.to_dict() for f in result.findings],
                          "errors": result.errors, "chunks": result.chunks}, indent=2))
    else:
        print_report(result, Style(_use_color(sys.stdout)), time.time() - start)

    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        from .github import step_summary
        try:
            with open(summary_path, "a", encoding="utf-8") as fh:
                fh.write(step_summary(result.findings, backend.model))
        except OSError:
            pass

    if args.fix and result.findings:
        from .diff import run_git
        from .fix import run_fix
        out_style = Style(_use_color(sys.stdout))
        print(out_style("1", "\nProposing fixes ..."))
        try:
            root = run_git(["rev-parse", "--show-toplevel"], args.cwd).strip()
            fix_report = run_fix(result.findings, backend, root, mode, ref,
                                 style=out_style, yes=args.yes)
        except BackendError as e:
            print(err("31", f"error: {e}"), file=sys.stderr)
            return 2
        except (KeyboardInterrupt, EOFError):
            print("\ncancelled; files already written stay changed (see `git diff`)", file=sys.stderr)
            return 130
        for note in fix_report.notes:
            print(out_style("2", f"note: {note}"))
        if fix_report.applied:
            print(out_style("1;32", f"\nApplied {fix_report.applied} fix(es) in {len(fix_report.files)} file(s)."),
                  "Review them with `git diff` and undo any with `git checkout -p`.")
        else:
            print("\nNo fixes applied.")

    if gh is not None:
        from .github import GitHubError
        try:
            report = gh.post_review(pr, result.findings, backend.model, result.errors)
        except GitHubError as e:
            print(err("31", f"error: {e}"), file=sys.stderr)
            return 2
        print(f"Posted {report['posted']} finding(s) to PR #{pr.number} "
              f"({report['inline']} inline, {report['skipped']} already posted earlier)", file=sys.stderr)

    if args.fail_on != "never":
        blocking = SEVERITIES[: SEVERITIES.index(args.fail_on) + 1]
        if any(f.severity in blocking for f in result.findings):
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
