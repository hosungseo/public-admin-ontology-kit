"""Cycle 25 tests: lane G-4 dual-certified 4 batches (16th-19th canonical) + gating + wiki_vault.

Zero external API calls ($0, Jev=0). Synthetic tests run on a clean clone; real-data checks skip
when runs/canonical/ lacks the Cycle 25 batches.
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

from governance import canonical, serve, wiki_vault as wv  # noqa: E402

CANON = ROOT / "runs" / "canonical"
MANIFEST = ROOT / "data" / "governance" / "canonical_manifest.json"
C23_BATCHES = ("gov24_minwon_std", "delegation_v2", "forms_fields", "admrul_defs_v2")
C25_BATCHES = ("law_defs_pure_art2", "ministry_permits_citizen_g2", "minwon_std", "admrul_deleg_g4")
ALL_GATED = C23_BATCHES + C25_BATCHES


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class G4DualCertAdapterTests(unittest.TestCase):
    def _g4_manifest(
        self,
        td: Path,
        *,
        batch: str = "law_defs_pure_art2",
        item: dict | None = None,
        status: str = "DUAL_CERTIFIED_READY",
        sha: str | None = None,
        combined_n: int = 100,
        combined_h: int = 0,
        g3_n: int = 60,
        g3_l: int = 2,
        g4_n: int = 40,
        g4_l: int = 8,
    ) -> Path:
        sample = item or {
            "id": "LDEF:LAW:012989:제2조@20200221#0",
            "row_id": "LAW:012989:제2조@20200221",
            "idx": 0,
            "schema": "law-defs@0.2-cq1",
            "src_batch": "solar_lane/hold/law_defs",
            "src_domain": "law",
            "law": "시험법",
            "art": "제2조",
            "article_title": "정의",
            "term": "시험용어",
            "meaning": "시험에 쓰는 용어",
            "ref": "",
            "scope": "이 법 전체",
            "q_term": "x",
            "q": '1. "시험용어"란 시험에 쓰는 용어를 말한다.',
            "guard_g3r2": "PURE_ART2_KEEP",
            "spans_ok": True,
        }
        clean = td / f"clean_{batch}.jsonl"
        _write_jsonl(clean, [sample])
        m = {
            "schema_version": "g4-dual-cert-v1",
            "dual_certified_batches": [{
                "batch": batch,
                "status": status,
                "path": str(clean),
                "file": clean.name,
                "bytes": clean.stat().st_size,
                "sha256": sha or _sha(clean),
                "items": 1,
                "rows": 1,
                "g3_claude": {"round": "R2", "n": g3_n, "H": 0, "L": g3_l, "H_pct": 0.0},
                "g4_helium_rounds": [{"round": "R1", "n": g4_n, "H": combined_h, "L": g4_l, "H_pct": 0.0}],
                "combined": {"n": combined_n, "H": combined_h, "H_pct": round(combined_h * 100 / combined_n, 2), "wilson95": [0.0, 3.7]},
            }],
        }
        mp = td / "manifest_dual_certified_g4.json"
        mp.write_text(json.dumps(m, ensure_ascii=False), encoding="utf-8")
        return mp

    def test_g4_combined_manifest_and_meta_stripping(self) -> None:
        with tempfile.TemporaryDirectory() as t:
            td = Path(t)
            mp = self._g4_manifest(td)
            synth, origin = canonical.prepare_dualcert_manifest(mp, "law_defs_pure_art2", td / "work")
            self.assertEqual(origin["audit"]["sample_n"], 100)
            self.assertEqual(origin["audit"]["true_H"], 0)
            self.assertEqual(origin["audit"]["true_L"], 10)
            self.assertEqual(origin["audit"]["true_H_wilson95"], [0.0, 0.037])
            self.assertNotIn("/", origin["original_file"])
            self.assertNotIn("/" + "Users/", json.dumps(origin, ensure_ascii=False))
            norm = json.loads((synth.parent / "normalized_law_defs_pure_art2.jsonl").read_text(encoding="utf-8"))
            self.assertEqual(norm["task"], "law_defs")
            self.assertEqual(norm["value"], {"term": "시험용어", "meaning": "시험에 쓰는 용어", "scope": "이 법 전체"})
            self.assertNotIn("guard_g3r2", norm["value"])
            self.assertNotIn("article_title", norm["value"])

    def test_g4_standalone_final_round_l_count(self) -> None:
        with tempfile.TemporaryDirectory() as t:
            td = Path(t)
            item = {
                "id": "MPR:LAW:000001:제2조@20230605#0",
                "row_id": "LAW:000001:제2조@20230605",
                "law": "재외국민등록법",
                "art": "제2조",
                "kind": "등록",
                "duty_holder": "국민",
                "what": "등록",
                "target": "국민·기업",
                "q": "등록하여야 한다.",
                "guard_g4": "G4_CITIZEN_PRECISION_KEEP",
                "guard_g4_r2": "G4_UI8_ACTIVE_PRED_OK",
                "spans_ok": True,
            }
            mp = self._g4_manifest(
                td,
                batch="ministry_permits_citizen_g2",
                item=item,
                combined_n=50,
                combined_h=0,
                g3_n=60,
                g3_l=15,
                g4_n=50,
                g4_l=4,
            )
            synth, origin = canonical.prepare_dualcert_manifest(mp, "ministry_permits_citizen_g2", td / "work")
            self.assertEqual(origin["audit"]["sample_n"], 50)
            self.assertEqual(origin["audit"]["true_L"], 4)
            norm = json.loads((synth.parent / "normalized_ministry_permits_citizen_g2.jsonl").read_text(encoding="utf-8"))
            self.assertEqual(norm["task"], "ministry_permits")
            self.assertNotIn("guard_g4", norm["value"])
            self.assertNotIn("guard_g4_r2", norm["value"])

    def test_g4_sha_mismatch_and_hold_status_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as t:
            td = Path(t)
            with self.assertRaises(RuntimeError):
                canonical.prepare_dualcert_manifest(self._g4_manifest(td, sha="f" * 64), "law_defs_pure_art2", td / "w1")
        with tempfile.TemporaryDirectory() as t:
            td = Path(t)
            with self.assertRaises(RuntimeError):
                canonical.prepare_dualcert_manifest(
                    self._g4_manifest(td, status="HOLD_NEEDS_VNEXT_RETAG"),
                    "law_defs_pure_art2",
                    td / "w2",
                )

    def test_inq_row_skipped_from_full_article_unit(self) -> None:
        with tempfile.TemporaryDirectory() as t:
            td = Path(t)
            item = {
                "id": "MWS:INQ:13100000026#0",
                "row_id": "INQ:13100000026",
                "law": "토지(임야)대장 등본 발급(열람)",
                "kind": "처리기간",
                "value": "즉시",
                "condition": "",
                "q": "처리기간 즉시",
                "guard_g2": "G2_keep",
                "spans_ok": True,
            }
            raw_row = {
                "id": "INQ:13100000026",
                "law": "토지(임야)대장 등본 발급(열람)",
                "kind": "정부24 민원안내",
                "art": "13100000026",
                "title": "",
                "text": "서비스 개요 처리기간 즉시",
            }
            mp = self._g4_manifest(td, batch="minwon_std", item=item)
            rows_p = td / "inq_rows.jsonl"
            _write_jsonl(rows_p, [raw_row])
            synth, _ = canonical.prepare_dualcert_manifest(mp, "minwon_std", td / "dual")
            stats, _ = canonical.build_manifest_batch(synth, "minwon_std", [rows_p], td / "build", filter_mode="mech_pass_cite_ok")
            self.assertEqual(stats["bound_full_article_units"], 0)
            self.assertEqual(stats["ledger_units"], 1)
            self.assertEqual(stats["view_states"], {"checked": 1})


class Cycle25GatingAndWikiTests(unittest.TestCase):
    def test_maps_cover_all_8_gated_batches(self) -> None:
        self.assertTrue(set(ALL_GATED) <= set(canonical.DUALCERT_CATEGORY))
        self.assertTrue(set(ALL_GATED) <= set(serve.GATED_TIER2_BATCHES))
        for b in ALL_GATED:
            self.assertEqual(canonical.DUALCERT_CATEGORY[b], serve.GATED_TIER2_BATCHES[b])

    def test_no_false_substring_triggers_for_permits(self) -> None:
        self.assertEqual(serve._gated_query_intents("주민등록표 등본 공동이용 구비서류"), set())
        self.assertEqual(serve._gated_query_intents("영업정지 과태료 감경"), set())
        self.assertEqual(serve._gated_query_intents("수수료가 무료인가"), {"minwon_std"})
        self.assertIn("ministry_permits", serve._gated_query_intents("재외국민 등록 요건 인허가"))
        self.assertIn("minwon_std", serve._gated_query_intents("민원 신청기준 확인"))
        self.assertIn("delegation", serve._gated_query_intents("행정규칙 하위위임 사항"))
        self.assertIn("law_defs", serve._gated_query_intents("법령 용어정의"))

    def test_wiki_vault_renders_new_categories(self) -> None:
        with tempfile.TemporaryDirectory() as t:
            gov = Path(t) / "gov"
            _write_jsonl(gov / "ledger.jsonl", [{
                "kind": "law_article", "unit_key": "LAW:000001/제2조/본문", "law_name": "테스트법",
                "article": "제2조", "title": "정의", "unit": "본문", "text": "테스트",
            }])
            _write_jsonl(gov / "view.jsonl", [
                {"tag_id": "L1", "identity": "law_defs::a", "category": "law_defs", "state": "checked",
                 "unit_key": "LAW:000001/제2조/제1호", "fields": {"term": "테스트", "meaning": "예시"}, "cite": "테스트란 예시"},
                {"tag_id": "P1", "identity": "ministry_permits::b", "category": "ministry_permits", "state": "checked",
                 "unit_key": "LAW:000001/제3조/본문", "fields": {"kind": "등록", "duty_holder": "국민"}, "cite": "등록하여야 한다"},
            ])
            corpus = wv.CanonicalCorpus(governance_dir=gov)
            out = Path(t) / "vault"
            wv.export_law_vault(out, corpus, laws=["테스트법"])
            note = (out / "법령" / "테스트법.md").read_text(encoding="utf-8")
            self.assertIn("### 정의 (`law_defs`, 1건)", note)
            self.assertIn("### 인허가·등록·승인 요건 (`ministry_permits`, 1건)", note)
            ver = wv.verify_vault(out)
            self.assertEqual(ver["broken_links"], [])
            self.assertEqual(ver["abs_paths"], [])


def _real_ready() -> bool:
    return all((CANON / b / "versions" / "ACTIVE").is_file() for b in ALL_GATED)


@unittest.skipUnless(_real_ready(), "runs/canonical 19대 정본 없음(클린 클론)")
class RealCanonical19Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.reg = serve.CanonicalBatchRegistry(canonical_root=CANON, manifest_path=MANIFEST)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.reg.close()

    def test_full_mode_19(self) -> None:
        st = self.reg.status()
        self.assertEqual(st["mode"], "full")
        self.assertGreaterEqual(st["loaded_count"], 19)

    def test_manifest_19_counts_and_hygiene(self) -> None:
        raw = MANIFEST.read_text(encoding="utf-8")
        self.assertNotIn("/" + "Users/", raw)
        m = json.loads(raw)["batches"]
        self.assertGreaterEqual(len(m), 19)
        expect = {
            "law_defs_pure_art2": 11349,
            "ministry_permits_citizen_g2": 8918,
            "minwon_std": 1961,
            "admrul_deleg_g4": 1533,
        }
        for b, n in expect.items():
            self.assertEqual(m[b]["build_stats"]["tags"], n)
            self.assertEqual(m[b]["build_stats"]["view_states"], {"checked": n})
            self.assertEqual(m[b]["build_stats"]["real_spans_fail"], 0)
            self.assertEqual(m[b]["build_stats"]["schema_fail_count"], 0)
            self.assertLessEqual(m[b]["audit_summary"]["harmful_rate"], 0.05)
        self.assertGreaterEqual(sum(expect.values()), 19782)
        total_tags = sum(v["build_stats"]["tags"] for v in m.values() if v.get("kind") == "tags")
        self.assertGreaterEqual(total_tags, 305326)

    def test_minwon_std_is_national_only(self) -> None:
        hits, meta = self.reg.search_tier2("토지대장 등본 처리기간", k=10, batches=["minwon_std"])
        self.assertTrue(meta["local_isolated"])
        self.assertTrue(hits)
        self.assertTrue(all(not h["is_local"] for h in hits))

    def test_off_intent_skips_all_8_gated_batches(self) -> None:
        for q in ("주민등록표 등본 공동이용 구비서류", "영업정지 과태료 감경"):
            hits, meta = self.reg.search_tier2(q, k=6)
            self.assertFalse({h["batch"] for h in hits} & set(ALL_GATED), q)
            self.assertTrue(set(ALL_GATED) <= set(meta["gated_off_batches"]), q)
        _, meta_fee = self.reg.search_tier2("수수료가 무료인가", k=6)
        self.assertIn("ministry_permits_citizen_g2", meta_fee["gated_off_batches"])

    def test_on_intent_reaches_all_4_new_batches(self) -> None:
        cases = {
            "law_defs_pure_art2": "해양수산정보 용어 정의",
            "ministry_permits_citizen_g2": "재외국민 등록 요건 인허가",
            "minwon_std": "토지대장 등본 발급 처리기간 수수료 신청방법",
            "admrul_deleg_g4": "선거관리위원회 공무원증 규정 시행 세부사항 위임",
        }
        for b, q in cases.items():
            t0 = time.perf_counter()
            hits, _ = self.reg.search_tier2(q, k=8)
            self.assertLess((time.perf_counter() - t0) * 1000, 2000, q)
            self.assertIn(b, {h["batch"] for h in hits}, q)

    def test_real_wiki_vault_exports_new_batches(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            corpus = wv.CanonicalCorpus(canonical_root=CANON, governance_dir=ROOT / "data" / "governance", manifest=MANIFEST)
            try:
                res = wv.export_law_vault(td, corpus, laws=["재외국민등록법", "해양수산정보의 수집ㆍ관리 및 공동이용에 관한 규칙"])
                ver = wv.verify_vault(td)
            finally:
                corpus.close()
            self.assertEqual(res["laws"], 2)
            self.assertEqual(ver["broken_links"], [])
            self.assertEqual(ver["abs_paths"], [])
            self.assertEqual(ver["pii"], [])
            self.assertEqual(ver["interp_isolation_violations"], [])
            n1 = (Path(td) / "법령" / "재외국민등록법.md").read_text(encoding="utf-8")
            n2 = (Path(td) / "법령" / "해양수산정보의 수집ㆍ관리 및 공동이용에 관한 규칙.md").read_text(encoding="utf-8")
            self.assertIn("인허가·등록·승인 요건 (`ministry_permits`", n1)
            self.assertIn("정의 (`law_defs`", n2)


if __name__ == "__main__":
    unittest.main()
