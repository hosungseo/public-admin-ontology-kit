#!/usr/bin/env python3
"""장부와 활성 판의 일치, 복지로·별지서식 근거 장부, 로컬 정본 승격 회귀 테스트."""

from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from governance import canonical, certify, citation_guard as cg  # noqa: E402


class TestLedgerViewAndSources(unittest.TestCase):
    def test_active_version_has_the_same_states_as_the_ledger_view(self) -> None:
        gov = ROOT / "data/governance"
        active = gov / "versions" / (gov / "versions/ACTIVE").read_text(encoding="utf-8").strip()
        states = {(r["identity"], r["state"]) for r in cg.iter_jsonl(gov / "view.jsonl")}
        self.assertTrue(states)
        self.assertEqual(states, {(r["identity"], r["state"]) for r in cg.iter_jsonl(active / "view.jsonl")})


    def test_bokjiro_ledger_and_graph_support(self) -> None:
        led = cg.build_ledger([{
            "id": "BOKJI:C:WLF00000001",
            "law": "시험 복지 서비스",
            "kind": "복지로(중앙)",
            "text": "[서비스명] 시험 복지 서비스 [구비서류] 주민등록등본 1부 [법령] 장애인복지법",
        }])
        self.assertEqual(len(led), 1)
        self.assertEqual(led[0]["src_type"], "BOKJI")
        self.assertEqual(led[0]["unit_key"], "BOKJI:C:WLF00000001/card")
        self.assertEqual(led[0]["source_row_id"], "BOKJI:C:WLF00000001")

    def test_ordannex_ledger_and_graph_support(self) -> None:
        led = cg.build_ledger([{
            "id": "ORDANNEX:1001:2002",
            "law": "시험시 청년 지원 조례",
            "org": "경기도 시험시",
            "kind": "조례서식",
            "title": "[별지 제1호서식] 청년 지원 신청서",
            "text": "| 성명 | 생년월일 | 주소 |\n| --- | --- | --- |\n| | | |",
        }])
        self.assertEqual(len(led), 1)
        self.assertEqual(led[0]["src_type"], "ORDANNEX")
        self.assertEqual(led[0]["unit_key"], "ORDANNEX:1001:2002/form")
        self.assertEqual(led[0]["source_row_id"], "ORDANNEX:1001:2002")
        self.assertEqual(led[0]["org"], "경기도 시험시")


class TestCanonicalPromotion(unittest.TestCase):
    def setUp(self) -> None:
        self.td = tempfile.TemporaryDirectory()
        self.dir = Path(self.td.name)

    def tearDown(self) -> None:
        self.td.cleanup()

    def _src(self) -> Path:
        src = self.dir / "src"
        src.mkdir()
        led = cg.build_ledger([{
            "kind": "law_article", "doc_id": "000011", "law_name": "시험법", "article_no": "26",
            "paragraphs": [{"no": "①", "text": "① 제23조를 위반한 자에게는 200만원 이하의 과태료를 부과한다."},
                           {"no": "②", "text": "② 제24조를 위반한 자에게는 100만원 이하의 과태료를 부과한다."}],
        }])
        cg.atomic_write_jsonl(src / "ledger.jsonl", led)
        uk1 = next(r["unit_key"] for r in led if r["unit_key"].endswith("제1항"))
        uk2 = next(r["unit_key"] for r in led if r["unit_key"].endswith("제2항"))
        f1 = {"category": "과태료", "sanction_type": "과태료", "violation": "제23조를 위반한 자",
              "step_1": "200만원 이하의 과태료", "step_2": "", "step_3": "", "mitigation_rule": ""}
        f2 = dict(f1, violation="제99조를 위반한 자", step_1="500만원 이하의 과태료")
        tags = [
            {"tag_id": "x#1", "identity": f"sanction_detail::{uk1}::S1.FINE", "category": "sanction_detail",
             "unit_key": uk1, "fields": f1,
             "cite": "제23조를 위반한 자에게는 200만원 이하의 과태료를 부과한다.", "value": "pending", "cite_check": "pending"},
            {"tag_id": "x#2", "identity": f"sanction_detail::{uk2}::S1.FINE", "category": "sanction_detail",
             "unit_key": uk2, "fields": f2,
             "cite": "없는 문장이다.", "value": "pending", "cite_check": "pending"},
        ]
        cg.atomic_write_jsonl(src / "tags.jsonl", tags)
        led_obj = cg.EvidenceLedger(led, build_gram_index=False)
        cg.atomic_write_jsonl(src / "checks.jsonl", cg.check_records(led_obj, tags, check_fields=True))
        return src

    def test_filter_marks_gate_pass_checked_and_drops_rest(self) -> None:
        src = self._src()
        stats = canonical.build_tag_batch(src, self.dir / "b1", filter_mode="mech_pass_cite_ok", gate_id="G",
                                          audit_summary={"harmful_rate": 0.01, "wrong_rate": 0.02})
        self.assertEqual(stats["tags"], 1)
        self.assertEqual(stats["filtered_out"], 1)
        self.assertEqual(stats["view_states"], {"checked": 1})
        stats_all = canonical.build_tag_batch(src, self.dir / "b2", filter_mode="all")
        self.assertEqual(stats_all["tags"], 2)
        self.assertEqual(stats_all["view_states"].get("checked"), 1)
        self.assertEqual(stats_all["view_states"].get("draft"), 1)

    def test_promote_builds_fts_and_graph_index(self) -> None:
        src = self._src()
        build = self.dir / "b"
        canonical.build_tag_batch(src, build, filter_mode="mech_pass_cite_ok", gate_id="G",
                                  audit_summary={"harmful_rate": 0.01, "wrong_rate": 0.02})
        dest = canonical.promote_build(build, self.dir / "versions", max_wrong=0.1, max_harmful=0.05)
        rep = canonical.verify_version(dest, query="과태료")
        self.assertIn("view_docs", rep["tables"])
        self.assertTrue(rep["fts5_tables"])
        self.assertGreater(rep["tables"].get("graph_nodes", 0), 0)
        self.assertGreaterEqual(rep["fts_hits"], 1)

    def test_promote_rejects_harmful_over_gate(self) -> None:
        src = self._src()
        build = self.dir / "b"
        canonical.build_tag_batch(src, build, filter_mode="mech_pass_cite_ok",
                                  audit_summary={"harmful_rate": 0.08, "wrong_rate": 0.1})
        with self.assertRaisesRegex(RuntimeError, "해악"):
            canonical.promote_build(build, self.dir / "versions", max_wrong=0.5, max_harmful=0.05)

    def test_press_batch_context_only_isolation(self) -> None:
        base = self.dir / "base"
        base.mkdir()
        src = self._src()
        canonical.build_tag_batch(src, base, filter_mode="mech_pass_cite_ok")
        pool = self.dir / "press.jsonl"
        cg.atomic_write_jsonl(pool, [{
            "news_item_id": "N1", "title": "과태료 제도 개선 보도자료", "body": "과태료 부과 기준을 정비한다. " * 5,
            "pub_date": "2026-01-02", "raw_ministry": "법제처", "loc": "body",
        }])
        build = self.dir / "pb"
        st = canonical.build_press_batch(pool, base, build)
        self.assertEqual(st["press_records"], 1)
        dest = canonical.promote_build(build, self.dir / "pv", max_wrong=0.1, max_harmful=0.05)
        rep = canonical.verify_version(dest, press_query="과태료")
        self.assertEqual(rep["press_source_roles"], {"context_only": 1})
        self.assertEqual(rep["press_rows_in_normative_view"], 0)
        for conf in rep.get("press_edges_by_confidence", {}):
            self.assertEqual(conf, "INFERRED")
        con = sqlite3.connect(str(dest / "index.db"))
        try:
            with self.assertRaises(sqlite3.IntegrityError):
                con.execute("UPDATE press_docs SET source_role='binding'")
        finally:
            con.close()


class TestExpcInterpCanonicalPromotion(unittest.TestCase):
    """EXPC v2.0 공식 법령해석례 정본 승격(interp 층) 격리·FTS5·그래프 불변식 테스트."""

    def setUp(self) -> None:
        self.td = tempfile.TemporaryDirectory()
        self.dir = Path(self.td.name)

    def tearDown(self) -> None:
        self.td.cleanup()

    def _base_normative(self) -> Path:
        src = self.dir / "norm_src"
        src.mkdir()
        led = cg.build_ledger([{
            "kind": "law_article",
            "doc_id": "000011",
            "law_name": "시험법",
            "article_no": "26",
            "paragraphs": [
                {"no": "①", "text": "① 제23조를 위반한 자에게는 200만원 이하의 과태료를 부과한다."},
                {"no": "②", "text": "② 제24조를 위반한 자에게는 100만원 이하의 과태료를 부과한다."},
            ],
        }])
        cg.atomic_write_jsonl(src / "ledger.jsonl", led)
        uk1 = next(r["unit_key"] for r in led if r["unit_key"].endswith("제1항"))
        f1 = {
            "category": "과태료",
            "sanction_type": "과태료",
            "violation": "제23조를 위반한 자",
            "step_1": "200만원 이하의 과태료",
            "step_2": "",
            "step_3": "",
            "mitigation_rule": "",
        }
        tags = [{
            "tag_id": "norm#1",
            "identity": f"sanction_detail::{uk1}::S1.FINE",
            "category": "sanction_detail",
            "unit_key": uk1,
            "fields": f1,
            "cite": "제23조를 위반한 자에게는 200만원 이하의 과태료를 부과한다.",
            "value": "pending",
            "cite_check": "pending",
        }]
        cg.atomic_write_jsonl(src / "tags.jsonl", tags)
        led_obj = cg.EvidenceLedger(led, build_gram_index=False)
        cg.atomic_write_jsonl(src / "checks.jsonl", cg.check_records(led_obj, tags, check_fields=True))
        base = self.dir / "norm_base"
        canonical.build_tag_batch(src, base, filter_mode="mech_pass_cite_ok")
        return base

    def _sample_expc_files(self) -> tuple[Path, Path]:
        rows_p = self.dir / "expc_rows.jsonl"
        res_p = self.dir / "expc_passed.jsonl"
        cg.atomic_write_jsonl(rows_p, [
            {
                "id": "EXPC:910001@20260501",
                "doc_key": "EXPC:910001",
                "law": "법제처",
                "art": "26-0111",
                "target": "expc",
                "kind": "expc",
                "interp_date": "20260501",
                "title": "민원인 - 「시험법」 제26조에 따른 과태료 감경 가능 여부",
                "source_role": "official_interpretation",
                "text": (
                    "[제목] 민원인 - 「시험법」 제26조에 따른 과태료 감경 가능 여부\n"
                    "[질의요지] 「시험법」 제26조제1항의 과태료를 자진신고 사유로 감경할 수 있는지?\n"
                    "[회답] 「시험법」 제26조제1항에 따른 과태료는 자진신고 시 감경할 수 있습니다."
                ),
            },
            {
                "id": "EXPC:910002@20260602",
                "doc_key": "EXPC:910002",
                "law": "법제처",
                "art": "26-0222",
                "target": "expc",
                "kind": "expc",
                "interp_date": "20260602",
                "title": "지자체 - 「시험법」 제26조 복수 질의(가산금 면제 및 분할납부)",
                "source_role": "official_interpretation",
                "text": (
                    "[제목] 지자체 - 「시험법」 제26조 복수 질의(가산금 면제 및 분할납부)\n"
                    "[질의요지] 가. 가산금을 면제할 수 있는지? 나. 분할납부가 허용되는지?\n"
                    "[회답] 가. 질의 가에 대하여 가산금은 면제할 수 없습니다. 나. 질의 나에 대하여 분할납부는 허용됩니다."
                ),
            },
        ])
        cg.atomic_write_jsonl(res_p, [
            {
                "id": "EXPC:910001@20260501",
                "doc_key": "EXPC:910001",
                "law": "법제처",
                "art": "26-0111",
                "interp_date": "20260501",
                "schema": "expc_holding_v20",
                "category": "expc_holding_v20",
                "grade": "candidate",
                "status": "valid",
                "voters": ["upstage:solar-mini-4-5"],
                "items": [{
                    "holding": "긍정",
                    "q_conclusion_sentence": "「시험법」 제26조제1항에 따른 과태료는 자진신고 시 감경할 수 있습니다.",
                    "condition": "",
                    "is_multi_query": False,
                    "q": "「시험법」 제26조제1항에 따른 과태료는 자진신고 시 감경할 수 있습니다.",
                }],
                "item_grades": ["candidate"],
            },
            {
                "id": "EXPC:910002@20260602",
                "doc_key": "EXPC:910002",
                "law": "법제처",
                "art": "26-0222",
                "interp_date": "20260602",
                "schema": "expc_holding_v20",
                "category": "expc_holding_v20",
                "grade": "candidate",
                "status": "valid",
                "voters": ["upstage:solar-mini-4-5"],
                "items": [
                    {
                        "holding": "부정",
                        "q_conclusion_sentence": "가산금은 면제할 수 없습니다.",
                        "condition": "",
                        "is_multi_query": True,
                        "q": "가. 질의 가에 대하여 가산금은 면제할 수 없습니다.",
                    },
                    {
                        "holding": "긍정",
                        "q_conclusion_sentence": "분할납부는 허용됩니다.",
                        "condition": "",
                        "is_multi_query": True,
                        "q": "나. 질의 나에 대하여 분할납부는 허용됩니다.",
                    },
                ],
                "item_grades": ["candidate", "candidate"],
            },
        ])
        return rows_p, res_p

    def test_expc_interp_promotion_isolates_normative_view_and_links_graph_fts(self) -> None:
        from governance import graph as gov_graph, serve

        base = self._base_normative()
        base_view_sha = canonical.sha256_file(base / "view.jsonl")
        base_graph = gov_graph.KnowledgeGraph.from_governance_dir(
            view_path=base / "view.jsonl",
            ledger_path=base / "ledger.jsonl",
        )
        base_art_deg = base_graph.nodes["LAW:000011/제26조"]["degree"]

        rows_p, res_p = self._sample_expc_files()
        build = self.dir / "interp_build"
        stats = canonical.build_interp_batch(
            res_p,
            base,
            build,
            rows_jsonl=rows_p,
            gate_id="GATE3-EXPC-TEST",
            audit_summary={"harmful_rate": 0.0301, "wrong_rate": 0.0526},
            include_repo_catalog=False,
        )
        self.assertEqual(stats["interp_docs"], 2)
        self.assertEqual(stats["interp_holdings"], 3)
        self.assertEqual(stats["holding_distribution"], {"긍정": 2, "부정": 1})
        self.assertTrue(stats["all_official_interp_non_normative"])
        self.assertTrue(stats["normative_view_untouched"])

        # 규범층 view.jsonl이 바이트 단위로 무변조·무오염 보존됨을 검증
        self.assertEqual(canonical.sha256_file(build / "view.jsonl"), base_view_sha)

        versions = self.dir / "interp_versions"
        dest = canonical.promote_build(build, versions, max_wrong=0.10, max_harmful=0.05)
        self.assertEqual(canonical.sha256_file(dest / "view.jsonl"), base_view_sha)

        rep = canonical.verify_version(
            dest,
            query="과태료",
            interp_query="자진신고 감경",
            interp_law_key="LAW:000011/제26조",
        )
        # 1) 핵심 불변식: 행정청 해석층(interp / 비규범) 격리 + 규범층 view/ledger 오염 0건
        self.assertEqual(rep["interp_source_roles"], {"official_interpretation": 2})
        self.assertTrue(rep["interp_non_normative_all"])
        self.assertEqual(rep["interp_layers"], {"interp": 2})
        self.assertEqual(rep["interp_rows_in_normative_view"], 0)
        self.assertEqual(rep["interp_rows_in_normative_ledger"], 0)
        self.assertEqual(rep["tables"]["expc_docs"], 2)
        self.assertEqual(rep["tables"]["expc_holdings"], 3)
        self.assertEqual(rep["tables"]["expc_fts"], 2)
        self.assertIn("expc_fts", rep["fts5_tables"])
        self.assertEqual(rep["tables"]["view_docs"], 1)

        # 2) FTS5 검색 및 법령 조문 양방향 그래프 링크 검증
        self.assertGreaterEqual(rep["interp_hits"], 1)
        self.assertTrue(rep["interp_hits_all_non_normative"])
        self.assertEqual(rep["interp_law_lookup_hits"], 2)
        self.assertEqual(rep["graph_stats"]["expc_nodes"], 2)
        self.assertGreaterEqual(rep["interp_edges_by_rel"].get("INTERPRETS_ARTICLE", 0), 2)
        self.assertGreaterEqual(rep["interp_edges_by_rel"].get("HAS_INTERPRETATION", 0), 2)

        # 3) 규범 검색(idx.search)에 해석례가 절대 섞이지 않고, 규범 조문 노드 degree가 비왜곡됨을 검증
        idx = serve.FTSIndex(versions_dir=versions)
        try:
            norm_hits, _issued, _qid = idx.search("분할납부 가산금 자진신고", k=5)
            for h in norm_hits:
                self.assertFalse(cg.is_official_interp_key(h.get("unit_key")))
                self.assertNotEqual(h.get("category"), "expc_holding_v20")

            interp_hits = idx.search_interp("분할납부", k=5)
            self.assertTrue(any(h["doc_key"] == "EXPC:910002" for h in interp_hits))
            self.assertTrue(all(h["non_normative"] is True and h["interp_layer"] == "interp" for h in interp_hits))

            law_hits = idx.lookup_interp_by_law("LAW:000011/제26조", limit=5)
            self.assertEqual({h["doc_key"] for h in law_hits}, {"EXPC:910001", "EXPC:910002"})
            self.assertTrue(all(h["holding_count"] >= 1 for h in law_hits))
        finally:
            idx.close()

        # SQLite CHECK 제약조건이 비규범·해석층 딱지 변조를 원천 차단함을 검증
        con = sqlite3.connect(str(dest / "index.db"))
        try:
            art_deg = con.execute("SELECT degree FROM graph_nodes WHERE node_id = 'LAW:000011/제26조'").fetchone()[0]
            self.assertEqual(art_deg, base_art_deg)
            with self.assertRaises(sqlite3.IntegrityError):
                con.execute("UPDATE expc_docs SET non_normative = 0")
            with self.assertRaises(sqlite3.IntegrityError):
                con.execute("UPDATE expc_docs SET source_role = 'normative'")
            with self.assertRaises(sqlite3.IntegrityError):
                con.execute("UPDATE expc_holdings SET interp_layer = 'normative'")
        finally:
            con.close()

    def test_expc_cannot_enter_normative_tags_or_view(self) -> None:
        from governance import serve

        # 1) tags 승격 경로에 expc_holding_v20 투입 시 즉시 거부
        bad_src = self.dir / "bad_tags_src"
        bad_src.mkdir()
        cg.atomic_write_jsonl(bad_src / "ledger.jsonl", [{"unit_key": "LAW:000011/제26조/제1항", "text": "원문"}])
        cg.atomic_write_jsonl(bad_src / "checks.jsonl", [])
        cg.atomic_write_jsonl(bad_src / "tags.jsonl", [{
            "tag_id": "e#1",
            "identity": "expc_holding_v20::EXPC:910001::AFFIRM",
            "category": "expc_holding_v20",
            "unit_key": "EXPC:910001",
            "fields": {"holding": "긍정"},
            "cite": "원문",
        }])
        with self.assertRaisesRegex(RuntimeError, "interp"):
            canonical.build_tag_batch(bad_src, self.dir / "bad_out")

        # 2) raw view에 해석례가 강제 혼입되더라도 serve._filter_active_view가 완전 차단
        filtered = serve._filter_active_view([
            {"tag_id": "ok#1", "category": "sanction_detail", "unit_key": "LAW:000011/제26조/제1항", "state": "checked"},
            {"tag_id": "e#1", "category": "expc_holding_v20", "unit_key": "EXPC:910001", "state": "checked"},
            {"tag_id": "e#2", "category": "other", "unit_key": "CGM:moisCgmExpc:1", "state": "checked"},
            {"tag_id": "e#3", "category": "other", "unit_key": "LAW:000011/제26조", "source_role": "official_interpretation", "state": "checked"},
        ])
        self.assertEqual([r["tag_id"] for r in filtered], ["ok#1"])

        # 3) 관문 초과(harmful_rate > 0.05) 해석례 승격 거부
        base = self._base_normative()
        rows_p, res_p = self._sample_expc_files()
        build_bad = self.dir / "bad_gate_build"
        canonical.build_interp_batch(
            res_p,
            base,
            build_bad,
            rows_jsonl=rows_p,
            audit_summary={"harmful_rate": 0.07, "wrong_rate": 0.08},
            include_repo_catalog=False,
        )
        with self.assertRaisesRegex(RuntimeError, "해악"):
            canonical.promote_build(build_bad, self.dir / "bad_gate_v", max_wrong=0.10, max_harmful=0.05)


if __name__ == "__main__":
    unittest.main()
