#!/usr/bin/env python3
"""해석 God Nodes(현장 혼선 조문) 추출·분석 및 아날로그 규제·절차내비(PAPN) 우선 타깃 리포트 생성기.

LAW ↔ EXPC/CGM 연결 DB(expc_index.db)에서 유권해석 집중도 지표:
  - 해석 건수(주 인용/부 인용 가중)
  - 법제처 최종 해석(moleg_expc) 승격 비율
  - 해석·질의 기관 교차 다양성
  - 최근 연도(2024~2026) 집중도
를 정량 산출하여 현장 혼선 조문(해석 God Nodes) 상위 랭킹, 부처별 분포,
아날로그 규제 정비 우선 타깃 및 절차내비(PAPN) 우선 타깃을 JSON/Markdown으로 출력한다.

외부 패키지 의존성 없이 Python 3.11+ 표준 라이브러리와 SQLite만 사용한다.
서호성 개인 실험 도구 · 행정안전부 공식 서비스 아님.

실행:
  python3 -m governance.expc_god_nodes analyze --db runs/expc_index.db \
    --out-json data/governance/expc_god_nodes_report.json \
    --out-md governance/docs/EXPC_GOD_NODES_REPORT.md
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

# 절차내비(PAPN) 핵심 쟁점 분류 패턴
ISSUE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("신청·허가·신고·등록", re.compile(r"허가|인가|등록|신고|신청|지정|승인|면허|수리")),
    ("기한·기간·유효·소급", re.compile(r"기한|기간|이내|경과|소급|유효기간|만료|연장|갱신")),
    ("대상·자격·요건·예외", re.compile(r"요건|자격|대상|범위|해당하는지|제외|면제|예외|결격|포함")),
    ("의무·재량·처분·제재", re.compile(r"의무|재량|반드시|하여야|할\s*수\s*있|취소|정지|과태료|벌칙|이행강제금|시정명령|행정처분")),
    ("위임·조례·하위규범", re.compile(r"대통령령|총리령|부령|조례|위임|고시|시행령|시행규칙|하위법령")),
    ("비용·수수료·부담금·세제", re.compile(r"수수료|부담금|과세|비과세|감면|취득세|재산세|보조금|지원금|수당|퇴직금|임금")),
)

# 아날로그·사람 전제 규제 분류 패턴(ANALOG_REG_AI_REPLACE_DESIGN.md 6대 축 정합)
ANALOG_REG_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("종이서면·날인·게시", re.compile(r"서면|원본|날인|인감|관인|직인|게시|비치|등기우편|우편\s*발송|교부|전자문서")),
    ("대면·출석·방문·집합교육", re.compile(r"대면|출석|방문\s*(?:신청|접수|열람)|집합교육|대면교육|열람|종람|입회")),
    ("육안·현장검사·실지조사", re.compile(r"현장\s*(?:점검|조사|확인|실사|검사)|실지\s*(?:조사|감사)|현지\s*조사|육안|목시|출입.{0,8}검사")),
    ("인력상주·전담·겸직금지", re.compile(r"상주|전담\s*인력|전임|겸직\s*금지|겸임|배치\s*기준|안전관리자|기술인력|관리인\s*선임")),
    ("수기대장·물리보관", re.compile(r"대장.{0,8}(?:작성|비치|보관|보존)|장부.{0,8}(?:작성|비치|보관)|일지|자필|수기\s*작성")),
    ("사람판단·자격독점", re.compile(r"직접\s*(?:진찰|심사|판독|감리|진단|복약지도)|대면\s*심사|구술시험|면접심사")),
)

# 절차내비(PAPN) 신청·요건·기한·서류 절차성 신호
PAPN_SIGNAL_RE = re.compile(
    r"허가|인가|등록|신고|신청|승인|지정|제출|서류|기한|기간|자격|요건|면제|예외|갱신|변경신고|지위승계|수리|행정처분"
)


def classify_text_signals(text: str) -> tuple[list[str], list[str], bool]:
    """해석 제목·질의요지에서 (쟁점 태그, 아날로그 규제 태그, PAPN 절차 신호 여부)를 추출한다."""
    s = text or ""
    issues = [name for name, pat in ISSUE_PATTERNS if pat.search(s)]
    analogs = [name for name, pat in ANALOG_REG_PATTERNS if pat.search(s)]
    papn = bool(PAPN_SIGNAL_RE.search(s))
    return issues, analogs, papn


def analyze_god_nodes(
    index_db: str | Path,
    *,
    top_articles: int = 30,
    top_laws: int = 20,
    top_analog: int = 20,
    top_papn: int = 20,
    recent_since_year: int = 2024,
    out_json: str | Path | None = None,
    out_md: str | Path | None = None,
) -> dict[str, Any]:
    """expc_index.db 전수에서 해석 God Nodes(현장 혼선 조문/법령/부처/아날로그·PAPN 타깃)를 추출한다."""
    p = Path(index_db)
    if not p.exists():
        raise FileNotFoundError(f"expc_index.db를 찾을 수 없습니다: {p}")
    con = sqlite3.connect(f"file:{p}?mode=ro", uri=True)

    # 문서 메타 메모리 경량 로드 (51,291건 -> ~25MB 미만)
    docs: dict[str, tuple[Any, ...]] = {}
    agency_totals: Counter[str] = Counter()
    agency_expc: Counter[str] = Counter()
    agency_analog: Counter[str] = Counter()
    agency_law_counts: dict[str, Counter[str]] = defaultdict(Counter)

    for row in con.execute(
        """SELECT doc_key, target, authority_tier, interp_year, interp_date,
                  norm_interp_org, inquiry_org, case_no, title, query_summary
           FROM expc_docs"""
    ):
        dk, tgt, tier, yr, dt, org, inq, cno, title, qs = row
        sample_txt = f"{title or ''} {(qs or '')[:260]}"
        issues, analogs, is_papn = classify_text_signals(sample_txt)
        docs[dk] = (tgt, tier, int(yr or 0), dt or "", org or "", inq or "", cno or "", title or "", issues, analogs, is_papn)
        ag_label = org or ei.TARGET_AGENCY_FALLBACK.get(tgt, tgt)
        agency_totals[ag_label] += 1
        if tier == ei.AUTHORITY_TIER_EXPC:
            agency_expc[ag_label] += 1
        if analogs:
            agency_analog[ag_label] += 1

    # 조문별·법령별 집계
    # key -> dict of sets/counters
    art_agg: dict[str, dict[str, Any]] = {}
    law_agg: dict[str, dict[str, Any]] = {}

    def _new_bucket(key: str, law_key: str, law_name: str, article: str, catalog_matched: int) -> dict[str, Any]:
        return {
            "key": key,
            "law_key": law_key,
            "law_name": law_name,
            "article": article,
            "catalog_matched": bool(catalog_matched),
            "expc_primary": set(),
            "expc_secondary": set(),
            "cgm_primary": set(),
            "cgm_secondary": set(),
            "interp_orgs": Counter(),
            "inquiry_orgs": set(),
            "recent_docs": set(),
            "dated_docs": set(),
            "issues": Counter(),
            "analogs": Counter(),
            "analog_docs": set(),
            "papn_docs": set(),
            "sample_docs": [],  # (rank, is_prim, date, doc_key)
        }

    for dk, lkey, akey, lname, art, cat_m, is_prim, _msrc in con.execute(
        """SELECT doc_key, law_key, article_key, law_name, article, catalog_matched, is_primary, match_source
           FROM expc_links"""
    ):
        dinfo = docs.get(dk)
        if not dinfo:
            continue
        tgt, tier, yr, dt, org, inq, cno, title, issues, analogs, is_papn = dinfo
        is_expc = (tier == ei.AUTHORITY_TIER_EXPC)
        is_p = bool(is_prim)
        ag_label = org or ei.TARGET_AGENCY_FALLBACK.get(tgt, tgt)

        # 부처별 주요 법령 분포
        if is_p and lname:
            agency_law_counts[ag_label][lname] += 1

        def _update(bucket: dict[str, Any]) -> None:
            if is_expc:
                if is_p:
                    bucket["expc_primary"].add(dk)
                    bucket["expc_secondary"].discard(dk)
                elif dk not in bucket["expc_primary"]:
                    bucket["expc_secondary"].add(dk)
            else:
                if is_p:
                    bucket["cgm_primary"].add(dk)
                    bucket["cgm_secondary"].discard(dk)
                elif dk not in bucket["cgm_primary"]:
                    bucket["cgm_secondary"].add(dk)

            if ag_label:
                bucket["interp_orgs"][ag_label] += 1
            if inq and inq not in ("민원인", "개인", "일반인", "기타"):
                bucket["inquiry_orgs"].add(inq)
            if yr > 0:
                bucket["dated_docs"].add(dk)
                if yr >= recent_since_year:
                    bucket["recent_docs"].add(dk)
            for iss in issues:
                bucket["issues"][iss] += 1
            for an in analogs:
                bucket["analogs"][an] += 1
            if analogs:
                bucket["analog_docs"].add(dk)
            if is_papn:
                bucket["papn_docs"].add(dk)
            if len(bucket["sample_docs"]) < 24 or is_expc:
                bucket["sample_docs"].append((2 if is_expc else 1, 1 if is_p else 0, dt, dk))

        # 법령 단위 집계
        lb = law_agg.get(lkey)
        if lb is None:
            lb = _new_bucket(lkey, lkey, lname, "", cat_m)
            law_agg[lkey] = lb
        _update(lb)

        # 조문 단위 집계
        if akey and art:
            ab = art_agg.get(akey)
            if ab is None:
                ab = _new_bucket(akey, lkey, lname, art, cat_m)
                art_agg[akey] = ab
            _update(ab)

    con.close()

    def _score_bucket(b: dict[str, Any]) -> dict[str, Any]:
        ep = len(b["expc_primary"])
        es = len(b["expc_secondary"])
        cp = len(b["cgm_primary"])
        cs = len(b["cgm_secondary"])
        expc_tot = ep + es
        cgm_tot = cp + cs
        total = expc_tot + cgm_tot
        primary_tot = ep + cp

        expc_ratio = expc_tot / max(1, total)
        dated_cnt = len(b["dated_docs"])
        recent_cnt = len(b["recent_docs"])
        recent_ratio = recent_cnt / max(1, dated_cnt) if dated_cnt > 0 else 0.0
        cross_interp_orgs = len(b["interp_orgs"])
        cross_inquiry_orgs = len(b["inquiry_orgs"])
        cross_diversity = cross_interp_orgs + min(cross_inquiry_orgs, 10) * 0.3

        weighted_vol = ep * 2.2 + es * 0.8 + cp * 1.0 + cs * 0.35
        confusion_score = round(
            weighted_vol
            * (1.0 + 0.12 * min(cross_diversity, 8.0) + 0.25 * recent_ratio + 0.35 * expc_ratio),
            2,
        )

        # 대표 유권해석 사례 3건(EXPC 우선 -> 주 인용 -> 최신)
        seen_dk: set[str] = set()
        samples: list[dict[str, str]] = []
        for _rk, _ip, _dt, dk in sorted(b["sample_docs"], key=lambda x: (-x[0], -x[1], x[2]), reverse=False):
            pass
        sorted_samples = sorted(b["sample_docs"], key=lambda x: (-x[0], -x[1], -(int(x[2][:4]) if x[2][:4].isdigit() else 0), x[3]))
        for _rk, _ip, dt, dk in sorted_samples:
            if dk in seen_dk:
                continue
            seen_dk.add(dk)
            dinfo = docs[dk]
            samples.append({
                "doc_key": dk,
                "authority_tier": dinfo[1],
                "case_no": dinfo[6],
                "interp_org": dinfo[4],
                "interp_date": dt,
                "title": ei.sanitize_public_text(ei._clean_text(dinfo[7], 110)),
            })
            if len(samples) >= 3:
                break

        analog_cnt = len(b["analog_docs"])
        papn_cnt = len(b["papn_docs"])
        top_orgs = [org for org, _ in b["interp_orgs"].most_common(4)]
        top_issues = [iss for iss, _ in b["issues"].most_common(3)]
        top_analogs = [an for an, _ in b["analogs"].most_common(3)]

        return {
            "node_key": b["key"],
            "law_key": b["law_key"],
            "law_name": b["law_name"],
            "article": b["article"],
            "label": f"{b['law_name']} {b['article']}".strip(),
            "catalog_matched": b["catalog_matched"],
            "total_interps": total,
            "primary_interps": primary_tot,
            "expc_count": expc_tot,
            "expc_primary": ep,
            "cgm_count": cgm_tot,
            "cgm_primary": cp,
            "expc_escalation_ratio": round(expc_ratio, 4),
            "interp_org_count": cross_interp_orgs,
            "inquiry_org_count": cross_inquiry_orgs,
            "top_interp_orgs": top_orgs,
            "recent_count": recent_cnt,
            "recent_ratio": round(recent_ratio, 4),
            "confusion_score": confusion_score,
            "analog_reg_count": analog_cnt,
            "analog_reg_ratio": round(analog_cnt / max(1, total), 4),
            "analog_reg_types": top_analogs,
            "papn_signal_count": papn_cnt,
            "papn_signal_ratio": round(papn_cnt / max(1, total), 4),
            "top_issues": top_issues,
            "sample_cases": samples,
        }

    scored_articles = [_score_bucket(b) for b in art_agg.values() if (len(b["expc_primary"]) + len(b["cgm_primary"]) + len(b["expc_secondary"]) + len(b["cgm_secondary"])) >= 2]
    scored_articles.sort(key=lambda x: (-x["confusion_score"], -x["total_interps"], x["node_key"]))

    scored_laws = [_score_bucket(b) for b in law_agg.values()]
    scored_laws.sort(key=lambda x: (-x["confusion_score"], -x["total_interps"], x["node_key"]))

    # 아날로그 규제 정비 우선 타깃(해석 혼선 >= 10건 & 아날로그 규제 신호 >= 4건 & 비율 >= 15%)
    analog_targets = [
        {
            **a,
            "analog_priority_score": round(a["analog_reg_count"] * (1.0 + a["expc_escalation_ratio"] + 0.5 * a["analog_reg_ratio"]), 2),
        }
        for a in scored_articles
        if a["total_interps"] >= 10 and a["analog_reg_count"] >= 4 and a["analog_reg_ratio"] >= 0.15
    ]
    analog_targets.sort(key=lambda x: (-x["analog_priority_score"], -x["analog_reg_count"], x["node_key"]))

    # 절차내비(PAPN) 우선 타깃(신청·허가·신고·기한·요건 신호 >= 60% & 주 인용 >= 15건)
    papn_targets = [
        {
            **a,
            "papn_priority_score": round(a["confusion_score"] * a["papn_signal_ratio"], 2),
        }
        for a in scored_articles
        if a["primary_interps"] >= 15 and a["papn_signal_ratio"] >= 0.55 and a["catalog_matched"]
    ]
    papn_targets.sort(key=lambda x: (-x["papn_priority_score"], -x["confusion_score"], x["node_key"]))

    # 부처별 혼선 분포
    agency_summary: list[dict[str, Any]] = []
    for ag, tot in agency_totals.most_common():
        top_l = [{"law_name": ln, "primary_count": c} for ln, c in agency_law_counts[ag].most_common(3)]
        agency_summary.append({
            "agency": ag,
            "total_interps": tot,
            "expc_count": agency_expc[ag],
            "analog_signal_count": agency_analog[ag],
            "analog_signal_ratio": round(agency_analog[ag] / max(1, tot), 4),
            "top_statutes": top_l,
        })

    report: dict[str, Any] = {
        "generated_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "disclaimer": DISCLAIMER,
        "scoring_formula": (
            "confusion_score = (expc_primary*2.2 + expc_secondary*0.8 + cgm_primary*1.0 + cgm_secondary*0.35) "
            "* (1 + 0.12*min(cross_org_diversity, 8) + 0.25*recent_ratio_2024plus + 0.35*expc_escalation_ratio)"
        ),
        "overview": {
            "total_documents": len(docs),
            "unique_article_nodes_analyzed": len(art_agg),
            "unique_law_nodes_analyzed": len(law_agg),
            "articles_with_10plus_interps": sum(1 for a in scored_articles if a["total_interps"] >= 10),
            "articles_with_50plus_interps": sum(1 for a in scored_articles if a["total_interps"] >= 50),
            "articles_with_100plus_interps": sum(1 for a in scored_articles if a["total_interps"] >= 100),
            "analog_target_candidates": len(analog_targets),
            "papn_target_candidates": len(papn_targets),
        },
        "top_article_god_nodes": scored_articles[:top_articles],
        "top_law_god_nodes": scored_laws[:top_laws],
        "analog_reg_priority_targets": analog_targets[:top_analog],
        "papn_priority_targets": papn_targets[:top_papn],
        "agency_distribution": agency_summary[:25],
    }

    if out_json:
        jp = Path(out_json)
        jp.parent.mkdir(parents=True, exist_ok=True)
        jp.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    if out_md:
        mp = Path(out_md)
        mp.parent.mkdir(parents=True, exist_ok=True)
        mp.write_text(_render_god_nodes_markdown(report), encoding="utf-8")

    return report


def _render_god_nodes_markdown(report: dict[str, Any]) -> str:
    ov = report["overview"]
    lines: list[str] = [
        "# 해석 God Nodes(현장 혼선 조문) 분석 리포트",
        "",
        f"- 생성일시: {report['generated_at']}",
        f"- 성격: {DISCLAIMER}.",
        f"- 분석 모수: 공식 유권해석 **{ov['total_documents']:,}건** (법제처 법령해석례 + 중앙부처 37개 1차 해석) · 연결 조문 **{ov['unique_article_nodes_analyzed']:,}개** · 연결 법령 **{ov['unique_law_nodes_analyzed']:,}개**.",
        f"- 혼선 집중도 요약: 유권해석 10건 이상 조문 **{ov['articles_with_10plus_interps']:,}개**, 50건 이상 **{ov['articles_with_50plus_interps']:,}개**, 100건 이상 **{ov['articles_with_100plus_interps']:,}개**.",
        f"- 산식: `{report['scoring_formula']}`",
        "",
        "---",
        "",
        "## 1. 현장 혼선 조문(Article God Nodes) 상위 20개",
        "",
        "| 순위 | 조문 (`node_key`) | 총 해석(주 인용) | 법제처(`EXPC`) | 부처(`CGM`) | 법제처 승격률 | 교차기관 | 최근(24~26) | 혼선점수 | 주요 쟁점 |",
        "|---:|---|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    for idx, a in enumerate(report["top_article_god_nodes"][:20], 1):
        iss = ", ".join(a["top_issues"][:2]) or "-"
        lines.append(
            f"| {idx} | **{a['label']}** (`{a['node_key']}`) | {a['total_interps']} ({a['primary_interps']}) | "
            f"{a['expc_count']} | {a['cgm_count']} | {a['expc_escalation_ratio']*100:.1f}% | "
            f"{a['interp_org_count']}기관 | {a['recent_ratio']*100:.0f}% | **{a['confusion_score']:.1f}** | {iss} |"
        )

    lines.extend([
        "",
        "### 상위 10개 현장 혼선 조문 대표 쟁점 사례",
        "",
    ])
    for idx, a in enumerate(report["top_article_god_nodes"][:10], 1):
        orgs_str = ", ".join(a["top_interp_orgs"][:3])
        lines.append(
            f"- **{idx}. {a['label']}** (`{a['node_key']}`) — 총 {a['total_interps']}건 (법제처 {a['expc_count']}건 · 부처 {a['cgm_count']}건, 주요 기관: {orgs_str})"
        )
        for sc in a["sample_cases"][:2]:
            cno = f" [{sc['case_no']}]" if sc["case_no"] else ""
            lines.append(f"  - `{sc['doc_key']}`{cno} ({sc['interp_org']}, {sc['interp_date'] or '-'}): {sc['title']}")

    lines.extend([
        "",
        "---",
        "",
        "## 2. 현장 혼선 법령(Statute God Nodes) 상위 15개",
        "",
        "| 순위 | 법령명 (`law_key`) | 총 해석 | 법제처(`EXPC`) | 부처(`CGM`) | 법제처 승격률 | 혼선점수 | 주요 해석기관 |",
        "|---:|---|---:|---:|---:|---:|---:|---|",
    ])
    for idx, l in enumerate(report["top_law_god_nodes"][:15], 1):
        orgs = ", ".join(l["top_interp_orgs"][:3])
        lines.append(
            f"| {idx} | **{l['law_name']}** (`{l['law_key']}`) | {l['total_interps']} | "
            f"{l['expc_count']} | {l['cgm_count']} | {l['expc_escalation_ratio']*100:.1f}% | "
            f"**{l['confusion_score']:.1f}** | {orgs} |"
        )

    lines.extend([
        "",
        "---",
        "",
        "## 3. 아날로그 규제 정비 우선 타깃 Top 15 조문",
        "",
        "> 해석 혼선이 10건 이상 누적되면서 서면·날인·게시·대면·현장검사·인력상주 등 아날로그 규제 신호가 집중된 조문입니다 (`analog_reg_ai_replace` 우선 정비 후보).",
        "",
        "| 순위 | 조문 (`node_key`) | 총 해석 | 아날로그 신호 건수(비율) | 법제처(`EXPC`) | 대표 아날로그 유형 | 주요 해석기관 |",
        "|---:|---|---:|---:|---:|---|---|",
    ])
    for idx, a in enumerate(report["analog_reg_priority_targets"][:15], 1):
        atypes = ", ".join(a["analog_reg_types"][:2]) or "-"
        orgs = ", ".join(a["top_interp_orgs"][:2])
        lines.append(
            f"| {idx} | **{a['label']}** (`{a['node_key']}`) | {a['total_interps']} | "
            f"{a['analog_reg_count']} ({a['analog_reg_ratio']*100:.1f}%) | {a['expc_count']} | {atypes} | {orgs} |"
        )

    lines.extend([
        "",
        "---",
        "",
        "## 4. 절차내비(PAPN) 우선 타깃 Top 15 조문",
        "",
        "> 공식 법령 카탈로그(`LAW:<id>`)에 확정 연결되고 신청·허가·신고·기한·요건 쟁점 비율이 높은 핵심 혼선 조문입니다 (절차내비 판정 모듈·골드 규칙책 우선 반영 대상).",
        "",
        "| 순위 | 조문 (`node_key`) | 주 인용 / 총 해석 | PAPN 신호율 | 법제처(`EXPC`) | 우선 점수 | 주요 쟁점 |",
        "|---:|---|---:|---:|---:|---:|---|",
    ])
    for idx, a in enumerate(report["papn_priority_targets"][:15], 1):
        iss = ", ".join(a["top_issues"][:2])
        lines.append(
            f"| {idx} | **{a['label']}** (`{a['node_key']}`) | {a['primary_interps']} / {a['total_interps']} | "
            f"{a['papn_signal_ratio']*100:.1f}% | {a['expc_count']} | **{a['papn_priority_score']:.1f}** | {iss} |"
        )

    lines.extend([
        "",
        "---",
        "",
        "## 5. 부처별 해석 분포 (상위 15개 기관)",
        "",
        "| 해석기관 | 총 해석 | 아날로그 신호 건수(비율) | 최다 혼선 법령 Top 3 |",
        "|---|---:|---:|---|",
    ])
    for ag in report["agency_distribution"][:15]:
        top_s = ", ".join(f"{x['law_name']}({x['primary_count']})" for x in ag["top_statutes"]) or "-"
        lines.append(
            f"| {ag['agency']} | {ag['total_interps']:,} | "
            f"{ag['analog_signal_count']:,} ({ag['analog_signal_ratio']*100:.1f}%) | {top_s} |"
        )

    lines.append("")
    return "\n".join(lines)


def main() -> None:
    cg.use_utf8_stdio()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_an = sub.add_parser("analyze", help="expc_index.db에서 해석 God Nodes 및 우선 타깃 리포트 생성")
    p_an.add_argument("--db", required=True, help="expc_index.db 경로")
    p_an.add_argument("--top-articles", type=int, default=30)
    p_an.add_argument("--top-laws", type=int, default=20)
    p_an.add_argument("--top-analog", type=int, default=20)
    p_an.add_argument("--top-papn", type=int, default=20)
    p_an.add_argument("--recent-since", type=int, default=2024)
    p_an.add_argument("--out-json", default=None)
    p_an.add_argument("--out-md", default=None)

    a = ap.parse_args()
    if a.cmd == "analyze":
        rep = analyze_god_nodes(
            a.db,
            top_articles=a.top_articles,
            top_laws=a.top_laws,
            top_analog=a.top_analog,
            top_papn=a.top_papn,
            recent_since_year=a.recent_since,
            out_json=a.out_json,
            out_md=a.out_md,
        )
        print(json.dumps({
            "overview": rep["overview"],
            "top_10_articles": [
                {
                    "rank": i,
                    "label": x["label"],
                    "node_key": x["node_key"],
                    "total": x["total_interps"],
                    "expc": x["expc_count"],
                    "cgm": x["cgm_count"],
                    "score": x["confusion_score"],
                }
                for i, x in enumerate(rep["top_article_god_nodes"][:10], 1)
            ],
            "disclaimer": DISCLAIMER,
        }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
