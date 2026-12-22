"""Release-review regressions for deterministic_bridges.py and graph.py (synthetic data only, no runs/)."""

from __future__ import annotations

import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from governance import deterministic_bridges as db, graph, serve  # noqa: E402


class _TempDirCase(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.tmp = Path(self._td.name)

    def _forms_links(self, laws: dict[str, str], forms: list[tuple], minwon: list[tuple]) -> dict[int, dict]:
        """forms: (law_id, no, branch, title); minwon: (id, name, basis, form column)."""
        f = sqlite3.connect(self.tmp / "forms.db")
        f.executescript(
            "CREATE TABLE laws(law_id, name);"
            "CREATE TABLE forms(law_id, key, no, branch, gubun, title, hwp_url, pdf_url, deleted, text_chars, text);"
        )
        f.executemany("INSERT INTO laws VALUES (?, ?)", laws.items())
        f.executemany(
            "INSERT INTO forms VALUES (?, ?, ?, ?, '서식', ?, '', '', 0, 0, '')",
            [(lid, f"{no}-{br}", no, br, title) for lid, no, br, title in forms],
        )
        f.commit()
        f.close()
        m = sqlite3.connect(self.tmp / "minwon.db")
        m.execute('CREATE TABLE minwon(id INTEGER, "사무명", "근거법령", "신청서")')
        m.executemany("INSERT INTO minwon VALUES (?, ?, ?, ?)", minwon)
        m.commit()
        m.close()
        links, self.summary = db._build_minwon_form_links(self.tmp / "forms.db", self.tmp / "minwon.db")
        return {x["minwon_id"]: x for x in links}

    def _bridges(self, rules: list[tuple], forms: list[tuple] = ()) -> Path:
        """rules: (mst, name, law_key, law_name, art); forms: (id, minwon name, law_key, form title)."""
        p = self.tmp / "bridges.sqlite"
        con = sqlite3.connect(p)
        db._init_bridge_schema(con)
        con.executemany("INSERT OR IGNORE INTO admrul_nodes(mst, name, kind) VALUES (?, ?, '고시')", [r[:2] for r in rules])
        con.executemany(
            "INSERT INTO admrul_law_links(mst, law_key, law_name, law_norm, art, article_key) VALUES (?, ?, ?, ?, ?, ?)",
            [(m, k, n, db.norm_law(n), a, f"{k}/{a}" if a else "") for m, _, k, n, a in rules],
        )
        con.executemany(
            "INSERT INTO minwon_form_links(minwon_id, mw_name, law_key, form_key, form_no, form_title) "
            "VALUES (?, ?, ?, ?, '별지 제1호서식', ?)",
            [(i, n, k, f"k{i}", t) for i, n, k, t in forms],
        )
        con.commit()
        con.close()
        return p

    def _store(self, path: Path) -> db.DeterministicBridgeStore:
        store = db.DeterministicBridgeStore(path)
        self.addCleanup(store.close)
        return store


class RenumberedFormTest(_TempDirCase):
    LAWS = {"000001": "가나사업법 시행규칙"}

    def test_closer_title_in_same_law_replaces_renumbered_form(self) -> None:
        links = self._forms_links(
            self.LAWS,
            [
                ("000001", "0001", "00", "가나사업 청소년 건강진단 신청서"),
                ("000001", "0002", "00", "가나사업 청소년 상담센터 지정신청서"),
            ],
            [(1, "가나사업 청소년 상담센터 지정", "1. 가나사업법 시행규칙(제5조)",
              "가나사업 청소년 상담센터 지정신청서 가나사업법 시행규칙 : 별지서식 1호")],
        )
        self.assertEqual(links[1]["form_title"], "가나사업 청소년 상담센터 지정신청서")
        self.assertEqual(links[1]["match_tier"], "T1R_same_law_closer_title")

    def test_act_mismatch_is_dropped_when_no_closer_form(self) -> None:
        links = self._forms_links(
            self.LAWS,
            [("000001", "0003", "00", "가나사업 영업자 지위승계 신고서")],
            [(1, "가나사업 영업자 휴업, 폐업, 재개업 신고", "1. 가나사업법 시행규칙(제5조)",
              "(휴업, 폐업, 재개업) 신고서 가나사업법 시행규칙 : 별지서식 3호")],
        )
        self.assertEqual(links, {})
        self.assertEqual(self.summary["guard_drops"], {"G2_low_sim_act_mismatch": 1})

    def test_approval_certificate_is_not_an_application_form(self) -> None:
        links = self._forms_links(
            self.LAWS,
            [("000001", "0004", "00", "가나사업법인 업무 설립인가증")],
            [(1, "가나사업법인 업무신고", "1. 가나사업법 시행규칙(제5조)",
              "가나사업법인 업무신고서 가나사업법 시행규칙 : 별지서식 4호")],
        )
        self.assertEqual(links, {})

    def test_long_or_combined_titles_of_the_right_form_are_kept(self) -> None:
        titles = [
            "석면건물 제외 승인 신청서(조사 대상 건물에 해당하지 않게 된 경우, 석면을 모두 제거한 경우, 그 밖의 사유가 있는 경우)",
            "[농업,어업(등록확인서, 증명서, 등록말소확인서)]신청서",
        ]
        links = self._forms_links(
            self.LAWS,
            [("000001", "0001", "00", titles[0]), ("000001", "0002", "00", titles[1]),
             ("000001", "0003", "00", "석면건물 제외(승인, 불승인)통보서")],
            [(1, "석면건물 제외승인 신청", "", "석면건물 제외 승인 신청서 가나사업법 시행규칙 : 별지서식 1호"),
             (2, "농업경영체 증명서 발급 신청", "", "농업(증명서) 신청서 가나사업법 시행규칙 : 별지서식 2호")],
        )
        self.assertEqual({i: x["form_title"] for i, x in links.items()}, {1: titles[0], 2: titles[1]})


class ExplicitLawGuardTest(_TempDirCase):
    def test_unknown_explicit_law_never_falls_back_to_another_law(self) -> None:
        links = self._forms_links(
            {"000001": "수도법 시행규칙"},
            [("000001", "0001", "00", "공사시행 인가 신청서")],
            [
                (1, "공사시행 인가 신청", "1. 하수도법 시행규칙(제5조)", "공사시행 인가 신청서 하수도법 시행규칙 : 별지서식 1호"),
                (2, "공사시행 인가 신청", "1. 수도법 시행규칙(제5조)", "공사시행 인가 신청서 산지관리법 시행규칙 : 별지서식 1호"),
                (3, "공사시행 인가 신청", "1. 수도법 시행규칙(제5조)", "공사시행 인가 신청서 하수도법 시행규칙 : 별지서식 1호"),
                (4, "공사시행 인가 신청", "1. 수도법 시행규칙(제5조)", "공사시행 인가 신청서 수도법 시행규칙 : 별지서식 1호"),
            ],
        )
        self.assertEqual(set(links), {4})

    def test_hanja_gloss_does_not_hide_the_explicit_law(self) -> None:
        links = self._forms_links(
            {"000001": "선박평형수 관리법 시행규칙"},
            [("000001", "0001", "00", "처리업 등록신청서"), ("000001", "0002", "00", "대행기관 협정신청서")],
            [
                (1, "처리업 등록신청", "1. 선박평형수(船舶平衡水) 관리법 시행규칙(제5조)",
                 "처리업 등록신청서 선박평형수(船舶平衡水) 관리법 시행규칙 : 별지서식 1호"),
                (2, "대행기관 협정신청", "1. 선박평형수(船舶平衡水) 관리법 시행규칙(제5조) 2. 선박평형수(船舶平衡水) 관리법(제6조)",
                 "대행기관 협정신청서 선박평형수(船舶平衡水) 관리법 : 별지서식 2호"),
            ],
        )
        self.assertEqual(set(links), {1, 2})


class BuildInputGuardTest(_TempDirCase):
    def test_named_source_must_exist_and_existing_db_survives(self) -> None:
        out = self._bridges([("M1", "가나 기준", "LAW:000001", "가나법", "제1조")])
        before = out.read_bytes()
        with self.assertRaises(FileNotFoundError):
            db.build_bridges_db(out, forms_db=self.tmp / "typo.db", include_repo_catalog=False)
        with self.assertRaises(ValueError):
            db.build_bridges_db(out, include_repo_catalog=False)
        self.assertEqual(out.read_bytes(), before)

    def test_cli_exits_nonzero_on_typo(self) -> None:
        r = subprocess.run(
            [sys.executable, "-m", "governance.deterministic_bridges", "build",
             "--admrul-db", str(self.tmp / "typo.db"), "--out-db", str(self.tmp / "o.sqlite")],
            cwd=ROOT, capture_output=True, text=True, encoding="utf-8",
        )
        self.assertNotEqual(r.returncode, 0)
        self.assertFalse((self.tmp / "o.sqlite").exists())


def _arts(text: str) -> list[tuple[str, str]]:
    return [(law, art) for law, art, _ in db.parse_art1_basis(text)]


class Article1ParserTest(unittest.TestCase):
    def test_every_listed_article_is_kept(self) -> None:
        arts = ["제3조", "제5조", "제7조", "제9조", "제11조", "제13조의2"]
        listed = ", ".join(arts)
        self.assertEqual(
            _arts(f"제1조(목적) 이 고시는 「가나법」 {listed}에 따른다. 제2조(정의) 끝"), [("가나법", a) for a in arts])
        self.assertEqual(
            _arts(f"제1조(목적) 이 고시는 「가나법」 및 같은 법 시행령 {listed}에 따른다. 제2조(정의) 끝")[1:],
            [("가나법 시행령", a) for a in arts])
        self.assertEqual(
            _arts(f'제1조(목적) 이 고시는 「가나법」(이하 "법"이라 한다)에 따라 법 시행규칙 {listed}에서 위임한 사항을 정한다. 제2조(정의) 끝')[1:],
            [("가나법 시행규칙", a) for a in arts])

    def test_ranges_are_expanded_or_marked(self) -> None:
        for word in ("제3조부터 제6조까지", "제3조 내지 제6조"):
            got = _arts(f"제1조(목적) 이 고시는 「가나법」 {word}에 따른다. 제2조(정의) 끝")
            self.assertEqual({a for _, a in got}, {"제3조", "제4조", "제5조", "제6조"}, word)
        self.assertEqual(
            db.expand_articles("제3조의2부터 제5조까지, 제7조"),
            [("제3조의2", "range_endpoint"), ("제5조", "range_endpoint"), ("제7조", "")])

    def test_later_article_citations_do_not_leak(self) -> None:
        head = "제1조(목적) 이 고시는 「가나법」 제3조에 따른 사항을 정함을 목적으로 한다."
        for gap in (
            ' 제1조의2(정의) "차"란 「다라법」 제2조의 차를 말한다.',
            " 제2조 삭제 제3조(적용) 「다라법」 제2조에 따른다.",
            " <개정 2020. 1. 1.> 제2장 구역의 지정 제1조의2(지정) 「다라법」 제2조에 따른다.",
        ):
            self.assertEqual(_arts(head + gap + " 제2조(적용) 끝"), [("가나법", "제3조")], gap)

    def test_titled_citation_inside_article1_is_kept(self) -> None:
        got = _arts(
            "제1조(목적) 이 고시는 「가나법」 제9조(인정서) 및 제19조(연수)에 근거하여 「다라법」 제24조(시험)와 "
            "「마바법」 제5조에 따른 사항을 정한다. 제2조(적용) 끝")
        for want in (("가나법", "제9조"), ("다라법", "제24조"), ("마바법", "제5조")):
            self.assertIn(want, got)


class LookupTest(_TempDirCase):
    def test_exact_rule_name_is_found_in_a_large_bundle(self) -> None:
        rules = [(f"M{i:03d}", f"제{i}기관 예방 및 처리에 관한 규정", "LAW:000001", "가나법", art)
                 for art in ("제31조", "") for i in range(90)]
        rules = [(m + (art and "A"), n, k, ln, art) for m, n, k, ln, art in rules]
        rules.append(("Z1", "바다청 성희롱 예방 및 처리에 관한 규정", "LAW:000001", "가나법", "제31조"))
        rules.append(("Z2", "하늘청 성희롱 예방 및 처리에 관한 규정", "LAW:000001", "가나법", ""))
        store = self._store(self._bridges(rules))
        for key in ({"law_key": "LAW:000001"}, {"law_name": "가나법"}):
            self.assertEqual(store.lookup_admrul(**key, art="제31조", query="바다청 성희롱")[0]["mst"], "Z1")
            self.assertEqual(store.lookup_admrul(**key, query="하늘청 성희롱")[0]["mst"], "Z2")

    def test_article_card_needs_real_overlap(self) -> None:
        store = self._store(self._bridges(
            [("M1", "소방감찰규정", "LAW:000001", "가나법", ""), ("M2", "시설 세부기준", "LAW:000001", "가나법", "제5조")],
            [(1, "보상금 지급 청구", "LAW:000001", "보상금 지급 청구서")],
        ))
        empty = {"admrul": [], "forms": []}
        for q in ("", "신청 방법 안내", "과태료 부과 금액"):
            self.assertEqual(store.enrich_unit_links("LAW:000001/제999조", query=q), empty, q)
        hit = store.enrich_unit_links("LAW:000001/제999조", query="소방감찰 보상금")
        self.assertEqual((len(hit["admrul"]), len(hit["forms"])), (1, 1))
        self.assertEqual(len(store.enrich_unit_links("LAW:000001/제5조")["admrul"]), 1)
        self.assertEqual(len(store.enrich_unit_links("LAW:000001")["forms"]), 1)

    def test_sentence_wording_does_not_decide_the_rule_match(self) -> None:
        store = self._store(self._bridges(
            [("M1", "소음방지를 위한 층간 바닥충격음 차단 구조기준", "LAW:000001", "건축법", "제49조")]))
        for tail in (
            "을 위임하는 조문과 연결된 하위 고시명을 알려 주세요.",
            "을 위임한 조항과 이어진 아래 고시 이름을 가르쳐 주십시오.",
            "의 근거 조항과 그에 딸린 고시 제목이 궁금합니다.",
        ):
            q = "건축법에서 층간 바닥충격음 차단 구조기준" + tail
            self.assertEqual(len(store.search_admrul_by_query(q, serve._query_law_anchors(q))), 1, q)
        for q in ("건축법 건축허가 신청 서류 고시", "건축법에서 바닥 난방 구조기준을 정한 고시가 무엇인지 자세히 설명 부탁드립니다"):
            self.assertEqual(store.search_admrul_by_query(q, ["건축법"]), [], q)

    def test_db_without_bridge_tables_is_unavailable(self) -> None:
        p = self.tmp / "zero.sqlite"
        p.write_bytes(b"")
        self.assertFalse(self._store(p).status()["available"])


def _build(unit_key: str, law: str, category: str, fields: dict, extra: list[tuple[str, str]] = ()) -> graph.KnowledgeGraph:
    ledger = [
        {"unit_key": uk, "law_name": name, "article": uk.split("/")[1], "unit": "조문전체", "text": "본문", "src_type": "LAW"}
        for uk, name in [(unit_key, law), *extra]
    ]
    view = [{"tag_id": "T1", "identity": f"{category}::x", "category": category, "fields": fields,
             "cite": "본문", "value": "ok", "state": "checked", "unit_key": unit_key}]
    return graph.KnowledgeGraph.build(view_rows=view, ledger_rows=ledger, run_louvain=False)


class PenaltyCitationTest(unittest.TestCase):
    UK = "LAW:000001/제90조/조문전체"

    def _penalizes(self, law: str, cited: str) -> set[str]:
        g = _build(self.UK, law, "penalty", {"sanction": "벌금", "cited_article": cited})
        arts = {n.split("/")[1] for n in g.nodes if n.startswith("LAW:000001/") and n.count("/") == 1} - {"제90조"}
        linked = {d.split("/")[1] for (s, d, r) in g.edges if s == self.UK and r == "PENALIZES"}
        self.assertEqual(arts, linked, "no orphan article node may be created")
        return linked

    def test_other_law_citations_are_not_linked_to_own_articles(self) -> None:
        for law, cited, want in (
            ("가나법 시행령", "법 제43조", set()),
            ("가나법 시행규칙", "영 제12조", set()),
            ("가나법 시행규칙", "같은 법 제7조", set()),
            ("다라보안법", "형법 제92조ㆍ제99조 또는 제101조제1항", set()),
            ("다라보안법", "형법 제92조 내지 제95조", set()),
            ("가나법", "제5조, 도로교통법 제44조", {"제5조"}),
            ("가나법", "제27조제2항(독점규제법 제81조제1항 준용), 제28조", {"제27조", "제28조"}),
        ):
            self.assertEqual(self._penalizes(law, cited), want, cited)

    def test_own_law_designators_still_link(self) -> None:
        for law, cited in (
            ("가나법", "이 법 제7조"), ("가나법", "법 제7조"), ("가나에 관한 법률", "법 제7조"),
            ("가나법 시행령", "이 영 제7조"), ("가나법", "가나법 제7조"), ("가나법", "제7조제1항"),
            ("다라법", "형법 제92조 및 이 법 제7조"),
        ):
            self.assertEqual(self._penalizes(law, cited), {"제7조"}, cited)

    def test_range_middle_articles_are_linked(self) -> None:
        want = {f"제{n}조" for n in range(57, 63)}
        for cited in ("제57조부터 제62조까지", "제57조제1항 내지 제62조"):
            self.assertEqual(self._penalizes("가나법", cited), want, cited)
        self.assertEqual(self._penalizes("가나법", "제57조제1항부터 제3항까지, 제60조"), {"제57조", "제60조"})


class UnbracketedStatuteTest(unittest.TestCase):
    UK = "LAW:000001/제2조/조문전체"

    def _cites(self, ref: str, extra: list[tuple[str, str]] = ()) -> set[str]:
        g = _build(self.UK, "가나법", "law_defs", {"term": "가", "ref": ref}, extra)
        return {d for (s, d, r) in g.edges if s == self.UK and r.startswith("CITES_")}

    def test_truncated_or_non_statute_names_make_no_node(self) -> None:
        for ref in ("도시 및 주거환경정비법 제2조", "통계적 추정방법 제3조", "산정기준 및 적용방법 등에 관한 고시",
                    "국가보훈부 소관 비영리법인의 설립"):
            self.assertEqual(self._cites(ref), set(), ref)

    def test_ledger_name_wins_by_longest_match(self) -> None:
        extra = [("LAW:000002/제45조/조문전체", "화물자동차 운수사업법"), ("LAW:000003/제2조/조문전체", "도시 및 주거환경정비법")]
        self.assertEqual(self._cites("화물자동차 운수사업법 제45조제1항", extra), {"LAW:000002/제45조"})
        self.assertEqual(self._cites("도시 및 주거환경정비법 제2조", extra), {"LAW:000003/제2조"})

    def test_full_names_outside_the_ledger_are_kept(self) -> None:
        for ref, want in (
            ("화물자동차 운수사업법 제45조", {"LAW_REF:화물자동차운수사업법"}),
            ("관련 도로교통법 제2조", {"LAW_REF:도로교통법"}),
            ("장기이식법 제14조 및 인체조직법 제7조의2", {"LAW_REF:장기이식법", "LAW_REF:인체조직법"}),
            ("장기이식법과 인체조직법", {"LAW_REF:장기이식법", "LAW_REF:인체조직법"}),
            ("보조금법 시행령 제15조", {"LAW_REF:보조금법시행령"}),
        ):
            self.assertEqual(self._cites(ref), want, ref)


class GraphBridgeInputTest(_TempDirCase):
    def test_truncated_links_are_counted(self) -> None:
        p = self._bridges(
            [(f"M{i}", f"규정{i}", "LAW:000001", "가나법", "") for i in range(5)],
            [(i, f"민원{i}", "LAW:000001", f"서식{i}") for i in range(4)],
        )
        g = graph.KnowledgeGraph()
        g._upsert_node("LAW:000001", "law", "가나법", src_type="LAW", confidence="EXTRACTED")
        counts = db.attach_bridges_to_graph(g, p, max_per_node=3)
        self.assertEqual((counts["admrul_links_truncated"], counts["form_links_truncated"]), (2, 1))

    def test_graph_cli_rejects_a_missing_named_bridges_db(self) -> None:
        for name in ("ledger.jsonl", "view.jsonl"):
            (self.tmp / name).write_text("", encoding="utf-8")
        r = subprocess.run(
            [sys.executable, "-m", "governance.graph", "build", "--view", str(self.tmp / "view.jsonl"),
             "--ledger", str(self.tmp / "ledger.jsonl"), "--bridges-db", str(self.tmp / "none.sqlite")],
            cwd=ROOT, capture_output=True, text=True, encoding="utf-8",
        )
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("--bridges-db", r.stderr)


if __name__ == "__main__":
    unittest.main()
