#!/usr/bin/env python3
"""검색 안내의 정직성, 사용자 자료 구분, 지역 질의의 전국 카드 회귀 시험. 법령·지침은 모두 가상이며 runs/ 없이 돈다."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from governance import certify, serve  # noqa: E402
from governance import citation_guard as cg  # noqa: E402
from governance.tests.test_release_fixes_serve import _tag, _unit  # noqa: E402

ANSWER_NOW = "카드로 답이 되면"
FORM_UK = "LAW:980001/제4조"
SOIL_UK = "LAW:980002/제8조"
FINE_UK = "LAW:980003/제40조"
GUIDE_UK = "GUIDE:BS01/제1조"
PLAIN_UK = "GUIDE:NA01/제1조"
PLAIN2_UK = "GUIDE:NA01/제2조"
SERVICE_UK = "G24:980000000001/card"
ISLAND_UK = "LAW:980004/제7조"
MATCH_UK = "GUIDE:NA02/제1조"
PLAIN_WORD_UK = "GUIDE:NA03/제1조"
BUSAN_UK = "GUIDE:BS02/제1조"
DUTY_UK = "DOC:별나라공무원복무규정:제1조/제1조"
DECREE_UK = "별나라공무원수당규정/제1조/본문"
LEDGER = [
    _unit(FORM_UK, "모래채취 가상법 시행규칙", "제4조", "신청서에는 이름, 생년월일, 전화번호, 주소를 적고 첨부 서류를 붙여 제출한다."),
    _unit(SOIL_UK, "흙지킴 가상법 시행령", "제8조", "주유소 설치자는 토양오염검사를 받아야 하는 시설을 신고하여야 한다."),
    _unit(FINE_UK, "이웃등록 가상법", "제40조", "거짓으로 등록한 사람에게는 과태료를 부과하고 수수료는 면제하지 않는다."),
    _unit(GUIDE_UK, "부산광역시 강서구 보행보조기 지원 지침", "제1조", "만 70세 이상 어르신에게 보행보조기 구입비를 지원한다.", "subsidy_notice"),
    _unit(PLAIN_UK, "별나라 안경 지원 지침", "제1조", "학생에게 별나라 안경 구입비를 지원한다.", "subsidy_notice"),
    _unit(PLAIN2_UK, "별나라 안경 지원 지침", "제2조", "별나라 안경은 한 해 한 번만 지원한다.", "subsidy_notice"),
    _unit(SERVICE_UK, "먼길별구경비", "card", "[서비스명] 먼길별구경비 [소관기관명] 가상부 [지원내용] 교통비 지급", "정부24", "가상부")
    | {"unit": "card"},
    _unit(ISLAND_UK, "제주특별자치도 바람마을 조성 특별법", "제7조", "풍차 임대료는 매년 10월까지 내야 한다."),
    _unit(MATCH_UK, "경기 둔화 대응 열기구 지원 지침", "제1조", "열기구 업체에 열기구 정비비를 지원한다.", "guide", "중소벤처기업부"),
    _unit(PLAIN_WORD_UK, "생활체육 경기 심판복 지원 지침", "제1조", "심판복 구입비를 지원한다.", "guide", ""),
    _unit(BUSAN_UK, "부산 갈매기집 지원 지침", "제1조", "갈매기집 수리비를 지원한다.", "guide", ""),
    _unit(DUTY_UK, "별나라공무원 복무규정", "제1조", "별나라공무원은 달맞이휴가를 미리 신청하여야 한다.", "guide", ""),
    _unit("LAW:980005/제1조", "별나라공무원 수당규정", "제1조", "별나라공무원에게 야간비행수당을 지급한다.", "대통령령")
    | {"unit_key": DECREE_UK, "doc": "별나라공무원수당규정"},
]
VIEW = [
    _tag("guide#1", GUIDE_UK, "reviewed", "만 70세 이상 어르신에게 보행보조기 구입비를 지원한다.", "부산광역시 강서구 보행보조기 지원 지침 제1조"),
    _tag("guide#2", PLAIN_UK, "reviewed", "학생에게 별나라 안경 구입비를 지원한다.", "별나라 안경 지원 지침 제1조"),
    _tag("guide#3", PLAIN2_UK, "draft", "별나라 안경 해외여행비 900만원을 전액 지원한다.", "별나라 안경 지원 지침 제2조") | {"mech": "fail"},
    _tag("INQ-9801", SERVICE_UK, "certified_g", "ref: INQ-9801 | 별을 보러 먼 언덕까지 걸어간 사람에게 지급.", "소관부처 회신 INQ-9801 (가상부)")
    | {"human_key": "G24:먼길별구경비/card", "source_cite": "[서비스명] 먼길별구경비 [지원내용] 교통비 지급"},
    _tag("guide#4", MATCH_UK, "reviewed", "열기구 업체에 열기구 정비비를 지원한다.", "경기 둔화 대응 열기구 지원 지침 제1조"),
    _tag("guide#5", PLAIN_WORD_UK, "reviewed", "심판복 구입비를 지원한다.", "생활체육 경기 심판복 지원 지침 제1조"),
    _tag("guide#6", BUSAN_UK, "reviewed", "갈매기집 수리비를 지원한다.", "부산 갈매기집 지원 지침 제1조"),
    _tag("guide#7", DUTY_UK, "reviewed", "별나라공무원은 달맞이휴가를 미리 신청하여야 한다.", "별나라공무원 복무규정 제1조"),
    _tag("guide#8", DECREE_UK, "reviewed", "별나라공무원에게 야간비행수당을 지급한다.", "별나라공무원 수당규정 제1조"),
]


class HonestSearch(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        root = Path(cls._tmp.name)
        build, cls.versions = root / "build", root / "versions"
        build.mkdir()
        for name, rows in (("ledger", LEDGER), ("view", VIEW), ("certifications", []), ("inquiries", [])):
            (build / f"{name}.jsonl").write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
        certify.promote(build, cls.versions, max_fail=0.5)
        cls.idx = serve.FTSIndex(versions_dir=cls.versions, canonical_root=root / "none", canonical_manifest=root / "none.json")
        cls.app = serve.MCPApp(cls.idx)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.idx.close()
        cls._tmp.cleanup()

    def search(self, query: str, **kw) -> dict:
        return self.idx.search_4tier(query, max_tokens=4000, **kw)

    def keys(self, query: str, **kw) -> dict[str, dict]:
        return {c["unit_key"]: c for c in self.search(query, **kw)["results"]}


class SubjectTest(HonestSearch):
    """BB-01"""

    def test_subject_in_no_card_withholds_the_answer_now_line(self) -> None:
        for query, subject in (("유니콘 등록 과태료", "유니콘"), ("잠수함 등록 수수료 면제", "잠수함"), ("눈썰매장은 등록해야 하나요 과태료", "눈썰매장")):
            out = self.search(query)
            self.assertTrue(out["results"], query)
            self.assertIn(subject, out["missing_terms"], query)
            self.assertTrue(out["subject_missing"], query)
            text = serve.format_fact_cards_text(out, repeat_overlap=1.0)
            self.assertIn(f"'{subject}'", text)
            for phrase in (ANSWER_NOW, "[완결]", "바로 답변하세요"):
                self.assertNotIn(phrase, text, query)

    def test_known_subject_keeps_the_answer_now_line(self) -> None:
        for query in ("토양오염검사 받아야 하는 시설", "토양 오염검사 시설 신고", "별나라안경 지원"):
            out = self.search(query)
            self.assertEqual((out["missing_terms"], out["subject_missing"]), ([], False), query)
            self.assertIn(ANSWER_NOW, serve.format_fact_cards_text(out))

    def test_side_word_is_named_without_blocking_the_answer(self) -> None:
        out = self.search("토양오염검사 시설 굴착기")
        self.assertEqual((out["missing_terms"], out["subject_missing"]), (["굴착기"], False))
        text = serve.format_fact_cards_text(out)
        self.assertIn(ANSWER_NOW, text)
        self.assertIn("[빠진 낱말] '굴착기'", text)

    def test_everyday_wording_does_not_block_the_answer(self) -> None:
        """R2-01·02"""
        ask = "토양오염검사 시설 신고"
        for lead in ("안녕하세요", "혹시", "제가", "우리", "요새", "질문 하나 드립니다", "어머니께서", "이웃한테", "직장에서", "죄송한데요", "급하게 여쭤봅니다"):
            out = self.search(f"{lead} {ask}")
            self.assertTrue(out["results"], lead)
            self.assertEqual((out["subject_missing"], out["subject_unsure"]), (False, False), lead)
            self.assertIn(ANSWER_NOW, serve.format_fact_cards_text(out), lead)

    def test_short_province_name_is_a_region_not_a_subject(self) -> None:
        """R2-02"""
        for name, region in (("서울", "서울특별시 강남구"), ("부산", "부산 강서구"), ("경기", "경기도 수원시"), ("충북", "충청북도 청주시")):
            out = self.search(f"{name} 토양오염검사 시설 신고", region=region)
            self.assertEqual((out["missing_terms"], out["subject_missing"], out["subject_unsure"]), ([], False, False), name)
        for query, name in (("인천에서 토양오염검사 시설 신고", "인천"), ("경기에서 토양오염검사 시설 신고", "경기")):
            self.assertIn(f"region='{name}'로 다시 조회", serve.format_fact_cards_text(self.search(query)), query)
        for query in ("축구 경기 토양오염검사 시설", "세종 대왕 토양오염검사 시설"):
            self.assertNotIn("query_region", self.search(query)["region_isolation"], query)

    def test_doubtful_subject_gets_a_light_check_only(self) -> None:
        out = self.search("유니콘을 데려온 사람에게 등록 과태료 수수료")
        self.assertEqual((out["subject_missing"], out["subject_unsure"]), (False, True))
        text = serve.format_fact_cards_text(out, repeat_overlap=1.0)
        self.assertIn("카드가 질문에 맞는지 한 번 확인", text)
        for phrase in (ANSWER_NOW, "[완결]", "그대로 답으로 인용하지 마세요"):
            self.assertNotIn(phrase, text)

    def test_core_words_leave_out_aspects_regions_and_verbs(self) -> None:
        self.assertEqual(serve._core_tokens("천안시 유니콘 납부기한 과태료"), ["유니콘"])
        self.assertEqual(serve._core_tokens("이사한 뒤 잃어버렸을 때 신고 기한"), [])


class RegionGuidanceTest(HonestSearch):
    """BB-13·14"""

    def test_region_in_the_question_gives_one_instruction(self) -> None:
        out = self.search("천안시에서 토양오염검사 시설 신고")
        self.assertEqual(out["region_isolation"]["query_region"], "천안시")
        text = serve.format_fact_cards_text(out)
        self.assertIn("region='천안시'로 다시 조회", text)
        self.assertNotIn(ANSWER_NOW, text)
        self.assertIn("어느 시·도인지", serve.format_fact_cards_text(self.search("중구 토양오염검사 시설")))
        for query in ("토양오염검사 임시 시설", "연구 도구 시설"):
            self.assertNotIn("query_region", self.search(query)["region_isolation"], query)

    def test_unknown_region_name_is_reported(self) -> None:
        for region in ("없는시 가짜구", "충청남도 가짜군", "???"):
            out = self.search("토양오염검사 시설", region=region)
            self.assertTrue(out["region_isolation"].get("unknown_region"), region)
            text = serve.format_fact_cards_text(out)
            self.assertIn("모르는 지역 이름", text)
            self.assertNotIn(ANSWER_NOW, text)
        for region in ("천안시", "경기도 수원시 영통구", "서울특별시 강남구 역삼동", "충남", "전남광주통합특별시 여수시"):
            self.assertNotIn("unknown_region", self.search("토양오염검사 시설", region=region)["region_isolation"], region)


class RegionKeepsNationalCardsTest(HonestSearch):
    """recheck-01·02"""

    def test_statute_found_by_its_body_stays(self) -> None:
        for query in ("토양오염검사 받아야 하는 시설", "토양오염검사 대상 주유소"):
            self.assertIn(SOIL_UK, self.keys(query, region="경기도 수원시"), query)

    def test_national_reply_found_by_its_service_name_stays(self) -> None:
        for query in ("먼길별구경비", "먼길 별구경비 신청"):
            cards = self.search(query, region="경기도 수원시")["results"]
            self.assertIn((SERVICE_UK, "certified_g"), [(c["unit_key"], c["state"]) for c in cards], query)

    def test_personal_fields_of_a_form_do_not_count(self) -> None:
        for query in ("신청서 이름 전화번호 첨부 서류", "생년월일 주소 적는 신청서"):
            self.assertNotIn(FORM_UK, self.keys(query, region="경기도 수원시"), query)


    def test_statute_of_another_province_is_left_out(self) -> None:
        """R2-07"""
        for region in ("강원 태백시", "태백시", "서울특별시"):
            self.assertNotIn(ISLAND_UK, self.keys("풍차 임대료", region=region), region)
        for region in (None, "제주특별자치도 서귀포시", "제주시"):
            self.assertIn(ISLAND_UK, self.keys("풍차 임대료", region=region), region)


class UserMaterialTest(HonestSearch):
    """BB-03·04"""

    def test_local_guide_follows_the_ordinance_region_rule(self) -> None:
        query = "보행보조기 지원 대상"
        for region in (None, "서울특별시 강서구", "경기도 수원시"):
            self.assertNotIn(GUIDE_UK, self.keys(query, region=region), region)
        self.assertIn("local_hint", self.search(query)["region_isolation"])
        self.assertEqual(self.keys(query, region="부산 강서구")[GUIDE_UK]["region"], "부산광역시 강서구")

    def test_region_is_read_from_the_agency_or_the_title(self) -> None:
        read = lambda name, org="": serve._user_material_region({"unit_key": "GUIDE:A/제1조"}, {"law_name": name, "org": org})  # noqa: E731
        self.assertEqual(read("여비 지침", "충청남도 천안시청"), "충청남도 천안시")
        self.assertEqual(read("서울시 여비 지침"), "서울특별시")
        self.assertEqual(read("수원시립미술관 운영 지침"), "수원시")
        for name in ("도시 재생 지침", "국토교통부 임시 가구 지침", "연구 기구 관리 지침", "중구난방 지침"):
            self.assertEqual(read(name), "", name)

    def test_ordinary_word_in_a_title_does_not_hide_the_guide(self) -> None:
        """R2-03"""
        for region in (None, "서울 강남구"):
            card = self.keys("열기구 정비비 지원", region=region)[MATCH_UK]
            self.assertFalse({"region", "region_unsure"} & set(card), region)
            self.assertEqual(self.keys("심판복 구입비 지원", region=region)[PLAIN_WORD_UK].get("region_unsure"), "경기", region)
        self.assertIn("[지역 확인: 이름의 '경기'", serve.format_fact_cards_text(self.search("심판복 구입비 지원")))
        for region, shown in ((None, False), ("대구 서구", False), ("부산 강서구", True)):
            self.assertEqual(BUSAN_UK in self.keys("갈매기집 수리비 지원", region=region), shown, region)

    def test_short_province_name_in_a_title(self) -> None:
        """R2-03"""
        read = lambda name, org="": serve._read_user_region({"unit_key": "GUIDE:A/제1조"}, {"law_name": name, "org": org})  # noqa: E731
        for name in ("부산", "광주", "대전"):
            self.assertTrue(read(f"{name} 여비 지침")[0].startswith(name))
        for name in ("경기", "전남", "세종", "대구"):
            self.assertEqual(read(f"{name} 여비 지침"), ("", name))
        self.assertEqual(read("경기 수원시 여비 지침"), ("경기도 수원시", ""))
        self.assertEqual(read("전남 여수시 여비 지침"), ("전라남도 여수시", ""))
        self.assertEqual(read("경기도 여비 지침"), ("경기도", ""))
        self.assertEqual(read("여비 지침", "경기"), ("경기도", ""))
        for name, org in (("부산 엑스포 지원 지침", "산업통상부"), ("서구 문화 교류 지침", "문화체육관광부"), ("경기도중 부상 보상 지침", "")):
            self.assertEqual(read(name, org), ("", ""), name)

    def test_ledger_keeps_the_agency_of_added_material(self) -> None:
        row = {"id": "GUIDE:a:제1조@20260101", "kind": "guide", "law_name": "여비 지침", "org": "가상부", "art": "제1조", "text": "여비를 준다."}
        self.assertEqual(cg.build_ledger([row])[0]["org"], "가상부")
        self.assertNotIn("org", cg.build_ledger([row | {"org": ""}])[0])

    def test_rule_that_may_be_a_decree_is_not_called_internal(self) -> None:
        """R2-06"""
        self.assertEqual(self.keys("달맞이휴가 신청")[DUTY_UK]["badge"], "[규정·법령여부확인]")
        text = serve.format_fact_cards_text(self.search("달맞이휴가 신청"))
        self.assertIn("법령인지 확인할 규정", text)
        self.assertNotIn("법령 아님", text)
        self.assertEqual(self.keys("야간비행수당 지급")[DECREE_UK]["badge"], serve.TIER1_BADGE)
        for title, standing in (("별나라 등록법", "unsure"), ("별나라 등록 방법", ""), ("별나라 업무 요령", ""), ("별나라 안경 지침", "")):
            self.assertEqual(serve._statute_standing("DOC:X:제1조/제1조", {"law_name": title}), standing, title)

    def test_guide_never_wears_the_official_badge(self) -> None:
        cards = self.keys("별나라 안경 지원")
        self.assertEqual(cards[PLAIN_UK]["badge"], "[기관자료·담당자확인]")
        self.assertEqual(cards[PLAIN2_UK]["badge"], "[기관자료·미검토원문]")
        text = serve.format_fact_cards_text(self.search("별나라 안경 지원"))
        self.assertIn("공식 회신·법령 아님", text)
        self.assertNotIn("[공식회신/법령규범]", text)
        self.assertEqual(self.keys("토양오염검사 시설")[SOIL_UK]["badge"], serve.TIER1_BADGE)

    def test_key_without_prefix(self) -> None:
        for key, own in (("가상구지침/제1조/본문", True), ("민원처리법/제2조/본문", False), ("LAW:1/제1조", False), ("K1", False), ("", False)):
            self.assertEqual(serve._is_user_material(key), own, key)


class EvidenceTest(HonestSearch):
    """BB-05·17·18"""

    def test_quote_missing_from_its_source_gets_no_reference(self) -> None:
        query = "별나라 안경 해외여행비 900만원 전액 지원"
        legacy = self.idx.search(query)[0]
        mcp = self.app.call_tool("search", {"query": query, "compact": False})["results"]
        for rows in (legacy, mcp, self.search(query)["results"]):
            self.assertTrue(rows)
            self.assertNotIn("900만원", json.dumps(rows, ensure_ascii=False))

    def test_long_query_is_refused_at_once(self) -> None:
        long_q = "과태료 신고기한 " * 300
        for tool in ("search_4tier", "search", "check_answerable", "search_interp", "search_press_context"):
            self.assertEqual(self.app.call_tool(tool, {"query": long_q})["error"]["code"], "QUERY_TOO_LONG", tool)
        self.assertNotIn("error", self.app.call_tool("search_4tier", {"query": long_q[: serve.MAX_QUERY_CHARS]}))
        run = subprocess.run([sys.executable, "-m", "governance.serve", "search", long_q, "--versions", str(self.versions)],
                             cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("너무 깁니다", run.stderr)

    def test_service_card_shows_the_collection_date(self) -> None:
        source = next(r["source"] for r in self.idx.search("먼길별구경비")[0] if r["kind"] == "source_text")
        self.assertEqual(source, "먼길별구경비 | 자료 수집일: 2026-01-01")
        self.assertIn("| 시행: 2026-01-01", next(r["source"] for r in self.idx.search("토양오염검사")[0] if r["kind"] == "source_text"))

    def test_interp_says_when_no_interpretation_canonical_is_attached(self) -> None:
        def stderr(*root: str) -> str:
            with tempfile.TemporaryDirectory() as empty:
                r = subprocess.run([sys.executable, "-m", "governance.serve", "--canonical-root", *(root or (empty,)), "interp", "과태료"],
                                   cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)
            return r.stderr
        self.assertIn("해석례 정본이 없어", stderr())
        self.assertNotIn("해석례 정본이 없어", stderr("examples/sample_canonical"))

    def test_province_name_glued_to_an_institution_is_read_and_generic_words_are_not(self) -> None:
        read = lambda name, org="": serve._user_material_region({"unit_key": "GUIDE:A/제1조"}, {"law_name": name, "org": org})  # noqa: E731
        for name in ("경기도일자리재단 면접 지침", "경기도의료원 간병 지침", "경기도체육회 운영 지침", "경기도중앙도서관 이용 지침"):
            self.assertEqual(read(name), "경기도", name)
        self.assertEqual(read("경기도구리시 주차 지침"), "경기도 구리시")
        for name in ("체육시설 경기도구 안전 지침", "경기도중 부상 처리 지침", "세종시대 문화유산 보존 지침"):
            self.assertEqual(read(name, "문화체육관광부"), "", name)
            self.assertFalse(serve._names_other_province(name, "부산 해운대구"), name)
        self.assertEqual(read("세종시 주차 지침"), "세종특별자치시")
        self.assertTrue(serve._names_other_province("제주특별자치도 특별법", "부산 해운대구"))


if __name__ == "__main__":
    unittest.main()
