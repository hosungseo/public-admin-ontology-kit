#!/usr/bin/env python3
"""답변·분석 → 위키 환류 루프(digest loop) + 옵시디언 호환 위키 내보내기.

에이전트가 실제 질의·분석에서 얻은 경계 사례·요약(digest)을 `draft`로만 환류 저장하고,
감사·검토를 통과한 것만 승격한다. 워크슬롭(그럴듯한 쓰레기) 차단 불변식:

  불-1  원문 인용(source_key, quote)이 없으면 승격 불가 — draft 격리 유지
  불-2  citation_guard 기계 대조(근-1~4)가 pass가 아니면 승격 불가(승격 시점에 다시 대조)
  불-3  PRESS(비구속 context_only) 근거는 규범층 승격 불가
  불-4  certified_g 승격은 소관부처 회신 근거(agency_ref)가 있어야 함(회신 기록 certifications.jsonl에 확정 회신으로 있는 번호)
  불-5  digest는 append-only 사건 기록이며, 상태는 마지막 사건으로 접는다(덮어쓰기 없음)

상태 이름은 certify.py와 같다(draft / reviewed / certified_g / rejected).
EXPC·CGM(공식 유권해석) 근거는 해석층(layer=interpretation)으로만 승격한다.

서호성 개인 실험 도구 · 행정안전부 공식 서비스 아님.

실행:
  python3 -m governance.digest_loop submit --store digests.jsonl --ledger data/governance/ledger.jsonl \
      --title '...' --body '...' --source-key 'LAW:.../제1조/본문' --quote '원문 한 줄' [--kind boundary_case]
  python3 -m governance.digest_loop promote --store digests.jsonl --ledger ... --id DG-xxxx --by 검토자 [--level reviewed]
      (certified_g는 --agency-ref의 질의 번호를 --certifications, 기본은 장부 옆 certifications.jsonl에서 확인)
  python3 -m governance.digest_loop reject  --store digests.jsonl --id DG-xxxx --by 검토자 --reason '...'
  python3 -m governance.digest_loop list    --store digests.jsonl [--state draft]
  python3 -m governance.digest_loop export-obsidian --out wiki/ --governance data/governance [--store digests.jsonl]
  python3 -m governance.digest_loop export-obsidian --out wiki/ --law 여권법 [--query 주민등록] [--top-laws 10] [--include-press]
      (26대 정본 서브셋 볼트: 법령 노트에 Tier 1~3(+옵션 Tier 4) 구획, 양방향 [[링크]], _INDEX.md 목차)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

try:
    from . import DISCLAIMER, citation_guard as cg
except ImportError:  # pragma: no cover
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import citation_guard as cg  # type: ignore[no-redef]
    DISCLAIMER = "서호성 개인 실험 도구 · 행정안전부 공식 서비스 아님"

KST = timezone(timedelta(hours=9))
CATEGORY = "digest"
DEFAULT_DIGEST_STORE = Path("runs/digests.jsonl")
STATE_DRAFT = "draft"
STATE_REVIEWED = "reviewed"
STATE_CERTIFIED_G = "certified_g"
STATE_REJECTED = "rejected"
PROMOTE_LEVELS = (STATE_REVIEWED, STATE_CERTIFIED_G)
KINDS = ("boundary_case", "summary", "faq", "conflict")
LAYER_NORMATIVE = "normative"
LAYER_INTERP = "interpretation"


class PromotionBlocked(Exception):
    """불변식 위반으로 승격이 막혔다. digest는 draft로 남는다."""


def _now() -> str:
    return datetime.now(KST).isoformat(timespec="seconds")


def make_digest_id(source_key: str, title: str, body: str) -> str:
    h = hashlib.sha256(f"{source_key}\n{title}\n{body}".encode("utf-8")).hexdigest()[:10]
    return f"DG-{h}"


def load_ledger(path: str | Path) -> cg.EvidenceLedger:
    return cg.EvidenceLedger(cg.iter_jsonl(path))


def _interp_parts(row: dict[str, Any]) -> list[str]:
    """해석례 행의 원문 칸 목록. 정본 interp.jsonl은 text가 없고 질의요지·회답·이유 칸으로 나뉜다."""
    text = str(row.get("text") or row.get("body") or "")
    if text:
        return [text]
    return [str(row[k]) for k in ("query_summary", "answer", "reason") if row.get(k)]


def _interp_quote_ok(quote: str, row: dict[str, Any]) -> bool:
    # Each span must sit inside one column, so a quote cannot be stitched across columns.
    parts = _interp_parts(row)
    spans = cg.split_spans(quote)
    return bool(spans) and all(any(cg.quote_ok(s, p) for p in parts) for s in spans)


def confirmed_agency_refs(certifications: str | Path | Iterable[dict[str, Any]]) -> set[str]:
    """인증 장부에서 소관부처 회신이 확정된 질의 번호를 모은다(회신 대기·철회 제외)."""
    if isinstance(certifications, (str, Path)):
        certifications = cg.iter_jsonl(certifications) if Path(certifications).is_file() else ()
    last: dict[tuple[str, str], str] = {}
    for c in certifications:
        decision = str(c.get("decision") or "")
        ref = str(c.get("inquiry_id") or c.get("ref") or "").strip()
        if c.get("level") == "tier_g" and ref and decision and decision != "pending_agency_reply":
            last[(ref, str(c.get("identity") or ""))] = decision
    # A later reject withdraws the confirmation of the same inquiry.
    return {ref for (ref, _ident), decision in last.items() if decision != "reject"}


def guard_digest(ledger: cg.EvidenceLedger, rec: dict[str, Any]) -> dict[str, Any]:
    """digest 1건의 인용을 장부 원문과 대조한다. 기존 check_record 결과 모양을 따른다."""
    source_key = str(rec.get("source_key") or "").strip()
    quote = str(rec.get("quote") or "").strip()
    if source_key and cg.is_official_interp_key(source_key):
        row = ledger.official_interp_by_key.get(source_key)
        issues: list[str] = []
        if row is None:
            issues.append("근-1: 해석례 단위가 장부에 없음")
        if not quote:
            issues.append("근-2: 인용 구간이 없음")
        elif row is not None and not _interp_quote_ok(quote, row):
            issues.append("근-2: 원문에 없는 구간")
        return {
            "tag_id": rec.get("digest_id", ""), "category": CATEGORY, "unit_key": source_key,
            "issues": issues, "cite_missing": [], "mech": "fail" if issues else "pass",
            "layer": LAYER_INTERP,
        }
    out = cg.check_record(ledger, {
        "tag_id": rec.get("digest_id", ""),
        "category": CATEGORY,
        "unit_key": source_key or None,
        "cite": quote,
    })
    out["layer"] = LAYER_NORMATIVE
    return out


def promotion_blockers(
    rec: dict[str, Any],
    check: dict[str, Any] | None,
    level: str,
    agency_refs: set[str] | None = None,
) -> list[str]:
    """승격을 막는 사유 목록. 비어 있어야 승격할 수 있다."""
    why: list[str] = []
    source_key = str(rec.get("source_key") or "").strip()
    if not source_key or not str(rec.get("quote") or "").strip():
        why.append("불-1: 원문 인용(source_key, quote)이 없음")
    if cg.is_non_binding_key(source_key) or cg.is_non_binding_row(rec):
        why.append("불-3: PRESS(비구속) 근거는 규범층으로 승격할 수 없음")
    if check is None or check.get("mech") != "pass":
        issues = "; ".join((check or {}).get("issues") or []) or "대조 결과 없음"
        why.append(f"불-2: citation_guard 미통과({issues})")
    if level not in PROMOTE_LEVELS:
        why.append(f"승격 수준이 올바르지 않음: {level}")
    if level == STATE_CERTIFIED_G:
        ref = str(rec.get("agency_ref") or "").strip()
        if not ref:
            why.append("불-4: certified_g에는 소관부처 회신 근거(agency_ref)가 필요함")
        elif agency_refs is not None and ref not in agency_refs:
            why.append(f"불-4: 회신 기록(certifications.jsonl)에 확정 회신으로 없는 번호임: {ref}")
    return why


# --- append-only 저장소 ------------------------------------------------------

def read_events(store: str | Path) -> list[dict[str, Any]]:
    p = Path(store)
    return cg.load_jsonl(p) if p.exists() else []


def fold(events: Iterable[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """사건 기록을 digest_id별 현재 상태로 접는다."""
    cur: dict[str, dict[str, Any]] = {}
    for ev in events:
        did = str(ev.get("digest_id") or "")
        if not did:
            continue
        if ev.get("event") == "submit":
            base = dict(ev)
            base.pop("event", None)
            base["history"] = [{"event": "submit", "ts": ev.get("ts"), "state": STATE_DRAFT}]
            cur[did] = base
            continue
        if did not in cur:
            continue
        rec = cur[did]
        for k in ("state", "level", "reviewed_by", "agency_ref", "check", "layer", "reason", "quote"):
            if k in ev:
                rec[k] = ev[k]
        rec["history"].append({k: ev.get(k) for k in ("event", "ts", "state", "by")})
    return cur


def list_digests(store: str | Path, state: str | None = None) -> list[dict[str, Any]]:
    rows = list(fold(read_events(store)).values())
    return [r for r in rows if state is None or r.get("state") == state]


def _pick_interp(rows: Iterable[dict[str, Any]], wanted: set[str]) -> dict[str, dict[str, Any]]:
    # Skip the (possibly large) scan unless a digest actually cites an interpretation.
    out: dict[str, dict[str, Any]] = {}
    if any(cg.is_official_interp_key(k) for k in wanted):
        for r in rows:
            k = str(r.get("unit_key") or r.get("doc_key") or "")
            if k in wanted:
                out.setdefault(k, r)
    return out


def _canonical_unit(canonical: Any, key: str) -> dict[str, Any] | None:
    """서빙 정본 레지스트리(CanonicalBatchRegistry)에서 원문 단위 또는 해석례 1건을 찾는다."""
    if not cg.is_official_interp_key(key):
        return canonical.get_normative_unit(key)
    for h in canonical._iter_handles("interp"):
        con = h.open()
        if con is None or "expc_docs" not in h._tables:
            continue
        with h._lock:
            row = con.execute("SELECT query_summary, answer, reason FROM expc_docs WHERE doc_key = ?", (key,)).fetchone()
        if row:
            return dict(zip(("query_summary", "answer", "reason"), row))
    return None


def promoted_issue(
    rec: dict[str, Any],
    *,
    ledger: cg.EvidenceLedger | None = None,
    interp_rows: dict[str, dict[str, Any]] | None = None,
    canonical: Any = None,
    agency_refs: set[str] | None = None,
    verify_ledger_presence: bool = False,
) -> str:
    """승격 digest를 그대로 쓸 수 없는 사유. 문제가 없으면 빈 문자열."""
    source_key = str(rec.get("source_key") or "").strip()
    quote = str(rec.get("quote") or "").strip()
    chk = rec.get("check") if isinstance(rec.get("check"), dict) else None
    why = promotion_blockers(rec, chk, str(rec.get("state") or ""), agency_refs)
    if why:
        return "; ".join(why)
    if ledger is None:
        return ""
    is_interp = cg.is_official_interp_key(source_key)
    if is_interp:
        unit = ledger.official_interp_by_key.get(source_key) or (interp_rows or {}).get(source_key)
    else:
        unit = ledger.unit_for_tag("", unit_key=source_key)
    if unit is None and canonical is not None:
        unit = _canonical_unit(canonical, source_key)
    if unit is None:
        return "근거 단위를 현행 장부에서 찾지 못함" if verify_ledger_presence else ""
    ok = _interp_quote_ok(quote, unit) if is_interp else cg.quote_ok(quote, str(unit.get("text") or ""))
    return "" if ok else "인용이 현행 원문에 없음"


def load_promoted_digests(
    store: str | Path,
    *,
    ledger: cg.EvidenceLedger | None = None,
    verify_ledger_presence: bool = False,
    interp_rows: Iterable[dict[str, Any]] = (),
    canonical: Any = None,
    certifications: str | Path | Iterable[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """서빙용 승격 digest(reviewed/certified_g)만 불변식 재검증을 거쳐 안전하게 적재한다.

    규범층 오염 차단 불변식(불-1~4) 재검증:
      - draft / rejected / 미승격 상태 제외
      - 원문 인용(source_key, quote) 누락 제외
      - PRESS(비구속 context_only) 근거 제외
      - certified_g는 agency_ref 필수; certifications가 주어지면 확정 회신 번호인지 대조(기록이 없으면 제외)
      - 기계 대조 check.mech == 'pass' 필수; ledger가 주어졌고 단위가 존재하면 인용을 재대조
        (unit_key·human_key 모두 조회, 장부에 없으면 interp_rows와 정본 레지스트리 canonical에서 찾음)
      - verify_ledger_presence=True면 어디에서도 단위를 찾지 못한 digest를 제외
      - EXPC/CGM 근거는 layer='interpretation'으로 강제 격리
    승격됐지만 제외한 digest는 사유를 stderr에 알린다.
    """
    rows = [r for r in fold(read_events(store)).values() if r.get("state") in PROMOTE_LEVELS]
    if not rows:
        return []
    wanted = {str(r.get("source_key") or "").strip() for r in rows}
    interp_by_key = _pick_interp(interp_rows, wanted)
    refs = confirmed_agency_refs(certifications) if certifications is not None else None
    promoted: list[dict[str, Any]] = []
    for raw in rows:
        rec = dict(raw)
        issue = promoted_issue(rec, ledger=ledger, interp_rows=interp_by_key, canonical=canonical,
                               agency_refs=refs, verify_ledger_presence=verify_ledger_presence)
        if issue:
            print(f"승격 digest 제외 {rec.get('digest_id')}: {issue}", file=sys.stderr)
            continue
        rec["layer"] = LAYER_INTERP if cg.is_official_interp_key(rec.get("source_key")) else LAYER_NORMATIVE
        rec["non_binding"] = False
        promoted.append(rec)
    return promoted


def submit_digest(
    store: str | Path,
    ledger: cg.EvidenceLedger,
    *,
    title: str,
    body: str,
    source_key: str = "",
    quote: str = "",
    kind: str = "boundary_case",
    by: str = "agent",
    related: list[str] | None = None,
    tags: list[str] | None = None,
    agency_ref: str = "",
    origin: str = "",
) -> dict[str, Any]:
    """질의·분석에서 나온 digest를 draft로 환류 저장한다. 인용이 없어도 저장은 되지만 승격은 안 된다."""
    if not title.strip() or not body.strip():
        raise ValueError("title과 body는 비울 수 없음")
    if kind not in KINDS:
        raise ValueError(f"허용되지 않는 kind: {kind} (허용: {', '.join(KINDS)})")
    did = make_digest_id(source_key, title, body)
    existing = fold(read_events(store))
    if did in existing:
        cur = existing[did]
        new_quote = quote.strip()
        if not new_quote or new_quote == cur.get("quote"):
            return cur
        if cur.get("state") != STATE_DRAFT:
            raise ValueError(f"이미 {cur.get('state')} 상태인 digest({did})의 인용은 바꿀 수 없음. 본문을 고쳐 새로 제출하세요.")
        # Same note with a corrected quote: record a revision and check it again.
        check = guard_digest(ledger, {**cur, "quote": new_quote})
        cg.append_jsonl_locked(store, {
            "event": "revise", "digest_id": did, "ts": _now(), "by": by, "state": STATE_DRAFT,
            "quote": new_quote, "check": check, "layer": check.get("layer", LAYER_NORMATIVE),
        })
        return fold(read_events(store))[did]
    rec: dict[str, Any] = {
        "event": "submit",
        "digest_id": did,
        "identity": f"{CATEGORY}::{source_key or '-'}::{did}",
        "category": CATEGORY,
        "kind": kind,
        "title": title.strip(),
        "body": body.strip(),
        "source_key": source_key.strip(),
        "quote": quote.strip(),
        "related": list(related or []),
        "tags": list(tags or []),
        "agency_ref": agency_ref.strip(),
        "origin": origin.strip(),
        "by": by,
        "ts": _now(),
        "state": STATE_DRAFT,
        "non_binding": cg.is_non_binding_key(source_key),
    }
    rec["check"] = guard_digest(ledger, rec)
    rec["layer"] = rec["check"].get("layer", LAYER_NORMATIVE)
    cg.append_jsonl_locked(store, rec)
    return fold(read_events(store))[did]


def promote_digest(
    store: str | Path,
    ledger: cg.EvidenceLedger,
    digest_id: str,
    *,
    by: str,
    level: str = STATE_REVIEWED,
    agency_ref: str = "",
    certifications: str | Path | Iterable[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """감사·검토 통과 digest를 승격한다. 승격 시점에 인용을 다시 대조하고, 불변식 위반이면 PromotionBlocked.

    certifications(회신 기록)를 주면 certified_g의 agency_ref가 확정 회신 번호인지 대조한다. 기록이 없거나
    비어 있으면 막힌다. 생략(None)하면 번호 유무만 보지만, CLI와 서빙은 항상 기록과 대조한다.
    """
    cur = fold(read_events(store))
    if digest_id not in cur:
        raise KeyError(digest_id)
    rec = dict(cur[digest_id])
    if rec.get("state") != STATE_DRAFT:
        raise PromotionBlocked(f"draft만 승격할 수 있음(현재 {rec.get('state')})")
    if agency_ref:
        rec["agency_ref"] = agency_ref
    check = guard_digest(ledger, rec)
    refs = confirmed_agency_refs(certifications) if certifications is not None and level == STATE_CERTIFIED_G else None
    why = promotion_blockers(rec, check, level, refs)
    if why:
        prev_events = read_events(store)
        last = prev_events[-1] if prev_events else None
        is_dup_block = (
            isinstance(last, dict)
            and last.get("event") == "promote_blocked"
            and last.get("digest_id") == digest_id
            and last.get("reason") == why
        )
        if not is_dup_block:
            cg.append_jsonl_locked(store, {
                "event": "promote_blocked", "digest_id": digest_id, "ts": _now(), "by": by,
                "state": STATE_DRAFT, "check": check, "reason": why,
            })
        raise PromotionBlocked("; ".join(why))
    cg.append_jsonl_locked(store, {
        "event": "promote", "digest_id": digest_id, "ts": _now(), "by": by,
        "state": level, "level": level, "reviewed_by": by, "agency_ref": rec.get("agency_ref", ""),
        "check": check, "layer": check.get("layer", LAYER_NORMATIVE),
    })
    return fold(read_events(store))[digest_id]


def reject_digest(store: str | Path, digest_id: str, *, by: str, reason: str) -> dict[str, Any]:
    cur = fold(read_events(store))
    if digest_id not in cur:
        raise KeyError(digest_id)
    cg.append_jsonl_locked(store, {
        "event": "reject", "digest_id": digest_id, "ts": _now(), "by": by,
        "state": STATE_REJECTED, "reason": [reason],
    })
    return fold(read_events(store))[digest_id]


def to_view_row(rec: dict[str, Any]) -> dict[str, Any]:
    """승격된 digest를 governance view.jsonl 행 모양으로 바꾼다(불변 키 identity·unit_key 유지, 외부 호출용)."""
    return {
        "tag_id": rec["digest_id"],
        "identity": rec["identity"],
        "line": "DIGEST",
        "category": CATEGORY,
        "fields": {"kind": rec.get("kind"), "title": rec.get("title"), "body": rec.get("body")},
        "cite": rec.get("quote", ""),
        "source_cite": rec.get("quote", ""),
        "agency_cite": rec.get("agency_ref", ""),
        "unit_key": rec.get("source_key", ""),
        "mech": (rec.get("check") or {}).get("mech", ""),
        "state": rec.get("state"),
        "certified": rec.get("state") in (STATE_REVIEWED, STATE_CERTIFIED_G),
        "layer": rec.get("layer", LAYER_NORMATIVE),
    }


# --- 옵시디언 내보내기 --------------------------------------------------------

_BAD_FN = re.compile(r'[\\/:*?"<>|#^\[\]]+')


def note_name(key: str) -> str:
    """단위 키를 옵시디언 노트 파일 이름(위키링크 대상)으로 바꾼다."""
    s = _BAD_FN.sub("_", str(key)).strip(" ._")
    if len(s) > 120:
        # Keep long keys that share a prefix apart.
        s = f"{s[:109]}_{hashlib.sha256(str(key).encode('utf-8')).hexdigest()[:10]}"
    return s or "untitled"


def _yaml_scalar(v: Any) -> str:
    return json.dumps("" if v is None else v, ensure_ascii=False)


def _frontmatter(meta: dict[str, Any]) -> str:
    lines = ["---"]
    for k, v in meta.items():
        if isinstance(v, (list, tuple)):
            lines.append(f"{k}: [{', '.join(_yaml_scalar(x) if not re.fullmatch(r'[A-Za-z0-9_가-힣-]+', str(x)) else str(x) for x in v)}]")
        else:
            lines.append(f"{k}: {_yaml_scalar(v)}")
    lines.append("---")
    return "\n".join(lines) + "\n"


def _tag(s: Any) -> str:
    return re.sub(r"[^A-Za-z0-9_가-힣-]+", "_", str(s)).strip("_") or "x"


# Tags the exporter itself assigns; a user tag must not be able to imitate them.
RESERVED_TAGS = frozenset({
    "draft", "reviewed", "certified_g", "rejected", "checked", "stale", "overridden", "out_of_scope", "contested",
    "pending_agency_reply", "canonical", "source", "interpretation", "press", "non_binding", "non_normative",
})
EXPORT_MANIFEST = ".digest_loop_export.json"


def _text_sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def leftover_notes(out: Path, mode: str, written: dict[str, str], *, remove: bool) -> tuple[list[str], list[str]]:
    """지난 내보내기(mode별)가 만들었지만 이번에는 쓰지 않은 노트를 (지운 것, 남긴 것)으로 돌려준다.

    remove=True여도 만든 뒤 내용이 바뀐 노트(사용자 편집)는 지우지 않는다.
    """
    mpath = out / EXPORT_MANIFEST
    try:
        saved = json.loads(mpath.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        saved = {}
    saved = saved if isinstance(saved, dict) else {}
    prev = saved.get(mode) if isinstance(saved.get(mode), dict) else {}
    # A note another mode has written since then is not ours to clean up.
    others = {rel for m, files in saved.items() if m != mode and isinstance(files, dict) for rel in files}
    removed: list[str] = []
    kept: list[str] = []
    for rel, sha in sorted(prev.items()):
        fp = out / rel
        if rel in written or rel in others or not fp.is_file() or out.resolve() not in fp.resolve().parents:
            continue
        if remove and _text_sha(fp.read_text(encoding="utf-8")) == sha:
            fp.unlink()
            removed.append(rel)
        else:
            kept.append(rel)
    saved[mode] = {**{rel: prev[rel] for rel in kept}, **written}
    mpath.write_text(json.dumps(saved, ensure_ascii=False, indent=0) + "\n", encoding="utf-8")
    return removed, kept


def export_obsidian_wiki(
    out_dir: str | Path,
    *,
    ledger_rows: Iterable[dict[str, Any]] = (),
    view_rows: Iterable[dict[str, Any]] = (),
    digests: Iterable[dict[str, Any]] = (),
    include_drafts: bool = True,
    include_rejected: bool = False,
) -> dict[str, int]:
    """정본·해석례·digest를 [[wikilink]]와 YAML frontmatter가 달린 마크다운 폴더로 내보낸다.

    폴더: 원문/(근거 단위), 정본/(view 태그), 해석례/(EXPC·CGM), digest/, 보도자료/(PRESS, 비구속).
    PRESS 노트에는 non_binding 태그를 달고, draft digest에는 draft 태그와 경고를 단다.
    같은 폴더에 다시 내보내면 지난번에 만들었으나 이번에 빠진 노트를 지운다(사용자가 고친 노트는 남김).
    """
    out = Path(out_dir)
    written: dict[str, str] = {}

    def write(rel: str, text: str) -> None:
        (out / rel).write_text(text, encoding="utf-8")
        written[rel] = _text_sha(text)

    counts = {"source": 0, "canonical": 0, "interpretation": 0, "press": 0, "digest": 0}
    folders = {"source": "원문", "canonical": "정본", "interpretation": "해석례", "press": "보도자료", "digest": "digest"}
    for f in folders.values():
        (out / f).mkdir(parents=True, exist_ok=True)

    backlinks: dict[str, list[str]] = {}
    written_units: set[str] = set()

    def link_back(unit_key: str, note: str) -> None:
        if unit_key:
            backlinks.setdefault(unit_key, []).append(note)

    # 정본(view): rejected·overridden·stale 등은 빼고, 승인·대기 상태를 태그로 남긴다.
    for r in view_rows:
        state = str(r.get("state") or "")
        if state in ("rejected", "overridden", "out_of_scope", "stale") and not include_rejected:
            continue
        uk = str(r.get("unit_key") or "")
        name = note_name(f"{r.get('category')}_{r.get('tag_id')}")
        fields = r.get("fields") if isinstance(r.get("fields"), dict) else {}
        meta = {
            "id": r.get("identity") or r.get("tag_id"),
            "tags": ["canonical", _tag(state), _tag(r.get("category"))],
            "state": state,
            "unit_key": uk,
            "disclaimer": DISCLAIMER,
        }
        body = [f"# {r.get('category')} · {r.get('tag_id')}", "", f"근거: [[{note_name(uk)}]]" if uk else "근거: (없음)", ""]
        body += [f"- **{k}**: {v}" for k, v in fields.items() if v not in ("", None, [])]
        if r.get("cite"):
            body += ["", "> " + str(r["cite"]).replace("\n", " ")]
        if r.get("agency_cite"):
            body += ["", "소관부처 회신: " + str(r["agency_cite"])]
        write(f"{folders['canonical']}/{name}.md", _frontmatter(meta) + "\n".join(body) + "\n")
        link_back(uk, f"{folders['canonical']}/{name}")
        counts["canonical"] += 1

    # digest
    for d in digests:
        state = str(d.get("state") or STATE_DRAFT)
        if state == STATE_DRAFT and not include_drafts:
            continue
        if state == STATE_REJECTED and not include_rejected:
            continue
        uk = str(d.get("source_key") or "")
        name = note_name(d["digest_id"])
        tags = ["digest", _tag(state), _tag(d.get("kind"))] + [
            t for t in map(_tag, d.get("tags") or []) if t.lower() not in RESERVED_TAGS
        ]
        if d.get("non_binding"):
            tags.append("non_binding")
        meta = {"id": d.get("identity"), "title": d.get("title"), "tags": tags, "state": state,
                "unit_key": uk, "layer": d.get("layer", ""), "disclaimer": DISCLAIMER}
        body = [f"# {d.get('title')}", ""]
        if state == STATE_DRAFT:
            body += ["> [!warning] draft — 검토 전 초안이다. 근거로 인용하지 않는다.", ""]
        elif state == "stale":
            body += [f"> [!warning] stale — 승격 뒤 재확인에 실패했다({d.get('stale_reason') or '사유 없음'}). 근거로 인용하지 않는다.", ""]
        body += [str(d.get("body") or ""), "", f"근거: [[{note_name(uk)}]]" if uk else "근거: (인용 없음 — 승격 불가)"]
        if d.get("quote"):
            body += ["", "> " + str(d["quote"]).replace("\n", " ")]
        rel = [f"[[{note_name(x)}]]" for x in d.get("related") or []]
        if rel:
            body += ["", "관련: " + ", ".join(rel)]
        write(f"{folders['digest']}/{name}.md", _frontmatter(meta) + "\n".join(body) + "\n")
        link_back(uk, f"{folders['digest']}/{name}")
        for x in d.get("related") or []:
            link_back(str(x), f"{folders['digest']}/{name}")
        counts["digest"] += 1

    # 근거 단위(원문·해석례·보도자료): 참조된 단위만 쓴다(전수 장부는 너무 큼).
    for r in ledger_rows:
        uk = str(r.get("unit_key") or r.get("doc_key") or "")
        if not uk or uk not in backlinks or uk in written_units:
            continue
        written_units.add(uk)
        if cg.is_non_binding_row(r) or cg.is_non_binding_key(uk):
            kind, tags = "press", ["press", "non_binding"]
        elif cg.is_official_interp_row(r) or cg.is_official_interp_key(uk):
            kind, tags = "interpretation", ["interpretation", _tag(r.get("src_type") or "EXPC")]
        else:
            kind, tags = "source", ["source", _tag(r.get("src_type") or "LAW")]
        title = " ".join(str(x) for x in (r.get("law_name") or r.get("title") or "", r.get("article") or "", r.get("unit") or "") if x)
        meta = {"id": uk, "title": title or uk, "tags": tags, "effective": r.get("effective", ""),
                "retrieved": r.get("retrieved", ""), "disclaimer": DISCLAIMER}
        body = [f"# {title or uk}", ""]
        if kind == "press":
            body += ["> [!caution] 비구속 보충 컨텍스트(보도자료) — 법적 근거로 인용하지 않는다.", ""]
        text = "\n\n".join(_interp_parts(r)) if kind == "interpretation" else str(r.get("text") or "")
        body += [text, "", "## 이 근거를 쓰는 노트"]
        body += [f"- [[{n}]]" for n in sorted(set(backlinks[uk]))]
        write(f"{folders[kind]}/{note_name(uk)}.md", _frontmatter(meta) + "\n".join(body) + "\n")
        counts[kind] += 1

    index = ["---", "tags: [index]", "---", "# 위키 목차", "", f"_{DISCLAIMER}_", ""]
    for k, f in folders.items():
        index.append(f"- {f}: {counts[k]}건")
    (out / "README.md").write_text("\n".join(index) + "\n", encoding="utf-8")
    removed, kept = leftover_notes(out, "wiki", written, remove=True)
    counts["removed"] = len(removed)
    if kept:
        print(f"이번 내보내기에 없지만 직접 고친 노트라 남겨 둠({len(kept)}건): {', '.join(kept[:5])}", file=sys.stderr)
    return counts


def export_from_governance(
    out_dir: str | Path,
    governance_dir: str | Path,
    store: str | Path | None = None,
    *,
    include_drafts: bool = True,
    extra_ledgers: Iterable[str | Path] = (),
    use_active: bool = True,
) -> dict[str, int]:
    gdir = Path(governance_dir)
    active_version: str | None = None
    # versions 폴더 자체 또는 governance_dir/versions/ACTIVE 포인터 지원
    if (gdir / "ACTIVE").exists():
        resolved = cg.resolve_active_version_dir(gdir)
        if resolved is not None:
            active_version, gdir = resolved
    elif use_active and (gdir / "versions" / "ACTIVE").exists():
        resolved = cg.resolve_active_version_dir(gdir / "versions")
        if resolved is not None:
            active_version, gdir = resolved

    if not (gdir / "view.jsonl").exists() and not (gdir / "ledger.jsonl").exists():
        raise FileNotFoundError(f"view.jsonl·ledger.jsonl이 없는 폴더입니다: {governance_dir}")
    view = cg.load_jsonl(gdir / "view.jsonl") if (gdir / "view.jsonl").exists() else []
    digests = list_digests(store) if store else []
    paths = [gdir / "ledger.jsonl", gdir / "interp.jsonl", *[Path(p) for p in extra_ledgers]]

    def rows() -> Iterable[dict[str, Any]]:
        for p in paths:
            if p.exists():
                yield from cg.iter_jsonl(p)

    # Recheck promoted digests like serving does; load only the units they cite.
    promoted = [d for d in digests if d.get("state") in PROMOTE_LEVELS]
    if promoted:
        wanted = {str(d.get("source_key") or "").strip() for d in promoted}
        cited = cg.EvidenceLedger(
            r for r in rows() if wanted & {str(r.get(k) or "") for k in ("unit_key", "doc_key", "human_key")}
        )
        refs = confirmed_agency_refs(gdir / "certifications.jsonl")
        for d in promoted:
            issue = promoted_issue(d, ledger=cited, agency_refs=refs, verify_ledger_presence=True)
            if issue:
                d["state"], d["stale_reason"] = "stale", issue
                print(f"승격 digest를 stale로 표시 {d.get('digest_id')}: {issue}", file=sys.stderr)

    counts = export_obsidian_wiki(out_dir, ledger_rows=rows(), view_rows=view, digests=digests, include_drafts=include_drafts)
    # 정본 매니페스트(canonical_manifest.json)가 있으면 README.md에 요약 반영
    manifest_path = Path(governance_dir) / "canonical_manifest.json"
    if not manifest_path.exists():
        manifest_path = gdir / "canonical_manifest.json"
    if manifest_path.exists():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            batches = manifest.get("batches") if isinstance(manifest, dict) else None
            if isinstance(batches, dict) and batches:
                readme_p = Path(out_dir) / "README.md"
                extra = ["", "## 정본 매니페스트 요약"]
                if active_version:
                    extra.append(f"- 거버넌스 ACTIVE 버전: `{active_version}`")
                extra.append(f"- 등록 배치: {len(batches)}종")
                for bname, info in batches.items():
                    if isinstance(info, dict):
                        ver = info.get("version", "")
                        kind = info.get("kind", "")
                        extra.append(f"  - `{bname}` ({kind}, version `{ver}`)")
                readme_p.write_text(readme_p.read_text(encoding="utf-8") + "\n".join(extra) + "\n", encoding="utf-8")
        except Exception:
            pass
    return counts


# --- CLI ---------------------------------------------------------------------

def _export_subset(a: argparse.Namespace) -> dict[str, Any]:
    try:
        from . import wiki_vault as wv
    except ImportError:  # pragma: no cover
        import wiki_vault as wv  # type: ignore[no-redef]
    root = Path(a.canonical_root) if a.canonical_root else Path("runs/canonical")
    manifest = Path(a.governance) / "canonical_manifest.json"
    top = a.top_laws if (a.top_laws or a.law or a.query) else 10
    corpus = wv.CanonicalCorpus(canonical_root=root if root.is_dir() else None, governance_dir=a.governance,
                                bridges_db=a.bridges_db, manifest=manifest)
    try:
        res = wv.export_law_vault(a.out, corpus, laws=a.law, query=a.query, top_laws=top,
                                  include_press=a.include_press, max_per_section=a.max_per_section)
    finally:
        corpus.close()
    if not corpus.sources:
        raise FileNotFoundError(f"내보낼 자료가 없습니다(정본 폴더와 view.jsonl·ledger.jsonl 모두 없음): {a.governance}")
    res["canonical"] = "runs/canonical" if root.is_dir() else "data/governance only"
    return res


def main(argv: list[str] | None = None) -> int:
    cg.use_utf8_stdio()
    ap = argparse.ArgumentParser(prog="digest_loop", description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("submit")
    s.add_argument("--store", default=str(DEFAULT_DIGEST_STORE))
    s.add_argument("--ledger", required=True)
    s.add_argument("--title", required=True)
    s.add_argument("--body", required=True)
    s.add_argument("--source-key", default="")
    s.add_argument("--quote", default="")
    s.add_argument("--kind", default="boundary_case", choices=KINDS)
    s.add_argument("--by", default="agent")
    s.add_argument("--related", action="append", default=[])
    s.add_argument("--tag", action="append", default=[])
    s.add_argument("--agency-ref", default="")
    p = sub.add_parser("promote")
    p.add_argument("--store", default=str(DEFAULT_DIGEST_STORE))
    p.add_argument("--ledger", required=True)
    p.add_argument("--id", required=True)
    p.add_argument("--by", required=True)
    p.add_argument("--level", default=STATE_REVIEWED, choices=PROMOTE_LEVELS)
    p.add_argument("--agency-ref", default="", help="소관부처 회신 질의 번호(예: 답변-1)")
    p.add_argument("--certifications", default=None, help="회신 기록 파일(기본: 장부 옆 certifications.jsonl)")
    r = sub.add_parser("reject")
    r.add_argument("--store", default=str(DEFAULT_DIGEST_STORE))
    r.add_argument("--id", required=True)
    r.add_argument("--by", required=True)
    r.add_argument("--reason", required=True)
    li = sub.add_parser("list")
    li.add_argument("--store", default=str(DEFAULT_DIGEST_STORE))
    li.add_argument("--state")
    e = sub.add_parser("export-obsidian")
    e.add_argument("--out", required=True)
    e.add_argument("--governance", default="data/governance")
    e.add_argument("--store", default=None)
    e.add_argument("--extra-ledger", action="append", default=[])
    e.add_argument("--no-drafts", action="store_true")
    # 26대 정본 서브셋 볼트(법령 중심 4계층 노트). 하나라도 주면 서브셋 모드로 간다.
    e.add_argument("--law", action="append", default=[], help="법령명 또는 LAW:ID (여러 번)")
    e.add_argument("--query", default="", help="법령명 주제어")
    e.add_argument("--top-laws", type=int, default=0, help="태그가 많은 상위 N개 법령")
    e.add_argument("--canonical-root", default=None, help="26대 정본 폴더(기본 runs/canonical, 없으면 data/governance만)")
    e.add_argument("--bridges-db", default=None)
    e.add_argument("--include-press", action="store_true", help="Tier 4 보도자료(비규범) 구획 포함")
    e.add_argument("--max-per-section", type=int, default=40)
    a = ap.parse_args(argv)
    subset = a.cmd == "export-obsidian" and bool(a.law or a.query or a.top_laws or a.canonical_root)
    if subset and (a.store or a.extra_ledger or a.no_drafts):
        ap.error("--store·--extra-ledger·--no-drafts는 --law·--query·--top-laws·--canonical-root와 함께 쓸 수 없습니다.")

    def emit(obj: Any) -> None:
        print(json.dumps(obj, ensure_ascii=False, indent=1))

    try:
        if a.cmd == "submit":
            emit(submit_digest(a.store, load_ledger(a.ledger), title=a.title, body=a.body, source_key=a.source_key,
                               quote=a.quote, kind=a.kind, by=a.by, related=a.related, tags=a.tag, agency_ref=a.agency_ref))
        elif a.cmd == "promote":
            try:
                certs = Path(a.certifications) if a.certifications else Path(a.ledger).parent / "certifications.jsonl"
                if a.level == STATE_CERTIFIED_G and not certs.is_file():
                    raise FileNotFoundError(f"회신 기록을 찾을 수 없습니다(--certifications로 지정): {certs}")
                emit(promote_digest(a.store, load_ledger(a.ledger), a.id, by=a.by, level=a.level,
                                    agency_ref=a.agency_ref, certifications=certs))
            except PromotionBlocked as exc:
                print(f"승격 차단(draft 유지): {exc}", file=sys.stderr)
                return 2
        elif a.cmd == "reject":
            emit(reject_digest(a.store, a.id, by=a.by, reason=a.reason))
        elif a.cmd == "list":
            emit(list_digests(a.store, a.state))
        elif subset:
            res = _export_subset(a)
            emit(res)
            if res["not_found"]:
                print(f"찾지 못한 법령·주제어: {', '.join(res['not_found'])}", file=sys.stderr)
            if res["previous_notes"]:
                print(f"이번에 갱신하지 않은 이전 노트 {res['previous_notes']}건이 폴더에 남아 있습니다.", file=sys.stderr)
            if not res["laws"]:
                print("오류: 고른 법령이 0건이라 내보내지 않았습니다.", file=sys.stderr)
                return 1
        elif a.cmd == "export-obsidian":
            emit(export_from_governance(a.out, a.governance, a.store, include_drafts=not a.no_drafts,
                                        extra_ledgers=a.extra_ledger))
    except (FileNotFoundError, ValueError, KeyError, RuntimeError, OSError) as exc:
        print(f"오류: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
