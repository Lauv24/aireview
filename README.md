# aireview

[![tests](https://github.com/Lauv24/aireview/actions/workflows/tests.yml/badge.svg)](https://github.com/Lauv24/aireview/actions/workflows/tests.yml)
![python](https://img.shields.io/badge/python-3.10%2B-blue)
![dependencies](https://img.shields.io/badge/dependencies-0-brightgreen)
![license](https://img.shields.io/badge/license-MIT-green)

**Free AI code review for your git changes, right in the terminal.**
It reads your diff, sends each changed file to an AI model, and prints real problems
(bugs, security holes, crashes) with exact line numbers and a concrete fix.

- **Free:** Gemini's free tier by default, or a fully local model with [Ollama](https://ollama.com).
- **Zero dependencies:** pure Python standard library (3.10+).
- **Resilient:** when a model is busy, rate-limited or retired, it retries and steps down to the next-best free model automatically.
- **Fits your workflow:** review before commit, review a branch, or block merges in CI with `--fail-on`.
- **Reviews pull requests:** a GitHub Action posts comments on the exact changed lines.
  👉 **[See it on a live pull request](https://github.com/Lauv24/aireview/pull/2)**: 6 planted bugs, 5 flagged on the right lines.

## Real output

A real run against a file with six planted bugs. Gemini caught all six:

```
users.py
  [x HIGH] line 4  Hardcoded API key
      Embedding API keys or secrets in source code poses a critical security risk as they can
      be leaked or extracted. Secrets should be retrieved from environment variables or a
      secure key manager.
      Fix: API_KEY = os.getenv("API_KEY")
  [x HIGH] line 7  SQL injection vulnerability
      Using f-string formatting to construct SQL queries allows attackers to execute arbitrary
      SQL statements via the user_id parameter.
      Fix: return db.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
  [x HIGH] line 13  Command injection vulnerability
      Using shell=True with concatenated string input in subprocess.run enables execution of
      arbitrary shell commands if filename is controlled by a user.
      Fix: subprocess.run(["tar", "czf", "backup.tgz", filename])
  [x HIGH] line 21  Flawed boolean logic always evaluates to True
      The condition `user["role"] == "admin" or "superuser"` ... always returns True.
      Fix: if user["role"] in ("admin", "superuser"):
  [! MEDIUM] line 10  Potential ZeroDivisionError
      Fix: return sum(nums) / len(nums) if nums else 0.0
  [i LOW] line 16  Unclosed file resource leak
      Fix: with open(path) as f:

6 finding(s): 4 high, 1 medium, 1 low
```

## Install

```
git clone https://github.com/Lauv24/aireview.git
cd aireview
pip install -e .
```

## Set up a model (free)

| Backend | Setup | Quality | Privacy |
|---|---|---|---|
| `gemini` (default when a key is set) | free key from https://aistudio.google.com/apikey, then set `GEMINI_API_KEY` | very good | code is sent to Google |
| `ollama` | install Ollama, then `ollama pull qwen2.5-coder:3b` | fair on small models | code never leaves your machine |
| `groq` | free key from https://console.groq.com/keys, then set `GROQ_API_KEY` | good, very fast | code is sent to Groq |

On Windows: `setx GEMINI_API_KEY "your-key"`, then open a new terminal.
On macOS/Linux: `export GEMINI_API_KEY="your-key"`, added to your shell profile.

With Gemini and no `--model`, aireview walks a ranked chain of free-tier models, newest first
(`gemini-3.8-flash` → `3.7-flash` → `3.5-flash` → `flash-latest` → `3.5-flash-lite` → `flash-lite-latest`),
and sticks with the first one that answers. Pro models have no free quota, so they aren't in the chain.

Use `-b ollama` / `-b groq` or the `AIREVIEW_BACKEND` variable to switch, and `-m <model>` / `AIREVIEW_MODEL` to pin one model.
Don't send code containing real secrets to a cloud model; use Ollama for that.

Check your setup at any time:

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
aireview --json                  # machine-readable output
aireview --fail-on high          # exit code 1 if any high-severity finding (CI / git hooks)
aireview --min-severity medium   # hide low-severity findings
aireview --fix                   # review, then fix: approve each change as a diff
aireview --fix --yes             # review and apply every proposed fix
aireview --timeout 120           # wait longer for each model response
```

New untracked files are reviewed once you `git add` them.

### Fix what it finds: `--fix`

After the review, `--fix` asks the model for a small, exact edit for each finding and shows it as a diff.
Answer `y` to apply, `n` to skip, `a` to apply all remaining, or `q` to stop.

```
users.py:7  [HIGH] SQL injection vulnerability
@@ -5,5 +5,5 @@

 def get_user(db, user_id):
-    return db.execute(f"SELECT * FROM users WHERE id = {user_id}").fetchone()
+    return db.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()

Apply this fix? [y]es / [n]o / [a]ll remaining / [q]uit:
```

On the six-bug sample file, `--fix --yes` fixed all six in one pass. The fixed code compiled,
ran correctly (the SQL injection attempt returned no rows, and `average([])` returned `0.0` instead of crashing),
and a second review only raised one deeper issue the first pass had missed.

Safety rails, because a model is editing your files:

- An edit may only replace a few lines close to the problem it fixes; anything else is rejected.
- New imports are added next to the existing ones, and duplicates are skipped.
- Overlapping edits are dropped, not merged.
- The file must be exactly the version that was reviewed (for `--staged`, `--base` and `--commit`).
- A Python file that would no longer compile is left untouched.
- Line endings (CRLF or LF) are preserved.

Undo anything with `git checkout -p` or `git restore`.

### As a pre-commit hook

Create `.git/hooks/pre-commit`:

```sh
#!/bin/sh
aireview --staged --fail-on high
```

## Review every pull request on GitHub

aireview can review each pull request automatically and post comments on the exact changed lines,
like a teammate would. Re-runs on new pushes only post findings that weren't posted before.

1. Add your Gemini key as a repository secret named `GEMINI_API_KEY`
   (repo **Settings → Secrets and variables → Actions → New repository secret**, or `gh secret set GEMINI_API_KEY`).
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
      - uses: Lauv24/aireview@v1
        with:
          gemini-api-key: ${{ secrets.GEMINI_API_KEY }}
          fail-on: high        # optional: mark the check as failed on high-severity findings
```

Inputs: `gemini-api-key` (required), `fail-on` (`high`/`medium`/`low`/`never`), `min-severity`,
`model` (pin one model), `paths` (limit the review), `github-token` (defaults to the workflow token).
Each run also writes a findings table to the Actions run summary.
Pull requests from forks are skipped because GitHub doesn't give them access to secrets.

## How it works

1. `git diff` gets your changes. Lock files, images and minified files are skipped.
2. Each file's diff is rewritten with a new-file line number on every line, so the model can point at exact lines.
3. Big files are split into chunks that fit the model's context.
4. The model must answer in a fixed JSON shape. Broken JSON is retried once, and a finding that points at a line the model was never shown loses its line number rather than showing a wrong one.
5. Busy (503), rate-limited (429), timed-out and retired (404) models are retried, then replaced by the next model in the chain.
6. Findings are deduplicated, sorted by severity and printed.

## Roadmap

- [x] GitHub Action that posts inline review comments on pull requests
- [x] `--fix`: apply suggested fixes interactively
- [ ] Project-aware context (pull in definitions the diff depends on)
- [ ] `.aireview.toml` for team-specific rules
- [ ] Benchmark suite measuring catch rate and false alarms per model
- [ ] Parallel reviews, caching, SARIF and HTML reports
- [ ] Publish to PyPI

## Development

```
python -m unittest discover -s tests -v
```

## License

MIT
