#!/usr/bin/env python3
"""법령해석례(EXPC)·중앙부처 1차 해석(CGM) 4대 고도화 단위·통합 테스트.

외부 대용량 expc.db 없이 임시 SQLite 픽스처만으로 전 계층을 검증한다:
  1. 법령·조문 인용 정규화 파서, 약칭·같은법 추적, 권위 등급(moleg_expc vs ministry_cgm) 분리
  2. LAW ↔ EXPC/CGM 양방향 그래프 연결, SQLite 라운드트립, 기존 규범/PRESS/citation_guard 불변조건 유지
  4. 해석 God Nodes(현장 혼선 조문) 추출 및 8대 경계 사례 루브릭 추출 검증
"""

from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from governance import (  # noqa: E402
    certify,
    citation_guard as cg,
    expc_god_nodes,
    expc_ingest as ei,
    expc_rubric,
    graph,
)
from governance.tests.test_graph import _synthetic_fixture, _write_jsonl  # noqa: E402


def _create_synthetic_expc_db(db_path: Path) -> Path:
    """법제처(expc) + 중앙부처(cgm_expc) 혼합 합성 expc.db 픽스처를 생성한다."""
    con = sqlite3.connect(str(db_path))
    con.executescript("""
        CREATE TABLE bodies (
            target TEXT NOT NULL,
            serial_no TEXT NOT NULL,
            doc_key TEXT NOT NULL,
            title TEXT,
            case_no TEXT,
            interp_date TEXT,
            interp_org TEXT,
            inquiry_org TEXT,
            query_summary TEXT,
            answer TEXT,
            reason TEXT,
            related_laws TEXT,
            sha256 TEXT NOT NULL,
            PRIMARY KEY (target, serial_no)
        );
    """)
    rows = [
        # 1) 법제처 EXPC: 꺾쇠 인용 + 문서내 약칭 + 같은 법 제N조 추적 + 의무 vs 재량 경계
        (
            "expc", "900001", "EXPC:900001",
            "민원인 - 일반음식점 영업신고 시 시설기준을 갖추어 반드시 신고하여야 하는지 여부(「식품위생법」 제37조 등 관련)",
            "26-0101", "20260410", "법제처", "민원인",
            "「식품위생법」(이하 “법”이라 함) 제37조제4항에 따라 영업을 하려는 자는 대통령령으로 정하는 바에 따라 신고하여야 하는바, 같은 법 제36조의 시설기준을 미리 갖추어야 하는지?",
            "이 사안의 경우, 「식품위생법」 제37조제4항에 따른 영업신고는 같은 법 제36조의 시설기준을 갖추어 반드시 신고하여야 합니다.",
            "「식품위생법」 제37조제4항 및 같은 법 시행령 제25조에서는 영업신고의 요건을 명시하고 있습니다.",
            "",
            "sha001",
        ),
        # 2) 법제처 EXPC: 아날로그 직접출석·전자적 방법 대체 불가 경계
        (
            "expc", "900002", "EXPC:900002",
            "민원인 - 조합규약에 총회 의결 시 직접 출석 요건의 예외를 전자적 방법으로 둘 수 있는지 여부(「주택법 시행령」 제20조 등 관련)",
            "25-0202", "20250615", "법제처", "민원인",
            "「주택법 시행령」 제20조제4항의 직접 출석 요건을 조합규약으로 전자적 방법에 의한 의결로 대체할 수 있는지?",
            "감염병 조치 등 법령상 명시적 예외 없이 전자적 방법으로 직접 출석을 대체하는 규정을 조합규약에 둘 수 없습니다.",
            "「주택법 시행령」 제20조제4항은 조합원의 직접 출석을 원칙으로 규정하고 있습니다.",
            "",
            "sha002",
        ),
        # 3) 중앙부처 CGM: 오염된 related_laws 접두어('경우에는...') 정제 + 기한/면제 경계
        (
            "moisCgmExpc", "800001", "CGM:moisCgmExpc:800001",
            "취득세 감면 신청 기한이 경과한 경우 감면 적용 여부",
            "지방세과-101", "20250301", "행정안전부", "민원인",
            "지방세법 시행규칙 제48조제1항에 따른 서류를 기한 내에 제출하지 못한 경우 감면 여부 문의(연락처 010-1234-5678, test@example.com)",
            "법정 신고 기한이 경과한 경우에도 실질 요건을 충족하면 경정청구로 감면을 적용받을 수 있습니다.",
            "",
            "경우에는지방세법시행규칙 제48조제1항",
            "sha003",
        ),
        # 4) 중앙부처 CGM: 비꺾쇠 공식 약칭('공유재산법 제20조') + 같은 조문 복수 해석으로 God Node 형성
        (
            "moisCgmExpc", "800002", "CGM:moisCgmExpc:800002",
            "공유재산법 제20조 사용허가 면제 및 갱신 기간 연장 여부",
            "공유재산과-202", "20260115", "행정안전부", "경기도",
            "공유재산법 제20조에 따라 행정재산 사용허가를 받은 자가 기간이 만료되기 전에 연장을 신청한 경우 반드시 허가하여야 하는지?",
            "사용허가 갱신은 행정재산의 목적에 장애가 없는 범위에서 재량으로 판단하여야 합니다.",
            "",
            "",
            "sha004",
        ),
        # 5) 중앙부처 CGM: 식품위생법 제37조 중복 축적(God Node 시험용)
        (
            "mfdsCgmExpc", "800003", "CGM:mfdsCgmExpc:800003",
            "일반음식점 영업신고 변경신고 대상 및 서면 제출 여부",
            "", "20260520", "식품의약품안전처", "민원인",
            "식품위생법 제37조 영업신고 후 영업장 면적 변경 시 서면 또는 전자문서로 변경신고를 하여야 하는지?",
            "영업장 면적 변경은 변경신고 대상에 해당하며 전자문서로도 제출할 수 있습니다.",
            "",
            "「식품위생법」 제37조(영업허가 등)",
            "sha005",
        ),
        # 6) 중앙부처 CGM: G24 서비스명 직접 매칭 테스트용
        (
            "msitCgmExpc", "800004", "CGM:msitCgmExpc:800004",
            "가상 통신요금 할인 방식 안내",
            "", "20260701", "과학기술정보통신부", "민원인",
            "가상 통신요금 할인 한도 안내 요청",
            "할인 대상자는 매월 한도 안에서 요금을 할인받습니다.",
            "",
            "",
            "sha006",
        ),
        # 7) 중앙부처 CGM: 인력상주·전담 아날로그 규제 사례
        (
            "moelCgmExpc", "800005", "CGM:moelCgmExpc:800005",
            "안전관리자 전담 배치 및 겸직금지 위반 여부 질의",
            "", "20250910", "고용노동부", "민원인",
            "상시근로자 300명 이상 사업장의 안전관리자가 다른 직무를 겸직할 수 있는지 여부",
            "산업안전보건법 제17조 및 시행령 제16조에 따라 전담 안전관리자는 원칙적으로 겸직할 수 없습니다.",
            "",
            "산업안전보건법 제17조 / 산업안전보건법 시행령 제16조",
            "sha007",
        ),
        # 8) 미매칭 일반 FAQ 사례
        (
            "molegCgmExpc", "800006", "CGM:molegCgmExpc:800006",
            "불편법령 개선의견 접수 절차 안내",
            "", "20250105", "법제처", "민원인",
            "불편법령 개선의견은 어디로 제출하면 되나요?",
            "국민참여입법센터 누리집을 통해 온라인으로 제출할 수 있습니다.",
            "",
            "",
            "sha008",
        ),
    ]
    con.executemany(
        """INSERT INTO bodies
           (target, serial_no, doc_key, title, case_no, interp_date, interp_org, inquiry_org,
            query_summary, answer, reason, related_laws, sha256)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        rows,
    )
    con.commit()
    con.close()
    return db_path


class TestExpcCitationParserAndCatalog(unittest.TestCase):
    def _catalog(self) -> ei.StatuteCatalog:
        cat = ei.StatuteCatalog()
        cat.register_law("001805", "식품위생법")
        cat.register_law("004097", "식품위생법 시행령")
        cat.register_law("004949", "주택법 시행령")
        cat.register_law("005078", "지방세법 시행규칙")
        cat.register_law("009490", "공유재산 및 물품 관리법")
        cat.register_law("001766", "산업안전보건법")
        cat.register_law("003786", "산업안전보건법 시행령")
        cat.load_builtin_aliases()
        cat.build_indexes()
        return cat

    def test_authority_tier_and_date_normalization(self):
        self.assertEqual(ei.classify_authority("expc"), ("expc", "EXPC", "official_expc", "moleg_expc", 2))
        self.assertEqual(ei.classify_authority("moelCgmExpc"), ("cgm_expc", "CGM", "ministry_cgm_expc", "ministry_cgm", 1))
        self.assertEqual(ei.normalize_interp_date("20261021"), ("2026-10-21", 2026))
        self.assertEqual(ei.normalize_interp_date("2024-08-30"), ("2024-08-30", 2024))
        self.assertEqual(ei.normalize_interp_date(""), ("", 0))

    def test_noisy_related_laws_and_same_law_tracking(self):
        cat = self._catalog()
        # 1) 오염 접두어 정제('경우에는지방세법시행규칙 제48조제1항' -> LAW:005078/제48조)
        cites_noisy, reason = ei.extract_statute_citations(
            {"title": "감면 질의", "related_laws": "경우에는지방세법시행규칙 제48조제1항", "query_summary": "", "answer": "", "reason": ""},
            cat,
        )
        self.assertEqual(reason, "")
        self.assertTrue(any(c["article_key"] == "LAW:005078/제48조" and c["catalog_matched"] for c in cites_noisy))

        # 2) 꺾쇠 + 문서내 약칭 + 같은 법 / 같은 법 시행령 추적
        cites_same, _ = ei.extract_statute_citations(
            {
                "title": "영업신고(「식품위생법」 제37조 관련)",
                "related_laws": "",
                "query_summary": "「식품위생법」(이하 “법”이라 함) 제37조제4항 및 같은 법 제36조와 같은 법 시행령 제25조",
                "answer": "",
                "reason": "",
            },
            cat,
        )
        akeys = {c["article_key"] for c in cites_same}
        self.assertIn("LAW:001805/제37조", akeys)
        self.assertIn("LAW:001805/제36조", akeys)
        self.assertIn("LAW:004097/제25조", akeys)

        # 3) 비꺾쇠 공식 약칭('공유재산법 제20조' -> LAW:009490/제20조)
        cites_alias, _ = ei.extract_statute_citations(
            {"title": "공유재산법 제20조 사용허가 질의", "related_laws": "", "query_summary": "", "answer": "", "reason": ""},
            cat,
        )
        self.assertTrue(any(c["article_key"] == "LAW:009490/제20조" for c in cites_alias))

        # 4) 미매칭 일반 FAQ 분류
        cites_none, unmatched_r = ei.extract_statute_citations(
            {"title": "누리집 이용 방법 안내", "related_laws": "", "query_summary": "어디서 제출하나요?", "answer": "온라인으로 제출합니다.", "reason": ""},
            cat,
        )
        self.assertEqual(cites_none, [])
        self.assertEqual(unmatched_r, "general_policy_or_faq")

    def test_pii_sanitization(self):
        dirty = "담당자 연락처 010-1234-5678 / 02-1234-5678 / test@example.com / 900101-1234567"
        clean = ei.sanitize_public_text(dirty)
        self.assertNotIn("010-1234-5678", clean)
        self.assertNotIn("test@example.com", clean)
        self.assertNotIn("900101-1234567", clean)


class TestExpcGraphAndIsolationInvariants(unittest.TestCase):
    def test_evidence_ledger_isolates_official_interp_rows(self):
        self.assertTrue(cg.is_official_interp_key("EXPC:344117"))
        self.assertTrue(cg.is_official_interp_key("CGM:moelCgmExpc:12345"))
        self.assertFalse(cg.is_official_interp_key("LAW:001805/제37조"))
        self.assertFalse(cg.is_non_binding_key("EXPC:344117"))

        ledger = cg.EvidenceLedger([
            {"unit_key": "LAW:001805/제37조/제4항", "doc": "LAW:001805", "article": "제37조", "text": "영업을 하려는 자는 신고하여야 한다."},
            {"unit_key": "EXPC:900001", "doc_key": "EXPC:900001", "src_type": "EXPC", "source_role": "official_interpretation", "text": "반드시 신고하여야 합니다."},
        ])
        self.assertEqual(len(ledger.rows), 1)
        self.assertEqual(len(ledger.official_interp_rows), 1)
        self.assertNotIn("EXPC:900001", ledger.by_key)
        self.assertIn("EXPC:900001", ledger.official_interp_by_key)

    def test_bidirectional_graph_and_non_distortion_of_normative_graph(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fx = _synthetic_fixture(root)
            g_base = graph.KnowledgeGraph.from_governance_dir(
                view_path=fx["view"],
                ledger_path=fx["ledger"],
                cert_path=fx["cert"],
                inquiries_path=fx["inquiries"],
            )
            base_deg = g_base.nodes["LAW:001592/제37조"]["degree"]

            dbp = _create_synthetic_expc_db(root / "expc.db")
            g_ext = graph.KnowledgeGraph.from_governance_dir(
                view_path=fx["view"],
                ledger_path=fx["ledger"],
                cert_path=fx["cert"],
                inquiries_path=fx["inquiries"],
                expc_db=dbp,
            )
            st = g_ext.stats()
            self.assertEqual(st["expc_nodes"], 2)
            self.assertGreaterEqual(st["cgm_nodes"], 4)
            self.assertGreater(st["interp_edges"], 0)

            # 기존 규범 노드(식품위생법 제37조) degree 비왜곡 및 신규 LAW_REF 추가 외 기존 구조 보존 검증
            self.assertEqual(g_ext.nodes["LAW:001592/제37조"]["degree"], base_deg)

            # 양방향 엣지 확인 (EXPC:900001 <-> 식품위생법 제37조)
            expc_node = g_ext.nodes["EXPC:900001"]
            self.assertEqual(expc_node["kind"], "expc")
            self.assertEqual(expc_node["meta"]["authority_tier"], "moleg_expc")
            self.assertEqual(expc_node["meta"]["authority_rank"], 2)

            fwd_edges = [e for e in g_ext.edges.values() if e["src"] == "EXPC:900001" and e["rel"] == "INTERPRETS_ARTICLE"]
            rev_edges = [e for e in g_ext.edges.values() if e["dst"] == "EXPC:900001" and e["rel"] == "HAS_INTERPRETATION"]
            self.assertTrue(len(fwd_edges) >= 1)
            self.assertEqual(len(fwd_edges), len(rev_edges))

            # interpretation_god_nodes() 동작 검증
            igods = g_ext.interpretation_god_nodes(limit=5, level="article")
            self.assertTrue(len(igods) >= 1)
            self.assertEqual(igods[0]["expc_count"] + igods[0]["cgm_count"], igods[0]["total_interps"])

            # SQLite 라운드트립 및 SQLiteGraphBackend 검증
            sdb = root / "graph.db"
            con = sqlite3.connect(str(sdb))
            g_ext.save_sqlite(con)
            backend = graph.SQLiteGraphBackend(con)
            bst = backend.stats()
            self.assertEqual(bst["expc_nodes"], st["expc_nodes"])
            self.assertEqual(bst["cgm_nodes"], st["cgm_nodes"])
            self.assertEqual(bst["interp_edges"], st["interp_edges"])
            con.close()


class TestExpcIndexGodNodesAndRubric(unittest.TestCase):
    @unittest.skipUnless((ROOT / "data" / "confirmed" / "manifest.json").is_file(), "tag data pack (data/confirmed) is not installed")
    def test_end_to_end_pipeline_on_synthetic_db(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            raw_db = _create_synthetic_expc_db(root / "expc.db")
            idx_db = root / "expc_index.db"
            stats_p = root / "stats.json"

            # 1) build_expc_index_db
            stats = ei.build_expc_index_db(
                raw_db,
                idx_db,
                include_repo_catalog=True,
                out_stats=stats_p,
            )
            self.assertEqual(stats["totals"]["documents"], 8)
            self.assertEqual(stats["by_authority_tier"]["moleg_expc"]["total"], 2)
            self.assertEqual(stats["by_authority_tier"]["moleg_expc"]["matched_article"], 2)
            self.assertEqual(stats["by_authority_tier"]["ministry_cgm"]["total"], 6)
            self.assertTrue(stats_p.exists())

            # 양방향 조회 확인
            con = sqlite3.connect(f"file:{idx_db}?mode=ro", uri=True)
            food_hits = ei.lookup_interpretations_by_law(con, "LAW:001805/제37조")
            self.assertEqual(len(food_hits), 2)
            self.assertEqual(food_hits[0]["authority_tier"], "moleg_expc")  # 법제처 최우선 정렬
            search_hits = ei.search_expc_sqlite(con, "직접 출석 전자적 방법")
            self.assertTrue(any(h["doc_key"] == "EXPC:900002" for h in search_hits))
            con.close()

            # 2) God Nodes 분석
            gn_json = root / "god_nodes.json"
            gn_md = root / "god_nodes.md"
            gn_rep = expc_god_nodes.analyze_god_nodes(idx_db, out_json=gn_json, out_md=gn_md)
            self.assertEqual(gn_rep["overview"]["total_documents"], 8)
            self.assertTrue(any(a["node_key"] == "LAW:001805/제37조" for a in gn_rep["top_article_god_nodes"]))
            self.assertTrue(gn_json.exists() and gn_md.exists())

            # 3) 경계 사례 루브릭 추출 (PII 마스킹 포함 검증)
            rb_jsonl = root / "rubric.jsonl"
            rb_sum = root / "rubric_summary.json"
            recs, summary = expc_rubric.extract_rubric_cases(
                idx_db,
                per_category=4,
                min_cgm_per_category=2,
                out_jsonl=rb_jsonl,
                out_summary=rb_sum,
            )
            self.assertGreaterEqual(len(recs), 4)
            self.assertEqual(summary["boundary_categories"], 8)
            raw_jsonl = rb_jsonl.read_text(encoding="utf-8")
            self.assertNotIn("010-1234-5678", raw_jsonl)
            self.assertNotIn("test@example.com", raw_jsonl)


class TestRepoGeneratedArtifactsIntegrity(unittest.TestCase):
    """저장소에 생성된 실제 51,291건 기반 산출물의 구조·정합성을 검증한다."""

    def test_generated_reports_and_criteria_exist_and_valid(self):
        stats_p = ROOT / "data" / "governance" / "expc_link_stats.json"
        if stats_p.exists():
            d = json.loads(stats_p.read_text(encoding="utf-8"))
            self.assertEqual(d["totals"]["documents"], 51291)
            self.assertEqual(d["by_authority_tier"]["moleg_expc"]["total"], 8998)
            self.assertEqual(d["by_authority_tier"]["ministry_cgm"]["total"], 42293)
            self.assertGreater(d["by_authority_tier"]["moleg_expc"]["matched_article_rate"], 0.98)

        gn_p = ROOT / "data" / "governance" / "expc_god_nodes_report.json"
        if gn_p.exists():
            d = json.loads(gn_p.read_text(encoding="utf-8"))
            self.assertEqual(d["overview"]["total_documents"], 51291)
            self.assertGreaterEqual(len(d["top_article_god_nodes"]), 10)

        rb_p = ROOT / "data" / "governance" / "expc_rubric_cases.jsonl"
        if rb_p.exists():
            rows = cg.load_jsonl(rb_p)
            self.assertEqual(len(rows), 128)
            self.assertTrue(all(r["source_role"] == "official_interpretation" for r in rows))


if __name__ == "__main__":
    unittest.main()
