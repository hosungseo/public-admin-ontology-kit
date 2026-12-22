"""사후 감사 통과 배치의 로컬 정본(canonical) 승격 도구.

서호성 개인 실험 도구 · 행정안전부 공식 서비스 아님.

`governance/ingest.py`가 만든 배치 빌드(tags/ledger/checks)를 감사 관문 기준으로 걸러
`certify.promote()`로 버전 폴더에 원자적으로 승격하고(ACTIVE 전환 + index.db 사전 빌드),
SQLite FTS5·경량 그래프 적재가 실제로 되는지 검증한다. 대용량 정본은 `runs/canonical/`(git 미추적)에 두고,
공개 저장소에는 경로·원천 위치 없이 건수·관문·해시만 담은 매니페스트를 남긴다.

배치 종류:
  tags  : 스키마 태그 배치. --filter all | mech_pass_cite_ok
          관문 통과 항목(mech=pass ∧ cite_missing=[])은 value=ok·cite_check=sufficient(→ checked)로,
          나머지는 pending(→ draft)으로 둔다.
  press : 보도자료 원문(PRESS). 비구속 context_only 격리를 유지한 채 기본 거버넌스 빌드에 press.jsonl로 붙여
          index.db의 press_docs/press_fts와 INFERRED 투영 엣지로만 적재한다(규범 판정·인증 대상 아님).
  interp: 공식 법령해석례(EXPC/CGM, 예: expc_holding_v20). 행정청 해석층(interp / 비규범 official_interpretation)
          격리를 유지한 채 기본 거버넌스 빌드의 규범 view.jsonl을 건드리지 않고 interp.jsonl로 붙여
          index.db의 expc_docs/expc_holdings/expc_fts/expc_links와 INTERPRETS_ARTICLE/HAS_INTERPRETATION
          양방향 주석 엣지로만 적재한다.

  python3 -m governance.canonical tags   --batch sanction_detail --src <build> --filter mech_pass_cite_ok \
      --audit-summary <json> --gate-id GATE3 --out-root runs/canonical --query '영업정지 감경'
  python3 -m governance.canonical press  --batch press_policy_meta --press-jsonl <pool> \
      --base data/governance --out-root runs/canonical --query '청년 지원'
  python3 -m governance.canonical interp --batch expc_holding_v20 --results-jsonl <passed.jsonl> \
      --rows-jsonl <rows.jsonl> --audit-summary <json> --gate-id GATE3-EXPC-V20 \
      --base data/governance --out-root runs/canonical --interp-query '보험급여 제한'
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import sqlite3
import tempfile
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

try:
    from . import certify
    from . import citation_guard as cg
    from . import expc_ingest
    from . import graph
    from . import ingest
    from . import press_ingest
    from . import serve
except ImportError:  # pragma: no cover
    import certify  # type: ignore[no-redef]
    import citation_guard as cg  # type: ignore[no-redef]
    import expc_ingest  # type: ignore[no-redef]
    import graph  # type: ignore[no-redef]
    import ingest  # type: ignore[no-redef]
    import press_ingest  # type: ignore[no-redef]
    import serve  # type: ignore[no-redef]

BASE_FILES = ("certifications.jsonl", "checks.jsonl", "ledger.jsonl", "inquiries.jsonl", "tags.jsonl", "view.jsonl")
FILTERS = ("all", "mech_pass_cite_ok")
_EXPC_SEC_RE = re.compile(r"(?:^|\n)\[(제목|질의요지|회답|이유)\]\s*")
_LEAD_AMEND_TAIL_RE = re.compile(
    r"^(\s*\d{4}\.\s*\d{1,2}\.\s*\d{1,2}\.?\s*>\s*[\r\n]+)(.+)$",
    re.DOTALL,
)
_RAW_AMEND_HEAD_RE = re.compile(
    r"<(?:개정|신설|전문개정|삭제|본조신설|타법개정|시행일|종전)[^>\n]*$"
)
_READY_MANIFEST_STATUSES = frozenset({"READY_FOR_CANONICAL", "READY_FOR_PROMOTION"})
_ROUND_KEY_RE = re.compile(r"^r(\d+)", re.IGNORECASE)


def _normalize_leading_amend_tail(quote: str, raw_article_text: str) -> tuple[str, bool]:
    """원문 DB에 실재하는 개정이력 태그(<개정 YYYY.MM.DD>)의 꼬리 파편만 안전하게 제거한다.

    불변식: 원문(raw_article_text)의 '<개정 ...' 직후에 quote 원문이 1글자 오차 없이 이어지고,
    제거 후 잔여 문장도 원문에서 100% 그대로 검증될 때만 정규화한다.
    """
    if not quote or not raw_article_text:
        return quote, False
    # 이미 strip_hist 적용 원문에 그대로 일치하면 손대지 않는다.
    if cg.spans_in_text(quote, raw_article_text)[0]:
        return quote, False
    m = _LEAD_AMEND_TAIL_RE.match(quote)
    if not m:
        return quote, False
    remainder = m.group(2).strip()
    if not remainder:
        return quote, False
    # 비정규화 원문에서 '<개정 ...' 바로 뒤에 quote 전체가 실재하는지 전수 확인
    verified_in_raw = False
    start = 0
    while True:
        idx = raw_article_text.find(quote, start)
        if idx < 0:
            break
        head_window = raw_article_text[max(0, idx - 80):idx]
        if _RAW_AMEND_HEAD_RE.search(head_window):
            verified_in_raw = True
            break
        start = idx + 1
    if not verified_in_raw:
        return quote, False
    if not cg.spans_in_text(remainder, raw_article_text)[0]:
        return quote, False
    return remainder, True


def _extract_manifest_audit(entry: dict[str, Any], *, manifest_status: str = "") -> dict[str, Any]:
    """manifest_ready(.json / _b6.json) 배치 항목에서 최신 비노출 교차감사·중재 결과 객체를 꺼낸다."""
    hist = entry.get("audit_history")
    last_round_key = ""
    raw_meta: dict[str, Any] | None = None
    if isinstance(hist, list) and hist:
        last = hist[-1]
        if isinstance(last, dict):
            raw_meta = dict(last)
    elif isinstance(hist, dict) and hist:
        round_keys = [
            (int(m.group(1)), str(k))
            for k in hist.keys()
            if (m := _ROUND_KEY_RE.match(str(k))) and isinstance(hist.get(k), dict)
        ]
        if round_keys:
            round_keys.sort(key=lambda pair: (pair[0], pair[1]))
            last_round_key = round_keys[-1][1]
            raw_meta = dict(hist[last_round_key])
    elif isinstance(entry.get("audit_result"), dict):
        raw_meta = dict(entry["audit_result"])
    if raw_meta is None:
        raise RuntimeError("매니페스트 항목에 audit_result/audit_history 감사 메타데이터가 없습니다.")

    if "sample_n" not in raw_meta and "n" in raw_meta:
        raw_meta["sample_n"] = raw_meta["n"]
    if "round" not in raw_meta and last_round_key:
        raw_meta["round"] = last_round_key
    if "true_H_wilson95" not in raw_meta and "wilson_95" in raw_meta:
        raw_meta["true_H_wilson95"] = raw_meta["wilson_95"]
    if "gate_pass_le_5pct" not in raw_meta and manifest_status in _READY_MANIFEST_STATUSES:
        raw_meta["gate_pass_le_5pct"] = float(raw_meta.get("true_H_rate", 1.0)) <= 0.05
    return raw_meta


def _normalize_manifest_entry(
    manifest: dict[str, Any],
    manifest_key: str,
) -> tuple[dict[str, Any], dict[str, Any], str, str]:
    """B-5(dict) 및 B-6(list) 매니페스트 형식을 공통 구조로 정규화하고 상태 관문을 검증한다."""
    batches = manifest.get("batches") if isinstance(manifest, dict) else None
    entry: dict[str, Any] | None = None
    if isinstance(batches, dict):
        cand = batches.get(manifest_key)
        entry = cand if isinstance(cand, dict) else None
    elif isinstance(batches, list):
        for cand in batches:
            if isinstance(cand, dict) and str(cand.get("batch") or "") == manifest_key:
                entry = cand
                break
    if entry is None:
        raise RuntimeError(f"매니페스트에 배치 키가 없습니다: {manifest_key}")

    status = str(entry.get("status") or "").strip()
    if status and status not in _READY_MANIFEST_STATUSES:
        raise RuntimeError(f"배치 {manifest_key}의 상태({status})가 정본 승격 가능 상태가 아닙니다.")

    stats_meta = dict(entry["stats"]) if isinstance(entry.get("stats"), dict) else {}
    if "sha256" not in stats_meta and entry.get("sha256"):
        stats_meta["sha256"] = entry["sha256"]
    if "bytes" not in stats_meta and entry.get("bytes") is not None:
        stats_meta["bytes"] = entry["bytes"]
    if "items" not in stats_meta and entry.get("clean_items") is not None:
        stats_meta["items"] = entry["clean_items"]
    if "spans_ok_rate" not in stats_meta and entry.get("spans_ok_pct") is not None:
        stats_meta["spans_ok_rate"] = float(entry["spans_ok_pct"]) / 100.0
    if entry.get("field_support_ok_pct") is not None and float(entry["field_support_ok_pct"]) < 100.0:
        raise RuntimeError(
            f"배치 {manifest_key}의 field_support_ok_pct({entry['field_support_ok_pct']})가 100%가 아닙니다."
        )
    clean_name = str(entry.get("clean_file") or entry.get("frozen_file") or "").strip()
    return entry, stats_meta, clean_name, status


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _gate_ok(chk: dict[str, Any] | None) -> bool:
    return bool(chk) and chk.get("mech") == "pass" and not chk.get("cite_missing")


def build_tag_batch(
    src_dir: str | Path,
    build_dir: str | Path,
    *,
    filter_mode: str = "all",
    gate_id: str = "",
    audit_summary: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """배치 빌드를 관문 기준으로 걸러 승격용 빌드 폴더를 만든다."""
    if filter_mode not in FILTERS:
        raise ValueError(f"허용되지 않는 filter: {filter_mode}")
    src, build = Path(src_dir), Path(build_dir)
    build.mkdir(parents=True, exist_ok=True)
    checks: dict[tuple[str, str], dict[str, Any]] = {}
    for c in cg.iter_jsonl(src / "checks.jsonl"):
        ckey = (str(c.get("category") or ""), str(c.get("tag_id") or ""))
        if ckey in checks:
            raise RuntimeError(f"대조 결과(checks)의 tag_id 중복이 있어 승격하지 않습니다: {ckey[0]} · {ckey[1]}")
        checks[ckey] = c

    kept_tags: list[dict[str, Any]] = []
    kept_checks: list[dict[str, Any]] = []
    stats: Counter[str] = Counter()
    seen_ident: set[str] = set()
    seen_tag_keys: set[tuple[str, str]] = set()
    for t in cg.iter_jsonl(src / "tags.jsonl"):
        stats["src_tags"] += 1
        cat_s = str(t.get("category") or "").strip().lower()
        if (
            cg.is_official_interp_row(t)
            or cg.is_official_interp_key(t.get("unit_key"))
            or cg.is_official_interp_key(t.get("identity"))
            or cat_s.startswith("expc_holding")
        ):
            raise RuntimeError(
                f"공식 법령해석례(EXPC/CGM · {t.get('category') or t.get('unit_key')})는 규범층(tags/view)이 아니라 "
                f"'interp' 승격 경로로만 승격해야 합니다."
            )
        tkey = (str(t.get("category") or ""), str(t.get("tag_id") or ""))
        if tkey in seen_tag_keys:
            raise RuntimeError(f"태그(tags)의 tag_id 중복이 있어 승격하지 않습니다: {tkey[0]} · {tkey[1]}")
        seen_tag_keys.add(tkey)
        chk = checks.get(tkey)
        ok = _gate_ok(chk)
        if filter_mode == "mech_pass_cite_ok" and not ok:
            stats["filtered_out"] += 1
            continue
        ident = str(t.get("identity") or "")
        if ident in seen_ident:
            raise RuntimeError(f"identity 중복: {ident}")
        seen_ident.add(ident)
        t = dict(t)
        if ok:
            t["value"], t["cite_check"] = "ok", "sufficient"
            if gate_id:
                t["audit_gate"] = gate_id
            stats["gate_pass"] += 1
        else:
            t["value"], t["cite_check"] = "pending", "pending"
            stats["gate_hold"] += 1
        kept_tags.append(t)
        if chk is not None:
            kept_checks.append(chk)
    cg.atomic_write_jsonl(build / "tags.jsonl", kept_tags)
    cg.atomic_write_jsonl(build / "checks.jsonl", kept_checks)
    shutil.copyfile(src / "ledger.jsonl", build / "ledger.jsonl")
    (build / "certifications.jsonl").write_text("", encoding="utf-8")
    if audit_summary is not None:
        (build / "audit_summary.json").write_text(json.dumps(audit_summary, ensure_ascii=False, indent=2), encoding="utf-8")
    view = certify.compute_status(
        build / "certifications.jsonl", build / "ledger.jsonl", build / "tags.jsonl", build / "checks.jsonl",
        build / "view.jsonl",
    )
    stats_out = dict(stats)
    stats_out["tags"] = len(kept_tags)
    stats_out["view_states"] = dict(Counter(r["state"] for r in view))
    stats_out["mech"] = dict(Counter(str(r.get("mech")) for r in view))
    return stats_out


def _make_full_article_unit(raw_row: dict[str, Any], eid_num: int) -> dict[str, Any]:
    """복수 항·호·목에 걸친 인용구(q) 검증을 위해 조문 전체 단위를 보존한다.

    serve._build_fts_tables는 하위 분절 단위가 있으면 '조문전체' 행을 searchable_fts=0으로 두어
    FTS 중복 없이 ledger_docs 원문 대조만 가능하게 유지한다.
    """
    raw_id = str(raw_row.get("id") or "").strip()
    raw_id_parse = ("ORDIN:" + raw_id[len("ORDRULE:"):]) if raw_id.startswith("ORDRULE:") else raw_id
    m_sid = cg._SCHEMATAG_ID_RE.match(raw_id_parse) if raw_id_parse else None
    src_type = str(raw_row.get("src_type") or (m_sid.group(1) if m_sid else "LAW")).upper()
    doc_id = str(raw_row.get("doc_id") or raw_row.get("law_id") or raw_row.get("ordin_id") or (m_sid.group(2) if m_sid else "")).strip()
    art = cg.article_label(raw_row)
    if art == "조문미상" and m_sid and m_sid.group(3):
        art_raw = m_sid.group(3).strip()
        art = art_raw if art_raw.startswith("제") else f"제{art_raw}"
    law_name = str(raw_row.get("law_name") or raw_row.get("law") or "").strip()
    eff_val = cg.fmt_date(raw_row.get("effective_date") or raw_row.get("effective") or (m_sid.group(4) if m_sid else ""))
    txt = str(raw_row.get("text") or "").strip()
    uk = cg.make_unit_key(src_type, doc_id, art, "조문전체") if doc_id else f"{cg.slug(law_name)}/{art}/조문전체"
    hk = f"{cg.slug(law_name)}/{art}/조문전체" if law_name else uk
    out_u = {
        "eid": f"ef{eid_num}",
        "kind": str(raw_row.get("kind") or "law_article"),
        "src_type": src_type,
        "doc_id": doc_id,
        "unit_key": uk,
        "human_key": hk,
        "doc": f"{src_type}:{doc_id}" if doc_id else cg.slug(law_name),
        "law_name": law_name,
        "law_level": str(raw_row.get("law_level") or ""),
        "article": art,
        "title": str(raw_row.get("title") or ""),
        "unit": "조문전체",
        "effective": eff_val,
        "url": str(raw_row.get("source_url") or raw_row.get("url") or ""),
        "retrieved": str(raw_row.get("retrieved") or ""),
        "via": str(raw_row.get("retrieved_via") or ""),
        "sha": cg.sha(txt),
        "text": txt,
        "source_row_id": raw_id,
    }
    if raw_row.get("org"):
        out_u["org"] = str(raw_row["org"]).strip()
    return out_u


def _select_best_law_unit(units: list[dict[str, Any]], quote: str) -> dict[str, Any] | None:
    """단일 항·호·목 정밀 일치를 우선하고, 복수 하위단위에 걸친 인용구일 때만 '조문전체'로 폴백한다."""
    if not units:
        return None
    sub_units = [u for u in units if u.get("unit") != "조문전체"]
    full_units = [u for u in units if u.get("unit") == "조문전체"]
    mu = ingest._best_unit_for_quote(sub_units, quote)
    if mu is not None and cg.spans_in_text(quote, str(mu.get("text") or ""))[0]:
        return mu
    mu_full = ingest._best_unit_for_quote(full_units, quote)
    if mu_full is not None and cg.spans_in_text(quote, str(mu_full.get("text") or ""))[0]:
        return mu_full
    return mu_full or mu


def _format_manifest_source(item: dict[str, Any]) -> str:
    src = item.get("src") if isinstance(item.get("src"), dict) else {}
    base_name = str(item.get("subject_name") or "").strip()
    law = str(src.get("law") or "").strip()
    art = str(src.get("art") or "").strip()
    title = str(src.get("title") or "").strip()
    if not base_name:
        base_name = f"{law} {art}".strip()
    if title and f"({title})" not in base_name and title not in base_name:
        return f"{base_name}({title})"
    return base_name


def build_manifest_batch(
    manifest_path: str | Path,
    manifest_key: str,
    rows_paths: list[str | Path],
    build_dir: str | Path,
    *,
    clean_jsonl_override: str | Path | None = None,
    filter_mode: str = "all",
    gate_id: str = "",
    max_harmful: float = 0.05,
    max_wrong: float = 0.40,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """manifest_ready.json의 SHA-256·감사 메타(H%, 표본수, spans_ok)를 검증하고 승격용 빌드를 조립한다.

    반환값: (build_stats, audit_summary) — 두 객체 모두 개인 절대경로를 포함하지 않는다.
    """
    mpath = Path(manifest_path)
    if not mpath.is_file():
        raise RuntimeError(f"매니페스트 파일이 없습니다: {mpath.name}")
    manifest = json.loads(mpath.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict):
        raise RuntimeError(f"매니페스트 최상위 객체가 JSON dict가 아닙니다: {mpath.name}")
    entry, stats_meta, clean_name, manifest_status = _normalize_manifest_entry(manifest, manifest_key)
    audit_meta = _extract_manifest_audit(entry, manifest_status=manifest_status)

    # 1) 감사 관문 사전 검증 (H ≤ max_harmful, spans_ok_rate == 1.0, gate_pass_le_5pct == True)
    if audit_meta.get("gate_pass_le_5pct") is not True:
        raise RuntimeError(f"배치 {manifest_key}가 매니페스트 관문(gate_pass_le_5pct)을 통과하지 못했습니다.")
    true_h = float(audit_meta["true_H_rate"])
    if true_h > max_harmful:
        raise RuntimeError(f"배치 {manifest_key}의 진성 해로운 오류율({true_h:.2%})이 상한({max_harmful:.2%})을 초과합니다.")
    sample_n = certify.audit_count(audit_meta.get("sample_n"), "sample_n")
    if sample_n <= 0:
        raise RuntimeError(f"배치 {manifest_key}의 감사 표본 수(sample_n={sample_n})가 유효하지 않습니다.")
    true_h_cnt = certify.audit_count(audit_meta.get("true_H"), "true_H")
    true_l_cnt = certify.audit_count(audit_meta.get("true_L", 0), "true_L")
    # Gate on the rate recomputed from counts; the reported one must agree with it.
    if certify.audit_rate(true_h_cnt, sample_n, true_h, "해로운 오류") > max_harmful:
        raise RuntimeError(
            f"배치 {manifest_key}의 해로운 오류율({true_h_cnt}/{sample_n})이 상한({max_harmful:.2%})을 초과합니다."
        )
    spans_ok_rate = float(stats_meta.get("spans_ok_rate", 0.0))
    if spans_ok_rate < 1.0:
        raise RuntimeError(f"배치 {manifest_key}의 매니페스트 spans_ok_rate({spans_ok_rate:.4f})가 100%가 아닙니다.")

    # 2) 정화 JSONL 파일 SHA-256 · 바이트 수 · 행 수 무결성 검증
    clean_path = Path(clean_jsonl_override) if clean_jsonl_override else (mpath.parent / clean_name)
    if not clean_path.is_file():
        raise RuntimeError(f"정화 JSONL 파일이 없습니다: {clean_path.name}")
    exp_sha = str(stats_meta.get("sha256") or "").strip().lower()
    if not exp_sha:
        raise RuntimeError(f"매니페스트에 {manifest_key}의 sha256이 없습니다.")
    actual_sha = sha256_file(clean_path).lower()
    if actual_sha != exp_sha:
        raise RuntimeError(
            f"배치 {manifest_key} SHA-256 불일치: expected={exp_sha[:16]}... actual={actual_sha[:16]}..."
        )
    exp_bytes = int(stats_meta.get("bytes") or 0)
    actual_bytes = clean_path.stat().st_size
    if exp_bytes and actual_bytes != exp_bytes:
        raise RuntimeError(f"배치 {manifest_key} 바이트 수 불일치: expected={exp_bytes} actual={actual_bytes}")

    items = cg.load_jsonl(clean_path)
    exp_items = int(stats_meta.get("items") or 0)
    if exp_items and len(items) != exp_items:
        raise RuntimeError(f"배치 {manifest_key} 건수 불일치: expected={exp_items} actual={len(items)}")

    # 3) 대응 원문 행 로드 (필요한 subject_id만 선별 · 100% 매핑 검증)
    needed_sids = {str(it.get("subject_id") or "").strip() for it in items if it.get("subject_id")}
    if not needed_sids:
        raise RuntimeError(f"배치 {manifest_key}에 subject_id가 없습니다.")
    raw_by_id: dict[str, dict[str, Any]] = {}
    for rp in rows_paths:
        rpath = Path(rp)
        if not rpath.is_file():
            raise RuntimeError(f"원문 풀 파일이 없습니다: {rpath.name}")
        for r in cg.iter_jsonl(rpath):
            rid = str(r.get("id") or "").strip()
            if rid in needed_sids and rid not in raw_by_id:
                raw_by_id[rid] = dict(r)
        if len(raw_by_id) == len(needed_sids):
            break
    missing_sids = sorted(needed_sids - set(raw_by_id.keys()))
    if missing_sids:
        raise RuntimeError(
            f"배치 {manifest_key}의 원문 조문 {len(missing_sids)}건이 누락되었습니다(예: {missing_sids[:3]})."
        )

    raw_rows = list(raw_by_id.values())
    ledger_rows = cg.build_ledger(raw_rows)
    seen_full_keys: set[str] = {str(u.get("unit_key") or "") for u in ledger_rows}
    for i, r in enumerate(raw_rows, 1):
        rid_s = str(r.get("id") or "").strip()
        r_kind = str(r.get("kind") or "").strip()
        if rid_s.startswith(("G24:", "BOKJI:", "ORDANNEX:", "INQ:")) or r_kind in ("정부24", "gov24", "gov24_service", "정부24 민원안내", "복지로(중앙)", "복지로(지자체)", "bokjiro_service", "조례서식", "ordin_annex_form"):
            continue
        fu = _make_full_article_unit(r, i)
        if fu["unit_key"] not in seen_full_keys:
            seen_full_keys.add(fu["unit_key"])
            ledger_rows.append(fu)

    units_by_srid: dict[str, list[dict[str, Any]]] = {}
    for u in ledger_rows:
        srid = str(u.get("source_row_id") or "")
        if srid:
            units_by_srid.setdefault(srid, []).append(u)

    led = cg.EvidenceLedger(ledger_rows, build_gram_index=False)
    tags: list[dict[str, Any]] = []
    slot_cnt: Counter[tuple[str, str]] = Counter()
    full_art_bound = 0
    full_art_field_missing: Counter[str] = Counter()
    quote_field_missing: Counter[str] = Counter()
    quote_normalized_ids: list[str] = []
    scope_dist: Counter[str] = Counter()
    sharing_dist: Counter[str] = Counter()
    g24_service_ids: set[str] = set()

    for it in items:
        srid = str(it.get("subject_id") or "").strip()
        src_domain = str(it.get("src_domain") or "").strip()
        raw_task = str(it.get("task") or "").strip()
        if raw_task:
            cat = raw_task
        elif manifest_key == "gov24_shared_docs" or src_domain == "gov24_shared_docs":
            cat = "shared_docs"
        else:
            cat = manifest_key
        if isinstance(it.get("value"), dict):
            fields = dict(it["value"])
        else:
            fields = {
                fk: str(it.get(fk) or "")
                for fk in ("doc", "sharing", "procedure", "target")
                if fk in it
            }
        q = it.get("q") or ""
        q_str = q if isinstance(q, str) else cg.join_spans(q)
        art_txt = str(raw_by_id[srid].get("text") or "")
        # 19사이클: 원문 DB에 실재하는 <개정 YYYY.MM.DD> 꼬리 파편만 검증 후 무오차 정화
        q_norm_str, was_normalized = _normalize_leading_amend_tail(q_str, art_txt)
        tid = str(it.get("id") or "")
        if was_normalized:
            q_str = q_norm_str
            quote_normalized_ids.append(tid or srid)

        cand_units = units_by_srid.get(srid, [])
        if srid.startswith("G24:") and cand_units:
            mu = cand_units[0]
        else:
            mu = _select_best_law_unit(cand_units, q_str)
        uk = str(mu["unit_key"]) if mu else srid
        hk = str(mu.get("human_key") or "") if mu else ""
        if uk.endswith("/조문전체"):
            full_art_bound += 1
        slot_cnt[(cat, uk)] += 1
        skey = ingest.compute_slot_key(cat, fields, slot_cnt[(cat, uk)])
        ident = f"{cat}::{uk}::{skey}"
        source_lbl = _format_manifest_source(it)
        if not source_lbl and it.get("service_name"):
            source_lbl = str(it.get("service_name") or "").strip()
        tag_rec: dict[str, Any] = {
            "tag_id": tid or ident,
            "identity": ident,
            "semantic_key": skey,
            "category": cat,
            "unit_key": uk,
            "fields": fields,
            "cite": q_str,
            "source": source_lbl,
            "value": "ok",
            "cite_check": "sufficient",
        }
        if hk:
            tag_rec["human_key"] = hk
        if srid.startswith("G24:") and mu is not None:
            g24_service_ids.add(srid)
            org_val = str(mu.get("org") or "").strip()
            g_scope, g_region = serve.classify_gov24_scope(srid, org_val, art_txt)
            tag_rec["scope"] = g_scope
            if g_scope == "local" and g_region:
                tag_rec["region"] = g_region
            scope_dist[g_scope] += 1
            if org_val and org_val not in tag_rec["source"]:
                tag_rec["source"] = f"{tag_rec['source']} ({org_val})" if tag_rec["source"] else org_val
            p_ctx = str(it.get("procedure_ctx") or "").strip()
            if p_ctx:
                tag_rec["procedure_ctx"] = p_ctx
            g_sec = str(it.get("gov24_section") or "").strip()
            if g_sec:
                tag_rec["gov24_section"] = g_sec
        elif (srid.startswith(("ORDIN:", "ORDRULE:")) or uk.startswith("ORDIN:")) and mu is not None:
            org_val = str(mu.get("org") or it.get("org") or "").strip()
            tag_rec["scope"] = "local"
            if org_val:
                tag_rec["region"] = org_val
            scope_dist["local"] += 1
        if fields.get("sharing"):
            sharing_dist[str(fields["sharing"])] += 1
        tags.append(tag_rec)
        # 조문 단위 vs 인용 구간 필드 받침 텔레메트리(진단 참고치)
        for f_miss in cg.field_support(cat, fields, art_txt):
            full_art_field_missing[f_miss] += 1
        for f_miss in cg.field_support(cat, fields, q_str):
            quote_field_missing[f_miss] += 1

    # 4) 독립 기계 근거 대조(근-1~4) + 스키마 규칙(스-1) 실검증
    checks = cg.check_records(led, tags, check_fields=False)
    grouped_fields: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for t in tags:
        grouped_fields.setdefault((t["category"], t["unit_key"]), []).append(t["fields"])

    schema_fail_count = 0
    real_spans_fail_ids: list[str] = []
    for t, chk in zip(tags, checks):
        unit = led.unit_for_tag(t["tag_id"], unit_key=t["unit_key"])
        utxt = str((unit or {}).get("text") or "")
        if utxt:
            merged = dict(t["fields"])
            merged.setdefault("q", t["cite"])
            s_issues = cg.validate_schema_item(
                t["category"],
                merged,
                utxt,
                items_in_row=grouped_fields.get((t["category"], t["unit_key"])),
                quote_located=True,  # check_records above already placed the quote (근-2~4)
            )
            if s_issues:
                schema_fail_count += 1
                chk["schema_issues"] = s_issues
                for iss in s_issues:
                    chk["issues"].append(f"스-1: [{iss['code']}] {iss['field']}: {iss['detail']}")
                chk["mech"] = "fail"
                chk["skip_llm_audit"] = True
        if any(i.startswith("근-2") for i in (chk.get("issues") or [])):
            real_spans_fail_ids.append(t["tag_id"])

    real_spans_ok = len(tags) - len(real_spans_fail_ids)
    eff_gate_id = gate_id or str(entry.get("gate_id") or "")
    wrong_rate = round((true_h_cnt + true_l_cnt) / max(1, sample_n), 4)
    if wrong_rate > max_wrong:
        raise RuntimeError(f"배치 {manifest_key}의 오답률({wrong_rate:.2%})이 상한({max_wrong:.2%})을 초과합니다.")

    audit_summary: dict[str, Any] = {
        "source": f"{manifest.get('manifest_version', 'manifest')} ({manifest_key}, {audit_meta.get('round', 'verified')})",
        "source_file": clean_name,
        "source_sha256": actual_sha,
        "source_bytes": actual_bytes,
        "manifest_spans_ok_rate": spans_ok_rate,
        "real_spans_ok": real_spans_ok,
        "real_spans_fail": len(real_spans_fail_ids),
        "real_spans_fail_ids": real_spans_fail_ids[:10],
        "quote_normalized_count": len(quote_normalized_ids),
        "quote_normalized_ids": quote_normalized_ids[:20],
        "sample_items": sample_n,
        "ok": max(0, sample_n - true_h_cnt - true_l_cnt),
        "wrong_L": true_l_cnt,
        "wrong_H": true_h_cnt,
        "harmful_rate": true_h,
        "wrong_rate": wrong_rate,
        "wilson95": audit_meta.get("true_H_wilson95"),
        "exposed_articles_excluded": audit_meta.get("exposed_articles_excluded"),
        "seed": audit_meta.get("seed"),
        "gate_id": eff_gate_id,
        "gate": f"Gate3 해로운 오류 ≤{max_harmful:.0%}",
    }
    if audit_meta.get("ok_spot_H") is not None:
        audit_summary["ok_spot_H"] = audit_meta.get("ok_spot_H")
    if audit_meta.get("true_H_conservative_rate") is not None:
        audit_summary["conservative_harmful_rate"] = audit_meta.get("true_H_conservative_rate")
    if isinstance(entry.get("combined_r2_r3_post_g2"), dict):
        audit_summary["combined_r2_r3_post_g2"] = entry["combined_r2_r3_post_g2"]

    build = Path(build_dir)
    build.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".manifest_src_", dir=str(build)) as src_td:
        src_dir = Path(src_td)
        cg.atomic_write_jsonl(src_dir / "ledger.jsonl", ledger_rows)
        cg.atomic_write_jsonl(src_dir / "tags.jsonl", tags)
        cg.atomic_write_jsonl(src_dir / "checks.jsonl", checks)
        build_stats = build_tag_batch(
            src_dir,
            build,
            filter_mode=filter_mode,
            gate_id=eff_gate_id,
            audit_summary=audit_summary,
        )

    build_stats.update({
        "manifest_key": manifest_key,
        "source_sha256": actual_sha,
        "unique_articles": len(raw_rows),
        "ledger_units": len(ledger_rows),
        "bound_full_article_units": full_art_bound,
        "schema_fail_count": schema_fail_count,
        "real_spans_ok": real_spans_ok,
        "real_spans_fail": len(real_spans_fail_ids),
        "quote_normalized_count": len(quote_normalized_ids),
        "quote_normalized_ids": quote_normalized_ids[:20],
        "field_support_full_art_missing": dict(full_art_field_missing),
        "field_support_quote_missing": dict(quote_field_missing),
    })
    if scope_dist:
        build_stats["scope_distribution"] = dict(scope_dist)
    if g24_service_ids:
        build_stats["unique_services"] = len(g24_service_ids)
    if sharing_dist:
        build_stats["sharing_distribution"] = dict(sharing_dist)
    return build_stats, audit_summary


# 23·25사이클: 레인 G/G-2/G-3/G-4 이중 인증 매니페스트(다른 모양) → 공통 manifest_ready 모양 어댑터
DUALCERT_CATEGORY: dict[str, str] = {
    "gov24_minwon_std": "minwon_std",
    "delegation_v2": "delegation",
    "forms_fields": "forms_fields",
    "admrul_defs_v2": "law_defs",
    "law_defs_pure_art2": "law_defs",
    "minwon_std": "minwon_std",
    "ministry_permits_citizen_g2": "ministry_permits",
    "admrul_deleg_g4": "delegation",
    "ordin_defs_g4_final": "law_defs",
    "ordin_rules_defs_g2": "law_defs",
    "shared_docs_law_decree": "shared_docs",
    "ordin_rules_shared_docs": "shared_docs",
    "law_defs_vnext": "law_defs",
    "penalty_link": "penalty_link",
}
_DUALCERT_META_KEYS = frozenset({
    "id", "row_id", "idx", "schema", "src_batch", "src_domain", "law", "art", "title", "article_title", "guard",
    "q", "spans_ok", "subject_id", "task", "org", "ordin_id", "eff_date", "voter",
})
_FRACTION_RE = re.compile(r"^\s*(\d+)\s*/\s*(\d+)\s*$")


def _dualcert_counts(comb: dict[str, Any]) -> tuple[int, int]:
    """합산 감사의 (표본 수 n, 해로운 오류 H)를 읽는다. 키가 없거나 적힌 비율과 다르면 거부한다."""
    n, h = certify.audit_count(comb.get("n"), "n"), certify.audit_count(comb.get("H"), "H")
    pct = comb.get("H_pct", comb.get("h_pct"))
    certify.audit_rate(h, n, None if pct is None else float(pct) / 100, "해로운 오류")
    return n, h


def _dualcert_audit(entry: dict[str, Any]) -> dict[str, Any]:
    """G-2(helium·claude·combined_unexposed), G-4(g3_claude·g4_helium_rounds·combined), 또는 G-3(H 'a/n') 감사 메타를 정규화."""
    if isinstance(entry.get("combined_unexposed"), dict):
        comb = entry["combined_unexposed"]
        n, h = _dualcert_counts(comb)
        lsum = sum(int((entry.get(m) or {}).get("L") or 0) for m in ("helium", "claude"))
        per_model = {
            m: {"n": (entry.get(m) or {}).get("n"), "H": (entry.get(m) or {}).get("H"), "h_pct": (entry.get(m) or {}).get("h_pct")}
            for m in ("helium", "claude") if isinstance(entry.get(m), dict)
        }
        w = comb.get("wilson_95ci_pct")
        return {
            "sample_n": n, "true_H": h, "true_L": lsum,
            "true_H_rate": round(h / max(1, n), 4),
            "true_H_wilson95": [round(x / 100, 4) for x in w] if isinstance(w, list) else None,
            "round": "dual_certified(helium+claude, unexposed)",
            "per_model": per_model,
        }
    if isinstance(entry.get("combined"), dict):
        comb = entry["combined"]
        n, h = _dualcert_counts(comb)
        g3 = entry.get("g3_claude") if isinstance(entry.get("g3_claude"), dict) else {}
        g4_rounds = [r for r in (entry.get("g4_helium_rounds") or []) if isinstance(r, dict)]
        g4_last = g4_rounds[-1] if g4_rounds else {}
        audits_map = entry.get("audits") if isinstance(entry.get("audits"), dict) else {}
        if g3 or g4_last:
            g3_n, g3_l = int(g3.get("n") or 0), int(g3.get("L") or 0)
            g4_n, g4_l = int(g4_last.get("n") or 0), int(g4_last.get("L") or 0)
            if g3_n + g4_n == n:
                lsum = g3_l + g4_l
            elif g4_n == n:
                lsum = g4_l
            elif g3_n == n:
                lsum = g3_l
            else:
                lsum = g4_l
            per_model: dict[str, Any] = {}
            if g3:
                per_model["claude_g3"] = {
                    "round": g3.get("round"), "n": g3.get("n"), "H": g3.get("H"), "L": g3.get("L"), "h_pct": g3.get("H_pct"),
                }
            if g4_last:
                per_model["helium_g4"] = {
                    "round": g4_last.get("round"), "n": g4_last.get("n"), "H": g4_last.get("H"), "L": g4_last.get("L"), "h_pct": g4_last.get("H_pct"),
                }
        else:
            lsum = sum(int(v.get("L") or 0) for v in audits_map.values() if isinstance(v, dict))
            per_model = {
                ak: {
                    "n": av.get("n"), "H": av.get("H"), "L": av.get("L"), "h_pct": av.get("H_pct"),
                }
                for ak, av in audits_map.items()
                if isinstance(av, dict) and "n" in av
            }
        w = comb.get("wilson95") if isinstance(comb.get("wilson95"), list) else comb.get("wilson95_pct")
        out: dict[str, Any] = {
            "sample_n": n, "true_H": h, "true_L": lsum,
            "true_H_rate": round(h / max(1, n), 4),
            "true_H_wilson95": [round(x / 100, 4) for x in w] if isinstance(w, list) else None,
            "round": str(comb.get("basis") or "dual_certified(unexposed)"),
            "per_model": per_model,
        }
        return out
    if isinstance(entry.get("audits"), dict) and isinstance(entry["audits"].get("inherited_combined_conservative"), dict):
        audits_map = entry["audits"]
        comb = audits_map["inherited_combined_conservative"]
        n, h = _dualcert_counts(comb)
        lsum = sum(
            int((audits_map.get(mk) or {}).get("L") or 0)
            for mk in ("inherited_claude_g5_on_g2", "inherited_helium_g6_on_g3")
            if isinstance(audits_map.get(mk), dict)
        )
        w = comb.get("wilson95_pct")
        per_model = {
            ak: {
                "n": av.get("n"), "H": av.get("H"), "L": av.get("L"), "h_pct": av.get("H_pct"),
                "wilson95_pct": av.get("wilson95_pct"),
            }
            for ak, av in audits_map.items()
            if isinstance(av, dict) and "n" in av
        }
        return {
            "sample_n": n, "true_H": h, "true_L": lsum,
            "true_H_rate": round(h / max(1, n), 4),
            "true_H_wilson95": [round(x / 100, 4) for x in w] if isinstance(w, list) else None,
            "round": str(comb.get("basis") or "dual_certified_v31(inherited+restored_ref)"),
            "per_model": per_model,
        }
    m = _FRACTION_RE.match(str(entry.get("H") or ""))
    if not m:
        raise RuntimeError("이중 인증 매니페스트 항목에 감사 결과(combined_unexposed, combined, 또는 H 'a/n')가 없습니다.")
    h, n = int(m.group(1)), int(m.group(2))
    w = entry.get("wilson95")
    return {
        "sample_n": n, "true_H": h, "true_L": int(entry.get("L") or 0),
        "true_H_rate": round(h / max(1, n), 4),
        "true_H_wilson95": [round(x / 100, 4) for x in w] if isinstance(w, list) else None,
        "round": str(entry.get("gate_round") or "verified"),
    }


def _dualcert_tag_item(it: dict[str, Any], category: str) -> dict[str, Any]:
    """정화 JSONL 1건을 build_manifest_batch 입력 모양(subject_id·task·value·subject_name)으로 바꾼다."""
    fields = {
        k: v for k, v in it.items()
        if k not in _DUALCERT_META_KEYS
        and not (category == "law_defs" and k == "kind")
        and not k.startswith(("q_", "guard_"))
        and v not in (None, "")
    }
    if category == "delegation" and fields.get("to") and "to_norm" not in fields:
        fields["to_norm"] = fields["to"]
    law = str(it.get("law") or "").strip()
    art = str(it.get("art") or "").strip()
    if category == "forms_fields":
        name = f"{law} {str(it.get('title') or '').strip()}".strip()
    elif category == "minwon_std":
        name = law
    else:
        name = f"{law} {art}".strip()
    out_item: dict[str, Any] = {
        "id": it.get("id"),
        "subject_id": str(it.get("row_id") or it.get("subject_id") or "").strip(),
        "task": category,
        "value": fields,
        "q": it.get("q") or "",
        "subject_name": name,
    }
    if it.get("org"):
        out_item["org"] = str(it["org"]).strip()
    return out_item


def prepare_dualcert_manifest(
    manifest_path: str | Path,
    manifest_key: str,
    work_dir: str | Path,
    *,
    clean_jsonl_override: str | Path | None = None,
    entry_key: str | None = None,
) -> tuple[Path, dict[str, Any]]:
    """이중 인증 매니페스트의 원 정화 파일 SHA-256·바이트·건수를 검증한 뒤 정규화 파일과 합성 매니페스트를 만든다.

    반환: (합성 매니페스트 경로, 원본 무결성 메타). 원본 메타에는 파일 이름만 남기고 절대경로는 남기지 않는다.
    """
    mpath = Path(manifest_path)
    manifest = json.loads(mpath.read_text(encoding="utf-8"))
    ek = entry_key or manifest_key
    batches = manifest.get("batches")
    if batches is None:
        batches = manifest.get("dual_certified_batches")
    if batches is None:
        batches = manifest.get("final_batches")
    entry: dict[str, Any] | None = None
    if isinstance(batches, dict) and isinstance(batches.get(ek), dict):
        entry = dict(batches[ek])
    elif isinstance(batches, list):
        entry = next(
            (dict(b) for b in batches if isinstance(b, dict) and (b.get("batch") == ek or b.get("name") == ek)),
            None,
        )
    if entry is None:
        raise RuntimeError(f"매니페스트에 배치 키가 없습니다: {ek}")
    status = str(entry.get("status") or "")
    if status not in (
        "DUAL_CERTIFIED",
        "DUAL_CERTIFIED_READY",
        "FINAL_DUAL_CERTIFIED_V31_READY",
        "READY_FOR_CANONICAL",
        "READY_FOR_PROMOTION",
    ):
        raise RuntimeError(f"배치 {ek}의 상태({status})가 정본 승격 가능 상태가 아닙니다.")
    category = DUALCERT_CATEGORY.get(manifest_key)
    if not category:
        raise RuntimeError(f"이중 인증 범주 매핑이 없는 배치입니다: {manifest_key}")

    clean_name = Path(str(entry.get("clean_file") or entry.get("path") or entry.get("file") or "")).name
    if clean_jsonl_override:
        clean_path = Path(clean_jsonl_override)
    else:
        cands = [
            Path(str(entry.get("clean_file") or "")),
            Path(str(entry.get("path") or "")),
            mpath.parent / clean_name,
        ]
        clean_path = next((c for c in cands if str(c) not in ("", ".") and c.is_file()), cands[-1])
    if not clean_path.is_file():
        raise RuntimeError(f"정화 JSONL 파일이 없습니다: {clean_name}")
    exp_sha = str(entry.get("sha256") or "").lower()
    actual_sha = sha256_file(clean_path).lower()
    if not exp_sha or actual_sha != exp_sha:
        raise RuntimeError(f"배치 {ek} SHA-256 불일치: expected={exp_sha[:16]}... actual={actual_sha[:16]}...")
    exp_bytes = int(entry.get("bytes") or 0)
    if exp_bytes and clean_path.stat().st_size != exp_bytes:
        raise RuntimeError(f"배치 {ek} 바이트 수 불일치")
    raw_items = cg.load_jsonl(clean_path)
    exp_items = int(entry.get("clean_items") or entry.get("items") or 0)
    if exp_items and len(raw_items) != exp_items:
        raise RuntimeError(f"배치 {ek} 건수 불일치: expected={exp_items} actual={len(raw_items)}")
    if any(it.get("spans_ok") is False for it in raw_items):
        raise RuntimeError(f"배치 {ek}에 spans_ok=false 항목이 있습니다.")

    audit = _dualcert_audit(entry)
    audit["gate_pass_le_5pct"] = audit["true_H"] <= 0.05 * audit["sample_n"]
    norm_items = [_dualcert_tag_item(it, category) for it in raw_items]
    wd = Path(work_dir)
    wd.mkdir(parents=True, exist_ok=True)
    norm_name = f"normalized_{manifest_key}.jsonl"
    cg.atomic_write_jsonl(wd / norm_name, norm_items)
    norm_path = wd / norm_name
    synth = {
        "manifest_version": f"dualcert-adapter({mpath.name})",
        "batches": {
            manifest_key: {
                "status": "READY_FOR_CANONICAL",
                "clean_file": norm_name,
                "stats": {
                    "sha256": sha256_file(norm_path),
                    "bytes": norm_path.stat().st_size,
                    "items": len(norm_items),
                    "spans_ok_rate": 1.0,
                },
                "audit_result": audit,
            }
        },
    }
    synth_path = wd / "manifest_synth.json"
    synth_path.write_text(json.dumps(synth, ensure_ascii=False, indent=2), encoding="utf-8")
    origin = {
        "manifest_file": mpath.name,
        "manifest_entry": ek,
        "original_file": clean_name,
        "original_sha256": actual_sha,
        "original_items": len(raw_items),
        "original_rows": len({str(it.get("row_id") or "") for it in raw_items}),
        "schema": str(entry.get("schema") or (raw_items[0].get("schema") if raw_items else "")),
        "audit": {k: v for k, v in audit.items() if k != "gate_pass_le_5pct"},
    }
    return synth_path, origin


def build_press_batch(press_jsonl: str | Path, base_dir: str | Path, build_dir: str | Path) -> dict[str, Any]:
    """기본 거버넌스 빌드 + 보도자료 원문(press.jsonl, context_only)으로 승격용 빌드 폴더를 만든다."""
    base, build = Path(base_dir), Path(build_dir)
    build.mkdir(parents=True, exist_ok=True)
    for name in BASE_FILES:
        if (base / name).exists():
            shutil.copyfile(base / name, build / name)
    recs = press_ingest.load_press_source(press_jsonl=press_jsonl)
    if not recs:
        raise RuntimeError("승격 가능한 보도자료가 0건입니다.")
    bad = [r for r in recs if r.get("source_role") != press_ingest.SOURCE_ROLE or not r.get("non_binding")]
    if bad:
        raise RuntimeError(f"context_only/non_binding이 아닌 보도자료 {len(bad)}건이 있어 승격하지 않습니다.")
    keys = [r["unit_key"] for r in recs]
    if len(set(keys)) != len(keys):
        raise RuntimeError("PRESS unit_key 중복이 있어 승격하지 않습니다.")
    cg.atomic_write_jsonl(build / "press.jsonl", recs)
    return {
        "press_records": len(recs),
        "press_stubs": sum(1 for r in recs if r.get("is_stub")),
        "all_context_only_non_binding": True,
        "unique_press_unit_keys": len(set(keys)),
    }


def _parse_expc_text_sections(text: str) -> dict[str, str]:
    """'[제목] ... [질의요지] ... [회답] ...' 형식 원문에서 섹션별 텍스트를 분해한다."""
    if not text:
        return {}
    matches = list(_EXPC_SEC_RE.finditer(text))
    if not matches:
        return {}
    out: dict[str, str] = {}
    for idx, m in enumerate(matches):
        sec = m.group(1)
        start = m.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(text)
        out[sec] = text[start:end].strip()
    return out


def _authority_badge(authority_tier: str) -> str:
    if authority_tier == expc_ingest.AUTHORITY_TIER_EXPC:
        return "행정청 해석층(비규범 · 법제처 공식 유권해석)"
    return "행정청 해석층(비규범 · 중앙부처 1차 해석)"


def build_interp_batch(
    results_jsonl: str | Path,
    base_dir: str | Path,
    build_dir: str | Path,
    *,
    rows_jsonl: str | Path | None = None,
    expc_db: str | Path | None = None,
    lawids_db: str | Path | None = None,
    gate_id: str = "",
    audit_summary: dict[str, Any] | None = None,
    include_repo_catalog: bool = True,
) -> dict[str, Any]:
    """기본 규범 거버넌스 빌드를 건드리지 않고 공식 법령해석례(interp.jsonl)를 행정청 해석층으로만 조립한다.

    불변식:
      1) base_dir의 view.jsonl / tags.jsonl / checks.jsonl / ledger.jsonl을 한 줄도 수정·덮어쓰기하지 않는다.
      2) 모든 해석례 레코드는 source_role='official_interpretation', interp_layer='interp', non_normative=True 고정.
      3) EXPC:/CGM: 키 외 레코드나 중복 doc_key는 즉시 거부한다.
      4) 결론 인용(q)은 해석례 원문(질의·회답·이유)에 있어야 하며, 원문이 없는 해석례는 거부한다.
    """
    base, build = Path(base_dir), Path(build_dir)
    build.mkdir(parents=True, exist_ok=True)
    for name in BASE_FILES:
        if (base / name).exists():
            shutil.copyfile(base / name, build / name)

    # 규범층 view.jsonl 무오염 사전 확인
    base_view_path = build / "view.jsonl"
    base_view_rows = cg.load_jsonl(base_view_path, allow_missing=True)
    leaked_view = [
        r for r in base_view_rows
        if cg.is_official_interp_row(r)
        or cg.is_official_interp_key(r.get("unit_key"))
        or cg.is_official_interp_key(r.get("identity"))
        or str(r.get("category") or "").strip().lower().startswith("expc_holding")
    ]
    if leaked_view:
        raise RuntimeError(f"기본 규범층 view.jsonl에 해석례 {len(leaked_view)}건이 이미 혼입되어 있어 승격하지 않습니다.")

    # 지정한 원천 경로가 틀리면 조용히 건너뛰지 않고 멈춘다.
    for label, src_path in (("rows_jsonl", rows_jsonl), ("expc_db", expc_db), ("lawids_db", lawids_db)):
        if src_path and not Path(src_path).is_file():
            raise RuntimeError(f"지정한 해석례 원천 파일이 없습니다({label}): {Path(src_path).name}")

    # 원천 메타 보강 맵(rows_jsonl 및 선택적 expc.db 읽기 전용)
    rows_by_doc: dict[str, dict[str, Any]] = {}
    if rows_jsonl:
        for rr in cg.iter_jsonl(rows_jsonl):
            dk = str(rr.get("doc_key") or "").strip()
            if not dk:
                rid = str(rr.get("id") or "").strip()
                dk = rid.split("@", 1)[0] if "@" in rid else rid
            if dk:
                rows_by_doc[dk] = rr

    db_by_doc: dict[str, dict[str, Any]] = {}
    if expc_db:
        con = sqlite3.connect(f"file:{Path(expc_db)}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        try:
            for db_r in con.execute(
                """SELECT target, serial_no, doc_key, title, case_no, interp_date,
                          interp_org, inquiry_org, query_summary, answer, reason, related_laws, sha256
                   FROM bodies"""
            ):
                d = dict(db_r)
                dk = str(d.get("doc_key") or "").strip()
                if dk:
                    db_by_doc[dk] = d
        finally:
            con.close()

    # 법령 카탈로그 구축(저장소 카탈로그 + base ledger + 선택적 lawids.db + 내장/수집 약칭)
    catalog = expc_ingest.StatuteCatalog()
    if include_repo_catalog:
        catalog.load_repo_catalog()
    if (build / "ledger.jsonl").exists():
        catalog.load_ledger_rows(cg.iter_jsonl(build / "ledger.jsonl"))
    if lawids_db:
        catalog.load_lawids_db(lawids_db)
    catalog.load_builtin_aliases()
    if expc_db:
        catalog.harvest_aliases_from_expc_db(expc_db)
    catalog.build_indexes()

    interp_records: list[dict[str, Any]] = []
    seen_doc_keys: set[str] = set()
    holding_dist: Counter[str] = Counter()
    match_status_dist: Counter[str] = Counter()
    total_src_rows = 0
    skipped_empty_or_invalid = 0
    total_holdings = 0
    total_citations = 0

    for res_row in cg.iter_jsonl(results_jsonl):
        total_src_rows += 1
        items = [it for it in (res_row.get("items") or []) if isinstance(it, dict)]
        status = str(res_row.get("status") or "valid").strip().lower()
        if not items or status not in ("valid", "ok", "", "valid_parent_v21", "cross_audit_ok", "rescued_triple_verified_ok"):
            skipped_empty_or_invalid += 1
            continue

        dkey = str(res_row.get("doc_key") or "").strip()
        if not dkey:
            rid = str(res_row.get("id") or "").strip()
            dkey = rid.split("@", 1)[0] if "@" in rid else rid
        if not dkey or not cg.is_official_interp_key(dkey):
            raise RuntimeError(f"공식 유권해석 키(EXPC:/CGM:)가 아닌 행이 포함되어 있습니다: {dkey!r}")
        if dkey in seen_doc_keys:
            raise RuntimeError(f"해석례 doc_key 중복이 있어 승격하지 않습니다: {dkey}")
        seen_doc_keys.add(dkey)

        src_r = rows_by_doc.get(dkey) or {}
        db_r = db_by_doc.get(dkey) or {}
        secs = _parse_expc_text_sections(str(src_r.get("text") or ""))

        default_target = "expc" if dkey.startswith("EXPC:") else str(db_r.get("target") or src_r.get("target") or "cgm")
        serial_no = str(db_r.get("serial_no") or dkey.split(":")[-1]).strip()
        title = str(db_r.get("title") or src_r.get("title") or secs.get("제목") or res_row.get("title") or "").strip()
        case_no = str(db_r.get("case_no") or res_row.get("art") or src_r.get("art") or "").strip()
        interp_date = str(db_r.get("interp_date") or res_row.get("interp_date") or src_r.get("interp_date") or "").strip()
        interp_org = str(db_r.get("interp_org") or res_row.get("law") or src_r.get("law") or "").strip()
        inquiry_org = str(db_r.get("inquiry_org") or "").strip()
        query_summary = str(db_r.get("query_summary") or secs.get("질의요지") or "").strip()
        answer = str(db_r.get("answer") or secs.get("회답") or "").strip()
        reason = str(db_r.get("reason") or secs.get("이유") or "").strip()
        related_laws = str(db_r.get("related_laws") or "").strip()

        # Conclusion quotes carry the official-interpretation badge, so each must exist in the source.
        src_text = "\n".join(p for p in (query_summary, answer, reason) if p)
        if not secs:
            src_text = f"{src_text}\n{src_r.get('text') or ''}".strip()
        if not src_text:
            raise RuntimeError(f"해석례 원문이 없어 결론 인용을 대조할 수 없습니다: {dkey}")
        for it in items:
            q_sent = it.get("q_conclusion_sentence")
            if not cg.spans_in_text(it.get("q"), src_text)[0] or (q_sent and not cg.spans_in_text(q_sent, src_text)[0]):
                raise RuntimeError(f"결론 인용이 해석례 원문(질의·회답·이유)에 없어 승격하지 않습니다: {dkey}")

        raw_for_norm = {
            "target": str(db_r.get("target") or src_r.get("target") or default_target),
            "serial_no": serial_no,
            "doc_key": dkey,
            "title": title,
            "case_no": case_no,
            "interp_date": interp_date,
            "interp_org": interp_org,
            "inquiry_org": inquiry_org,
            "query_summary": query_summary,
            "answer": answer,
            "reason": reason,
            "related_laws": related_laws,
            "sha256": str(db_r.get("sha256") or ""),
        }
        norm_rec = expc_ingest.normalize_expc_row(raw_for_norm, catalog)

        # 구조화된 expc_holding_v20 결론 항목 부착
        holdings: list[dict[str, Any]] = []
        item_grades = res_row.get("item_grades") or []
        for idx, it in enumerate(items):
            h_lbl = str(it.get("holding") or "").strip()
            holding_dist[h_lbl or "(empty)"] += 1
            holdings.append({
                "holding": h_lbl,
                "q_conclusion_sentence": str(it.get("q_conclusion_sentence") or "").strip(),
                "condition": str(it.get("condition") or "").strip(),
                "is_multi_query": bool(it.get("is_multi_query", False)),
                "q": str(it.get("q") or "").strip(),
                "grade": str(item_grades[idx]) if idx < len(item_grades) else str(res_row.get("grade") or "candidate"),
            })
        total_holdings += len(holdings)
        total_citations += len(norm_rec["citations"])
        match_status_dist[norm_rec["match_status"]] += 1

        # 행정청 해석층(비규범) 명시적 권위 딱지 고정
        norm_rec["source_role"] = expc_ingest.SOURCE_ROLE_OFFICIAL_INTERP
        norm_rec["interp_layer"] = "interp"
        norm_rec["non_normative"] = True
        norm_rec["authority_badge"] = _authority_badge(norm_rec["authority_tier"])
        norm_rec["schema"] = str(res_row.get("schema") or res_row.get("category") or "expc_holding_v20")
        norm_rec["audit_gate"] = gate_id
        norm_rec["voters"] = list(res_row.get("voters") or [])
        norm_rec["holdings"] = holdings
        norm_rec["holding_count"] = len(holdings)
        norm_rec["holding_labels"] = [h["holding"] for h in holdings if h["holding"]]
        interp_records.append(norm_rec)

    if not interp_records:
        raise RuntimeError("승격 가능한 유효 해석례 레코드가 0건입니다.")

    bad = [
        r for r in interp_records
        if r.get("source_role") != expc_ingest.SOURCE_ROLE_OFFICIAL_INTERP
        or r.get("interp_layer") != "interp"
        or r.get("non_normative") is not True
    ]
    if bad:
        raise RuntimeError(f"비규범 행정청 해석층(interp) 요건 위반 레코드 {len(bad)}건이 있어 승격하지 않습니다.")

    cg.atomic_write_jsonl(build / "interp.jsonl", interp_records)
    if audit_summary is not None:
        (build / "audit_summary.json").write_text(
            json.dumps(audit_summary, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    return {
        "src_rows": total_src_rows,
        "skipped_rows": skipped_empty_or_invalid,
        "interp_docs": len(interp_records),
        "interp_holdings": total_holdings,
        "holding_distribution": dict(holding_dist),
        "match_status": dict(match_status_dist),
        "total_citations": total_citations,
        "unique_doc_keys": len(seen_doc_keys),
        "all_official_interp_non_normative": True,
        "normative_view_rows_preserved": len(base_view_rows),
        "normative_view_untouched": True,
    }


def verify_version(
    version_dir: str | Path,
    *,
    query: str = "",
    press_query: str = "",
    interp_query: str = "",
    interp_law_key: str = "",
) -> dict[str, Any]:
    """승격 버전의 index.db에 FTS5·그래프·PRESS/INTERP 격리 적재가 되었는지 확인한다."""
    vdir = Path(version_dir)
    db = vdir / "index.db"
    if not db.exists():
        raise RuntimeError(f"index.db가 없습니다: {vdir.name}")
    rep: dict[str, Any] = {"index_db_bytes": db.stat().st_size}
    conn = sqlite3.connect(str(db))
    try:
        names = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type IN ('table') ORDER BY name")]
        counts = {}
        for n in names:
            if n.endswith(("_data", "_idx", "_docsize", "_config", "_content")):
                continue
            try:
                counts[n] = conn.execute(f'SELECT COUNT(*) FROM "{n}"').fetchone()[0]
            except sqlite3.Error:
                pass
        rep["tables"] = counts
        rep["fts5_tables"] = [
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND sql LIKE '%USING fts5%'")
        ]
        gb = graph.SQLiteGraphBackend(conn)
        gn = gb.god_nodes(limit=5, include_communities=False)
        rep["graph_stats"] = gn.get("stats", {})
        rep["god_nodes"] = [{k: n.get(k) for k in ("id", "kind", "label", "deg")} for n in gn.get("god_nodes", [])]
        if "graph_edges" in counts:
            sem_rels = conn.execute(
                """SELECT rel, COUNT(*) FROM graph_edges
                   WHERE rel IN ('REQUIRES_DOC', 'PENALIZES', 'HANDLED_BY', 'REQUIRES_COND', 'CITES_LAW', 'CITES_ARTICLE')
                   GROUP BY rel ORDER BY rel"""
            ).fetchall()
            if sem_rels:
                rep["semantic_edges_by_rel"] = dict(sem_rels)
        if "press_docs" in counts:
            roles = dict(conn.execute("SELECT source_role, COUNT(*) FROM press_docs GROUP BY source_role").fetchall())
            rep["press_source_roles"] = roles
            if "view_docs" in counts:
                leak = conn.execute(
                    "SELECT COUNT(*) FROM view_docs WHERE unit_key LIKE 'PRESS:%' OR tag_id LIKE 'PRESS:%'"
                ).fetchone()[0]
                rep["press_rows_in_normative_view"] = leak
            pe = conn.execute(
                "SELECT confidence, COUNT(*) FROM graph_edges WHERE src LIKE 'PRESS:%' OR dst LIKE 'PRESS:%' GROUP BY confidence"
            ).fetchall()
            rep["press_edges_by_confidence"] = dict(pe)
        if "expc_docs" in counts:
            i_roles = dict(conn.execute("SELECT source_role, COUNT(*) FROM expc_docs GROUP BY source_role").fetchall())
            rep["interp_source_roles"] = i_roles
            cols_info = {r[1] for r in conn.execute("PRAGMA table_info(expc_docs)").fetchall()}
            if "non_normative" in cols_info:
                nn_vals = dict(conn.execute("SELECT non_normative, COUNT(*) FROM expc_docs GROUP BY non_normative").fetchall())
                rep["interp_non_normative_all"] = (set(nn_vals.keys()) == {1})
            if "interp_layer" in cols_info:
                layers = dict(conn.execute("SELECT interp_layer, COUNT(*) FROM expc_docs GROUP BY interp_layer").fetchall())
                rep["interp_layers"] = layers
            if "view_docs" in counts:
                ileak = conn.execute(
                    """SELECT COUNT(*) FROM view_docs
                       WHERE unit_key LIKE 'EXPC:%' OR unit_key LIKE 'CGM:%'
                          OR identity LIKE '%EXPC:%' OR identity LIKE '%CGM:%'
                          OR doc_json LIKE '%"expc_holding%' OR doc_json LIKE '%"official_interpretation"%'"""
                ).fetchone()[0]
                rep["interp_rows_in_normative_view"] = ileak
            if "ledger_docs" in counts:
                lleak = conn.execute(
                    "SELECT COUNT(*) FROM ledger_docs WHERE unit_key LIKE 'EXPC:%' OR unit_key LIKE 'CGM:%'"
                ).fetchone()[0]
                rep["interp_rows_in_normative_ledger"] = lleak
            ie = conn.execute(
                """SELECT rel, COUNT(*) FROM graph_edges
                   WHERE src LIKE 'EXPC:%' OR dst LIKE 'EXPC:%' OR src LIKE 'CGM:%' OR dst LIKE 'CGM:%'
                   GROUP BY rel"""
            ).fetchall()
            rep["interp_edges_by_rel"] = dict(ie)
            if not interp_law_key and "expc_links" in counts:
                top_row = conn.execute(
                    """SELECT article_key FROM expc_links
                       WHERE article_key != ''
                       GROUP BY article_key ORDER BY COUNT(*) DESC, article_key ASC LIMIT 1"""
                ).fetchone()
                if top_row:
                    interp_law_key = str(top_row[0])
    finally:
        conn.close()

    idx = serve.FTSIndex(versions_dir=vdir.parent)
    try:
        if query:
            results, _issued, _qid = idx.search(query, k=5)
            rep["fts_query"] = query
            rep["fts_hits"] = len(results)
        if press_query:
            pr = idx.search_press_context(press_query, k=5)
            hits = pr.get("results", pr) if isinstance(pr, dict) else pr
            rep["press_query"] = press_query
            rep["press_hits"] = len(hits)
            rep["press_hits_all_context_only"] = all(
                (h.get("source_role") == press_ingest.SOURCE_ROLE) for h in hits if isinstance(h, dict)
            )
        if interp_query:
            ihits = idx.search_interp(interp_query, k=5)
            rep["interp_query"] = interp_query
            rep["interp_hits"] = len(ihits)
            rep["interp_hits_all_non_normative"] = bool(ihits) and all(
                h.get("source_role") == expc_ingest.SOURCE_ROLE_OFFICIAL_INTERP and h.get("non_normative") is True
                for h in ihits
                if isinstance(h, dict)
            )
        if interp_law_key:
            lhits = idx.lookup_interp_by_law(interp_law_key, limit=5)
            rep["interp_law_lookup_key"] = interp_law_key
            rep["interp_law_lookup_hits"] = len(lhits)
        rep["active_version"] = getattr(idx, "_active_version", None)
    finally:
        close = getattr(idx, "close", None)
        if callable(close):
            close()
    return rep


def promote_build(build: Path, versions: Path, *, max_wrong: float, max_harmful: float) -> Path:
    return certify.promote(
        build_dir=build,
        versions_dir=versions,
        max_fail=0.05,
        audit_summary_path=build / "audit_summary.json" if (build / "audit_summary.json").exists() else None,
        max_harmful=max_harmful,
        max_wrong=max_wrong,
        prebuild_index=True,
        require_index=True,
    )


def write_manifest(out_root: Path, batch: str, entry: dict[str, Any], public_manifest: Path | None) -> None:
    cg.atomic_write_text(out_root / batch / "MANIFEST.json", json.dumps(entry, ensure_ascii=False, indent=2))
    if public_manifest is not None:
        data: dict[str, Any] = {}
        if public_manifest.exists():
            data = json.loads(public_manifest.read_text(encoding="utf-8"))
        data.setdefault("label", "서호성 개인 실험 도구 · 행정안전부 공식 서비스 아님")
        data.setdefault(
            "note",
            "대용량 정본(ledger·tags·view·index.db)은 git에 넣지 않고 로컬 runs/canonical/<batch>/versions/<ACTIVE>에 둔다. "
            "이 파일은 건수·관문·해시만 기록한다.",
        )
        data.setdefault("batches", {})[batch] = entry
        data["updated"] = datetime.now(certify.KST).isoformat(timespec="seconds")
        cg.atomic_write_text(public_manifest, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def _version_hashes(vdir: Path) -> dict[str, Any]:
    out = {}
    for name in ("tags.jsonl", "view.jsonl", "checks.jsonl", "press.jsonl", "interp.jsonl"):
        p = vdir / name
        if p.exists():
            out[name] = {"sha256": sha256_file(p), "rows": sum(1 for _ in open(p, encoding="utf-8"))}
    return out


def main() -> None:
    cg.use_utf8_stdio()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("tags", "press", "interp", "manifest", "dualcert"):
        p = sub.add_parser(name)
        p.add_argument("--batch", required=True)
        p.add_argument("--out-root", default="runs/canonical")
        p.add_argument("--public-manifest", default="data/governance/canonical_manifest.json")
        p.add_argument("--query", default="")
        p.add_argument("--schema-version", default="")
        p.add_argument("--max-harmful", type=float, default=0.05)
        p.add_argument("--max-wrong", type=float, default=0.10)
        p.add_argument("--gate-note", default="")
    pt = sub.choices["tags"]
    pt.add_argument("--src", required=True, help="ingest 빌드 폴더(tags/ledger/checks)")
    pt.add_argument("--filter", choices=FILTERS, default="all")
    pt.add_argument("--gate-id", default="")
    pt.add_argument("--audit-summary", default=None, help="harmful_rate/wrong_rate가 든 사후 감사 요약 JSON")
    pm = sub.choices["manifest"]
    pm.add_argument("--manifest", required=True, help="manifest_ready.json 경로")
    pm.add_argument("--manifest-key", required=True, help="매니페스트 내 batches 키")
    pm.add_argument("--clean-jsonl", default=None, help="정화 JSONL 경로 덮어쓰기(생략 시 매니페스트 동일 폴더의 clean_file)")
    pm.add_argument("--rows-jsonl", action="append", required=True, help="대응 원문 조문 풀 JSONL 경로(복수 지정 가능)")
    pm.add_argument("--filter", choices=FILTERS, default="all")
    pm.add_argument("--gate-id", default="")
    pdc = sub.choices["dualcert"]
    pdc.add_argument("--manifest", required=True, help="이중 인증 매니페스트(manifest_dual_certified*.json / manifest_ready_g3.json)")
    pdc.add_argument("--entry-key", default=None, help="매니페스트 안 배치 이름(생략 시 --batch)")
    pdc.add_argument("--clean-jsonl", default=None)
    pdc.add_argument("--rows-jsonl", action="append", required=True)
    pdc.add_argument("--filter", choices=FILTERS, default="mech_pass_cite_ok")
    pdc.add_argument("--gate-id", default="")
    pp = sub.choices["press"]
    pp.add_argument("--press-jsonl", required=True)
    pp.add_argument("--base", default="data/governance")
    pp.add_argument("--press-query", default="")
    pi_arg = sub.choices["interp"]
    pi_arg.add_argument("--results-jsonl", required=True, help="가드 통과 해석례 결과 JSONL(예: expc_v20_clean_passed_only.jsonl)")
    pi_arg.add_argument("--rows-jsonl", default=None, help="원문 결합 행 JSONL(--expc-db와 둘 중 하나는 필요: 결론 인용을 원문과 대조)")
    pi_arg.add_argument("--expc-db", default=None, help="원천 expc.db 경로(읽기 전용 원문·메타·약칭 보강)")
    pi_arg.add_argument("--lawids-db", default=None, help="법령 ID 마스터 lawids.db 경로(선택, 읽기 전용)")
    pi_arg.add_argument("--base", default="data/governance", help="규범층 기본 거버넌스 폴더(수정 없이 복사)")
    pi_arg.add_argument("--gate-id", default="")
    pi_arg.add_argument("--audit-summary", default=None, help="harmful_rate/wrong_rate가 든 사후 감사 요약 JSON")
    pi_arg.add_argument("--interp-query", default="", help="승격 후 expc_fts 검색 검증 질의")
    pi_arg.add_argument("--interp-law-key", default="", help="승격 후 법령/조문 양방향 링크 조회 검증 키")
    a = ap.parse_args()
    # A gate id is a claim that an audit passed, so it needs the audit behind it.
    if a.cmd in ("tags", "interp") and a.gate_id and not a.audit_summary:
        ap.error("--gate-id는 감사 통과 기록이므로 --audit-summary와 함께 지정해야 합니다.")
    if a.cmd in ("tags", "interp") and a.gate_id:
        claimed = json.loads(Path(a.audit_summary).read_text(encoding="utf-8"))
        if isinstance(claimed, dict) and claimed.get("audit_status") in ("not_measured", "partial"):
            ap.error("--audit-summary의 오류율이 미측정(null)이라 --gate-id(감사 통과 기록)를 붙일 수 없습니다.")

    out_root = Path(a.out_root)
    versions = out_root / a.batch / "versions"
    out_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=f".canon_{a.batch}_", dir=str(out_root)) as td:
        build = Path(td) / "build"
        if a.cmd == "tags":
            summary = json.loads(Path(a.audit_summary).read_text(encoding="utf-8")) if a.audit_summary else None
            stats = build_tag_batch(a.src, build, filter_mode=a.filter, gate_id=a.gate_id, audit_summary=summary)
        elif a.cmd == "manifest":
            stats, summary = build_manifest_batch(
                a.manifest,
                a.manifest_key,
                a.rows_jsonl,
                build,
                clean_jsonl_override=a.clean_jsonl,
                filter_mode=a.filter,
                gate_id=a.gate_id,
                max_harmful=a.max_harmful,
                max_wrong=a.max_wrong,
            )
        elif a.cmd == "dualcert":
            synth, origin = prepare_dualcert_manifest(
                a.manifest, a.batch, Path(td) / "dualcert",
                clean_jsonl_override=a.clean_jsonl, entry_key=a.entry_key,
            )
            stats, summary = build_manifest_batch(
                synth, a.batch, a.rows_jsonl, build,
                filter_mode=a.filter, gate_id=a.gate_id,
                max_harmful=a.max_harmful, max_wrong=a.max_wrong,
            )
            summary["dual_certification"] = origin
            summary["source"] = f"{origin['manifest_file']} ({origin['manifest_entry']}, {origin['audit']['round']})"
            stats["source_sha256"] = origin["original_sha256"]
            (build / "audit_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        elif a.cmd == "press":
            summary = None
            stats = build_press_batch(a.press_jsonl, a.base, build)
        else:
            summary = json.loads(Path(a.audit_summary).read_text(encoding="utf-8")) if a.audit_summary else None
            stats = build_interp_batch(
                a.results_jsonl,
                a.base,
                build,
                rows_jsonl=a.rows_jsonl,
                expc_db=a.expc_db,
                lawids_db=a.lawids_db,
                gate_id=a.gate_id,
                audit_summary=summary,
            )
        dest = promote_build(build, versions, max_wrong=a.max_wrong, max_harmful=a.max_harmful)
    ver = verify_version(
        dest,
        query=a.query,
        press_query=getattr(a, "press_query", ""),
        interp_query=getattr(a, "interp_query", ""),
        interp_law_key=getattr(a, "interp_law_key", ""),
    )
    entry = {
        "batch": a.batch,
        "kind": "tags" if a.cmd in ("manifest", "dualcert") else a.cmd,
        "schema_version": a.schema_version,
        "version": dest.name,
        "promoted_at": datetime.now(certify.KST).isoformat(timespec="seconds"),
        "filter": getattr(a, "filter", None),
        "gate_id": getattr(a, "gate_id", None) or (summary.get("gate_id") if isinstance(summary, dict) else None),
        "gate_note": a.gate_note,
        "audit_summary": summary,
        "gates": {"max_fail": 0.05, "max_harmful": a.max_harmful, "max_wrong": a.max_wrong},
        "build_stats": stats,
        "files": _version_hashes(dest),
        "runtime_check": ver,
    }
    write_manifest(out_root, a.batch, entry, Path(a.public_manifest) if a.public_manifest else None)
    print(json.dumps(entry, ensure_ascii=False, indent=2)[:6000])


if __name__ == "__main__":
    main()
