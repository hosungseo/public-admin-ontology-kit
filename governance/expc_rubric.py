#!/usr/bin/env python3
"""법령해석례(EXPC)·중앙부처 1차 해석(CGM) 51,291건 기반 태깅·감사 경계 사례 추출·유형화 모듈.

expc_index.db 전수에서 태깅·감사 시 자주 논란이 되는 8대 경계 사례(의무 vs 재량, 신청 요건·예외,
기한·경과·소급, 위임·조례 범위, 공고·심의·통지, 아날로그 서면·전자문서, 대면·상주·전담,
혜택·수령주체·중복지원)를 결정론적으로 추출·유형화하여 기계판독 가능한 JSONL/JSON 산출물을 생성한다.

원칙:
  - 추출된 공식 유권해석 경계 사례는 최종 사용자에게 그대로 서빙하기 위한 것이 아니라,
    태깅·감사의 판단 기준(TAG_RULES 규칙책·골드 기준점)을 확정·교정하기 위한
    공식 근거층(source_role='official_interpretation')으로 활용한다.

외부 패키지 의존성 없이 Python 3.11+ 표준 라이브러리와 SQLite만 사용한다.
서호성 개인 실험 도구 · 행정안전부 공식 서비스 아님.

실행:
  python3 -m governance.expc_rubric extract --db runs/expc_index.db \
    --out-jsonl data/governance/expc_rubric_cases.jsonl \
    --out-summary data/governance/expc_rubric_summary.json
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    from . import DISCLAIMER, citation_guard as cg, expc_ingest as ei
except ImportError:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import citation_guard as cg  # type: ignore[no-redef]
    import expc_ingest as ei  # type: ignore[no-redef]
    DISCLAIMER = "서호성 개인 실험 도구 · 행정안전부 공식 서비스 아님"

# 8대 태깅·감사 경계 사례 분류 스펙 (TAG_RULES 규칙 코드 직결)
BOUNDARY_SPECS: tuple[dict[str, Any], ...] = (
    {
        "code": "B1_DUTY_VS_DISCRETION",
        "name": "의무 vs 재량·기속 vs 임의 경계",
        "criteria_refs": ["의-2", "의-3", "의-4", "해-2"],
        "target_schemas": ["apply_duty"],
        "pattern": re.compile(
            r"반드시\s*.{0,18}(?:하여야|거쳐야|받아야|신청하여야|신고하여야)"
            r"|재량(?:행위|권|여부)?|기속(?:행위)?|수리를\s*요하는\s*신고|자기완결적\s*신고"
            r"|의무(?:가\s*있는지|인지\s*여부)|임의로\s*.{0,10}할\s*수\s*있는지"
            r"|거부할\s*수\s*있는지|허가(?:를\s*하여야|여부.{0,6}재량)"
        ),
        "guidance": (
            "조문 문언이 '~할 수 있다'라도 기속·의무로 해석되거나, '~하여야 한다'가 절차적 선택·수리 요부로 갈리는 경계다. "
            "원문 문언 기준(의-2~4)을 1차 적용하되, 동일 조문에 법제처(EXPC) 또는 소관부처(CGM) 유권해석이 기속/재량·수리요부를 명시한 경우 "
            "규칙책 주석과 감사 골드 기준점에 반영한다."
        ),
    },
    {
        "code": "B2_APPLICATION_REQ_EXCEPTION",
        "name": "신청 요건·대상 포함·면제·예외 경계",
        "criteria_refs": ["의-7", "집-1", "집-2", "집-6", "해-2"],
        "target_schemas": ["apply_duty", "g24.cond.groups"],
        "pattern": re.compile(
            r"(?:허가|신고|등록|인가)\s*(?:없이|면제|제외|대상(?:인지|에\s*해당))"
            r"|결격사유|지위\s*승계|변경(?:허가|신고|등록)\s*대상"
            r"|증명서류를?\s*제출|동의(?:가|를)\s*(?:없어도|받아야)"
            r"|예외(?:사유|에\s*해당|로\s*인정)|포함되는지\s*여부"
        ),
        "guidance": (
            "신청 전제 요건(cond)과 면제·예외 단서(허가·신고 면제, 변경신고 대상, 지위승계 등)는 원문만 보고 추론하면 값-2 위반이 빈발한다. "
            "단서·예외 조항을 별도 인용 구간으로 함께 확보하고(인-2), 적용 범위 경계는 공식 유권해석(EXPC/CGM)으로 확정한다."
        ),
    },
    {
        "code": "B3_DEADLINE_PERIOD_RETROACTIVE",
        "name": "기한·기간 기산점·경과·소급·유효기간 경계",
        "criteria_refs": ["의-1", "혜-2", "혜-4", "혜-6", "해-3"],
        "target_schemas": ["apply_duty", "deadline_fee_appeal", "g24.benefit"],
        "pattern": re.compile(
            r"(?:기한|기간)(?:이|을)\s*(?:경과|도과|만료|초과|연장|단축|기산)"
            r"|유효기간|소급\s*(?:적용|하여)|보완\s*기간|제척기간|소멸시효"
            r"|효력이\s*상실|갱신\s*(?:신청|기간|기한)|이내에\s*(?:신청|신고|제출)"
        ),
        "guidance": (
            "기한(deadline)은 '언제부터(기산점)'와 '경과 시 효력 상실 vs 훈시규정'이 현장 혼선의 핵심이다. "
            "부칙 경과조치·보완기간 중 기간 도과·연장 가능 여부는 원문 명시 외 추론을 금지(값-2)하고, 기한 엔진과 규칙책에 유권해석을 연동한다."
        ),
    },
    {
        "code": "B4_DELEGATION_SCOPE",
        "name": "위임·하위법령·조례 한계 및 수임·참조 경계",
        "criteria_refs": ["범-2", "범-4", "위-1", "위-3", "해-2"],
        "target_schemas": ["delegation"],
        "pattern": re.compile(
            r"조례로\s*(?:정할|위임|규정|강화|완화)|대통령령(?:으로|에서)\s*(?:정하는|위임)"
            r"|시행령(?:으로|에서)\s*위임|위임\s*(?:범위|한계|없이|근거)|재위임"
            r"|고시(?:로|하여)\s*(?:정할|정하는)|하위법령(?:으로|에서)"
        ),
        "guidance": (
            "상위법 위임 범위 일탈 여부, 조례로의 재위임 가부, '정하는 바에 따라' 포괄 위임(위-3)과 단순 수임·참조 조문(범-4)은 감사 불일치가 잦다. "
            "범-4(신규 위임만 추출)와 위-3(포괄 행위 위임은 절차·서식)을 유지하되, 조례·고시 위임 가능 여부의 법리 경계는 EXPC 해석을 기준점으로 둔다."
        ),
    },
    {
        "code": "B5_NOTICE_PUBLICATION_OPINION",
        "name": "공고·고시·통지 및 딸린 의견수렴·심의 절차 경계",
        "criteria_refs": ["의-5", "의-6", "의-9", "해-2"],
        "target_schemas": ["apply_duty"],
        "pattern": re.compile(
            r"(?:위원회|심의|협의)(?:의\s*심의|를\s*반드시|를\s*거쳐야|생략)"
            r"|주민\s*(?:의견\s*청취|공람|열람)|입법예고|행정예고"
            r"|공고(?:하여야|기간|방법|생략)|고시(?:하여야|의\s*효력)|통지(?:하여야|의무|방법)|청문"
        ),
        "guidance": (
            "공고·고시·통보는 kind=통지(의-5), 공고에 딸린 의견수렴·열람은 단일 항목 통합(의-9)이 원칙이다. "
            "기관 간 사전협의·위원회 심의의 필수성(생략 가능 여부)과 주민 의견청취 대상 범위는 공식 유권해석을 통해 target(기관→국민 vs 기관 간)과 필수 요건을 검증한다."
        ),
    },
    {
        "code": "B6_ANALOG_WRITTEN_ELECTRONIC",
        "name": "아날로그 서면·원본·날인·게시 vs 전자문서 대체 경계",
        "criteria_refs": ["아-범1", "아-1", "아-2", "해-4"],
        "target_schemas": ["analog_reg_ai_replace", "shared_docs"],
        "pattern": re.compile(
            r"전자문서(?:로|를\s*포함|에\s*의한|로\s*갈음|로\s*제출)"
            r"|서면(?:으로|교부|통지|동의|제출).{0,25}(?:전자|이메일|문자|갈음|대신|가능|여부)"
            r"|원본(?:을\s*제출|대조|보관)|기명날인|인감증명|전자서명|서명\s*또는\s*날인"
            r"|보기\s*쉬운\s*곳에\s*게시|사업장에?\s*(?:게시|비치)"
        ),
        "guidance": (
            "서면 교부·제출·보관·게시 의무가 전자문서·전자서명·온라인 공시로 대체 가능한지 여부는 아날로그 규제 태깅(아-범1·digital_status)의 핵심 경계다. "
            "법령 문언에 전자문서 허용이 명시되지 않았더라도 유권해석이 전자적 대체 가능/불가를 밝힌 경우 digital_status 판정 근거로 기록한다."
        ),
    },
    {
        "code": "B7_ANALOG_INPERSON_RESIDENT",
        "name": "대면·출석·방문·현장검사·인력상주·겸직금지 경계",
        "criteria_refs": ["아-1", "아-2", "해-4"],
        "target_schemas": ["analog_reg_ai_replace"],
        "pattern": re.compile(
            r"(?:안전관리자|보건관리자|기술인력|관리인|전담인력|소방안전관리자).{0,25}(?:전담|상주|겸직|겸임|선임|배치)"
            r"|상주(?:하여야|근무|감리|여부)|전담(?:하여야|업무|여부)|겸직\s*(?:금지|가능|여부)"
            r"|직접\s*(?:출석|방문|진찰|심사|감리|열람)|대면(?:으로|교육|심사|확인)|집합교육|원격(?:교육|감시|진료)"
            r"|현장\s*(?:점검|조사|확인|실사)|실지\s*(?:조사|감사)"
        ),
        "guidance": (
            "상주·전담·겸직금지·대면출석·현장점검은 AI·원격 전환(Phase 2~3) 시 안전·권리 침해 판단(아-2)이 갈리는 최다 혼선 영역이다. "
            "유권해석이 원격·겸임 예외를 인정했는지 또는 물리적 상주·대면 직접수행을 엄격 요구했는지 확인해 ai_replaceability 등급을 교정한다."
        ),
    },
    {
        "code": "B8_BENEFIT_RECIPIENT_OVERLAP",
        "name": "혜택·보조금·감면 수령 주체·중복지원·주기 경계",
        "criteria_refs": ["혜-2", "혜-4", "받-1", "받-4", "받-5", "받-7", "받-8", "해-2"],
        "target_schemas": ["g24.benefit", "g24.cond.recipient", "g24.cond.groups"],
        "pattern": re.compile(
            r"(?:보조금|지원금|장려금|수당|급여|감면|비과세).{0,25}(?:중복|지급\s*대상|수급|수령|해당하는지|지급\s*여부|감면\s*대상)"
            r"|중복\s*(?:지원|지급|수급|감면)|실제\s*(?:거주|소유|사용|수령)"
            r"|가구\s*(?:원|전체|당)|세대(?:주|원)|비영리(?:단체|법인)|사회복지시설"
        ),
        "guidance": (
            "지원금·수당·감면의 실제 수혜 주체(본인 vs 가구 전체 vs 사업체 vs 단체·기관)와 중복 수급·차감 주기(USE vs MONTH vs OTHER_CYCLE)는 "
            "정부24 카드 요약만으로는 모호한 경우가 많다. 근거 법령의 유권해석을 통해 받-1~9 및 혜-2~6 판정 기준을 보강한다."
        ),
    },
)


def _score_case_quality(row: tuple[Any, ...], spec: dict[str, Any]) -> float:
    """루브릭 대표 사례로서의 명확성·권위·최신성 점수를 결정론적으로 산출한다."""
    (
        _dk, _tgt, tier, rank, title, case_no, dt, yr, org, _inq,
        qs, ans, _rsn, plkey, _plname, pakey
    ) = row
    score = 0.0
    # 1) 법제처 법령해석례(EXPC) 최우선
    score += 40.0 if tier == ei.AUTHORITY_TIER_EXPC else 15.0
    # 2) 공식 카탈로그 조문(LAW:<id>/제N조) 확정 연결
    if pakey and pakey.startswith("LAW:"):
        score += 18.0
    elif plkey and plkey.startswith("LAW:"):
        score += 8.0
    # 3) 제목에 경계 키워드가 직접 등장하면 핵심 쟁점 적중도 최상
    if spec["pattern"].search(title or ""):
        score += 22.0
    # 4) 간결하고 명확한 회답(50~650자, '그렇지 않습니다' / '하여야 합니다' / '포함됩니다' 등 판시문)
    ans_len = len((ans or "").strip())
    if 40 <= ans_len <= 700:
        score += 12.0
    elif ans_len > 700:
        score += 6.0
    if re.search(r"(?:하여야\s*합니다|할\s*수\s*없습니다|할\s*수\s*있습니다|해당합니다|해당하지\s*않습니다|포함됩니다|포함되지\s*않습니다|보아야\s*합니다|볼\s*수\s*없습니다)", ans or ""):
        score += 10.0
    # 5) 안건번호 존재 + 최근 연도 가점
    if case_no:
        score += 5.0
    if yr >= 2024:
        score += 10.0
    elif yr >= 2020:
        score += 6.0
    elif yr >= 2016:
        score += 3.0
    return score


def extract_rubric_cases(
    index_db: str | Path,
    *,
    per_category: int = 16,
    min_cgm_per_category: int = 4,
    out_jsonl: str | Path | None = None,
    out_summary: str | Path | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """expc_index.db 전수에서 8대 경계 사례를 추출·유형화하고 대표 근거셋(JSONL)과 요약 통계(JSON)를 생성한다."""
    p = Path(index_db)
    if not p.exists():
        raise FileNotFoundError(f"expc_index.db를 찾을 수 없습니다: {p}")
    con = sqlite3.connect(f"file:{p}?mode=ro", uri=True)

    cat_totals: Counter[str] = Counter()
    cat_by_tier: dict[str, Counter[str]] = defaultdict(Counter)
    cat_top_laws: dict[str, Counter[str]] = defaultdict(Counter)
    cat_top_orgs: dict[str, Counter[str]] = defaultdict(Counter)
    # 후보 풀(권위 등급별 분리 보관해 CGM이 EXPC에 밀려 프루닝되지 않도록 보장)
    candidates_expc: dict[str, list[tuple[float, tuple[Any, ...]]]] = defaultdict(list)
    candidates_cgm: dict[str, list[tuple[float, tuple[Any, ...]]]] = defaultdict(list)
    total_scanned = 0

    for row in con.execute(
        """SELECT doc_key, target, authority_tier, authority_rank, title, case_no,
                  interp_date, interp_year, norm_interp_org, inquiry_org,
                  query_summary, answer, reason, primary_law_key, primary_law_name,
                  primary_article_key
           FROM expc_docs"""
    ):
        total_scanned += 1
        title = row[4] or ""
        qs = (row[10] or "")[:360]
        ans = (row[11] or "")[:360]
        tier = row[2]
        org = row[8] or ""
        plname = row[14] or ""
        probe = f"{title}\n{qs}"

        for spec in BOUNDARY_SPECS:
            code = spec["code"]
            if spec["pattern"].search(probe):
                cat_totals[code] += 1
                cat_by_tier[code][tier] += 1
                if plname:
                    cat_top_laws[code][plname] += 1
                if org:
                    cat_top_orgs[code][org] += 1

                # 회답이 너무 짧거나 비어 있는 행은 대표 사례 풀에서 제외
                if len(ans.strip()) < 25 or not title.strip():
                    continue
                sc = _score_case_quality(row, spec)
                pool = candidates_expc[code] if tier == ei.AUTHORITY_TIER_EXPC else candidates_cgm[code]
                pool.append((sc, row))
                if len(pool) > 300:
                    pool.sort(key=lambda x: (-x[0], x[1][0]))
                    del pool[120:]

    con.close()

    selected_records: list[dict[str, Any]] = []
    global_seen_dks: set[str] = set()
    global_seen_titles: set[str] = set()
    category_summaries: list[dict[str, Any]] = []

    for spec in BOUNDARY_SPECS:
        code = spec["code"]
        expc_pool = candidates_expc[code]
        cgm_pool = candidates_cgm[code]
        expc_pool.sort(key=lambda x: (-x[0], -(x[1][7] or 0), x[1][0]))
        cgm_pool.sort(key=lambda x: (-x[0], -(x[1][7] or 0), x[1][0]))

        picked: list[dict[str, Any]] = []
        law_cap: Counter[str] = Counter()
        expc_target = max(1, per_category - min_cgm_per_category)

        def _pick_from(pool: list[tuple[float, tuple[Any, ...]]], target_tier: str, quota: int) -> None:
            for sc, row in pool:
                if len([x for x in picked if x["authority_tier"] == target_tier]) >= quota:
                    break
                if len(picked) >= per_category:
                    break
                if row[2] != target_tier:
                    continue
                dk = row[0]
                if dk in global_seen_dks:
                    continue
                norm_title = ei._norm_key(row[4])[:80]
                if norm_title and norm_title in global_seen_titles:
                    continue
                plkey = row[13] or ""
                # 동일 법령 쏠림 방지(카테고리당 동일 법령 최대 2건)
                if plkey and law_cap[plkey] >= 2:
                    continue
                title_clean = ei.sanitize_public_text(ei._clean_text(row[4], 180))
                ans_clean = ei.sanitize_public_text(ei._clean_text(row[11], 340))
                qs_clean = ei.sanitize_public_text(ei._clean_text(row[10], 260))
                rec = {
                    "boundary_code": code,
                    "boundary_name": spec["name"],
                    "criteria_refs": spec["criteria_refs"],
                    "target_schemas": spec["target_schemas"],
                    "doc_key": dk,
                    "case_no": row[5] or "",
                    "authority_tier": row[2],
                    "authority_rank": int(row[3]),
                    "source_role": ei.SOURCE_ROLE_OFFICIAL_INTERP,
                    "interp_org": row[8] or "",
                    "inquiry_org": ei.sanitize_public_text(row[9] or ""),
                    "interp_date": row[6] or "",
                    "interp_year": int(row[7] or 0),
                    "primary_law_key": plkey,
                    "primary_law_name": row[14] or "",
                    "primary_article_key": row[15] or "",
                    "title": title_clean,
                    "query_summary": qs_clean,
                    "ruling_summary": ans_clean,
                    "rubric_guidance": spec["guidance"],
                    "quality_score": round(sc, 2),
                }
                picked.append(rec)
                global_seen_dks.add(dk)
                if norm_title:
                    global_seen_titles.add(norm_title)
                if plkey:
                    law_cap[plkey] += 1

        _pick_from(expc_pool, ei.AUTHORITY_TIER_EXPC, expc_target)
        _pick_from(cgm_pool, ei.AUTHORITY_TIER_CGM, min_cgm_per_category)
        # 잔여 슬롯 채우기
        if len(picked) < per_category:
            _pick_from(expc_pool, ei.AUTHORITY_TIER_EXPC, per_category)
            _pick_from(cgm_pool, ei.AUTHORITY_TIER_CGM, per_category)

        selected_records.extend(picked)
        category_summaries.append({
            "code": code,
            "name": spec["name"],
            "criteria_refs": spec["criteria_refs"],
            "target_schemas": spec["target_schemas"],
            "corpus_matched_total": cat_totals[code],
            "corpus_expc_count": cat_by_tier[code][ei.AUTHORITY_TIER_EXPC],
            "corpus_cgm_count": cat_by_tier[code][ei.AUTHORITY_TIER_CGM],
            "selected_count": len(picked),
            "selected_expc_count": sum(1 for x in picked if x["authority_tier"] == ei.AUTHORITY_TIER_EXPC),
            "selected_cgm_count": sum(1 for x in picked if x["authority_tier"] == ei.AUTHORITY_TIER_CGM),
            "top_statutes": [{"law_name": ln, "count": c} for ln, c in cat_top_laws[code].most_common(5)],
            "top_agencies": [{"agency": ag, "count": c} for ag, c in cat_top_orgs[code].most_common(4)],
            "guidance": spec["guidance"],
        })

    summary: dict[str, Any] = {
        "generated_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "disclaimer": DISCLAIMER,
        "criteria_version": "v1.6",
        "purpose": (
            "공식 유권해석(EXPC/CGM)은 최종 사용자 직접 서빙용이 아니라, "
            "태깅·감사 판단 기준(규칙책·골드 기준점)을 확정·교정하기 위한 공식 근거층"
        ),
        "corpus_scanned": total_scanned,
        "boundary_categories": len(BOUNDARY_SPECS),
        "total_selected_cases": len(selected_records),
        "selected_expc_cases": sum(1 for r in selected_records if r["authority_tier"] == ei.AUTHORITY_TIER_EXPC),
        "selected_cgm_cases": sum(1 for r in selected_records if r["authority_tier"] == ei.AUTHORITY_TIER_CGM),
        "categories": category_summaries,
    }

    if out_jsonl:
        cg.atomic_write_jsonl(out_jsonl, selected_records)
    if out_summary:
        sp = Path(out_summary)
        sp.parent.mkdir(parents=True, exist_ok=True)
        sp.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    return selected_records, summary


def main() -> None:
    cg.use_utf8_stdio()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_ex = sub.add_parser("extract", help="expc_index.db에서 8대 태깅·감사 경계 사례 추출")
    p_ex.add_argument("--db", required=True, help="expc_index.db 경로")
    p_ex.add_argument("--per-category", type=int, default=16)
    p_ex.add_argument("--min-cgm", type=int, default=4)
    p_ex.add_argument("--out-jsonl", default=None)
    p_ex.add_argument("--out-summary", default=None)

    a = ap.parse_args()
    if a.cmd == "extract":
        _, summary = extract_rubric_cases(
            a.db,
            per_category=a.per_category,
            min_cgm_per_category=a.min_cgm,
            out_jsonl=a.out_jsonl,
            out_summary=a.out_summary,
        )
        print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
