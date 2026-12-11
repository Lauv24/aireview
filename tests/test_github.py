import json
import os
import tempfile
import unittest

from aireview.github import (GitHubClient, GitHubError, PRContext, finding_key,
                             format_comment, load_pr_context, step_summary)
from aireview.review import Finding

CTX = PRContext("Lauv24/demo", 7, "base000", "head111")


def F(line, sev="high", title="SQL injection", file="app.py"):
    return Finding(file, line, sev, title, "user input goes into SQL", "db.execute(q, (x,))")


BOT = {"login": "github-actions[bot]", "type": "Bot"}


class FakeGitHub(GitHubClient):
    """`existing` holds comment bodies posted by the Actions bot, or full {"body", "user"} dicts.
    `login` is what /user returns (a personal token); None means the Actions token, which can't read it."""

    def __init__(self, existing=(), fail_inline=False, login=None):
        super().__init__(token="t", api="https://api.example")
        self.existing = [c if isinstance(c, dict) else {"body": c, "user": BOT} for c in existing]
        self.fail_inline = fail_inline
        self.login = login
        self.posts = []

    def request(self, method, path, body=None):
        if method == "GET" and path == "/user":
            if self.login is None:
                raise GitHubError("GitHub API GET /user failed: HTTP 403 Resource not accessible by integration")
            return {"login": self.login}
        if method == "GET":
            return self.existing if "page=1" in path else []
        if self.fail_inline and body["comments"]:
            raise GitHubError("GitHub API POST failed: HTTP 422 line must be part of the diff")
        self.posts.append((path, body))
        return {"id": 1}


class GitHubTests(unittest.TestCase):
    def test_load_pr_context_from_event_file(self):
        event = {"pull_request": {"number": 7, "base": {"sha": "b"}, "head": {"sha": "h"}}}
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
            json.dump(event, fh)
        try:
            ctx = load_pr_context(fh.name, "o/r")
        finally:
            os.unlink(fh.name)
        self.assertEqual(ctx, PRContext("o/r", 7, "b", "h"))

    def test_load_pr_context_outside_actions(self):
        env = {k: os.environ.pop(k) for k in ("GITHUB_EVENT_PATH", "GITHUB_REPOSITORY") if k in os.environ}
        try:
            with self.assertRaises(GitHubError):
                load_pr_context()
        finally:
            os.environ.update(env)

    def test_comment_has_marker_and_code_block(self):
        body = format_comment(F(3))
        self.assertTrue(body.startswith("> [!CAUTION]\n> **High · SQL injection**"), body)
        self.assertIn("**Suggested fix**", body)
        self.assertIn("```\ndb.execute(q, (x,))\n```", body)
        self.assertIn(f"<!-- aireview:{finding_key(F(3))} -->", body)

    def test_posts_inline_and_unplaced(self):
        gh = FakeGitHub()
        report = gh.post_review(CTX, [F(3), F(None, "low", "Vague")], "gemini-x")
        self.assertEqual(report, {"posted": 2, "skipped": 0, "inline": 1})
        path, body = gh.posts[0]
        self.assertEqual(path, "/repos/Lauv24/demo/pulls/7/reviews")
        self.assertEqual(body["commit_id"], "head111")
        self.assertEqual(body["comments"][0]["line"], 3)
        self.assertEqual(body["comments"][0]["side"], "RIGHT")
        self.assertIn("Vague", body["body"])
        self.assertIn("gemini-x", body["body"])

    def test_rerun_skips_already_posted(self):
        gh = FakeGitHub(existing=[format_comment(F(3))])
        report = gh.post_review(CTX, [F(3), F(9, "medium", "Leak")], "m")
        self.assertEqual(report, {"posted": 1, "skipped": 1, "inline": 1})
        self.assertEqual(len(gh.posts[0][1]["comments"]), 1)

    def test_reworded_finding_on_same_line_is_not_reposted(self):
        gh = FakeGitHub(existing=[format_comment(F(3, "medium", "Hardcoded secret in source code"))])
        report = gh.post_review(CTX, [F(3, "high", "Hardcoded credential in source code")], "m")
        self.assertEqual(report["posted"], 0)
        self.assertEqual(gh.posts, [])

    def test_nothing_new_posts_nothing(self):
        gh = FakeGitHub(existing=[format_comment(F(3))])
        self.assertEqual(gh.post_review(CTX, [F(3)], "m")["posted"], 0)
        self.assertEqual(gh.post_review(CTX, [], "m")["posted"], 0)
        self.assertEqual(gh.posts, [])

    def test_falls_back_to_body_when_github_rejects_lines(self):
        gh = FakeGitHub(fail_inline=True)
        report = gh.post_review(CTX, [F(3)], "m")
        self.assertEqual(report["inline"], 0)
        self.assertEqual(gh.posts[0][1]["comments"], [])
        self.assertIn("SQL injection", gh.posts[0][1]["body"])

    def test_step_summary_table(self):
        md = step_summary([F(3, title="a | b")], "m")
        self.assertIn("| **HIGH** | `app.py` | 3 | a \\| b |", md)
        self.assertIn("No problems found", step_summary([], "m"))

    def test_no_emoji_in_anything_posted(self):
        from aireview.github import format_summary
        texts = [format_comment(F(3)), format_comment(F(4, "medium", "x")), format_comment(F(5, "low", "y")),
                 format_summary([F(3), F(None, "low", "Vague")], "m", [F(None, "low", "Vague")], ["boom"]),
                 format_summary([], "m", [], []), step_summary([F(3)], "m"), step_summary([], "m")]
        for t in texts:
            self.assertTrue(all(ord(c) < 0x2190 for c in t), t)


if __name__ == "__main__":
    unittest.main()
