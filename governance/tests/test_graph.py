#!/usr/bin/env python3
"""Graphify 패턴 경량 그래프 계층(governance/graph.py) 및 serve.py MCP 통합 테스트."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from governance import DISCLAIMER, certify, citation_guard as cg, graph, serve  # noqa: E402

BANNED_TAG = "AI " + "\ud310\uc815"


def _write_jsonl(path: Path, rows: list[dict]) -> Path:
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
    return path


def _synthetic_fixture(base_dir: Path) -> dict[str, Path]:
    """2개 뚜렷한 정책 군집(식품위생 영업 / 복지 가상급여) + 3단계 신뢰도 + rejected 항목을 담은 테스트 픽스처."""
    articles = [
        {
            "kind": "law_article",
            "src_type": "LAW",
            "doc_id": "001592",
            "law_name": "식품위생법",
            "law_level": "법률",
            "article_no": "37",
            "title": "영업허가 등",
            "effective_date": "20261008",
            "body": "제37조(영업허가 등) 영업 허가 및 신고 절차는 다음과 같다.",
            "paragraphs": [
                {
                    "no": "①",
                    "text": "① 제36조에 따른 영업을 하려는 자는 대통령령으로 정하는 바에 따라 시장·군수·구청장의 허가를 받아야 한다.",
                },
                {
                    "no": "④",
                    "text": "④ 제36조에 따른 영업을 하려는 자는 시장·군수·구청장에게 신고하여야 한다.",
                },
            ],
        },
        {
            "kind": "law_article",
            "src_type": "LAW",
            "doc_id": "001592",
            "law_name": "식품위생법",
            "law_level": "법률",
            "article_no": "36",
            "title": "시설기준",
            "effective_date": "20261008",
            "body": "제36조(시설기준) 영업을 하려는 자는 총리령으로 정하는 시설기준을 갖추어야 한다.",
            "paragraphs": [],
        },
        {
            "kind": "law_article",
            "src_type": "LAW",
            "doc_id": "001593",
            "law_name": "식품위생법 시행령",
            "law_level": "대통령령",
            "article_no": "25",
            "title": "영업신고 업종",
            "effective_date": "20261008",
            "body": "제25조(영업신고 업종) 「식품위생법」 제37조에 따라 신고하여야 하는 업종은 일반음식점영업으로 한다.",
            "paragraphs": [],
        },
        {
            "kind": "law_article",
            "src_type": "LAW",
            "doc_id": "001600",
            "law_name": "가상생활 보장법",
            "law_level": "법률",
            "article_no": "12",
            "title": "가상급여",
            "effective_date": "20260101",
            "body": "제12조(가상급여) 가상급여는 수급권자에게 입학금·수업료 등을 지원하는 것으로 한다.",
            "paragraphs": [],
        },
        {
            "kind": "gov24_service",
            "service_id": "999000000003",
            "service_name": "가상급여",
            "snapshot": "2026-12-09",
            "sections": {
                "card": "[서비스명] 가상급여 [소관기관명] 가상부 [지원내용] 교육활동지원비 지급 [법령] 가상생활 보장법(제12조)",
            },
        },
        {
            "kind": "gov24_service",
            "service_id": "999000000099",
            "service_name": "가상 학습비 지원",
            "snapshot": "2026-12-09",
            "sections": {
                "card": "[서비스명] 가상 학습비 지원 [소관기관명] 가상부 [지원내용] 방과후학교 자유수강권 지원 [법령] 가상생활 보장법(제12조)",
            },
        },
    ]
    led_rows = cg.build_ledger(articles)
    # G24에 org/src_type 보강
    for r in led_rows:
        if r["unit_key"].startswith("G24:"):
            r["src_type"] = "G24"
            r["doc_id"] = r["unit_key"].split(":")[1].split("/")[0]
            r["org"] = "가상부"
    ledger_path = _write_jsonl(base_dir / "ledger.jsonl", led_rows)

    tags_path = _write_jsonl(
        base_dir / "tags.jsonl",
        [
            {
                "tag_id": "food#1",
                "identity": "apply_duty::LAW:001592/제37조/제4항::S1.신고의무",
                "category": "apply_duty",
                "unit_key": "LAW:001592/제37조/제4항",
                "fields": {"kind": "신고(의무)", "receiver": "시장·군수·구청장", "cond": "시설기준 충족"},
                "cite": "시장·군수·구청장에게 신고하여야 한다.",
                "source": "식품위생법 제37조 제4항",
                "value": "ok",
                "cite_check": "sufficient",
            },
            {
                "tag_id": "food#del",
                "identity": "delegation::LAW:001592/제37조/제1항::S1.대통령령",
                "category": "delegation",
                "unit_key": "LAW:001592/제37조/제1항",
                "fields": {"to": "대통령령", "matter": "허가 절차", "matter_type": "절차·서식"},
                "cite": "대통령령으로 정하는 바에 따라 시장·군수·구청장의 허가를 받아야 한다.",
                "source": "식품위생법 제37조 제1항",
                "value": "ok",
                "cite_check": "sufficient",
            },
            {
                "tag_id": "food#rej",
                "identity": "apply_duty::LAW:001592/제36조/본문::S1.기각항목",
                "category": "apply_duty",
                "unit_key": "LAW:001592/제36조/본문",
                "fields": {"kind": "신고(의무)", "receiver": "금지우주청", "cond": "비밀기각조건"},
                "cite": "시설기준을 갖추어야 한다.",
                "source": "식품위생법 제36조 본문",
                "value": "ok",
                "cite_check": "sufficient",
            },
            {
                "tag_id": "edu#grp",
                "identity": "g24.cond.groups::G24:999000000003/card::_",
                "category": "g24.cond.groups",
                "unit_key": "G24:999000000003/card",
                "fields": {"axis": "저소득 자격", "list": ["기초생활수급자"], "closed": True},
                "cite": "교육활동지원비 지급",
                "source": "가상급여",
                "value": "ok",
                "cite_check": "sufficient",
            },
        ],
    )

    cert_path = base_dir / "certifications.jsonl"
    # 1) 회-1 공식 회신(tier_g dispute) → CERTIFIED
    certify.add_certification(
        cert_path,
        ledger_path,
        tags_path,
        tag_id="food#1",
        category="apply_duty",
        decision="dispute",
        level="tier_g",
        by="가상안전처",
        ref="INQ-501",
        agency_answer="일반음식점 영업신고는 특별자치시장·시장·군수·구청장에게 시설기준 충족 후 신고",
        agency_fields={"receiver": "특별자치시장·시장·군수·구청장", "cond": "시설기준 충족"},
    )
    # 2) 사람 검토(reviewed) + 근-1~4 pass → EXTRACTED
    certify.add_certification(
        cert_path,
        ledger_path,
        tags_path,
        tag_id="food#del",
        category="delegation",
        decision="certify",
        level="reviewed",
        by="검토자A",
    )
    # 3) 기각(rejected) → 그래프 색인·탐색 완전 차단 대상
    certify.add_certification(
        cert_path,
        ledger_path,
        tags_path,
        tag_id="food#rej",
        category="apply_duty",
        decision="reject",
        level="reviewed",
        by="검토자A",
        note="오추출 기각",
    )

    inquiries_path = _write_jsonl(
        base_dir / "inquiries.jsonl",
        [
            {
                "inq_id": "INQ-501",
                "status": "answered",
                "agency_name": "가상안전처",
                "question_summary": "일반음식점 영업신고 접수기관 및 시설기준 선행 여부 확인",
                "category": "apply_duty",
                "primary_unit_key": "LAW:001592/제37조/제4항",
                "target_units": ["LAW:001592/제37조/제4항", "LAW:001592/제36조"],
                "linked_gold_identities": ["apply_duty::LAW:001592/제37조/제4항::S1.신고의무"],
            },
            {
                "inq_id": "INQ-502",
                "status": "pending_agency_reply",
                "agency_name": "가상부",
                "question_summary": "가상급여와 가상 학습비 지원의 관계",
                "category": "g24.benefit",
                "primary_unit_key": "G24:999000000003/card",
                "target_units": ["G24:999000000003/card", "G24:999000000099/card"],
                "linked_gold_identities": [],
            },
            {
                "inq_id": "INQ-503",
                "status": "on_hold",
                "agency_name": "보류기관",
                "question_summary": "보류 항목(색인 제외 확인)",
                "category": "g24.benefit",
                "primary_unit_key": "G24:999000000003/card",
                "target_units": ["G24:999000000003/card"],
                "linked_gold_identities": [],
            },
        ],
    )

    view_path = base_dir / "view.jsonl"
    certify.compute_status(cert_path, ledger_path, tags_path, out_path=view_path)

    confirmed_dir = base_dir / "confirmed"
    confirmed_dir.mkdir()
    _write_jsonl(
        confirmed_dir / "shared_docs.jsonl",
        [
            {
                "id": "SD:LAW:001592:제37조#0",
                "task": "shared_docs",
                "grade": "확정",
                "subject_name": "식품위생법 제37조",
                "value": {"doc": "영업신고서", "sharing": "불명"},
                "src": {"kind": "law", "law_id": "001592", "law": "식품위생법", "art": "제37조"},
            }
        ],
    )
    relations_path = _write_jsonl(
        base_dir / "relations.jsonl",
        [
            {
                "id": "g24:999000000003:work:relation[0]",
                "task": "gov24_relations",
                "cell": "work.relation[]",
                "subject_id": "999000000003",
                "subject_name": "가상급여",
                "value": {"rel": "PRE", "other": "가상 학습비 지원"},
                "q": "가상급여 수급자는 가상 학습비 지원과 연계됨",
                "grade": "후보",
            }
        ],
    )

    return {
        "ledger": ledger_path,
        "tags": tags_path,
        "cert": cert_path,
        "inquiries": inquiries_path,
        "view": view_path,
        "confirmed_dir": confirmed_dir,
        "relations": relations_path,
    }


class TestGraphifyLayer(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.dir = Path(self.td.name)
        self.fx = _synthetic_fixture(self.dir)

    def tearDown(self):
        self.td.cleanup()

    def test_deterministic_build_confidence_tiers_and_rejected_blocking(self):
        g1 = graph.KnowledgeGraph.from_governance_dir(
            view_path=self.fx["view"],
            ledger_path=self.fx["ledger"],
            cert_path=self.fx["cert"],
            inquiries_path=self.fx["inquiries"],
            confirmed_dir=self.fx["confirmed_dir"],
            relations_path=self.fx["relations"],
        )
        g2 = graph.KnowledgeGraph.from_governance_dir(
            view_path=self.fx["view"],
            ledger_path=self.fx["ledger"],
            cert_path=self.fx["cert"],
            inquiries_path=self.fx["inquiries"],
            confirmed_dir=self.fx["confirmed_dir"],
            relations_path=self.fx["relations"],
        )
        # 1) 완전 결정론적 구축 검증
        self.assertEqual(g1.to_dict(), g2.to_dict())

        # 2) rejected 항목 및 그 파생 노드(금지우주청·비밀기각조건)와 on_hold(INQ-503) 완전 차단
        self.assertNotIn("apply_duty::LAW:001592/제36조/본문::S1.기각항목", g1.nodes)
        self.assertNotIn("AGENCY:금지우주청", g1.nodes)
        self.assertNotIn("PRE:비밀기각조건", g1.nodes)
        self.assertNotIn("INQ-503", g1.nodes)
        self.assertIsNone(g1.resolve_node("apply_duty::LAW:001592/제36조/본문::S1.기각항목"))
        self.assertIsNone(g1.resolve_node("food#rej"))
        rej_nbr = g1.neighbors("food#rej")
        self.assertIn("error", rej_nbr)
        self.assertEqual(rej_nbr["error"]["code"], "NOT_FOUND")

        # 3) 3단계 신뢰도 라벨 검증
        # CERTIFIED: 회-1(INQ-501) 공식 회신 엣지
        e_cert_tag = g1.edges[("LAW:001592/제37조/제4항", "apply_duty::LAW:001592/제37조/제4항::S1.신고의무", "HAS_TAG")]
        self.assertEqual(e_cert_tag["confidence"], graph.CONFIDENCE_CERTIFIED)
        self.assertEqual(e_cert_tag["weight"], graph.CONFIDENCE_COST[graph.CONFIDENCE_CERTIFIED])
        e_cert_cond = g1.edges[("LAW:001592/제37조/제4항", "PRE:시설기준충족", "REQUIRES_COND")]
        self.assertEqual(e_cert_cond["confidence"], graph.CONFIDENCE_CERTIFIED)

        # EXTRACTED: 원문 명시([법령] 근거), 기계 대조 통과(reviewed/checked), 확정 서류(shared_docs grade=확정)
        e_ext_basis = g1.edges[("G24:999000000003/card", "LAW:001600/제12조", "LEGAL_BASIS")]
        self.assertEqual(e_ext_basis["confidence"], graph.CONFIDENCE_EXTRACTED)
        e_ext_doc = g1.edges[("LAW:001592/제37조", "DOC:영업신고서", "REQUIRES_DOC")]
        self.assertEqual(e_ext_doc["confidence"], graph.CONFIDENCE_EXTRACTED)
        e_ext_del = g1.edges[("LAW:001592/제37조/제1항", "LAW:001593", "DELEGATES_TO")]
        self.assertEqual(e_ext_del["confidence"], graph.CONFIDENCE_EXTRACTED)

        # INFERRED: 회신 대기(INQ-502), 후보 관계(gov24_relations PRE), 자동 3단 위계(IMPLEMENTS)
        e_inf_inq = g1.edges[("INQ-502", "G24:999000000003/card", "INQUIRY_FOR")]
        self.assertEqual(e_inf_inq["confidence"], graph.CONFIDENCE_INFERRED)
        e_inf_pre = g1.edges[("G24:999000000003/card", "G24:999000000099/card", "PRE")]
        self.assertEqual(e_inf_pre["confidence"], graph.CONFIDENCE_INFERRED)
        e_inf_imp = g1.edges[("LAW:001593", "LAW:001592", "IMPLEMENTS")]
        self.assertEqual(e_inf_imp["confidence"], graph.CONFIDENCE_INFERRED)

        # 4) SQLite 저장 및 graph.json 왕복 저장 검증
        db_path = self.dir / "graph.db"
        con = sqlite3.connect(str(db_path))
        try:
            g1.save_sqlite(con)
            n_cnt = con.execute("SELECT COUNT(*) FROM graph_nodes").fetchone()[0]
            e_cnt = con.execute("SELECT COUNT(*) FROM graph_edges").fetchone()[0]
            self.assertEqual(n_cnt, len(g1.nodes))
            self.assertEqual(e_cnt, len(g1.edges))
            rej_rows = con.execute("SELECT COUNT(*) FROM graph_nodes WHERE state IN ('rejected', 'out_of_scope')").fetchone()[0]
            self.assertEqual(rej_rows, 0)
        finally:
            con.close()

        jpath = g1.export_json(self.dir / "graph.json")
        g_loaded = graph.KnowledgeGraph.from_json(jpath)
        self.assertEqual(g_loaded.stats()["nodes"], g1.stats()["nodes"])
        self.assertEqual(g_loaded.stats()["edges"], g1.stats()["edges"])

    def test_louvain_communities_and_god_nodes(self):
        g = graph.KnowledgeGraph.from_governance_dir(
            view_path=self.fx["view"],
            ledger_path=self.fx["ledger"],
            cert_path=self.fx["cert"],
            inquiries_path=self.fx["inquiries"],
            confirmed_dir=self.fx["confirmed_dir"],
            relations_path=self.fx["relations"],
        )
        # 두 정책 군집(식품위생법 군집 vs 가상급여/국민기초생활보장법 군집)이 서로 다른 커뮤니티로 분리되어야 함
        comm_food = g.nodes["LAW:001592"]["community_id"]
        comm_food_art = g.nodes["LAW:001592/제37조"]["community_id"]
        comm_edu_svc = g.nodes["G24:999000000003/card"]["community_id"]
        comm_edu_law = g.nodes["LAW:001600"]["community_id"]

        self.assertEqual(comm_food, comm_food_art)
        self.assertEqual(comm_edu_svc, comm_edu_law)
        self.assertNotEqual(comm_food, comm_edu_svc)
        self.assertGreater(g.modularity_score, 0.3)

        # God Nodes 추출 및 min_confidence 필터 검증
        gods_all = g.god_nodes(limit=5)
        self.assertTrue(gods_all["god_nodes"])
        self.assertTrue(gods_all["communities"])

        gods_cert = g.god_nodes(limit=5, min_confidence=graph.CONFIDENCE_CERTIFIED)
        self.assertTrue(gods_cert["god_nodes"])
        self.assertTrue(all(n["cert"] > 0 and n["ext"] == 0 and n["inf"] == 0 for n in gods_cert["god_nodes"]))

    def test_shortest_path_prefers_certified_over_inferred_and_respects_min_confidence(self):
        # 2-hop CERTIFIED(비용 0.5+0.5=1.0) vs 1-hop INFERRED(비용 2.5) 경합 시 CERTIFIED 경로 우선 선택 검증
        g = graph.KnowledgeGraph()
        g._upsert_node("G24:A/card", "service", "제도A", confidence=graph.CONFIDENCE_EXTRACTED)
        g._upsert_node("PRE:P1", "prerequisite", "선행조건P1", confidence=graph.CONFIDENCE_CERTIFIED)
        g._upsert_node("LAW:100/제1조", "article", "기초법 제1조", confidence=graph.CONFIDENCE_CERTIFIED)
        # 1홉 직결 INFERRED(2.5)
        g._add_edge("G24:A/card", "LAW:100/제1조", "LINK", graph.CONFIDENCE_INFERRED, evidence="auto")
        # 2홉 CERTIFIED(0.5 + 0.5 = 1.0)
        g._add_edge("G24:A/card", "PRE:P1", "REQUIRES_COND", graph.CONFIDENCE_CERTIFIED, evidence="INQ-901")
        g._add_edge("PRE:P1", "LAW:100/제1조", "LEGAL_BASIS", graph.CONFIDENCE_CERTIFIED, evidence="INQ-901")
        g._finalize()

        p_best = g.shortest_path("제도A", "기초법 제1조")
        self.assertTrue(p_best["found"])
        self.assertEqual(p_best["hops"], 2)
        self.assertEqual(p_best["cost"], 1.0)
        self.assertEqual(p_best["min_confidence"], graph.CONFIDENCE_CERTIFIED)
        self.assertEqual([n["id"] for n in p_best["nodes"]], ["G24:A/card", "PRE:P1", "LAW:100/제1조"])

        # INFERRED-only 경로는 min_confidence=EXTRACTED에서 차단되어야 함
        g._upsert_node("G24:B/card", "service", "제도B", confidence=graph.CONFIDENCE_INFERRED)
        g._add_edge("LAW:100/제1조", "G24:B/card", "DUP_BAN", graph.CONFIDENCE_INFERRED, evidence="cand")
        g._finalize()

        p_inf_ok = g.shortest_path("제도A", "제도B", min_confidence=graph.CONFIDENCE_INFERRED)
        self.assertTrue(p_inf_ok["found"])
        self.assertEqual(p_inf_ok["min_confidence"], graph.CONFIDENCE_INFERRED)

        p_ext_block = g.shortest_path("제도A", "제도B", min_confidence=graph.CONFIDENCE_EXTRACTED)
        self.assertFalse(p_ext_block["found"])

    def test_serve_mcp_graph_tools_hot_reload_and_low_token_footprint(self):
        versions = self.dir / "versions"
        b1 = self.dir / "b1"
        b1.mkdir()
        for k in ("ledger", "view", "cert", "inquiries"):
            src_p = self.fx[k]
            (b1 / src_p.name).write_text(src_p.read_text(encoding="utf-8"), encoding="utf-8")
        certify.promote(b1, versions)

        idx = serve.FTSIndex(
            versions_dir=versions,
            confirmed_dir=self.fx["confirmed_dir"],
            relations_path=self.fx["relations"],
        )
        try:
            # SQLite DB에 FTS5 테이블과 그래프 테이블이 함께 존재하는지 확인
            tables = {
                row[0]
                for row in idx.conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            self.assertTrue({"tags_fts", "units_fts", "graph_nodes", "graph_edges"}.issubset(tables))

            app = serve.MCPApp(idx)
            # 1) graph_god_nodes
            gods = app.call_tool("graph_god_nodes", {"limit": 5})
            self.assertEqual(gods["disclaimer"], DISCLAIMER)
            self.assertNotIn(BANNED_TAG, json.dumps(gods, ensure_ascii=False))
            self.assertLess(len(json.dumps(gods, ensure_ascii=False)), 2500)

            # 2) graph_neighbors
            nbr = app.call_tool("graph_neighbors", {"node": "LAW:001592/제37조/제4항", "hops": 1, "min_confidence": "CERTIFIED"})
            self.assertEqual(nbr["node"]["id"], "LAW:001592/제37조/제4항")
            self.assertTrue(nbr["neighbors"])
            self.assertTrue(all(x["conf"] == "CERTIFIED" for x in nbr["neighbors"]))
            self.assertLess(len(json.dumps(nbr, ensure_ascii=False)), 2000)

            # 3) graph_shortest_path: 제도 → 근거 조문
            sp = app.call_tool("graph_shortest_path", {"source": "가상급여", "target": "LAW:001600/제12조"})
            self.assertTrue(sp["found"])
            self.assertEqual(sp["min_confidence"], "EXTRACTED")
            self.assertIn("LEGAL_BASIS|EXTRACTED", sp["summary"])

            # 4) 입력 검증(BAD_INPUT) 및 기각 항목 차단(NOT_FOUND)
            bad = app.call_tool("graph_neighbors", {"node": "가상급여", "hops": 9})
            self.assertEqual(bad["error"]["code"], "BAD_INPUT")
            rej = app.call_tool("graph_neighbors", {"node": "food#rej"})
            self.assertEqual(rej["error"]["code"], "NOT_FOUND")

            # 5) ACTIVE 핫리로드 시:
            #    (a) inquiries.jsonl의 status='answered' 단독 변조만으로는 CERTIFIED가 발급되지 않음을 검증(P1-4.1)
            b2_raw = self.dir / "b2_raw"
            b2_raw.mkdir()
            for k in ("ledger", "view", "cert", "inquiries"):
                src_p = self.fx[k]
                (b2_raw / src_p.name).write_text(src_p.read_text(encoding="utf-8"), encoding="utf-8")
            b2_inq_raw = cg.load_jsonl(b2_raw / "inquiries.jsonl")
            for p in b2_inq_raw:
                if p["inq_id"] == "INQ-502":
                    p["status"] = "answered"
            _write_jsonl(b2_raw / "inquiries.jsonl", b2_inq_raw)
            g_unverified = graph.KnowledgeGraph.from_governance_dir(
                view_path=b2_raw / "view.jsonl",
                ledger_path=b2_raw / "ledger.jsonl",
                cert_path=b2_raw / "certifications.jsonl",
                inquiries_path=b2_raw / "inquiries.jsonl",
            )
            self.assertEqual(g_unverified.neighbors("INQ-502", min_confidence="CERTIFIED")["neighbors"], [])

            #    (b) 공식 certify.add_certification(INQ-502) + compute_status 후 promote하면 CERTIFIED 반영(P0-1)
            b2 = self.dir / "b2"
            b2.mkdir()
            for k in ("ledger", "tags", "cert", "inquiries"):
                src_p = self.fx[k]
                (b2 / src_p.name).write_text(src_p.read_text(encoding="utf-8"), encoding="utf-8")
            certify.add_certification(
                b2 / "certifications.jsonl",
                b2 / "ledger.jsonl",
                b2 / "tags.jsonl",
                tag_id="INQ-502",
                decision="dispute",
                level="tier_g",
                by="가상부",
                agency_answer="가상급여는 한 해에 한 번 이용권으로 줌",
                agency_fields={"kind": ["VOUCHER"], "period": "YEAR", "amount_form": "FIXED"},
            )
            certify.compute_status(
                b2 / "certifications.jsonl",
                b2 / "ledger.jsonl",
                b2 / "tags.jsonl",
                out_path=b2 / "view.jsonl",
            )
            certify.promote(b2, versions)

            nbr_after = app.call_tool("graph_neighbors", {"node": "INQ-502", "min_confidence": "CERTIFIED"})
            self.assertTrue(nbr_after["neighbors"])
            self.assertTrue(all(x["conf"] == "CERTIFIED" for x in nbr_after["neighbors"]))
        finally:
            idx.close()

        # stdio JSON-RPC 왕복 검증
        proc = subprocess.Popen(
            [sys.executable, str(ROOT / "governance" / "serve.py"), "mcp", "--versions", str(versions)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        try:
            def rpc(mid: int, method: str, params: dict) -> dict:
                assert proc.stdin and proc.stdout
                proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": mid, "method": method, "params": params}) + "\n")
                proc.stdin.flush()
                return json.loads(proc.stdout.readline())

            c_god = rpc(1, "tools/call", {"name": "graph_god_nodes", "arguments": {"limit": 3}})
            self.assertFalse(c_god["result"]["isError"])
            payload = json.loads(c_god["result"]["content"][0]["text"])
            self.assertLessEqual(len(payload["god_nodes"]), 3)

            c_path = rpc(2, "tools/call", {"name": "graph_shortest_path", "arguments": {"source": "가상급여", "target": "가상생활 보장법"}})
            self.assertFalse(c_path["result"]["isError"])
            p_payload = json.loads(c_path["result"]["content"][0]["text"])
            self.assertTrue(p_payload["found"])
        finally:
            if proc.stdin:
                proc.stdin.close()
            if proc.stdout:
                proc.stdout.close()
            proc.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
