"""Cycle 27 tests: lane G-7 municipal ordinance/rule definitions (20th-21st canonical, 85,262 items).

Covers G-7 final_batches adapter, ORDRULE->ORDIN ledger normalization, parent statute ref graph edges,
and zero-tolerance regional isolation (homonymous districts + missing region + law_defs intent gating).
External API cost: $0, Jev=0. Clean-clone portable (real-data checks skip without runs/canonical/).
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from governance import canonical, citation_guard as cg, graph, serve  # noqa: E402

CANON = ROOT / "runs" / "canonical"
MANIFEST = ROOT / "data" / "governance" / "canonical_manifest.json"
C27_BATCHES = ("ordin_defs_g4_final", "ordin_rules_defs_g2")
ALL_GATED_10 = (
    "gov24_minwon_std",
    "delegation_v2",
    "forms_fields",
    "admrul_defs_v2",
    "law_defs_pure_art2",
    "ministry_permits_citizen_g2",
    "minwon_std",
    "admrul_deleg_g4",
    "ordin_defs_g4_final",
    "ordin_rules_defs_g2",
)


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class G7ManifestAndLedgerTests(unittest.TestCase):
    def _g7_manifest(
        self,
        td: Path,
        *,
        status: str = "FINAL_DUAL_CERTIFIED_V31_READY",
        sha_override: str | None = None,
    ) -> Path:
        ord_item = {
            "id": "ORDDEF:ORDIN:2101761:제2조@20251231#0",
            "row_id": "ORDIN:2101761:제2조@20251231",
            "idx": 0,
            "schema": "law-defs@0.2-cq1",
            "src_batch": "solar-mini/hold/ordin_defs",
            "src_domain": "ordin",
            "law": "서울특별시 강서구 착한가격업소 지원 조례",
            "org": "서울특별시 강서구",
            "ordin_id": "2101761",
            "eff_date": "20251231",
            "kind": "조례",
            "art": "제2조",
            "article_title": "정의",
            "term": "착한가격업소",
            "meaning": "소상공인기본법상 소상공인 업소 중 지정된 업소",
            "ref": "「소상공인기본법」 제2조",
            "scope": "이 법 전체",
            "q_term": "x",
            "q_ref": "「소상공인기본법」 제2조",
            "q": '1. "착한가격업소"란 「소상공인기본법」 제2조에 따른 소상공인 업소 중 지정된 업소를 말한다.',
            "spans_ok": True,
        }
        rule_item = {
            "id": "ORDEF:ORDRULE:1013908:제2조@20120507#0",
            "row_id": "ORDRULE:1013908:제2조@20120507",
            "idx": 0,
            "schema": "law-defs@0.2-cq1",
            "src_batch": "solar_lane/hold/ordin_rules_defs",
            "src_domain": "ordin_rules",
            "law": "서울특별시 중구 가축사육제한에 관한 조례 시행규칙",
            "art": "제2조",
            "article_title": "애완 및 방법용 가축",
            "term": "애완가축",
            "meaning": "영리를 목적으로 사육하지 않는 개",
            "ref": "소득세법시행령 제185조제1항",
            "scope": "이 법 전체",
            "q_term": "x",
            "q": '“애완가축”이란 영리를 목적으로 사육하지 않는 개를 말한다.',
            "spans_ok": True,
        }
        p_ord = td / "clean_ordin_defs_g4_final.jsonl"
        p_rule = td / "clean_ordin_rules_defs_g2.jsonl"
        _write_jsonl(p_ord, [ord_item])
        _write_jsonl(p_rule, [rule_item])
        m = {
            "schema_version": "g7-ordin-defs-85k-final-v3.1",
            "final_batches": [
                {
                    "name": "ordin_defs_g4_final",
                    "status": status,
                    "path": str(p_ord),
                    "file": p_ord.name,
                    "bytes": p_ord.stat().st_size,
                    "sha256": sha_override or _sha(p_ord),
                    "items": 1,
                    "rows": 1,
                    "schema": "law-defs@0.2-cq1",
                    "audits": {
                        "inherited_claude_g5_on_g2": {"n": 60, "OK": 53, "L": 6, "H": 1, "H_pct": 1.67},
                        "inherited_helium_g6_on_g3": {"n": 60, "OK": 48, "L": 12, "H": 0, "H_pct": 0.0},
                        "inherited_combined_conservative": {
                            "n": 120,
                            "H": 1,
                            "H_pct": 0.83,
                            "wilson95_pct": [0.15, 4.57],
                        },
                        "helium_g7_restored_ref_unexposed_50": {
                            "n": 50,
                            "OK": 48,
                            "L": 2,
                            "H": 0,
                            "H_pct": 0.0,
                            "wilson95_pct": [0.0, 7.14],
                        },
                    },
                },
                {
                    "name": "ordin_rules_defs_g2",
                    "status": "DUAL_CERTIFIED_READY",
                    "path": str(p_rule),
                    "file": p_rule.name,
                    "bytes": p_rule.stat().st_size,
                    "sha256": _sha(p_rule),
                    "items": 1,
                    "rows": 1,
                    "schema": "law-defs@0.2-cq1",
                    "audits": {
                        "helium_g4_R2": {"n": 50, "OK": 44, "L": 6, "H": 0, "H_pct": 0.0},
                        "claude_g5": {"n": 50, "OK": 47, "L": 3, "H": 0, "H_pct": 0.0},
                    },
                    "combined": {"n": 100, "H": 0, "H_pct": 0.0, "wilson95_pct": [0.0, 3.7]},
                },
            ],
        }
        mp = td / "manifest_ordin_defs_85k_final.json"
        mp.write_text(json.dumps(m, ensure_ascii=False), encoding="utf-8")
        return mp

    def test_g7_final_batches_adapter_and_meta_stripping(self) -> None:
        with tempfile.TemporaryDirectory() as t:
            td = Path(t)
            mp = self._g7_manifest(td)
            synth1, origin1 = canonical.prepare_dualcert_manifest(mp, "ordin_defs_g4_final", td / "w1")
            self.assertEqual(origin1["audit"]["sample_n"], 120)
            self.assertEqual(origin1["audit"]["true_H"], 1)
            self.assertEqual(origin1["audit"]["true_L"], 18)
            self.assertEqual(origin1["audit"]["true_H_wilson95"], [0.0015, 0.0457])
            self.assertIn("helium_g7_restored_ref_unexposed_50", origin1["audit"]["per_model"])
            self.assertNotIn("/" + "Users/", json.dumps(origin1, ensure_ascii=False))
            norm1 = json.loads((synth1.parent / "normalized_ordin_defs_g4_final.jsonl").read_text(encoding="utf-8"))
            self.assertEqual(norm1["task"], "law_defs")
            self.assertEqual(norm1["org"], "서울특별시 강서구")
            for k in ("org", "ordin_id", "eff_date", "kind", "article_title", "q_ref"):
                self.assertNotIn(k, norm1["value"])
            self.assertEqual(norm1["value"]["ref"], "「소상공인기본법」 제2조")

            synth2, origin2 = canonical.prepare_dualcert_manifest(mp, "ordin_rules_defs_g2", td / "w2")
            self.assertEqual(origin2["audit"]["sample_n"], 100)
            self.assertEqual(origin2["audit"]["true_H"], 0)
            self.assertEqual(origin2["audit"]["true_L"], 9)
            norm2 = json.loads((synth2.parent / "normalized_ordin_rules_defs_g2.jsonl").read_text(encoding="utf-8"))
            self.assertEqual(norm2["task"], "law_defs")
            self.assertEqual(norm2["subject_id"], "ORDRULE:1013908:제2조@20120507")

    def test_g7_sha_mismatch_and_bad_status_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as t:
            td = Path(t)
            with self.assertRaises(RuntimeError):
                canonical.prepare_dualcert_manifest(self._g7_manifest(td, sha_override="0" * 64), "ordin_defs_g4_final", td / "w1")
        with tempfile.TemporaryDirectory() as t:
            td = Path(t)
            with self.assertRaises(RuntimeError):
                canonical.prepare_dualcert_manifest(self._g7_manifest(td, status="HOLD"), "ordin_defs_g4_final", td / "w2")

    def test_ordrule_ledger_normalization_preserves_org_and_law_name(self) -> None:
        raw_row = {
            "id": "ORDRULE:1013908:제2조@20120507",
            "law": "서울특별시 중구 가축사육제한에 관한 조례 시행규칙",
            "org": "서울특별시 중구",
            "kind": "규칙",
            "art": "제2조",
            "title": "애완 및 방법용 가축",
            "text": "제2조(애완 및 방법용 가축) 영리를 목적으로 사육하지 않는 개를 말한다.",
        }
        units = cg.build_ledger([raw_row])
        self.assertTrue(units)
        u = units[0]
        self.assertEqual(u["src_type"], "ORDIN")
        self.assertEqual(u["kind"], "ordin_article")
        self.assertEqual(u["law_level"], "규칙")
        self.assertEqual(u["law_name"], "서울특별시 중구 가축사육제한에 관한 조례 시행규칙")
        self.assertEqual(u["org"], "서울특별시 중구")
        self.assertTrue(u["unit_key"].startswith("ORDIN:1013908/제2조/"))
        self.assertEqual(u["source_row_id"], "ORDRULE:1013908:제2조@20120507")


class GraphRefAndRegionalIsolationTests(unittest.TestCase):
    def test_graph_links_law_defs_parent_statute_refs(self) -> None:
        ledger_rows = [
            {
                "kind": "ordin_article",
                "src_type": "ORDIN",
                "doc_id": "2101761",
                "unit_key": "ORDIN:2101761/제2조/제1호",
                "law_name": "강화군 착한가격업소 지원 조례",
                "law_level": "조례",
                "org": "인천광역시 강화군",
                "article": "제2조",
                "title": "정의",
                "unit": "제1호",
                "text": "1. 착한가격업소란 지정된 업소를 말한다.",
            },
            {
                "kind": "law_article",
                "src_type": "LAW",
                "doc_id": "013671",
                "unit_key": "LAW:013671/제2조/본문",
                "law_name": "소상공인기본법",
                "law_level": "법률",
                "article": "제2조",
                "title": "정의",
                "unit": "본문",
                "text": "소상공인의 정의.",
            },
        ]
        view_rows = [
            {
                "tag_id": "D1",
                "identity": "law_defs::ORDIN:2101761/제2조/제1호::s1",
                "category": "law_defs",
                "state": "checked",
                "unit_key": "ORDIN:2101761/제2조/제1호",
                "fields": {"term": "착한가격업소", "meaning": "지정 업소", "ref": "「소상공인기본법」 제2조", "scope": "이 법 전체"},
                "cite": "1. 착한가격업소란 지정된 업소를 말한다.",
            },
            {
                "tag_id": "D2",
                "identity": "law_defs::ORDIN:2101761/제2조/제1호::s2",
                "category": "law_defs",
                "state": "checked",
                "unit_key": "ORDIN:2101761/제2조/제1호",
                "fields": {"term": "상시근로자", "meaning": "평균 인원", "ref": "소득세법시행령 제185조제1항", "scope": "이 법 전체"},
                "cite": "상시근로자",
            },
            {
                "tag_id": "D3",
                "identity": "law_defs::ORDIN:2101761/제2조/제1호::s3",
                "category": "law_defs",
                "state": "checked",
                "unit_key": "ORDIN:2101761/제2조/제1호",
                "fields": {"term": "약칭참조", "meaning": "예시", "ref": "법 제47조제1항", "scope": "이 법 전체"},
                "cite": "약칭참조",
            },
            {
                "tag_id": "D4",
                "identity": "law_defs::ORDIN:2101761/제2조/제1호::s4",
                "category": "law_defs",
                "state": "checked",
                "unit_key": "ORDIN:2101761/제2조/제1호",
                "fields": {"term": "시공", "meaning": "공사", "ref": "천안시상수도급수조례 제2조", "scope": "이 법 전체"},
                "cite": "시공",
            },
        ]
        kg = graph.KnowledgeGraph.build(view_rows=view_rows, ledger_rows=ledger_rows, run_louvain=False)
        edges = {(e["src"], e["dst"], e["rel"]) for e in kg.edges.values()}
        self.assertIn(("ORDIN:2101761/제2조/제1호", "LAW:013671/제2조", "CITES_ARTICLE"), edges)
        self.assertIn(("law_defs::ORDIN:2101761/제2조/제1호::s1", "LAW:013671/제2조", "CITES_ARTICLE"), edges)
        self.assertIn(("ORDIN:2101761/제2조/제1호", "LAW_REF:소득세법시행령", "CITES_LAW"), edges)
        self.assertIn(("ORDIN:2101761/제2조/제1호", "ORDIN_REF:천안시상수도급수조례", "CITES_LAW"), edges)
        # Bare alias "법" must never spawn a fake LAW_REF node.
        self.assertNotIn("LAW_REF:법", kg.nodes)

    def test_gating_and_local_only_maps(self) -> None:
        self.assertTrue(set(ALL_GATED_10) <= set(canonical.DUALCERT_CATEGORY))
        self.assertTrue(set(ALL_GATED_10) <= set(serve.GATED_TIER2_BATCHES))
        for b in C27_BATCHES:
            self.assertEqual(serve.GATED_TIER2_BATCHES[b], "law_defs")
            self.assertIn(b, serve.LOCAL_ONLY_BATCHES)
            self.assertTrue(serve.is_local_item({"unit_key": "X:1"}, batch_name=b))
        self.assertIn("ORDRULE:", serve.LOCAL_UNIT_KEY_PREFIXES)
        self.assertTrue(serve.is_local_item({"unit_key": "ORDRULE:1013908/제2조"}))

    def test_extract_item_region_prefers_ledger_org_over_title_false_suffix(self) -> None:
        ldoc = {
            "unit_key": "ORDIN:999999/제2조/본문",
            "org": "대전광역시",
            "law_name": "대전 도안지구2단계 기반시설특별회계 설치 및 운용 조례",
        }
        reg = serve.extract_item_region({"unit_key": ldoc["unit_key"], "source": ldoc["law_name"]}, ldoc)
        self.assertEqual(reg, "대전광역시")
        self.assertTrue(serve.region_matches("대전", reg))
        self.assertFalse(serve.region_matches("서울", reg))

    def test_homonymous_region_isolation_synthetic_registry(self) -> None:
        with tempfile.TemporaryDirectory() as t:
            root = Path(t)
            for bname, rows in (
                (
                    "ordin_defs_g4_final",
                    [
                        ("ORDIN:1001/제2조/제1호", "서울특별시 강서구", "서울특별시 강서구 주차장 조례 제2조", "주차장", "서울 강서 공영주차장 정의"),
                        ("ORDIN:1002/제2조/제1호", "부산광역시 강서구", "부산광역시 강서구 주차장 조례 제2조", "주차장", "부산 강서 공영주차장 정의"),
                    ],
                ),
                (
                    "ordin_rules_defs_g2",
                    [
                        ("ORDIN:2001/제2조/제1호", "강원특별자치도 고성군", "고성군 수도급수 조례 시행규칙 제2조", "급수장치", "강원 고성 급수장치 정의"),
                        ("ORDIN:2002/제2조/제1호", "경상남도 고성군", "고성군 수도급수 조례 시행규칙 제2조", "급수장치", "경남 고성 급수장치 정의"),
                    ],
                ),
            ):
                vdir = root / bname / "versions" / "v1"
                vdir.mkdir(parents=True, exist_ok=True)
                ledger_rows = []
                view_rows = []
                for idx, (uk, org, src, term, meaning) in enumerate(rows):
                    ledger_rows.append({
                        "eid": f"e{idx + 1}",
                        "kind": "ordin_article",
                        "src_type": "ORDIN",
                        "doc_id": uk.split(":")[1].split("/")[0],
                        "unit_key": uk,
                        "law_name": src,
                        "law_level": "조례",
                        "org": org,
                        "article": "제2조",
                        "title": "정의",
                        "unit": "제1호",
                        "sha": f"sha{idx}",
                        "text": f'{term}란 {meaning}',
                    })
                    view_rows.append({
                        "tag_id": f"{bname}#{idx}",
                        "identity": f"law_defs::{uk}::s1",
                        "category": "law_defs",
                        "state": "checked",
                        "unit_key": uk,
                        "scope": "local",
                        "region": org,
                        "source": src,
                        "fields": {"term": term, "meaning": meaning, "scope": "이 법 전체"},
                        "cite": f'{term}란 {meaning}',
                        "mech": "pass",
                    })
                _write_jsonl(vdir / "ledger.jsonl", ledger_rows)
                _write_jsonl(vdir / "view.jsonl", view_rows)
                (root / bname / "versions" / "ACTIVE").write_text("v1\n", encoding="utf-8")

            reg = serve.CanonicalBatchRegistry(canonical_root=root, manifest_path=None)
            try:
                # 1) No region -> both batches skipped completely, zero leaks.
                hits_nr, meta_nr = reg.search_tier2("주차장 용어 정의", k=8)
                self.assertEqual(hits_nr, [])
                self.assertTrue(set(C27_BATCHES) <= set(meta_nr["skipped_local_batches"]))

                # 2) Off-intent even WITH region -> both batches gated off.
                hits_oi, meta_oi = reg.search_tier2("주차장 수수료", k=8, region="서울 강서구")
                self.assertEqual(hits_oi, [])
                self.assertTrue(set(C27_BATCHES) <= set(meta_oi["gated_off_batches"]))

                # 3) Seoul Gangseo vs Busan Gangseo strict isolation.
                hits_sg, _ = reg.search_tier2("주차장 용어 정의", k=8, region="서울 강서구")
                self.assertEqual([h["region"] for h in hits_sg], ["서울특별시 강서구"])
                hits_bg, _ = reg.search_tier2("주차장 용어 정의", k=8, region="부산 강서구")
                self.assertEqual([h["region"] for h in hits_bg], ["부산광역시 강서구"])

                # 4) Gangwon Goseong vs Gyeongnam Goseong strict isolation (even when title omits province!).
                hits_gg, _ = reg.search_tier2("급수장치 용어 정의", k=8, region="강원 고성군")
                self.assertEqual([h["region"] for h in hits_gg], ["강원특별자치도 고성군"])
                hits_gn, _ = reg.search_tier2("급수장치 용어 정의", k=8, region="경남 고성군")
                self.assertEqual([h["region"] for h in hits_gn], ["경상남도 고성군"])
            finally:
                reg.close()


def _real_ready() -> bool:
    return all((CANON / b / "versions" / "ACTIVE").is_file() for b in ALL_GATED_10)


@unittest.skipUnless(_real_ready(), "runs/canonical 21대 정본 없음(클린 클론)")
class RealCanonical21Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.reg = serve.CanonicalBatchRegistry(canonical_root=CANON, manifest_path=MANIFEST)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.reg.close()

    def test_full_mode_21_and_manifest_hygiene(self) -> None:
        st = self.reg.status()
        self.assertEqual(st["mode"], "full")
        self.assertGreaterEqual(st["loaded_count"], 21)
        raw = MANIFEST.read_text(encoding="utf-8")
        self.assertNotIn("/" + "Users/", raw)
        m = json.loads(raw)["batches"]
        self.assertGreaterEqual(len(m), 21)
        expect = {"ordin_defs_g4_final": 82535, "ordin_rules_defs_g2": 2727}
        for b, n in expect.items():
            self.assertEqual(m[b]["build_stats"]["tags"], n)
            self.assertEqual(m[b]["build_stats"]["view_states"], {"checked": n})
            self.assertEqual(m[b]["build_stats"]["real_spans_fail"], 0)
            self.assertEqual(m[b]["build_stats"]["schema_fail_count"], 0)
            self.assertEqual(m[b]["build_stats"]["scope_distribution"], {"local": n})
            self.assertLessEqual(m[b]["audit_summary"]["harmful_rate"], 0.05)
        total_tags = sum(v["build_stats"]["tags"] for v in m.values() if v.get("kind") == "tags")
        self.assertGreaterEqual(total_tags, 390588)

    def test_no_region_skips_ordin_defs_and_off_intent_skips_all_10(self) -> None:
        hits_def, meta_def = self.reg.search_tier2("착한가격업소 용어 정의", k=8)
        self.assertFalse({h["batch"] for h in hits_def} & set(C27_BATCHES))
        self.assertTrue(set(C27_BATCHES) <= set(meta_def["skipped_local_batches"]))
        for h in hits_def:
            self.assertFalse(h["is_local"])

        for q in ("주민등록표 등본 공동이용 구비서류", "영업정지 과태료 감경"):
            hits, meta = self.reg.search_tier2(q, k=6)
            self.assertFalse({h["batch"] for h in hits} & set(ALL_GATED_10), q)
            self.assertTrue(set(ALL_GATED_10) <= set(meta["gated_off_batches"]), q)

    def test_real_homonymous_district_isolation(self) -> None:
        cases = (
            ("ordin_defs_g4_final", "용어 정의", "서울 강서구", "서울특별시 강서구", "부산"),
            ("ordin_defs_g4_final", "용어 정의", "부산 강서구", "부산광역시 강서구", "서울"),
            ("ordin_rules_defs_g2", "납세자보호 용어 정의", "서울 중구", "서울특별시 중구", "부산"),
            ("ordin_rules_defs_g2", "납세자보호 용어 정의", "부산 중구", "부산광역시 중구", "서울"),
            ("ordin_rules_defs_g2", "납세자보호 용어 정의", "강원 고성군", "강원특별자치도 고성군", "경상남도"),
            ("ordin_rules_defs_g2", "납세자보호 용어 정의", "경남 고성군", "경상남도 고성군", "강원"),
        )
        for batch, q, reg_in, must_contain, must_not in cases:
            t0 = time.perf_counter()
            hits, meta = self.reg.search_tier2(q, k=10, region=reg_in, batches=[batch])
            self.assertLess((time.perf_counter() - t0) * 1000, 2000, (batch, reg_in))
            self.assertFalse(meta["local_isolated"])
            self.assertTrue(hits, f"expected hits for {(batch, reg_in, q)}")
            self.assertTrue(any(must_contain in h.get("region", "") for h in hits), hits)
            for h in hits:
                self.assertTrue(h["is_local"])
                self.assertNotIn(must_not, h.get("region", ""), h)
                self.assertTrue(serve.region_matches(reg_in, h.get("region", "")), h)

    def test_real_graph_links_parent_statutes(self) -> None:
        for b in C27_BATCHES:
            ver = (CANON / b / "versions" / "ACTIVE").read_text(encoding="utf-8").strip()
            db_path = CANON / b / "versions" / ver / "index.db"
            con = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
            try:
                cnt_cites = con.execute(
                    "SELECT COUNT(*) FROM graph_edges WHERE rel IN ('CITES_LAW', 'CITES_ARTICLE')"
                ).fetchone()[0]
                cnt_def_ref = con.execute(
                    "SELECT COUNT(*) FROM graph_edges WHERE rel IN ('CITES_LAW', 'CITES_ARTICLE') AND meta_json LIKE '%\"law_defs_ref\"%'"
                ).fetchone()[0]
            finally:
                con.close()
            self.assertGreater(cnt_cites, 0, b)
            self.assertGreater(cnt_def_ref, 0, b)


if __name__ == "__main__":
    unittest.main()
