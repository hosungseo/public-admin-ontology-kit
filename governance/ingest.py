#!/usr/bin/env python3
"""루트 태깅·감사 파이프라인(tag/schematag.py, audit/yesno.py, data/confirmed/) → governance 변환 브리지.

기존 키트의 조문 입력(rows.jsonl)과 추출·감사 결과(results.jsonl / final_results.jsonl),
또는 저장소 확정 데이터(data/confirmed/*.jsonl)를 governance 표준 원장(ledger.jsonl,
tags.jsonl, checks.jsonl, audit_summary.json, view.jsonl)으로 일괄 변환한다(P0-5, P1-11).

외부 패키지 의존성 없이 Python 3.11+ 표준 라이브러리만 사용한다.
서호성 개인 실험 도구 · 행정안전부 공식 서비스 아님.

실행:
  python3 -m governance.ingest schematag --rows examples/restaurant_full_rows.jsonl \
      --results runs/apply_duty/final_results.jsonl --category apply_duty --out-dir build_gov --run-status
  python3 -m governance.ingest confirmed --confirmed-dir data/confirmed --out-dir build_confirmed --run-status
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Iterable

try:
    from . import certify, citation_guard as cg
except ImportError:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import certify  # type: ignore[no-redef]
    import citation_guard as cg  # type: ignore[no-redef]

APPLY_DUTY_KIND_CODE: dict[str, str] = {
    "신고(의무)": "신고의무",
    "신청(의무)": "신청의무",
    "신청(임의)": "신청임의",
    "제출·보고": "제출보고",
    "통지": "통지",
    "납부·반납": "납부반납",
    "기타": "기타",
}

DELEGATION_TO_CODE: dict[str, str] = {
    "대통령령": "대통령령",
    "총리령·부령": "총리령부령",
    "총리령": "총리령",
    "부령": "부령",
    "조례": "조례",
    "규칙": "규칙",
    "규칙(지자체·기관)": "규칙",
    "고시·훈령": "고시훈령",
    "행정규칙": "행정규칙",
    "행정규칙(고시·훈령·예규)": "행정규칙",
    "고시": "행정규칙",
    "훈령": "행정규칙",
    "예규": "행정규칙",
    "기타": "기타",
}

PENALTY_SANCTION_CODE: dict[str, str] = {
    "징역·금고": "징역금고",
    "벌금": "벌금",
    "형벌(징역·금고·벌금·구류·과료)": "형벌",
    "과태료": "과태료",
    "과징금": "과징금",
    "과징금·이행강제금": "과징금",
    "영업정지·취소": "영업정지취소",
    "행정처분(취소·정지·폐쇄·명령)": "행정처분",
    "시정명령": "시정명령",
    "기타": "기타",
}

_INTERNAL_ITEM_KEYS = frozenset({
    "q",
    "cite",
    "item_grade",
    "yesno",
    "audit",
    "_jev",
    "_flags",
})

_NON_CODE_RE = re.compile(r"[^가-힣A-Za-z0-9]+")


def _clean_code_token(val: Any, default: str = "기타") -> str:
    s = _NON_CODE_RE.sub("", str(val or "").strip())
    return s[:16] if s else default


def compute_slot_key(category: str, fields: dict[str, Any] | None, slot_idx: int) -> str:
    """Key Schema v1.0 및 스키마 JSON(slot_key) 메타데이터 기반으로 결정적 slot_key를 발급한다."""
    f = fields or {}
    if category.startswith("g24."):
        return "_"
    if category == "apply_duty":
        code = APPLY_DUTY_KIND_CODE.get(str(f.get("kind") or "").strip(), "기타")
        return f"S{slot_idx}.{code}"
    if category == "delegation":
        code = DELEGATION_TO_CODE.get(str(f.get("to_norm") or "").strip(), "기타")
        return f"S{slot_idx}.{code}"
    if category == "penalty":
        raw_p = str(f.get("penalty_type") or f.get("sanction") or f.get("kind") or "").strip()
        code = PENALTY_SANCTION_CODE.get(raw_p, _clean_code_token(raw_p, "기타"))
        return f"S{slot_idx}.{code}"

    spec = cg.get_schema_spec(category)
    if spec and isinstance(spec.get("slot_key"), dict):
        sk_cfg = spec["slot_key"]
        mode = sk_cfg.get("mode")
        if mode == "singleton":
            return "_"
        fname = str(sk_cfg.get("field") or "")
        cmap = sk_cfg.get("code_map") if isinstance(sk_cfg.get("code_map"), dict) else {}
        raw_v = str(f.get(fname) or "").strip()
        code = str(cmap.get(raw_v) or _clean_code_token(raw_v, "기타"))
        return f"S{slot_idx}.{code}"

    if spec:
        raw_fields = spec.get("fields") or []
        if isinstance(raw_fields, dict):
            for fname, fdef in raw_fields.items():
                if isinstance(fdef, dict) and (fdef.get("type") == "enum" or isinstance(fdef.get("enum"), list)):
                    if f.get(fname):
                        return f"S{slot_idx}.{_clean_code_token(f[fname])}"
        elif isinstance(raw_fields, list):
            for fdef in raw_fields:
                if isinstance(fdef, dict) and (fdef.get("type") == "enum" or isinstance(fdef.get("enum"), list)):
                    fname = str(fdef.get("name") or "")
                    if fname and f.get(fname):
                        return f"S{slot_idx}.{_clean_code_token(f[fname])}"

    for cand_key in ("kind", "doc", "obligation", "to_norm", "axis", "v"):
        if f.get(cand_key):
            return f"S{slot_idx}.{_clean_code_token(f[cand_key])}"
    return f"S{slot_idx}"


def _best_unit_for_quote(units: list[dict[str, Any]], quote: Any) -> dict[str, Any] | None:
    if not units:
        return None
    spans = cg.split_spans(quote)
    if not spans:
        return units[0]

    exact_matches: list[tuple[int, int, dict[str, Any]]] = []
    partial_matches: list[tuple[int, int, int, dict[str, Any]]] = []
    for idx, u in enumerate(units):
        utext = str(u.get("text") or "")
        ok, miss = cg.spans_in_text(spans, utext)
        depth = str(u.get("unit_key") or "").count("/")
        if ok:
            # 가장 구체적인 항·호·목(깊이 우선, 짧은 단위 텍스트 우선) 선택
            exact_matches.append((-depth, len(utext), u))
        else:
            hits = len(spans) - len(miss)
            if hits > 0:
                partial_matches.append((-hits, -depth, idx, u))

    if exact_matches:
        exact_matches.sort(key=lambda x: (x[0], x[1]))
        return exact_matches[0][2]
    if partial_matches:
        partial_matches.sort(key=lambda x: (x[0], x[1], x[2]))
        return partial_matches[0][3]
    return units[0]


def ingest_schematag(
    rows_path: str | Path,
    results_path: str | Path,
    out_dir: str | Path,
    *,
    category: str = "apply_duty",
    audit_summary_in: str | Path | None = None,
    run_status: bool = False,
) -> dict[str, Any]:
    """schematag.py 입력(rows.jsonl)과 출력(results.jsonl / final_results.jsonl)을 governance 포맷으로 변환한다."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)

    raw_rows = cg.load_jsonl(rows_path)
    ledger_rows = cg.build_ledger(raw_rows)
    ledger_path = cg.atomic_write_jsonl(out / "ledger.jsonl", ledger_rows)

    units_by_row_id: dict[str, list[dict[str, Any]]] = defaultdict(list)
    units_by_doc_art: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for u in ledger_rows:
        srid = str(u.get("source_row_id") or "")
        if srid:
            units_by_row_id[srid].append(u)
        units_by_doc_art[(str(u.get("doc") or ""), str(u.get("article") or ""))].append(u)

    led = cg.EvidenceLedger(ledger_rows, build_gram_index=False)
    slot_counters: Counter[tuple[str, str]] = Counter()
    # Items already numbered per (category, id), so an id split over several result lines keeps counting.
    item_offsets: Counter[tuple[str, str]] = Counter()
    tags_out: list[dict[str, Any]] = []
    total_result_rows = 0
    item_grade_counts: Counter[str] = Counter()
    wrong_items = 0
    audited = False

    for res in cg.iter_jsonl(results_path):
        total_result_rows += 1
        rid = str(res.get("id") or "").strip()
        row_grade = str(res.get("grade") or "candidate").strip()
        row_cat = str(res.get("category") or res.get("schema") or category).strip()
        if row_grade in ("rejected", "empty"):
            continue
        items = res.get("items") or []
        if not isinstance(items, list) or not items:
            continue

        cand_units = units_by_row_id.get(rid, [])
        if not cand_units and rid:
            m_sid = cg._SCHEMATAG_ID_RE.match(rid)
            if m_sid:
                art_c = (m_sid.group(3) or "").strip()
                if art_c and not art_c.startswith("제"):
                    art_c = f"제{art_c}"
                cand_units = units_by_doc_art.get((f"{m_sid.group(1)}:{m_sid.group(2)}", art_c), [])

        first_no = item_offsets[(row_cat, rid)] + 1
        item_offsets[(row_cat, rid)] += len(items)
        for item_no, it in enumerate(items, first_no):
            if not isinstance(it, dict):
                continue
            item_grade = str(it.get("item_grade") or row_grade)
            item_grade_counts[item_grade] += 1
            if item_grade == "rejected":
                continue

            quote = it.get("q") if it.get("q") is not None else (it.get("cite") or "")
            clean_fields = {k: v for k, v in it.items() if k not in _INTERNAL_ITEM_KEYS}
            matched_unit = _best_unit_for_quote(cand_units, quote)
            uk = matched_unit["unit_key"] if matched_unit else rid
            hk = matched_unit.get("human_key") if matched_unit else None

            slot_counters[(row_cat, uk)] += 1
            skey = compute_slot_key(row_cat, clean_fields, slot_counters[(row_cat, uk)])
            ident = f"{row_cat}::{uk}::{skey}"
            tid = f"{row_cat}#{rid}#{item_no}" if rid else f"{row_cat}#{len(tags_out) + 1}"

            audited = audited or bool(it.get("audit") or it.get("yesno"))
            is_audit_wrong = it.get("audit") == "wrong" or str(it.get("yesno") or "").startswith("no:")
            if is_audit_wrong:
                wrong_items += 1
                val_st = "wrong"
                cite_st = "insufficient"
            elif item_grade == "adopted":
                fm = cg.field_support(row_cat, clean_fields, quote)
                spans_ok = bool(matched_unit and cg.spans_in_text(quote, str(matched_unit.get("text") or ""))[0])
                val_st = "ok"
                cite_st = "sufficient" if (spans_ok and not fm) else "insufficient"
            else:
                val_st = "pending"
                cite_st = "pending"

            src_label = ""
            if matched_unit:
                src_label = f"{matched_unit.get('law_name') or matched_unit.get('doc')} {matched_unit.get('article') or ''} {matched_unit.get('unit') or ''}".strip()

            tag_rec: dict[str, Any] = {
                "tag_id": tid,
                "identity": ident,
                "semantic_key": skey,
                "category": row_cat,
                "unit_key": uk,
                "fields": clean_fields,
                "cite": quote if isinstance(quote, str) else cg.join_spans(quote),
                "source": src_label or rid,
                "value": val_st,
                "cite_check": cite_st,
            }
            if hk:
                tag_rec["human_key"] = hk
            tags_out.append(tag_rec)

    tags_path = cg.atomic_write_jsonl(out / "tags.jsonl", tags_out)
    checks_out = cg.check_records(led, tags_out, check_fields=True)
    checks_path = cg.atomic_write_jsonl(out / "checks.jsonl", checks_out)

    total_eval_items = max(1, sum(item_grade_counts.values()))
    # No audit was run unless the results or a summary say so; null means "not measured", not "no errors".
    harmful_rate: float | None = None
    wrong_rate = round(wrong_items / total_eval_items, 4) if audited else None
    if audit_summary_in:
        in_p = Path(audit_summary_in)
        if in_p.exists():
            raw_sum = json.loads(in_p.read_text(encoding="utf-8"))
            # A null rate means "not measured": it neither becomes 0 nor erases a rate counted from the results.
            if raw_sum.get("harmful_rate") is not None:
                harmful_rate = float(raw_sum["harmful_rate"])
            if raw_sum.get("wrong_rate") is not None:
                wrong_rate = float(raw_sum["wrong_rate"])
            elif raw_sum.get("asked_items"):
                asked = max(1, int(raw_sum["asked_items"]))
                w_cnt = int(raw_sum.get("audit_wrong_items") or 0) + int(raw_sum.get("demoted_items") or 0)
                wrong_rate = round(w_cnt / asked, 4)

    audit_summary = {
        "category": category,
        "total_rows": total_result_rows,
        "ledger_units": len(ledger_rows),
        "tags_emitted": len(tags_out),
        "item_grades": dict(item_grade_counts),
        "mech_fail": sum(c.get("mech") == "fail" for c in checks_out),
        "audit_status": {0: "not_measured", 1: "partial", 2: "measured"}[
            (harmful_rate is not None) + (wrong_rate is not None)],
        "harmful_rate": harmful_rate,
        "wrong_rate": wrong_rate,
    }
    cg.atomic_write_text(
        out / "audit_summary.json",
        json.dumps(audit_summary, ensure_ascii=False, indent=2) + "\n",
    )

    if run_status:
        cert_path = out / "certifications.jsonl"
        if not cert_path.exists():
            cg.atomic_write_jsonl(cert_path, [])
        view_rows = certify.compute_status(
            cert_path=cert_path,
            ledger_path=ledger_path,
            tags_path=tags_path,
            checks_path=checks_path,
            out_path=out / "view.jsonl",
        )
        audit_summary["view_rows"] = len(view_rows)

    return audit_summary


def convert_confirmed_rows(
    confirmed_rows: Iterable[dict[str, Any]],
    *,
    existing_unit_keys: set[str] | None = None,
    eid_offset: int = 100000,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """data/confirmed/*.jsonl 확정 레코드를 (view_rows, extra_ledger_rows)로 변환한다(P0-5.3)."""
    known_uk = set(existing_unit_keys or ())
    view_rows: list[dict[str, Any]] = []
    extra_ledger: list[dict[str, Any]] = []
    slot_counters: Counter[tuple[str, str]] = Counter()
    next_eid = eid_offset

    for r in confirmed_rows:
        if not isinstance(r, dict):
            continue
        rid = str(r.get("id") or "").strip()
        task = str(r.get("task") or "").strip()
        src = r.get("src") if isinstance(r.get("src"), dict) else {}
        q = str(r.get("q") or "").strip()
        grade = str(r.get("grade") or "").strip()
        is_reviewed = bool(r.get("reviewed"))

        if task == "gov24_services" or str(src.get("kind") or "") == "gov24" or rid.startswith("G24:"):
            sid = str(src.get("service_id") or r.get("subject_id") or "").strip()
            if not sid:
                continue
            sname = str(r.get("subject_name") or sid).strip()
            field_name = str(r.get("field") or "cond.income.unit").strip()
            cat = field_name if field_name.startswith("g24.") else f"g24.{field_name}"
            uk = f"G24:{sid}/card"
            hk = f"G24:{cg.slug(sname)}/card"
            val = r.get("value")
            fields = dict(val) if isinstance(val, dict) else {"value": val, "service_name": sname}
            doc = f"G24:{sid}"
            law_name = sname
            law_level = "정부24"
            art = "card"
            unit_lbl = "card"
            eff = cg.fmt_date(src.get("snapshot") or r.get("as_of"))
            url = str(src.get("url") or "")
            kind_led = "gov24_service"
            src_type = "G24"
            doc_id = sid
        else:
            law_id = str(src.get("law_id") or "").strip()
            law_name = str(src.get("law") or r.get("subject_name") or "").strip()
            art = str(src.get("art") or "").strip()
            if not law_id and r.get("subject_id"):
                m_sid = cg._SCHEMATAG_ID_RE.match(str(r["subject_id"]))
                if m_sid:
                    law_id = m_sid.group(2)
                    art = art or (m_sid.group(3) or "")
            if art and not art.startswith("제"):
                art = f"제{art}"
            if not law_id and not law_name:
                continue
            cat = task or "shared_docs"
            src_type = "LAW"
            doc_id = law_id
            doc = f"LAW:{law_id}" if law_id else cg.slug(law_name)
            unit_lbl = "본문"
            uk = f"{doc}/{art}/본문" if art else f"{doc}/본문"
            hk = f"{cg.slug(law_name)}/{art}/본문" if (law_name and art) else uk
            val = r.get("value")
            fields = dict(val) if isinstance(val, dict) else {"value": val}
            law_level = "법령"
            eff = cg.fmt_date(src.get("effective") or r.get("as_of"))
            url = str(src.get("url") or "")
            kind_led = "law_article"

        eid_val: str | None = None
        if uk not in known_uk and q:
            next_eid += 1
            eid_val = f"ce{next_eid}"
            known_uk.add(uk)
            extra_ledger.append({
                "eid": eid_val,
                "kind": kind_led,
                "src_type": src_type,
                "doc_id": doc_id,
                "unit_key": uk,
                "human_key": hk,
                "doc": doc,
                "law_name": law_name,
                "law_level": law_level,
                "article": art,
                "title": law_name,
                "unit": unit_lbl,
                "effective": eff,
                "url": url,
                "retrieved": str(r.get("as_of") or eff),
                "via": str(src.get("provider") or "confirmed_repo_data"),
                "sha": cg.sha(q),
                "text": q,
            })

        slot_counters[(cat, uk)] += 1
        skey = compute_slot_key(cat, fields, slot_counters[(cat, uk)])
        ident = f"{cat}::{uk}::{skey}"
        state = "reviewed" if is_reviewed else ("checked" if grade in ("확정", "adopted") else "draft")
        view_rows.append({
            "tag_id": rid or ident,
            "identity": ident,
            "line": "CONFIRMED",
            "category": cat,
            "fields": fields,
            "cite": q,
            "source_cite": q,
            "agency_cite": "",
            "source": str(r.get("subject_name") or law_name),
            "value": "ok" if state in ("reviewed", "checked") else "pending",
            "cite_check": "sufficient" if state in ("reviewed", "checked") else "pending",
            "mech": "pass" if q else "warn",
            "eid": eid_val,
            "unit_key": uk,
            "human_key": hk,
            "state": state,
            "certified": state in certify.CERTIFIED,
            "rank": certify.RANK[state],
            "why": [f"저장소 확정 데이터({r.get('audit_gate') or grade or 'confirmed'})"],
            "cert": None,
        })

    return view_rows, extra_ledger


def ingest_confirmed_dir(
    confirmed_dir: str | Path,
    out_dir: str | Path,
    *,
    run_status: bool = True,
) -> dict[str, Any]:
    """data/confirmed 디렉토리의 확정 JSONL을 governance 빌드 디렉토리로 변환한다."""
    cdir = Path(confirmed_dir)
    if not cdir.is_dir():
        raise FileNotFoundError(f"확정 데이터 디렉토리를 찾을 수 없습니다: {cdir}")
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)

    raw_all: list[dict[str, Any]] = []
    for fp in sorted(cdir.glob("*.jsonl")):
        raw_all.extend(cg.load_jsonl(fp))

    view_rows, ledger_rows = convert_confirmed_rows(raw_all)
    tags_rows = [
        {
            "tag_id": r["tag_id"],
            "identity": r["identity"],
            "category": r["category"],
            "unit_key": r["unit_key"],
            "human_key": r.get("human_key"),
            "fields": r["fields"],
            "cite": r["cite"],
            "source": r["source"],
            "value": r["value"],
            "cite_check": r["cite_check"],
        }
        for r in view_rows
    ]
    cg.atomic_write_jsonl(out / "ledger.jsonl", ledger_rows)
    cg.atomic_write_jsonl(out / "tags.jsonl", tags_rows)
    cert_path = out / "certifications.jsonl"
    if not cert_path.exists():
        cg.atomic_write_jsonl(cert_path, [])

    summary = {
        "confirmed_rows": len(raw_all),
        "ledger_units": len(ledger_rows),
        "tags_emitted": len(tags_rows),
        "audit_status": "not_measured",  # the gate results of these rows are in data/confirmed/audit_gates.json
        "harmful_rate": None,
        "wrong_rate": None,
    }
    cg.atomic_write_text(out / "audit_summary.json", json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
    if run_status:
        computed = certify.compute_status(
            cert_path=cert_path,
            ledger_path=out / "ledger.jsonl",
            tags_path=out / "tags.jsonl",
            out_path=out / "view.jsonl",
        )
        summary["view_rows"] = len(computed)
    return summary


def main() -> None:
    cg.use_utf8_stdio()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_s = sub.add_parser("schematag", help="schematag.py 입출력(rows.jsonl + results.jsonl)을 governance 원장으로 변환")
    p_s.add_argument("--rows", required=True, help="schematag 입력 조문 JSONL")
    p_s.add_argument("--results", required=True, help="schematag results.jsonl 또는 yesno final_results.jsonl")
    p_s.add_argument("--category", default="apply_duty", help="스키마/카테고리 이름")
    p_s.add_argument("--audit-summary", default=None, help="yesno final_summary.json 경로(선택)")
    p_s.add_argument("--out-dir", required=True, help="출력 governance 빌드 디렉토리")
    p_s.add_argument("--run-status", action="store_true", help="certifications.jsonl 초기화 및 view.jsonl까지 즉시 계산")

    p_c = sub.add_parser("confirmed", help="data/confirmed/*.jsonl 확정 데이터를 governance 원장으로 변환")
    p_c.add_argument("--confirmed-dir", default="data/confirmed", help="확정 데이터 폴더 경로")
    p_c.add_argument("--out-dir", required=True, help="출력 governance 빌드 디렉토리")
    p_c.add_argument("--no-status", action="store_true", help="view.jsonl 생성을 건너뜀")

    a = ap.parse_args()
    try:
        if a.cmd == "schematag":
            res = ingest_schematag(
                rows_path=a.rows,
                results_path=a.results,
                out_dir=a.out_dir,
                category=a.category,
                audit_summary_in=a.audit_summary,
                run_status=a.run_status,
            )
            print(json.dumps(res, ensure_ascii=False))
            if res["mech_fail"]:
                print(f"주의: 원문 대조 실패 {res['mech_fail']}/{res['tags_emitted']}건. "
                      f"{Path(a.out_dir) / 'checks.jsonl'}의 issues를 확인하세요.", file=sys.stderr)
            if res["audit_status"] == "not_measured":
                print("참고: 감사를 하지 않아 오류율(harmful_rate·wrong_rate)은 미측정(null)입니다.", file=sys.stderr)
            elif res["audit_status"] == "partial":
                missing = "harmful_rate" if res["harmful_rate"] is None else "wrong_rate"
                print(f"참고: 오류율 가운데 {missing}는 재지 않아 미측정(null)입니다.", file=sys.stderr)
        elif a.cmd == "confirmed":
            res = ingest_confirmed_dir(
                confirmed_dir=a.confirmed_dir,
                out_dir=a.out_dir,
                run_status=not a.no_status,
            )
            print(json.dumps(res, ensure_ascii=False))
    except (ValueError, RuntimeError, FileNotFoundError) as exc:
        sys.exit(str(exc))


if __name__ == "__main__":
    main()
