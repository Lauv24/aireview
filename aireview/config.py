"""Project settings and team rules from `.aireview.toml` in the repository root.

Precedence for every setting: command-line flag > environment variable > .aireview.toml > built-in default.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field

from .review import SEVERITIES

CONFIG_NAMES = (".aireview.toml", "aireview.toml")

# key -> (accepted types, description)
SCHEMA: dict[str, tuple[tuple[type, ...], str]] = {
    "backend": ((str,), "model provider or fallback chain, e.g. \"gemini,freellmapi\""),
    "model": ((str,), "pin one model for the first backend"),
    "min_severity": ((str,), "hide findings below this: high, medium or low"),
    "fail_on": ((str,), "exit 1 at this severity or worse: high, medium, low or never"),
    "context": ((bool,), "send definitions the changes use (project-aware context)"),
    "context_chars": ((int,), "max characters of related code per request"),
    "max_chars": ((int,), "max diff characters per request"),
    "timeout": ((int, float), "seconds to wait for each model response"),
    "jobs": ((int,), "files reviewed in parallel"),
    "cache": ((bool,), "reuse results for changes that were already reviewed"),
    "ignore": ((list,), "glob patterns of files never to review"),
    "rules": ((list,), "your team's rules, in plain language"),
}

STARTER = '''\
# aireview settings for this repository. Every setting is optional.
# Command-line flags and environment variables override what's here.

# Model provider, or several as a fallback chain (tried in order).
# backend = "gemini,freellmapi,omniroute"

# Only show findings at this severity or worse: "high", "medium" or "low".
min_severity = "low"

# Exit with code 1 (fail a commit hook or CI job) at this severity or worse, or "never".
fail_on = "never"

# Send the definitions of the functions/classes your changes use, so cross-file bugs are caught.
context = true

# Files reviewed at the same time. Lower it if your free tier keeps saying "rate limited".
jobs = 4

# Files that should never be reviewed (glob patterns).
ignore = [
  # "migrations/*",
  # "*.generated.ts",
]

# Your team's rules, in plain language. The reviewer reports clear violations as "Rule: ..." findings.
rules = [
  # "Never log passwords, tokens or API keys.",
  # "Every Flask route must use @login_required unless it is in public.py.",
  # "Money is stored as integer cents, never as floats.",
]
'''


class ConfigError(Exception):
    pass


@dataclass
class Config:
    path: str | None = None
    values: dict = field(default_factory=dict)

    def get(self, key: str, default=None):
        return self.values.get(key, default)


def find_config(root: str | None) -> str | None:
    if not root:
        return None
    for name in CONFIG_NAMES:
        path = os.path.join(root, name)
        if os.path.isfile(path):
            return path
    return None


def load_config(root: str | None, ref: str | None = None) -> Config:
    """Settings from the working tree, or with `ref` from that commit instead.

    Pull request reviews pass the base commit: the PR's own copy of .aireview.toml is written
    by the PR's author, who could otherwise ignore every file or add a rule that silences the
    review. A changed config takes effect once it is merged."""
    if ref is not None:
        return _load_config_at(root, ref)
    path = find_config(root)
    if path is None:
        return Config()
    with open(path, "rb") as fh:
        return _parse(fh.read().decode("utf-8", "replace"), path)


def _load_config_at(root: str | None, ref: str) -> Config:
    from .diff import GitError, run_git
    for name in CONFIG_NAMES:
        try:
            text = run_git(["show", f"{ref}:{name}"], cwd=root)
        except GitError:
            continue  # not in that commit (or the commit isn't fetched): try the next name
        return _parse(text, f"{name} at {ref[:7]}")
    return Config()


def _parse(text: str, path: str) -> Config:
    name = os.path.basename(path)
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{name} is not valid TOML: {e}") from e
    # allow the settings to live at the top level or inside an [aireview] table
    if isinstance(data.get("aireview"), dict):
        data = {**{k: v for k, v in data.items() if k != "aireview"}, **data["aireview"]}
    return Config(path, validate(data, name))


def validate(data: dict, name: str = ".aireview.toml") -> dict:
    unknown = sorted(set(data) - set(SCHEMA))
    if unknown:
        raise ConfigError(f"{name}: unknown setting(s) {', '.join(unknown)}. "
                          f"Known settings: {', '.join(SCHEMA)}")
    out = {}
    for key, value in data.items():
        types, _ = SCHEMA[key]
        if isinstance(value, bool) and bool not in types:  # bool is an int subclass
            raise ConfigError(f"{name}: '{key}' must be {types[0].__name__}, got true/false")
        if not isinstance(value, types):
            raise ConfigError(f"{name}: '{key}' must be {' or '.join(t.__name__ for t in types)}, "
                              f"got {type(value).__name__}")
        if key in ("ignore", "rules"):
            if not all(isinstance(x, str) for x in value):
                raise ConfigError(f"{name}: every entry in '{key}' must be a string")
            value = [x.strip() for x in value if x.strip()]
        if key == "min_severity" and value not in SEVERITIES:
            raise ConfigError(f"{name}: min_severity must be one of {', '.join(SEVERITIES)}")
        if key == "fail_on" and value not in (*SEVERITIES, "never"):
            raise ConfigError(f"{name}: fail_on must be one of {', '.join(SEVERITIES)}, never")
        if key in ("jobs", "context_chars", "max_chars") and value < 1:
            raise ConfigError(f"{name}: '{key}' must be at least 1")
        if key == "timeout" and value <= 0:
            raise ConfigError(f"{name}: 'timeout' must be positive")
        out[key] = value
    return out


def write_starter(root: str) -> str:
    """Create .aireview.toml in `root`. Raises FileExistsError if a config already exists."""
    existing = find_config(root)
    if existing:
        raise FileExistsError(existing)
    path = os.path.join(root, CONFIG_NAMES[0])
    with open(path, "x", encoding="utf-8", newline="\n") as fh:
        fh.write(STARTER)
    return path
