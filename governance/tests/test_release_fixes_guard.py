"""Regression tests for the 2026-12 release review of citation_guard (synthetic data only)."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from governance import citation_guard as cg  # noqa: E402

LAW_ID = "LAW:000777:제4조@20260101"
UNIT = "LAW:000777/제4조/본문"


def _row(text: str, rid: str = LAW_ID) -> dict:
    return {"id": rid, "kind": "법률", "law": "가상시설법", "art": "제4조", "text": text}


def _check(text: str, cite: str, *, category: str = "apply_duty", fields: dict | None = None, **over) -> dict:
    ledger = cg.EvidenceLedger(cg.build_ledger([_row(text)]))
    rec = {"tag_id": "t1", "unit_key": UNIT, "category": category, "cite": cite, "fields": fields or {}, **over}
    return cg.check_record(ledger, rec, check_fields=fields is not None)


def _cli(module: str, *args: object) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", f"governance.{module}", *map(str, args)], capture_output=True, text=True, cwd=ROOT
    )


def _jsonl(path: Path, rows: list[dict]) -> Path:
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
    return path


# --- guard-01: numbers in a value must be in the quote -----------------------------

@pytest.mark.parametrize(("value", "quote"), [
    ("폐쇄일부터 90일 이내", "폐쇄일부터 14일 이내에 신고"),
    ("3000만원 이하의 과태료", "300만원 이하의 과태료를 부과한다"),
    ("95,000원", "수수료 15,000원"),
    ("등록일부터 5일 이내", "등록일부터 15일 이내"),
    ("재적위원 3분의 2 이상 찬성", "재적위원 3분의 1 이상 찬성"),
    ("허가 유효기간 2년", "허가 유효기간은 이 법에 따른다"),
])
def test_text_supported_rejects_numbers_missing_from_quote(value, quote):
    assert cg.text_supported(value, quote, need=0.5) is False


@pytest.mark.parametrize(("value", "quote"), [
    ("1천만원 이하", "1,000만원 이하의 벌금"),
    ("1,000만원 이하", "1천만원 이하의 벌금"),
    ("3천만원 이하", "삼천만원 이하의 벌금"),
    ("1억5천만원 이하", "1억 5,000만원 이하"),
    ("월 20만원", "월 200,000원"),
    ("3분의 2", "재적위원 3분의 2 이상"),
    ("50%", "100분의 50"),
    ("0.5퍼센트", "1천분의 5"),
    ("30일 이내", "삼십일 이내"),
    ("3개월 이내", "3월 이내"),
    ("1회 연장", "한 차례 연장할 수 있다"),
    ("5급", "①5급 이상 공무원"),
    ("2024. 1. 2.까지", "2024년 1월 2일까지"),
    ("100㎡ 이상", "100제곱미터 이상"),
])
def test_numbers_supported_accepts_other_notations(value, quote):
    assert cg.numbers_supported(value, quote) is True


@pytest.mark.parametrize(("value", "quote"), [
    ("5명 이상 고용", "다섯 명 이상 고용한 사업주"),
    ("2개 이상 시설", "두 개 이상의 시설"),
    ("2자녀 가구", "두 자녀 가구"),
    ("12명 이상", "열두 명 이상의 회원"),
    ("24시간 이내", "스물네 시간 이내"),
    ("20세 미만", "스무 살 미만인 사람"),
    ("99명 이하", "아흔아홉 명 이하"),
    ("3개월 이내", "석 달 이내"),
    ("3명 이상", "세 사람 이상이 모인 때"),
    ("2개 이상", "둘 이상의 사업장"),
    ("4가지 서류", "네 가지 서류"),
    ("7가구 이상", "일곱 가구 이상"),
    ("2세대 이상", "두 세대 이상"),
    ("2기관 이상", "두 기관 이상"),
    ("교육 시간 3시간", "교육 시간은 세 시간이다."),
    ("자녀 3명", "자녀가 세 명이면 감면한다"),
    ("신청 1번", "신청은 한 번뿐이다"),
    ("신청 2번", "신청은 두 번밖에 할 수 없다"),
    ("4명", "정원은 네 명입니다"),
    ("4개", "창구는 네 개다"),
    ("3개인 경우", "창구가 세 개인 경우"),
    ("2차례", "연장은 두 차례였으며"),
    ("6명", "여섯 명이었던 때"),
    ("3번", "세 번까지만 허용한다"),
    ("2시간", "두 시간짜리 교육"),
    ("2개", "창구가 둘뿐이면"),
    ("4시간", "네 시간마다"),
])
def test_native_korean_numerals_equal_digits(value, quote):
    assert cg.text_supported(value, quote) is True


@pytest.mark.parametrize(("value", "quote"), [
    ("5명 이상", "여섯 명 이상"),
    ("2명 이상", "열두 명 이상"),
    ("20명 이상", "백 스무 명 이상"),
    ("2자녀 이상", "세 자녀 이상"),
    ("2년 이내", "두 자녀 이상인 가구는 이내에"),
    ("3개월 이내", "넉 달 이내"),
    ("2개 이상", "둘째 자녀 이상"),
    ("3명 이상", "두세 명 이상"),
    ("1명 이상", "신고를 한 사람 이상"),
    ("1개 이상", "다음 각 호의 어느 하나 이상"),
    ("2명 이상", "위원회를 둘 수 있다"),
])
def test_native_korean_numerals_keep_different_counts_apart(value, quote):
    assert cg.numbers_supported(value, quote) is False


@pytest.mark.parametrize("text", [
    "한도", "두루", "세대", "네트워크", "열람", "신청한 명단", "위한 명령", "이용한 시간", "한 번호", "세 대상", "세 부과",
    "세부 명세", "둘레 길이", "다섯째 자녀", "5 세 이상", "열 관리", "열대 식물", "네 아니오", "한 경우", "한 자동차",
    "하나은행", "한시 지원", "두부 제조", "두 천막", "과장을 두고", "한 부모", "한 개인", "임차 한 사람", "방화(放火)한 사람",
])
def test_words_that_only_look_like_numerals_are_left_alone(text):
    assert cg._native_to_digits(text) == text


def test_article_lists_are_not_quantities():
    assert cg.numbers_supported("제31·32·33조 명령 불이행", "제31조, 제32조, 제33조에 따른 명령을 이행하지 아니한 자") is True


def test_very_long_digit_run_does_not_raise():
    assert cg.numbers_supported("1" * 20000, "14일 이내") is False


# --- guard-02: invented text inside a history-looking bracket ----------------------

SRC_FEE = "신청인은 신청일부터 15일 이내에 <개정 2024. 1. 2.> 수수료 15,000원을 납부하여야 한다."


@pytest.mark.parametrize("cite", [
    "신청일부터 15일 이내에 [신설 규정에 따라 수수료를 면제받으며] 수수료 15,000원을 납부",
    "신청일부터 15일 이내에 <개정안에 따라 과태료를 함께> 수수료 15,000원을 납부",
    "신청일부터 15일 이내에 [삭제 대상은 제외하고] 수수료 15,000원을 납부",
])
def test_invented_bracket_in_quote_fails(cite):
    assert _check(SRC_FEE, cite)["mech"] == "fail"


@pytest.mark.parametrize("note", [
    "<개정 2024. 1. 2.>", "[종전 제5조는 제7조로 이동]", "<개정 2015.12.30 조례 제2067호>", "<개정 2011.1.1 조례3165>",
    "[전문개정 2010. 12. 27.]", "",
])
def test_history_note_in_quote_still_matches(note):
    assert _check(SRC_FEE, f"신청일부터 15일 이내에 {note} 수수료 15,000원을 납부")["mech"] == "pass"


def test_verbatim_bracket_text_from_source_matches_and_sha_is_unchanged():
    src = "다음 서류를 낸다. [삭제 대상 시설은 신고를 면제한다] 그 밖의 시설은 신고한다."
    assert cg.quote_ok("[삭제 대상 시설은 신고를 면제한다] 그 밖의 시설은 신고한다", src)
    assert cg.sha("갑은 신고한다. [신설 2020. 1. 2.]") == cg.sha("갑은 신고한다.")


# --- guard-03 / 04 / 09: common quote checks for every schema ----------------------

def _schema_check(tmp_path: Path, schema: str, text: str, item: dict) -> tuple[int, dict]:
    rows = _jsonl(tmp_path / "rows.jsonl", [_row(text)])
    results = _jsonl(tmp_path / "results.jsonl", [{"id": LAW_ID, "items": [item]}])
    out = _cli("schema_cli", "check", "--schema", ROOT / "schemas" / schema, "--rows", rows, "--results", results, "--strict")
    return out.returncode, json.loads(out.stdout)["issue_counts"]


def test_schema_cli_rejects_fabricated_quote_without_dedicated_validator(tmp_path):
    item = {"kind": "제출·보고", "duty_holder": "", "receiver": "", "trigger": "", "deadline": "",
            "target": "기관 간", "cond": "", "q": "원문 어디에도 없는 문장으로 매월 보고하여야 한다"}
    text = "시설을 폐쇄한 자는 14일 이내에 군수에게 신고하여야 한다."
    code, counts = _schema_check(tmp_path, "apply_duty_v03.json", text, item)
    assert code != 0 and counts.get("quote_not_in_source") == 1


@pytest.mark.parametrize("schema", ["delegation", "penalty", "subsidy_eligibility_v1"])
def test_empty_source_or_quote_is_an_issue(schema):
    codes = {x["code"] for x in cg.validate_schema_item(schema, {"q": "신고하여야 한다"}, " ")}
    assert "source_text_empty" in codes
    assert cg.validate_schema_item(schema, {"q": ""}, "신고하여야 한다.")


def test_schema_aliases_run_the_same_validator():
    item = {"category": "기한", "sub_kind": "수수료(금액)", "subject": "", "q": "없는 문장을 인용으로 적어 넣는다"}
    names = ("deadline_fee_appeal_v11", "deadline-fee-appeal", "deadline-fee-appeal@1.1")
    got = [[x["code"] for x in cg.validate_schema_item(n, item, "갑은 신고한다.")] for n in names]
    assert "missing_subject" in got[0]
    assert got[0] == got[1] == got[2]


def test_quote_in_sibling_unit_stays_a_warning():
    ledger = cg.EvidenceLedger(cg.build_ledger([_row("① 갑은 시설을 등록하여야 한다.\n② 을은 시설을 폐쇄하면 알려야 한다.")]))
    rec = {"tag_id": "t", "unit_key": "LAW:000777/제4조/제1항", "category": "delegation",
           "cite": "을은 시설을 폐쇄하면 알려야 한다", "fields": {"matter": "폐쇄"}}
    assert cg.check_record(ledger, rec, check_fields=True)["mech"] == "warn"


# --- guard-05 / 06: digit boundaries and ellipsis across sentences ------------------

SRC_DAYS = "시설을 폐쇄한 자는 폐쇄일부터 14일 이내에 수수료 15,000원을 내고 신고하여야 한다."


@pytest.mark.parametrize("cite", [
    "4일 이내에 수수료", "폐쇄일부터 1", "5,000원을 내고 신고", "000원을 내고 신고", "폐쇄일부터 14일 이내에 수수료 15",
])
def test_quote_cut_inside_a_number_fails(cite):
    assert _check(SRC_DAYS, cite)["mech"] == "fail"


@pytest.mark.parametrize(("text", "cite"), [
    ("①5급 이상 공무원은 신고한다.", "5급 이상 공무원은 신고한다"),
    ("보고는 매년,1년 이상 근무한 자가 한다.", "1년 이상 근무한 자가 한다"),
    ("수수료는 별표 4 2. 특허료는 따로 정한다.", "2. 특허료는 따로 정한다"),
    ("1. 장애인: 100분의 502. 유공자: 100분의 30", "1. 장애인: 100분의 50"),
    ("1. 장애인: 100분의 502. 유공자: 100분의 30", "2. 유공자: 100분의 30"),
    (SRC_DAYS, "14일 이내에 수수료 15,000"),
])
def test_quote_on_a_number_boundary_passes(text, cite):
    assert cg.quote_ok(cite, text)


def test_ellipsis_across_sentences_is_a_warning():
    src = "군수는 신고를 수리하지 아니한다. 다만, 서류를 보완한 경우에는 수리하여야 한다."
    assert _check(src, "군수는 신고를 … 수리하여야 한다")["mech"] == "warn"
    assert _check(src, "군수는 … 수리하지 아니한다")["mech"] == "pass"


# --- guard-07 / 10: notes that do not change the verdict ----------------------------

def test_proviso_right_after_quote_is_noted_when_condition_is_empty():
    src = "발급 수수료는 15,000원으로 한다. 다만, 수급자는 수수료를 면제한다."
    fields = {"category": "수수료", "sub_kind": "수수료(금액)", "subject": "발급 수수료",
              "fee_amount": "15,000원", "q_fee": "15,000원"}
    cite = "발급 수수료는 15,000원으로 한다"
    noted = _check(src, cite, category="deadline_fee_appeal_v11", fields=fields)
    assert noted["mech"] == "pass" and any("단서" in i for i in noted["issues"])
    filled = _check(src, cite, category="deadline_fee_appeal_v11", fields={**fields, "condition": "수급자 면제"})
    assert not any("단서" in i for i in filled["issues"])


def test_replaced_unit_key_is_noted():
    out = _check("갑은 시설을 등록한다.", "갑은 시설을 등록한다", unit_key="LAW:000777/제4조/제9항", tag_id=UNIT)
    assert out["unit_key"] == UNIT and any(i.startswith("참고") for i in out["issues"])
    dated = _check("갑은 시설을 등록한다.", "갑은 시설을 등록한다", unit_key="LAW:000777:제4조@20010101")
    assert dated["issues"] == []


# --- guard-08: fields that were never checked ----------------------------------------

def test_previously_unchecked_fields_are_checked(monkeypatch):
    src = "시설을 폐쇄한 때에는 신고하여야 한다"
    assert "trigger" in cg.field_support("apply_duty", {"trigger": "매년 12월 31일"}, src)
    assert "trigger" not in cg.field_support("apply_duty", {"trigger": "시설 문을 닫을 때"}, src)
    assert "period_text" in cg.field_support("g24.benefit", {"period_text": "60개월 동안 매월"}, "월 20만원을 지급한다")
    spec = {"schema_id": "vg-grant", "name": "vg_grant", "version": "1.0", "fields": {
        "amount": {"type": "integer"}, "groups": {"type": "array", "items": {"type": "string"}},
        "note_no": {"type": "integer", "from_source": False}}}
    monkeypatch.setattr(cg, "get_schema_spec", lambda _c: spec)
    quote = "대학생에게 월 20만원을 지급한다"
    bad = {"amount": 990000, "groups": ["대학생", "노인"], "note_no": 7}
    assert cg.field_support("vg_grant", bad, quote) == ["amount", "groups[1]"]
    assert cg.field_support("vg_grant", {"amount": 200000, "groups": ["대학생"]}, quote) == []


# --- guard-11 / 12 / 17 / 18 ----------------------------------------------------------

def test_law_cited_without_article_is_not_pinned_to_a_unit():
    ledger = cg.EvidenceLedger(cg.build_ledger([_row("갑은 신고한다.")]))
    assert cg._match_statute_in_ledger(ledger, law_name="가상시설법") is None
    assert cg._match_statute_in_ledger(ledger, law_name="가상시설법", article="제4조")["unit_key"] == UNIT


def test_quote_joined_from_two_forbidden_sections_is_blocked():
    spec = {"schema_id": "vg-sec", "version": "1.0", "fields": {"x": {"type": "string"}}, "evidence": {"field": "q"},
            "guards": {"forbid_section_headers": ["제목", "문의처"]}}
    src = "[제목]\n청년 지원 공고문\n[본문]\n대학생에게 지급한다.\n[문의처]\n복지과 대표번호 안내"

    def codes(q: str) -> set[str]:
        return {x["code"] for x in cg.validate_declarative_guards(spec, {"q": q}, src)}

    assert "decl_forbidden_section_header" in codes("청년 지원 공고문 / 복지과 대표번호 안내")
    assert codes("청년 지원 공고문 / 대학생에게 지급한다") == set()


@pytest.mark.parametrize("pat", ["(?:[a-z]|ab)+!", r"(?:\d|12)+x", r"(?:\w|ab)+!", "(?:[가-힣]|가나)+!"])
def test_overlapping_range_branches_are_rejected(pat):
    with pytest.raises(ValueError):
        cg._safe_compile_regex(pat, "t")


@pytest.mark.parametrize("pat", [r"(?:\d|[a-z])+", r"(?:\s|\S)+", "(?:[가-힣]|[0-9]|-)+"])
def test_disjoint_range_branches_are_allowed(pat):
    assert cg._safe_compile_regex(pat, "t")


def test_item_cap_groups_by_resolved_unit():
    ledger = cg.EvidenceLedger(cg.build_ledger([_row("시장은 신청을 받는다.")]))
    spec = {"schema_id": "vg-cap", "version": "1.0", "fields": {"x": {"type": "string"}}, "evidence": {"field": "q"},
            "guards": {"max_items_per_unit": 1}}
    tags = [{"tag_id": f"vg::{UNIT}::S{i}", "category": "vg", "cite": "시장은 신청을 받는다", "fields": {"x": "신청"}}
            for i in range(3)]
    assert [r["mech"] for r in cg.check_records(ledger, tags, check_fields=True, schema_spec=spec)] == ["fail"] * 3


# --- guard-13 / 14: input handling ------------------------------------------------------

def test_build_reports_rows_with_unknown_kind(tmp_path):
    src = _jsonl(tmp_path / "in.jsonl", [_row("갑은 신고한다."), {"kind": "모르는종류", "law": "가상법", "text": "본문"}])
    out = _cli("citation_guard", "build", src, "--out", tmp_path / "ledger.jsonl")
    assert out.returncode == 0 and "모르는종류 1건" in out.stderr


def test_append_keeps_valid_last_line_without_newline(tmp_path):
    p = tmp_path / "a.jsonl"
    p.write_text('{"id": 1}\n{"id": 2}', encoding="utf-8")
    cg.append_jsonl_locked(p, {"id": 3})
    assert [r["id"] for r in cg.load_jsonl(p)] == [1, 2, 3]
    assert not (tmp_path / "a.jsonl.corrupt").exists()


# --- guard-15 / 16: press gate and target ------------------------------------------------

@pytest.mark.parametrize(("title", "passes"), [
    ("어르신 독감 예방접종 지원 신청 접수", True),
    ("산재예방시설 융자금 지원 신청", True),
    ("농산물 물가안정 할인쿠폰 발급", True),
    ("외교부장관, 가상국 총리 예방", False),
    ("코로나19 예방접종 현황", False),
    ("소비자물가 동향 발표", False),
    ("장관, 국제기구 사무총장 면담", False),
    ("산불 예방 캠페인 참가 신청", False),
])
def test_press_title_gate_context(title, passes):
    assert cg.press_policy_pre_gate(f"[제목] {title}\n[본문] 신청 접수를 시행한다.")[0] is passes


def test_ux_hard_moment_skips_follow_up_forms_of_a_granted_benefit():
    def c5(title: str) -> bool:
        row = {"id": "FORM:X", "source": "forms.db", "title": title, "is_apply": 1,
               "text": f"[문서유형] 법령 별지서식\n[서식명] {title}\n[본문]\n아래와 같이 청구합니다."}
        return any(c["criterion"] == "C5_HARD_MOMENT_NO_EMPATHY" for c in cg.prescan_public_ux_writing_v2(row))

    for title in ("(퇴역, 퇴역유족)연금 청산 청구서", "(퇴역, 퇴역유족)연금 정산 청구서", "퇴역유족연금 일시금 전환 청구서",
                  "국외이주 유족연금 종결 청구서", "유족연금 분할 신청서", "장애수당 이체 신청서"):
        assert not c5(title), title
    for title in ("유족연금 청구서", "유족연금 지급 청구서", "사망일시금 지급 신청서", "사망 일시보상금 및 장제비 신청서",
                  "미수금피해자 미수금 지원금 지급신청서", "유족급여 신규 신청서", "복지대상자 (해산급여, 장제급여) 지원 신청서",
                  "(반환일시금, 사망일시금) 지급 청구서", "긴급지원비 신청서"):
        assert c5(title), title


def test_press_target_rules_do_not_depend_on_one_word():
    def why(val: str, subq: str) -> str | None:
        return cg._press20_check_target(val, subq, subq, "생활안정자금 지원사업")

    for part in ("치아", "잇몸", "틀니"):
        assert why(part, f"{part} 치료 비용도 지원 대상에 포함된다.") == "tgt_inanimate_end"
    for thing in ("건설기계", "굴착기"):
        subq = f"건설근로자의 채용 또는 {thing}의 임대에 관하여 신고 대상을 접수한다."
        assert why("건설근로자", subq) == "tgt_secondary_proc"
    assert why("저소득 근로자", "저소득 근로자를 지원 대상으로 치료 비용을 지급한다.") is None
