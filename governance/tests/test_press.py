#!/usr/bin/env python3
"""보도자료(gov-press-md) 비구속 PRESS 계층 단위·통합 테스트.

대용량 gov-press-md 원본을 저장소에 넣지 않고, 테스트 실행 중 임시 디렉토리에
소규모 합성 보도자료 마크다운 픽스처를 생성해 전 계층(키 스키마·격리·FTS5·그래프·서빙·MCP)을 검증한다.
"""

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

from governance import DISCLAIMER, certify, citation_guard as cg, graph, press_ingest, serve  # noqa: E402
from governance.tests.test_graph import _synthetic_fixture, _write_jsonl  # noqa: E402

BANNED_TAG = "AI " + "\ud310\uc815"


def _make_press_md(
    *,
    news_item_id: str,
    title: str,
    ministry: str,
    approve_date: str,
    body: str,
    attachment_count: int = 0,
    grouping_code: str = "brief",
) -> str:
    url = f"https://www.korea.kr/briefing/pressReleaseView.do?newsId={news_item_id}&call_from=openData"
    return (
        "---\n"
        f'title: "{title}"\n'
        f'ministry: "{ministry}"\n'
        f'approve_date: "{approve_date}"\n'
        f'news_item_id: "{news_item_id}"\n'
        f'grouping_code: "{grouping_code}"\n'
        f'original_url: "{url}"\n'
        f"attachment_count: {attachment_count}\n"
        'source: "policy-briefing-api"\n'
        "---\n\n"
        f"# {title}\n\n"
        f"- 부처: {ministry}\n"
        f"- 배포일: {approve_date}\n"
        f"- NewsItemId: {news_item_id}\n"
        f"- 원문: {url}\n\n"
        "## 본문\n\n"
        f"{body}\n\n"
        "## 출처\n\n"
        "- 정책브리핑 보도자료 API\n"
    )


def _create_synthetic_press_dir(root: Path) -> Path:
    """실제 gov-press-md 구조(data/YYYY/YYYY-MM/YYYY-MM-DD/NNN_부처_제목.md)를 모사한 소규모 픽스처."""
    press_root = root / "gov-press-md-sample"
    day1 = press_root / "data" / "2026" / "2026-05" / "2026-05-20"
    day2 = press_root / "data" / "2026" / "2026-05" / "2026-05-21"
    docs_dir = press_root / "docs"
    day1.mkdir(parents=True)
    day2.mkdir(parents=True)
    docs_dir.mkdir(parents=True)

    # 0) README.md 및 docs/ 파일은 수집에서 자동 제외되어야 함
    (day1 / "README.md").write_text("# 2026-05-20 보도자료 목록\n", encoding="utf-8")
    (docs_dir / "ministry-index.md").write_text("# 부처 인덱스\n", encoding="utf-8")

    # 1) 식품위생법 제37조 해설 보도자료(의도적으로 회-1 인증값과 다른 비공식 문구를 넣어 덮어쓰기 불가 검증)
    (day1 / "001_식품의약품안전처_일반음식점_영업신고_안내.md").write_text(
        _make_press_md(
            news_item_id="900001",
            title="일반음식점 영업신고 절차 현장 설명회 개최",
            ministry="식약처",
            approve_date="05/20/2026 09:30:00",
            body=(
                "식품의약품안전처는 소상공인 편의를 높이기 위해 「식품위생법」 제37조에 따른 "
                "일반음식점 영업신고 절차와 시설기준 준비 요령을 안내하는 현장 설명회를 열었다.\n\n"
                "보도자료 참고 설명에서는 편의상 행정센터 창구 문의로 축약해 소개했으나, "
                "구체적인 신고 접수기관과 법적 효력은 반드시 법령 원문과 소관부처 공식 회신을 따라야 한다."
            ),
        ),
        encoding="utf-8",
    )

    # 2) 가상급여 + 가상생활 보장법 시행 발표 보도자료(복합 부처 정규화 검증)
    (day1 / "002_교육부·복지부_가상급여_지원_확대_시행.md").write_text(
        _make_press_md(
            news_item_id="900002",
            title="가상급여 교육활동지원비 지원 확대 시행 발표",
            ministry="교육부·복지부",
            approve_date="05/20/2026 14:00:00",
            body=(
                "교육부와 보건복지부는 「가상생활 보장법」 제12조에 근거한 가상급여 "
                "교육활동지원비 단가를 인상해 올해부터 확대 시행한다고 밝혔다.\n\n"
                "저소득층 가구의 초중고 학생 학습 지원을 강화하기 위한 취지이며, "
                "초중고 교육비 지원 사업과 함께 안내한다."
            ),
        ),
        encoding="utf-8",
    )

    # 3) 기존 법령·정부24와 무관한 일반 행사 보도자료(선택적 투영 제외 + press_fts 전용 검색 검증)
    (day2 / "001_산림청_위험목_현장시연회.md").write_text(
        _make_press_md(
            news_item_id="900003",
            title="위험목 올바른 작업방법이 산림작업 안전 지킨다",
            ministry="산림청",
            approve_date="05/21/2026 00:23:35",
            body=(
                "산림청 국립산림과학원은 영덕군 산불피해지에서 벌도목방향벌도위험목시연회를 개최하고 "
                "무선 전동식 쐐기와 라이다 기반 위험목 판정 기술을 시연했다. "
                "현장 중심의 안전한 산림작업 체계를 구축해 나가겠다고 밝혔다."
            ),
        ),
        encoding="utf-8",
    )

    # 4) 첨부 의존 스텁 보도자료(is_stub=True → 기본 검색 및 그래프 투영 제외)
    (day2 / "002_식품의약품안전처_식품위생법_첨부스텁.md").write_text(
        _make_press_md(
            news_item_id="900004",
            title="식품위생법 개정 참고자료 안내",
            ministry="식품의약품안전처",
            approve_date="05/21/2026 11:00:00",
            body="「식품위생법」 관련 주요 변경사항입니다. 자세한 내용은 첨부파일을 참고하시기 바랍니다.",
            attachment_count=2,
        ),
        encoding="utf-8",
    )

    # 5) 오파싱 롱테일 부처명('가상현실') + 두 법령(식품위생법·가상생활 보장법) 동시 언급
    #    → AGENCY:가상현실 생성 차단 + 두 법령 간 최단 경로 교량으로 오용되지 않음 검증
    (day2 / "003_가상현실_정책설명_교차언급.md").write_text(
        _make_press_md(
            news_item_id="900005",
            title="민생 현장 정책 동향 브리핑",
            ministry="가상현실",
            approve_date="invalid-date",
            body=(
                "이번 민생 동향 브리핑에서는 「식품위생법」 기반 자영업자 영업신고 현황과 "
                "「가상생활 보장법」 기반 취약계층 교육 지원 사례를 함께 소개했다. "
                "이는 정책 배경 이해를 돕기 위한 단순 참고용 해설 자료이다."
            ),
        ),
        encoding="utf-8",
    )

    return press_root


class TestPressKeySchemaAndParser(unittest.TestCase):
    def test_press_unit_key_and_date_normalization(self):
        self.assertEqual(cg.make_unit_key("PRESS", "156762776", loc="body"), "PRESS:156762776/body")
        self.assertEqual(cg.make_unit_key("PRESS", "156762776", loc="meta"), "PRESS:156762776/meta")
        self.assertEqual(cg.make_unit_key("PRESS", "156762776", loc="para:a1b2c3"), "PRESS:156762776/para:a1b2c3")
        self.assertTrue(cg.is_non_binding_key("PRESS:156762776/body"))
        self.assertTrue(cg.is_non_binding_key("apply_duty::PRESS:156762776/body::S1.기타"))
        self.assertFalse(cg.is_non_binding_key("LAW:001592/제37조/제4항"))

        # 미국식 approve_date(MM/DD/YYYY HH:MM:SS) → ISO YYYY-MM-DD
        self.assertEqual(cg.fmt_date("05/21/2026 00:23:35"), "2026-05-21")
        self.assertEqual(cg.fmt_date("5/3/2026"), "2026-05-03")
        self.assertEqual(cg.fmt_date("20261008"), "2026-10-08")
        self.assertEqual(cg.fmt_date("2026-05-21 12:00:00"), "2026-05-21")

    def test_agency_whitelist_normalization_and_noise_rejection(self):
        self.assertEqual(press_ingest.normalize_agencies("식품의약품안전처"), ["식품의약품안전처"])
        self.assertEqual(press_ingest.normalize_agencies("식약처"), ["식품의약품안전처"])
        self.assertEqual(press_ingest.normalize_agencies("환경부·국토부"), ["환경부", "국토교통부"])
        self.assertEqual(press_ingest.normalize_agencies("교육부, 복지부"), ["교육부", "보건복지부"])
        self.assertEqual(press_ingest.normalize_agencies("산림청(국립산림과학원)"), ["산림청"])
        # 오파싱 롱테일 노이즈 차단
        for noise in ("가상현실", "가입부", "회의실", "미분류", "아동·청", "거래처"):
            self.assertEqual(press_ingest.normalize_agencies(noise), [], msg=f"noise not blocked: {noise}")

    def test_parse_press_dir_stub_and_paragraph_modes(self):
        with tempfile.TemporaryDirectory() as td:
            pdir = _create_synthetic_press_dir(Path(td))
            recs = press_ingest.load_press_dir(pdir)
            self.assertEqual(len(recs), 5)  # README.md, docs/ 제외

            by_id = {r["news_item_id"]: r for r in recs}
            for r in recs:
                self.assertEqual(r["src_type"], "PRESS")
                self.assertEqual(r["source_role"], "context_only")
                self.assertTrue(r["non_binding"])
                self.assertTrue(r["unit_key"].startswith(f"PRESS:{r['news_item_id']}/"))

            self.assertEqual(by_id["900001"]["norm_agency"], "식품의약품안전처")
            self.assertEqual(by_id["900001"]["pub_date"], "2026-05-20")
            self.assertFalse(by_id["900001"]["is_stub"])

            self.assertEqual(by_id["900002"]["agencies"], ["교육부", "보건복지부"])
            self.assertEqual(by_id["900004"]["is_stub"], True)
            # 날짜 형식 오류 시 경로 날짜(2026-05-21) 폴백 + 노이즈 부처명 빈 문자열 정규화
            self.assertEqual(by_id["900005"]["pub_date"], "2026-05-21")
            self.assertEqual(by_id["900005"]["norm_agency"], "")
            self.assertEqual(by_id["900005"]["agencies"], [])

            # 문단 분할 모드(para:<해시6자>) 검증
            para_recs = press_ingest.load_press_dir(pdir, split_paragraphs=True)
            p901 = [r for r in para_recs if r["news_item_id"] == "900001"]
            self.assertEqual(len(p901), 2)
            self.assertTrue(all("/para:" in r["unit_key"] for r in p901))


class TestPressNormativeIsolation(unittest.TestCase):
    def test_citation_guard_and_certify_block_press_from_binding_layers(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            law_rec = {
                "kind": "law_article",
                "src_type": "LAW",
                "doc_id": "001592",
                "law_name": "식품위생법",
                "law_level": "법률",
                "article_no": "37",
                "title": "영업허가 등",
                "effective_date": "20261008",
                "paragraphs": [{"no": "④", "text": "④ 영업을 하려는 자는 시장·군수·구청장에게 신고하여야 한다."}],
            }
            press_rec = {
                "kind": "press_release",
                "news_item_id": "900001",
                "title": "보도자료 전용 문구 테스트",
                "ministry": "식품의약품안전처",
                "approve_date": "05/20/2026 09:30:00",
                "body": "보도자료에만존재하는고유비구속문장입니다.",
            }
            mixed_rows = cg.build_ledger([law_rec, press_rec])
            self.assertTrue(any(r["unit_key"] == "PRESS:900001/body" and r["non_binding"] is True for r in mixed_rows))

            # EvidenceLedger는 PRESS 행을 규범 rows/by_key/locate에서 완전 격리해야 함
            led = cg.EvidenceLedger(mixed_rows)
            self.assertIn("LAW:001592/제37조/제4항", led.by_key)
            self.assertNotIn("PRESS:900001/body", led.by_key)
            self.assertTrue(all(not r["unit_key"].startswith("PRESS:") for r in led.rows))
            self.assertEqual(len(led.context_only_rows), 1)

            # 보도자료에만 있는 문구는 locate()에서 missing 처리되어야 함(근-2 차단)
            where, keys = led.locate("보도자료에만존재하는고유비구속문장입니다", None)
            self.assertEqual(where, "missing")
            self.assertEqual(keys, [])

            # PRESS 단위를 근거로 삼으려는 태그는 근-1 fail + skip_llm_audit=True
            chk_press = cg.check_record(
                led,
                {
                    "tag_id": "press#1",
                    "category": "apply_duty",
                    "unit_key": "PRESS:900001/body",
                    "cite": "보도자료에만존재하는고유비구속문장입니다",
                },
            )
            self.assertEqual(chk_press["mech"], "fail")
            self.assertTrue(chk_press["skip_llm_audit"])
            self.assertTrue(any("비구속" in iss for iss in chk_press["issues"]))

            # certify Layer 3 차단: PRESS 태그 인증 시 ValueError 발생
            ledger_p = _write_jsonl(d / "ledger.jsonl", mixed_rows)
            tags_p = _write_jsonl(
                d / "tags.jsonl",
                [
                    {
                        "tag_id": "press#1",
                        "identity": "apply_duty::PRESS:900001/body::S1.신고의무",
                        "category": "apply_duty",
                        "unit_key": "PRESS:900001/body",
                        "fields": {"kind": "신고(의무)", "receiver": "행정센터"},
                        "cite": "보도자료에만존재하는고유비구속문장입니다",
                        "source": "보도자료",
                        "value": "ok",
                        "cite_check": "sufficient",
                    }
                ],
            )
            cert_p = d / "certifications.jsonl"
            with self.assertRaises(ValueError):
                certify.add_certification(
                    cert_p, ledger_p, tags_p,
                    tag_id="press#1", category="apply_duty",
                    decision="certify", level="tier_g", by="가상부",
                )

            # 수동 변조된 certifications.jsonl이 있더라도 compute_status는 out_of_scope로 격리하고 ~회신 미생성
            _write_jsonl(
                cert_p,
                [
                    {
                        "identity": "apply_duty::PRESS:900001/body::S1.신고의무",
                        "tag_id": "press#1",
                        "category": "apply_duty",
                        "decision": "certify",
                        "level": "tier_g",
                        "by": "가상부",
                        "unit_key": "PRESS:900001/body",
                        "fields": {"kind": "신고(의무)"},
                    }
                ],
            )
            view_rows = certify.compute_status(cert_p, ledger_p, tags_p)
            self.assertEqual(len(view_rows), 1)
            self.assertEqual(view_rows[0]["state"], "out_of_scope")
            self.assertFalse(view_rows[0]["certified"])

    def test_sqlite_check_constraints_enforce_context_only_and_non_binding(self):
        con = sqlite3.connect(":memory:")
        try:
            press_ingest.init_press_sqlite(con)
            with self.assertRaises(sqlite3.IntegrityError):
                con.execute(
                    """INSERT INTO press_docs
                       (unit_key, doc_key, news_item_id, loc, source_role, non_binding)
                       VALUES ('PRESS:1/body', 'PRESS:1', '1', 'body', 'normative', 1)"""
                )
            with self.assertRaises(sqlite3.IntegrityError):
                con.execute(
                    """INSERT INTO press_docs
                       (unit_key, doc_key, news_item_id, loc, source_role, non_binding)
                       VALUES ('PRESS:2/body', 'PRESS:2', '2', 'body', 'context_only', 0)"""
                )
        finally:
            con.close()


class TestPressGraphAndServeIntegration(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.dir = Path(self.td.name)
        self.fx = _synthetic_fixture(self.dir)
        self.press_dir = _create_synthetic_press_dir(self.dir)

    def tearDown(self):
        self.td.cleanup()

    def test_graph_selective_projection_inferred_only_and_god_node_path_isolation(self):
        # 기준 그래프(PRESS 없음)와 PRESS 포함 그래프 비교
        g_base = graph.KnowledgeGraph.from_governance_dir(
            view_path=self.fx["view"],
            ledger_path=self.fx["ledger"],
            cert_path=self.fx["cert"],
            inquiries_path=self.fx["inquiries"],
            confirmed_dir=self.fx["confirmed_dir"],
            relations_path=self.fx["relations"],
        )
        g = graph.KnowledgeGraph.from_governance_dir(
            view_path=self.fx["view"],
            ledger_path=self.fx["ledger"],
            cert_path=self.fx["cert"],
            inquiries_path=self.fx["inquiries"],
            confirmed_dir=self.fx["confirmed_dir"],
            relations_path=self.fx["relations"],
            press_dir=self.press_dir,
        )

        # 1) 선택적 투영: 매칭된 비스텁(900001, 900002, 900005)만 그래프 노드 승격; 미매칭(900003)과 스텁(900004)은 미적재
        self.assertIn("PRESS:900001/body", g.nodes)
        self.assertIn("PRESS:900002/body", g.nodes)
        self.assertIn("PRESS:900005/body", g.nodes)
        self.assertNotIn("PRESS:900003/body", g.nodes)
        self.assertNotIn("PRESS:900004/body", g.nodes)

        # 2) 모든 PRESS 노드·엣지는 반드시 INFERRED + non_binding=True + source_role='context_only'
        for pid in ("PRESS:900001/body", "PRESS:900002/body", "PRESS:900005/body"):
            pnode = g.nodes[pid]
            self.assertEqual(pnode["kind"], "press")
            self.assertEqual(pnode["confidence"], graph.CONFIDENCE_INFERRED)
            self.assertEqual(pnode["state"], "context_only")
            self.assertTrue(pnode["meta"]["non_binding"])
            self.assertEqual(pnode["meta"]["source_role"], "context_only")

        press_edges = [
            e for e in g.edges.values()
            if e["src"].startswith("PRESS:") or e["dst"].startswith("PRESS:")
        ]
        self.assertTrue(press_edges)
        for e in press_edges:
            self.assertEqual(e["confidence"], graph.CONFIDENCE_INFERRED)
            self.assertTrue(e["meta"]["non_binding"])
            self.assertEqual(e["meta"]["source_role"], "context_only")
            self.assertIn(e["rel"], {"EXPLAINS", "ANNOUNCES", "PUBLISHED_BY"})

        # 3) 부처 화이트리스트 검증: 복합부처(교육부·복지부)는 양쪽 공식 기관 연결, '가상현실'은 차단
        self.assertIn(("PRESS:900002/body", "AGENCY:교육부", "PUBLISHED_BY"), g.edges)
        self.assertIn(("PRESS:900002/body", "AGENCY:보건복지부", "PUBLISHED_BY"), g.edges)
        self.assertNotIn("AGENCY:가상현실", g.nodes)

        # 4) 강제 불변식 검증: 외부에서 CERTIFIED로 업서트를 시도해도 PRESS는 INFERRED로 고정
        g._upsert_node("PRESS:900001/body", "press", "변조시도", confidence=graph.CONFIDENCE_CERTIFIED)
        g._add_edge("PRESS:900001/body", "LAW:001592", "EXPLAINS", graph.CONFIDENCE_CERTIFIED)
        self.assertEqual(g.nodes["PRESS:900001/body"]["confidence"], graph.CONFIDENCE_INFERRED)
        self.assertEqual(g.edges[("PRESS:900001/body", "LAW:001592", "EXPLAINS")]["confidence"], graph.CONFIDENCE_INFERRED)

        # 5) neighbors: 기본(include_non_binding=False)은 PRESS 제외, include_non_binding=True일 때만 INFERRED+non_binding=True로 노출
        nbr_default = g.neighbors("LAW:001592/제37조", hops=1, min_confidence=graph.CONFIDENCE_INFERRED, limit=20)
        self.assertFalse(any(n["kind"] == "press" for n in nbr_default["neighbors"]))

        nbr_inf = g.neighbors(
            "LAW:001592/제37조",
            hops=1,
            min_confidence=graph.CONFIDENCE_INFERRED,
            limit=20,
            include_non_binding=True,
        )
        press_nbrs = [n for n in nbr_inf["neighbors"] if n["kind"] == "press"]
        self.assertTrue(press_nbrs)
        self.assertTrue(all(n.get("non_binding") is True and n.get("source_role") == "context_only" for n in press_nbrs))

        nbr_ext = g.neighbors(
            "LAW:001592/제37조",
            hops=1,
            min_confidence=graph.CONFIDENCE_EXTRACTED,
            limit=20,
            include_non_binding=True,
        )
        self.assertFalse(any(n["kind"] == "press" for n in nbr_ext["neighbors"]))

        # 6) God Nodes & Louvain 커뮤니티 격리: kinds=['press'] 우회 호출까지 영구 차단되며,
        #    규범 노드의 degree·w_degree·God Node 점수·communities_meta도 PRESS 유입 전후 100% 불변
        self.assertEqual(g.god_nodes(limit=10, kinds=["press"])["god_nodes"], [])
        self.assertEqual(g_base.communities_meta, g.communities_meta)
        for nid, base_node in g_base.nodes.items():
            self.assertEqual(g.nodes[nid]["degree"], base_node["degree"])
            self.assertAlmostEqual(g.nodes[nid]["w_degree"], base_node["w_degree"], places=6)

        gods_base = g_base.god_nodes(limit=30)
        gods_press = g.god_nodes(limit=30)
        self.assertFalse(any(n["kind"] == "press" for n in gods_press["god_nodes"]))
        base_map = {n["id"]: (n["deg"], n["cert"], n["ext"], n["inf"], n["score"], n["comm"]) for n in gods_base["god_nodes"]}
        press_map = {n["id"]: (n["deg"], n["cert"], n["ext"], n["inf"], n["score"], n["comm"]) for n in gods_press["god_nodes"]}
        self.assertEqual(base_map, press_map)
        self.assertEqual(g_base.modularity_score, g.modularity_score)

        # 7) 최단 경로 격리: PRESS 교량뿐 아니라 PRESS 출발·도착 자체도 include_non_binding=False에서 완전 차단
        sp_norm = g.shortest_path("LAW:001592", "LAW:001600")
        self.assertFalse(sp_norm["found"])
        self.assertFalse(g.shortest_path("PRESS:900001/body", "LAW:001592")["found"])
        self.assertFalse(g.shortest_path("LAW:001592", "PRESS:900001/body")["found"])
        # 명시적으로 include_non_binding=True를 주면 INFERRED 보도자료 교량 확인 가능
        sp_nb = g.shortest_path("LAW:001592", "LAW:001600", include_non_binding=True)
        self.assertTrue(sp_nb["found"])
        self.assertEqual(sp_nb["min_confidence"], graph.CONFIDENCE_INFERRED)
        self.assertIn("PRESS:900005/body", [n["id"] for n in sp_nb["nodes"]])

    def test_serve_fts5_isolation_answerable_citations_and_mcp_tools(self):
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
            press_dir=self.press_dir,
        )
        try:
            # 1) 전용 SQLite 테이블 press_docs / press_fts 생성 확인
            tables = {
                row[0]
                for row in idx.conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            self.assertTrue({"tags_fts", "units_fts", "press_docs", "press_fts", "graph_nodes", "graph_edges"}.issubset(tables))
            self.assertEqual(idx.press_count, 5)

            # 2) 회-1(CERTIFIED) 및 법령 원문(EXTRACTED) 절대 비침해 검증:
            #    보도자료에 '일반음식점 영업신고 행정센터' 문구가 있어도 search() 결과에 PRESS 미혼입 + certified_g 1위 유지
            res, issued, _ = idx.search("일반음식점 영업신고", k=8)
            self.assertTrue(res)
            self.assertEqual(res[0]["state"], "certified_g")
            self.assertEqual(res[0]["tag_id"], "food#1~회신")
            self.assertFalse(any(str(r.get("unit_key") or "").startswith("PRESS:") for r in res))
            self.assertFalse(any(r.get("kind") == "press_context" for r in res))

            # 3) check_answerable 비구속 격리 검증:
            #    보도자료에만 존재하는 '벌도목방향벌도위험목시연회'는 press_fts에는 잡히지만 check_answerable은 반드시 unanswerable!
            press_only_hits = idx.search_press_context("벌도목방향벌도위험목시연회", k=5)
            self.assertEqual(len(press_only_hits), 1)
            self.assertEqual(press_only_hits[0]["unit_key"], "PRESS:900003/body")
            self.assertEqual(press_only_hits[0]["source_role"], "context_only")
            self.assertTrue(press_only_hits[0]["non_binding"])
            self.assertFalse(press_only_hits[0]["binding"])

            ca_press_only = idx.check_answerable("벌도목방향벌도위험목시연회")
            self.assertEqual(ca_press_only["code"], "unanswerable")
            self.assertIsNone(ca_press_only["best_state"])
            self.assertEqual(ca_press_only["matched_tags"], [])
            self.assertEqual(ca_press_only["matched_text"], [])

            # 4) check_citations 비구속 차단: PRESS 항목을 억지로 issued에 넣어도 ok=False
            rep = serve.check_citations(
                "일반음식점 영업신고는 행정센터에 한다 [e1].",
                {
                    "e1": {
                        "kind": "press_context",
                        "unit_key": "PRESS:900001/body",
                        "source_role": "context_only",
                        "non_binding": True,
                        "text": "일반음식점 영업신고는 행정센터 창구 문의",
                    }
                },
            )
            self.assertFalse(rep[0]["ok"])
            self.assertTrue(any("비구속" in iss for iss in rep[0]["issues"]))

            # 5) 보충 컨텍스트 조회(필터·스텁·노드 연계·원문 조회) 검증
            #    스텁(900004)은 기본 제외, include_stubs=True일 때만 노출
            no_stub = idx.search_press_context("첨부파일을 참고", k=5, include_stubs=False)
            self.assertFalse(any(x["news_item_id"] == "900004" for x in no_stub))
            with_stub = idx.search_press_context("첨부파일을 참고", k=5, include_stubs=True)
            self.assertTrue(any(x["news_item_id"] == "900004" and x["is_stub"] for x in with_stub))

            #    부처 필터 및 규범 키 필터
            by_agency = idx.search_press_context("가상급여", k=5, agency="교육부")
            self.assertEqual([x["news_item_id"] for x in by_agency], ["900002"])
            by_target = idx.press_context_for_node("LAW:001592")
            self.assertTrue(any(x["news_item_id"] == "900001" for x in by_target))

            #    MCP 도구 검증
            app = serve.MCPApp(idx)
            # get_evidence로 PRESS 조회 시 NON_BINDING_SOURCE 오류
            ev_err = app.call_tool("get_evidence", {"unit_key": "PRESS:900001/body"})
            self.assertEqual(ev_err["error"]["code"], "NON_BINDING_SOURCE")

            # get_press_context로 PRESS 원문 조회 성공
            pc_get = app.call_tool("get_press_context", {"unit_key": "PRESS:900001"})
            self.assertEqual(pc_get["source_role"], "context_only")
            self.assertTrue(pc_get["non_binding"])
            self.assertEqual(pc_get["context"]["unit_key"], "PRESS:900001/body")
            self.assertIn("현장 설명회", pc_get["context"]["body"])

            # search(include_press_context=True) → results는 규범만([eN]), press_context는 분리 필드([eN] 없음)
            s_both = app.call_tool(
                "search",
                {"query": "일반음식점 영업신고", "k": 5, "include_press_context": True, "press_k": 3, "session_id": "s-press"},
            )
            self.assertEqual(s_both["results"][0]["state"], "certified_g")
            self.assertTrue(s_both["press_context"])
            self.assertEqual(s_both["press_context"][0]["unit_key"], "PRESS:900001/body")
            self.assertNotIn("ref", s_both["press_context"][0])
            # 발급 장부(registry)에 PRESS가 절대 등록되지 않음
            sess_issued = app.registry.resolve(session_id="s-press")
            self.assertFalse(any(str(v.get("unit_key") or "").startswith("PRESS:") for v in sess_issued.values()))

            # search_press_context MCP 도구 검증
            spc = app.call_tool("search_press_context", {"query": "가상급여 지원 확대", "k": 3, "target_key": "G24:999000000003/card"})
            self.assertEqual(spc["disclaimer"], DISCLAIMER)
            self.assertNotIn(BANNED_TAG, json.dumps(spc, ensure_ascii=False))
            self.assertEqual(spc["source_role"], "context_only")
            self.assertTrue(spc["non_binding"])
            self.assertEqual(spc["results"][0]["news_item_id"], "900002")
        finally:
            idx.close()

        # 6) CLI 및 stdio JSON-RPC MCP 왕복 검증
        out_jsonl = self.dir / "press.jsonl"
        out_db = self.dir / "press.db"
        r_in = subprocess.run(
            [
                sys.executable, "-m", "governance.press_ingest", "ingest",
                "--press-dir", str(self.press_dir),
                "--out-jsonl", str(out_jsonl),
                "--out-db", str(out_db),
            ],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            check=True,
        )
        in_payload = json.loads(r_in.stdout)
        self.assertEqual(in_payload["ingested"], 5)
        self.assertEqual(in_payload["source_role"], "context_only")
        self.assertTrue(in_payload["non_binding"])

        r_cli = subprocess.run(
            [
                sys.executable, "-m", "governance.serve", "press-context", "위험목 산림작업",
                "--versions", str(versions),
                "--press-jsonl", str(out_jsonl),
            ],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            check=True,
        )
        cli_payload = json.loads(r_cli.stdout)
        self.assertEqual(cli_payload["results"][0]["news_item_id"], "900003")

        proc = subprocess.Popen(
            [
                sys.executable, str(ROOT / "governance" / "serve.py"), "mcp",
                "--versions", str(versions),
                "--press-jsonl", str(out_jsonl),
            ],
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

            c_spc = rpc(1, "tools/call", {"name": "search_press_context", "arguments": {"query": "가상급여"}})
            self.assertFalse(c_spc["result"]["isError"])
            p_spc = json.loads(c_spc["result"]["content"][0]["text"])
            self.assertTrue(p_spc["non_binding"])
            self.assertEqual(p_spc["results"][0]["news_item_id"], "900002")

            c_ca = rpc(2, "tools/call", {"name": "check_answerable", "arguments": {"query": "벌도목방향벌도위험목시연회"}})
            p_ca = json.loads(c_ca["result"]["content"][0]["text"])
            self.assertEqual(p_ca["code"], "unanswerable")
        finally:
            if proc.stdin:
                proc.stdin.close()
            if proc.stdout:
                proc.stdout.close()
            proc.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
