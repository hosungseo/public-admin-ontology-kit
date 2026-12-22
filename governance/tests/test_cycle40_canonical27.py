"""Cycle 40 tests: 27-canonical registry — Lane K $0 rescued batches.

1. penalty_link (27th, central LAW, 7,448 items / 973 rows / 561 laws, gated on penalty_link)
2. cgm_holding_v20 (merged Lane E 26,796/27,228 + Lane K 888/899 -> 27,684 docs / 28,127 holdings, rollback 20261220_081911 preserved)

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

from governance import canonical, serve  # noqa: E402

CANON = ROOT / "runs" / "canonical"
MANIFEST = ROOT / "data" / "governance" / "canonical_manifest.json"
PLINK = "penalty_link"
CGM = "cgm_holding_v20"


def _ready() -> bool:
    return all((CANON / b / "versions" / "ACTIVE").is_file() for b in (PLINK, CGM))


class Cycle40WiringUnitTests(unittest.TestCase):
    def test_penalty_link_gating_and_meta_keys(self) -> None:
        self.assertNotIn(PLINK, serve.LOCAL_ONLY_BATCHES)
        self.assertEqual(serve.GATED_TIER2_BATCHES.get(PLINK), "penalty")
        self.assertIn("penalty", serve.TIER2_INTENT_KEYWORDS)
        self.assertNotIn("penalty", serve.GATED_TIER2_INTENT_KEYWORDS)
        self.assertNotIn(PLINK, serve.GATED_TIER2_INTENT_KEYWORDS)
        for kw in ("벌칙", "과태료", "벌금", "징역", "처벌"):
            self.assertIn(kw, serve.TIER2_INTENT_KEYWORDS["penalty"])
        self.assertIn(PLINK, serve.TIER2_FIELD_PRIORITY)
        self.assertEqual(canonical.DUALCERT_CATEGORY.get(PLINK), PLINK)
        self.assertIn("voter", canonical._DUALCERT_META_KEYS)


@unittest.skipUnless(_ready(), "runs/canonical 27대 정본 없음(클린 클론)")
class RealCanonical27Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.reg = serve.CanonicalBatchRegistry(canonical_root=CANON, manifest_path=MANIFEST)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.reg.close()

    def test_loaded_count_27_and_manifest_integrity(self) -> None:
        st = self.reg.status()
        self.assertEqual(st["mode"], "full")
        self.assertEqual(st["loaded_count"], 27)
        raw = MANIFEST.read_text(encoding="utf-8")
        self.assertNotIn("/" + "Users/", raw)
        m = json.loads(raw)["batches"]
        self.assertEqual(len(m), 27)

        # 27th: penalty_link
        p = m[PLINK]
        self.assertEqual(p["kind"], "tags")
        self.assertEqual(p["build_stats"]["tags"], 7448)
        self.assertEqual(p["build_stats"]["view_states"], {"checked": 7448})
        self.assertEqual(p["build_stats"]["real_spans_fail"], 0)
        self.assertEqual(p["build_stats"]["schema_fail_count"], 0)
        self.assertEqual(p["build_stats"]["unique_articles"], 973)
        self.assertEqual(p["build_stats"]["unique_laws"], 561)
        self.assertEqual(p["build_stats"]["by_sanction"]["과태료"], 4079)
        self.assertEqual(p["build_stats"]["by_sanction"]["징역 또는 벌금"], 2839)
        self.assertEqual(p["audit_summary"]["wrong_H"], 1)
        self.assertEqual(p["audit_summary"]["sample_items"], 100)
        self.assertLessEqual(p["audit_summary"]["harmful_rate"], 0.05)
        self.assertEqual(p["audit_summary"]["polarity_inversions"], 0)
        self.assertEqual(p["audit_summary"]["omitted_prison_bounds"], 0)
        self.assertEqual(p["audit_summary"]["jev_calls"], 0)
        self.assertEqual(p["audit_summary"]["cost_usd"], 0.0)

        # Upgraded CGM v2.0 (Lane E + Lane K additive) + rollback preserved
        c = m[CGM]
        self.assertEqual(c["kind"], "interp")
        self.assertEqual(c["build_stats"]["interp_docs"], 27684)
        self.assertEqual(c["build_stats"]["interp_holdings"], 28127)
        self.assertEqual(c["build_stats"]["unique_doc_keys"], 27684)
        self.assertEqual(c["build_stats"]["holding_distribution"]["안내·기타"], 8957)
        self.assertEqual(c["build_stats"]["holding_distribution"]["조건부"], 7372)
        self.assertEqual(c["build_stats"]["holding_distribution"]["부정"], 6411)
        self.assertEqual(c["build_stats"]["holding_distribution"]["긍정"], 5387)
        self.assertEqual(c["audit_summary"]["target_agencies"], 37)
        self.assertEqual(c["audit_summary"]["dedup_overlap_docs"], 0)
        self.assertEqual(c["audit_summary"]["lane_k_docs"], 888)
        self.assertEqual(c["audit_summary"]["lane_k_holdings"], 899)
        self.assertEqual(c["audit_summary"]["wrong_H"], 1)
        self.assertEqual(c["audit_summary"]["sample_items"], 160)
        self.assertLessEqual(c["audit_summary"]["wilson95"][1], 0.05)
        self.assertEqual(c["audit_summary"]["additive_paid_api_usd"], 0.0)
        self.assertEqual(c["audit_summary"]["jev_calls"], 0)
        self.assertEqual(c["runtime_check"]["interp_rows_in_normative_view"], 0)
        self.assertEqual(c["runtime_check"]["interp_rows_in_normative_ledger"], 0)
        self.assertTrue((CANON / CGM / "versions" / "20261220_081911" / "index.db").is_file())
        self.assertTrue((CANON / CGM / "versions" / "20261220_041315" / "index.db").is_file())

        tags_batches = [v for v in m.values() if v.get("kind") == "tags"]
        self.assertEqual(len(tags_batches), 24)
        self.assertEqual(sum(v["build_stats"]["tags"] for v in tags_batches), 464070)
        self.assertEqual(sum(v["build_stats"]["view_states"].get("checked", 0) for v in tags_batches), 463920)
        interp_batches = [v for v in m.values() if v.get("kind") == "interp"]
        self.assertEqual(len(interp_batches), 2)
        self.assertEqual(sum(v["build_stats"]["interp_docs"] for v in interp_batches), 34538)
        self.assertEqual(sum(v["build_stats"]["interp_holdings"] for v in interp_batches), 35747)

    def test_penalty_link_gating_and_off_intent(self) -> None:
        hits, meta = self.reg.search_tier2("급경사지 위험표지 훼손 과태료 벌칙", k=10, batches=[PLINK])
        self.assertTrue(hits)
        self.assertNotIn(PLINK, meta["skipped_local_batches"])
        self.assertTrue(all(not h["is_local"] and h["unit_key"].startswith("LAW:") for h in hits))
        self.assertTrue(all("voter" not in (h.get("fields") or {}) for h in hits))

        # Off-intent query must gate off penalty_link
        hits_oi, meta_oi = self.reg.search_tier2("용어 정의란 무엇인가", k=8)
        self.assertNotIn(PLINK, {h["batch"] for h in hits_oi})
        self.assertIn(PLINK, meta_oi["gated_off_batches"])

    def test_cgm_lane_k_rescued_doc_lookup_and_isolation(self) -> None:
        # Combined query keeps EXPC strictly ahead of CGM (authority_rank 2 > 1)
        hits_all = self.reg.search_tier3("지정직업훈련 시설 경력 법인 대표이사", k=5)
        self.assertTrue(hits_all)
        self.assertEqual(hits_all[0].get("batch"), "expc_holding_v20")
        self.assertTrue(all(h.get("non_normative") is True for h in hits_all))

        # Rescued Lane K CGM doc is directly retrievable in cgm_holding_v20 and isolated as non_normative
        hits = self.reg.search_tier3("지정직업훈련 시설 경력 법인 대표이사", k=10, batches=[CGM])
        self.assertTrue(any(h.get("doc_key") == "CGM:moelCgmExpc:2774237" for h in hits), hits[:3])
        self.assertTrue(all(h.get("non_normative") is True for h in hits))


if __name__ == "__main__":
    unittest.main()
