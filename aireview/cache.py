"""Remember review results, so re-running aireview on changes it already reviewed
(a pre-commit hook after a failed commit, say) is instant and spends no free quota.

The key is a hash of the exact request (prompt version, rules, diff and related code) and
of the backend/model setting, so any change to the code, rules or model reviews again.
Entries live in the repository's .git folder and expire after a week.
"""

from __future__ import annotations

import hashlib
import json
import os
import time

from .diff import GitError, run_git

CACHE_VERSION = "1"
TTL_SECONDS = 7 * 24 * 3600


class Cache:
    def __init__(self, directory: str, scope: str = "", ttl: float = TTL_SECONDS):
        self.dir = directory
        self.scope = scope
        self.ttl = ttl
        self.hits = 0

    @classmethod
    def for_repo(cls, cwd: str | None, scope: str = "") -> "Cache | None":
        try:
            git_dir = run_git(["rev-parse", "--absolute-git-dir"], cwd).strip()
        except GitError:
            return None
        return cls(os.path.join(git_dir, "aireview-cache"), scope)

    def key(self, system: str, prompt: str) -> str:
        h = hashlib.sha256()
        for part in (CACHE_VERSION, self.scope, system, prompt):
            h.update(part.encode("utf-8"))
            h.update(b"\0")
        return h.hexdigest()

    def _path(self, key: str) -> str:
        return os.path.join(self.dir, key[:2], key + ".json")

    def get(self, key: str):
        try:
            with open(self._path(key), encoding="utf-8") as fh:
                entry = json.load(fh)
        except (OSError, ValueError):
            return None
        if time.time() - entry.get("time", 0) > self.ttl:
            return None
        self.hits += 1
        return entry.get("findings", [])

    def put(self, key: str, findings: list[dict]) -> None:
        path = self._path(key)
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"time": time.time(), "findings": findings}, fh)
            os.replace(tmp, path)
        except OSError:
            pass  # a cache that can't be written is just a slower run

    def clear(self) -> int:
        removed = 0
        for base, _, files in os.walk(self.dir):
            for name in files:
                try:
                    os.remove(os.path.join(base, name))
                    removed += 1
                except OSError:
                    pass
        return removed
