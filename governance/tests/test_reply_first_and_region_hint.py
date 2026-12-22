"""Regression tests: reply-first ranking, region hint, and agency replies in get_evidence.

All laws, services, replies and agencies below are fictional. No citizen or official contact data.
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from governance import certify, serve  # noqa: E402

LAW_UK = "LAW:990001/제7조/제1항"
G24_UK = "G24:990000000001"
LOCAL_UK = "ORDIN:9900001/제4조"
PENDING_UK = "LAW:990002/제3조/제1항"
REPLY_TAIL = "다만 재배 면적이 10제곱미터 이하이면 신고하지 않아도 됩니다."
LOCAL_SECRET = "반딧불이 등불 구입비 7만 7천 원"


def _unit(uk: str, name: str, article: str, text: str, level: str = "법률") -> dict:
    return {
        "eid": uk, "kind": "law_article", "src_type": uk.split(":")[0], "doc_id": uk.split(":")[1].split("/")[0],
        "unit_key": uk, "human_key": f"{name}/{article}", "doc": uk.split("/")[0], "law_name": name, "law_level": level,
        "article": article, "title": "", "unit": "본문", "effective": "2026-01-01", "url": "", "sha": "0" * 16, "text": text,
    }


def _tag(tag_id: str, uk: str, state: str, cite: str, source: str) -> dict:
    return {
        "tag_id": tag_id, "identity": f"inquiry::{uk}::S1", "category": "inquiry", "unit_key": uk, "state": state,
        "certified": state == "certified_g", "mech": "pass", "fields": {"agency_name": "가상부"},
        "cite": cite, "agency_cite": cite if state == "certified_g" else "", "source_cite": "", "source": source, "why": [],
    }


LEDGER = [
    _unit(LAW_UK, "달빛정원 관리법", "제7조", "달빛정원에서 은방울꽃을 재배하려는 자는 관할 관청에 재배 신고를 하여야 한다."),
    _unit(G24_UK, "은하수 관측단 활동비 지원", "본문", "[소관기관명] 교육부 [내용] 은하수 관측단 활동비 지원 신청 서류 제출: 신청서, 활동 확인서", "정부24") | {"org": "교육부"},
    _unit(PENDING_UK, "구름다리 안전법", "제3조", "구름다리를 설치하려는 자는 안전 점검 계획을 제출하여야 한다."),
    _unit(LOCAL_UK, "태백시 반딧불이 등불 지원 조례", "제4조", f"태백시장은 주민에게 {LOCAL_SECRET}을 지원할 수 있다.", "조례"),
]
VIEW = [
    _tag("INQ-901", LAW_UK, "certified_g", "ref: INQ-901 | 온실이든 노지든 같은 기준을 적용합니다. " + "세부 기준은 고시로 정합니다. " * 12 + REPLY_TAIL,
         "소관부처 회신 INQ-901 (가상부)"),
    _tag("INQ-902", G24_UK, "certified_g", "ref: INQ-902 | 신청 서류는 전자파일로도 받습니다.", "소관부처 회신 INQ-902 (가상부)"),
    _tag("INQ-903", PENDING_UK, "pending_agency_reply", "구름다리 안전 점검 계획 제출 시기 문의", "구름다리 안전법 제3조"),
]


class ReplyFirstAndRegionHintTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        root = Path(cls._tmp.name)
        build, versions = root / "build", root / "versions"
        build.mkdir()
        for name, rows in (("ledger", LEDGER), ("view", VIEW), ("certifications", []), ("inquiries", [])):
            (build / f"{name}.jsonl").write_text(
                "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
        certify.promote(build, versions)
        cls.idx = serve.FTSIndex(versions_dir=versions, canonical_root=root / "none", canonical_manifest=root / "none.json")
        cls.app = serve.MCPApp(cls.idx)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.idx.close()
        cls._tmp.cleanup()

    def _search(self, query: str, **kw) -> dict:
        return self.idx.search_4tier(query, max_tokens=2000, **kw)

    def _replies(self, query: str, **kw) -> list[str]:
        return [c["unit_key"] for c in self._search(query, **kw)["results"] if c.get("state") == "certified_g"]

    # --- reply first ---
    def test_reply_comes_with_and_before_matching_source(self) -> None:
        cards = [c for c in self._search("달빛정원 은방울꽃 재배 신고")["results"] if c["unit_key"] == LAW_UK]
        self.assertTrue(cards)
        self.assertEqual(cards[0]["state"], "certified_g")

    def test_reply_found_by_law_name(self) -> None:
        self.assertIn(LAW_UK, self._replies("달빛정원 관리법 신고 서류"))

    def test_reply_found_by_exact_unit_key(self) -> None:
        for uk in (LAW_UK, G24_UK):
            self.assertIn(uk, self._replies(uk))

    def test_generic_words_do_not_pull_reply(self) -> None:
        query = "무지개 열차 신청 서류 제출"
        # The source text itself passes on generic words, so only the reply-match rule keeps the reply out
        self.assertIn(G24_UK, [c["unit_key"] for c in self._search(query)["results"]])
        self.assertNotIn(G24_UK, self._replies(query))

    def test_unanswered_inquiry_is_never_shown_as_reply(self) -> None:
        cards = self._search("구름다리 안전법 안전 점검 계획 제출")["results"]
        self.assertFalse([c for c in cards if c.get("state") in ("certified_g", "pending_agency_reply")])

    # --- region hint ---
    def test_hint_without_leaking_local_content(self) -> None:
        payload = self._search("반딧불이 등불 지원")
        self.assertEqual(payload["region_isolation"].get("local_hint"), serve.LOCAL_HINT_NOTICE)
        text = serve.format_fact_cards_text(payload, repeat_overlap=1.0)
        self.assertIn("[지역 안내]", text)
        self.assertNotIn("코퍼스 미수록", text)
        self.assertNotIn("[완결]", text)
        exposed = json.dumps({k: v for k, v in payload.items() if k != "query"}, ensure_ascii=False) + text
        for hidden in ("태백", "7만 7천", LOCAL_UK):
            self.assertNotIn(hidden, exposed)

    def test_no_hint_for_national_question(self) -> None:
        payload = self._search("달빛정원 은방울꽃 재배 신고")
        self.assertNotIn("local_hint", payload["region_isolation"])
        self.assertNotIn("[지역 안내]", serve.format_fact_cards_text(payload))

    def test_region_given_shows_only_matching_municipality_without_hint(self) -> None:
        here = self._search("반딧불이 등불 지원", region="태백시")
        self.assertIn(LOCAL_UK, [c["unit_key"] for c in here["results"]])
        self.assertNotIn("local_hint", here["region_isolation"])
        other = self._search("반딧불이 등불 지원", region="천안시")
        self.assertNotIn(LOCAL_UK, [c["unit_key"] for c in other["results"]])
        self.assertNotIn("local_hint", other["region_isolation"])

    # --- get_evidence ---
    def test_get_evidence_returns_full_reply(self) -> None:
        out = self.app.call_tool("get_evidence", {"unit_key": LAW_UK})
        self.assertEqual([r["tag_id"] for r in out["agency_replies"]], ["INQ-901"])
        self.assertEqual(out["agency_replies"][0]["badge"], serve.TIER1_BADGE)
        self.assertTrue(out["agency_replies"][0]["agency_cite"].endswith(REPLY_TAIL))

    def test_get_evidence_without_certified_reply_has_no_reply_field(self) -> None:
        self.assertNotIn("agency_replies", self.app.call_tool("get_evidence", {"unit_key": PENDING_UK}))


if __name__ == "__main__":
    unittest.main()
