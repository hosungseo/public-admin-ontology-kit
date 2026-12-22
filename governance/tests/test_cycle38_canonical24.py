"""Cycle 38 tests: 24-canonical registry — law_deadline_v11 (24th, Tier 2 central LAW+ADMRUL).

External API cost: $0, Jev=0. Clean-clone portable (real-data checks skip without runs/canonical/).
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from governance import serve  # noqa: E402

CANON = ROOT / "runs" / "canonical"
MANIFEST = ROOT / "data" / "governance" / "canonical_manifest.json"
NEW_BATCH = "law_deadline_v11"


def _ready() -> bool:
    return (CANON / NEW_BATCH / "versions" / "ACTIVE").is_file()


class Cycle38WiringUnitTests(unittest.TestCase):
    def test_gating_central_not_local_only(self) -> None:
        self.assertNotIn(NEW_BATCH, serve.LOCAL_ONLY_BATCHES)
        self.assertEqual(serve.GATED_TIER2_BATCHES.get(NEW_BATCH), "deadline_fee_appeal_v11")
        self.assertIn("deadline_fee_appeal_v11", serve.GATED_TIER2_INTENT_KEYWORDS)


@unittest.skipUnless(_ready(), "runs/canonical 24대 정본 없음(클린 클론)")
class RealCanonical24Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.reg = serve.CanonicalBatchRegistry(canonical_root=CANON, manifest_path=MANIFEST)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.reg.close()

    def test_loaded_count_24_and_manifest_integrity(self) -> None:
        st = self.reg.status()
        self.assertEqual(st["mode"], "full")
        self.assertGreaterEqual(st["loaded_count"], 24)
        raw = MANIFEST.read_text(encoding="utf-8")
        self.assertNotIn("/" + "Users/", raw)
        m = json.loads(raw)["batches"]
        self.assertGreaterEqual(len(m), 24)

        ld = m[NEW_BATCH]
        self.assertEqual(ld["kind"], "tags")
        self.assertEqual(ld["build_stats"]["tags"], 14612)
        self.assertEqual(ld["build_stats"]["view_states"], {"checked": 14612})
        self.assertEqual(ld["build_stats"]["real_spans_fail"], 0)
        self.assertEqual(ld["build_stats"]["schema_fail_count"], 0)
        self.assertEqual(ld["build_stats"]["scope_distribution"], {"central": 14612})
        self.assertEqual(ld["build_stats"]["prefix_distribution"], {"LAW": 10948, "ADMRUL": 3664})
        self.assertEqual(ld["build_stats"]["unique_statutes_admruls"], 4225)
        self.assertEqual(ld["audit_summary"]["sample_items"], 120)
        self.assertEqual(ld["audit_summary"]["wrong_H"], 4)
        self.assertLessEqual(ld["audit_summary"]["harmful_rate"], 0.05)
        self.assertEqual(ld["audit_summary"]["jev_calls"], 0)
        self.assertEqual(ld["audit_summary"]["cost_usd"], 0.0)
        self.assertEqual(ld["audit_summary"]["combined_oos_p2_plus_f120"]["n"], 188)
        self.assertEqual(ld["audit_summary"]["combined_oos_p2_plus_f120"]["H"], 4)

        tags_batches = [v for v in m.values() if v.get("kind") == "tags"]
        total_tags = sum(v["build_stats"]["tags"] for v in tags_batches)
        checked_tags = sum(v["build_stats"]["view_states"].get("checked", 0) for v in tags_batches)
        self.assertGreaterEqual(len(tags_batches), 21)
        self.assertGreaterEqual(total_tags, 438281)
        self.assertGreaterEqual(checked_tags, 438131)

    def test_central_deadline_gating_no_region_and_dedup(self) -> None:
        # 1) Without region on deadline/fee/appeal query -> law_deadline_v11 serves, ordin_deadline_v11 stays skipped
        hits_dl, meta_dl = self.reg.search_tier2("재외국민등록법 등록 기간 90일 이내", k=12, batches=[NEW_BATCH])
        self.assertTrue(hits_dl)
        self.assertNotIn(NEW_BATCH, meta_dl["skipped_local_batches"])
        self.assertTrue(all(not h["is_local"] for h in hits_dl))
        self.assertTrue(all(h["unit_key"].startswith(("LAW:", "ADMRUL:")) for h in hits_dl))
        self.assertEqual(len({h["identity"] for h in hits_dl}), len(hits_dl))

        # 2) Combined query without region -> zero local leaks
        hits_comb, meta_comb = self.reg.search_tier2("처리기간 수수료 이의신청", k=10)
        self.assertIn("ordin_deadline_v11", meta_comb["skipped_local_batches"])
        self.assertNotIn(NEW_BATCH, meta_comb["skipped_local_batches"])
        self.assertTrue(all(not h["is_local"] for h in hits_comb))

        # 3) Off-intent query -> gated off (no slot hijacking)
        hits_oi, meta_oi = self.reg.search_tier2("용어 정의란 무엇인가", k=8)
        self.assertFalse({h["batch"] for h in hits_oi} & {NEW_BATCH})
        self.assertIn(NEW_BATCH, meta_oi["gated_off_batches"])

        # 4) ADMRUL items also retrievable
        hits_adr, _ = self.reg.search_tier2("중앙선거관리위원회 이해충돌 조사 결과 통보 10일 이내", k=8, batches=[NEW_BATCH])
        self.assertTrue(any(h["unit_key"].startswith("ADMRUL:") for h in hits_adr), hits_adr)


if __name__ == "__main__":
    unittest.main()
