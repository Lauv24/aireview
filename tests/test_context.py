import os
import shutil
import subprocess
import tempfile
import textwrap
import unittest

from aireview.context import (ProjectIndex, build_context, defined_names,
                              referenced_names)
from aireview.diff import parse_diff, to_chunks

FILES = {
    "billing/payments.py": '''
        """Payments."""
        MAX_RETRIES = 3


        def charge(amount_cents: int, customer_id: str, *, idempotency_key: str) -> bool:
            """Charge a customer. Amount is in CENTS. Returns False if declined."""
            if amount_cents <= 0:
                raise ValueError("amount must be positive")
            return True


        class Invoice:
            currency = "EUR"

            def __init__(self, customer_id: str):
                self.customer_id = customer_id
                self.lines = []

            def total_cents(self) -> int:
                return sum(self.lines)
        ''',
    "web/api.js": '''
        export async function fetchUser(id, { retries = 2 } = {}) {
          const res = await fetch(`/users/${id}`);
          if (!res.ok) {
            throw new Error("not found");
          }
          return res.json();
        }

        export const TIMEOUT_MS = 5000;
        ''',
    "util/a.py": "def get(x):\n    return x\n",
    "util/b.py": "def get(x):\n    return x\n",
    "util/c.py": "def get(x):\n    return x\n",
    "util/d.py": "def get(x):\n    return x\n",
    "util/e.py": "def get(x):\n    return x\n",
}

DIFF = """\
diff --git a/shop/checkout.py b/shop/checkout.py
--- /dev/null
+++ b/shop/checkout.py
@@ -0,0 +1,9 @@
+from billing.payments import charge, Invoice, MAX_RETRIES
+
+
+def checkout(customer, total_eur):
+    invoice = Invoice(customer.id)
+    # charge(total) is wrong
+    ok = charge(customer.id, total_eur)
+    data = get(customer)
+    return helper(invoice, MAX_RETRIES)
"""


class ContextTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = tempfile.mkdtemp()
        for rel, body in FILES.items():
            path = os.path.join(cls.root, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(textwrap.dedent(body).lstrip("\n"))
        subprocess.run(["git", "init", "-q"], cwd=cls.root, check=True)
        subprocess.run(["git", "add", "."], cwd=cls.root, check=True)
        cls.index = ProjectIndex(cls.root)
        cls.chunk = to_chunks(parse_diff(DIFF))[0]

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.root, ignore_errors=True)

    def test_referenced_names_from_added_lines_only(self):
        names = referenced_names(self.chunk.text)
        for n in ("Invoice", "charge", "get", "helper", "MAX_RETRIES"):
            self.assertIn(n, names)
        self.assertEqual(defined_names(self.chunk.text), {"checkout"})
        self.assertNotIn("total", names)  # only inside a comment

    def test_index_finds_definitions_across_languages(self):
        self.assertEqual(self.index.defs["charge"], [("billing/payments.py", 5)])
        self.assertEqual(self.index.defs["Invoice"], [("billing/payments.py", 12)])
        self.assertEqual(self.index.defs["MAX_RETRIES"], [("billing/payments.py", 2)])
        self.assertEqual(self.index.defs["fetchUser"], [("web/api.js", 1)])
        self.assertEqual(self.index.defs["TIMEOUT_MS"], [("web/api.js", 9)])
        self.assertEqual(len(self.index.defs["get"]), 5)

    def test_python_function_snippet_is_exact(self):
        start, end, body = self.index.snippet("billing/payments.py", 5)
        self.assertEqual((start, end), (5, 9))
        self.assertIn("amount_cents: int", body[0])
        self.assertEqual(body[-1].strip(), "return True")

    def test_python_class_outline_has_signatures_not_bodies(self):
        _, _, body = self.index.snippet("billing/payments.py", 12)
        text = "\n".join(body)
        self.assertIn("class Invoice:", text)
        self.assertIn('currency = "EUR"', text)
        self.assertIn("def total_cents(self) -> int:", text)
        self.assertNotIn("return sum(self.lines)", text)

    def test_brace_snippet_for_js(self):
        start, end, body = self.index.snippet("web/api.js", 1)
        self.assertEqual((start, end), (1, 7))
        self.assertEqual(body[-1], "}")
        _, _, const = self.index.snippet("web/api.js", 9)
        self.assertEqual(const, ["export const TIMEOUT_MS = 5000;"])

    def test_build_context_picks_relevant_and_skips_generic(self):
        text, n = build_context(self.chunk, self.index)
        self.assertEqual(n, 3)  # charge, Invoice, MAX_RETRIES
        self.assertIn("# billing/payments.py:5-9  (defines charge)", text)
        self.assertIn("Amount is in CENTS", text)
        self.assertIn("(defines Invoice)", text)
        self.assertIn("(defines MAX_RETRIES)", text)
        self.assertNotIn("def get", text)       # defined in 5 places: too generic
        self.assertNotIn("helper", text)        # not defined anywhere

    def test_budget_is_respected(self):
        text, n = build_context(self.chunk, self.index, budget=200)
        self.assertLessEqual(len(text), 200)
        self.assertLess(n, 3)


if __name__ == "__main__":
    unittest.main()
