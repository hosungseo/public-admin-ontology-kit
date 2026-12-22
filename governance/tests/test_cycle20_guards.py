"""Cycle 20 tests: central-law deadline guards, apply_duty g3, gov24 shared-docs g4.

Synthetic items built from public statute wording only. Zero external calls ($0, Jev=0)
and no dependency on runs/ or private paths, so the file runs on a clean clone.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from governance import citation_guard as cg  # noqa: E402


def _dl(sub: str, subject: str, duration: str, q: str, q_duration: str | None = None) -> dict:
    return {
        "category": "기한",
        "sub_kind": sub,
        "subject": subject,
        "duration": duration,
        "q_duration": q_duration if q_duration is not None else duration,
        "start_point": "",
        "q_start_point": "",
        "fee_amount": "",
        "fee_exemption": "",
        "q_fee": "",
        "appeal_org": "",
        "condition": "",
        "q": q,
    }


def _codes(item: dict) -> set[str]:
    return {i["code"] for i in cg.law_scope_guards_v20(item)}


class LawScopeGuardsBlockHarmful(unittest.TestCase):
    def test_fire_chief_etc_notice(self) -> None:
        it = _dl("제출·보완·납부기한", "결정 내용 통지", "10일 이내",
                 "소방청장등은 제1항에 따른 결정일부터 10일 이내에 결정 내용을 청구인에게 통지하여야 한다.")
        self.assertIn("agency_internal_not_submit_or_apply", _codes(it))

    def test_committee_correction_order(self) -> None:
        it = _dl("제출·보완·납부기한", "보정 명령", "7일 이내",
                 "소청심사위원회는 심사청구가 이 법에 적합하지 아니하나 보정할 수 있다고 인정하면 7일 이내의 기간을 정하여 보정을 명할 수 있다.")
        self.assertIn("agency_internal_not_submit_or_apply", _codes(it))

    def test_internal_distribution_to_members(self) -> None:
        it = _dl("제출·보완·납부기한", "조사보고서 배부", "5일 전까지",
                 "조사보고서는 회의 개최 5일 전까지 위원장과 각 위원에게 배부하여야 한다.")
        self.assertIn("agency_internal_not_submit_or_apply", _codes(it))

    def test_appraisal_panel_submission(self) -> None:
        it = _dl("제출·보완·납부기한", "재감정서 제출", "1개월 이내",
                 "감정단은 재감정 의뢰를 받은 날부터 1개월 이내에 재감정서를 보상심의위원회에 제출하여야 한다.")
        self.assertIn("agency_internal_not_submit_or_apply", _codes(it))

    def test_grant_payout_timing(self) -> None:
        it = _dl("제출·보완·납부기한", "지원금 지원", "30일 이내",
                 "지원금은 지원 신청을 받은 날부터 30일 이내에 지원한다.")
        self.assertIn("agency_payout_not_submit_deadline", _codes(it))

    def test_non_value_duration(self) -> None:
        it = _dl("처리기간", "대책 확정·통보", "이전까지",
                 "국토교통부장관은 실시계획 승인 이전까지 이를 확정하여 통보하여야 한다.",
                 q_duration="실시계획 승인 이전까지")
        self.assertIn("non_value_duration", _codes(it))

    def test_deemed_service_checked_on_full_quote(self) -> None:
        it = _dl("제출·보완·납부기한", "공시송달", "10일",
                 "게재한 날부터 10일이 지나는 날에 그 서류가 도달된 것으로 본다.",
                 q_duration="10일")
        self.assertIn("deemed_service_not_deadline", _codes(it))

    def test_retrial_request_is_appeal(self) -> None:
        it = _dl("신청·신고기한", "재심 청구", "7일 이내",
                 "징계처분에 이의가 있을 때에는 처분을 받은 날부터 7일 이내에 재심을 청구할 수 있다.")
        self.assertIn("appeal_deadline_misclassified", _codes(it))

    def test_fee_approved_amount_is_delegation(self) -> None:
        it = {"category": "수수료", "sub_kind": "수수료(금액)", "subject": "위탁 수수료",
              "fee_amount": "보건복지부장관의 승인을 받아 정한 금액", "q_fee": "보건복지부장관의 승인을 받아 정한 금액",
              "q": "수수료는 보건복지부장관의 승인을 받아 정한 금액으로 한다."}
        self.assertIn("fee_delegation_not_amount", _codes(it))

    def test_fee_per_item_basis_is_delegation(self) -> None:
        it = {"category": "수수료", "sub_kind": "수수료(금액)", "subject": "검사 수수료",
              "fee_amount": "검사항목별", "q_fee": "검사항목별", "q": "검사 수수료는 검사항목별로 산정한다."}
        self.assertIn("fee_delegation_not_amount", _codes(it))

    def test_agency_objection_processing_not_appeal(self) -> None:
        it = {"category": "불복", "sub_kind": "심사청구·재심사", "subject": "이의신청 검토결과 통보",
              "q": "해양수산부장관은 이의신청서를 제출받은 날부터 30일 이내에 검토결과를 통보하여야 한다."}
        self.assertIn("appeal_processing_not_appeal", _codes(it))

    def test_discipline_requester_review_not_appeal(self) -> None:
        it = {"category": "불복", "sub_kind": "심사청구·재심사", "subject": "징계 재심사 청구",
              "q": "징계의결 요구자는 징계의결이 가볍다고 인정하면 15일 이내에 재심사를 청구할 수 있다."}
        self.assertIn("agency_internal_review_not_appeal", _codes(it))

    def test_wired_into_main_validator(self) -> None:
        q = "소방청장등은 제1항에 따른 결정일부터 10일 이내에 결정 내용을 청구인에게 통지하여야 한다."
        it = _dl("제출·보완·납부기한", "결정 내용 통지", "10일 이내", q)
        codes = {i["code"] for i in cg.validate_deadline_fee_appeal_v11(it, q)}
        self.assertIn("agency_internal_not_submit_or_apply", codes)


class LawScopeGuardsKeepValid(unittest.TestCase):
    """Patterns from audited ordinance OK items must stay unblocked (no-regression)."""

    def assert_clean(self, it: dict) -> None:
        self.assertEqual(cg.law_scope_guards_v20(it), [])

    def test_contractor_submits_to_county(self) -> None:
        self.assert_clean(_dl("제출·보완·납부기한", "결산 보고서 제출", "20일 이내",
                              "수탁자는 매 회계연도 종료 후 20일 이내 결산 보고서를 군수에게 제출하여야 한다."))

    def test_mayor_requests_plan_submission(self) -> None:
        self.assert_clean(_dl("제출·보완·납부기한", "이행계획 제출", "90일 이내",
                              "시장은 시정을 요청하는 경우 해당 공공기관에 대하여 90일 이내에 그 시정사항 이행계획을 제출하도록 요청할 수 있다."))

    def test_institute_head_submits_to_governor(self) -> None:
        self.assert_clean(_dl("제출·보완·납부기한", "경영실적 평가 사항 제출", "3개월 이내",
                              "연구원장은 회계연도 종료 후 3개월 이내에 다음 각 호에 해당하는 사항을 도지사에게 제출하여야 한다."))

    def test_council_change_notice(self) -> None:
        self.assert_clean(_dl("제출·보완·납부기한", "변경사항 통보", "3일이내",
                              "협의회는 대표자의 변경이 있는 경우에 그 변경된 날부터 3일이내에 이를 기관장에게 통보하여야 하고"))

    def test_concrete_fee_amount(self) -> None:
        self.assert_clean({"category": "수수료", "sub_kind": "수수료(금액)", "subject": "대행 수수료",
                           "fee_amount": "계약금액의 0.09%", "q_fee": "계약금액의 0.09%",
                           "q": "구매 대행 수수료는 계약금액의 0.09%로 한다."})

    def test_citizen_objection_is_appeal(self) -> None:
        self.assert_clean({"category": "불복", "sub_kind": "이의신청", "subject": "이의신청",
                           "q": "협의의견에 이의가 있는 자는 통보받은 날부터 90일 이내에 이의신청을 할 수 있다."})


class ApplyDutyG3(unittest.TestCase):
    def test_notice_connective_becomes_notice(self) -> None:
        v = {"kind": "기타", "duty_holder": "위원회", "receiver": "", "target": "기관→국민"}
        nv, tags, hold = cg.apply_duty_g3(v, "위원회는 다수인관련환경분쟁의 조정신청을 받았을 때에는 다음 각 호의 사항을 신청 후 15일 이내에 공고하고")
        self.assertEqual(nv["kind"], "통지")
        self.assertEqual(tags, ["G3_AD_u5_notice_conj"])
        self.assertEqual(hold, "")

    def test_causative_self_loop_is_held(self) -> None:
        v = {"kind": "제출·보고", "duty_holder": "공단", "receiver": "공단"}
        _, _, hold = cg.apply_duty_g3(v, "공단은 연금취급기관장으로 하여금 7일 이내에 경위 조사서를 공단에 보내도록 하여야 한다.")
        self.assertEqual(hold, "self_loop_duty_holder_receiver")

    def test_peer_self_loop_only_tagged(self) -> None:
        v = {"kind": "통지", "duty_holder": "각 권익위원회", "receiver": "각 권익위원회"}
        nv, tags, hold = cg.apply_duty_g3(v, "각 권익위원회는 지체 없이 그 사실을 상호 통보하여야 한다.")
        self.assertEqual(hold, "")
        self.assertIn("G3_AD_self_loop_review", tags)
        self.assertEqual(nv["kind"], "통지")

    def test_return_predicate_wins_over_noun(self) -> None:
        v = {"kind": "제출·보고", "duty_holder": "등록을 한 자", "receiver": "시ㆍ도지사"}
        nv, tags, _ = cg.apply_duty_g3(v, "폐업신고를 한 날부터 10일 이내에 등록증을 시ㆍ도지사에게 반납하여야 한다.")
        self.assertEqual(nv["kind"], "납부·반납")
        self.assertEqual(tags, ["G3_AD_u1_predicate_pos"])

    def test_real_report_predicate_unchanged(self) -> None:
        v = {"kind": "제출·보고", "duty_holder": "사업자", "receiver": "시장"}
        q = "사업자는 매년 실적을 시장에게 보고하여야 하며, 수수료를 납부하여야 한다."
        nv, tags, hold = cg.apply_duty_g3(v, q)
        self.assertEqual((nv["kind"], tags, hold), ("제출·보고", [], ""))


class Gov24SharedDocsG4(unittest.TestCase):
    def test_resident_register_paren_form(self) -> None:
        sh, tags = cg.gov24_shared_docs_g4("주민등록등(초)본", "불명", "[구비서류] 주민등록등(초)본, 신분증사본")
        self.assertEqual((sh, tags), ("대체 가능 후보", ["G4_SD_resident_reg_paren"]))

    def test_docs_section_offers_consent_alternative(self) -> None:
        text = ("[신청방법] 주민등록초본 지참 후 신청서 작성 "
                "[구비서류] 1년이상 거주 증빙자료(초본) 또는 행정정보공동이용동의서 "
                "[공무원확인구비서류] 해당없음")
        sh, tags = cg.gov24_shared_docs_g4("주민등록초본", "대체 가능 후보", text)
        self.assertEqual((sh, tags), ("공동이용 확인 명시", ["G4_SD_docs_section_consent_alt"]))

    def test_private_doc_not_upgraded(self) -> None:
        text = "[구비서류] 통장사본 또는 행정정보공동이용동의서 [문의처] 복지과"
        self.assertEqual(cg.gov24_shared_docs_g4("통장사본", "본인만 낼 수 있음", text), ("본인만 낼 수 있음", []))

    def test_unrelated_doc_unchanged(self) -> None:
        text = "[구비서류] 가족관계증명서 또는 행정정보공동이용동의서 [문의처] 복지과"
        self.assertEqual(cg.gov24_shared_docs_g4("주민등록초본", "대체 가능 후보", text), ("대체 가능 후보", []))


if __name__ == "__main__":
    unittest.main()
