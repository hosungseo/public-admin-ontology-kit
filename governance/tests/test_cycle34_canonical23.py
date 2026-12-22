"""Cycle 34 tests: 23-canonical registry — ordin_deadline_v11 (22nd, Tier 2 local) & cgm_holding_v20 (23rd, Tier 3 interp).

External API cost: $0, Jev=0. Clean-clone portable (real-data checks skip without runs/canonical/).
"""

from __future__ import annotations

import json
import sqlite3
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from governance import serve  # noqa: E402

CANON = ROOT / "runs" / "canonical"
MANIFEST = ROOT / "data" / "governance" / "canonical_manifest.json"
NEW_BATCHES = ("ordin_deadline_v11", "cgm_holding_v20")


def _ready() -> bool:
    return all((CANON / b / "versions" / "ACTIVE").is_file() for b in NEW_BATCHES)


class Cycle34WiringUnitTests(unittest.TestCase):
    def test_gating_local_only_and_cgm_badge(self) -> None:
        self.assertIn("ordin_deadline_v11", serve.LOCAL_ONLY_BATCHES)
        self.assertEqual(serve.GATED_TIER2_BATCHES.get("ordin_deadline_v11"), "deadline_fee_appeal_v11")
        self.assertIn("deadline_fee_appeal_v11", serve.GATED_TIER2_INTENT_KEYWORDS)
        self.assertEqual(
            serve.interp_authority_badge("ministry_cgm", [{"holding": "부정"}]),
            ("[부처1차해석 Negative]", "Negative"),
        )
        self.assertEqual(
            serve.interp_authority_badge("ministry_cgm", [{"holding": "조건부"}]),
            ("[부처1차해석 Conditional]", "Conditional"),
        )
        self.assertEqual(
            serve.interp_authority_badge("moleg_expc", [{"holding": "긍정"}]),
            ("[법제처해석 Positive]", "Positive"),
        )


@unittest.skipUnless(_ready(), "runs/canonical 23대 정본 없음(클린 클론)")
class RealCanonical23Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.reg = serve.CanonicalBatchRegistry(canonical_root=CANON, manifest_path=MANIFEST)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.reg.close()

    def test_loaded_count_at_least_23_and_manifest_hygiene(self) -> None:
        st = self.reg.status()
        self.assertEqual(st["mode"], "full")
        self.assertGreaterEqual(st["loaded_count"], 23)
        raw = MANIFEST.read_text(encoding="utf-8")
        self.assertNotIn("/" + "Users/", raw)
        m = json.loads(raw)["batches"]
        self.assertGreaterEqual(len(m), 23)

        od = m["ordin_deadline_v11"]
        self.assertEqual(od["kind"], "tags")
        self.assertEqual(od["build_stats"]["tags"], 33081)
        self.assertEqual(od["build_stats"]["view_states"], {"checked": 33081})
        self.assertEqual(od["build_stats"]["real_spans_fail"], 0)
        self.assertEqual(od["build_stats"]["schema_fail_count"], 0)
        self.assertEqual(od["build_stats"]["unique_orgs"], 264)
        self.assertEqual(od["build_stats"]["scope_distribution"], {"local": 33081})
        self.assertLessEqual(od["audit_summary"]["wrong_H"], 2)
        self.assertLessEqual(od["audit_summary"]["harmful_rate"], 0.05)

        cgm = m["cgm_holding_v20"]
        self.assertEqual(cgm["kind"], "interp")
        self.assertGreaterEqual(cgm["build_stats"]["interp_docs"], 26796)
        self.assertGreaterEqual(cgm["build_stats"]["interp_holdings"], 27228)
        self.assertGreaterEqual(cgm["build_stats"]["unique_doc_keys"], 26796)
        self.assertEqual(cgm["audit_summary"]["target_agencies"], 37)
        self.assertLessEqual(cgm["audit_summary"]["wrong_H"], 1)
        self.assertGreaterEqual(cgm["audit_summary"]["sample_items"], 80)
        self.assertLessEqual(cgm["audit_summary"]["wilson95"][1], 0.05)
        self.assertTrue(cgm["build_stats"]["all_official_interp_non_normative"])
        self.assertTrue(cgm["build_stats"]["normative_view_untouched"])
        self.assertEqual(cgm["runtime_check"]["interp_rows_in_normative_view"], 0)
        self.assertEqual(cgm["runtime_check"]["interp_rows_in_normative_ledger"], 0)
        self.assertLessEqual(cgm["audit_summary"]["harmful_rate"], 0.05)

        total_tags = sum(v["build_stats"]["tags"] for v in m.values() if v.get("kind") == "tags")
        self.assertGreaterEqual(total_tags, 423669)

    def test_ordin_deadline_gating_and_homonymous_isolation(self) -> None:
        # 1) No region -> completely skipped
        hits_nr, meta_nr = self.reg.search_tier2("결산보고서 제출 기한 처리기간 수수료", k=8)
        self.assertFalse({h["batch"] for h in hits_nr} & {"ordin_deadline_v11"})
        self.assertIn("ordin_deadline_v11", meta_nr["skipped_local_batches"])

        # 2) Off-intent even with valid region -> gated off
        hits_oi, meta_oi = self.reg.search_tier2("착한가격업소 용어 정의", k=8, region="서울 강서구")
        self.assertFalse({h["batch"] for h in hits_oi} & {"ordin_deadline_v11"})
        self.assertIn("ordin_deadline_v11", meta_oi["gated_off_batches"])

        # 3) Invalid metro+basic combo -> local batch blocked fail-closed (no local leaks)
        hits_bad, meta_bad = self.reg.search_tier2("처리기간 수수료", k=8, region="경북 태백시")
        self.assertTrue(meta_bad.get("invalid_region_combo"))
        self.assertIn("ordin_deadline_v11", meta_bad["skipped_local_batches"])
        self.assertFalse({h["batch"] for h in hits_bad} & {"ordin_deadline_v11"})
        self.assertTrue(all(not h["is_local"] for h in hits_bad))
        hits_bad_only, _ = self.reg.search_tier2("처리기간 수수료", k=8, region="경북 태백시", batches=["ordin_deadline_v11"])
        self.assertEqual(hits_bad_only, [])

        # 4) Homonymous districts strictly isolated
        for reg_in, must_have, must_not in (
            ("서울 강서구", "서울특별시 강서구", "부산"),
            ("부산 강서구", "부산광역시 강서구", "서울"),
            ("강원 고성군", "강원특별자치도 고성군", "경상남도"),
            ("경남 고성군", "경상남도 고성군", "강원"),
        ):
            hits, meta = self.reg.search_tier2("처리기간 이내 수수료", k=8, region=reg_in, batches=["ordin_deadline_v11"])
            self.assertFalse(meta["local_isolated"])
            self.assertTrue(hits, reg_in)
            self.assertTrue(any(must_have in h.get("region", "") for h in hits), (reg_in, hits))
            for h in hits:
                self.assertTrue(h["is_local"])
                self.assertNotIn(must_not, h.get("region", ""), h)
                self.assertTrue(serve.region_matches(reg_in, h.get("region", "")), h)

    def test_cgm_tier3_isolation_badge_and_expc_priority(self) -> None:
        cgm_hits = self.reg.search_tier3("비공개 정보 식품 표시", k=5, batches=["cgm_holding_v20"])
        self.assertTrue(cgm_hits)
        for h in cgm_hits:
            self.assertEqual(h["tier"], 3)
            self.assertEqual(h["authority_tier"], "ministry_cgm")
            self.assertTrue(h["non_normative"])
            self.assertFalse(h["overwrites_normative"])
            self.assertEqual(h["interp_layer"], "interp")
            self.assertRegex(h["authority_badge"], r"^\[부처1차해석 (Positive|Negative|Conditional|Guidance)(/[A-Za-z]+)*\]$")

        # Combined Tier 3 query: EXPC (rank=2) must precede CGM (rank=1)
        both = self.reg.search_tier3("신청 허가 요건", k=10)
        ranks = [int(h.get("authority_rank", 0)) for h in both]
        self.assertEqual(ranks, sorted(ranks, reverse=True), ranks)

        # Verify zero normative pollution in cgm_holding_v20 index.db
        ver = (CANON / "cgm_holding_v20" / "versions" / "ACTIVE").read_text(encoding="utf-8").strip()
        con = sqlite3.connect(f"{(CANON / 'cgm_holding_v20' / 'versions' / ver / 'index.db').resolve().as_uri()}?mode=ro", uri=True)
        try:
            leak = con.execute(
                "SELECT COUNT(*) FROM view_docs WHERE unit_key LIKE 'CGM:%' OR identity LIKE '%CGM:%'"
            ).fetchone()[0]
            self.assertEqual(leak, 0)
        finally:
            con.close()


if __name__ == "__main__":
    unittest.main()
