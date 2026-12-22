#!/usr/bin/env python3
"""Auto-Ontology Plug-in Spec v2 (선언적 가드 + 자동 매핑 브리지 + 통합 CLI + 시범 스키마 2종) 테스트.

외부 유료 API 호출 $0 (전부 오프라인·결정론 단위/통합 테스트).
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
from governance import graph as gov_graph  # noqa: E402
from governance import ingest as gov_ingest  # noqa: E402
from governance import schema_cli as sc  # noqa: E402
import schematag as st  # noqa: E402


EXAMPLES_DIR = ROOT / "schemas" / "examples"
FIXTURES_DIR = EXAMPLES_DIR / "fixtures"


# ---------------------------------------------------------------------------
# 1. 선언적 guards 컴파일 및 규격 검증
# ---------------------------------------------------------------------------

def test_compile_declarative_guards_and_invalid_spec_detection():
    # 잘못된 정규식 컴파일 시 ValueError
    bad_rx_spec = {
        "schema_id": "bad-rx",
        "version": "1.0",
        "title": "잘못된 정규식",
        "instructions": "test",
        "fields": {"label": {"type": "string", "desc": "l", "required": True}},
        "evidence": {"field": "q", "rule": "verbatim"},
        "guards": {"forbid_quote_regex": ["[unclosed"]},
    }
    with pytest.raises(ValueError, match="잘못된 정규식"):
        cg.compile_declarative_guards(bad_rx_spec)

    val_res = sc.validate_schema_spec(bad_rx_spec)
    assert val_res["valid"] is False
    assert any("guards 컴파일 오류" in e for e in val_res["errors"])

    # min_quote_chars > max_quote_chars 차단
    bad_len_spec = dict(bad_rx_spec, guards={"min_quote_chars": 100, "max_quote_chars": 50})
    with pytest.raises(ValueError, match="min_quote_chars"):
        cg.compile_declarative_guards(bad_len_spec)

    # 존재하지 않는 필드 참조 오타 조기 탐지
    bad_ref_spec = {
        "schema_id": "bad-ref",
        "version": "1.0",
        "title": "오타 필드",
        "instructions": "test",
        "fields": {"label": {"type": "string", "desc": "l", "required": True}},
        "evidence": {"field": "q", "rule": "verbatim"},
        "guards": {
            "required_subquotes": {"label": {"field": "q_typo"}},
            "label_polarity_rules": [
                {"label_field": "nonexistent_lbl", "label": "A", "require_regex": "한다"}
            ],
        },
    }
    ref_res = sc.validate_schema_spec(bad_ref_spec)
    assert ref_res["valid"] is False
    assert any("q_typo" in e for e in ref_res["errors"])
    assert any("nonexistent_lbl" in e for e in ref_res["errors"])


# ---------------------------------------------------------------------------
# 2. ① 필수 원문 서브쿼트 & 인용 길이 상·하한
# ---------------------------------------------------------------------------

def test_declarative_required_subquotes_and_quote_length_bounds():
    spec = {
        "schema_id": "sq-test",
        "version": "1.0",
        "title": "서브쿼트 테스트",
        "instructions": "test",
        "fields": {
            "target": {"type": "string", "desc": "t", "required": True},
            "q_target": {"type": "string", "desc": "qt", "required": True},
            "cond": {"type": "string", "desc": "c", "required": False},
            "q_cond": {"type": "string", "desc": "qc", "required": False},
        },
        "evidence": {"field": "q", "rule": "verbatim", "min_len": 10},
        "guards": {
            "min_quote_chars": 10,
            "max_quote_chars": 60,
            "required_subquotes": {
                "target": {
                    "field": "q_target",
                    "required": True,
                    "must_be_in_q": True,
                    "min_chars": 3,
                    "max_chars": 30,
                    "support_need": 0.6,
                    "forbid_orphan": True,
                },
                "cond": {
                    "field": "q_cond",
                    "required": False,
                    "required_when_filled": True,
                    "must_be_in_q": True,
                    "forbid_orphan": True,
                },
            },
        },
    }
    src = "시장은 청년 창업가에게 매출 1억원 이하인 경우 임대료를 지원할 수 있다. " + ("가" * 80)

    # 정상 통과
    ok_item = {
        "target": "청년 창업가",
        "q_target": "청년 창업가에게",
        "cond": "매출 1억원 이하",
        "q_cond": "매출 1억원 이하인 경우",
        "q": "시장은 청년 창업가에게 매출 1억원 이하인 경우 임대료를 지원할 수 있다.",
    }
    assert cg.validate_declarative_guards(spec, ok_item, src) == []

    # 인용 길이 초과(max_quote_chars)
    long_item = dict(ok_item, q=src)
    assert "decl_quote_too_long" in {x["code"] for x in cg.validate_declarative_guards(spec, long_item, src)}

    # 필수 서브쿼트 누락
    miss_sq = dict(ok_item, q_target="")
    assert "decl_missing_subquote" in {x["code"] for x in cg.validate_declarative_guards(spec, miss_sq, src)}

    # 원문에 없는 서브쿼트 + q 미포함
    bad_sq = dict(ok_item, q_target="없는대상자")
    codes = {x["code"] for x in cg.validate_declarative_guards(spec, bad_sq, src)}
    assert "decl_subquote_not_in_source" in codes
    assert "decl_subquote_not_in_q" in codes

    # 고아 서브쿼트(cond 비어 있는데 q_cond 채워짐)
    orphan = dict(ok_item, cond="", q_cond="매출 1억원 이하인 경우")
    assert "decl_orphan_subquote" in {x["code"] for x in cg.validate_declarative_guards(spec, orphan, src)}

    # list 형식 required_subquotes도 동작
    list_spec = dict(spec, guards={"required_subquotes": [{"field": "q_target", "for_field": "target", "required": True}]})
    assert cg.validate_declarative_guards(list_spec, ok_item, src) == []
    assert "decl_missing_subquote" in {x["code"] for x in cg.validate_declarative_guards(list_spec, miss_sq, src)}


# ---------------------------------------------------------------------------
# 3. ② 금지 문맥/구간 차단 및 단위당 상한
# ---------------------------------------------------------------------------

def test_declarative_forbid_quote_regex_and_unless_regex():
    spec = {
        "schema_id": "fqr-test",
        "version": "1.0",
        "title": "금지 정규식 테스트",
        "instructions": "test",
        "fields": {"kind": {"type": "string", "desc": "k", "required": True}},
        "evidence": {"field": "q", "rule": "verbatim"},
        "guards": {
            "forbid_quote_regex": [
                "문의하시기\\s*바랍니다",
                {
                    "pattern": "예산의\\s*범위\\s*안에서",
                    "unless_regex": "청년|소상공인",
                    "code": "budget_without_target",
                    "detail": "대상자 없는 예산 범위 조항",
                },
            ]
        },
    }
    src = "예산의 범위 안에서 지원할 수 있다. 청년에게는 예산의 범위 안에서 지원할 수 있다. 자세한 사항은 문의하시기 바랍니다."
    assert "decl_forbidden_quote" in {
        x["code"] for x in cg.validate_declarative_guards(spec, {"kind": "A", "q": "자세한 사항은 문의하시기 바랍니다."}, src)
    }
    assert "budget_without_target" in {
        x["code"] for x in cg.validate_declarative_guards(spec, {"kind": "A", "q": "예산의 범위 안에서 지원할 수 있다."}, src)
    }
    # unless_regex('청년') 매칭 시 통과
    assert cg.validate_declarative_guards(spec, {"kind": "A", "q": "청년에게는 예산의 범위 안에서 지원할 수 있다."}, src) == []


def test_declarative_forbid_section_headers_and_allowed_sections():
    spec = {
        "schema_id": "sec-test",
        "version": "1.0",
        "title": "금지 구간 테스트",
        "instructions": "test",
        "fields": {"kind": {"type": "string", "desc": "k", "required": True}},
        "evidence": {"field": "q", "rule": "verbatim"},
        "guards": {
            "forbid_section_headers": ["[제목]", "[문의처]"],
            "allowed_section_headers": ["[본문]"],
        },
    }
    src = (
        "[제목] 청년 주거지원 공고\n"
        "[본문] 만 19세 이상 청년에게 월세를 지원한다.\n"
        "[문의처] 청년정책과 방문 상담 가능합니다.\n"
        "[부칙] 이 지침은 공고한 날부터 시행한다."
    )
    # 정상 본문 인용 통과
    assert cg.validate_declarative_guards(spec, {"kind": "A", "q": "만 19세 이상 청년에게 월세를 지원한다."}, src) == []

    # 금지 섹션([문의처]) 단독 인용 차단
    codes_inq = {
        x["code"] for x in cg.validate_declarative_guards(spec, {"kind": "A", "q": "청년정책과 방문 상담 가능합니다."}, src)
    }
    assert "decl_forbidden_section_header" in codes_inq

    # 인용 문자열에 금지 헤더 태그 자체가 포함된 경우 즉시 차단
    codes_tag = {
        x["code"] for x in cg.validate_declarative_guards(spec, {"kind": "A", "q": "[제목] 청년 주거지원 공고"}, src)
    }
    assert "decl_forbidden_section_header" in codes_tag

    # 허용 섹션([본문]) 밖([부칙]) 인용 차단
    codes_out = {
        x["code"] for x in cg.validate_declarative_guards(spec, {"kind": "A", "q": "이 지침은 공고한 날부터 시행한다."}, src)
    }
    assert "decl_outside_allowed_section" in codes_out


def test_declarative_max_items_per_unit_and_multi_override():
    spec = {
        "schema_id": "miu-test",
        "version": "1.0",
        "title": "항목 상한 테스트",
        "instructions": "test",
        "fields": {"kind": {"type": "string", "desc": "k", "required": True}},
        "evidence": {"field": "q", "rule": "verbatim"},
        "guards": {
            "max_items_per_unit": {
                "max": 1,
                "multi_override_regex": "질의\\s*[12가나]",
                "multi_max": 2,
            }
        },
    }
    src_single = "단일 규정으로서 신청서를 제출하여야 한다."
    src_multi = "질의 1에 대하여 신청 가능하며, 질의 2에 대하여 신고하여야 한다."
    two = [
        {"kind": "A", "q": "단일 규정으로서 신청서를 제출하여야 한다."},
        {"kind": "B", "q": "단일 규정으로서 신청서를 제출하여야 한다."},
    ]
    assert "decl_max_items_exceeded" in {
        x["code"] for x in cg.validate_declarative_guards(spec, two[0], src_single, items_in_row=two)
    }
    two_m = [
        {"kind": "A", "q": "질의 1에 대하여 신청 가능하며"},
        {"kind": "B", "q": "질의 2에 대하여 신고하여야 한다."},
    ]
    assert cg.validate_declarative_guards(spec, two_m[0], src_multi, items_in_row=two_m) == []
    three_m = two_m + [{"kind": "C", "q": "질의 2에 대하여 신고하여야 한다."}]
    assert "decl_max_items_exceeded" in {
        x["code"] for x in cg.validate_declarative_guards(spec, three_m[0], src_multi, items_in_row=three_m)
    }

    # check_records 배치 검증에서도 동일 단위 항목 수 상한 적용 확인
    ledger = cg.EvidenceLedger(cg.build_ledger([{"id": "DOC:M1:본문@20261219", "kind": "custom_doc", "title": "테스트", "text": src_single}]))
    recs = [
        {"tag_id": "t1", "category": "miu-test", "unit_key": "DOC:M1/본문", "fields": two[0], "cite": two[0]["q"]},
        {"tag_id": "t2", "category": "miu-test", "unit_key": "DOC:M1/본문", "fields": two[1], "cite": two[1]["q"]},
    ]
    chk = cg.check_records(ledger, recs, check_fields=True, schema_spec=spec)
    assert all(c["mech"] == "fail" for c in chk)
    assert all(any("decl_max_items_exceeded" in i for i in c["issues"]) for c in chk)


# ---------------------------------------------------------------------------
# 4. ③ 극성·분류 정합성 (label_polarity_rules)
# ---------------------------------------------------------------------------

def test_declarative_label_polarity_rules_full_and_final_clause():
    spec = {
        "schema_id": "pol-test",
        "version": "1.0",
        "title": "극성 테스트",
        "instructions": "test",
        "fields": {
            "verdict": {"type": "enum", "enum": ["허용", "금지"], "desc": "v", "required": True},
            "reason_code": {"type": "string", "desc": "r", "required": False},
        },
        "evidence": {"field": "q", "rule": "verbatim"},
        "guards": {
            "label_polarity_rules": [
                {
                    "label_field": "verdict",
                    "label": "허용",
                    "target_field": "q",
                    "scope": "final_clause",
                    "require_regex": "가능|허용|적용됩니다|거부할\\s*수\\s*없",
                    "forbid_regex": "불가|할\\s*수\\s*없|금지",
                    "allow_if_regex": "거부할\\s*수\\s*없",
                    "forbid_fields": ["reason_code"],
                },
                {
                    "label_field": "verdict",
                    "label": "금지",
                    "target_field": "q",
                    "scope": "final_clause",
                    "require_regex": "불가|할\\s*수\\s*없|금지",
                    "require_fields": ["reason_code"],
                },
            ]
        },
    }
    # 이유절 부정어('특별규정이 없으므로')가 있어도 final_clause는 긍정 -> 허용 통과
    src1 = "특별규정이 없으므로 일반 규정이 적용됩니다."
    assert cg.validate_declarative_guards(spec, {"verdict": "허용", "reason_code": "", "q": src1}, src1) == []

    # 이중부정('거부할 수 없다')은 allow_if_regex 예외로 허용 통과
    src2 = "요건을 갖춘 신청인의 지급을 거부할 수 없습니다."
    assert cg.validate_declarative_guards(spec, {"verdict": "허용", "reason_code": "", "q": src2}, src2) == []

    # 최종 절 부정인데 허용으로 오분류 + forbid_fields 위반
    src3 = "무자격자는 신청할 수 없습니다."
    codes = {x["code"] for x in cg.validate_declarative_guards(spec, {"verdict": "허용", "reason_code": "R1", "q": src3}, src3)}
    assert "decl_polarity_forbidden_pattern" in codes
    assert "decl_label_forbidden_field" in codes

    # 금지 라벨인데 require_fields 누락
    codes_ban = {x["code"] for x in cg.validate_declarative_guards(spec, {"verdict": "금지", "reason_code": "", "q": src3}, src3)}
    assert "decl_label_missing_field" in codes_ban


# ---------------------------------------------------------------------------
# 5. ④ 공통 법령 그래프 자동 매핑 브리지
# ---------------------------------------------------------------------------

def test_graph_mapping_bridge_unit_key_law_article_and_ledger_match():
    refs = cg.extract_statute_refs(
        "「식품위생법」 제39조 및 주민등록법 제29조에 따르며 LAW:001805/제37조/본문 규정을 준용한다."
    )
    laws = {(r["law_name"], r["article"], r["unit_key"]) for r in refs}
    assert ("식품위생법", "제39조", "") in laws
    assert ("주민등록법", "제29조", "") in laws
    assert ("", "", "LAW:001805/제37조/본문") in laws

    # 기존 공통 법령 장부(EvidenceLedger)와 자동 매핑
    ledger = cg.EvidenceLedger(cg.build_ledger([
        {
            "id": "LAW:001805:제39조@20261008",
            "law_name": "식품위생법",
            "doc_id": "001805",
            "article": "제39조",
            "text": "영업자의 지위를 승계한 자는 신고하여야 한다.",
        }
    ]))
    spec = {
        "schema_id": "map-test",
        "version": "1.0",
        "title": "매핑 테스트",
        "instructions": "test",
        "fields": {
            "basis_law": {"type": "string", "desc": "l"},
            "basis_article": {"type": "string", "desc": "a"},
        },
        "evidence": {"field": "q", "rule": "verbatim"},
        "guards": {
            "graph_mapping": {
                "enabled": True,
                "law_name_fields": ["basis_law"],
                "article_fields": ["basis_article"],
                "extract_from_text_fields": ["q"],
                "relation": "LINKS_STATUTE",
            }
        },
    }
    item = {
        "basis_law": "식품위생법",
        "basis_article": "제39조",
        "q": "「식품위생법」 제39조 및 「행정절차법」 제21조에 따른 안내",
    }
    mapped = cg.resolve_graph_mapping(item, spec, ledger=ledger)
    by_target = {m["target_key"]: m for m in mapped}
    # 장부에 있는 식품위생법 제39조는 불변 unit_key + eid로 해소
    assert "LAW:001805/제39조/본문" in by_target
    assert by_target["LAW:001805/제39조/본문"]["matched_in_ledger"] is True
    assert by_target["LAW:001805/제39조/본문"]["eid"] == "e1"
    assert by_target["LAW:001805/제39조/본문"]["relation"] == "LINKS_STATUTE"
    # 장부에 없는 행정절차법 제21조는 결정적 LAW_REF 키로 폴백
    assert "LAW_REF:행정절차법/제21조" in by_target
    assert by_target["LAW_REF:행정절차법/제21조"]["matched_in_ledger"] is False


# ---------------------------------------------------------------------------
# 6. 시범 스키마 ①: public_ux_writing_v1.json (행정정음 3대 원칙·6대 기준)
# ---------------------------------------------------------------------------

def test_pilot_public_ux_writing_v1_valid_fixtures_and_guards():
    spec_path = EXAMPLES_DIR / "public_ux_writing_v1.json"
    spec, _ = sc.resolve_schema_file(str(spec_path))
    val = sc.validate_schema_spec(spec)
    assert val["valid"] is True, val
    assert val["guards"]["has_guards"] is True
    assert val["guards"]["label_polarity_rules"] == 9
    assert val["guards"]["graph_mapping_enabled"] is True

    rep = sc.check_results_with_schema(
        spec,
        FIXTURES_DIR / "public_ux_writing_rows.jsonl",
        FIXTURES_DIR / "public_ux_writing_results.jsonl",
    )
    assert rep["total_rows"] == 3
    assert rep["total_items"] == 6
    assert rep["passed_items"] == 6
    assert rep["failed_items"] == 0
    assert rep["mapped_edges"] == 6

    # suggested_rewrite(from_source: false)가 field_support에서 오탐 없이 통과하는지 확인
    cg.load_schema_registry(refresh=True)
    first_res = cg.load_jsonl(FIXTURES_DIR / "public_ux_writing_results.jsonl")[0]["items"][0]
    assert cg.field_support("public_ux_writing_v1", first_res, first_res["q"]) == []


def test_pilot_public_ux_writing_v1_blocks_false_positives_and_violations():
    spec, _ = sc.resolve_schema_file(str(EXAMPLES_DIR / "public_ux_writing_v1.json"))

    # 1. 이미 정중한 요청('~해 주세요')을 명령·지시·음슴체로 오탐 -> 차단
    src_polite = "[본문] 해당하는 칸에 √ 표시해 주세요. 방문하실 때 신분증을 챙겨 와 주세요."
    bad_polite = {
        "principle": "존중·공감",
        "criterion": "명령·지시·음슴체",
        "problem_phrase": "해당하는 칸에 √ 표시해 주세요",
        "q_problem": "해당하는 칸에 √ 표시해 주세요.",
        "severity": "낮음",
        "suggested_rewrite": "해당하는 칸에 표시해 주세요.",
        "q": src_polite.replace("[본문] ", ""),
    }
    assert "ux_command_polarity_mismatch" in {x["code"] for x in cg.validate_declarative_guards(spec, bad_polite, src_polite)}

    # 2. 3대 원칙 ↔ 6대 기준 불일치 차단
    src_cmd = "[본문] 해당 란에 √ 표시 하시오. 신분증을 꼭 지참해야 함."
    bad_mismatch = {
        "principle": "명확한 설명",
        "criterion": "명령·지시·음슴체",
        "problem_phrase": "해당 란에 √ 표시 하시오",
        "q_problem": "해당 란에 √ 표시 하시오.",
        "severity": "높음",
        "suggested_rewrite": "해당하는 칸에 표시해 주세요.",
        "q": "해당 란에 √ 표시 하시오. 신분증을 꼭 지참해야 함.",
    }
    assert "ux_principle_criterion_mismatch" in {x["code"] for x in cg.validate_declarative_guards(spec, bad_mismatch, src_cmd)}

    # 3. 금지 섹션([결재란]/[서식번호]) 단독 인용 차단
    src_sec = "[서식번호] 별지 제7호서식 표시 하시오\n[본문] 해당 서식을 제출해 주세요."
    bad_sec = {
        "principle": "존중·공감",
        "criterion": "명령·지시·음슴체",
        "problem_phrase": "별지 제7호서식 표시 하시오",
        "q_problem": "별지 제7호서식 표시 하시오",
        "severity": "낮음",
        "suggested_rewrite": "별지 제7호서식에 표시해 주세요.",
        "q": "별지 제7호서식 표시 하시오",
    }
    assert "decl_forbidden_section_header" in {x["code"] for x in cg.validate_declarative_guards(spec, bad_sec, src_sec)}

    # 4. 이미 위로 문구가 담긴 사망 안내를 기계적 통보로 오탐 -> 차단
    src_emp = "[본문] 갑작스러운 일로 경황이 없으시겠습니다. 고인의 사망신고는 1개월 안에 해 주세요."
    bad_emp = {
        "principle": "존중·공감",
        "criterion": "힘든 순간의 기계적 통보",
        "problem_phrase": "경황이 없으시겠습니다. 고인의 사망신고",
        "q_problem": "갑작스러운 일로 경황이 없으시겠습니다. 고인의 사망신고",
        "severity": "낮음",
        "suggested_rewrite": "위로의 말씀을 드립니다.",
        "q": "갑작스러운 일로 경황이 없으시겠습니다. 고인의 사망신고는 1개월 안에 해 주세요.",
    }
    assert "ux_empathy_polarity_mismatch" in {x["code"] for x in cg.validate_declarative_guards(spec, bad_emp, src_emp)}

    # 5. 이미 불복 기한까지 안내된 반려 통지를 '결과만 던지는 반려·기각'으로 오탐 -> 차단
    src_rej = "[본문] 소득증명서가 빠져 반려되었습니다. 결과에 이의가 있으면 90일 안에 이의신청하실 수 있습니다."
    bad_rej = {
        "principle": "완결된 행동 안내",
        "criterion": "결과만 던지는 반려·기각",
        "problem_phrase": "반려되었습니다",
        "q_problem": "반려되었습니다. 결과에 이의가 있으면 90일 안에 이의신청하실 수 있습니다.",
        "severity": "낮음",
        "suggested_rewrite": "보완해 주세요.",
        "q": "소득증명서가 빠져 반려되었습니다. 결과에 이의가 있으면 90일 안에 이의신청하실 수 있습니다.",
    }
    assert "ux_bare_rejection_mismatch" in {x["code"] for x in cg.validate_declarative_guards(spec, bad_rej, src_rej)}


# ---------------------------------------------------------------------------
# 7. 시범 스키마 ②: subsidy_eligibility_v1.json (보조금 지원·제외·중복수급)
# ---------------------------------------------------------------------------

def test_pilot_subsidy_eligibility_v1_valid_fixtures_and_guards():
    spec_path = EXAMPLES_DIR / "subsidy_eligibility_v1.json"
    spec, _ = sc.resolve_schema_file(str(spec_path))
    val = sc.validate_schema_spec(spec)
    assert val["valid"] is True, val
    assert val["guards"]["required_subquotes"] == 2
    assert val["guards"]["label_polarity_rules"] == 3

    rep = sc.check_results_with_schema(
        spec,
        FIXTURES_DIR / "subsidy_eligibility_rows.jsonl",
        FIXTURES_DIR / "subsidy_eligibility_results.jsonl",
    )
    assert rep["total_rows"] == 2
    assert rep["total_items"] == 5
    assert rep["passed_items"] == 5
    assert rep["failed_items"] == 0
    assert rep["mapped_edges"] >= 5


def test_pilot_subsidy_eligibility_v1_blocks_polarity_orphan_and_section_errors():
    spec, _ = sc.resolve_schema_file(str(EXAMPLES_DIR / "subsidy_eligibility_v1.json"))
    src = (
        "[지원대상] 관내 청년 중 기준중위소득 60% 이하 가구에 월세를 지원한다. 다만 휴학생도 제외되는 것은 아니다.\n"
        "[제외대상] 지방세 체납자는 지원대상에서 제외한다.\n"
        "[중복수급 제한] 주거급여 수급자는 유사 급여 중복지원 금지에 따라 중복하여 받을 수 없다.\n"
        "[문의처] 청년정책과로 문의하시기 바랍니다."
    )

    # 1. 제외 규정을 지원대상으로 극성 반전 -> 차단
    rev_elig = {
        "rule_type": "지원대상",
        "target_group": "지방세 체납자",
        "q_target": "지방세 체납자",
        "condition": "",
        "q_condition": "",
        "duplicate_program": "주거급여",
        "q": "지방세 체납자는 지원대상에서 제외한다.",
    }
    codes = {x["code"] for x in cg.validate_declarative_guards(spec, rev_elig, src)}
    assert "subsidy_eligible_polarity_conflict" in codes

    # 2. 이중부정('제외되는 것은 아니다') 지원대상은 allow_if_regex로 통과
    ok_dneg = {
        "rule_type": "지원대상",
        "target_group": "휴학생",
        "q_target": "휴학생",
        "condition": "",
        "q_condition": "",
        "duplicate_program": "",
        "q": "관내 청년 중 기준중위소득 60% 이하 가구에 월세를 지원한다. 다만 휴학생도 제외되는 것은 아니다.",
    }
    assert cg.validate_declarative_guards(spec, ok_dneg, src) == []

    # 3. 중복수급 제한인데 duplicate_program 누락 -> 차단
    miss_dup = {
        "rule_type": "중복수급 제한",
        "target_group": "주거급여 수급자",
        "q_target": "주거급여 수급자",
        "condition": "",
        "q_condition": "",
        "duplicate_program": "",
        "q": "주거급여 수급자는 유사 급여 중복지원 금지에 따라 중복하여 받을 수 없다.",
    }
    assert "subsidy_duplicate_rule_conflict" in {x["code"] for x in cg.validate_declarative_guards(spec, miss_dup, src)}

    # 4. 중복수급 제한 규정을 제외대상으로 오분류 -> 차단
    wrong_excl = dict(miss_dup, rule_type="제외대상")
    assert "subsidy_exclusion_polarity_conflict" in {x["code"] for x in cg.validate_declarative_guards(spec, wrong_excl, src)}

    # 5. condition 채우고 q_condition 누락 & 반대로 고아 q_condition 차단
    no_qcond = {
        "rule_type": "지원대상",
        "target_group": "관내 청년",
        "q_target": "관내 청년",
        "condition": "기준중위소득 60% 이하",
        "q_condition": "",
        "duplicate_program": "",
        "q": "관내 청년 중 기준중위소득 60% 이하 가구에 월세를 지원한다.",
    }
    assert "decl_missing_subquote" in {x["code"] for x in cg.validate_declarative_guards(spec, no_qcond, src)}

    orphan_qcond = dict(no_qcond, condition="", q_condition="기준중위소득 60% 이하")
    assert "decl_orphan_subquote" in {x["code"] for x in cg.validate_declarative_guards(spec, orphan_qcond, src)}

    # 6. [문의처] 금지 구간 & 상투어 차단
    inq_item = {
        "rule_type": "지원대상",
        "target_group": "청년정책과",
        "q_target": "청년정책과",
        "condition": "",
        "q_condition": "",
        "duplicate_program": "",
        "q": "청년정책과로 문의하시기 바랍니다.",
    }
    inq_codes = {x["code"] for x in cg.validate_declarative_guards(spec, inq_item, src)}
    assert "decl_forbidden_section_header" in inq_codes
    assert "subsidy_inquiry_boilerplate" in inq_codes


# ---------------------------------------------------------------------------
# 8. schematag.py 오프라인 통합: 외부 JSON 꽂기 → 가드 재검증/에스컬레이션 → 그래프 매핑
# ---------------------------------------------------------------------------

def test_schematag_offline_plugin_v2_reverify_escalate_and_graph_mapping(tmp_path: Path):
    # 저장소 schemas/ 밖에 둔 임의 외부 JSON 스키마(파이썬 코드 수정 0줄!)
    ext_schema = json.loads((EXAMPLES_DIR / "subsidy_eligibility_v1.json").read_text(encoding="utf-8"))
    ext_schema["schema_id"] = "ext-custom-subsidy"
    ext_schema["name"] = "ext_custom_subsidy_v1"
    ext_schema["routing"] = {
        "first": "og:stub/first",
        "escalate": "og:stub/up",
        "retry_low_jev": False,
        "budget_usd": 5.0,
    }
    ext_schema["models"] = {"first": "og:stub/first", "escalate": "og:stub/up"}
    schema_p = tmp_path / "ext_custom_subsidy_v1.json"
    schema_p.write_text(json.dumps(ext_schema, ensure_ascii=False), encoding="utf-8")

    row = {
        "id": "SUBSIDY:EXT01:제5조@20261219",
        "law": "외부지자체 청년보조금 조례",
        "art": "제5조",
        "text": "[지원대상] 「청년기본법」 제3조에 따른 무주택 청년에게 월세를 지원한다.\n[제외대상] 지방세 체납자는 지원대상에서 제외한다.",
    }
    rows_p = tmp_path / "rows.jsonl"
    rows_p.write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")
    out_dir = tmp_path / "out"

    orig_call_api = st.lanes.call_api
    orig_og_bal = st.lanes.og_balance
    orig_jev = st.hl.jev
    orig_ledger = st.LEDGER
    orig_argv = sys.argv

    calls: list[str] = []

    def stub_call_api(spec_name, text):
        calls.append(spec_name)
        if spec_name == "og:stub/first":
            # 1차 모델이 극성 반전 오류(제외 문장을 지원대상으로 태깅)를 냄 -> 선언적 가드가 reverify_fail로 차단!
            return {
                "N1": {
                    "items": [{
                        "rule_type": "지원대상",
                        "target_group": "지방세 체납자",
                        "q_target": "지방세 체납자",
                        "condition": "",
                        "q_condition": "",
                        "duplicate_program": "",
                        "basis_law": "청년기본법",
                        "basis_article": "제3조",
                        "q": "지방세 체납자는 지원대상에서 제외한다.",
                    }]
                }
            }, 0.0
        # 에스컬레이션 모델이 정상 응답 반환
        return {
            "N1": {
                "items": [{
                    "rule_type": "지원대상",
                    "target_group": "무주택 청년",
                    "q_target": "무주택 청년",
                    "condition": "",
                    "q_condition": "",
                    "duplicate_program": "",
                    "basis_law": "청년기본법",
                    "basis_article": "제3조",
                    "q": "「청년기본법」 제3조에 따른 무주택 청년에게 월세를 지원한다.",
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

    # 1차 모델 가드 실패 -> 에스컬레이션 호출 -> 최종 adopted 확인
    assert calls == ["og:stub/first", "og:stub/up"]
    assert summ["grades"]["adopted"] == 1
    assert "[자동 가드 규격]" in (out_dir / "compiled_prompt.txt").read_text(encoding="utf-8")

    # graph.jsonl에 StatuteRef 노드 및 ELIGIBILITY_RULE_OF 매핑 엣지가 자동 생성되었는지 확인
    graph_recs = [json.loads(l) for l in (out_dir / "graph.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    g_nodes = {r["node"]["id"]: r["node"] for r in graph_recs if "node" in r}
    g_edges = [r["edge"] for r in graph_recs if "edge" in r]
    assert "LAW_REF:청년기본법/제3조" in g_nodes
    assert any(e["rel"] == "ELIGIBILITY_RULE_OF" and e["to"] == "LAW_REF:청년기본법/제3조" for e in g_edges)


# ---------------------------------------------------------------------------
# 9. governance.ingest + governance.graph 통합 매핑
# ---------------------------------------------------------------------------

def test_governance_ingest_and_graph_build_with_custom_plugin_schema(tmp_path: Path):
    cg.load_schema_registry(refresh=True)
    # 공통 법령 장부 행(청년기본법 제3조) + 보조금 공고 행을 함께 투입
    combined_rows = tmp_path / "combined_rows.jsonl"
    base_subsidy_rows = cg.load_jsonl(FIXTURES_DIR / "subsidy_eligibility_rows.jsonl")
    statute_row = {
        "id": "LAW:013825:제3조@20260101",
        "law_name": "청년기본법",
        "doc_id": "013825",
        "article": "제3조",
        "text": "이 법에서 청년이란 19세 이상 34세 이하인 사람을 말한다.",
    }
    cg.atomic_write_jsonl(combined_rows, [statute_row, *base_subsidy_rows])

    # schematag 결과 포맷으로 변환(grade=adopted)
    res_rows = []
    for r in cg.load_jsonl(FIXTURES_DIR / "subsidy_eligibility_results.jsonl"):
        res_rows.append({"id": r["id"], "grade": "adopted", "items": r["items"]})
    res_p = tmp_path / "results.jsonl"
    cg.atomic_write_jsonl(res_p, res_rows)

    gov_dir = tmp_path / "gov_build"
    summary = gov_ingest.ingest_schematag(
        rows_path=combined_rows,
        results_path=res_p,
        out_dir=gov_dir,
        category="subsidy_eligibility_v1",
        run_status=True,
    )
    assert summary["tags_emitted"] == 5

    # 모든 체크가 선언적 가드를 포함해 pass인지 확인
    checks = cg.load_jsonl(gov_dir / "checks.jsonl")
    assert len(checks) == 5
    assert all(c["mech"] == "pass" for c in checks)

    # governance.graph.KnowledgeGraph.build로 통합 그래프 구축 시 기존 LAW:013825(청년기본법) 노드와 직접 연결됨을 확인
    g = gov_graph.KnowledgeGraph.build(
        view_rows=cg.load_jsonl(gov_dir / "view.jsonl"),
        ledger_rows=cg.load_jsonl(gov_dir / "ledger.jsonl"),
        cert_rows=cg.load_jsonl(gov_dir / "certifications.jsonl"),
    )
    assert "LAW:013825" in g.nodes
    linked_to_youth_law = [
        e for e in g.edges.values()
        if e["rel"] == "ELIGIBILITY_RULE_OF" and e["dst"].startswith("LAW:013825")
    ]
    assert len(linked_to_youth_law) >= 1


# ---------------------------------------------------------------------------
# 10. 통합 CLI (ontology-schema: init / validate / list / check / map-graph)
# ---------------------------------------------------------------------------

def test_ontology_schema_cli_validate_check_map_list_init(tmp_path: Path, capsys):
    # 1. init
    new_schema = tmp_path / "starter_v1.json"
    sc.main(["init", "--name", "starter_v1", "--title", "시범 정책", "--out", str(new_schema)])
    out_init = json.loads(capsys.readouterr().out)
    assert out_init["schema_id"] == "starter-v1"
    assert new_schema.is_file()

    # 2. validate (생성한 스타터 스키마 즉시 통과)
    sc.main(["validate", "--schema", str(new_schema)])
    out_val = json.loads(capsys.readouterr().out)
    assert out_val["valid"] is True
    assert out_val["guards"]["has_guards"] is True

    # 3. list (--json)
    sc.main(["list", "--json"])
    listed = json.loads(capsys.readouterr().out)
    names = {x["name"] for x in listed}
    assert {"public_ux_writing_v1", "subsidy_eligibility_v1"} <= names

    # 4. check (--strict) + --out report
    rep_p = tmp_path / "ux_report.json"
    sc.main([
        "check",
        "--schema", str(EXAMPLES_DIR / "public_ux_writing_v1.json"),
        "--rows", str(FIXTURES_DIR / "public_ux_writing_rows.jsonl"),
        "--results", str(FIXTURES_DIR / "public_ux_writing_results.jsonl"),
        "--out", str(rep_p),
        "--strict",
    ])
    out_chk = json.loads(capsys.readouterr().out)
    assert out_chk["passed_items"] == 6 and out_chk["failed_items"] == 0
    assert rep_p.is_file()

    # 5. map-graph with real statute ledger -> StatuteUnit 매칭 확인
    ledger_p = tmp_path / "statute_ledger.jsonl"
    cg.atomic_write_jsonl(ledger_p, cg.build_ledger([
        {
            "id": "LAW:001234:제29조@20260101",
            "law_name": "주민등록법",
            "doc_id": "001234",
            "article": "제29조",
            "text": "주민등록표의 열람이나 등·초본의 교부를 신청할 수 있다.",
        }
    ]))
    graph_p = tmp_path / "ux_mapped_graph.jsonl"
    sc.main([
        "map-graph",
        "--schema", str(EXAMPLES_DIR / "public_ux_writing_v1.json"),
        "--rows", str(FIXTURES_DIR / "public_ux_writing_rows.jsonl"),
        "--results", str(FIXTURES_DIR / "public_ux_writing_results.jsonl"),
        "--ledger", str(ledger_p),
        "--out", str(graph_p),
    ])
    out_mg = json.loads(capsys.readouterr().out)
    assert out_mg["mapped_statute_edges"] == 6
    recs = cg.load_jsonl(graph_p)
    nodes = {r["node"]["id"]: r["node"] for r in recs if "node" in r}
    assert "LAW:001234/제29조/본문" in nodes
    assert nodes["LAW:001234/제29조/본문"]["matched_in_ledger"] is True


# ---------------------------------------------------------------------------
# 11. 기존 하드코딩 검증기 및 구형 스키마 100% 하위 호환 확인
# ---------------------------------------------------------------------------

def test_backwards_compatibility_with_hardcoded_validators_and_legacy_schemas():
    cg.load_schema_registry(refresh=True)
    # guards 블록이 없는 기존 스키마 compile_schema에는 [자동 가드 규격]이 추가되지 않음(캐시 키 불변)
    apply_spec = cg.get_schema_spec("apply_duty")
    assert apply_spec is not None
    prompt, _ = st.compile_schema(apply_spec)
    assert "[자동 가드 규격]" not in prompt

    # 기존 deadline_fee_appeal_v11 / expc_holding_v20 하드코딩 검증기 그대로 동작
    src_dfa = "시장은 허가 신청서를 받은 날부터 14일 이내에 허가 여부를 결정하여 통지하여야 한다."
    bad_dfa = {
        "category": "기한",
        "sub_kind": "처리기간",
        "subject": "허가 여부 결정 통지",
        "duration": "14일 이내",
        "q_duration": "14일 이내",
        "start_point": "신청서를 받은 날부터",
        "q_start_point": "",
        "q": "허가 신청서를 받은 날부터 14일 이내에 허가 여부를 결정하여 통지하여야 한다.",
    }
    assert "missing_q_start_point" in {x["code"] for x in cg.validate_schema_item("deadline_fee_appeal_v11", bad_dfa, src_dfa)}

    src_expc = "[회답] 시설기준 없이 영업신고를 할 수는 없습니다."
    bad_expc = {
        "holding": "긍정",
        "q_conclusion_sentence": "시설기준 없이 영업신고를 할 수는 없습니다.",
        "condition": "",
        "q": "시설기준 없이 영업신고를 할 수는 없습니다.",
    }
    assert "polarity_reversal_affirm_on_neg" in {x["code"] for x in cg.validate_schema_item("expc_holding_v20", bad_expc, src_expc)}


# ---------------------------------------------------------------------------
# 12. EGM Goldfish 적대적 감사 및 하드닝 회귀 테스트 (13사이클)
# ---------------------------------------------------------------------------

def test_egm_redos_and_malicious_regex_defense():
    base = sc.scaffold_schema("redos_probe")

    dangerous_patterns = [
        "(a+)+$",                 # 중첩 반복 ReDoS
        "([가-힣]+)+요",          # 한글 중첩 반복 ReDoS
        "(.*a){20}",              # 중첩 와일드카드 반복
        "(a|a)+$",                # 중복 분기 반복
        "(a|aa)+b",               # 겹치는 선두 문자 분기 반복
        "(.*|.+)+",               # 와일드카드 분기 반복
        "(a)\\1+",                # 백레퍼런스
        "a{500}",                 # 과도한 반복 횟수
        "a" * 1005,               # 길이 한도 초과
        "   ",                    # 빈 공백 패턴
        "[unclosed",              # 문법 오류
    ]
    for pat in dangerous_patterns:
        spec = json.loads(json.dumps(base))
        spec["guards"]["forbid_quote_regex"] = [pat]
        with pytest.raises(ValueError):
            cg.compile_declarative_guards(spec)
        vres = sc.validate_schema_spec(spec)
        assert vres["valid"] is False, pat
        assert any("guards 컴파일 오류" in e for e in vres["errors"]), (pat, vres["errors"])

    # label_polarity_rules / clause_split_regex / multi_override_regex 경로에서도 동일 방어
    spec_pol = json.loads(json.dumps(base))
    spec_pol["guards"]["label_polarity_rules"][0]["require_regex"] = "(지원+)+$"
    with pytest.raises(ValueError, match="ReDoS"):
        cg.compile_declarative_guards(spec_pol)

    spec_miu = json.loads(json.dumps(base))
    spec_miu["guards"]["max_items_per_unit"] = {"max": 1, "multi_override_regex": "([가-힣]+)+", "multi_max": 2}
    with pytest.raises(ValueError, match="ReDoS"):
        cg.compile_declarative_guards(spec_miu)


def test_egm_unicode_whitespace_and_nfc_nfd_normalization(tmp_path: Path):
    import unicodedata

    spec = sc.scaffold_schema("unicode_probe")
    # 원문·항목에 macOS NFD 한글 + NBSP(\u00a0) + 전각공백(\u3000) + 제로폭공백(\u200b) 혼입
    src_nfc = "[본문] 「청년기본법」 제3조에 따라 무주택 청년에게 월세를 지원한다. 지방세 체납자는 제외한다."
    src_nfd_ws = unicodedata.normalize("NFD", src_nfc).replace(" ", "\u00a0").replace("청년", "청\u200b년")

    # 1) NFD + 비표준 공백·제로폭이 섞여도 정상 항목은 통과해야 함
    ok_nfd_item = {
        "label": unicodedata.normalize("NFD", "대상"),
        "subject": unicodedata.normalize("NFD", "무주택\u3000청년"),
        "q_subject": unicodedata.normalize("NFD", "무주택\u00a0청\u200b년에게"),
        "basis_law": unicodedata.normalize("NFD", "청년기본법"),
        "basis_article": "제3조",
        "q": unicodedata.normalize("NFD", "「청년기본법」 제3조에 따라 무주택\u3000청\u200b년에게 월세를 지원한다."),
    }
    assert cg.validate_declarative_guards(spec, ok_nfd_item, src_nfd_ws) == []

    # 2) NFD 라벨('ㄷㅐㅅㅏㅇ') + NFD 금지 어미('ㅈㅔㅇㅚㅎㅏㄴㄷㅏ')로 극성 가드 우회 시도 -> 반드시 차단!
    bypass_item = {
        "label": unicodedata.normalize("NFD", "대상"),
        "subject": unicodedata.normalize("NFD", "지방세 체납자"),
        "q_subject": unicodedata.normalize("NFD", "지방세 체납자는"),
        "q": unicodedata.normalize("NFD", "지방세 체납자는 제외한다."),
    }
    codes = {x["code"] for x in cg.validate_declarative_guards(spec, bypass_item, src_nfd_ws)}
    assert "decl_polarity_forbidden_pattern" in codes

    # 3) 제로폭(\u200b) + 전각공백(\u3000)을 끼워 넣어 금지 상투어 정규식 우회 시도 -> 반드시 차단!
    src_inq = "자세한 사항은 문의하시기\u200b\u3000바랍니다."
    inq_item = {
        "label": "대상",
        "subject": "자세한 사항",
        "q_subject": "자세한 사항은",
        "q": src_inq,
    }
    assert "decl_boilerplate_inquiry" in {x["code"] for x in cg.validate_declarative_guards(spec, inq_item, src_inq)}

    # 4) 제로폭·비표준 공백만으로 채워진 빈 q / 빈 서브쿼트 -> 누락으로 차단
    blank_item = {
        "label": "대상",
        "subject": "무주택 청년",
        "q_subject": "\u200b\u3000\u00a0",
        "q": "\ufeff\u200b\u00a0  ",
    }
    blank_codes = {x["code"] for x in cg.validate_declarative_guards(spec, blank_item, src_nfc)}
    assert "decl_missing_quote" in blank_codes
    assert "decl_missing_subquote" in blank_codes

    # 5) check_results_with_schema에서도 NFD enum 라벨이 NFC 정규화로 매끄럽게 검증됨
    rows_p = tmp_path / "nfd_rows.jsonl"
    res_p = tmp_path / "nfd_res.jsonl"
    cg.atomic_write_jsonl(rows_p, [{"id": "U:1", "text": src_nfd_ws}])
    cg.atomic_write_jsonl(res_p, [{"id": "U:1", "items": [ok_nfd_item]}])
    rep = sc.check_results_with_schema(spec, rows_p, res_p)
    assert rep["passed_items"] == 1 and rep["failed_items"] == 0


def test_egm_friendly_errors_duplicate_fields_missing_version_and_empty_subquotes(tmp_path: Path):
    # 1) JSON 파일 내 중복 키(duplicate fields) 조기 탐지
    dup_json = tmp_path / "dup_fields.json"
    dup_json.write_text(
        '{"schema_id":"dup","version":"1.0","title":"t","instructions":"i",'
        '"fields":{"subject":{"type":"string","desc":"a"},"subject":{"type":"string","desc":"b"}},'
        '"evidence":{"field":"q","rule":"r"}}',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="중복된 JSON 키.*subject"):
        sc.resolve_schema_file(str(dup_json))

    # 2) 깨진 JSON 문법 -> 파일명·행·열 포함 친절한 한국어 오류
    bad_json = tmp_path / "broken.json"
    bad_json.write_text('{"schema_id": "x", }', encoding="utf-8")
    with pytest.raises(ValueError, match=r"스키마 JSON 문법 오류\(broken\.json"):
        sc.resolve_schema_file(str(bad_json))

    # 3) 스키마 version 누락·공백, instructions 누락, evidence.field 중복, enum 오타, 빈 서브쿼트
    missing_ver = sc.scaffold_schema("miss_ver")
    missing_ver["version"] = "   "
    missing_ver.pop("instructions")
    missing_ver["fields"]["q"] = {"type": "string", "desc": "충돌"}
    missing_ver["guards"]["spec_version"] = "9.0"
    vres = sc.validate_schema_spec(missing_ver)
    assert vres["valid"] is False
    joined = "\n".join(vres["errors"])
    assert "version" in joined and "누락" in joined
    assert "instructions" in joined
    assert "중복 필드 정의" in joined
    assert "spec_version" in joined

    # 4) 빈 서브쿼트 선언 / 중복 서브쿼트 선언 / 잘못된 범위(min>max, bool, 음수 field_max_chars)
    for bad_rsq in ({"subject": ""}, {"subject": {"field": "   "}}, [""], ["q_subject", "q_subject"]):
        s = sc.scaffold_schema("empty_sq")
        s["guards"]["required_subquotes"] = bad_rsq
        vr = sc.validate_schema_spec(s)
        assert vr["valid"] is False, bad_rsq

    bad_bounds = sc.scaffold_schema("bad_bounds")
    bad_bounds["guards"]["min_quote_chars"] = True  # bool 거부
    assert sc.validate_schema_spec(bad_bounds)["valid"] is False

    bad_fmc = sc.scaffold_schema("bad_fmc")
    bad_fmc["guards"]["field_max_chars"] = {"subject": 0}
    assert sc.validate_schema_spec(bad_fmc)["valid"] is False

    # 5) forbid_section_headers / allowed_section_headers 충돌 차단
    bad_sec = sc.scaffold_schema("bad_sec")
    bad_sec["guards"]["forbid_section_headers"] = ["[본문]"]
    bad_sec["guards"]["allowed_section_headers"] = ["[본문]"]
    vr_sec = sc.validate_schema_spec(bad_sec)
    assert vr_sec["valid"] is False and any("충돌" in e for e in vr_sec["errors"])

    # 6) label_polarity_rules의 enum 라벨 오타 조기 탐지
    bad_enum = sc.scaffold_schema("bad_enum")
    bad_enum["guards"]["label_polarity_rules"][0]["label"] = "오타라벨"
    vr_enum = sc.validate_schema_spec(bad_enum)
    assert vr_enum["valid"] is False and any("오타라벨" in e for e in vr_enum["errors"])

    # 7) guards.spec_version 생략 시 권장 경고 출력
    no_sv = sc.scaffold_schema("no_sv")
    no_sv["guards"].pop("spec_version")
    vr_sv = sc.validate_schema_spec(no_sv)
    assert vr_sv["valid"] is True
    assert any("spec_version" in w for w in vr_sv["warnings"])


def test_egm_cache_key_isolation_final_clause_tail_and_non_string_forbid_fields():
    # 1) 동일 fields_keys·동일 guards지만 field type(string vs enum)이 다를 때 캐시 오염 없음 확인
    spec_str = {
        "schema_id": "cache-a", "version": "1.0", "title": "t", "instructions": "i",
        "fields": {
            "target": {"type": "string", "desc": "t", "required": True},
            "q_target": {"type": "string", "desc": "qt", "required": True},
        },
        "evidence": {"field": "q", "rule": "r"},
        "guards": {"spec_version": "2.0", "required_subquotes": {"target": {"field": "q_target", "support_need": 0.9}}},
    }
    spec_enum = json.loads(json.dumps(spec_str))
    spec_enum["fields"]["target"] = {"type": "enum", "enum": ["코드A"], "desc": "t", "required": True}
    src = "청년 가구에 월세를 지원합니다."
    it = {"target": "코드A", "q_target": "청년 가구에", "q": src}
    # string 스키마는 support_need 실패, enum 스키마는 enum이므로 support_need 면제
    assert "decl_field_not_in_subquote" in {x["code"] for x in cg.validate_declarative_guards(spec_str, it, src)}
    assert cg.validate_declarative_guards(spec_enum, it, src) == []

    # 2) final_clause가 구분자('으므로.')로 끝날 때 빈 절 붕괴 방지 + forbid_fields 비문자열(int) 탐지
    pol_spec = {
        "schema_id": "tail-pol", "version": "1.0", "title": "t", "instructions": "i",
        "fields": {
            "label": {"type": "enum", "enum": ["대상"], "desc": "l", "required": True},
            "penalty_amt": {"type": "integer", "desc": "p"},
        },
        "evidence": {"field": "q", "rule": "r"},
        "guards": {
            "spec_version": "2.0",
            "label_polarity_rules": [{
                "label_field": "label", "label": "대상", "target_field": "q", "scope": "final_clause",
                "require_regex": "지원", "forbid_fields": ["penalty_amt"],
            }],
        },
    }
    src_tail = "청년에게 월세를 지원하므로."
    assert cg.validate_declarative_guards(pol_spec, {"label": "대상", "q": src_tail}, src_tail) == []
    assert "decl_label_forbidden_field" in {
        x["code"] for x in cg.validate_declarative_guards(pol_spec, {"label": "대상", "penalty_amt": 50000, "q": src_tail}, src_tail)
    }


def test_egm_init_skeleton_end_to_end_validate_check_map_and_strict_failures(tmp_path: Path, capsys):
    # 1) init --with-sample 생성 스켈레톤 -> 그대로 validate -> check --strict -> map-graph 즉시 성공!
    schema_p = tmp_path / "e2e_starter.json"
    sc.main(["init", "--name", "e2e_starter", "--title", "E2E 검증 스키마", "--out", str(schema_p), "--with-sample"])
    out_init = json.loads(capsys.readouterr().out)
    rows_p = Path(out_init["sample_rows"])
    results_p = Path(out_init["sample_results"])
    assert schema_p.is_file() and rows_p.is_file() and results_p.is_file()

    sc.main(["validate", "--schema", str(schema_p)])
    out_val = json.loads(capsys.readouterr().out)
    assert out_val["valid"] is True and out_val["warnings"] == []

    sc.main(["check", "--schema", str(schema_p), "--rows", str(rows_p), "--results", str(results_p), "--strict"])
    out_chk = json.loads(capsys.readouterr().out)
    assert out_chk["passed_items"] == 2
    assert out_chk["failed_items"] == 0
    assert out_chk["failed_rows"] == 0
    assert out_chk["mapped_edges"] >= 1

    graph_p = tmp_path / "e2e_graph.jsonl"
    sc.main(["map-graph", "--schema", str(schema_p), "--rows", str(rows_p), "--results", str(results_p), "--out", str(graph_p)])
    out_mg = json.loads(capsys.readouterr().out)
    assert out_mg["mapped_statute_edges"] >= 1

    # 2) check --strict는 source_row_not_found(failed_rows>0, failed_items==0)에서도 반드시 종료 코드 1 반환!
    orphan_res = tmp_path / "orphan_results.jsonl"
    cg.atomic_write_jsonl(orphan_res, [{"id": "NON_EXISTENT:999", "items": []}])
    with pytest.raises(SystemExit) as exc_info:
        sc.main(["check", "--schema", str(schema_p), "--rows", str(rows_p), "--results", str(orphan_res), "--strict"])
    assert exc_info.value.code == 1
    out_orphan = json.loads(capsys.readouterr().out)
    assert out_orphan["failed_rows"] == 1
    assert out_orphan["issue_counts"]["source_row_not_found"] == 1

    # 3) items 내부에 dict가 아닌 원소가 섞이면 침묵 드롭하지 않고 invalid_item_type 실패 보고
    bad_items_res = tmp_path / "bad_items_results.jsonl"
    row_id = cg.load_jsonl(rows_p)[0]["id"]
    cg.atomic_write_jsonl(bad_items_res, [{"id": row_id, "items": ["not-an-object"]}])
    rep_bad = sc.check_results_with_schema(sc.load_schema_json_strict(schema_p), rows_p, bad_items_res)
    assert rep_bad["failed_items"] == 1
    assert rep_bad["issue_counts"]["invalid_item_type"] == 1

    # 4) init에 빈/기호 전용 이름 입력 시 친절한 오류
    with pytest.raises(ValueError, match="유효하지 않은 스키마 이름"):
        sc.scaffold_schema("   !!!   ")
