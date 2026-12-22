"""Cycle 32: the 5-minute public AX showcase commands keep working on a clean clone."""
import json
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SCHEMA = "schemas/examples/subsidy_eligibility_v1.json"
ROWS = "examples/showcase/my_guideline_rows.jsonl"


def _run(*args):
    return subprocess.run([sys.executable, "-m", *args], cwd=ROOT, capture_output=True, text=True)


class ShowcaseTest(unittest.TestCase):
    def _check(self, results):
        p = _run("governance.schema_cli", "check", "--schema", SCHEMA, "--rows", ROWS,
                 "--results", results, "--strict")
        return p.returncode, json.loads(p.stdout)

    def test_good_tags_pass(self):
        code, rep = self._check("examples/showcase/my_guideline_tags.jsonl")
        self.assertEqual(code, 0)
        self.assertEqual((rep["passed_items"], rep["failed_items"]), (3, 0))

    def test_wrong_age_blocked(self):
        code, rep = self._check("examples/showcase/my_guideline_tags_wrong.jsonl")
        self.assertEqual(code, 1)
        self.assertEqual((rep["passed_items"], rep["failed_items"]), (2, 1))
        self.assertEqual(rep["issue_counts"].get("decl_subquote_not_in_source"), 1)

    def test_region_isolation_base_ledger(self):
        missing = os.path.join(tempfile.gettempdir(), "no_canonical_root_cycle32")
        self.assertIn("fallback_base_only", _run("governance.serve", "--canonical-root", missing, "search", "영업 신고").stdout)
        base = ["governance.serve", "--canonical-root", "examples/sample_canonical", "search", "공유재산 사용료 납부 기한", "--max-tokens", "600"]
        hidden = _run(*base).stdout
        shown = _run(*base, "--region", "강원 태백시").stdout
        other = _run(*base, "--region", "부산 강서구").stdout
        self.assertNotIn("ORDIN:1749695", hidden)
        self.assertIn("ORDIN:1749695", shown)
        self.assertNotIn("ORDIN:1749695", other)

    def test_export_obsidian(self):
        with tempfile.TemporaryDirectory() as d:
            p = _run("governance.digest_loop", "export-obsidian", "--out", d, "--top-laws", "3",
                     "--canonical-root", os.path.join(d, "none"))
            self.assertEqual(p.returncode, 0, p.stderr)
            laws = json.loads(p.stdout)["laws"]
            self.assertIn(laws, (2, 3))  # the public sample ledger has two laws with checked values
            self.assertTrue(os.path.exists(os.path.join(d, "_INDEX.md")))
            self.assertEqual(len(os.listdir(os.path.join(d, "법령"))), laws)


if __name__ == "__main__":
    unittest.main()
