#!/usr/bin/env python3
"""차기 재태깅용 보류 2종 스키마·결정론 검증기 단위 테스트 (API 호출 0건).

검증 대상:
  1. deadline_fee_appeal_v11 (v1.1):
     - q_start_point / q_duration / q_fee 원문 서브쿼트 의무화
     - 기산점 추론(WRONG_VALUE: 종료일·고정날짜·단순 조건절·미존재 기산점) 차단
     - 복합조문·비대상 혼동(WRONG_KIND/NON_TARGET: 독촉장 발부+납부 혼합, 전자수입증지·분납,
       가산금·과태료, 재신청 금지기간, 임계값·주기, 체납 요건절, 임차인 물품 반환, 교차 필드) 차단
  2. expc_holding_v20 (v2.0):
     - q_conclusion_sentence 회신문 결론 문장 직결 서브쿼트 의무화
     - 4종 명확 분류(긍정 | 부정 | 조건부 | 안내·기타) 및 구 6종 라벨 차단
     - 비결론 문장(인사말·단독 다만·문장 중간 절단·단순 법령 소개·[제목]/[질의요지] 인용) 차단
     - 극성 반전(이유절 부정어·이중부정·완곡 부정), 가짜 조건, 단일 질의 1건 상한 검증
  3. governance.citation_guard (guard, field_support, check_record) 및 tag.schematag 연동 검증.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "tag") not in sys.path:
    sys.path.insert(0, str(ROOT / "tag"))

from governance import citation_guard as cg  # noqa: E402
import schematag as st  # noqa: E402


# ---------------------------------------------------------------------------
# 1. deadline_fee_appeal v1.1 스키마 및 검증기 테스트
# ---------------------------------------------------------------------------

def test_deadline_v11_schema_registry_and_compile():
    cg.load_schema_registry(refresh=True)
    spec = cg.get_schema_spec("deadline_fee_appeal_v11")
    assert spec is not None
    assert spec["version"] == "1.1"
    assert "q_start_point" in spec["fields"]
    assert "q_duration" in spec["fields"]
    assert "q_fee" in spec["fields"]
    assert "기타 불복" not in spec["fields"]["sub_kind"]["enum"]
    assert spec["subquotes"]["start_point"]["field"] == "q_start_point"

    prompt, row_schema = st.compile_schema(spec)
    assert "q_start_point" in prompt
    assert "독촉장" in prompt
    item_props = row_schema["properties"]["items"]["items"]["properties"]
    assert {"category", "sub_kind", "subject", "q_start_point", "q_duration", "q_fee", "q"} <= set(item_props)


def test_deadline_v11_valid_items_pass():
    src_deadline = "시장은 허가 신청서를 받은 날부터 14일 이내에 허가 여부를 결정하여 통지하여야 한다."
    it_deadline = {
        "category": "기한",
        "sub_kind": "처리기간",
        "subject": "허가 여부 결정 통지",
        "duration": "14일 이내",
        "q_duration": "14일 이내",
        "start_point": "신청서를 받은 날부터",
        "q_start_point": "신청서를 받은 날부터",
        "fee_amount": "",
        "fee_exemption": "",
        "q_fee": "",
        "appeal_org": "",
        "condition": "",
        "q": "허가 신청서를 받은 날부터 14일 이내에 허가 여부를 결정하여 통지하여야 한다.",
    }
    assert cg.validate_deadline_fee_appeal_v11(it_deadline, src_deadline) == []
    assert cg.guard("deadline_fee_appeal_v11", it_deadline, it_deadline["q"], src_deadline) == []
    assert st.check_subquotes([it_deadline], cg.get_schema_spec("deadline_fee_appeal_v11"), src_deadline) == []

    src_fee = "제증명 발급 수수료는 별표 1과 같으며, 국민기초생활수급자는 수수료를 면제한다."
    it_fee = {
        "category": "수수료",
        "sub_kind": "수수료(면제·감면)",
        "subject": "제증명 발급 수수료",
        "duration": "",
        "q_duration": "",
        "start_point": "",
        "q_start_point": "",
        "fee_amount": "",
        "fee_exemption": "국민기초생활수급자는 수수료를 면제",
        "q_fee": "국민기초생활수급자는 수수료를 면제한다",
        "appeal_org": "",
        "condition": "",
        "q": "제증명 발급 수수료는 별표 1과 같으며, 국민기초생활수급자는 수수료를 면제한다.",
    }
    assert cg.validate_deadline_fee_appeal_v11(it_fee, src_fee) == []
    assert cg.guard("deadline_fee_appeal_v11", it_fee, it_fee["q"], src_fee) == []


def test_deadline_v11_blocks_start_point_inference_and_subquote_violations():
    src = "보조사업자는 사업 완료 후 30일 이내에 정산보고서를 제출하여야 한다."
    base = {
        "category": "기한",
        "sub_kind": "제출·보완·납부기한",
        "subject": "정산보고서 제출",
        "duration": "30일 이내",
        "q_duration": "30일 이내",
        "start_point": "보조금을 지원받은 때",
        "q_start_point": "",
        "fee_amount": "",
        "fee_exemption": "",
        "q_fee": "",
        "appeal_org": "",
        "condition": "",
        "q": src,
    }
    # 1. start_point filled without q_start_point
    codes = {x["code"] for x in cg.validate_deadline_fee_appeal_v11(base, src)}
    assert "missing_q_start_point" in codes
    assert "q_start_point" in cg.field_support("deadline_fee_appeal_v11", base, src)

    # 2. Hallucinated q_start_point not in source_text
    bad_halluc = dict(base, q_start_point="보조금을 지원받은 때")
    codes = {x["code"] for x in cg.validate_deadline_fee_appeal_v11(bad_halluc, src)}
    assert "q_start_point_not_in_source" in codes
    assert "q_start_point_not_in_q" in codes

    # 3. End-date misclassified as start_point
    src_end = "사업자는 하자담보책임기간 종료일 10일 이내에 보수 완료 보고서를 제출하여야 한다."
    bad_end = dict(
        base,
        start_point="하자담보책임기간 종료일",
        q_start_point="하자담보책임기간 종료일",
        duration="10일 이내",
        q_duration="10일 이내",
        q=src_end,
    )
    codes = {x["code"] for x in cg.validate_deadline_fee_appeal_v11(bad_end, src_end)}
    assert "fake_start_point_end_date" in codes

    # 4. Fixed date misclassified as start_point
    src_fix = "신청인은 매년 1월 1일까지 등록신청서를 제출하여야 한다."
    bad_fix = dict(
        base,
        start_point="매년 1월 1일",
        q_start_point="매년 1월 1일",
        duration="1월 1일까지",
        q_duration="1월 1일까지",
        q=src_fix,
    )
    codes = {x["code"] for x in cg.validate_deadline_fee_appeal_v11(bad_fix, src_fix)}
    assert "fake_start_point_fixed_date" in codes

    # 5. Bare conditional clause misclassified as start_point
    src_cond = "허가일부터 사용예정일이 10일 이내인 경우에는 3일 이내에 신청서를 제출하여야 한다."
    bad_cond = dict(
        base,
        start_point="사용예정일이 10일 이내인 경우",
        q_start_point="사용예정일이 10일 이내인 경우",
        duration="3일 이내",
        q_duration="3일 이내",
        q=src_cond,
    )
    codes = {x["code"] for x in cg.validate_deadline_fee_appeal_v11(bad_cond, src_cond)}
    assert "fake_start_point_condition" in codes


def test_deadline_v11_blocks_compound_and_wrong_kind_clauses():
    # 1. Mixed dunning issue + payment deadline in one item
    src_dun = "시장은 납부기한 경과 후 15일 이내에 10일 이내의 납부기간을 붙인 독촉장을 발부하여야 한다."
    it_dun = {
        "category": "기한",
        "sub_kind": "제출·보완·납부기한",
        "subject": "독촉장 납부",
        "duration": "10일 이내",
        "q_duration": "10일 이내",
        "start_point": "",
        "q_start_point": "",
        "fee_amount": "",
        "fee_exemption": "",
        "q_fee": "",
        "appeal_org": "",
        "condition": "",
        "q": src_dun,
    }
    assert "compound_dunning_mixed" in {x["code"] for x in cg.validate_deadline_fee_appeal_v11(it_dun, src_dun)}

    # 2. Fee payment method (전자수입증지 / 분납) misclassified as fee_amount
    src_pay = "수수료는 전자수입증지로 납부하여야 하며, 필요한 경우 분납할 수 있다."
    it_pay = {
        "category": "수수료",
        "sub_kind": "수수료(위임·기준)",
        "subject": "수수료 납부",
        "duration": "",
        "q_duration": "",
        "start_point": "",
        "q_start_point": "",
        "fee_amount": "전자수입증지",
        "fee_exemption": "",
        "q_fee": "전자수입증지로 납부",
        "appeal_org": "",
        "condition": "",
        "q": src_pay,
    }
    assert "fee_payment_method_not_amount" in {x["code"] for x in cg.validate_deadline_fee_appeal_v11(it_pay, src_pay)}

    # 3. Non-fee penalty (가산금)
    src_pen = "사용료를 기한 내 미납 시 100분의 3의 가산금을 징수한다."
    it_pen = dict(it_pay, sub_kind="수수료(금액)", subject="사용료 가산금", fee_amount="100분의 3의 가산금", q_fee="100분의 3의 가산금", q=src_pen)
    assert "non_fee_charge" in {x["code"] for x in cg.validate_deadline_fee_appeal_v11(it_pen, src_pen)}

    # 4. Re-application ban misclassified as 신청·신고기한
    src_ban = "지정이 취소된 자는 취소된 날부터 5년 이내에 재신청할 수 없다."
    it_ban = {
        "category": "기한",
        "sub_kind": "신청·신고기한",
        "subject": "재신청 제한",
        "duration": "5년 이내",
        "q_duration": "5년 이내",
        "start_point": "취소된 날부터",
        "q_start_point": "취소된 날부터",
        "fee_amount": "",
        "fee_exemption": "",
        "q_fee": "",
        "appeal_org": "",
        "condition": "",
        "q": src_ban,
    }
    assert "reapply_ban_not_deadline" in {x["code"] for x in cg.validate_deadline_fee_appeal_v11(it_ban, src_ban)}

    # 5. Threshold / frequency duration & citizen equipment return in 처리기간
    src_freq = "사용자는 시설 사용료를 연 2회 선납하여야 한다."
    it_freq = dict(it_dun, sub_kind="신청·신고기한", duration="연 2회", q_duration="연 2회", q=src_freq)
    codes_freq = {x["code"] for x in cg.validate_deadline_fee_appeal_v11(it_freq, src_freq)}
    assert "duration_not_deadline" in codes_freq
    assert "apply_kind_missing_cue" in codes_freq

    src_ret = "임차인은 사용 종료 후 3일 이내에 임대 물품을 반환하여야 한다."
    it_ret = dict(it_dun, sub_kind="처리기간", subject="물품 반환", duration="3일 이내", q_duration="3일 이내", q=src_ret)
    assert "citizen_return_not_processing" in {x["code"] for x in cg.validate_deadline_fee_appeal_v11(it_ret, src_ret)}


# ---------------------------------------------------------------------------
# 2. expc_holding v2.0 스키마 및 검증기 테스트
# ---------------------------------------------------------------------------

def test_expc_v20_schema_registry_and_compile():
    cg.load_schema_registry(refresh=True)
    spec = cg.get_schema_spec("expc_holding_v20")
    assert spec is not None
    assert spec["version"] == "2.0"
    assert spec["fields"]["holding"]["enum"] == ["긍정", "부정", "조건부", "안내·기타"]
    assert spec["fields"]["q_conclusion_sentence"]["required"] is True
    assert spec["subquotes"]["holding"]["field"] == "q_conclusion_sentence"

    prompt, row_schema = st.compile_schema(spec)
    assert "q_conclusion_sentence" in prompt
    assert "긍정 | 부정 | 조건부 | 안내·기타" in prompt
    req = set(row_schema["properties"]["items"]["items"]["required"])
    assert {"holding", "q_conclusion_sentence", "q"} <= req


def test_expc_v20_valid_four_classes_and_edge_cases():
    # 1. 긍정 (이유절 부정어 함정 포함 — 최종 서술어는 긍정)
    src_pos = (
        "[질의요지] 특별규정 적용 여부?\n"
        "[회답] 이 사안의 경우 특별규정으로 볼 수 없으므로 국유재산법 규정이 적용됩니다."
    )
    concl_pos = "이 사안의 경우 특별규정으로 볼 수 없으므로 국유재산법 규정이 적용됩니다."
    it_pos = {"holding": "긍정", "q_conclusion_sentence": concl_pos, "condition": "", "is_multi_query": False, "q": concl_pos}
    assert cg.validate_expc_holding_v20(it_pos, src_pos) == []
    assert cg.guard("expc_holding_v20", it_pos, concl_pos, src_pos) == []

    # 2. 부정 (완곡 부정 포함)
    src_neg = "[질의요지] 함께 판매할 수 있는지?\n[회답] 위생상 우려가 있으므로 함께 진열하여 판매하지 않는 것이 바람직합니다."
    concl_neg = "위생상 우려가 있으므로 함께 진열하여 판매하지 않는 것이 바람직합니다."
    it_neg = {"holding": "부정", "q_conclusion_sentence": concl_neg, "condition": "", "is_multi_query": False, "q": concl_neg}
    assert cg.validate_expc_holding_v20(it_neg, src_neg) == []

    # 3. 조건부 (회답이 새로 부과한 제한 조건)
    src_cond = (
        "[질의요지] 영업장 면적 변경이 가능한지?\n"
        "[회답] 건축물대장상 용도가 적합한 경우에 한하여 영업장 면적 변경신고를 할 수 있습니다."
    )
    concl_cond = "건축물대장상 용도가 적합한 경우에 한하여 영업장 면적 변경신고를 할 수 있습니다."
    it_cond = {
        "holding": "조건부",
        "q_conclusion_sentence": concl_cond,
        "condition": "건축물대장상 용도가 적합한 경우에 한하여",
        "is_multi_query": False,
        "q": concl_cond,
    }
    assert cg.validate_expc_holding_v20(it_cond, src_cond) == []

    # 4. 안내·기타
    src_guide = "[질의요지] 신청 절차는?\n[회답] 구체적인 사실관계에 따라 관할 시장이 판단할 사항입니다."
    concl_guide = "구체적인 사실관계에 따라 관할 시장이 판단할 사항입니다."
    it_guide = {"holding": "안내·기타", "q_conclusion_sentence": concl_guide, "condition": "", "is_multi_query": False, "q": concl_guide}
    assert cg.validate_expc_holding_v20(it_guide, src_guide) == []

    # 5. 명시적 복수 질의(질의 가/나)는 2건 허용
    src_multi = (
        "[회답] 질의 가에 대하여는 허가를 받을 수 있습니다. "
        "질의 나에 대하여는 신고 대상에 해당하지 않습니다."
    )
    items_multi = [
        {"holding": "긍정", "q_conclusion_sentence": "질의 가에 대하여는 허가를 받을 수 있습니다.", "condition": "", "is_multi_query": True, "q": "질의 가에 대하여는 허가를 받을 수 있습니다."},
        {"holding": "부정", "q_conclusion_sentence": "질의 나에 대하여는 신고 대상에 해당하지 않습니다.", "condition": "", "is_multi_query": True, "q": "질의 나에 대하여는 신고 대상에 해당하지 않습니다."},
    ]
    for it in items_multi:
        assert cg.validate_expc_holding_v20(it, src_multi, items_in_row=items_multi) == []


def test_expc_v20_blocks_subquote_non_conclusion_polarity_and_multi_item():
    src = (
        "[제목] 영업신고 가능 여부\n"
        "[질의요지] 시설기준 없이 신고할 수 있는지?\n"
        "[회답] 안녕하십니까. 식품위생법 제37조에서는 신고 절차를 규정하고 있습니다. "
        "따라서 시설기준 없이 영업신고를 할 수는 없습니다. 다만, 법령상 예외가 있는 경우는 별도입니다."
    )

    # 1. Old v1.5 label rejected
    old_label = {
        "holding": "불가",
        "q_conclusion_sentence": "따라서 시설기준 없이 영업신고를 할 수는 없습니다.",
        "condition": "",
        "q": "따라서 시설기준 없이 영업신고를 할 수는 없습니다.",
    }
    assert "invalid_holding" in {x["code"] for x in cg.validate_expc_holding_v20(old_label, src)}

    # 2. Missing q_conclusion_sentence
    no_subq = {"holding": "부정", "q_conclusion_sentence": "", "condition": "", "q": "따라서 시설기준 없이 영업신고를 할 수는 없습니다."}
    assert "missing_q_conclusion_sentence" in {x["code"] for x in cg.validate_expc_holding_v20(no_subq, src)}

    # 3. Quote from [제목]/[질의요지] rather than [회답]
    title_q = {"holding": "부정", "q_conclusion_sentence": "시설기준 없이 신고할 수 있는지?", "condition": "", "q": "시설기준 없이 신고할 수 있는지?"}
    assert "q_conclusion_not_in_answer" in {x["code"] for x in cg.validate_expc_holding_v20(title_q, src)}

    # 4. Greeting / law-intro / standalone proviso / mid-sentence cut rejected
    greet = {"holding": "안내·기타", "q_conclusion_sentence": "안녕하십니까. 식품위생법 제37조에서는 신고 절차를 규정하고 있습니다.", "condition": "", "q": "안녕하십니까. 식품위생법 제37조에서는 신고 절차를 규정하고 있습니다."}
    assert "non_conclusion_start" in {x["code"] for x in cg.validate_expc_holding_v20(greet, src)}

    law_intro = {"holding": "안내·기타", "q_conclusion_sentence": "식품위생법 제37조에서는 신고 절차를 규정하고 있습니다.", "condition": "", "q": "식품위생법 제37조에서는 신고 절차를 규정하고 있습니다."}
    assert "law_intro_not_conclusion" in {x["code"] for x in cg.validate_expc_holding_v20(law_intro, src)}

    proviso = {"holding": "조건부", "q_conclusion_sentence": "다만, 법령상 예외가 있는 경우는 별도입니다.", "condition": "법령상 예외가 있는 경우", "q": "다만, 법령상 예외가 있는 경우는 별도입니다."}
    assert "non_conclusion_start" in {x["code"] for x in cg.validate_expc_holding_v20(proviso, src)}

    src_cut = "[회답] 이 사안은 신청 대상에 해당할 것으로 판단되며, 구체적 서류를 제출하여야 합니다."
    mid_cut = {"holding": "긍정", "q_conclusion_sentence": "이 사안은 신청 대상에 해당할 것으로 판단되며", "condition": "", "q": "이 사안은 신청 대상에 해당할 것으로 판단되며"}
    assert "mid_sentence_cut" in {x["code"] for x in cg.validate_expc_holding_v20(mid_cut, src_cut)}

    # 5. Polarity reversals (affirm on neg / deny on reason-clause negation / deny on double neg)
    rev1 = {"holding": "긍정", "q_conclusion_sentence": "따라서 시설기준 없이 영업신고를 할 수는 없습니다.", "condition": "", "q": "따라서 시설기준 없이 영업신고를 할 수는 없습니다."}
    assert "polarity_reversal_affirm_on_neg" in {x["code"] for x in cg.validate_expc_holding_v20(rev1, src)}

    src_reason_neg = "[회답] 특별규정으로 볼 수 없으므로 국유재산법 규정이 적용됩니다."
    rev2 = {"holding": "부정", "q_conclusion_sentence": "특별규정으로 볼 수 없으므로 국유재산법 규정이 적용됩니다.", "condition": "", "q": "특별규정으로 볼 수 없으므로 국유재산법 규정이 적용됩니다."}
    assert "polarity_reversal_deny_on_pos" in {x["code"] for x in cg.validate_expc_holding_v20(rev2, src_reason_neg)}

    src_dneg = "[회답] 요건을 갖춘 신청인의 지급을 거부할 수 없습니다."
    rev3 = {"holding": "부정", "q_conclusion_sentence": "요건을 갖춘 신청인의 지급을 거부할 수 없습니다.", "condition": "", "q": "요건을 갖춘 신청인의 지급을 거부할 수 없습니다."}
    assert "polarity_reversal_deny_on_double_neg" in {x["code"] for x in cg.validate_expc_holding_v20(rev3, src_dneg)}

    # 6. Bogus condition (reason clause / conclusion predicate) & single-query multi-item cap
    src_bogus = "[회답] 특별규정이 없으므로 허가 대상으로 판단됩니다."
    bogus_cond = {
        "holding": "조건부",
        "q_conclusion_sentence": "특별규정이 없으므로 허가 대상으로 판단됩니다.",
        "condition": "특별규정이 없으므로",
        "q": "특별규정이 없으므로 허가 대상으로 판단됩니다.",
    }
    assert "bogus_condition_predicate" in {x["code"] for x in cg.validate_expc_holding_v20(bogus_cond, src_bogus)}

    single_row_two = [
        {"holding": "부정", "q_conclusion_sentence": "따라서 시설기준 없이 영업신고를 할 수는 없습니다.", "condition": "", "q": "따라서 시설기준 없이 영업신고를 할 수는 없습니다."},
        {"holding": "부정", "q_conclusion_sentence": "따라서 시설기준 없이 영업신고를 할 수는 없습니다.", "condition": "", "q": "따라서 시설기준 없이 영업신고를 할 수는 없습니다."},
    ]
    assert "multi_item_on_single_query" in {x["code"] for x in cg.validate_expc_holding_v20(single_row_two[0], src, items_in_row=single_row_two)}


def test_expc_v20_blocks_term_definition_simple_guidance_and_max_items():
    # 1. 단순 용어·기간 정의('~을 의미합니다', '~을 말합니다')의 긍정/부정 오분류 차단 (안내·기타는 통과)
    src_def = (
        "[제목] '4년 등'의 의미\n"
        "[질의요지] '4년 등'이 총 실무기간을 의미하는지?\n"
        "[회답] 「국가기술자격법 시행령」 별표 4의2에서 규정하고 있는 ‘4년 등’은 해당 직무분야에서 실무에 종사한 총 기간을 의미합니다."
    )
    concl_def = "「국가기술자격법 시행령」 별표 4의2에서 규정하고 있는 ‘4년 등’은 해당 직무분야에서 실무에 종사한 총 기간을 의미합니다."
    bad_def_pos = {"holding": "긍정", "q_conclusion_sentence": concl_def, "condition": "", "is_multi_query": False, "q": concl_def}
    assert "term_definition_not_ruling" in {x["code"] for x in cg.validate_expc_holding_v20(bad_def_pos, src_def)}
    ok_def_guide = dict(bad_def_pos, holding="안내·기타")
    assert cg.validate_expc_holding_v20(ok_def_guide, src_def) == []

    src_mal = "[회답] 「5·18민주화보상법」 제5조제1항의 “보상결정시”는 “보상심의위원회가 보상결정을 한 날”을 말합니다."
    concl_mal = "「5·18민주화보상법」 제5조제1항의 “보상결정시”는 “보상심의위원회가 보상결정을 한 날”을 말합니다."
    bad_mal_pos = {"holding": "긍정", "q_conclusion_sentence": concl_mal, "condition": "", "q": concl_mal}
    assert "term_definition_not_ruling" in {x["code"] for x in cg.validate_expc_holding_v20(bad_mal_pos, src_mal)}
    assert cg.validate_expc_holding_v20(dict(bad_mal_pos, holding="안내·기타"), src_mal) == []

    # 부정적 의미 부인('~을 의미하지 않습니다')은 정당한 부정 결론이므로 차단하지 않음
    src_neg_def = "[회답] 같은 조의 “명령”은 내부훈령을 의미하지 않습니다."
    concl_neg_def = "같은 조의 “명령”은 내부훈령을 의미하지 않습니다."
    ok_neg_def = {"holding": "부정", "q_conclusion_sentence": concl_neg_def, "condition": "", "q": concl_neg_def}
    assert cg.validate_expc_holding_v20(ok_neg_def, src_neg_def) == []

    # 2. 사실관계 판단 유보·단순 권고·단순 안내의 긍정/부정 오분류 차단
    src_defer = "[회답] 구체적인 사실관계에 따라 관할 시장이 판단할 사항입니다."
    concl_defer = "구체적인 사실관계에 따라 관할 시장이 판단할 사항입니다."
    bad_defer = {"holding": "긍정", "q_conclusion_sentence": concl_defer, "condition": "", "q": concl_defer}
    assert "simple_guidance_not_ruling" in {x["code"] for x in cg.validate_expc_holding_v20(bad_defer, src_defer)}
    assert cg.validate_expc_holding_v20(dict(bad_defer, holding="안내·기타"), src_defer) == []

    src_rec = "[회답] 이를 위해서는 주민등록번호가 기재되어 있는 신분증을 통한 본인 확인이 권고됩니다."
    concl_rec = "이를 위해서는 주민등록번호가 기재되어 있는 신분증을 통한 본인 확인이 권고됩니다."
    bad_rec = {"holding": "긍정", "q_conclusion_sentence": concl_rec, "condition": "", "q": concl_rec}
    assert "simple_guidance_not_ruling" in {x["code"] for x in cg.validate_expc_holding_v20(bad_rec, src_rec)}
    assert cg.validate_expc_holding_v20(dict(bad_rec, holding="안내·기타"), src_rec) == []

    # 3. 도입 안내문('과정을 안내 드립니다') 및 말미 문의처 문장 차단 (안내·기타여도 비결론)
    src_intro = "[회답] 해양수산인재개발원에서 제공하는 2025년도 교육훈련 과정을 안내 드립니다."
    bad_intro = {"holding": "안내·기타", "q_conclusion_sentence": "해양수산인재개발원에서 제공하는 2025년도 교육훈련 과정을 안내 드립니다.", "condition": "", "q": "해양수산인재개발원에서 제공하는 2025년도 교육훈련 과정을 안내 드립니다."}
    assert "non_conclusion_intro" in {x["code"] for x in cg.validate_expc_holding_v20(bad_intro, src_intro)}

    src_close = "[회답] 이와 관련하여 궁금한 사항이 있으실 경우 우리사무소 운영지원과로 문의하시면 상세하고 친절하게 답변드리겠습니다."
    bad_close = {"holding": "안내·기타", "q_conclusion_sentence": "이와 관련하여 궁금한 사항이 있으실 경우 우리사무소 운영지원과로 문의하시면 상세하고 친절하게 답변드리겠습니다.", "condition": "", "q": "이와 관련하여 궁금한 사항이 있으실 경우 우리사무소 운영지원과로 문의하시면 상세하고 친절하게 답변드리겠습니다."}
    assert "non_conclusion_closing" in {x["code"] for x in cg.validate_expc_holding_v20(bad_close, src_close)}

    # 4. 명시적 복수 질의라도 최대 2건 상한 초과(3건) 차단
    src_three = (
        "[회답] 질의 가에 대하여는 허가를 받을 수 있습니다. "
        "질의 나에 대하여는 신고 대상에 해당하지 않습니다. "
        "질의 다에 대하여는 승인권자가 검토합니다."
    )
    three_items = [
        {"holding": "긍정", "q_conclusion_sentence": "질의 가에 대하여는 허가를 받을 수 있습니다.", "condition": "", "is_multi_query": True, "q": "질의 가에 대하여는 허가를 받을 수 있습니다."},
        {"holding": "부정", "q_conclusion_sentence": "질의 나에 대하여는 신고 대상에 해당하지 않습니다.", "condition": "", "is_multi_query": True, "q": "질의 나에 대하여는 신고 대상에 해당하지 않습니다."},
        {"holding": "안내·기타", "q_conclusion_sentence": "질의 다에 대하여는 승인권자가 검토합니다.", "condition": "", "is_multi_query": True, "q": "질의 다에 대하여는 승인권자가 검토합니다."},
    ]
    assert "max_items_exceeded" in {x["code"] for x in cg.validate_expc_holding_v20(three_items[2], src_three, items_in_row=three_items)}


def test_expc_v20_cycle10_blocks_indirect_neg_cond_truncation_and_intro_query():
    # 1. 간접 부정 극성 반전 ('~인 것은 아니다', '~하기 어렵다', '~해당한다고 볼 수 없다', 대안 제시 부정)
    src_in1 = "[질의요지] 자동 연장되는지?\n[회답] 계약 기간이 만료되었다고 하여 자동으로 연장되는 것은 아닙니다."
    c_in1 = "계약 기간이 만료되었다고 하여 자동으로 연장되는 것은 아닙니다."
    assert "polarity_reversal_affirm_on_neg" in {
        x["code"] for x in cg.validate_expc_holding_v20({"holding": "긍정", "q_conclusion_sentence": c_in1, "condition": "", "q": c_in1}, src_in1)
    }
    assert cg.validate_expc_holding_v20({"holding": "부정", "q_conclusion_sentence": c_in1, "condition": "", "q": c_in1}, src_in1) == []

    src_in2 = "[질의요지] 대상에 해당하는지?\n[회답] 관련 법령 취지상 감면 대상에 해당한다고 볼 수 없습니다."
    c_in2 = "관련 법령 취지상 감면 대상에 해당한다고 볼 수 없습니다."
    assert "polarity_reversal_affirm_on_neg" in {
        x["code"] for x in cg.validate_expc_holding_v20({"holding": "긍정", "q_conclusion_sentence": c_in2, "condition": "", "q": c_in2}, src_in2)
    }

    src_in3 = "[질의요지] 인허가 변경 없이 가능한지?\n[회답] 기존 허가 범위 내에서 이를 처리하기 어렵습니다."
    c_in3 = "기존 허가 범위 내에서 이를 처리하기 어렵습니다."
    assert "polarity_reversal_affirm_on_neg" in {
        x["code"] for x in cg.validate_expc_holding_v20({"holding": "긍정", "q_conclusion_sentence": c_in3, "condition": "", "q": c_in3}, src_in3)
    }

    src_alt = "[질의요지] 방화유리 설치 가능한지?\n[회답] 방화유리는 화재 시 파괴되어 사용할 수 없으므로 망입유리를 사용하여야 할 것으로 판단됩니다."
    c_alt = "방화유리는 화재 시 파괴되어 사용할 수 없으므로 망입유리를 사용하여야 할 것으로 판단됩니다."
    assert "polarity_reversal_indirect_neg" in {
        x["code"] for x in cg.validate_expc_holding_v20({"holding": "긍정", "q_conclusion_sentence": c_alt, "condition": "", "q": c_alt}, src_alt)
    }

    # 이중부정('위법하다고 볼 수 없다', '제외되는 것은 아니다')은 긍정으로 통과
    src_dn = "[회답] 적법한 절차를 거친 경우 위법하다고 볼 수 없습니다."
    c_dn = "적법한 절차를 거친 경우 위법하다고 볼 수 없습니다."
    assert cg.validate_expc_holding_v20({"holding": "긍정", "q_conclusion_sentence": c_dn, "condition": "", "q": c_dn}, src_dn) == []

    # 2. 조건 절단 ('~한 경우에 한하여', 바로 뒤 '다만,' 제한 단서, 단서 접속절 절단, 제외 누락, 앞 절 절단, 배타적 한정어 누락)
    src_ex = "[질의요지] 영업장 변경 가능한지?\n[회답] 건축물 용도가 적합한 경우에 한하여 영업장 변경신고를 할 수 있습니다."
    c_ex = "건축물 용도가 적합한 경우에 한하여 영업장 변경신고를 할 수 있습니다."
    assert "missing_conditional_marker" in {
        x["code"] for x in cg.validate_expc_holding_v20({"holding": "긍정", "q_conclusion_sentence": c_ex, "condition": "", "q": c_ex}, src_ex)
    }

    src_next_prov = (
        "[질의요지] 등록 없이 가능한지?\n"
        "[회답] 일반 소규모 시설은 신고만으로 운영할 수 있습니다. "
        "다만, 위험물 저장시설에 해당하는 경우에는 별도 허가를 받아야 하며 예외에서 제외됩니다."
    )
    c_np = "일반 소규모 시설은 신고만으로 운영할 수 있습니다."
    assert "missing_conditional_marker" in {
        x["code"] for x in cg.validate_expc_holding_v20({"holding": "긍정", "q_conclusion_sentence": c_np, "condition": "", "q": c_np}, src_next_prov)
    }

    src_trunc = "[회답] 원료의약품 공고번호를 기재할 수 있습니다. 다만, 원료의약품 공고번호를 기재할 경우에도 변경관리를 해야 합니다."
    bad_trunc = {
        "holding": "조건부",
        "q_conclusion_sentence": "원료의약품 공고번호를 기재할 수 있습니다.",
        "condition": "원료의약품 공고번호를 기재할 경우에도",
        "q": "원료의약품 공고번호를 기재할 수 있습니다. / 다만, 원료의약품 공고번호를 기재할 경우에도",
    }
    assert "truncated_proviso_span" in {x["code"] for x in cg.validate_expc_holding_v20(bad_trunc, src_trunc)}

    src_drop_ex = "[회답] 유족은 취업지원대상에 해당됩니다. ※ 2016. 6. 23. 이후 등록자인 경우 경도 판정자의 자녀는 취업지원대상에서 제외"
    bad_drop_ex = {
        "holding": "조건부",
        "q_conclusion_sentence": "유족은 취업지원대상에 해당됩니다.",
        "condition": "2016. 6. 23. 이후 등록자인 경우 경도 판정자의 자녀",
        "q": "※ 2016. 6. 23. 이후 등록자인 경우 경도 판정자의 자녀는 취업지원대상에서 제외 / 유족은 취업지원대상에 해당됩니다.",
    }
    assert "condition_drops_exclusion" in {x["code"] for x in cg.validate_expc_holding_v20(bad_drop_ex, src_drop_ex)}
    # '제외'를 포함한 올바른 condition은 통과
    ok_keep_ex = dict(bad_drop_ex, condition="경도 판정자의 자녀는 취업지원대상에서 제외")
    assert cg.validate_expc_holding_v20(ok_keep_ex, src_drop_ex) == []

    src_mid_start = "[회답] 관할 행정관청과 협의하여 적정처리가 가능한지를 검토 받으시기 바라며 가능할 경우 댐퍼를 설치하면 될 것임."
    bad_mid_start = {
        "holding": "조건부",
        "q_conclusion_sentence": "가능할 경우 댐퍼를 설치하면 될 것임.",
        "condition": "가능할 경우",
        "q": "가능할 경우 댐퍼를 설치하면 될 것임.",
    }
    assert "mid_sentence_start" in {x["code"] for x in cg.validate_expc_holding_v20(bad_mid_start, src_mid_start)}

    src_only = "[회답] 부부공동으로 취득한 후 1인 명의로 허가를 받았다면, 허가받은 자의 지분에 대해서만 면제대상에 해당한다."
    c_only = "부부공동으로 취득한 후 1인 명의로 허가를 받았다면, 허가받은 자의 지분에 대해서만 면제대상에 해당한다."
    bad_only = {"holding": "조건부", "q_conclusion_sentence": c_only, "condition": "부부공동으로 취득한 후 1인 명의로 허가를 받았다면", "q": c_only}
    assert "condition_misses_exclusive_limit" in {x["code"] for x in cg.validate_expc_holding_v20(bad_only, src_only)}
    ok_only = dict(bad_only, condition="허가받은 자의 지분에 대해서만")
    assert cg.validate_expc_holding_v20(ok_only, src_only) == []

    # 3. 도입문·질의요지 재진술·주석(※)·열거 단편·기준 안내·유보 뒤 아울러 부가문 차단
    src_ref = "[회답] 1. 해당 기관은 상기의 그림과 아래의 사항을 참조하시어 계획하시기 바랍니다. - 대지 합필여부 확인"
    c_ref = "해당 기관은 상기의 그림과 아래의 사항을 참조하시어 계획하시기 바랍니다."
    assert "non_conclusion_intro" in {
        x["code"] for x in cg.validate_expc_holding_v20({"holding": "안내·기타", "q_conclusion_sentence": c_ref, "condition": "", "q": c_ref}, src_ref)
    }

    src_fn = "[회답] 교육 과정은 2~3주입니다.\n※ 상세 일정은 교육 안내문을 통해 확인바랍니다."
    c_fn = "※ 상세 일정은 교육 안내문을 통해 확인바랍니다."
    assert "non_conclusion_footnote_or_tip" in {
        x["code"] for x in cg.validate_expc_holding_v20({"holding": "안내·기타", "q_conclusion_sentence": c_fn, "condition": "", "q": c_fn}, src_fn)
    }

    src_enum = "[회답] 중점사항은 다음과 같습니다. ① 가격 포함 ② 법령 준수 ④ (용어) 정확한 용어 사용"
    c_enum = "④ (용어) 정확한 용어 사용"
    assert "enum_fragment_not_conclusion" in {
        x["code"] for x in cg.validate_expc_holding_v20({"holding": "안내·기타", "q_conclusion_sentence": c_enum, "condition": "", "q": c_enum}, src_enum)
    }

    src_qr = "[질의요지] 허가 없이 설치할 수 있는지 여부?\n[회답] 귀하께서는 허가 없이 설치할 수 있는지 여부에 대해 질의하셨습니다. 이는 허가가 필요합니다."
    c_qr = "귀하께서는 허가 없이 설치할 수 있는지 여부에 대해 질의하셨습니다."
    assert "query_restatement_not_conclusion" in {
        x["code"] for x in cg.validate_expc_holding_v20({"holding": "안내·기타", "q_conclusion_sentence": c_qr, "condition": "", "q": c_qr}, src_qr)
    }

    src_crit = "[회답] 사업주는 소요될 재원과 사용할 수 있는 재원을 고려하여 출연금의 규모를 정하여야 할 것임."
    c_crit = "사업주는 소요될 재원과 사용할 수 있는 재원을 고려하여 출연금의 규모를 정하여야 할 것임."
    assert "simple_guidance_not_ruling" in {
        x["code"] for x in cg.validate_expc_holding_v20({"holding": "긍정", "q_conclusion_sentence": c_crit, "condition": "", "q": c_crit}, src_crit)
    }

    src_add = (
        "[회답] 제휴수수료 내역 등을 종합 검토해야 할 사안이므로 구체적인 내역을 송부하여 주시면 감사하겠습니다. "
        "아울러, 할인혜택을 광고하는 행위는 유인행위에 해당될 수 있음을 알려드립니다."
    )
    c_add = "아울러, 할인혜택을 광고하는 행위는 유인행위에 해당될 수 있음을 알려드립니다."
    assert "addendum_overrides_deferral" in {
        x["code"] for x in cg.validate_expc_holding_v20({"holding": "긍정", "q_conclusion_sentence": c_add, "condition": "", "q": c_add}, src_add)
    }


def test_deadline_v11_blocks_long_quote_fee_refund_insacheongmun_and_agency_submit():
    # 1. q 150자 초과 차단
    long_q = "시장은 신청서를 받은 날부터 14일 이내에 허가 여부를 결정하여 통지하여야 한다. " + ("가" * 130)
    it_long = {
        "category": "기한",
        "sub_kind": "처리기간",
        "subject": "허가 여부 통지",
        "duration": "14일 이내",
        "q_duration": "14일 이내",
        "start_point": "",
        "q_start_point": "",
        "fee_amount": "",
        "fee_exemption": "",
        "q_fee": "",
        "appeal_org": "",
        "condition": "",
        "q": long_q,
    }
    assert "quote_too_long" in {x["code"] for x in cg.validate_deadline_fee_appeal_v11(it_long, long_q)}

    # 2. 수수료 반환·과오납 환불의 면제·감면 오분류 차단
    src_ref = "납부한 수수료 및 여비는 반환하지 아니한다. 다만, 과오납의 경우에는 환불한다."
    it_ref = {
        "category": "수수료",
        "sub_kind": "수수료(면제·감면)",
        "subject": "수수료 반환",
        "duration": "",
        "q_duration": "",
        "start_point": "",
        "q_start_point": "",
        "fee_amount": "",
        "fee_exemption": "과오납의 경우에는 환불",
        "q_fee": "과오납의 경우에는 환불한다",
        "appeal_org": "",
        "condition": "",
        "q": src_ref,
    }
    assert "fee_refund_not_exemption" in {x["code"] for x in cg.validate_deadline_fee_appeal_v11(it_ref, src_ref)}

    # 3. 인사청문회 기간 비절차 기한 차단
    src_ins = "위원회는 인사청문요청안이 회부된 날부터 15일 이내에 인사청문회를 마쳐야 한다."
    it_ins = {
        "category": "기한",
        "sub_kind": "처리기간",
        "subject": "인사청문회 실시",
        "duration": "15일 이내",
        "q_duration": "15일 이내",
        "start_point": "회부된 날부터",
        "q_start_point": "회부된 날부터",
        "fee_amount": "",
        "fee_exemption": "",
        "q_fee": "",
        "appeal_org": "",
        "condition": "",
        "q": src_ins,
    }
    assert "non_procedural_deadline" in {x["code"] for x in cg.validate_deadline_fee_appeal_v11(it_ins, src_ins)}

    # 4. 행정기관 고지서 발급·신고보상금 지급의 제출·보완·납부기한 오분류 차단
    src_ag = "신고보상금 지급은 특별한 사유가 없는 한 신고일로부터 90일 이내에 지급하여야 한다."
    it_ag = {
        "category": "기한",
        "sub_kind": "제출·보완·납부기한",
        "subject": "신고보상금 지급",
        "duration": "90일 이내",
        "q_duration": "90일 이내",
        "start_point": "신고일로부터",
        "q_start_point": "신고일로부터",
        "fee_amount": "",
        "fee_exemption": "",
        "q_fee": "",
        "appeal_org": "",
        "condition": "",
        "q": src_ag,
    }
    assert "agency_action_not_submit_deadline" in {x["code"] for x in cg.validate_deadline_fee_appeal_v11(it_ag, src_ag)}
    # 처리기간으로 올바르게 분류하면 통과
    assert cg.validate_deadline_fee_appeal_v11(dict(it_ag, sub_kind="처리기간"), src_ag) == []


def test_deadline_v11_blocks_installment_deferral_dunning_kihan_and_structural_errors():
    # 1. 일반재산 매각대금·교환차금 분할납부 허용기간 차단 (5~20년 이내)
    src_inst = "일반재산의 매각대금을 10년이내의 기간으로 매각대금의 잔액에 이자를 붙여 분할납부하게 할 수 있다."
    it_inst = {
        "category": "기한",
        "sub_kind": "제출·보완·납부기한",
        "subject": "일반재산 매각대금 분할납부",
        "duration": "10년이내",
        "q_duration": "10년이내",
        "start_point": "",
        "q_start_point": "",
        "fee_amount": "",
        "fee_exemption": "",
        "q_fee": "",
        "appeal_org": "",
        "condition": "",
        "q": src_inst,
    }
    assert "installment_or_deferral_not_deadline" in {x["code"] for x in cg.validate_deadline_fee_appeal_v11(it_inst, src_inst)}

    # 교환차금 분할납부 (subject에 '분할납부' 단어가 없어도 본문 q에서 차단)
    src_exch = "공유재산과 교환할 때 발생하는 교환차금은 5년 이내의 기간으로 이자를 붙여 분할납부하게 할 수 있다."
    it_exch = dict(it_inst, subject="교환차금", duration="5년 이내", q_duration="5년 이내", q=src_exch)
    assert "installment_or_deferral_not_deadline" in {x["code"] for x in cg.validate_deadline_fee_appeal_v11(it_exch, src_exch)}

    # 납부유예·징수유예 기간 차단
    src_def = "천재지변의 경우 시장은 6개월 이내의 기간으로 사용료의 징수유예를 할 수 있다."
    it_def = dict(it_inst, subject="사용료 징수유예", duration="6개월 이내", q_duration="6개월 이내", q=src_def)
    assert "installment_or_deferral_not_deadline" in {x["code"] for x in cg.validate_deadline_fee_appeal_v11(it_def, src_def)}

    # 정당한 납부기한 뒤에 '다만, ... 월 단위로 분납할 수 있다' 단서가 붙은 경우는 오탐 없이 통과
    src_legit_pay = "사용 허가를 받은 사용자는 사용 허가 통지를 받은 날로부터 2일 이내에 사용료를 납부하여야 한다. 다만, 1개월 이상 계속 사용하는 경우에는 월 단위로 분납할 수 있다."
    it_legit_pay = {
        "category": "기한",
        "sub_kind": "제출·보완·납부기한",
        "subject": "사용료 납부",
        "duration": "2일 이내",
        "q_duration": "2일 이내",
        "start_point": "사용 허가 통지를 받은 날로부터",
        "q_start_point": "사용 허가 통지를 받은 날로부터",
        "fee_amount": "",
        "fee_exemption": "",
        "q_fee": "",
        "appeal_org": "",
        "condition": "",
        "q": src_legit_pay,
    }
    assert cg.validate_deadline_fee_appeal_v11(it_legit_pay, src_legit_pay) == []

    # 반대로 '다만,' 단서 안의 분할납부 기간을 추출한 경우는 정확히 차단
    src_proviso_inst = "매각대금은 60일 이내에 납부하여야 한다. 다만, 5년 이내의 기간으로 분할납부하게 할 수 있다."
    it_proviso_inst = dict(it_inst, subject="매각대금 납부", duration="5년 이내", q_duration="5년 이내", q=src_proviso_inst)
    assert "installment_or_deferral_not_deadline" in {
        x["code"] for x in cg.validate_deadline_fee_appeal_v11(it_proviso_inst, src_proviso_inst)
    }

    # 2. 복합 독촉장 '기한을 붙인 독촉장' 차단 (분리된 2문장 독촉장은 통과)
    src_dun_kh = "시장은 납부기한이 경과한 날로부터 15일 이내에 10일 이내의 납부기한을 붙인 독촉장을 발부하여야 한다."
    it_dun_kh = dict(it_inst, sub_kind="처리기간", subject="독촉장 발부", duration="15일 이내", q_duration="15일 이내", q=src_dun_kh)
    assert "compound_dunning_mixed" in {x["code"] for x in cg.validate_deadline_fee_appeal_v11(it_dun_kh, src_dun_kh)}

    src_dun_sep = "관리자는 납부기한 경과 후 15일 이내에 독촉장을 발부하여야 한다. 이 경우 납부기한은 발부일부터 10일 이내로 한다."
    it_dun_sep = dict(
        it_inst,
        sub_kind="처리기간",
        subject="독촉장 발부",
        duration="15일 이내",
        q_duration="15일 이내",
        start_point="납부기한 경과 후",
        q_start_point="납부기한 경과 후",
        q="관리자는 납부기한 경과 후 15일 이내에 독촉장을 발부하여야 한다.",
    )
    assert cg.validate_deadline_fee_appeal_v11(it_dun_sep, src_dun_sep) == []

    # 3. 수수료 면제·감면 '다음 각 호' 도입문 단독 인용 차단
    src_stub = "① 다음 각 호의 어느 하나에 해당하는 경우에는 수수료를 면제한다. 1. 수급권자"
    it_stub = {
        "category": "수수료",
        "sub_kind": "수수료(면제·감면)",
        "subject": "수수료를 면제한다",
        "duration": "",
        "q_duration": "",
        "start_point": "",
        "q_start_point": "",
        "fee_amount": "",
        "fee_exemption": "수수료를 면제한다",
        "q_fee": "수수료를 면제한다",
        "appeal_org": "",
        "condition": "",
        "q": "① 다음 각 호의 어느 하나에 해당하는 경우에는 수수료를 면제한다.",
    }
    assert "fee_exemption_stub_without_items" in {x["code"] for x in cg.validate_deadline_fee_appeal_v11(it_stub, src_stub)}

    # 4. 불복절차의 기한/신청·신고기한 대분류 오분류 차단
    src_app_dl = "조정안에 불복이 있는 자는 조정안을 제시받은 날부터 15일 이내에 위원회에 조정을 신청할 수 있다."
    it_app_dl = dict(
        it_inst,
        sub_kind="신청·신고기한",
        subject="조정 신청",
        duration="15일 이내",
        q_duration="15일 이내",
        start_point="조정안을 제시받은 날부터",
        q_start_point="조정안을 제시받은 날부터",
        q=src_app_dl,
    )
    assert "appeal_misclassified_as_deadline" in {x["code"] for x in cg.validate_deadline_fee_appeal_v11(it_app_dl, src_app_dl)}

    # 5. 행정기관장 직권 재심사 요구의 불복 오분류 차단 (민원인 재심사 요청은 통과)
    src_ex_off = "군수는 수상대상자로 결정된 자 중 재심이 필요하다고 판단될 경우 재심사를 요구할 수 있다."
    it_ex_off = {
        "category": "불복",
        "sub_kind": "심사청구·재심사",
        "subject": "재심사",
        "duration": "",
        "q_duration": "",
        "start_point": "",
        "q_start_point": "",
        "fee_amount": "",
        "fee_exemption": "",
        "q_fee": "",
        "appeal_org": "",
        "condition": "재심이 필요하다고 판단될 경우",
        "q": src_ex_off,
    }
    assert "agency_internal_review_not_appeal" in {x["code"] for x in cg.validate_deadline_fee_appeal_v11(it_ex_off, src_ex_off)}

    src_cit_rev = "불채택 통지를 받은 제안자는 그 통지를 받은 날부터 15일 이내에 시장에게 재심사를 요청할 수 있다."
    it_cit_rev = dict(it_ex_off, condition="", duration="15일 이내", q_duration="15일 이내", start_point="그 통지를 받은 날부터", q_start_point="그 통지를 받은 날부터", q=src_cit_rev)
    assert cg.validate_deadline_fee_appeal_v11(it_cit_rev, src_cit_rev) == []

    # 6. 행정기관장의 상급기관·의회 제출 의무의 제출·보완·납부기한 오분류 차단
    src_int_sub = "시장은 녹색제품 구매이행계획을 취합하여 매년 1월 말까지 도지사에게 제출하여야 한다."
    it_int_sub = dict(it_inst, subject="구매이행계획 제출", duration="1월 말까지", q_duration="1월 말까지", q=src_int_sub)
    assert "agency_internal_submit_not_citizen_deadline" in {
        x["code"] for x in cg.validate_deadline_fee_appeal_v11(it_int_sub, src_int_sub)
    }

    # 7. 작성·산정 기준 시점('~기준으로') 기산점 오기 차단
    src_basis = "판매대행점은 판매량을 매월 말 기준으로 작성하여 다음 달 10일까지 시장에게 제출하여야 한다."
    it_basis = dict(
        it_inst,
        subject="판매량 제출",
        duration="다음 달 10일까지",
        q_duration="다음 달 10일까지",
        start_point="매월 말 기준으로",
        q_start_point="매월 말 기준으로",
        q=src_basis,
    )
    assert "fake_start_point_basis_date" in {x["code"] for x in cg.validate_deadline_fee_appeal_v11(it_basis, src_basis)}


# ---------------------------------------------------------------------------
# 3. EvidenceLedger check_record + schematag.check_subquotes 통합 검증
# ---------------------------------------------------------------------------

def test_check_record_enforces_vnext_schema_validators():
    ledger = cg.EvidenceLedger([
        {
            "unit_key": "ORDIN:TEST_01/제5조",
            "eid": "EID-TEST-01",
            "sha": "abc123",
            "text": "시장은 신청서를 받은 날부터 10일 이내에 허가증을 교부하여야 한다.",
        },
        {
            "unit_key": "EXPC:999999",
            "eid": "EID-EXPC-99",
            "sha": "def456",
            "text": "[질의요지] 가능 여부?\n[회답] 이 사안의 경우 신청을 할 수 있습니다.",
        },
    ])

    # Missing q_start_point triggers mech=fail ('스-1')
    rec_bad = {
        "tag_id": "T1",
        "category": "deadline_fee_appeal_v11",
        "unit_key": "ORDIN:TEST_01/제5조",
        "cite": "시장은 신청서를 받은 날부터 10일 이내에 허가증을 교부하여야 한다.",
        "fields": {
            "category": "기한",
            "sub_kind": "처리기간",
            "subject": "허가증 교부",
            "duration": "10일 이내",
            "q_duration": "10일 이내",
            "start_point": "신청서를 받은 날부터",
            "q_start_point": "",
        },
    }
    chk_bad = cg.check_record(ledger, rec_bad, check_fields=True)
    assert chk_bad["mech"] == "fail"
    assert chk_bad["skip_llm_audit"] is True
    assert any("missing_q_start_point" in x for x in chk_bad["issues"])

    # Valid v1.1 passes mech=pass
    rec_ok = json.loads(json.dumps(rec_bad))
    rec_ok["fields"]["q_start_point"] = "신청서를 받은 날부터"
    chk_ok = cg.check_record(ledger, rec_ok, check_fields=True)
    assert chk_ok["mech"] == "pass", chk_ok

    # EXPC stays isolated in official_interp_by_key (Layer 1 invariant) and validates via guard + schematag
    assert "EXPC:999999" in ledger.official_interp_by_key
    assert "EXPC:999999" not in ledger.by_key
    expc_text = ledger.official_interp_by_key["EXPC:999999"]["text"]
    expc_spec = cg.get_schema_spec("expc_holding_v20")
    expc_ok = {
        "holding": "긍정",
        "q_conclusion_sentence": "이 사안의 경우 신청을 할 수 있습니다.",
        "condition": "",
        "q": "이 사안의 경우 신청을 할 수 있습니다.",
    }
    assert cg.guard("expc_holding_v20", expc_ok, expc_ok["q"], expc_text) == []
    assert st.check_subquotes([expc_ok], expc_spec, expc_text) == []

    expc_bad = dict(expc_ok, holding="부정")
    flags_bad = cg.guard("expc_holding_v20", expc_bad, expc_bad["q"], expc_text)
    assert any(f["flag"] == "schema:polarity_reversal_deny_on_pos" for f in flags_bad), flags_bad
    errs_bad = st.check_subquotes([expc_bad], expc_spec, expc_text)
    assert any("polarity_reversal_deny_on_pos" in e for e in errs_bad), errs_bad


def test_expc_v20_cycle11_blocks_non_competent_ref_and_timing_wh_affirm():
    """11사이클 CGM 잔여 2건 미세 가드(비소관 참고문 단정·시기 의문사 긍정 오분류) 및 오탐 0 검증."""
    # 1. 비소관·해석권한 없음 명시 후 '참고로' 문단을 조건부/긍정으로 추출 → 차단
    src_nc = (
        "[제목] 지방계약법상 평가위원 명단 비공개 가능 여부\n"
        "[회답] 따라서 귀 질의 사항은 지방계약법 사항이므로 행정안전부에서 답변하여야할 사항이며, "
        "조달청은 해석 권한이 없음을 알려드립니다. "
        "참고로, 국가계약 기준 제7조에 따라 공개가 원칙이나 평가 공정성 확보를 위하여 필요한 경우에는 실명을 공개하지 아니할 수 있습니다. "
        "따라서 평가의 공정성 확보를 위하여 필요하다고 인정되는 경우에는 평가위원 실명은 공개하지 아니할 수 있습니다."
    )
    concl_nc = "따라서 평가의 공정성 확보를 위하여 필요하다고 인정되는 경우에는 평가위원 실명은 공개하지 아니할 수 있습니다."
    it_nc_bad = {
        "holding": "조건부",
        "q_conclusion_sentence": concl_nc,
        "condition": "평가의 공정성 확보를 위하여 필요하다고 인정되는 경우",
        "is_multi_query": False,
        "q": concl_nc,
    }
    codes_nc = {x["code"] for x in cg.validate_expc_holding_v20(it_nc_bad, src_nc)}
    assert "non_competent_ref_not_ruling" in codes_nc, codes_nc

    # 비소관 회신을 올바르게 '안내·기타'로 분류하면 통과
    it_nc_ok = {
        "holding": "안내·기타",
        "q_conclusion_sentence": "따라서 귀 질의 사항은 지방계약법 사항이므로 행정안전부에서 답변하여야할 사항이며, 조달청은 해석 권한이 없음을 알려드립니다.",
        "condition": "",
        "is_multi_query": False,
        "q": "따라서 귀 질의 사항은 지방계약법 사항이므로 행정안전부에서 답변하여야할 사항이며, 조달청은 해석 권한이 없음을 알려드립니다.",
    }
    assert cg.validate_expc_holding_v20(it_nc_ok, src_nc) == []

    # 2. 의문사 시기 질의('언제 제출이 가능한가요?')에 정기 일정 안내를 무조건 긍정으로 분류 → 차단
    src_wh = (
        "[제목] 굴착을 수반하는 점용 사업계획서는 언제 제출이 가능한가요?\n"
        "[질의요지] 굴착을 수반하는 점용 사업계획서는 언제 제출이 가능한가요?\n"
        "[회답] 도로법 시행령 제56조에 따라 굴착공사시행자는 매년 1월·4월·7월 및 10월 중에 도로관리청에 제출할 수 있습니다."
    )
    concl_wh = "도로법 시행령 제56조에 따라 굴착공사시행자는 매년 1월·4월·7월 및 10월 중에 도로관리청에 제출할 수 있습니다."
    it_wh_bad = {
        "holding": "긍정",
        "q_conclusion_sentence": concl_wh,
        "condition": "",
        "is_multi_query": False,
        "q": concl_wh,
    }
    codes_wh = {x["code"] for x in cg.validate_expc_holding_v20(it_wh_bad, src_wh)}
    assert "timing_wh_query_not_affirm" in codes_wh, codes_wh

    # 동일 회답을 '안내·기타'로 분류하면 통과
    it_wh_ok = dict(it_wh_bad, holding="안내·기타")
    assert cg.validate_expc_holding_v20(it_wh_ok, src_wh) == []

    # 오탐 방지 1: 고정 존속만료일 질의('최대 존속기간은 언제까지 인지?')는 기존 EXPC 통과 유지
    src_expc_date = (
        "[질의요지] 위원회의 최대 존속기간은 언제까지 인지?\n"
        "[회답] 위원회의 최대 존속기간은 2017년 6월 12일까지라고 할 것입니다."
    )
    concl_expc_date = "위원회의 최대 존속기간은 2017년 6월 12일까지라고 할 것입니다."
    it_expc_date = {
        "holding": "긍정",
        "q_conclusion_sentence": concl_expc_date,
        "condition": "",
        "is_multi_query": False,
        "q": concl_expc_date,
    }
    assert cg.validate_expc_holding_v20(it_expc_date, src_expc_date) == []

    # 오탐 방지 2: 가부 질의('여부')에 기한이 함께 언급된 정상 긍정 회답은 통과
    src_yn = (
        "[질의요지] 매년 1월 중에도 신청서 제출 가능 여부?\n"
        "[회답] 관련 법령에 따라 매년 1월 중에도 신청서를 제출할 수 있습니다."
    )
    concl_yn = "관련 법령에 따라 매년 1월 중에도 신청서를 제출할 수 있습니다."
    it_yn = {
        "holding": "긍정",
        "q_conclusion_sentence": concl_yn,
        "condition": "",
        "is_multi_query": False,
        "q": concl_yn,
    }
    assert cg.validate_expc_holding_v20(it_yn, src_yn) == []
