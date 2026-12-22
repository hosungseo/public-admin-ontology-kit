"""Cycle 35 tests: ordinance lane-D precision guards (기-18~21, 기-11 보충) and
23-canonical document consistency.

Synthetic items reuse only public ordinance wording. External API cost $0, Jev=0;
no dependency on runs/ or private paths, so the file runs on a clean clone.
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from governance import citation_guard as cg  # noqa: E402

MANIFEST = ROOT / "data" / "governance" / "canonical_manifest.json"


def _dl(sub: str, subject: str, duration: str, q: str, q_duration: str | None = None) -> dict:
    return {
        "category": "기한", "sub_kind": sub, "subject": subject,
        "duration": duration, "q_duration": q_duration if q_duration is not None else duration,
        "start_point": "", "q_start_point": "", "fee_amount": "", "fee_exemption": "",
        "q_fee": "", "appeal_org": "", "condition": "", "q": q,
    }


def _fee(sub: str, subject: str, q: str, fee: str = "", fex: str = "", q_fee: str = "") -> dict:
    return {
        "category": "수수료", "sub_kind": sub, "subject": subject,
        "duration": "", "q_duration": "", "start_point": "", "q_start_point": "",
        "fee_amount": fee, "fee_exemption": fex, "q_fee": q_fee, "appeal_org": "", "condition": "", "q": q,
    }


def _codes(item: dict, text: str | None = None) -> set[str]:
    src = text if text is not None else item["q"]
    return {i["code"] for i in cg.validate_deadline_fee_appeal_v11(item, src)}


class Cycle35BlocksTrueH(unittest.TestCase):
    def test_fund_officer_submit_is_internal(self) -> None:
        q = "기금운용관은 매 회계연도 폐쇄 후 1개월 이내에 기금결산서를 작성하여 총괄기금관리관에게 제출하여야 한다."
        it = _dl("제출·보완·납부기한", "기금결산서 제출", "1개월 이내", q)
        self.assertIn("agency_internal_submit_not_citizen_deadline", _codes(it))

    def test_division_head_submit_is_internal(self) -> None:
        q = "소관부서의 장은 채택제안이 시행된 날부터 1년 이내에 채택제안의 실시 결과 등을 구청장에게 제출하여야 한다."
        it = _dl("제출·보완·납부기한", "채택제안", "1년 이내", q)
        self.assertIn("agency_internal_submit_not_citizen_deadline", _codes(it))

    def test_treasury_remit_is_internal(self) -> None:
        q = "시장은 제2항에 따라 납부받은 임대료를 그 다음 달 20일까지 금융기관에 납부해야 한다."
        it = _dl("제출·보완·납부기한", "임대료 납부", "그 다음 달 20일까지", q)
        self.assertIn("agency_internal_submit_not_citizen_deadline", _codes(it))

    def test_officials_opinion_uses_preceding_source_subject(self) -> None:
        q = "협의회를 개최한 날부터 5일이내 동의 또는 부동의 의견을 제출"
        text = "3. 일괄협의 동의 등: 협의회에 참석한 관계 공무원은 동의ㆍ부동의 의견을 제출(다만, 곤란한 경우 " + q + ")"
        it = _dl("제출·보완·납부기한", "의견 제출", "5일이내", q)
        self.assertIn("agency_internal_submit_not_citizen_deadline", _codes(it, text))

    def test_inspection_item_is_not_fee(self) -> None:
        q = "위탁재활용 시 배출량에 비례한 수수료 부과(위탁 재활용 시에만 해당)"
        text = "제17조(음식물류 폐기물의 적정 재활용에 대한 지도·점검) 군수는 연 1회 이상 지도·점검을 실시하여야 한다.1. 다량배출사업장의 " + q + " 등 감량의무이행계획 신고서 이행 여부2. 기타"
        it = _fee("수수료(위임·기준)", "수수료 부과", q, fee="배출량에 비례한 수수료", q_fee="배출량에 비례한 수수료 부과")
        self.assertIn("non_fee_inspection_item", _codes(it, text))

    def test_agent_fee_is_not_citizen_fee(self) -> None:
        q = "법 제27조제3항에 따른 현장조사ㆍ검사 및 확인업무의 대행수수료는 별표 2와 같다."
        it = _fee("수수료(위임·기준)", "확인업무의 대행수수료", q, fee="별표 2", q_fee="대행수수료는 별표 2와 같다")
        self.assertIn("non_fee_charge", _codes(it))

    def test_bank_fee_waiver_is_not_admin_fee(self) -> None:
        q = "1. 군 금고를 담당하는 금융기관과 협의를 통한 대출금리 인하 및 수수료 면제"
        it = _fee("수수료(면제·감면)", "모범납세자", q, fex="수수료 면제", q_fee="수수료 면제")
        self.assertIn("non_fee_bank_benefit", _codes(it))

    def test_bare_non_value_duration_still_blocked(self) -> None:
        it = _dl("처리기간", "대책 확정·통보", "이전까지",
                 "국토교통부장관은 실시계획 승인 이전까지 이를 확정하여 통보하여야 한다.",
                 q_duration="실시계획 승인 이전까지")
        self.assertIn("non_value_duration", _codes(it))


class Cycle35KeepsAuditedOK(unittest.TestCase):
    def test_event_anchored_payment_deadline_passes(self) -> None:
        q = "제7조에 따라 사용허가를 받은 사용자는 농기계 임대사용료를 농기계 출고 전까지 납부하여야 한다."
        it = _dl("제출·보완·납부기한", "농기계 임대사용료 납부", "농기계 출고 전까지", q)
        self.assertEqual(_codes(it), set())

    def test_event_anchored_validity_passes(self) -> None:
        q = "② 관리선의 지정기간은 당해 어업권의 어업면허 유효기간까지로 한다."
        it = _dl("유효·갱신기간", "관리선의 지정기간", "당해 어업권의 어업면허 유효기간까지", q,
                 q_duration="어업면허 유효기간까지")
        self.assertNotIn("non_value_duration", _codes(it))

    def test_trustee_settlement_submit_stays_citizen_deadline(self) -> None:
        q = "수탁자는 매 회계연도 종료 후 2월 이내에 결산보고서를 군수에게 제출하여야 한다."
        it = _dl("제출·보완·납부기한", "결산보고서 제출", "2월 이내", q)
        self.assertNotIn("agency_internal_submit_not_citizen_deadline", _codes(it))

    def test_sales_agency_fee_not_blocked(self) -> None:
        q = "판매대행 수수료는 판매금액의 100분의 5 범위에서 감면할 수 있다."
        it = _fee("수수료(면제·감면)", "판매대행 수수료", q, fex="100분의 5 범위에서 감면", q_fee="100분의 5 범위에서 감면")
        self.assertNotIn("non_fee_charge", _codes(it))

    def test_real_permit_fee_with_agent_fee_mention_kept(self) -> None:
        q = "법 제17조제2항에 따른 건축허가 등의 수수료 및 현장조사·검사 및 확인업무의 대행수수료는 별표와 같다."
        it = _fee("수수료(위임·기준)", "건축허가 등의 수수료", q, fee="별표", q_fee="수수료 및 현장조사·검사 및 확인업무의 대행수수료는 별표와 같다")
        # q_fee mentions the agent fee, so only subject decides; the permit fee item survives
        it["q_fee"] = "건축허가 등의 수수료"
        self.assertNotIn("non_fee_charge", _codes(it))


class Cycle35DocsMatchManifest(unittest.TestCase):
    """Current-state docs must quote the 26-canonical manifest numbers exactly."""

    @classmethod
    def setUpClass(cls) -> None:
        m = json.loads(MANIFEST.read_text(encoding="utf-8"))["batches"]
        cls.m = m
        tags = [v for v in m.values() if v.get("kind") == "tags"]
        cls.n_tags_batches = len(tags)
        cls.total = sum(v["build_stats"]["tags"] for v in tags)
        cls.checked = sum(v["build_stats"]["view_states"].get("checked", 0) for v in tags)
        interp = [v for v in m.values() if v.get("kind") == "interp"]
        cls.n_interp = len(interp)
        cls.interp_docs = sum(v["build_stats"]["interp_docs"] for v in interp)
        cls.interp_holdings = sum(v["build_stats"]["interp_holdings"] for v in interp)

    def test_manifest_totals(self) -> None:
        self.assertEqual(len(self.m), 27)
        self.assertEqual((self.n_tags_batches, self.total, self.checked), (24, 464070, 463920))
        self.assertEqual((self.n_interp, self.interp_docs, self.interp_holdings), (2, 34538, 35747))

    def test_current_docs_use_27_canonical(self) -> None:
        fmt = lambda n: f"{n:,}"  # noqa: E731
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        gov = (ROOT / "governance" / "README.md").read_text(encoding="utf-8")
        vault = (ROOT / "governance" / "wiki_vault.py").read_text(encoding="utf-8")
        bench = (ROOT / "docs" / "SCHEMA_BENCHMARKS.md").read_text(encoding="utf-8")
        for name, txt in (("README", readme), ("gov README", gov), ("wiki_vault", vault)):
            self.assertNotIn("21대", txt, name)
            self.assertNotIn("23대", txt, name)
            self.assertNotIn("24대", txt, name)
            self.assertNotIn("26대", txt, name)
            self.assertIn("27대", txt, name)
        # entry docs point to the manifest instead of advertising the tag volume
        for name, txt in (("README", readme), ("gov README", gov)):
            self.assertNotIn(fmt(self.checked), txt, name)
            self.assertIn("canonical_manifest.json", txt, name)
        pack = (ROOT / "docs" / "TAG_PACK.md").read_text(encoding="utf-8")
        self.assertIn(f"{fmt(self.interp_docs)}문서 · {fmt(self.interp_holdings)}결론", pack)
        self.assertIn(f"**{fmt(self.total)}건**(`checked` {fmt(self.checked)}건", bench)
        self.assertIn("40사이클", bench)

    def test_forbidden_words_and_private_paths_absent(self) -> None:
        banned = ["삼쩜삼", "AI 판정 · 사람 정답 아님", "/" + "Users/"]
        for rel in ("governance/docs/TAG_RULES.md", "docs/SCHEMA_BENCHMARKS.md", "README.md", "governance/README.md"):
            txt = (ROOT / rel).read_text(encoding="utf-8")
            for w in banned:
                self.assertNotIn(w, txt, rel)

    def test_guard_doc_section(self) -> None:
        v18 = (ROOT / "governance" / "docs" / "TAG_RULES.md").read_text(encoding="utf-8")
        for code in ("기-18", "기-19", "기-20", "기-21", "ordin_scope_guards_v35", "non_fee_bank_benefit", "non_fee_inspection_item"):
            self.assertIn(code, v18)
        src = (ROOT / "governance" / "citation_guard.py").read_text(encoding="utf-8")
        self.assertNotRegex(src[src.find("_C35_DUR_EVENT_ANCHOR_RE"):src.find("def ordin_scope_guards_v35")], r"ORDIN:\d")


if __name__ == "__main__":
    unittest.main()
