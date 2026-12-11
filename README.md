# aireview

[![tests](https://github.com/Lauv24/aireview/actions/workflows/tests.yml/badge.svg)](https://github.com/Lauv24/aireview/actions/workflows/tests.yml)
![python](https://img.shields.io/badge/python-3.11%2B-blue)
![dependencies](https://img.shields.io/badge/dependencies-0-brightgreen)
![license](https://img.shields.io/badge/license-MIT-green)

**Free AI code review for your git changes: in the terminal, on every pull request, with fixes.**
aireview reads your diff, gives the model the code your changes depend on, and reports real problems
(bugs, security holes, crashes, broken team rules) with exact line numbers and a concrete fix.

- **Catches bugs that span files:** project-aware context sends the definitions your changes use ([see below](#project-aware-context)).
- **Measured, not guessed:** a built-in benchmark of planted bugs. The default setup caught **12/12** ([results](#benchmark)).
- **Fixes what it finds:** `--fix` shows each fix as a diff and applies the ones you accept.
- **Your team's rules:** write rules in plain language in `.aireview.toml`; violations are reported as findings.
- **Reviews pull requests:** a GitHub Action comments on the exact changed lines.
  **[See it on a live pull request](https://github.com/Lauv24/aireview/pull/2)**
- **Free and resilient:** Gemini's free tier, the FreeLLMAPI and OmniRoute free-model routers, or local Ollama, chained so a busy model never stops a review.
- **Fast:** files are reviewed in parallel, and unchanged results come from a local cache.
- **Reports:** terminal, JSON, SARIF (GitHub's Security tab) and a standalone HTML report ([below](#html-report)).
- **Zero dependencies:** pure Python standard library (3.11+).

## Real output

```
$ aireview --staged
using .aireview.toml (2 team rule(s))
[1/3] reviewing shop/cart.py with gemini:gemini-3.8-flash ...
[2/3] reviewing shop/discount.py with gemini:gemini-3.8-flash ...
[3/3] reviewing shop/orders.py with gemini:gemini-3.8-flash ...

shop/cart.py
  [HIGH] line 2    Rule: Money is stored as integer cents, never as floats
           The function initializes 'total' as a float and multiplies floating-point prices,
           violating the rule that money must be stored as integer cents to avoid rounding errors.
  [MED]  line 5    Rule: Use the logging module for output in application code, never print()
           fix  Replace print("cart total", total) with logger.info("cart total: %s", total).

shop/orders.py
  [HIGH] line 6    SQL Injection vulnerability
           The customer parameter is interpolated into the SQL string, allowing arbitrary SQL.
           fix  conn.execute("SELECT COUNT(*) FROM orders WHERE customer = ?", (customer,))
```

In a colour terminal the tags are coloured: coral for high, amber for medium, teal for low.

Running it again on the same changes takes 0.0 s: every result comes from the cache.

### HTML report

`aireview --html report.html` saves one self-contained page. It replays the review as an inspection line:
each changed file rides through diff, chunks, model and findings, then every flagged line is highlighted
in its file with a numbered note and the suggested fix. It works offline (the two web fonts are optional),
has a dark mode, and respects reduced-motion settings.

![aireview HTML report](docs/html-report.png)

## Install

```
pip install git+https://github.com/Lauv24/aireview
```

The command is `aireview`. Pin a release with `pip install git+https://github.com/Lauv24/aireview@v2.0.0`.
To work on it: `git clone https://github.com/Lauv24/aireview && cd aireview && pip install -e .`

## Set up a model (free)

| Backend | Setup | Notes |
|---|---|---|
| `gemini` | free key from https://aistudio.google.com/apikey, then set `GEMINI_API_KEY` | Walks the free Flash models newest-first (`3.8` → `3.7` → `3.5` → `flash-latest`). Pro models have no free quota. |
| `gemini-lite` | same key | Flash-Lite models: fast and usually available, but they catch fewer bugs, so they're the last resort. |
| `freellmapi` | run [FreeLLMAPI](https://github.com/tashfeenahmed/freellmapi), copy its API key, set `FREELLMAPI_KEY` | Pools hundreds of free models; works with no provider sign-ups. The desktop app's port is found automatically. |
| `omniroute` | run [OmniRoute](https://github.com/cheaper-inference/OmniRoute), connect providers, create a key under Endpoints, set `OMNIROUTE_API_KEY` | Uses its `auto/best-coding` route. Gemini chat is its `gemini` provider (not `google`, which is text-to-speech only). Bind it to `127.0.0.1` and set `REQUIRE_API_KEY=true`. |
| `ollama` | install Ollama, `ollama pull qwen2.5-coder:3b` | Code never leaves your machine; small models are weaker. |
| `groq` | free key from https://console.groq.com/keys, set `GROQ_API_KEY` | |
| `openai` | any OpenAI-compatible server: set `OPENAI_BASE_URL` (and `OPENAI_API_KEY`) | OpenRouter, LM Studio, vLLM ... |

**Fallback chains.** By default aireview uses every backend you have a key for, in this order:
`gemini → freellmapi → omniroute → gemini-lite`. When one fails (every model busy, out of quota, not running),
the next takes over for the rest of the run. Choose your own with `-b gemini,omniroute`, `AIREVIEW_BACKEND`
or `backend = "..."` in `.aireview.toml`.

On Windows: `setx GEMINI_API_KEY "your-key"`, then open a new terminal. On macOS/Linux: `export GEMINI_API_KEY="your-key"`.
Don't send code containing real secrets to a cloud model; use Ollama for that.

Check everything with:

```
aireview doctor
```

## Use

```
aireview                         # all uncommitted changes
aireview --staged                # only what you're about to commit
aireview --base main             # your branch vs main
aireview --commit HEAD           # the last commit
aireview src/ api.py             # only some paths
aireview --fix                   # review, then approve fixes one diff at a time
aireview --fail-on high          # exit 1 on high-severity findings (CI / git hooks)
aireview --html report.html      # also save a shareable HTML report
aireview --sarif results.sarif   # also save SARIF for GitHub code scanning / IDEs
aireview --json                  # machine-readable output
aireview -j 2                    # review 2 files at a time (default 4)
aireview --no-cache              # ignore cached results
aireview init                    # create .aireview.toml
aireview bench                   # benchmark your current setup
aireview clear-cache             # forget cached results
```

New untracked files are reviewed once you `git add` them.

### Team rules and settings: `.aireview.toml`

`aireview init` creates a commented starter file in your repository root:

```toml
min_severity = "low"
fail_on = "never"
jobs = 4
ignore = ["migrations/*", "*.generated.ts"]
rules = [
  "Use the logging module for output in application code, never print().",
  "Money is stored as integer cents, never as floats.",
  "Every Flask route must use @login_required unless it is in public.py.",
]
```

Rules are plain language. The reviewer reports clear violations as `Rule: ...` findings (see the output above).
Every setting is optional. Command-line flags beat environment variables, which beat the file.
Available settings: `backend`, `model`, `min_severity`, `fail_on`, `context`, `context_chars`, `max_chars`,
`timeout`, `jobs`, `cache`, `ignore`, `rules`. Typos are reported, not silently ignored.

### Fix what it finds: `--fix`

```
users.py:7  [HIGH] SQL injection vulnerability
@@ -5,5 +5,5 @@

 def get_user(db, user_id):
-    return db.execute(f"SELECT * FROM users WHERE id = {user_id}").fetchone()
+    return db.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()

Apply this fix? [y]es / [n]o / [a]ll remaining / [q]uit:
```

On a six-bug sample file, `--fix --yes` fixed all six in one pass; the fixed code compiled and behaved correctly.
Safety rails: an edit may only touch a few lines near its problem; new imports go next to existing ones;
overlapping edits are dropped; a Python file that would stop compiling is left untouched; files that changed
since the review are skipped; line endings are preserved. Undo with `git checkout -p`.

### Project-aware context

A diff alone often hides the bug. If you add `charge(order.customer_id, total_eur)` while `billing/payments.py`
(unchanged, so not in the diff) defines `charge(amount_cents: int, customer_id: str, *, idempotency_key: str) -> bool`,
only a reviewer that sees that definition can tell the arguments are swapped, the unit is wrong and a required
argument is missing.

aireview indexes the definitions in every tracked source file, finds the names the added lines use, and sends
their definitions along as read-only context: exact Python functions via `ast` (classes as an outline of method
signatures), brace matching for JavaScript, TypeScript, Go, Rust, Java, C# and C/C++. Generic names defined in
many places are skipped, and everything fits a budget (`--context-chars`). Turn it off with `--no-context`.

### As a pre-commit hook

Create `.git/hooks/pre-commit`:

```sh
#!/bin/sh
aireview --staged --fail-on high
```

The cache makes re-runs after a blocked commit instant.

## Review every pull request on GitHub

1. Add your Gemini key as a repository secret named `GEMINI_API_KEY`.
2. Add `.github/workflows/aireview.yml`:

```yaml
name: aireview
on:
  pull_request:
    types: [opened, synchronize, reopened]
permissions:
  contents: read
  pull-requests: write
jobs:
  review:
    if: github.event.pull_request.head.repo.full_name == github.repository
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
        with:
          ref: ${{ github.event.pull_request.head.sha }}
          fetch-depth: 0
      - uses: Lauv24/aireview@v2
        with:
          gemini-api-key: ${{ secrets.GEMINI_API_KEY }}
          fail-on: high        # optional: fail the check on high-severity findings
```

Findings are posted as one review with comments on the exact lines; re-runs only post lines that weren't commented
on before, and the run summary gets a findings table. The repository's `.aireview.toml` (rules, ignores, severities)
applies here too, read from the pull request's base branch: a pull request can't change the rules it is reviewed
against, so a change to `.aireview.toml` takes effect once it is merged. Pull requests from forks are skipped because
GitHub doesn't give them secrets.

**Security tab (optional):** add `sarif-file: aireview.sarif` to the step above, `security-events: write` to the
permissions, and after it:

```yaml
      - uses: github/codeql-action/upload-sarif@v4
        if: always()
        with:
          sarif_file: aireview.sarif
```

Inputs: `gemini-api-key` (required), `fail-on`, `min-severity`, `model`, `paths`, `sarif-file`, `github-token`.

## Benchmark

`aireview bench` reviews 14 small, realistic changes with known answers, exactly as it reviews your code
(git diff, project context, same prompt), and scores the results:

- **12 planted bugs:** SQL and command injection, a hard-coded secret, an off-by-one loop, a mutable default
  argument, XSS, assignment-instead-of-comparison, and **5 cross-file bugs** whose cause is in an unchanged file
  (swapped arguments, missing `await` in Python and JavaScript, an ignored failure return, an unchecked `None`).
- **2 clean changes** with no bugs, to measure false alarms.

A bug counts as caught only if a finding lands within 2 lines of it.

Results from 1 December 2026, free tiers only:

| Setup | Bugs caught | Cross-file bugs | Extra findings* | Clean changes left alone |
|---|---|---|---|---|
| **Default chain** (Gemini Flash busy, so FreeLLMAPI answered) | **12/12** | 5/5 | 4 | 2/2 |
| FreeLLMAPI (`auto`), with context | 12/12 | 5/5 | 1 | 2/2 |
| OmniRoute (`auto/best-coding`), with context | 12/12 | 5/5 | 2 | 1/2 |
| Gemini Flash-Lite, with context (2 runs) | 9–10/12 | 5/5 | 1 | 2/2 |
| Gemini free tier, **without** context | 9/12 | 4/5 | 1 | 2/2 |

\* Medium/high findings that match no planted bug. Some are real side issues (a `../` folder name escaping the
backup directory); the clean-change column is the strict false-alarm test.

What the numbers showed, and what changed because of them:
- **Context matters:** without it, the swapped-arguments bug was missed every time.
- **Flash-Lite misses more** (mutable default argument, hard-coded secret), so it was moved to the end of the
  default chain, behind the free routers.
- **A parser bug surfaced:** some replies were valid JSON whose suggested fix contained a code fence, which the old
  parser mistook for the answer. Fixed; the next run had zero errors.

Free routers pick a different model each time, so expect some variation between runs. Benchmark your own setup:

```
aireview bench                         # current default chain
aireview bench -b omniroute            # one backend
aireview bench --no-context            # see what context adds
aireview bench --markdown results.md   # append a results row
```

## How it works

1. `git diff` gets your changes. Lock files, images, minified files, `.aireview.toml` and your `ignore` patterns are skipped.
2. Each file's diff is rewritten with a new-file line number on every line, so the model can point at exact lines.
3. The definitions the added lines use are looked up across the project and attached as read-only context.
4. Files are reviewed in parallel; results are cached by a hash of the exact request.
5. The model must answer in a fixed JSON shape. The parser tolerates reasoning text, `<think>` blocks and fences,
   and a finding that points at a line the model was never shown loses its line number rather than showing a wrong one.
6. Busy, rate-limited, timed-out and retired models are retried, then replaced by the next in the chain.
7. Findings are deduplicated and grouped by file, most serious first.

## Development

```
python -m unittest discover -s tests -v
```

CI builds the package and checks it installs (with the benchmark cases) on every push.

## License

MIT
