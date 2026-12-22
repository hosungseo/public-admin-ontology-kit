#!/usr/bin/env python3
"""외부 인증 장부(certifications.jsonl) + 회-1(소관부처 회신 우선) + 원자적 ACTIVE 승격.

마크다운 중간 파일 의존성을 제거하고 JSONL 단일 진실 원천(SSOT) 위에서 동작한다.
서호성 개인 실험 도구 · 행정안전부 공식 서비스 아님.

주요 설계 특징:
  1. 외부 경로 의존성 제거 → governance.citation_guard 직접 사용
  2. 조문·단위 삭제 시(now_sha is None / unit is None) stale 강등 누락 수정(원문 줄·~회신 줄 모두)
  3. tier_g certify 이후 재빌드에서 값이 바뀌거나 태그가 빠져도 ~회신 골드 줄을 생성해 골드 증발 방지
  4. add() --category 지원(카테고리 간 태그ID 충돌 방지), checks 키에 category 포함
  5. 사람 판정자 간 다른 값 인증 시 덮어쓰기 대신 contested(양쪽 보존) 처리
  6. rejected 항목이 원문 개정 시 stale로 승격되지 않도록 고정
  7. certifications.jsonl 쓰기 시 fcntl.flock 배타 락 적용 및 --agency-fields dict 검증
  8. promote()에 감사·검증 관문(100% draft 승격 차단, 선택적 audit_summary H/틀림 비율 검사) 추가,
     공백 없는 고유 버전명 및 고유 임시 파일 기반 원자적 ACTIVE 전환

상태 사다리:
  certified_g   소관부처 회신으로 확인(tier G)                 ┐ certified=True
  reviewed      사람이 이 값을 인증                            ┘
  checked       기계 대조 pass/warn + value=ok + cite_check=sufficient
  contested     CONFLICT 열림 또는 사람 판정자 간 다른 값 인증
  stale         인증·회신 뒤 원문 해시 변경 또는 근거 단위 삭제
  overridden    회신이 다른 값을 골드로 정해 밀려난 원문 판정(회-1, 기록 보존)
  draft         LLM 초안 또는 기계 대조 실패/검증 미통과
  rejected      사람/기관이 이 값을 기각(서빙 노출 금지)
  out_of_scope  범위 밖(서빙 노출 금지)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import shutil
import sys
import uuid
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

try:
    from . import citation_guard as cg
except ImportError:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import citation_guard as cg  # type: ignore[no-redef]

KST = timezone(timedelta(hours=9))

RANK: dict[str, int] = {
    "certified_g": 7,
    "reviewed": 6,
    "checked": 5,
    "contested": 4,
    "stale": 3,
    "overridden": 2,
    "draft": 1,
    "pending_agency_reply": 1,
    "rejected": 0,
    "out_of_scope": 0,
}
CERTIFIED = {"reviewed", "certified_g"}
# 회-2: 사업이 중단·폐지된 경우 stale로 고정하는 서비스 상태값
STALE_SERVICE_STATUSES = frozenset({"discontinued"})
ALLOWED_SERVICE_STATUSES = frozenset({"active", "discontinued"})
VERIFIED_STATES = {"checked", "reviewed", "certified_g"}
INQUIRY_META_KEYS = frozenset({
    "question_summary",
    "agency_name",
    "dept_name",
    "target_works",
    "basis_units",
})
ALLOWED_DECISIONS = (
    "certify",
    "reject",
    "dispute",
    "supplement",
    "pending_agency_reply",
    "out_of_scope",
)


def strip_inquiry_meta(fields: dict[str, Any] | None) -> dict[str, Any]:
    """질의 관리용 메타데이터 5종을 온톨로지 fields에서 제거한다(P0-1.2)."""
    if not isinstance(fields, dict):
        return {}
    return {k: v for k, v in fields.items() if k not in INQUIRY_META_KEYS}


def format_agency_cite(ref: Any, agency_answer: Any, by: Any = "") -> str:
    """회-1 서빙 1차 근거 문자열('ref: INQ-xxx | <회신 요지>')을 표준 형식으로 조합한다(P1-2)."""
    r = str(ref or "").strip()
    ans = str(agency_answer or "").strip()
    b = str(by or "").strip()
    if r and ans:
        if ans.startswith(f"ref: {r}") or f"ref: {r} " in ans or f"ref: {r}|" in ans:
            return ans
        return f"ref: {r} | {ans}"
    if ans:
        return ans
    if r:
        return f"ref: {r}" + (f" ({b})" if b else "")
    return ""


def _is_singleton_category(category: str, unit_key: str | None = None) -> bool:
    if category.startswith("g24.") or str(unit_key or "").startswith("G24:"):
        return True
    spec = cg.get_schema_spec(category)
    if spec and isinstance(spec.get("slot_key"), dict):
        return spec["slot_key"].get("mode") == "singleton"
    return False


def make_identity(
    category: str,
    tag_id: str,
    semantic_key: str | None = None,
    unit_key: str | None = None,
) -> str:
    """재빌드에도 유지되는 원천 식별자를 생성한다.

    semantic_key와 unit_key가 있으면 순번 대신 의미 키 기반으로 생성하고,
    없으면 기존 '<category>::<tag_id 본체>' 규격을 따른다.
    """
    if semantic_key and unit_key:
        return f"{category}::{unit_key}::{semantic_key}"
    base = (tag_id or "").split("~")[0]
    return f"{category}::{base}"


def tag_identity(tag: dict[str, Any]) -> str:
    if tag.get("identity"):
        return str(tag["identity"])
    return make_identity(
        str(tag.get("category") or tag.get("task") or ""),
        str(tag.get("tag_id") or tag.get("id") or ""),
        semantic_key=tag.get("semantic_key"),
        unit_key=tag.get("unit_key"),
    )


def value_hash(fields: dict[str, Any] | None) -> str:
    normalized = {str(k): cg.qnorm(json.dumps(v, ensure_ascii=False, sort_keys=True) if isinstance(v, (dict, list)) else str(v))
                  for k, v in sorted((fields or {}).items())}
    body = json.dumps(normalized, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()[:16]


def load_jsonl(
    path: str | Path | None,
    *,
    allow_missing: bool = False,
    recover_corrupt: bool = False,
) -> list[dict[str, Any]]:
    return cg.load_jsonl(path, allow_missing=allow_missing, recover_corrupt=recover_corrupt)


def _ts_sort_key(raw_ts: Any) -> tuple[int, float, str]:
    s = str(raw_ts or "").strip()
    if not s:
        return (0, 0.0, "")
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=KST)
        return (1, dt.timestamp(), s)
    except ValueError:
        return (0, 0.0, s)


def sort_tier_g(certs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """복수 tier_g 회신을 answered_at(없으면 at) 타임스탬프 오름차순(동률 시 기록 순)으로 정렬한다."""
    indexed = list(enumerate(certs))
    indexed.sort(key=lambda pair: (_ts_sort_key(pair[1].get("answered_at") or pair[1].get("at")), pair[0]))
    return [c for _, c in indexed]


def _normalize_tag_record(raw: dict[str, Any]) -> dict[str, Any]:
    """다양한 JSONL 태그 스키마(거버넌스 형식·schematag 형식)를 표준 내부 dict로 맞춘다."""
    tag_id = str(raw.get("tag_id") or raw.get("id") or "")
    category = str(raw.get("category") or raw.get("task") or "")
    fields = raw.get("fields")
    if fields is None:
        val = raw.get("value")
        fields = val if isinstance(val, dict) else ({"value": val} if val is not None and raw.get("audit_value") is not None else {})
    cite = raw.get("cite") if raw.get("cite") is not None else raw.get("q", "")
    # 감사 결과 value/cite_check는 명시적 audit_value 또는 문자열 value에서 읽음
    audit_val = raw.get("audit_value")
    if audit_val is None:
        audit_val = raw.get("value") if isinstance(raw.get("value"), str) else "pending"
    cite_check = raw.get("cite_check", "pending")
    rec = {
        "tag_id": tag_id,
        "identity": tag_identity({**raw, "tag_id": tag_id, "category": category}),
        "category": category,
        "unit_key": raw.get("unit_key"),
        "fields": dict(fields) if isinstance(fields, dict) else {},
        "cite": cite if isinstance(cite, str) else cg.join_spans(cite),
        "source": str(raw.get("source") or ""),
        "value": str(audit_val),
        "cite_check": str(cite_check),
        "line": raw.get("line", "TAG"),
        "conflict": bool(raw.get("conflict", False)),
    }
    for meta_k in ("scope", "region", "procedure_ctx", "gov24_section"):
        if raw.get(meta_k):
            rec[meta_k] = raw[meta_k]
    return rec


def read_tags_jsonl(path: str | Path) -> tuple[list[dict[str, Any]], set[str]]:
    """JSONL 태그 파일에서 태그 목록과 열린 CONFLICT 식별자 집합을 읽는다."""
    tags: list[dict[str, Any]] = []
    conflicts: set[str] = set()
    for raw in cg.iter_jsonl(path):
        if raw.get("kind") == "CONFLICT" or raw.get("line") == "CONFLICT":
            conflicts.add(tag_identity(raw))
            continue
        t = _normalize_tag_record(raw)
        if t["conflict"]:
            conflicts.add(t["identity"])
        tags.append(t)
    return tags, conflicts


def append_cert_record(cert_path: str | Path, rec: dict[str, Any]) -> None:
    """외부 사이드카 배타 락(.certifications.jsonl.lock) 및 불완전 꼬리 복구로 1줄 추가한다(P0-7.1)."""
    cg.append_jsonl_locked(cert_path, rec)


def _find_ledger_unit_streaming(
    ledger_path: str | Path,
    tag_id: str,
    unit_key: str | None = None,
) -> dict[str, Any] | None:
    """add_certification 시 장부 전량을 RAM에 적재하지 않고 O(1) 메모리로 대상 단위를 찾는다(P0-6.1)."""
    cand_keys: set[str] = set()
    cand_articles: list[tuple[str, str]] = []
    if unit_key:
        uk_s = str(unit_key).strip()
        if uk_s:
            cand_keys.add(uk_s)
    base = (tag_id or "").split("~")[0].strip()
    if base:
        cand_keys.add(base)
        if "::" in base:
            segs = base.split("::")
            if len(segs) >= 2 and segs[1]:
                cand_keys.add(segs[1])
        parts = base.split("/")
        if len(parts) >= 3:
            cand_keys.add("/".join([parts[0], parts[1], cg.unit_label(parts[2])]))
            cand_keys.add("/".join([parts[0], parts[1], cg.canonical_loc(parts[2])]))
        elif len(parts) >= 2 and parts[0].startswith("G24:"):
            cand_keys.add("/".join([parts[0], cg.unit_label(parts[1])]))

    for s in (str(unit_key or "").strip(), base):
        if not s:
            continue
        m_sid = cg._SCHEMATAG_ID_RE.match(s)
        if m_sid and m_sid.group(3):
            art_c = m_sid.group(3).strip()
            if not art_c.startswith("제"):
                art_c = f"제{art_c}"
            cand_articles.append((f"{m_sid.group(1)}:{m_sid.group(2)}", art_c))
        elif "/" in s:
            sp = s.split("/")
            if len(sp) == 2 and ":" in sp[0]:
                cand_articles.append((sp[0], sp[1]))

    human_hit: dict[str, Any] | None = None
    article_hit: dict[str, Any] | None = None
    cand_art_set = set(cand_articles)
    for r in cg.iter_jsonl(ledger_path):
        if cg.is_non_binding_row(r):
            continue
        rk = r.get("unit_key")
        if rk in cand_keys:
            return r
        if human_hit is None and r.get("human_key") in cand_keys:
            human_hit = r
        if article_hit is None and cand_art_set and (r.get("doc", ""), r.get("article", "")) in cand_art_set:
            article_hit = r
    return human_hit or article_hit


def _fold_tier_g_history(g_sorted: list[dict[str, Any]]) -> dict[str, Any]:
    """동일 identity의 시간순 tier_g 회신 이력을 누적 병합(fold)한다(P0-1.3).

    - 연속 부분 회신(1차 dispute 후 2차 supplement 등)을 초기 오답으로 되돌리지 않고 누적 병합한다.
    - tier_g reject는 해당 value_hash만 차단하며, 다른 value_hash를 가진 이전 유효 ~회신 골드를 보존한다.
    - out_of_scope는 identity 전체를 범위 밖으로 고정한다(P2-3).
    - service_status는 마지막으로 명시된 값을 이어받는다. 중단(discontinued)은 active를 명시한 회신만 푼다(회-2).
    """
    rejected_vhs: dict[str, dict[str, Any]] = {}
    out_of_scope_cert: dict[str, Any] | None = None
    gold_fields: dict[str, Any] | None = None
    gold_cert: dict[str, Any] | None = None
    gold_missing_af: bool = False
    gold_cites: list[str] = []
    service_cert: dict[str, Any] | None = None

    for c in g_sorted:
        dec = c.get("decision")
        if c.get("service_status"):
            service_cert = c
        if dec == "out_of_scope":
            out_of_scope_cert = c
            gold_fields = None
            gold_cert = None
            gold_missing_af = False
            gold_cites.clear()
        elif dec == "reject":
            rvh = str(c.get("value_hash") or "")
            if rvh:
                rejected_vhs[rvh] = c
            if gold_fields is not None and (not rvh or value_hash(gold_fields) == rvh):
                gold_fields = None
                gold_cert = None
                gold_missing_af = False
                gold_cites.clear()
        elif dec == "certify":
            out_of_scope_cert = None
            base_f = strip_inquiry_meta(c.get("fields"))
            if base_f or gold_fields is None:
                gold_fields = dict(base_f) if base_f else dict(gold_fields or {})
            if gold_fields is not None:
                rejected_vhs.pop(value_hash(gold_fields), None)
            gold_cert = c
            gold_missing_af = False
            ac = format_agency_cite(c.get("ref"), c.get("agency_answer"), c.get("by"))
            if ac and ac not in gold_cites:
                gold_cites.append(ac)
        elif dec in ("dispute", "supplement"):
            out_of_scope_cert = None
            af = c.get("agency_fields")
            base_f = strip_inquiry_meta(c.get("fields"))
            if not isinstance(af, dict) or not af:
                if gold_fields is None:
                    gold_missing_af = True
                    gold_cert = c
            else:
                clean_af = strip_inquiry_meta(af)
                if gold_fields is not None:
                    gold_fields = {**base_f, **gold_fields, **clean_af}
                else:
                    gold_fields = {**base_f, **clean_af}
                gold_cert = c
                gold_missing_af = False
                rejected_vhs.pop(value_hash(gold_fields), None)
            ac = format_agency_cite(c.get("ref"), c.get("agency_answer"), c.get("by"))
            if ac and ac not in gold_cites:
                gold_cites.append(ac)

    # 회-2: the last explicit service_status holds until a later reply states another one.
    if gold_cert is not None and service_cert is not None:
        gold_cert = {**gold_cert, "service_status": service_cert["service_status"]}

    return {
        "out_of_scope_cert": out_of_scope_cert,
        "rejected_vhs": rejected_vhs,
        "gold_fields": gold_fields,
        "gold_cert": gold_cert,
        "service_cert": service_cert,
        "gold_missing_af": gold_missing_af,
        "agency_cite": " / ".join(gold_cites),
    }


def _update_inquiry_answered(
    inquiries_path: Path | None,
    inq_id: str,
    answered_at: str | None,
    linked_identity: str,
    status: str = "answered",
    keep_stale: bool = False,
) -> None:
    if not inquiries_path or not inq_id or not inquiries_path.exists():
        return
    with cg.file_lock(cg.sidecar_lock_path(inquiries_path), shared=False):
        inq_rows = cg.load_jsonl(inquiries_path, allow_missing=True)
        changed = False
        for p in inq_rows:
            if str(p.get("inq_id") or "") == inq_id:
                if p.get("status") != status and not (keep_stale and p.get("status") == "stale"):
                    p["status"] = status
                    changed = True
                if answered_at and p.get("answered_at") != answered_at:
                    p["answered_at"] = answered_at
                    changed = True
                linked = list(p.get("linked_gold_identities") or [])
                if linked_identity and linked_identity not in linked:
                    linked.append(linked_identity)
                    p["linked_gold_identities"] = linked
                    changed = True
        if changed:
            cg.atomic_write_jsonl(inquiries_path, inq_rows)


def add_certification(
    cert_path: str | Path,
    ledger_path: str | Path,
    tags_path: str | Path,
    tag_id: str,
    decision: str,
    level: str,
    by: str,
    category: str | None = None,
    ref: str = "",
    note: str = "",
    agency_answer: str = "",
    agency_fields: dict[str, Any] | str | None = None,
    answered_at: str | None = None,
    target_identity: str | None = None,
    inquiries_path: str | Path | None = None,
    service_status: str | None = None,
) -> dict[str, Any]:
    """인증 장부에 결정 1건을 추가하고 저장된 레코드를 반환한다.

    service_status='discontinued'(회-2)는 사업 중단을 소관기관이 답변(tier_g)으로 알린 경우에만 쓰며,
    해당 회신 골드는 원문 해시와 무관하게 stale로 고정되고 inquiries.jsonl 상태도 'stale'로 갱신된다.
    """
    if decision not in ALLOWED_DECISIONS:
        raise ValueError(f"허용되지 않는 decision: {decision}")
    if level not in ("reviewed", "tier_g"):
        raise ValueError(f"허용되지 않는 level: {level}")
    if service_status is not None and service_status != "":
        if service_status not in ALLOWED_SERVICE_STATUSES:
            raise ValueError(f"허용되지 않는 service_status: {service_status}")
        if level != "tier_g" or decision == "pending_agency_reply":
            raise ValueError("service_status는 소관기관 회신(tier_g, 대기 제외) 결정에만 지정할 수 있습니다(회-2).")
    else:
        service_status = None

    parsed_agency_fields: dict[str, Any] | None = None
    if agency_fields is not None and agency_fields != "":
        if isinstance(agency_fields, str):
            loaded = json.loads(agency_fields)
            if not isinstance(loaded, dict):
                raise ValueError("--agency-fields는 JSON 객체(dict)여야 합니다.")
            parsed_agency_fields = loaded
        elif isinstance(agency_fields, dict):
            parsed_agency_fields = dict(agency_fields)
        else:
            raise ValueError("agency_fields는 dict 또는 JSON 문자열이어야 합니다.")

    if decision == "certify" and parsed_agency_fields:
        raise ValueError(
            "decision='certify'일 때는 비어 있지 않은 agency_fields를 함께 지정할 수 없습니다. "
            "값을 정정·보충하려면 decision='dispute' 또는 'supplement'를 사용하세요(P0-1.4)."
        )

    if decision in ("dispute", "supplement"):
        if not isinstance(parsed_agency_fields, dict) or not parsed_agency_fields:
            raise ValueError(f"decision={decision!r}일 때는 비어 있지 않은 agency_fields(dict) 입력이 필수입니다(회-1).")
        parsed_agency_fields = strip_inquiry_meta(parsed_agency_fields)
        if not parsed_agency_fields:
            raise ValueError("agency_fields에 질의 메타 키 외의 유효한 온톨로지 필드가 없습니다.")

    # 1) tags.jsonl 스트리밍 조회(O(1) RAM)
    matches: list[dict[str, Any]] = []
    explicit_target_tag: dict[str, Any] | None = None
    for raw in cg.iter_jsonl(tags_path):
        if raw.get("kind") == "CONFLICT" or raw.get("line") == "CONFLICT":
            continue
        tnorm = _normalize_tag_record(raw)
        if target_identity and tnorm["identity"] == target_identity:
            explicit_target_tag = tnorm
        if (tnorm["tag_id"] == tag_id or tnorm["identity"] == tag_id) and (
            not category or tnorm["category"] == category
        ):
            matches.append(tnorm)

    eff_inquiries_path: Path | None = None
    if inquiries_path is not None:
        eff_inquiries_path = Path(inquiries_path)
    else:
        cand_pp = Path(cert_path).parent / "inquiries.jsonl"
        if cand_pp.exists():
            eff_inquiries_path = cand_pp

    resolved_inquiry_inq_id = ""
    prior_certs_for_ident: list[dict[str, Any]] = []

    if len(matches) > 1:
        cats = sorted({m["category"] for m in matches})
        raise ValueError(f"태그 {tag_id!r}가 여러 카테고리에 존재합니다({cats}). --category를 지정하세요.")

    if len(matches) == 1:
        t = dict(matches[0])
        if target_identity:
            t["identity"] = target_identity
        t["fields"] = strip_inquiry_meta(t.get("fields"))
    else:
        # 2) tags.jsonl에 없으면 certifications.jsonl(pending_agency_reply) 및 inquiries.jsonl에서 질의(INQ-xxx 등) 조회(P0-1.1)
        existing_certs = cg.load_jsonl(cert_path, allow_missing=True, recover_corrupt=True)
        cert_matches = [
            c for c in existing_certs
            if (c.get("tag_id") == tag_id or c.get("ref") == tag_id or c.get("identity") == tag_id)
            and (not category or c.get("category") == category)
        ]
        inq_matches: list[dict[str, Any]] = []
        if eff_inquiries_path and eff_inquiries_path.exists():
            for p in cg.iter_jsonl(eff_inquiries_path, allow_missing=True):
                if str(p.get("inq_id") or "") == tag_id and (not category or p.get("category") == category):
                    inq_matches.append(p)

        if not cert_matches and not inq_matches:
            raise ValueError(f"태그 {tag_id!r}(category={category!r})를 찾을 수 없습니다.")

        cats_found = sorted(
            {str(c.get("category") or "") for c in cert_matches if c.get("category")}
            | {str(p.get("category") or "") for p in inq_matches if p.get("category")}
        )
        if len(cats_found) > 1 and not category:
            raise ValueError(f"질의/인증 {tag_id!r}가 여러 카테고리에 존재합니다({cats_found}). --category를 지정하세요.")

        eff_cat = category or (cats_found[0] if cats_found else "")
        inq_rec = inq_matches[-1] if inq_matches else None
        base_cert = cert_matches[-1] if cert_matches else None
        eff_uk = (
            (explicit_target_tag.get("unit_key") if explicit_target_tag else None)
            or (base_cert.get("unit_key") if base_cert else None)
            or (inq_rec.get("primary_unit_key") if inq_rec else None)
        )
        eff_hk = (
            (base_cert.get("human_key") if base_cert else None)
            or (inq_rec.get("primary_human_key") if inq_rec else None)
        )
        resolved_inquiry_inq_id = (
            (str(inq_rec.get("inq_id")) if inq_rec and inq_rec.get("inq_id") else "")
            or (str(base_cert.get("ref")) if base_cert and base_cert.get("ref") else "")
            or tag_id
        )
        if not ref:
            ref = resolved_inquiry_inq_id

        # 대상 identity 결정: --target-identity > linked_gold_identities(단일) > 1:1 G24/단일슬롯 자동 매칭 > 기존 질의 identity
        linked_idents = list(inq_rec.get("linked_gold_identities") or []) if inq_rec else []
        chosen_ident = target_identity or (linked_idents[0] if len(linked_idents) == 1 else None)
        bound_tag = explicit_target_tag

        if not chosen_ident and eff_cat and eff_uk and _is_singleton_category(eff_cat, str(eff_uk)):
            unit_tags: list[dict[str, Any]] = []
            for raw in cg.iter_jsonl(tags_path):
                if raw.get("kind") == "CONFLICT" or raw.get("line") == "CONFLICT":
                    continue
                tn = _normalize_tag_record(raw)
                if tn["category"] == eff_cat and tn.get("unit_key") == eff_uk:
                    unit_tags.append(tn)
            if len(unit_tags) == 1:
                bound_tag = unit_tags[0]
                chosen_ident = bound_tag["identity"]
            elif len(unit_tags) > 1:
                cands = [u["identity"] for u in unit_tags]
                raise ValueError(
                    f"질의 {tag_id!r} 대상 단위({eff_uk})에 여러 태그가 있습니다({cands}). --target-identity를 지정하세요."
                )
            else:
                chosen_ident = f"{eff_cat}::{eff_uk}::_"
        elif chosen_ident and bound_tag is None:
            for raw in cg.iter_jsonl(tags_path):
                if raw.get("kind") == "CONFLICT" or raw.get("line") == "CONFLICT":
                    continue
                tn = _normalize_tag_record(raw)
                if tn["identity"] == chosen_ident:
                    bound_tag = tn
                    break

        if not chosen_ident:
            # 이전 비-대기 tier_g 결정이 이미 부여한 identity가 있으면 우선 승계
            answered_prev = [
                c for c in cert_matches if c.get("decision") != "pending_agency_reply" and c.get("identity")
            ]
            if answered_prev:
                chosen_ident = str(answered_prev[-1]["identity"])
            elif base_cert and base_cert.get("identity"):
                chosen_ident = str(base_cert["identity"])
            else:
                chosen_ident = f"{eff_cat}::{eff_uk or tag_id}::{tag_id}"

        if not eff_uk and "::" in chosen_ident:
            segs = chosen_ident.split("::")
            if len(segs) >= 2:
                eff_uk = segs[1]

        prior_certs_for_ident = [
            c for c in existing_certs
            if c.get("identity") == chosen_ident
            and c.get("level") == "tier_g"
            and c.get("decision") != "pending_agency_reply"
        ]
        prior_fold = _fold_tier_g_history(sort_tier_g(prior_certs_for_ident)) if prior_certs_for_ident else None
        clean_base_fields = (
            dict(prior_fold["gold_fields"])
            if (prior_fold and prior_fold.get("gold_fields"))
            else (
                strip_inquiry_meta(bound_tag.get("fields"))
                if bound_tag is not None
                else strip_inquiry_meta(base_cert.get("fields") if base_cert else {})
            )
        )
        if decision == "certify" and not clean_base_fields:
            raise ValueError(
                f"질의 {tag_id!r}에는 기존 추출 온톨로지 fields가 없으므로 decision='certify'로 빈 값을 확정할 수 없습니다. "
                "회신 구조화 값(--agency-fields)과 함께 decision='dispute' 또는 'supplement'를 사용하세요."
            )
        eff_cite = (
            (bound_tag.get("cite") if bound_tag else "")
            or (base_cert.get("cite") if base_cert else "")
            or ""
        )
        t = {
            "tag_id": bound_tag["tag_id"] if bound_tag is not None else tag_id,
            "identity": chosen_ident,
            "category": eff_cat,
            "unit_key": eff_uk,
            "human_key": eff_hk,
            "fields": clean_base_fields,
            "cite": eff_cite,
        }

    # 동일 identity에 이미 확정된 tier_g 부분 회신이 있으면 연속 부분 회신 유실 방지를 위해 base fields를 fold 값으로 보강(P0-1.3)
    if not prior_certs_for_ident and Path(cert_path).exists():
        prior_g = [
            c for c in cg.iter_jsonl(cert_path, allow_missing=True, recover_corrupt=True)
            if c.get("identity") == t["identity"]
            and c.get("level") == "tier_g"
            and c.get("decision") != "pending_agency_reply"
        ]
        if prior_g and decision in ("supplement", "dispute"):
            folded = _fold_tier_g_history(sort_tier_g(prior_g))
            if folded.get("gold_fields"):
                t["fields"] = {**t["fields"], **folded["gold_fields"]}

    if (
        cg.is_non_binding_key(t.get("unit_key"))
        or cg.is_non_binding_key(t.get("tag_id"))
        or cg.is_non_binding_key(t.get("identity"))
    ):
        raise ValueError("비구속 보충 컨텍스트(PRESS/context_only)는 인증(Layer 3) 대상이 될 수 없습니다.")

    unit = _find_ledger_unit_streaming(ledger_path, t["tag_id"], unit_key=t.get("unit_key"))
    now_iso = datetime.now(KST).isoformat(timespec="seconds")
    w_secs = cg.effective_watched_sections(t["category"], unit=unit, cite=t.get("cite"))
    watched_sha = cg.unit_watched_sha(unit, t["category"], watched_sections=w_secs) if w_secs else None
    eff_answered_at = answered_at or (now_iso if (level == "tier_g" and decision != "pending_agency_reply") else None)
    rec: dict[str, Any] = {
        "identity": t["identity"],
        "tag_id": t["tag_id"],
        "category": t["category"],
        "decision": decision,
        "level": level,
        "by": by,
        "ref": ref,
        "note": note,
        "agency_answer": agency_answer,
        "agency_fields": parsed_agency_fields,
        "fields": t["fields"],
        "cite": t["cite"],
        "value_hash": value_hash(t["fields"]),
        "unit_key": unit["unit_key"] if unit else t.get("unit_key"),
        "unit_sha": unit["sha"] if unit else None,
        "watched_sha": watched_sha,
        "answered_at": eff_answered_at,
        "rules": sorted(set(re.findall(r"[가-힣]-\d+", note or ""))),
        "at": now_iso,
    }
    if w_secs and watched_sha is not None:
        rec["watched_sections"] = w_secs
    if t.get("human_key") or (unit and unit.get("human_key")):
        rec["human_key"] = t.get("human_key") or (unit.get("human_key") if unit else None)
    if resolved_inquiry_inq_id:
        rec["inquiry_id"] = resolved_inquiry_inq_id
    if service_status:
        rec["service_status"] = service_status
    append_cert_record(cert_path, rec)

    if level == "tier_g" and decision != "pending_agency_reply":
        inq_to_mark = resolved_inquiry_inq_id or ref
        if inq_to_mark:
            _update_inquiry_answered(
                eff_inquiries_path,
                inq_to_mark,
                eff_answered_at,
                t["identity"],
                status="stale" if service_status in STALE_SERVICE_STATUSES else "answered",
                keep_stale=not service_status,
            )

    return rec


def _check_staleness(
    cert: dict[str, Any],
    unit: dict[str, Any] | None,
    service_cert: dict[str, Any] | None = None,
) -> tuple[bool, str]:
    """인증 시점의 원문 해시(G24는 watched_sha 우선)와 현재 장부 상태를 비교한다.

    조문/단위가 삭제돼 장부에 없으면(unit is None) unit_sha 유무와 무관하게 반드시 stale로 판정한다.
    """
    ts_label = cert.get("answered_at") or cert.get("at", "")
    if str(cert.get("service_status") or "") in STALE_SERVICE_STATUSES:
        # 회-2: 사업이 중단·폐지되면 원문 해시와 무관하게 stale로 고정한다.
        src = service_cert or cert
        ts_label = src.get("answered_at") or src.get("at", "")
        return True, (
            f"{ts_label} 소관기관 회신({src.get('ref') or src.get('by') or ''})으로 "
            f"사업 중단(service_status={cert.get('service_status')})"
        )
    if unit is None:
        return True, f"{ts_label} 인증의 근거 단위({cert.get('unit_key') or cert.get('tag_id')})가 현재 장부에서 삭제됨"

    saved_watched = cert.get("watched_sha")
    cat = str(cert.get("category") or "")
    if saved_watched:
        saved_secs = cert.get("watched_sections")
        w_secs = (
            [str(x) for x in saved_secs if str(x).strip()]
            if isinstance(saved_secs, list) and saved_secs
            else cg.watched_sections_for_category(cat)
        )
        now_watched = cg.unit_watched_sha(unit, cat, watched_sections=w_secs)
        if now_watched is not None:
            if now_watched != saved_watched:
                return True, f"{ts_label} 인증 뒤 감시 섹션 원문이 바뀜({saved_watched}→{now_watched})"
            return False, ""

    saved_sha = cert.get("unit_sha")
    if not saved_sha:
        return False, ""
    now_sha = unit.get("sha")
    if not now_sha or now_sha != saved_sha:
        return True, f"{ts_label} 인증 뒤 원문이 바뀜({saved_sha}→{now_sha})"
    return False, ""


def decide(
    tag: dict[str, Any],
    check: dict[str, Any] | None,
    certs: list[dict[str, Any]],
    conflicts: set[str],
    led: cg.EvidenceLedger,
    *,
    contested_out: list[dict[str, Any]] | None = None,
) -> tuple[str, list[str], dict[str, Any] | None]:
    """태그 1건의 상태(state), 이유(why), 적용된 인증 레코드(cert)를 계산한다."""
    ident = tag["identity"]
    if (
        cg.is_non_binding_key(tag.get("unit_key"))
        or cg.is_non_binding_key(tag.get("tag_id"))
        or cg.is_non_binding_key(ident)
        or cg.is_non_binding_row(tag)
    ):
        return "out_of_scope", ["비구속 보충 컨텍스트(PRESS/context_only)는 구속력 있는 태그·인증 대상이 아님"], None
    vh = value_hash(tag["fields"])
    unit = led.unit_for_tag(tag["tag_id"], unit_key=tag.get("unit_key"))
    if certs and all(c.get("identity") == ident for c in certs):
        mine = certs
    else:
        mine = [c for c in certs if c.get("identity") == ident]

    if mine:
        g_pending = [c for c in mine if c.get("decision") == "pending_agency_reply"]
        g = [c for c in mine if c.get("level") == "tier_g" and c.get("decision") != "pending_agency_reply"]
        pending_notes = [
            f"소관부처 회신 대기 중({c.get('ref') or c.get('by')})"
            for c in g_pending[-1:]
        ]
        if g:
            # 회-1: 소관부처 회신(tier_g) 시간순 누적 병합(fold) 적용(P0-1.3)
            g_sorted = sort_tier_g(g)
            folded = _fold_tier_g_history(g_sorted)
            kept = [
                f"원문 판정 기록 보존: {c['by']} {c['decision']}({c.get('at', '')})"
                for c in mine
                if c.get("level") != "tier_g"
            ]
            oos_cert = folded["out_of_scope_cert"]
            if oos_cert is not None:
                oos_ts = oos_cert.get("answered_at") or oos_cert.get("at", "")
                return "out_of_scope", [f"{oos_cert['by']} 범위 밖 판정({oos_ts})"] + kept, oos_cert

            rej_vhs: dict[str, dict[str, Any]] = folded["rejected_vhs"]
            if vh in rej_vhs:
                rc = rej_vhs[vh]
                rc_ts = rc.get("answered_at") or rc.get("at", "")
                return "rejected", [f"{rc['by']} 회신 기각({rc_ts})"] + kept, rc

            gold_cert = folded["gold_cert"]
            if gold_cert is not None:
                last_ts = gold_cert.get("answered_at") or gold_cert.get("at", "")
                is_stale, stale_msg = _check_staleness(gold_cert, unit, folded["service_cert"])
                gold_fields = folded["gold_fields"]
                gold_vh = value_hash(gold_fields) if gold_fields is not None else None
                if (
                    folded["gold_missing_af"]
                    or gold_cert["decision"] in ("dispute", "supplement")
                    or gold_vh != vh
                ):
                    ov_why = [f"회-1 회신 우선: 회신({gold_cert.get('ref') or gold_cert['by']}) 골드 값이 우선함"]
                    if is_stale:
                        ov_why.append(stale_msg)
                    return "overridden", ov_why + kept, gold_cert
                if is_stale:
                    return "stale", [stale_msg] + kept, gold_cert
                if check and check.get("mech") == "fail":
                    return (
                        "draft",
                        [f"기계 대조 실패로 회신 인증 보류: {gold_cert['by']}({last_ts})"]
                        + list(check.get("issues") or [])
                        + kept,
                        gold_cert,
                    )
                return "certified_g", [f"{gold_cert['by']} 회신 인증({last_ts})"] + kept, gold_cert

            last_rej = g_sorted[-1]
            last_ts = last_rej.get("answered_at") or last_rej.get("at", "")
            why_prefix = [f"이전 값 기각 기록 보존: {last_rej['by']}({last_ts})"] + kept
        else:
            # 사람 판정(reviewed)만 존재하거나 회신 대기(pending_agency_reply)만 존재하는 경우
            non_pending = [c for c in mine if c.get("decision") != "pending_agency_reply"]
            if not non_pending and g_pending:
                return "pending_agency_reply", pending_notes, g_pending[-1]

            latest_by_reviewer: dict[str, dict[str, Any]] = {}
            for c in non_pending:
                latest_by_reviewer[c.get("by") or "unknown"] = c
            last = non_pending[-1]

            # 0) identity 범위 밖 판정(out_of_scope)은 재추출 값이 바뀌어도 부활하지 않음(P2-3)
            oos_human = [c for c in latest_by_reviewer.values() if c.get("decision") == "out_of_scope"]
            if oos_human:
                oc = oos_human[-1]
                return "out_of_scope", [f"{oc['by']} 범위 밖 판정({oc.get('at', '')}): {oc.get('note') or 'out_of_scope'}"] + pending_notes, oc

            # 1) 판정자별 현행 원문(비-stale) certify 및 동일 값 reject 수집(P2-2)
            active_certifies = [
                c for c in latest_by_reviewer.values() if c["decision"] == "certify"
            ]
            fresh_certifies: list[dict[str, Any]] = []
            for c in active_certifies:
                st, _ = _check_staleness(c, unit)
                if not st:
                    fresh_certifies.append(c)

            same_vh_rejects = [
                c for c in latest_by_reviewer.values()
                if c["decision"] == "reject" and c.get("value_hash") == vh
            ]
            same_vh_fresh_certifies = [
                c for c in fresh_certifies if c.get("value_hash") == vh
            ]

            # 서로 다른 판정자 간 동일 값 certify vs reject 충돌 감지(P2-2)
            if same_vh_fresh_certifies and same_vh_rejects:
                c_desc = ", ".join(f"{c['by']}(certify)" for c in same_vh_fresh_certifies)
                r_desc = ", ".join(f"{c['by']}(reject)" for c in same_vh_rejects)
                if contested_out is not None:
                    contested_out.append({
                        "by": same_vh_fresh_certifies[-1]["by"],
                        "decision": "certify",
                        "value_hash": vh,
                        "fields": strip_inquiry_meta(same_vh_fresh_certifies[-1].get("fields")),
                    })
                    contested_out.append({
                        "by": same_vh_rejects[-1]["by"],
                        "decision": "reject",
                        "value_hash": vh,
                        "fields": strip_inquiry_meta(same_vh_rejects[-1].get("fields")),
                    })
                return (
                    "contested",
                    [f"사람 판정자 간 인증·기각 충돌(재검토 필요): {c_desc} vs {r_desc}"] + pending_notes,
                    same_vh_rejects[-1],
                )

            if last["decision"] == "reject" and last.get("value_hash") == vh:
                return "rejected", [f"{last['by']} 결정({last.get('at', '')})"] + pending_notes, last

            # 2) 서로 다른 사람 판정자가 현행 원문(비-stale)에 대해 다른 값을 certify 했는지 확인(양쪽 fields 보존)
            distinct_fresh_vh = {c.get("value_hash") for c in fresh_certifies}
            if len(distinct_fresh_vh) > 1:
                if contested_out is not None:
                    seen_cvh: set[str] = set()
                    for fc in fresh_certifies:
                        fvh = str(fc.get("value_hash") or "")
                        if fvh not in seen_cvh:
                            seen_cvh.add(fvh)
                            contested_out.append({
                                "by": fc.get("by", ""),
                                "at": fc.get("at", ""),
                                "decision": "certify",
                                "value_hash": fvh,
                                "fields": strip_inquiry_meta(fc.get("fields")),
                            })
                reviewers_desc = ", ".join(f"{c['by']}({c.get('at', '')})" for c in fresh_certifies)
                return "contested", [f"사람 판정자 간 다른 값이 인증됨(양쪽 보존): {reviewers_desc}"] + pending_notes, fresh_certifies[-1]

            # 3) 단일 유효 결정 처리
            if last["decision"] == "reject" and last.get("value_hash") != vh:
                why_prefix = [f"이전 값 기각 기록 보존: {last['by']}({last.get('at', '')})"] + pending_notes
            else:
                eff_last = (
                    fresh_certifies[-1]
                    if (last["decision"] == "certify" and fresh_certifies)
                    else last
                )
                is_stale, stale_msg = _check_staleness(eff_last, unit)
                if is_stale:
                    return "stale", [stale_msg] + pending_notes, eff_last
                if eff_last["decision"] in ("dispute", "supplement"):
                    return "contested", [f"판정이 어긋남({eff_last.get('ref') or eff_last['by']})"] + pending_notes, eff_last
                if eff_last["decision"] == "certify":
                    if eff_last.get("value_hash") == vh:
                        if check and check.get("mech") == "fail":
                            return (
                                "draft",
                                [f"기계 대조 실패로 인증 보류: {eff_last['by']}({eff_last.get('at', '')})"]
                                + list(check.get("issues") or [])
                                + pending_notes,
                                eff_last,
                            )
                        return "reviewed", [f"{eff_last['by']} 인증({eff_last.get('at', '')})"] + pending_notes, eff_last
                    if contested_out is not None:
                        contested_out.append({
                            "by": eff_last.get("by", ""),
                            "at": eff_last.get("at", ""),
                            "decision": "certify",
                            "value_hash": eff_last.get("value_hash"),
                            "fields": strip_inquiry_meta(eff_last.get("fields")),
                        })
                        contested_out.append({
                            "by": "candidate",
                            "decision": "candidate",
                            "value_hash": vh,
                            "fields": dict(tag.get("fields") or {}),
                        })
                    return "contested", ["다른 값이 인증돼 있음(두 값 모두 보존)"] + pending_notes, eff_last
                why_prefix = list(pending_notes)
    else:
        why_prefix = []

    v = tag.get("value", "pending")
    c = tag.get("cite_check", "pending")
    if v.startswith("out_of_scope"):
        return "out_of_scope", why_prefix + [v], None
    why = list(why_prefix)
    if ident in conflicts:
        why.append("CONFLICT 열림")
    if check and check.get("mech") == "fail":
        return "draft", why + list(check.get("issues") or []), None
    if ident in conflicts:
        return "contested", why, None
    if v == "ok" and c == "sufficient":
        return "checked", why + (list(check.get("issues") or []) if check else ["기계 대조 없음"]), None
    return "draft", why + [f"value={v}", f"cite_check={c}"], None


def _group_certs_by_ident(certs: Iterable[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for c in certs:
        ident = c.get("identity")
        if ident:
            grouped[str(ident)].append(c)
    return grouped


def agency_rows(
    certs: list[dict[str, Any]],
    led: cg.EvidenceLedger,
    out: list[dict[str, Any]],
    *,
    certs_by_ident: dict[str, list[dict[str, Any]]] | None = None,
    out_by_ident: dict[str, list[dict[str, Any]]] | None = None,
) -> list[dict[str, Any]]:
    """회-1: 소관부처 회신(tier_g)의 누적 병합 골드 값을 별도 '<tag_id>~회신' 줄로 보장한다(O(T+C))."""
    grouped_certs = certs_by_ident if certs_by_ident is not None else _group_certs_by_ident(certs)
    if out_by_ident is None:
        grouped_out: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for r in out:
            rid = r.get("identity")
            if rid:
                grouped_out[str(rid)].append(r)
    else:
        grouped_out = out_by_ident

    rows: list[dict[str, Any]] = []
    for ident, ident_certs in grouped_certs.items():
        g = [
            c for c in ident_certs
            if c.get("level") == "tier_g" and c.get("decision") != "pending_agency_reply"
        ]
        if not g:
            continue
        folded = _fold_tier_g_history(sort_tier_g(g))
        if folded["out_of_scope_cert"] is not None:
            continue
        last = folded["gold_cert"]
        if last is None:
            continue
        if cg.is_non_binding_key(last.get("unit_key")) or cg.is_non_binding_key(ident):
            continue

        orig = grouped_out.get(ident, [])
        gold_fields_raw = folded["gold_fields"]

        if last["decision"] == "certify" and not folded["gold_missing_af"] and gold_fields_raw is not None:
            gold_vh = value_hash(gold_fields_raw)
            already_present = any(
                value_hash(r.get("fields")) == gold_vh
                and r["state"] in ("certified_g", "stale")
                for r in orig
            )
            if already_present:
                continue

        unit = led.unit_for_tag(last.get("tag_id", ""), unit_key=last.get("unit_key"))
        is_stale, stale_msg = _check_staleness(last, unit, folded["service_cert"])

        missing_agency_fields = folded["gold_missing_af"] or gold_fields_raw is None
        if missing_agency_fields:
            fields: dict[str, Any] = {}
            state = "stale" if is_stale else "contested"
        else:
            fields = dict(gold_fields_raw)
            state = "stale" if is_stale else "certified_g"

        why_list: list[str] = []
        if is_stale:
            why_list.append(stale_msg)
        elif missing_agency_fields:
            why_list.append("회신이 바꾼 칸(agency_fields) 미입력: 오답 승격 차단을 위해 contested로 격리(회신 요지 확인 필요)")
        elif last["decision"] in ("dispute", "supplement"):
            why_list.append("회-1 회신 우선(골드 값)")
        else:
            why_list.append("회-1 회신 인증 골드 보존(재빌드 값 변경/누락 대응)")

        why_list.extend(f"원문 판정 줄 {r['tag_id']}({r['state']}) 기록으로 보존" for r in orig)
        if missing_agency_fields and is_stale:
            why_list.append("회신이 바꾼 칸(agency_fields)이 구조화되지 않음: 회신 요지(cite)를 볼 것")

        formatted_ac = folded["agency_cite"] or format_agency_cite(
            last.get("ref"), last.get("agency_answer"), last.get("by")
        )
        src_cite = str(last.get("cite") or "")
        base_tag = (last.get("tag_id") or ident.split("::", 1)[-1]).split("~")[0]
        rows.append({
            "tag_id": f"{base_tag}~회신",
            "identity": ident,
            "line": None,
            "category": last.get("category", ""),
            "fields": fields,
            "cite": formatted_ac or src_cite,
            "source_cite": src_cite,
            "agency_cite": formatted_ac,
            "source": f"소관부처 회신 {last.get('ref') or ''} ({last.get('by') or ''})".strip(),
            "value": "agency",
            "cite_check": "agency",
            "mech": None,
            "eid": unit["eid"] if unit else None,
            "unit_key": last.get("unit_key") or (unit["unit_key"] if unit else None),
            "human_key": last.get("human_key") or (unit.get("human_key") if unit else None),
            "state": state,
            "certified": state in CERTIFIED,
            "rank": RANK[state],
            "why": why_list,
            "cert": {
                k: last[k]
                for k in (
                    "decision", "level", "by", "ref", "at", "answered_at",
                    "agency_answer", "watched_sha", "watched_sections", "inquiry_id", "service_status",
                )
                if k in last and last[k] is not None
            },
        })
    return rows


def pending_agency_rows(
    certs: list[dict[str, Any]],
    led: cg.EvidenceLedger,
    out: list[dict[str, Any]],
    *,
    certs_by_ident: dict[str, list[dict[str, Any]]] | None = None,
    existing_idents: set[str] | None = None,
) -> list[dict[str, Any]]:
    """tags.jsonl에 없는 소관부처 회신 대기(pending_agency_reply) 질의를 view.jsonl에 노출한다(O(C))."""
    existing = existing_idents if existing_idents is not None else {str(r.get("identity")) for r in out if r.get("identity")}
    grouped_certs = certs_by_ident if certs_by_ident is not None else _group_certs_by_ident(certs)

    answered_idents: set[str] = set()
    answered_inquiry_refs: set[str] = set()
    for cid, clist in grouped_certs.items():
        for x in clist:
            if x.get("level") == "tier_g" and x.get("decision") != "pending_agency_reply":
                answered_idents.add(cid)
                pid = str(x.get("inquiry_id") or "").strip()
                if pid:
                    answered_inquiry_refs.add(pid)
                xref = str(x.get("ref") or "").strip()
                if xref:
                    answered_inquiry_refs.add(xref)
                xtid = str(x.get("tag_id") or "").strip()
                if xtid:
                    answered_inquiry_refs.add(xtid)

    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for c in certs:
        ident = str(c.get("identity") or "")
        if not ident or ident in existing or ident in seen or ident in answered_idents:
            continue
        if c.get("decision") != "pending_agency_reply":
            continue
        if cg.is_non_binding_key(c.get("unit_key")) or cg.is_non_binding_key(ident):
            continue
        ref = str(c.get("ref") or "").strip()
        tid = str(c.get("tag_id") or "").strip()
        if (ref and ref in answered_inquiry_refs) or (tid and tid in answered_inquiry_refs):
            continue
        seen.add(ident)
        unit = led.unit_for_tag(tid, unit_key=c.get("unit_key"))
        rows.append({
            "tag_id": tid or ref or ident,
            "identity": ident,
            "line": None,
            "category": c.get("category", ""),
            "fields": dict(c.get("fields") or {}),
            "cite": c.get("cite") or "",
            "source_cite": c.get("cite") or "",
            "agency_cite": "",
            "source": f"소관부처 회신 대기 {ref} ({c.get('by') or ''})".strip(),
            "value": "pending_agency_reply",
            "cite_check": "pending",
            "mech": None,
            "eid": unit["eid"] if unit else None,
            "unit_key": c.get("unit_key") or (unit["unit_key"] if unit else None),
            "human_key": c.get("human_key") or (unit.get("human_key") if unit else None),
            "state": "pending_agency_reply",
            "certified": False,
            "rank": RANK["pending_agency_reply"],
            "why": [f"소관부처 회신 대기 중({ref or c.get('by')})"],
            "cert": {
                k: c[k]
                for k in ("decision", "level", "by", "ref", "at", "status")
                if k in c
            },
        })
    return rows


def audit_count(value: Any, label: str) -> int:
    """감사 요약의 건수 칸을 0 이상의 정수로 읽는다(누락·참거짓·소수는 거부)."""
    try:
        n = -1 if isinstance(value, bool) else int(value)
        if n != float(value):
            n = -1
    except (TypeError, ValueError, OverflowError):
        n = -1
    if n < 0:
        raise RuntimeError(f"감사 건수 {label}={value!r}이(가) 없거나 올바르지 않아 승격하지 않습니다.")
    return n


def audit_rate(count: int, sample_n: int, reported: Any, label: str) -> float:
    """건수로 비율을 다시 계산하고, 적힌 비율이 반올림 차이(0.5%p)보다 크게 다르면 거부한다."""
    if sample_n <= 0 or count > sample_n:
        raise RuntimeError(f"감사 표본 수({sample_n})와 {label} 건수({count})가 유효하지 않아 승격하지 않습니다.")
    rate = count / sample_n
    if reported is not None and not abs(float(reported) - rate) <= 0.005:
        raise RuntimeError(
            f"감사 요약의 {label} 비율({float(reported):.2%})이 건수로 계산한 값({count}/{sample_n}={rate:.2%})과 "
            f"달라 승격하지 않습니다."
        )
    return rate


def compute_status(
    cert_path: str | Path,
    ledger_path: str | Path,
    tags_path: str | Path,
    checks_path: str | Path | None = None,
    out_path: str | Path | None = None,
) -> list[dict[str, Any]]:
    """태그·장부·기계대조·인증장부를 O(T+C) 해시 조인으로 합쳐 상태 표(view.jsonl)를 만든다."""
    tags, conflicts = read_tags_jsonl(tags_path)
    led = cg.EvidenceLedger(cg.iter_jsonl(ledger_path), build_gram_index=False)
    checks_by_cat_tag: dict[tuple[str, str], dict[str, Any]] = {}
    checks_by_tag_unique: dict[str, dict[str, Any] | None] = {}
    # A duplicated (category, tag_id) must not let one record inherit another's pass.
    key_counts = Counter((t["category"], t["tag_id"]) for t in tags)
    dup_keys = {k for k, n in key_counts.items() if n > 1}
    if checks_path is not None and checks_path != "":
        for r in cg.iter_jsonl(checks_path):
            cat = str(r.get("category") or "")
            tid = str(r.get("tag_id") or "")
            prev = checks_by_cat_tag.get((cat, tid))
            if prev is not None:
                dup_keys.add((cat, tid))
            if prev is None or prev.get("mech") != "fail":
                checks_by_cat_tag[(cat, tid)] = r
            if tid in checks_by_tag_unique:
                checks_by_tag_unique[tid] = None
            else:
                checks_by_tag_unique[tid] = r

    certs = load_jsonl(cert_path, recover_corrupt=True)
    certs_by_ident = _group_certs_by_ident(certs)

    out: list[dict[str, Any]] = []
    out_by_ident: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for t in tags:
        chk = checks_by_cat_tag.get((t["category"], t["tag_id"]))
        if chk is None:
            chk = checks_by_tag_unique.get(t["tag_id"])
        if chk is None or ((t["category"], t["tag_id"]) in dup_keys and chk.get("mech") != "fail"):
            chk = cg.check_record(led, t)
        mine = certs_by_ident.get(t["identity"], [])
        contested_vals: list[dict[str, Any]] = []
        state, why, cert = decide(t, chk, mine, conflicts, led, contested_out=contested_vals)
        unit = led.unit_for_tag(t["tag_id"], unit_key=chk.get("unit_key") or t.get("unit_key"))
        # P1-2: overridden/rejected 오답 줄에는 agency_cite를 절대 부착하지 않고, tier_g certify 유효/stale 줄에만 표준 형식으로 부착
        row_agency_cite = ""
        if cert and cert.get("level") == "tier_g" and state in ("certified_g", "stale"):
            row_agency_cite = format_agency_cite(cert.get("ref"), cert.get("agency_answer"), cert.get("by"))
        row_obj: dict[str, Any] = {
            "tag_id": t["tag_id"],
            "identity": t["identity"],
            "line": t.get("line"),
            "category": t["category"],
            "fields": t["fields"],
            "cite": t["cite"],
            "source_cite": t["cite"],
            "agency_cite": row_agency_cite,
            "source": t["source"],
            "value": t.get("value"),
            "cite_check": t.get("cite_check"),
            "mech": chk["mech"],
            "eid": chk.get("eid"),
            "unit_key": chk.get("unit_key") or t.get("unit_key"),
            "human_key": unit.get("human_key") if unit else None,
            "state": state,
            "certified": state in CERTIFIED,
            "rank": RANK[state],
            "why": why,
            "cert": {
                k: cert[k]
                for k in (
                    "decision", "level", "by", "ref", "at", "answered_at",
                    "agency_answer", "status", "watched_sha", "watched_sections", "inquiry_id",
                    "service_status",
                )
                if k in cert and cert[k] is not None
            } if cert else None,
        }
        if contested_vals:
            row_obj["contested_values"] = contested_vals
        for meta_k in ("scope", "region", "procedure_ctx", "gov24_section"):
            if t.get(meta_k):
                row_obj[meta_k] = t[meta_k]
        out.append(row_obj)
        out_by_ident[t["identity"]].append(row_obj)

    ag_rows = agency_rows(certs, led, out, certs_by_ident=certs_by_ident, out_by_ident=out_by_ident)
    out.extend(ag_rows)
    existing_idents = set(out_by_ident.keys()) | {str(r.get("identity")) for r in ag_rows if r.get("identity")}
    out.extend(
        pending_agency_rows(
            certs,
            led,
            out,
            certs_by_ident=certs_by_ident,
            existing_idents=existing_idents,
        )
    )
    if out_path:
        cg.atomic_write_jsonl(out_path, out)
    return out


def _next_steps(build: Path, rows: list[dict[str, Any]]) -> str:
    """검증된 항목이 없어 승격이 막혔을 때 이어서 칠 명령을 안내한다."""
    ready = next((r for r in rows if r.get("mech") != "fail"), None)
    if ready is None:
        return f"다음 할 일: 원문 대조를 통과한 항목이 없습니다. {build / 'view.jsonl'}의 why를 보고 태깅 결과를 고친 뒤 ingest부터 다시 실행하세요."
    files = " ".join(f'--{k} "{build / name}"' for k, name in
                     (("cert", "certifications.jsonl"), ("ledger", "ledger.jsonl"), ("tags", "tags.jsonl")))
    return (
        "다음 할 일: 사람이 원문과 맞는지 확인한 항목을 하나씩 인증한 뒤 상태표를 다시 만들고 승격하세요.\n"
        f"  1) python3 -m governance.certify add {files} --tag \"{ready.get('tag_id')}\" --level reviewed --decision certify --by 검토자이름\n"
        f"  2) python3 -m governance.certify status {files} --out \"{build / 'view.jsonl'}\"\n"
        "  3) 방금 친 promote 명령을 다시 실행"
    )


def _not_applied_reasons(ledger_path: str | Path, tags_path: str | Path, rec: dict[str, Any]) -> list[str]:
    """방금 인증한 태그가 원문 대조에 걸려 인증이 적용되지 않으면 그 이유를 돌려준다."""
    tag = next((t for t in read_tags_jsonl(tags_path)[0]
                if t["tag_id"] == rec["tag_id"] and t["category"] == rec["category"]), None)
    if tag is None:
        return []
    check = cg.check_record(cg.EvidenceLedger(cg.iter_jsonl(ledger_path), build_gram_index=False), tag)
    return [str(i) for i in check.get("issues") or ["원문 대조 실패"]] if check.get("mech") == "fail" else []


def _measured_rate(summary: dict[str, Any], key: str) -> float | None:
    """감사 비율을 읽는다. 빈 값은 ingest가 재지 않았다고 적은 요약에서만 받고, 0이 아니라 None(미측정)으로 돌려준다."""
    value = summary.get(key, 0.0)
    if value is None:
        if summary.get("audit_status") not in ("not_measured", "partial"):
            raise RuntimeError(f"감사 요약의 {key} 값이 비어 있어 승격하지 않습니다.")
        return None
    return float(value)


def promote(
    build_dir: str | Path,
    versions_dir: str | Path,
    max_fail: float = 0.05,
    min_verified_ratio: float = 0.0,
    allow_all_draft: bool = False,
    audit_summary_path: str | Path | None = None,
    max_harmful: float = 0.05,
    max_wrong: float = 0.10,
    prebuild_index: bool = True,
    require_index: bool = False,
) -> Path:
    """빌드 폴더를 검증한 뒤 배타 락(.promote.lock) 아래 버전 폴더로 복사하고 ACTIVE를 원자적으로 전환한다.

    관문:
      1) view.jsonl 존재 및 비어 있지 않음
      2) 기계 대조 실패율 <= max_fail (기본 5%, ~회신 줄 제외)
      3) 감사·검증 관문: 검증 통과 항목(verified + agency_certified)이 0건이면(evaluable이 비어 있어도!) 승격 거부
      4) min_verified_ratio 충족
      5) audit_summary.json이 존재하면 해악(H) <= max_harmful(5%)·틀림 <= max_wrong(10%) 검사
         (표본 수·오답 건수가 함께 있으면 비율을 다시 계산해 맞춰 본다)
      6) require_index=True면 index.db 사전 빌드가 실패할 때 ACTIVE를 바꾸지 않고 중단
         (기본값은 빌드 실패를 넘기고 서빙이 메모리 색인으로 대신한다)
    """
    versions = Path(versions_dir)
    versions.mkdir(parents=True, exist_ok=True)
    lock_path = versions / ".promote.lock"

    with cg.file_lock(lock_path, shared=False):
        build = Path(build_dir)
        view = load_jsonl(build / "view.jsonl", allow_missing=True)
        if not view:
            raise RuntimeError("view.jsonl이 없거나 비어 있어 승격하지 않습니다(status를 먼저 실행).")

        lines = [r for r in view if r.get("mech") is not None]
        evaluable = [r for r in lines if r.get("state") not in ("out_of_scope", "rejected", "overridden")]
        fails = sum(r.get("mech") == "fail" for r in evaluable)
        if evaluable and (fails / len(evaluable)) > max_fail:
            raise RuntimeError(
                f"기계 대조 실패 {fails}/{len(evaluable)}건이 한도({max_fail:.0%})를 넘어 승격하지 않습니다.\n"
                f"다음 할 일: {build / 'view.jsonl'}에서 mech가 fail인 줄의 why를 보고, 태깅 결과의 인용과 값을 원문대로 고친 뒤 "
                "ingest부터 다시 실행하세요."
            )

        verified = sum(r.get("state") in VERIFIED_STATES for r in evaluable)
        agency_certified = sum(r.get("mech") is None and r.get("state") == "certified_g" for r in view)
        if not allow_all_draft and (verified + agency_certified) == 0:
            raise RuntimeError(
                "감사·검증을 통과한 항목이 0건(100% draft 또는 미검증 대기)이라 승격하지 않습니다.\n" + _next_steps(build, evaluable)
            )
        if min_verified_ratio > 0:
            active_evaluable = [r for r in evaluable if r.get("state") != "overridden"]
            denom = len(active_evaluable) + agency_certified
            numer = verified + agency_certified
            if denom == 0:
                raise RuntimeError(
                    f"평가 가능한 검증 항목이 0건이라 최소 검증 기준({min_verified_ratio:.1%}) 미달로 승격하지 않습니다."
                )
            if (numer / denom) < min_verified_ratio:
                raise RuntimeError(
                    f"검증 통과율 {numer}/{denom}({numer / denom:.1%})이 "
                    f"최소 기준({min_verified_ratio:.1%}) 미달이라 승격하지 않습니다."
                )

        if audit_summary_path is not None and audit_summary_path != "":
            summary_file = Path(audit_summary_path)
            if not summary_file.exists():
                raise RuntimeError(f"지정한 감사 요약 파일을 찾을 수 없습니다: {summary_file}")
        else:
            summary_file = build / "audit_summary.json"

        if summary_file.exists():
            try:
                summary = json.loads(summary_file.read_text(encoding="utf-8"))
            except Exception as exc:
                raise RuntimeError(f"감사 요약 파일({summary_file}) JSON 파싱 실패: {exc}") from exc
            if not isinstance(summary, dict):
                raise RuntimeError(f"감사 요약 파일({summary_file})은 JSON 객체여야 합니다.")
            if "harmful_rate" in summary or "wrong_rate" in summary:
                h_rate = _measured_rate(summary, "harmful_rate")
                w_rate = _measured_rate(summary, "wrong_rate")
                if any(k in summary for k in ("sample_items", "wrong_H", "wrong_L")):
                    sample_n = audit_count(summary.get("sample_items"), "sample_items")
                    if sample_n == 0:
                        raise RuntimeError("감사 표본 수(sample_items)가 0건이라 승격하지 않습니다.")
                    if "wrong_H" in summary:
                        n_h = audit_count(summary["wrong_H"], "wrong_H")
                        h_rate = audit_rate(n_h, sample_n, summary.get("harmful_rate"), "해악")
                        if "wrong_L" in summary:
                            n_w = n_h + audit_count(summary["wrong_L"], "wrong_L")
                            w_rate = audit_rate(n_w, sample_n, summary.get("wrong_rate"), "오답")
            elif "asked_items" in summary or "item_grades" in summary:
                ig = summary.get("item_grades") or {}
                total_items = sum(int(v) for v in ig.values()) if isinstance(ig, dict) and ig else int(summary.get("asked_items") or 0)
                if total_items <= 0:
                    raise RuntimeError("감사한 항목(asked_items/item_grades)이 0건이라 승격하지 않습니다.")
                wrong_items = int(summary.get("audit_wrong_items") or 0) + int(summary.get("demoted_items") or 0)
                h_rate = float(summary.get("harmful_rate", 0.0))
                w_rate = wrong_items / total_items
            else:
                raise RuntimeError(
                    f"감사 요약 파일({summary_file})에 'harmful_rate'/'wrong_rate' 키가 없습니다."
                )
            # An unmeasured rate (None) has nothing to compare; callers report it as unmeasured.
            if any(r is not None and (not math.isfinite(r) or r < 0.0) for r in (h_rate, w_rate)):
                raise RuntimeError(f"감사 요약 수치가 유효하지 않습니다(h={h_rate}, w={w_rate}).")
            if h_rate is not None and h_rate > max_harmful:
                raise RuntimeError(f"감사 해악 등급 비율 {h_rate:.1%}이 한도({max_harmful:.0%})를 넘어 승격하지 않습니다.")
            if w_rate is not None and w_rate > max_wrong:
                raise RuntimeError(f"감사 오답 비율 {w_rate:.1%}이 한도({max_wrong:.0%})를 넘어 승격하지 않습니다.")

        # P1-6: 빈 장부 또는 장부 누락 빌드 승격 차단
        ledger_file = build / "ledger.jsonl"
        if not ledger_file.exists():
            raise RuntimeError("build 디렉토리에 ledger.jsonl이 없어 승격하지 않습니다.")
        if not any(True for _ in cg.iter_jsonl(ledger_file)):
            raise RuntimeError("build/ledger.jsonl이 비어 있어(원문 0건) 승격하지 않습니다.")

        base_stamp = datetime.now(KST).strftime("%Y%m%d_%H%M%S")
        stamp = base_stamp
        suffix = 0
        while (versions / stamp).exists():
            suffix += 1
            stamp = f"{base_stamp}_{suffix}"
        dest = versions / stamp
        staging = versions / f".staging.{stamp}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"

        # 런타임 서빙·회귀 검증에 필요한 정본 파일만 허용 목록(allowlist)으로 복사해
        # 중간 산출물 등 비런타임 파일이 버전 폴더마다 중복 복제되지 않게 한다.
        promote_allowlist = {
            "ledger.jsonl",
            "tags.jsonl",
            "certifications.jsonl",
            "checks.jsonl",
            "inquiries.jsonl",
            "view.jsonl",
            "press.jsonl",
            "interp.jsonl",
            "digests.jsonl",
            "audit_summary.json",
            "mapping_report.json",
        }
        try:
            staging.mkdir(parents=True, exist_ok=False)
            for fname in sorted(promote_allowlist):
                src_fp = build / fname
                if src_fp.is_file():
                    shutil.copy2(src_fp, staging / fname)

            if prebuild_index and (staging / "view.jsonl").exists() and (staging / "ledger.jsonl").exists():
                try:
                    try:
                        from . import serve as _serve
                    except ImportError:
                        import serve as _serve  # type: ignore[no-redef]
                    if hasattr(_serve, "prebuild_version_index"):
                        _serve.prebuild_version_index(staging)
                except Exception:
                    if require_index:
                        raise
                    bad_db = staging / "index.db"
                    if bad_db.exists():
                        try:
                            bad_db.unlink()
                        except OSError:
                            pass

            if require_index and not (staging / "index.db").is_file():
                raise RuntimeError("index.db를 만들지 못해 승격하지 않습니다(ACTIVE는 이전 판 유지).")

            for fp in staging.rglob("*"):
                if fp.is_file():
                    try:
                        with open(fp, "rb") as rfh:
                            os.fsync(rfh.fileno())
                    except OSError:
                        pass

            os.replace(staging, dest)
        finally:
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)

        tmp = versions / f".ACTIVE.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(stamp + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, versions / "ACTIVE")
        return dest


def main() -> None:
    cg.use_utf8_stdio()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("add", help="인증/기각/회신 결정을 certifications.jsonl에 추가")
    p.add_argument("--cert", required=True)
    p.add_argument("--ledger", required=True)
    p.add_argument("--tags", required=True, help="태그 JSONL 경로")
    p.add_argument("--tag", required=True, help="태그 ID 또는 질의 ID(INQ-xxx)")
    p.add_argument("--category", default=None, help="카테고리(태그 ID 중복 시 필수)")
    p.add_argument("--target-identity", default=None, help="기존 원문 태그를 회신으로 대체(overridden)할 대상 identity")
    p.add_argument("--inquiries", default=None, help="inquiries.jsonl 경로(생략 시 cert와 같은 폴더 자동 탐색)")
    p.add_argument(
        "--decision",
        choices=list(ALLOWED_DECISIONS),
        required=True,
    )
    p.add_argument("--level", choices=["reviewed", "tier_g"], required=True)
    p.add_argument("--by", required=True)
    p.add_argument("--ref", default="")
    p.add_argument("--note", default="")
    p.add_argument("--agency-answer", default="")
    p.add_argument("--agency-fields", default="", help="회신이 바꾼 칸만 JSON 객체로(회-1, dispute/supplement 시 필수)")
    p.add_argument("--answered-at", default=None, help="기관 회신 일시(ISO-8601, 복수 회신 최신 판별용)")
    p.add_argument(
        "--service-status",
        choices=sorted(ALLOWED_SERVICE_STATUSES),
        default=None,
        help="회-2: 사업이 중단됨 시 discontinued(골드 stale 고정)",
    )

    p = sub.add_parser("status", help="view.jsonl 생성")
    p.add_argument("--cert", required=True)
    p.add_argument("--ledger", required=True)
    p.add_argument("--tags", required=True)
    p.add_argument("--checks")
    p.add_argument("--out", required=True)

    p = sub.add_parser("promote", help="품질 관문 통과 시 버전 복사 및 ACTIVE 원자적 전환")
    p.add_argument("--build", required=True)
    p.add_argument("--versions", required=True)
    p.add_argument("--max-fail", type=float, default=0.05)
    p.add_argument("--min-verified-ratio", type=float, default=0.0)
    p.add_argument("--allow-all-draft", action="store_true")
    p.add_argument("--audit-summary", default=None)
    p.add_argument("--max-harmful", type=float, default=0.05)
    p.add_argument("--max-wrong", type=float, default=0.10)

    a = ap.parse_args()
    try:
        if a.cmd == "add":
            rec = add_certification(
                cert_path=a.cert,
                ledger_path=a.ledger,
                tags_path=a.tags,
                tag_id=a.tag,
                decision=a.decision,
                level=a.level,
                by=a.by,
                category=a.category,
                ref=a.ref,
                note=a.note,
                agency_answer=a.agency_answer,
                agency_fields=a.agency_fields or None,
                answered_at=a.answered_at,
                target_identity=a.target_identity,
                inquiries_path=a.inquiries,
                service_status=a.service_status,
            )
            print(f"기록: {rec['identity']} {rec['decision']}/{rec['level']} by {rec['by']}")
            reasons = _not_applied_reasons(a.ledger, a.tags, rec) if rec["decision"] == "certify" else []
            if reasons:
                print(
                    "주의: 이 태그는 원문 대조에 실패해 인증이 적용되지 않습니다(상태는 draft로 남음). "
                    f"이유: {'; '.join(reasons)}\n태깅 결과의 인용과 값을 원문대로 고친 뒤 ingest부터 다시 실행하세요.",
                    file=sys.stderr,
                )
        elif a.cmd == "status":
            out = compute_status(a.cert, a.ledger, a.tags, a.checks, a.out)
            cnt = Counter(r["state"] for r in out)
            print(
                f"태그 줄 {len(out)}개: "
                + ", ".join(f"{k} {cnt[k]}" for k in sorted(cnt, key=lambda s: -RANK[s]))
            )
        elif a.cmd == "promote":
            dest = promote(
                build_dir=a.build,
                versions_dir=a.versions,
                max_fail=a.max_fail,
                min_verified_ratio=a.min_verified_ratio,
                allow_all_draft=a.allow_all_draft,
                audit_summary_path=a.audit_summary,
                max_harmful=a.max_harmful,
                max_wrong=a.max_wrong,
            )
            print(f"승격: {dest}")
            summary_path = Path(a.audit_summary) if a.audit_summary else dest / "audit_summary.json"
            status = json.loads(summary_path.read_text(encoding="utf-8")).get("audit_status") if summary_path.is_file() else ""
            if status in ("not_measured", "partial"):
                what = "감사를 하지 않아 오류율은" if status == "not_measured" else "오류율 일부는"
                print(f"참고: {what} 미측정입니다. 업무에 쓰기 전에 표본을 뽑아 확인하세요.", file=sys.stderr)
    except (ValueError, RuntimeError, OSError) as exc:
        sys.exit(str(exc))


if __name__ == "__main__":
    main()
