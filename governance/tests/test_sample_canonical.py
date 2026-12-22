"""The bundled sample batches give a fresh clone real tier 2 and tier 3 answers, offline."""
import json
import os
import subprocess
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SAMPLE = os.path.join(ROOT, "examples", "sample_canonical")


def _serve(*args):
    p = subprocess.run([sys.executable, "-m", "governance.serve", "--canonical-root", SAMPLE, *args],
                       cwd=ROOT, capture_output=True, text=True)
    assert p.returncode == 0, p.stderr
    return p.stdout


class SampleCanonicalTest(unittest.TestCase):
    def test_every_sample_batch_loads_as_a_custom_batch(self):
        status = json.loads(_serve("canonical-status"))
        names = sorted(d for d in os.listdir(SAMPLE) if os.path.isdir(os.path.join(SAMPLE, d)))
        self.assertEqual(sorted(status["custom_batches"]), names)
        self.assertEqual(len(names), 8)

    def test_statute_search_reaches_tier2_and_tier3(self):
        out = _serve("search", "식품위생법 영업정지 과태료")
        self.assertIn("(sample_sanction_detail)", out)
        self.assertIn("[법제처해석", out)

    def test_interpretation_lookup_by_article(self):
        self.assertTrue(json.loads(_serve("interp", "--law-key", "LAW:001805/제37조"))["results"])

    def test_ordinance_needs_its_own_region(self):
        q = ("search", "공유재산 사용료 납부 기한")
        self.assertIn("태백시 공유재산 관리 조례", _serve(*q, "--region", "강원 태백시"))
        self.assertNotIn("태백시 공유재산 관리 조례", _serve(*q, "--region", "부산 강서구"))
        self.assertNotIn("태백시 공유재산 관리 조례", _serve(*q))

    def test_sample_leaves_out_sources_without_confirmed_reuse_terms(self):
        for folder, _, names in os.walk(SAMPLE):
            for name in names:
                if name.endswith(".jsonl"):
                    with open(os.path.join(folder, name), encoding="utf-8") as fh:
                        for line in fh:
                            key = json.loads(line)["unit_key"]
                            self.assertTrue(key.startswith(("LAW:", "ORDIN:", "EXPC:")), key)


if __name__ == "__main__":
    unittest.main()
