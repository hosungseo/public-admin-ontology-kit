"""Cycle 39 tests: 26-canonical registry — Lane J vNext rescued batches.

1. shared_docs_law_decree (25th, central LAW, 8,753 items, gated on shared_docs)
2. ordin_rules_shared_docs (26th, local-only ORDRULE, 5,609 items, zero-tolerance region isolation)
3. law_defs_pure_art2 (merged 7,370 + 6,648 -> 11,349 unique terms, rollback 20261220_002724 preserved)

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
SDLD = "shared_docs_law_decree"
ORSDOC = "ordin_rules_shared_docs"
LDEF = "law_defs_pure_art2"


def _ready() -> bool:
    return all((CANON / b / "versions" / "ACTIVE").is_file() for b in (SDLD, ORSDOC, LDEF))


class Cycle39WiringUnitTests(unittest.TestCase):
    def test_gating_and_local_only_wiring(self) -> None:
        self.assertNotIn(SDLD, serve.LOCAL_ONLY_BATCHES)
        self.assertIn(ORSDOC, serve.LOCAL_ONLY_BATCHES)
        self.assertNotIn(LDEF, serve.LOCAL_ONLY_BATCHES)
        self.assertEqual(serve.GATED_TIER2_BATCHES.get(SDLD), "shared_docs")
        self.assertEqual(serve.GATED_TIER2_BATCHES.get(ORSDOC), "shared_docs")
        self.assertEqual(serve.GATED_TIER2_BATCHES.get(LDEF), "law_defs")
        self.assertIn("shared_docs", serve.TIER2_INTENT_KEYWORDS)
        self.assertNotIn("shared_docs", serve.GATED_TIER2_INTENT_KEYWORDS)
        self.assertEqual(canonical.DUALCERT_CATEGORY.get(SDLD), "shared_docs")
        self.assertEqual(canonical.DUALCERT_CATEGORY.get(ORSDOC), "shared_docs")
        self.assertEqual(canonical.DUALCERT_CATEGORY.get("law_defs_vnext"), "law_defs")


@unittest.skipUnless(_ready(), "runs/canonical 26대 정본 없음(클린 클론)")
class RealCanonical26Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.reg = serve.CanonicalBatchRegistry(canonical_root=CANON, manifest_path=MANIFEST)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.reg.close()

    def test_loaded_count_26_and_manifest_integrity(self) -> None:
        st = self.reg.status()
        self.assertEqual(st["mode"], "full")
        self.assertGreaterEqual(st["loaded_count"], 26)
        raw = MANIFEST.read_text(encoding="utf-8")
        self.assertNotIn("/" + "Users/", raw)
        m = json.loads(raw)["batches"]
        self.assertGreaterEqual(len(m), 26)

        # 25th: shared_docs_law_decree
        s = m[SDLD]
        self.assertEqual(s["build_stats"]["tags"], 8753)
        self.assertEqual(s["build_stats"]["view_states"], {"checked": 8753})
        self.assertEqual(s["build_stats"]["real_spans_fail"], 0)
        self.assertEqual(s["build_stats"]["schema_fail_count"], 0)
        self.assertEqual(s["build_stats"]["unique_articles"], 2828)
        self.assertEqual(s["build_stats"]["sharing_distribution"]["공동이용 확인 명시"], 864)
        self.assertEqual(s["audit_summary"]["wrong_H"], 3)
        self.assertEqual(s["audit_summary"]["sample_items"], 100)
        self.assertLessEqual(s["audit_summary"]["harmful_rate"], 0.05)
        self.assertEqual(s["audit_summary"]["jev_calls"], 0)
        self.assertEqual(s["audit_summary"]["cost_usd"], 0.0)

        # 26th: ordin_rules_shared_docs
        o = m[ORSDOC]
        self.assertEqual(o["build_stats"]["tags"], 5609)
        self.assertEqual(o["build_stats"]["view_states"], {"checked": 5609})
        self.assertEqual(o["build_stats"]["real_spans_fail"], 0)
        self.assertEqual(o["build_stats"]["schema_fail_count"], 0)
        self.assertEqual(o["build_stats"]["unique_articles"], 1643)
        self.assertEqual(o["build_stats"]["sharing_distribution"]["공동이용 확인 명시"], 238)
        self.assertEqual(o["build_stats"]["sharing_distribution"]["대체 가능 후보"], 494)
        self.assertTrue(o["build_stats"]["local_only"])
        self.assertEqual(o["audit_summary"]["wrong_H"], 2)
        self.assertEqual(o["audit_summary"]["sample_items"], 100)
        self.assertLessEqual(o["audit_summary"]["harmful_rate"], 0.05)
        self.assertEqual(o["audit_summary"]["jev_calls"], 0)
        self.assertEqual(o["audit_summary"]["cost_usd"], 0.0)

        # Merged law_defs_pure_art2 + rollback preserved
        d = m[LDEF]
        self.assertEqual(d["build_stats"]["tags"], 11349)
        self.assertEqual(d["build_stats"]["view_states"], {"checked": 11349})
        self.assertEqual(d["build_stats"]["real_spans_fail"], 0)
        self.assertEqual(d["build_stats"]["schema_fail_count"], 0)
        self.assertEqual(d["build_stats"]["overlap_row_term"], 2669)
        self.assertEqual(d["build_stats"]["net_new_terms_added"], 3979)
        self.assertEqual(d["build_stats"]["with_sub_items"], 1341)
        self.assertEqual(d["build_stats"]["with_proviso"], 1158)
        self.assertEqual(d["audit_summary"]["wrong_H"], 0)
        self.assertEqual(d["audit_summary"]["sample_items"], 200)
        self.assertTrue((CANON / LDEF / "versions" / "20261220_002724" / "index.db").is_file())

        tags_batches = [v for v in m.values() if v.get("kind") == "tags"]
        self.assertGreaterEqual(len(tags_batches), 23)
        self.assertGreaterEqual(sum(v["build_stats"]["tags"] for v in tags_batches), 456622)
        self.assertGreaterEqual(sum(v["build_stats"]["view_states"].get("checked", 0) for v in tags_batches), 456472)

    def test_sdld_central_gating_and_off_intent(self) -> None:
        hits, meta = self.reg.search_tier2("행정정보 공동이용 주민등록표 등본 제출 서류", k=12, batches=[SDLD])
        self.assertTrue(hits)
        self.assertNotIn(SDLD, meta["skipped_local_batches"])
        self.assertTrue(all(not h["is_local"] for h in hits))
        self.assertTrue(all(h["unit_key"].startswith("LAW:") for h in hits))

        # Off-intent query must gate off both new shared_docs batches
        hits_oi, meta_oi = self.reg.search_tier2("용어 정의란 무엇인가", k=8)
        self.assertFalse({h["batch"] for h in hits_oi} & {SDLD, ORSDOC})
        self.assertIn(SDLD, meta_oi["gated_off_batches"])
        self.assertIn(ORSDOC, meta_oi["gated_off_batches"])

    def test_orsdoc_zero_tolerance_region_isolation(self) -> None:
        # 1) Without region -> completely skipped
        hits_no, meta_no = self.reg.search_tier2("서약서 동의서 제출 서류 공동이용", k=10, batches=[ORSDOC])
        self.assertEqual(hits_no, [])
        self.assertIn(ORSDOC, meta_no["skipped_local_batches"])

        # 2) Valid city query -> only matching region
        hits_pt, _ = self.reg.search_tier2("장학관 입사등록 서약서 동의서 제출 서류", k=8, region="경기도 평택시", batches=[ORSDOC])
        self.assertTrue(hits_pt)
        self.assertTrue(all(h["is_local"] and serve.region_matches("경기도 평택시", h.get("region", "")) for h in hits_pt))

        # 3) Same-name district isolation: 서울 강서구 vs 부산 강서구, 강원 고성군 vs 경남 고성군
        for q_reg, bad_prov in (("서울 강서구", "부산"), ("부산 강서구", "서울"), ("강원 고성군", "경상남도"), ("경남 고성군", "강원")):
            hits_r, _ = self.reg.search_tier2("제출 서류 증명서 동의서", k=10, region=q_reg, batches=[ORSDOC])
            for h in hits_r:
                self.assertTrue(serve.region_matches(q_reg, h.get("region", "")), (q_reg, h.get("region")))
                self.assertNotIn(bad_prov, str(h.get("region") or ""))

        # 4) Invalid metro+basic combo -> blocked completely
        hits_bad, meta_bad = self.reg.search_tier2("서약서 동의서 제출 서류", k=10, region="서울 해운대구", batches=[ORSDOC])
        self.assertEqual(hits_bad, [])
        self.assertTrue(meta_bad.get("invalid_region_combo"))

    def test_law_defs_vnext_enriched_term_lookup(self) -> None:
        hits, _ = self.reg.search_tier2("외국국적동포 용어 정의", k=8, batches=[LDEF])
        self.assertTrue(hits)
        self.assertTrue(any(h["fields"].get("term") == "외국국적동포" and h["fields"].get("sub_items") for h in hits), hits)

        hits_p, _ = self.reg.search_tier2("법령정보의 관리 법령정보 정의", k=8, batches=[LDEF])
        self.assertTrue(any(h["fields"].get("term") == "법령정보" and h["fields"].get("proviso") for h in hits_p), hits_p)


if __name__ == "__main__":
    unittest.main()
