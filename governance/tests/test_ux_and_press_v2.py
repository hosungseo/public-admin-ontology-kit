#!/usr/bin/env python3
"""15사이클 정식 프로덕션 스키마 2종(public_ux_writing_v2, press_policy_meta_v20),
Plug-in Spec v2 modal_preservation_rules 확장, 0원 프리게이트, 스키마 성적표 CLI 오프라인 테스트.

외부 유료 API 호출 $0 (Jev=0, 100% 공개 법령서식·보도자료 골든 픽스처 단위·통합 테스트).
서호성 개인 실험 도구 · 행정안전부 공식 서비스 아님.
"""

from __future__ import annotations

import contextlib
import io
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "tag") not in sys.path:
    sys.path.insert(0, str(ROOT / "tag"))

from governance import citation_guard as cg  # noqa: E402
from governance import schema_cli as sc  # noqa: E402
import schematag as st  # noqa: E402


SCHEMAS_DIR = ROOT / "schemas"
FIXTURES_DIR = SCHEMAS_DIR / "examples" / "fixtures"


# ---------------------------------------------------------------------------
# 1. Plug-in Spec v2 확장: modal_preservation_rules (G_MODAL_LOCK 선언적 가드)
# ---------------------------------------------------------------------------

def test_plugin_v2_modal_preservation_rules_declarative_and_validation():
    spec = {
        "name": "modal_lock_test",
        "schema_id": "modal-lock-test",
        "version": "1.0",
        "title": "법적 의무 보존 선언적 가드 시험",
        "instructions": "원문 의무를 약화하지 마라.",
        "fields": {
            "criterion": {"type": "enum", "enum": ["C1", "C6"], "required": True, "desc": "기준"},
            "q_span": {"type": "string", "required": True, "desc": "원문 구절"},
            "suggested_rewrite": {"type": "string", "required": True, "from_source": False, "desc": "대체문구"},
        },
        "evidence": {"field": "q", "rule": "원문 그대로", "min_len": 4},
        "guards": {
            "spec_version": "2.0",
            "modal_preservation_rules": [
                {
                    "source_field": "q_span",
                    "target_field": "suggested_rewrite",
                    "when": {"criterion": "C1"},
                    "source_regex": "(?:하여야|해야)\\s*(?:함|합니다|한다)",
                    "forbid_target_regex": "(?:하실|할)\\s*수\\s*있습니다|하시면\\s*됩니다",
                    "allow_target_regex": "해\\s*주세요|하셔야\\s*합니다|신고해\\s*주세요",
                    "code": "modal_obligation_downgrade",
                    "detail": "법정 의무를 임의 표현으로 약화함",
                }
            ],
        },
    }
    val = sc.validate_schema_spec(spec)
    assert val["valid"] is True, val
    assert val["guards"]["modal_preservation_rules"] == 1

    prompt, _ = st.compile_schema(spec)
    assert "modal_preservation_rules" in prompt

    src = "지위를 승계한 자는 30일 이내에 등록청에 신고하여야 함."
    # 의무 → 임의 약화 차단
    bad_rw = {
        "criterion": "C1",
        "q_span": "30일 이내에 등록청에 신고하여야 함.",
        "suggested_rewrite": "30일 이내에 등록청에 신고하실 수 있습니다.",
        "q": src,
    }
    codes = {x["code"] for x in cg.validate_declarative_guards(spec, bad_rw, src)}
    assert "modal_obligation_downgrade" in codes

    # '하시면 됩니다' 임의 약화도 차단
    bad_rw2 = dict(bad_rw, suggested_rewrite="30일 이내에 등록청에 신고하시면 됩니다.")
    assert "modal_obligation_downgrade" in {x["code"] for x in cg.validate_declarative_guards(spec, bad_rw2, src)}

    # 의무 보존 정중 요청('~신고해 주세요', '~신고하셔야 합니다')은 통과
    ok_rw1 = dict(bad_rw, suggested_rewrite="30일 이내에 등록청에 신고해 주세요.")
    ok_rw2 = dict(bad_rw, suggested_rewrite="30일 이내에 등록청에 신고하셔야 합니다.")
    assert cg.validate_declarative_guards(spec, ok_rw1, src) == []
    assert cg.validate_declarative_guards(spec, ok_rw2, src) == []

    # when 조건 불일치(C6)에는 미적용
    other_crit = dict(bad_rw, criterion="C6")
    assert cg.validate_declarative_guards(spec, other_crit, src) == []

    # 존재하지 않는 필드 참조 및 ReDoS 정규식 조기 탐지
    bad_ref = json.loads(json.dumps(spec))
    bad_ref["guards"]["modal_preservation_rules"][0]["target_field"] = "no_such_field"
    bad_ref["guards"]["modal_preservation_rules"][0]["when"] = {"typo_field": "C1"}
    vr_ref = sc.validate_schema_spec(bad_ref)
    assert vr_ref["valid"] is False
    assert any("no_such_field" in e for e in vr_ref["errors"])
    assert any("typo_field" in e for e in vr_ref["errors"])

    bad_redos = json.loads(json.dumps(spec))
    bad_redos["guards"]["modal_preservation_rules"][0]["source_regex"] = "(하여야+)+$"
    with pytest.raises(ValueError, match="ReDoS"):
        cg.compile_declarative_guards(bad_redos)


# ---------------------------------------------------------------------------
# 2. 정식 스키마 ①: public_ux_writing_v2 (행정정음 v2.4+ 골든 픽스처 & 가드)
# ---------------------------------------------------------------------------

def test_public_ux_writing_v2_schema_validate_check_and_graph_mapping(tmp_path: Path):
    spec_path = SCHEMAS_DIR / "public_ux_writing_v2.json"
    spec, _ = sc.resolve_schema_file(str(spec_path))
    val = sc.validate_schema_spec(spec)
    assert val["valid"] is True, val
    assert val["schema_id"] == "public-ux-writing"
    assert val["version"] == "2.4"
    assert val["guards"]["modal_preservation_rules"] == 1
    assert val["guards"]["label_polarity_rules"] == 3
    assert val["guards"]["graph_mapping_enabled"] is True

    rep = sc.check_results_with_schema(
        spec,
        FIXTURES_DIR / "public_ux_writing_v2_rows.jsonl",
        FIXTURES_DIR / "public_ux_writing_v2_results.jsonl",
    )
    assert rep["total_rows"] == 4
    assert rep["total_items"] == 7
    assert rep["passed_items"] == 7, rep
    assert rep["failed_items"] == 0
    assert rep["mapped_edges"] >= 4

    # map-graph 자동 매핑 확인
    out_g = tmp_path / "ux_v2_graph.jsonl"
    mg = sc.build_mapped_graph(
        spec,
        FIXTURES_DIR / "public_ux_writing_v2_rows.jsonl",
        FIXTURES_DIR / "public_ux_writing_v2_results.jsonl",
        out_g,
    )
    assert mg["passed_items"] == 7
    assert mg["mapped_statute_edges"] >= 4


def test_public_ux_writing_v2_modal_lock_cheongsan_and_decoy_blocking():
    # 1) G_MODAL_LOCK: 의무('하여야 함') → 임의('하실 수 있습니다') 차단
    row_c1 = {
        "id": "FORM:MODAL:1",
        "source": "forms.db",
        "title": "사업자 지위승계 신고서",
        "is_apply": 1,
        "text": "[문서유형] 법령 별지서식\n[서식명] 사업자 지위승계 신고서\n[본문]\n지위를 승계한 날부터 30일 이내에 그 사실을 등록청에 신고하여야 함.",
    }
    bad_modal = {
        "criterion": "C1_ONE_SIDED_CMD",
        "principle": "존중·공감",
        "problem_type": "음슴체 의무 고지",
        "q_problem_span": "30일 이내에 그 사실을 등록청에 신고하여야 함.",
        "reason": "음슴체 표현입니다.",
        "suggested_rewrite": "30일 이내에 그 사실을 등록청에 신고하실 수 있습니다.",
        "q": "30일 이내에 그 사실을 등록청에 신고하여야 함.",
    }
    passed, dropped = cg.guard_public_ux_writing_v2(row_c1, [bad_modal])
    assert passed == []
    assert dropped[0]["drop_code"] == "modal_obligation_downgrade"

    ok_modal = dict(bad_modal, suggested_rewrite="30일 이내에 그 사실을 등록청에 신고해 주세요.")
    passed_ok, dropped_ok = cg.guard_public_ux_writing_v2(row_c1, [ok_modal])
    assert len(passed_ok) == 1 and dropped_ok == []

    # 2) B-2 유일 진성 H 사례('(퇴역, 퇴역유족)연금 청산 청구서') → '청산' 제외어로 100% 사전·사후 차단!
    row_cheongsan = {
        "id": "FORM:CHEONGSAN:1",
        "source": "forms.db",
        "title": "(퇴역, 퇴역유족)연금 청산 청구서",
        "is_apply": 1,
        "text": "[문서유형] 법령 별지서식\n[서식명] (퇴역, 퇴역유족)연금 청산 청구서\n[본문]\n국적 상실 또는 국외 이주로 인한 연금 청산을 청구합니다.",
    }
    assert cg.prescan_public_ux_writing_v2(row_cheongsan) == []
    item_cs = {
        "criterion": "C5_HARD_MOMENT_NO_EMPATHY",
        "principle": "존중·공감",
        "problem_type": "유족 민원 공감 부재",
        "q_problem_span": "(퇴역, 퇴역유족)연금 청산 청구서",
        "reason": "유족 민원에 위로 문구가 없습니다.",
        "suggested_rewrite": "깊은 위로의 말씀을 드립니다. 담당 부서로 문의해 주세요.",
    }
    p_cs, d_cs = cg.guard_public_ux_writing_v2(row_cheongsan, [item_cs])
    assert p_cs == [] and d_cs[0]["drop_code"] == "ux2_c5_not_hard_moment"

    # 3) C5 일상 민원(재발급·취소·지급정지·법인) 차단 vs 진성 위기 민원(긴급지원비 신청서) 통과
    row_reissue = {
        "id": "FORM:REISSUE:1",
        "source": "forms.db",
        "title": "장애인등록증 재발급 신청서",
        "is_apply": 1,
        "text": "[문서유형] 법령 별지서식\n[서식명] 장애인등록증 재발급 신청서\n[본문]\n분실·훼손으로 장애인등록증 재발급을 신청합니다.",
    }
    assert cg.prescan_public_ux_writing_v2(row_reissue) == []

    row_crisis = {
        "id": "FORM:CRISIS:1",
        "source": "forms.db",
        "title": "긴급지원비 신청서",
        "is_apply": 1,
        "text": "[문서유형] 법령 별지서식\n[서식명] 긴급지원비 신청서\n[본문]\n긴급지원 대상자 인적사항을 기재하여 제출합니다.",
    }
    cands_crisis = cg.prescan_public_ux_writing_v2(row_crisis)
    assert any(c["criterion"] == "C5_HARD_MOMENT_NO_EMPATHY" for c in cands_crisis)

    # 4) 양호·오탐유인 문서 100% 차단 (처리절차 도표·수신처 귀하·소유격 귀하의·요건목록·법령고유명사·보호문구·조건부 강제집행·연료 경유·킬로바이트)
    decoy_form = {
        "id": "FORM:DECOY:1",
        "source": "forms.db",
        "title": "공공임대주택 신청서",
        "is_apply": 1,
        "text": (
            "[문서유형] 법령 별지서식\n[서식명] 공공임대주택 신청서\n[본문]\n"
            "「성폭력범죄의 처벌 등에 관한 특례법」에 따른 보호 대상자는 압류금지 계좌를 이용할 수 있으며 불이익을 받지 않습니다. "
            "귀하의 신청에 대하여 접수 결과를 알려드립니다. "
            "지원 요건은 전용면적 85㎡ 이하일 것. "
            "경유차 교체 시 첨부파일 크기는 500킬로바이트 이내입니다. "
            "기한 내에 이의를 제기하지 않거나 납부하지 않았을 때에는 강제집행 절차가 진행됩니다. "
            "폐업 신고를 하는 경우 신고증을 반납해 주세요. "
            "서울특별시장 귀하\n"
            "1. 유의사항: 거짓으로 작성하면 과태료가 부과됩니다.\n"
            "처리절차: 신청인 → 경유기관 → 처분청 송부"
        ),
    }
    # 0원 후보탐지기에서 오탐 후보 0건
    assert cg.prescan_public_ux_writing_v2(decoy_form) == []

    decoy_attempts = [
        {"criterion": "C1_ONE_SIDED_CMD", "q_problem_span": "서울특별시장 귀하", "suggested_rewrite": "서울특별시청에 제출해 주세요."},
        {"criterion": "C1_ONE_SIDED_CMD", "q_problem_span": "귀하의 신청에 대하여 접수 결과를 알려드립니다.", "suggested_rewrite": "신청 결과를 안내해 드립니다."},
        {"criterion": "C1_ONE_SIDED_CMD", "q_problem_span": "전용면적 85㎡ 이하일 것.", "suggested_rewrite": "전용면적 85㎡ 이하이어야 합니다."},
        {"criterion": "C2_WARNING_FIRST", "q_problem_span": "「성폭력범죄의 처벌 등에 관한 특례법」에 따른 보호 대상자", "suggested_rewrite": "관련 법령에 따른 보호 대상자입니다."},
        {"criterion": "C2_WARNING_FIRST", "q_problem_span": "압류금지 계좌를 이용할 수 있으며 불이익을 받지 않습니다.", "suggested_rewrite": "압류금지 계좌로 안전하게 보호됩니다."},
        {"criterion": "C2_WARNING_FIRST", "q_problem_span": "폐업 신고를 하는 경우 신고증을 반납해 주세요.", "suggested_rewrite": "폐업 신고 시 신고증을 돌려주세요."},
        {"criterion": "C2_WARNING_FIRST", "q_problem_span": "거짓으로 작성하면 과태료가 부과됩니다.", "suggested_rewrite": "사실대로 작성해 주세요. 거짓 작성 시 과태료가 부과될 수 있습니다."},
        {"criterion": "C3_COERCED_PLEDGE", "q_problem_span": "기한 내에 이의를 제기하지 않거나 납부하지 않았을 때에는 강제집행 절차가 진행됩니다.", "suggested_rewrite": "기한 내에 이의신청하시거나 납부해 주세요."},
        {"criterion": "C6_JARGON_CODE_TYPO", "q_problem_span": "경유차 교체 시 첨부파일 크기는 500킬로바이트 이내입니다.", "suggested_rewrite": "디젤차 교체 시 첨부파일은 500KB 이내로 올려 주세요."},
        {"criterion": "C6_JARGON_CODE_TYPO", "q_problem_span": "신청인 → 경유기관 → 처분청 송부", "suggested_rewrite": "신청인에서 처리기관으로 전달됩니다."},
    ]
    p_dec, d_dec = cg.guard_public_ux_writing_v2(decoy_form, decoy_attempts)
    assert p_dec == [], f"Decoys must be 0% FP, got: {p_dec}"
    assert len(d_dec) == len(decoy_attempts)

    # 5) 웹 민원안내문 [근거법령]·[접수-처리] 메타 구간 차단 + C4 복합요청서·기존 불복안내 차단
    minwon_decoy = {
        "id": "MINWON:DECOY:1",
        "source": "minwon_info_20251231.db",
        "title": "일반 민원 신청",
        "text": (
            "[문서유형] 웹 민원안내문\n[사무명] 일반 민원 신청\n"
            "[사무개요] 온라인으로 간편하게 신청해 주세요.\n"
            "[접수-처리] *경유: 시군구청 → 시도청\n"
            "[근거법령] 「특정범죄 가중처벌 등에 관한 법률」 제5조"
        ),
    }
    assert cg.prescan_public_ux_writing_v2(minwon_decoy) == []
    p_inq, d_inq = cg.guard_public_ux_writing_v2(minwon_decoy, [
        {"criterion": "C6_JARGON_CODE_TYPO", "q_problem_span": "*경유: 시군구청 → 시도청", "suggested_rewrite": "시군구청을 거쳐 시도청으로 전달됩니다."},
        {"criterion": "C2_WARNING_FIRST", "q_problem_span": "「특정범죄 가중처벌 등에 관한 법률」 제5조", "suggested_rewrite": "관련 법률 제5조에 따릅니다."},
    ])
    assert p_inq == [] and len(d_inq) == 2

    # C4: 복합 요청서('요청서') 및 이미 불복 안내가 있는 부정 통지서 제외
    row_c4_req = {
        "id": "FORM:C4:REQ",
        "source": "forms.db",
        "title": "허가 불승인 요청서",
        "text": "[문서유형] 법령 별지서식\n[서식명] 허가 불승인 요청서\n[본문]\n불승인 처분을 요청합니다.",
    }
    row_c4_has_rem = {
        "id": "FORM:C4:REM",
        "source": "forms.db",
        "title": "영업허가 불허가 통지서",
        "is_apply": 0,
        "text": "[문서유형] 법령 별지서식\n[서식명] 영업허가 불허가 통지서\n[본문]\n신청에 대해 불허가 결정하였습니다. 이의가 있는 경우 90일 이내에 행정심판을 청구할 수 있습니다.",
    }
    assert cg.prescan_public_ux_writing_v2(row_c4_req) == []
    assert cg.prescan_public_ux_writing_v2(row_c4_has_rem) == []


# ---------------------------------------------------------------------------
# 3. 정식 스키마 ②: press_policy_meta_v20 (0원 프리게이트 + 부분 칸 강등 가드)
# ---------------------------------------------------------------------------

def test_press_policy_meta_v20_schema_validate_and_check():
    spec_path = SCHEMAS_DIR / "press_policy_meta_v20.json"
    spec, _ = sc.resolve_schema_file(str(spec_path))
    val = sc.validate_schema_spec(spec)
    assert val["valid"] is True, val
    assert val["schema_id"] == "press_policy_meta"
    assert val["version"] == "2.0"
    assert val["guards"]["pre_gate_enabled"] is True
    assert val["guards"]["required_subquotes"] == 5

    rep = sc.check_results_with_schema(
        spec,
        FIXTURES_DIR / "press_policy_meta_v20_rows.jsonl",
        FIXTURES_DIR / "press_policy_meta_v20_results.jsonl",
    )
    assert rep["total_rows"] == 2
    assert rep["total_items"] == 2
    assert rep["passed_items"] == 2, rep
    assert rep["failed_items"] == 0
    assert rep["mapped_edges"] >= 1


def test_press_policy_meta_v20_pre_gate_blocks_all_noise_and_milestones():
    noise_cases = [
        ("[제목] ○○보도에 대한 보도설명자료\n[본문] 언론 보도에 대하여 사실은 이렇습니다. 신청 절차는 변경되지 않았습니다.", "PRE_TITLE_BLOCK"),
        ("[제목] 과장급 인사발령\n[본문] 5월 1일자 과장급 전보 인사를 시행합니다.", "PRE_TITLE_BLOCK"),
        ("[제목] 장관, 폭염 대비 건설현장 방문 점검\n[본문] 장관은 7월 10일 현장을 방문해 안전을 점검했다.", "PRE_TITLE_BLOCK"),
        ("[제목] 2023 공공데이터 활용 정책 포럼 개최\n[본문] 행정안전부는 10월 5일 정책 포럼을 개최한다.", "PRE_TITLE_BLOCK"),
        ("[제목] 지자체-공공기관 디지털 행정 업무협약(MOU) 체결\n[본문] 양 기관은 6월 12일 업무협약을 체결했다.", "PRE_TITLE_BLOCK"),
        ("[제목] 하계 휴가철 불법 어업 집중단속 실시\n[본문] 7월 1일부터 8월 31일까지 전국 합동 집중단속에 나선다.", "PRE_TITLE_BLOCK"),
        ("[제목] 상반기 수출입 동향 및 추진실적 발표\n[본문] 올해 상반기 수출이 전년 대비 5% 증가했다.", "PRE_TITLE_BLOCK"),
        ("[제목] 도로교통법 개정안 국무회의 의결\n[본문] 개정안이 국무회의에서 의결되어 국회에 제출될 예정이다.", "PRE_TITLE_BLOCK"),
        ("[제목] 청년 지원사업 대상 지자체 선정 발표\n[본문] 공모 심사를 거친 결과 10개 지자체가 최종 선정되었다고 밝혔다.", "PRE_TITLE_BLOCK"),
        # B-2 초엄격 경계 사례: 신청 실적 돌파/넘어 헤드라인 0원 사전 차단!
        ("[제목] 비대면 서비스 이용권 사업 신청 2만개 기업 넘어\n[본문] 비대면 서비스 이용권 사업 신청이 2만개 기업을 돌파했다. 공식 포털(www.k-voucher.kr)에서 신청할 수 있다.", "PRE_TITLE_BLOCK"),
        ("[제목] 탄소중립 실천 캠페인 참여 10만명 돌파\n[본문] 국민 참여 캠페인이 10만명을 돌파했다.", "PRE_TITLE_BLOCK"),
        # 제목은 무난하나 본문 도입부가 MOU 체결/신청 마감인 경우
        ("[제목] 지역 상생 협력 강화\n[본문] 양 기관은 지역 상생을 위한 업무협약을 체결하고 향후 공동 사업을 추진한다.", "PRE_LEAD_BLOCK"),
        ("[제목] 청년 월세 지원 안내\n[본문] 예산 소진으로 마감되었음을 안내합니다. 내년에 다시 신청할 수 있습니다.", "PRE_LEAD_BLOCK"),
        # 신청·시행·모집·예고 단서가 전혀 없는 일반 동정
        ("[제목] 국립공원 여름철 탐방객 유의 안내\n[본문] 여름철 산행 시 충분한 수분을 섭취하고 기상 예보를 확인하세요.", "PRE_NO_ACTION_CUE"),
    ]
    for txt, expected_prefix in noise_cases:
        ok, why = cg.press_policy_pre_gate(txt)
        assert ok is False, f"Should block noise: {txt[:40]}"
        assert why.startswith(expected_prefix), (why, expected_prefix, txt[:40])


def test_press_policy_meta_v20_partial_slot_demotion_preserves_valid_slots():
    # 사례 1: q_target에 역할단서 없음 + q_apply_channel이 단순 문의 URL -> target·apply_channel만 비우고 정책명·기간 보존!
    row_partial = {
        "id": "PRESS:PARTIAL:1",
        "text": (
            "[제목] 정부 7개 개방형 직위 공개모집\n"
            "[부처] 인사혁신처\n"
            "[본문]\n"
            "인사혁신처는 2023년도 10월 개방형 직위 공개모집을 실시한다. "
            "원서 접수는 10월 4일부터 10월 19일까지 진행된다. "
            "민간 전문가의 공직 유입이 확대되고 있다. "
            "자세한 사항은 나라일터 누리집(www.gojobs.go.kr)에서 확인할 수 있다."
        ),
    }
    raw_item = {
        "policy_type": "지원·공모·모집",
        "policy_name": "2023년도 10월 개방형 직위 공개모집",
        "q_policy_name": "2023년도 10월 개방형 직위 공개모집을 실시한다.",
        "effective_date": "10월 4일부터 10월 19일까지",
        "q_effective_date": "원서 접수는 10월 4일부터 10월 19일까지 진행된다.",
        "target": "민간 전문가",
        "q_target": "민간 전문가의 공직 유입이 확대되고 있다.",  # 역할단서 없음 -> target만 강등
        "apply_channel": "나라일터 누리집(www.gojobs.go.kr)",
        "q_apply_channel": "자세한 사항은 나라일터 누리집(www.gojobs.go.kr)에서 확인할 수 있다.",  # 신청동사 없는 단순 문의 -> apply_channel만 강등
        "related_law": "",
        "q_related_law": "",
    }
    passed, dropped = cg.guard_press_policy_meta_v20(row_partial, [raw_item])
    assert dropped == []
    assert len(passed) == 1
    it = passed[0]
    assert it["policy_name"] == "2023년도 10월 개방형 직위 공개모집"
    assert it["effective_date"] == "10월 4일부터 10월 19일까지"
    assert it["target"] == "" and it["q_target"] == ""
    assert it["apply_channel"] == "" and it["q_apply_channel"] == ""
    assert "tgt_no_role_cue" in it["slot_clears"]
    assert "ch_no_apply_verb" in it["slot_clears"]

    # 사례 2: 무생물 어미 target('치아'/'절차') 강등 + 유효 apply_channel 보존
    row_inanim = {
        "id": "PRESS:PARTIAL:2",
        "text": (
            "[제목] 저소득 장기실업자 생활안정자금 지원\n"
            "[본문]\n"
            "고용노동부는 저소득 장기실업자 생활안정자금 지원사업 신청을 받는다. "
            "치아 치료 비용도 지원 대상에 포함된다. "
            "9월 16일부터 29일까지 근로복지서비스(welfare.kcomwel.or.kr)에서 온라인 신청할 수 있다."
        ),
    }
    raw_inanim = {
        "policy_type": "지원·공모·모집",
        "policy_name": "저소득 장기실업자 생활안정자금 지원사업",
        "q_policy_name": "저소득 장기실업자 생활안정자금 지원사업 신청을 받는다.",
        "effective_date": "9월 16일부터 29일까지",
        "q_effective_date": "9월 16일부터 29일까지 근로복지서비스(welfare.kcomwel.or.kr)에서 온라인 신청할 수 있다.",
        "target": "치아",
        "q_target": "치아 치료 비용도 지원 대상에 포함된다.",
        "apply_channel": "근로복지서비스(welfare.kcomwel.or.kr)",
        "q_apply_channel": "근로복지서비스(welfare.kcomwel.or.kr)에서 온라인 신청할 수 있다.",
        "related_law": "",
        "q_related_law": "",
    }
    p2, d2 = cg.guard_press_policy_meta_v20(row_inanim, [raw_inanim])
    assert d2 == [] and len(p2) == 1
    assert p2[0]["target"] == ""
    assert "tgt_inanimate_end" in p2[0]["slot_clears"]
    assert p2[0]["apply_channel"] == "근로복지서비스(welfare.kcomwel.or.kr)"

    # 사례 3: '시행될 예정으로' 미확정 날짜 강등 + apply_channel도 없음 -> DROP_NO_EFF_OR_CHANNEL
    row_tent = {
        "id": "PRESS:TENT:1",
        "text": (
            "[제목] 신규 지원제도 안내\n"
            "[본문]\n"
            "신규 지원제도는 7월 1일부터 시행될 예정으로 준비 중이다."
        ),
    }
    raw_tent = {
        "policy_type": "법령·제도 시행",
        "policy_name": "신규 지원제도",
        "q_policy_name": "신규 지원제도는 7월 1일부터 시행될 예정으로 준비 중이다.",
        "effective_date": "7월 1일",
        "q_effective_date": "신규 지원제도는 7월 1일부터 시행될 예정으로 준비 중이다.",
        "target": "",
        "q_target": "",
        "apply_channel": "",
        "q_apply_channel": "",
        "related_law": "",
        "q_related_law": "",
    }
    p3, d3 = cg.guard_press_policy_meta_v20(row_tent, [raw_tent])
    assert p3 == []
    assert d3[0]["drop_code"] == "DROP_NO_EFF_OR_CHANNEL"
    assert "eff_tentative" in d3[0]["slot_clears"]

    # 사례 4: 본문 끝 '한편~' 부수 사업(제목·도입 500자 미정렬) 차단
    row_incidental = {
        "id": "PRESS:INC:1",
        "text": (
            "[제목] 도로터널 방재시설 지침 시행\n"
            "[본문]\n"
            + ("도로터널 방재시설 설치 및 관리지침이 8월 31일부터 시행된다. " * 20)
            + "한편 별도 어촌활력 공모사업은 9월 1일부터 9월 30일까지 신청을 받는다."
        ),
    }
    raw_inc = {
        "policy_type": "지원·공모·모집",
        "policy_name": "어촌활력 공모사업",
        "q_policy_name": "한편 별도 어촌활력 공모사업은 9월 1일부터 9월 30일까지 신청을 받는다.",
        "effective_date": "9월 1일부터 9월 30일까지",
        "q_effective_date": "9월 1일부터 9월 30일까지 신청을 받는다.",
        "target": "",
        "q_target": "",
        "apply_channel": "",
        "q_apply_channel": "",
        "related_law": "",
        "q_related_law": "",
    }
    p4, d4 = cg.guard_press_policy_meta_v20(row_incidental, [raw_inc])
    assert p4 == []
    assert d4[0]["drop_code"] == "DROP_NOT_IN_HEAD_LEAD"


def test_schematag_offline_pre_gate_skips_noise_rows_at_zero_api_cost(tmp_path: Path):
    spec = json.loads((SCHEMAS_DIR / "press_policy_meta_v20.json").read_text(encoding="utf-8"))
    spec["models"] = {"first": "og:stub/first", "escalate": "og:stub/up"}
    spec["routing"] = {"first": "og:stub/first", "escalate": "og:stub/up", "retry_low_jev": False, "budget_usd": 5.0}
    schema_p = tmp_path / "press_v20_stub.json"
    schema_p.write_text(json.dumps(spec, ensure_ascii=False), encoding="utf-8")

    rows = [
        {"id": "PRESS:NOISE:1", "text": "[제목] 불법 어업 집중단속 실시\n[본문] 7월 1일부터 집중단속에 나선다."},
        {"id": "PRESS:NOISE:2", "text": "[제목] 바우처 신청 2만개 기업 넘어\n[본문] 신청 기업이 2만개를 넘어섰다."},
        {
            "id": "PRESS:OK:1",
            "text": (
                "[제목] 대학생 해양사고 모의심판 경연대회 모집\n"
                "[본문]\n"
                "대학생을 대상으로 해양사고 모의심판 경연대회 참가자를 모집한다. "
                "7월 1일부터 7월 31일까지 중앙해양안전심판원 누리집(www.kmst.go.kr)에서 신청할 수 있다."
            ),
        },
    ]
    rows_p = tmp_path / "press_rows.jsonl"
    cg.atomic_write_jsonl(rows_p, rows)
    out_dir = tmp_path / "out"

    orig_call_api = st.lanes.call_api
    orig_og_bal = st.lanes.og_balance
    orig_jev = st.hl.jev
    orig_ledger = st.LEDGER
    orig_argv = sys.argv

    seen_prompts: list[str] = []

    def stub_call_api(spec_name, text):
        seen_prompts.append(text)
        return {
            "N1": {
                "items": [{
                    "policy_type": "지원·공모·모집",
                    "policy_name": "해양사고 모의심판 경연대회",
                    "q_policy_name": "해양사고 모의심판 경연대회 참가자를 모집한다.",
                    "effective_date": "7월 1일부터 7월 31일까지",
                    "q_effective_date": "7월 1일부터 7월 31일까지 중앙해양안전심판원 누리집(www.kmst.go.kr)에서 신청할 수 있다.",
                    "target": "대학생",
                    "q_target": "대학생을 대상으로 해양사고 모의심판 경연대회 참가자를 모집한다.",
                    "apply_channel": "중앙해양안전심판원 누리집(www.kmst.go.kr)",
                    "q_apply_channel": "중앙해양안전심판원 누리집(www.kmst.go.kr)에서 신청할 수 있다.",
                    "related_law": "",
                    "q_related_law": "",
                    "q": "해양사고 모의심판 경연대회 참가자를 모집한다.",
                }]
            }
        }, 0.0

    st.lanes.call_api = stub_call_api
    st.lanes.og_balance = lambda: 100.0
    st.hl.jev = lambda q, r: 0.95
    st.LEDGER = tmp_path / "spend.jsonl"
    sys.argv = ["schematag", "--schema", str(schema_p), "--rows", str(rows_p), "--out", str(out_dir)]
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            summ = st.main()
    finally:
        st.lanes.call_api = orig_call_api
        st.lanes.og_balance = orig_og_bal
        st.hl.jev = orig_jev
        st.LEDGER = orig_ledger
        sys.argv = orig_argv

    # 노이즈 2건은 API 호출 0회로 pre_gate에서 차단되고, 유효 1건만 모델 호출 후 adopted!
    assert summ["pre_gate_blocked"] == 2
    assert summ["tagged_now"] == 1
    assert len(seen_prompts) == 1
    assert "집중단속" not in seen_prompts[0]
    assert "2만개 기업 넘어" not in seen_prompts[0]
    assert summ["grades"]["adopted"] == 1
    assert summ["grades"]["no_extraction_unverified"] == 2


# ---------------------------------------------------------------------------
# 4. 통합 스키마 카탈로그 & 성적표 CLI (`ontology-schema list --benchmarks`)
# ---------------------------------------------------------------------------

def test_ontology_schema_list_benchmarks_cli_and_doc(capsys):
    # --benchmarks 텍스트 표 출력
    sc.main(["list", "--benchmarks"])
    txt = capsys.readouterr().out
    assert "서호성 개인 실험 도구 · 행정안전부 공식 서비스 아님" in txt
    assert "public_ux_writing_v2" in txt
    assert "press_policy_meta_v20" in txt
    assert "deadline_fee_appeal_v11" in txt
    assert "expc_holding_v20" in txt

    # --benchmarks --json 구조화 출력 검증
    sc.main(["list", "--benchmarks", "--json"])
    rows = json.loads(capsys.readouterr().out)
    assert len(rows) >= 10
    schemas = {r["schema"] for r in rows}
    required = {
        "penalty_v03",
        "apply_duty_v03",
        "shared_docs (bokjiro_shared_docs)",
        "minwon-std@0.1-cq1 (bokjiro_minwon_std)",
        "forms-fields@0.2-cq1 (ordin_annex_forms)",
        "deadline_fee_appeal_v11",
        "expc_holding_v20 (EXPC)",
        "expc_holding_v20 (CGM)",
        "public_ux_writing_v2",
        "press_policy_meta_v20",
    }
    assert required <= schemas
    # 전원 H <= 5% 관문 통과 검증
    assert all(float(r["true_harmful_rate_pct"]) <= 5.0 for r in rows)
    assert all("PASS" in r["gate_status"] for r in rows)

    # docs/SCHEMA_BENCHMARKS.md 존재 및 필수 고지 확인
    doc_p = ROOT / "docs" / "SCHEMA_BENCHMARKS.md"
    assert doc_p.is_file()
    doc_txt = doc_p.read_text(encoding="utf-8")
    assert "서호성 개인 실험 도구 · 행정안전부 공식 서비스 아님" in doc_txt
    assert "public_ux_writing_v2" in doc_txt
    assert "press_policy_meta_v20" in doc_txt
