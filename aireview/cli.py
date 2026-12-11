"""Command line entry point: `aireview`."""

from __future__ import annotations

import argparse
import json
import os
import sys
import textwrap
import threading
import time

from . import __version__
from .backends import BACKENDS, BackendError, default_backend, make_backend
from .config import ConfigError, load_config, write_starter
from .diff import DEFAULT_IGNORES, GitError, get_diff, parse_diff, run_git, to_chunks
from .review import SEVERITIES, build_system_prompt, review_chunks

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
        return f"\033[{code}m{text}\033[0m" if self.on and code else text


# Severity tags are highlighter blocks: black text on pink, yellow or light blue (256-colour ANSI).
SEV_STYLE = {"high": "1;38;5;203", "medium": "1;38;5;178", "low": "1;38;5;37"}   # coral, amber, teal
SEV_SHORT = {"high": "HIGH", "medium": "MED", "low": "LOW"}
_print_lock = threading.Lock()


def eprint(text: str) -> None:
    with _print_lock:
        print(text, file=sys.stderr, flush=True)


def sev_tag(s: Style, sev: str, text: str | None = None) -> str:
    """` HIGH ` in its severity colour when colour is on, `[HIGH]` when it is off."""
    text = text or SEV_SHORT[sev]
    return s(SEV_STYLE[sev], f" {text} ") if s.on else f"[{text.strip()}]".ljust(len(text) + 2)


def print_report(result, s: Style, elapsed: float, cached: int = 0) -> None:
    out = sys.stdout
    files = len(dict.fromkeys(f.file for f in result.findings))
    stats = f"{result.chunks} chunk(s)" + (f", {cached} from cache" if cached else "") + f", {elapsed:.1f}s"
    if not result.findings:
        out.write(s("1;32", "No problems found.") + "  " + s("2", f"({stats})") + "\n")
    current = None
    for f in result.findings:
        if f.file != current:
            current = f.file
            out.write("\n" + s("1;4", f.file) + "\n")
        loc = f"line {f.line}" if f.line else "line ?"
        out.write(f"  {sev_tag(s, f.severity, SEV_SHORT[f.severity].ljust(4))} {s('2', f'{loc:<8}')}  {s('1', f.title)}\n")
        for para, label in ((f.explanation, ""), (f.suggestion, "fix  ")):
            if para:
                body = textwrap.indent(textwrap.fill(label + para, width=86, replace_whitespace=False), "           ") \
                    if "\n" not in para else textwrap.indent(label + para, "           ")
                out.write((s("32", body) if label else body) + "\n")
    for e in result.errors:
        out.write(s("2", f"\nwarning: {e}") + "\n")
    if result.findings:
        counts = {sev: sum(1 for f in result.findings if f.severity == sev) for sev in SEVERITIES}
        tags = " ".join(sev_tag(s, k, f"{v} {SEV_SHORT[k].lower()}") for k, v in counts.items() if v)
        out.write(f"\n{len(result.findings)} to fix  {tags}  " + s("2", f"({files} file(s), {stats})") + "\n")


# ---------- settings: flag > environment > .aireview.toml > default ----------

def _repo_root(cwd: str | None) -> str | None:
    try:
        return run_git(["rev-parse", "--show-toplevel"], cwd).strip()
    except GitError:
        return None


def resolve_settings(args, config_ref: str | None = None) -> None:
    """Fill every unset option from the environment, then .aireview.toml, then defaults.
    With `config_ref`, .aireview.toml is read from that commit (pull requests: the base)."""
    args.root = _repo_root(getattr(args, "cwd", None))
    cfg = load_config(args.root, config_ref)  # may raise ConfigError
    args.config_path = cfg.path
    args.backend = (args.backend or os.environ.get("AIREVIEW_BACKEND") or cfg.get("backend")
                    or default_backend())
    args.model = args.model or os.environ.get("AIREVIEW_MODEL") or cfg.get("model")
    first = args.backend.split(",")[0].strip()
    if hasattr(args, "min_severity"):
        args.min_severity = args.min_severity or cfg.get("min_severity", "low")
        args.fail_on = args.fail_on or cfg.get("fail_on", "never")
        args.max_chars = args.max_chars or cfg.get("max_chars") or (6000 if first == "ollama" else 24000)
        args.cache = False if args.no_cache else cfg.get("cache", True)
    args.context = False if args.no_context else cfg.get("context", True)
    args.context_chars = args.context_chars or cfg.get("context_chars") or (2000 if first == "ollama" else 8000)
    args.timeout = args.timeout or cfg.get("timeout")
    args.jobs = args.jobs or cfg.get("jobs") or (1 if first == "ollama" else 4)
    args.ignore = cfg.get("ignore", [])
    args.rules = cfg.get("rules", [])


# ---------- commands ----------

def cmd_doctor(args) -> int:
    s = Style(_use_color(sys.stdout))
    try:
        resolve_settings(args)
    except ConfigError as e:
        print(s("31", "x   ") + str(e))
        return 2
    if args.root:
        print(s("32", "ok  ") + f"inside a git repository ({args.root})")
    else:
        print(s("33", "--  ") + "not inside a git repository")
    if args.config_path:
        print(s("32", "ok  ") + f"settings from {os.path.basename(args.config_path)}"
              f" ({len(args.rules)} team rule(s), {len(args.ignore)} ignore pattern(s))")
    else:
        print(s("2", "--  ") + "no .aireview.toml (optional: create one with `aireview init`)")
    selected = [n.strip() for n in args.backend.split(",") if n.strip()]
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


def cmd_init(argv: list[str]) -> int:
    p = argparse.ArgumentParser(prog="aireview init", description="Create a starter .aireview.toml")
    p.add_argument("-C", dest="cwd", default=None, help="run as if started in this directory")
    args = p.parse_args(argv)
    root = _repo_root(args.cwd) or os.path.abspath(args.cwd or ".")
    try:
        path = write_starter(root)
    except FileExistsError as e:
        print(f"{e} already exists; nothing changed.")
        return 1
    print(f"Created {path}\nOpen it, uncomment what you need, and add your team's rules.")
    return 0


def cmd_clear_cache(argv: list[str]) -> int:
    from .cache import Cache
    p = argparse.ArgumentParser(prog="aireview clear-cache", description="Forget cached review results")
    p.add_argument("-C", dest="cwd", default=None)
    args = p.parse_args(argv)
    cache = Cache.for_repo(args.cwd)
    if cache is None:
        print("Not inside a git repository.")
        return 2
    print(f"Removed {cache.clear()} cached result(s).")
    return 0


def cmd_bench(argv: list[str]) -> int:
    from .bench import CASES_DIR, load_cases, markdown_table, run_benchmark, summarize
    p = argparse.ArgumentParser(
        prog="aireview bench",
        description="Score a model on planted-bug cases: bugs caught on the right line, false alarms on clean code.")
    p.add_argument("-b", "--backend", default=None, metavar="NAME[,NAME...]")
    p.add_argument("-m", "--model", default=None)
    p.add_argument("--no-context", action="store_true", help="benchmark without project-aware context")
    p.add_argument("--context-chars", type=int, default=None, help=argparse.SUPPRESS)
    p.add_argument("--only", default=None, metavar="NAMES", help="comma-separated case names")
    p.add_argument("--cases", default=CASES_DIR, metavar="DIR", help="folder of case .toml files")
    p.add_argument("-j", "--jobs", type=int, default=None, help="cases run at the same time (default 2)")
    p.add_argument("--timeout", type=float, default=None, metavar="SECONDS")
    p.add_argument("--label", default=None, help="name for this setup in the results table")
    p.add_argument("--markdown", default=None, metavar="FILE", help="append the results table to FILE")
    p.add_argument("--json", default=None, metavar="FILE", help="write detailed results to FILE")
    args = p.parse_args(argv)
    args.cwd = None
    try:
        resolve_settings(args)
    except ConfigError as e:
        eprint(f"error: {e}")
        return 2
    s = Style(_use_color(sys.stdout))
    try:
        cases = load_cases(args.cases, [n.strip() for n in args.only.split(",")] if args.only else None)
        backend = make_backend(args.backend, args.model)
    except (BackendError, ValueError, OSError) as e:
        eprint(f"error: {e}")
        return 2
    backend.timeout = args.timeout
    label = args.label or f"{args.backend}" + (f" ({args.model})" if args.model else "") + \
        ("" if args.context else ", no context")
    print(s("1", f"Benchmark: {len(cases)} cases, {label}") + "\n")

    def show(r):
        mark = s("32", "PASS") if not r.missed and not r.false_alarms and not r.error else s("31", "FAIL")
        parts = [f"caught {len(r.caught)}/{r.expected}" if r.expected else "clean change"]
        if r.missed:
            parts.append("missed: " + ", ".join(r.missed))
        if r.false_alarms:
            parts.append(f"{len(r.false_alarms)} false alarm(s): " + "; ".join(
                f"line {f.line} {f.title}" for f in r.false_alarms)[:160])
        if r.error:
            parts.append("error: " + r.error[:120])
        with _print_lock:
            print(f"  {mark}  {r.name:32} {r.seconds:5.1f}s  " + " | ".join(parts), flush=True)

    used: set[str] = set()
    record = getattr(backend, "on_answer", None)
    if record is None:
        # note which concrete model answered each request (fallbacks can change it mid-run)
        original = backend.complete

        def complete(system, user):
            reply = original(system, user)
            with _print_lock:
                used.add(f"{backend.name}:{backend.model}")
            return reply
        backend.complete = complete  # type: ignore[method-assign]

    results = run_benchmark(cases, backend, context=args.context, jobs=args.jobs or 2, on_result=show)
    summary = summarize(results)
    if used:
        print(f"\nModels that answered: {', '.join(sorted(used))}")
    print(f"\nBugs caught: {s('1', f'{summary.caught}/{summary.bugs} ({summary.recall:.0%})')}"
          f"   cross-file: {summary.cross_caught}/{summary.cross_bugs}"
          f"   false alarms: {summary.false_alarms}"
          f"   clean changes left alone: {summary.clean_quiet}/{summary.clean_cases}"
          f"   errors: {summary.errors}   total time: {summary.seconds:.0f}s")
    table = markdown_table([(label, summary)])
    print("\n" + table)
    if args.markdown:
        with open(args.markdown, "a", encoding="utf-8") as fh:
            fh.write(table.splitlines()[-1] + "\n")
    if args.json:
        with open(args.json, "w", encoding="utf-8") as fh:
            json.dump({"label": label, "summary": summary.__dict__, "models": sorted(used),
                       "cases": [{**{k: v for k, v in r.__dict__.items() if k != "false_alarms"},
                                  "false_alarms": [f.to_dict() for f in r.false_alarms]} for r in results]},
                      fh, indent=2)
    return 0 if summary.errors == 0 else 1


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
              aireview --html report.html   also save a shareable HTML report
              aireview init                 create .aireview.toml for team rules and settings
              aireview bench                score the current model on planted-bug cases
              aireview doctor               check that everything is set up
              aireview clear-cache          forget cached results
            """),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("paths", nargs="*", help="only review these files or folders")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--staged", action="store_true", help="review staged changes only")
    g.add_argument("--base", metavar="REF", help="review the current branch against REF (e.g. main)")
    g.add_argument("--commit", metavar="SHA", help="review a single commit")
    p.add_argument("-b", "--backend", default=None, metavar="NAME[,NAME...]",
                   help=f"model provider: {', '.join(BACKENDS)}; several comma-separated = fallback chain "
                        "(default: $AIREVIEW_BACKEND, then .aireview.toml, then every backend you have a key for)")
    p.add_argument("-m", "--model", default=None,
                   help="model for the first backend (default: $AIREVIEW_MODEL, .aireview.toml, or the backend's)")
    p.add_argument("--fail-on", choices=[*SEVERITIES, "never"], default=None,
                   help="exit with code 1 if a finding at this severity or worse exists (default: never)")
    p.add_argument("--min-severity", choices=SEVERITIES, default=None,
                   help="hide findings below this severity (default: low)")
    p.add_argument("--max-chars", type=int, default=None,
                   help="max diff characters per model request (default: 6000 for ollama, 24000 otherwise)")
    p.add_argument("-j", "--jobs", type=int, default=None,
                   help="files reviewed at the same time (default: 4, 1 for ollama)")
    p.add_argument("--no-cache", action="store_true", help="review everything again, ignoring cached results")
    p.add_argument("--json", action="store_true", help="print findings as JSON")
    p.add_argument("--sarif", metavar="FILE", help="also write findings as SARIF (GitHub code scanning, IDEs)")
    p.add_argument("--html", metavar="FILE", help="also write a standalone HTML report")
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


SUBCOMMANDS = {"init": cmd_init, "bench": cmd_bench, "clear-cache": cmd_clear_cache}


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] and argv[0] in SUBCOMMANDS:
        return SUBCOMMANDS[argv[0]](argv[1:])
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
    if args.jobs is not None and args.jobs < 1:
        parser.error("--jobs must be at least 1")

    pr = gh = None
    if args.github_review:
        from .github import GitHubClient, GitHubError, load_pr_context
        try:
            pr = load_pr_context()
            gh = GitHubClient()
        except (GitHubError, OSError, KeyError, ValueError) as e:
            eprint(err("31", f"error: {e}"))
            return 2
    try:
        # a pull request's own .aireview.toml is written by its author: use the base branch's
        resolve_settings(args, config_ref=pr.base_sha if pr else None)
    except ConfigError as e:
        eprint(err("31", f"error: {e}"))
        return 2

    mode, ref = "working", None
    if args.staged:
        mode = "staged"
    elif args.base:
        mode, ref = "base", args.base
    elif args.commit:
        mode, ref = "commit", args.commit
    if pr:
        mode, ref = "base", pr.base_sha
        eprint(f"Reviewing pull request #{pr.number} in {pr.repo} ({pr.base_sha[:7]}...{pr.head_sha[:7]})")

    try:
        diff = get_diff(mode, ref, args.paths or None, cwd=args.cwd)
    except GitError as e:
        eprint(err("31", f"error: {e}"))
        return 2

    chunks = to_chunks(parse_diff(diff, DEFAULT_IGNORES + args.ignore), max_chars=args.max_chars)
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
        eprint(err("31", f"error: {e}"))
        return 2
    backend.timeout = args.timeout

    context_for = None
    if args.context and args.root:
        from .context import ProjectIndex, build_context
        index = ProjectIndex(args.root)
        context_for = lambda chunk: build_context(chunk, index, args.context_chars)  # noqa: E731

    cache = None
    if args.cache:
        from .cache import Cache
        cache = Cache.for_repo(args.cwd, scope=f"{args.backend}|{args.model or ''}")

    if args.config_path and not args.json:
        eprint(err("2", f"using {os.path.basename(args.config_path)}"
                        + (f" ({len(args.rules)} team rule(s))" if args.rules else "")))

    def progress(i, n, chunk, n_related=0, cached=False):
        if args.json:
            return
        extra = f" (+{n_related} related definition{'s' if n_related != 1 else ''})" if n_related else ""
        how = "from cache" if cached else f"with {backend.name}:{backend.model}"
        eprint(err("2", f"[{i}/{n}] reviewing {chunk.path}{extra} {how} ..."))

    start = time.time()
    try:
        result = review_chunks(chunks, backend, progress, context_for,
                               system_prompt=build_system_prompt(args.rules), jobs=args.jobs, cache=cache)
    except BackendError as e:
        eprint(err("31", f"error: {e}"))
        return 2
    except KeyboardInterrupt:
        eprint("\ncancelled")
        return 130
    elapsed = time.time() - start

    keep = SEVERITIES[: SEVERITIES.index(args.min_severity) + 1]
    result.findings = [f for f in result.findings if f.severity in keep]

    if args.json:
        print(json.dumps({"findings": [f.to_dict() for f in result.findings],
                          "errors": result.errors, "chunks": result.chunks}, indent=2))
    else:
        print_report(result, Style(_use_color(sys.stdout)), elapsed, cache.hits if cache else 0)

    from .report import write_html, write_sarif
    for path, writer, what in ((args.sarif, write_sarif, "SARIF"), (args.html, write_html, "HTML report")):
        if path:
            try:
                if writer is write_html:
                    source = (f"PR #{pr.number}" if pr else {"working": "working tree", "staged": "--staged"}.get(mode)
                              or f"--{mode} {ref}")
                    writer(path, result.findings, backend.model, result.errors, chunks=chunks, elapsed=elapsed,
                           cached=cache.hits if cache else 0, rules=len(args.rules or []), source=source)
                else:
                    writer(path, result.findings, backend.model)
                eprint(err("2", f"{what} written to {path}"))
            except OSError as e:
                eprint(err("31", f"error: could not write {path}: {e}"))
                return 2

    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        from .github import step_summary
        try:
            with open(summary_path, "a", encoding="utf-8") as fh:
                fh.write(step_summary(result.findings, backend.model))
        except OSError:
            pass

    if args.fix and result.findings:
        from .fix import run_fix
        out_style = Style(_use_color(sys.stdout))
        print(out_style("1", "\nProposing fixes ..."))
        try:
            fix_report = run_fix(result.findings, backend, args.root, mode, ref,
                                 style=out_style, yes=args.yes)
        except BackendError as e:
            eprint(err("31", f"error: {e}"))
            return 2
        except (KeyboardInterrupt, EOFError):
            eprint("\ncancelled; files already written stay changed (see `git diff`)")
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
            eprint(err("31", f"error: {e}"))
            return 2
        eprint(f"Posted {report['posted']} finding(s) to PR #{pr.number} "
               f"({report['inline']} inline, {report['skipped']} already posted earlier)")

    if args.fail_on != "never":
        blocking = SEVERITIES[: SEVERITIES.index(args.fail_on) + 1]
        if any(f.severity in blocking for f in result.findings):
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
