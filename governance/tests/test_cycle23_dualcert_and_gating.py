"""Cycle 23 tests: 4 dual-certified batches (12th-15th canonical) + intent gating for large Tier 2 batches.

Zero external API calls ($0, Jev=0). Synthetic tests run on a clean clone; real-data checks skip
when runs/canonical/ is absent.
"""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from governance import canonical, serve  # noqa: E402

CANON = ROOT / "runs" / "canonical"
MANIFEST = ROOT / "data" / "governance" / "canonical_manifest.json"
NEW_BATCHES = ("gov24_minwon_std", "delegation_v2", "forms_fields", "admrul_defs_v2")


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


DELEG_ITEM = {
    "id": "DEL:LAW:000001:제7조@20230605#0", "row_id": "LAW:000001:제7조@20230605", "idx": 0,
    "schema": "delegation@0.3b", "src_batch": "x", "src_domain": "law", "law": "재외국민등록법", "art": "제7조",
    "kind": "법률", "to": "대통령령", "matter": "등본 교부 방법", "matter_type": "기타",
    "q": "재외국민등록부 등본의 교부는 대통령령으로 정하는 바에 따라 할 수 있다.", "guard": "G1_keep", "spans_ok": True,
}


class DualCertAdapterTests(unittest.TestCase):
    def _g2_manifest(self, td: Path, *, sha: str | None = None, status: str = "DUAL_CERTIFIED") -> Path:
        clean = td / "clean_delegation_v2_g1.jsonl"
        _write_jsonl(clean, [DELEG_ITEM])
        m = {
            "batches": [{
                "batch": "delegation_v2", "status": status,
                "clean_file": "/nonexistent/abs/clean_delegation_v2_g1.jsonl",
                "sha256": sha or _sha(clean), "clean_items": 1, "clean_rows": 1, "schema": "delegation@0.3b",
                "helium": {"n": 80, "H": 1, "L": 4, "h_pct": 1.25},
                "claude": {"n": 50, "H": 0, "L": 3, "h_pct": 0.0},
                "combined_unexposed": {"n": 130, "H": 1, "h_pct": 0.77, "wilson_95ci_pct": [0.14, 4.23]},
            }]
        }
        mp = td / "manifest_dual_certified.json"
        mp.write_text(json.dumps(m, ensure_ascii=False), encoding="utf-8")
        return mp

    def test_g2_list_manifest_verifies_sha_and_normalizes(self) -> None:
        with tempfile.TemporaryDirectory() as t:
            td = Path(t)
            mp = self._g2_manifest(td)
            synth, origin = canonical.prepare_dualcert_manifest(mp, "delegation_v2", td / "work")
            self.assertEqual(origin["original_items"], 1)
            self.assertEqual(origin["audit"]["sample_n"], 130)
            self.assertEqual(origin["audit"]["true_H"], 1)
            self.assertEqual(origin["audit"]["true_L"], 7)
            self.assertNotIn("/", origin["original_file"])
            self.assertNotIn("/" + "Users/", json.dumps(origin, ensure_ascii=False))
            sm = json.loads(synth.read_text(encoding="utf-8"))
            entry = sm["batches"]["delegation_v2"]
            self.assertTrue(entry["audit_result"]["gate_pass_le_5pct"])
            norm = [json.loads(x) for x in (synth.parent / entry["clean_file"]).read_text(encoding="utf-8").splitlines()]
            self.assertEqual(norm[0]["subject_id"], "LAW:000001:제7조@20230605")
            self.assertEqual(norm[0]["task"], "delegation")
            self.assertEqual(norm[0]["value"]["to_norm"], "대통령령")
            self.assertNotIn("q_value", norm[0]["value"])
            self.assertEqual(norm[0]["subject_name"], "재외국민등록법 제7조")

    def test_sha_mismatch_and_bad_status_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as t:
            td = Path(t)
            with self.assertRaises(RuntimeError):
                canonical.prepare_dualcert_manifest(self._g2_manifest(td, sha="0" * 64), "delegation_v2", td / "w1")
        with tempfile.TemporaryDirectory() as t:
            td = Path(t)
            with self.assertRaises(RuntimeError):
                canonical.prepare_dualcert_manifest(self._g2_manifest(td, status="HOLD"), "delegation_v2", td / "w2")

    def test_g3_dict_manifest_fraction_audit(self) -> None:
        with tempfile.TemporaryDirectory() as t:
            td = Path(t)
            item = {
                "id": "ADEF:ADMRUL:1:제2조@20250922#0", "row_id": "ADMRUL:1:제2조@20250922", "law": "어느 규정",
                "art": "제2조", "term": "법령", "meaning": "법률과 대통령령", "scope": "이 법 전체",
                "q_term": "x", "q": "1. \"법령\"이라 함은 법률과 대통령령을 말한다.", "spans_ok": True,
            }
            clean = td / "clean_admrul_defs_v2.jsonl"
            _write_jsonl(clean, [item])
            m = {"batches": {"admrul_defs_v2": {
                "status": "READY_FOR_CANONICAL", "file": "clean_admrul_defs_v2.jsonl", "items": 1,
                "H": "0/30", "L": 1, "wilson95": [0, 11.35], "gate_round": "R1:admrul_defs_v2",
                "bytes": clean.stat().st_size, "sha256": _sha(clean),
            }}}
            mp = td / "manifest_ready_g3.json"
            mp.write_text(json.dumps(m), encoding="utf-8")
            synth, origin = canonical.prepare_dualcert_manifest(mp, "admrul_defs_v2", td / "w")
            self.assertEqual(origin["audit"]["sample_n"], 30)
            self.assertEqual(origin["audit"]["true_H_rate"], 0.0)
            self.assertEqual(origin["audit"]["true_H_wilson95"], [0.0, 0.1135])
            norm = json.loads((synth.parent / "normalized_admrul_defs_v2.jsonl").read_text(encoding="utf-8"))
            self.assertEqual(norm["task"], "law_defs")
            self.assertEqual(norm["value"], {"term": "법령", "meaning": "법률과 대통령령", "scope": "이 법 전체"})

    def test_category_map_covers_four_batches(self) -> None:
        self.assertTrue(set(NEW_BATCHES) <= set(canonical.DUALCERT_CATEGORY))
        self.assertTrue(set(NEW_BATCHES) <= set(serve.GATED_TIER2_BATCHES))
        for b in NEW_BATCHES:
            self.assertEqual(canonical.DUALCERT_CATEGORY[b], serve.GATED_TIER2_BATCHES[b])


class IntentGatingTests(unittest.TestCase):
    def test_gated_intents(self) -> None:
        self.assertEqual(serve._gated_query_intents("주민등록등본 공동이용 구비서류"), set())
        self.assertEqual(serve._gated_query_intents("과태료 부과기준"), set())
        self.assertIn("delegation", serve._gated_query_intents("재외국민등록법 대통령령으로 위임한 사항"))
        self.assertIn("forms_fields", serve._gated_query_intents("의료급여증 신청서에 기재할 항목"))
        self.assertIn("law_defs", serve._gated_query_intents("업무관리시스템 용어 정의"))
        self.assertIn("minwon_std", serve._gated_query_intents("국민내일배움카드 신청방법"))

    def test_gated_keywords_do_not_shift_existing_intents(self) -> None:
        for kws in serve.GATED_TIER2_INTENT_KEYWORDS.values():
            for kw in kws:
                self.assertNotIn(kw, {k for v in serve.TIER2_INTENT_KEYWORDS.values() for k in v})

    def test_off_intent_query_skips_gated_batch(self) -> None:
        with tempfile.TemporaryDirectory() as t:
            root = Path(t) / "canonical"
            bdir = root / "delegation_v2"
            view = [{
                "tag_id": "D1", "identity": "delegation::LAW:000001/제7조/제2항::S1.대통령령", "line": "TAG",
                "category": "delegation", "fields": {"to": "대통령령", "matter": "등본 교부 방법"},
                "cite": "재외국민등록부 등본의 교부는 대통령령으로 정하는 바에 따라 할 수 있다.",
                "source": "재외국민등록법 제7조", "value": "ok", "cite_check": "sufficient", "mech": "pass",
                "unit_key": "LAW:000001/제7조/제2항", "state": "checked", "certified": False,
            }]
            ledger = [{
                "eid": "e1", "kind": "law_article", "unit_key": "LAW:000001/제7조/제2항", "doc": "LAW:000001",
                "law_name": "재외국민등록법", "law_level": "법률", "article": "제7조", "unit": "제2항",
                "text": "재외국민등록부 등본의 교부는 대통령령으로 정하는 바에 따라 할 수 있다.",
            }]
            _write_jsonl(bdir / "view.jsonl", view)
            _write_jsonl(bdir / "ledger.jsonl", ledger)
            reg = serve.CanonicalBatchRegistry(canonical_root=root)
            try:
                hits, meta = reg.search_tier2("재외국민등록부 등본 교부")
                self.assertEqual(hits, [])
                self.assertIn("delegation_v2", meta["gated_off_batches"])
                hits2, meta2 = reg.search_tier2("재외국민등록부 등본 교부 위임")
                self.assertEqual([h["batch"] for h in hits2], ["delegation_v2"])
                self.assertEqual(meta2["gated_off_batches"], [])
                hits3, _ = reg.search_tier2("재외국민등록부 등본 교부", batches=["delegation_v2"])
                self.assertEqual(len(hits3), 1)
            finally:
                reg.close()


def _real_ready() -> bool:
    return all((CANON / b / "versions" / "ACTIVE").is_file() for b in NEW_BATCHES)


@unittest.skipUnless(_real_ready(), "runs/canonical 4대 이중 인증 정본 없음(클린 클론)")
class RealCanonical15Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.reg = serve.CanonicalBatchRegistry(canonical_root=CANON, manifest_path=MANIFEST)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.reg.close()

    def test_full_mode_15(self) -> None:
        st = self.reg.status()
        self.assertEqual(st["mode"], "full")
        self.assertGreaterEqual(st["loaded_count"], 15)

    def test_manifest_counts_and_no_personal_paths(self) -> None:
        raw = MANIFEST.read_text(encoding="utf-8")
        self.assertNotIn("/" + "Users/", raw)
        m = json.loads(raw)["batches"]
        expect = {"gov24_minwon_std": 8608, "delegation_v2": 68235, "forms_fields": 59864, "admrul_defs_v2": 27366}
        for b, n in expect.items():
            self.assertEqual(m[b]["build_stats"]["tags"], n)
            self.assertEqual(m[b]["build_stats"]["view_states"], {"checked": n})
            self.assertLessEqual(m[b]["audit_summary"]["harmful_rate"], 0.05)
        self.assertEqual(sum(expect.values()), 164073)

    def test_minwon_std_region_isolation(self) -> None:
        hits, meta = self.reg.search_tier2("장학금 신청방법", k=10, batches=["gov24_minwon_std"])
        self.assertTrue(meta["local_isolated"])
        self.assertTrue(all(not h["is_local"] for h in hits))
        hits_r, _ = self.reg.search_tier2("장학금 신청방법", k=10, region="울산", batches=["gov24_minwon_std"])
        for h in hits_r:
            if h["is_local"]:
                self.assertTrue(serve.region_matches("울산", h.get("region")), h)

    def test_off_intent_queries_do_not_touch_large_batches(self) -> None:
        for q in ("주민등록표 등본 공동이용 구비서류", "영업정지 과태료 감경"):
            hits, meta = self.reg.search_tier2(q, k=6)
            self.assertFalse({h["batch"] for h in hits} & set(NEW_BATCHES), q)
            self.assertTrue(set(NEW_BATCHES) <= set(meta["gated_off_batches"]), q)

    def test_on_intent_queries_reach_each_batch(self) -> None:
        cases = {
            "delegation_v2": "재외국민등록부 등본 교부 대통령령으로 위임",
            "forms_fields": "의료급여증 신청서 기재 항목",
            "admrul_defs_v2": "업무관리시스템 용어 정의",
            "gov24_minwon_std": "국민내일배움카드 신청방법",
        }
        for b, q in cases.items():
            t0 = time.perf_counter()
            hits, _ = self.reg.search_tier2(q, k=6)
            self.assertLess((time.perf_counter() - t0) * 1000, 2000, q)
            self.assertIn(b, {h["batch"] for h in hits}, q)


if __name__ == "__main__":
    unittest.main()
