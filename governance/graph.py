#!/usr/bin/env python3
"""Graphify 패턴 경량 그래프 계층: 결정론적 지식 그래프 + 3단계 신뢰도 + 커뮤니티/God Nodes/최단경로.

LLM 호출 없이 기존 불변 키(LAW/ORDIN/ADMRUL/G24 + slot_key + INQ-xxx)와
ACTIVE 원장(view.jsonl, ledger.jsonl, certifications.jsonl, inquiries.jsonl 및
선택적 confirmed/relations 데이터)에서 결정론적으로 노드·엣지 그래프를 구축한다.

외부 패키지 의존성 없이 Python 3.11+ 표준 라이브러리와 SQLite만 사용한다.
서호성 개인 실험 도구 · 행정안전부 공식 서비스 아님.

3단계 엣지 신뢰도:
  - CERTIFIED : 기관 공식 회신(회-1, tier_g certify/dispute/supplement)
  - EXTRACTED : 원문 명시 · 기계 인용 대조(근-1~4) 통과 · 확정 스냅샷 근거
  - INFERRED  : 추론 · 자동 연계 · 회신 대기(INQ-xxx) · 후보 관계(candidate)

안전 원칙:
  - rejected / out_of_scope 항목은 그래프 색인·탐색에서 완전 차단한다.
  - overridden 항목은 회-1 골드(~회신, certified_g)에 의해 대체되므로 활성 엣지를 생성하지 않는다.

실행:
  python3 -m governance.graph build --versions data/governance/versions --out-json graph.json
  python3 -m governance.graph god-nodes --versions data/governance/versions --limit 10
  python3 -m governance.graph neighbors "식품위생법" --versions data/governance/versions
  python3 -m governance.graph path "식품위생법" "식품위생법 시행규칙" --versions data/governance/versions
"""

from __future__ import annotations

import argparse
import gzip
import heapq
import json
import re
import sqlite3
import sys
import unicodedata
from collections import Counter, defaultdict, deque
from pathlib import Path
from typing import Any

try:
    from . import DISCLAIMER, certify, citation_guard as cg
except ImportError:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import certify  # type: ignore[no-redef]
    import citation_guard as cg  # type: ignore[no-redef]
    DISCLAIMER = "서호성 개인 실험 도구 · 행정안전부 공식 서비스 아님"


def _get_press_ingest():
    """선택적 비구속 보도자료 모듈(press_ingest)을 실제 사용 시점에만 지연 적재한다(Phase 2)."""
    try:
        from . import press_ingest as _pi
    except ImportError:
        import press_ingest as _pi  # type: ignore[no-redef]
    return _pi


def _get_expc_ingest():
    """선택적 공식 유권해석 모듈(expc_ingest)을 실제 사용 시점에만 지연 적재한다."""
    try:
        from . import expc_ingest as _ei
    except ImportError:
        import expc_ingest as _ei  # type: ignore[no-redef]
    return _ei


def _get_deterministic_bridges():
    """선택적 $0 결정론 그래프 브리지 모듈(deterministic_bridges)을 지연 적재한다."""
    try:
        from . import deterministic_bridges as _db
    except ImportError:
        import deterministic_bridges as _db  # type: ignore[no-redef]
    return _db

CONFIDENCE_CERTIFIED = "CERTIFIED"
CONFIDENCE_EXTRACTED = "EXTRACTED"
CONFIDENCE_INFERRED = "INFERRED"

CONFIDENCE_RANK: dict[str, int] = {
    CONFIDENCE_CERTIFIED: 3,
    CONFIDENCE_EXTRACTED: 2,
    CONFIDENCE_INFERRED: 1,
}

# 최단 경로 탐색 비용(낮을수록 우선 선택: CERTIFIED > EXTRACTED > INFERRED)
CONFIDENCE_COST: dict[str, float] = {
    CONFIDENCE_CERTIFIED: 0.5,
    CONFIDENCE_EXTRACTED: 1.0,
    CONFIDENCE_INFERRED: 2.5,
}

# 커뮤니티 탐지·중심성 가중치(높을수록 강한 결합)
CONFIDENCE_AFFINITY: dict[str, float] = {
    CONFIDENCE_CERTIFIED: 3.0,
    CONFIDENCE_EXTRACTED: 2.0,
    CONFIDENCE_INFERRED: 1.0,
}

BLOCKED_STATES = {"rejected", "out_of_scope"}
SKIP_CLAIM_STATES = {"rejected", "out_of_scope", "overridden"}

# God Nodes 중심성 계산 시 단순 내부 하위 분절(조→항·호) 엣지는 축소 반영해 진짜 교차 허브가 드러나게 함
_GOD_REL_FACTOR: dict[str, float] = {
    "HAS_UNIT": 0.15,
    "HAS_ARTICLE": 0.50,
}
DEFAULT_GOD_NODE_KINDS = frozenset({
    "law",
    "ordin",
    "admrul",
    "law_ref",
    "service",
    "article",
    "agency",
    "doc",
    "prerequisite",
    "procedure",
    "group",
})
INTERP_NODE_KINDS = frozenset({"expc", "cgm_expc"})

MAX_GRAPH_LIMIT = 30
MAX_GRAPH_HOPS = 2
MAX_PATH_HOPS = 10

_WS_RE = re.compile(r"\s+")
_DOT_RE = re.compile(r"[ㆍ·∙•‧․]")
_G24_BASIS_SEC_RE = re.compile(r"\[(법령|자치법규|행정규칙)\]\s*([^\[]+)")
_G24_BASIS_ITEM_RE = re.compile(r"^(.+?)(?:\(([^)]+)\))?$")
_ARTICLE_IN_PAREN_RE = re.compile(r"(제\d+조(?:의\d+)?)")
_CROSS_LAW_CITE_RE = re.compile(r"[「『]([^」』]{2,60})[」』]\s*(제\d+조(?:의\d+)?)?")
_UNBRACKETED_STATUTE_CITE_RE = re.compile(
    r"(?:^|[,;\s]|및)\s*([가-힣ㆍ·]{3,40}(?:법률|시행령|시행규칙|특별법|기본법|특례법|법|조례|규칙))\s*(제\d+조(?:의\d+)?)?"
)
_BARE_STATUTE_ALIASES = frozenset({
    "법", "영", "시행령", "시행규칙", "조례", "규칙", "특별법", "동법", "같은법", "본법", "당해법", "관계법", "해당법", "관련법",
})
_SUBLAW_TAIL_RE = re.compile(r"\s*(시행령|시행규칙)(?:\s*(제\d+조(?:의\d+)?))?")
# Common nouns that merely end in '법' ('적용방법', '관습법', '관계법령')
_NOT_A_STATUTE_RE = re.compile(r"(?:방법|관습법|관계법|관련법)$")
# '비영리법인', '형사사법정보': the match ended inside a longer word
_INSIDE_WORD_RE = re.compile(r"(?!시행령|시행규칙|령|에|의|과|와|을|를|은|는|이|상|및|또는|제\d)[가-힣]")
_LAW_NAME_LEAD_WORDS = frozenset({"구", "현행", "관련", "등", "위", "각", "및", "또는", "와", "과"})
_CITE_END_RE = re.compile(r"(?:법|법률|법령|령|규칙|조례|규정|조|항|호|목)(?:의\d+)?(?:과|와)?$")
_CITED_ART_RE = re.compile(r"제(\d+)조(?:의(\d+))?")
_ART_RANGE_LINK_RE = re.compile(r"^(?:제\d+[항호](?:의\d+)?|\s)*\s*(?:부터|내지)\s*$")
_LAW_DESIGNATOR_RE = re.compile(r"(?:^|[\s(,ㆍ·])([가-힣ㆍ·]*(?:법|법률|헌법|영|시행령|규칙|조례|규정))\s*$")
_SAME_LAW_ART_RE = re.compile(r"(?<![가-힣0-9])제(\d+)조(?:의(\d+))?")
_STATUTE_SUFFIX_RE = re.compile(r"(?:법|법률|시행령|시행규칙|조례|규칙|규정|기준|특례법|기본법|특별법)$")
_INQ_ID_RE = re.compile(r"\b(INQ-\d+)\b")
_UNIT_PREFIX_RE = re.compile(r"^(LAW|ORDIN|ADMRUL|G24|BOKJI|ORDANNEX|PRESS|EXPC|CGM):([^/]+)(?:/(.+))?$")
_GENERIC_COND_LABELS = frozenset({
    "허가요건",
    "신고요건",
    "등록요건",
    "제출명령",
    "시정명령",
    "자격요건",
    "기준충족",
    "요건충족",
})


def _extract_reply_ref(raw_ref: Any, inquiry_id: Any = "") -> str:
    """질의 번호(INQ-xxx)뿐 아니라 타 부처·기관 공문 번호('가상과-123' 등)도 추출한다(P1-11)."""
    pid = str(inquiry_id or "").strip()
    if pid:
        return pid
    s = str(raw_ref or "").strip()
    if not s:
        return ""
    m = _INQ_ID_RE.search(s)
    if m:
        return m.group(1)
    return _WS_RE.sub(" ", s)[:64]


def _norm_key(text: str | None) -> str:
    s = unicodedata.normalize("NFC", text or "")
    s = _DOT_RE.sub("·", s)
    return _WS_RE.sub("", s).lower()


def _own_cited_articles(cited: str, own_name: str) -> list[tuple[str, bool]]:
    """벌칙이 인용한 조문 중 자기 법령의 것만 (조문, 범위 가운데 여부)로 돌려준다.

    조문 바로 앞의 '법'·'영'·'형법'·'같은 법' 등 지시어가 다른 법령이면 그 뒤에 나열된 조문까지 제외하고,
    '이 법'이나 자기 법령명이 나오면 되돌린다. 괄호 안의 타법 인용은 괄호 안에서만 효력이 있다.
    """
    own = _norm_key(own_name)
    own_kinds = {"법": ("법", "법률"), "영": ("시행령",), "규칙": ("규칙",), "조례": ("조례",)}
    out: dict[str, bool] = {}
    foreign = False
    paren_stack: list[bool] = []
    prev: re.Match[str] | None = None
    prev_linked = False
    for m in _CITED_ART_RE.finditer(cited):
        gap = cited[prev.end() if prev else 0 : m.start()]
        for ch in gap:
            if ch == "(":
                paren_stack.append(foreign)
            elif ch == ")" and paren_stack:
                foreign = paren_stack.pop()
        dm = _LAW_DESIGNATOR_RE.search(gap)
        if dm:
            word = dm.group(1)
            lead = gap[: dm.start(1)].rstrip()
            named = _norm_key(gap[: dm.end(1)])
            foreign = not (
                (own and named.endswith(own))
                or re.search(r"(?:^|[\s(,])(?:이|본)$", lead) is not None
                or word in ("본법", "이법")
                # A bare '법' inside an Act, '영' inside a decree, etc. is the document itself
                or (own.endswith(own_kinds.get(word, ("\0",))) and not re.search(r"(?:같은|동|준용)$", lead))
            )
        # '법제43조' written without a space stays unlinked, as before
        linked = not foreign and not re.search(r"[가-힣0-9]$", cited[: m.start()]) and m.group(1) != "0"
        if linked:
            if prev and prev_linked and _ART_RANGE_LINK_RE.match(gap) and not (prev.group(2) or m.group(2)):
                for n in range(int(prev.group(1)) + 1, int(m.group(1))):
                    out.setdefault(f"제{n}조", True)
            art = f"제{m.group(1)}조" + (f"의{m.group(2)}" if m.group(2) else "")
            out[art] = False
        prev, prev_linked = m, linked
    return list(out.items())


def _unbracketed_statute_cites(ref: str, known: dict[str, str]) -> list[tuple[str, str]]:
    """낫표 없는 인용에서 온전한 법령명만 (법령명, 조문)으로 돌려준다.

    이름은 장부에 있는 가장 긴 이름으로 맞춘다. 장부에 없으면 앞 낱말이 이름의 일부인지 가릴 수 있을 때만
    ('화물자동차 운수사업법'은 붙이고 '관련 도로교통법'은 뗀다) 쓰고, 잘렸을 수 있으면 버린다.
    """
    out: list[tuple[str, str]] = []
    for m in _UNBRACKETED_STATUTE_CITE_RE.finditer(ref):
        token, art = m.group(1), m.group(2) or ""
        if _norm_key(token) in _BARE_STATUTE_ALIASES or _NOT_A_STATUTE_RE.search(token):
            continue
        if _INSIDE_WORD_RE.match(ref, m.end(1)):
            continue
        tail = _SUBLAW_TAIL_RE.match(ref, m.end(1))
        sub = ""
        if tail:
            sub, art = f" {tail.group(1)}", tail.group(2) or ""
        clause_start = max(ref.rfind(ch, 0, m.start(1)) for ch in ",;()") + 1
        clause = ref[clause_start : m.start(1)]
        name = next(
            (
                cand for cand in (
                    clause[w.start():] + token + sub for w in re.finditer(r"(?<!\S)\S", clause)
                )
                if _norm_key(cand) in known
            ),
            token + sub if _norm_key(token + sub) in known else "",
        )
        if not name:
            words = clause.split()
            lead: list[str] = []
            while words and words[-1] not in _LAW_NAME_LEAD_WORDS and not _CITE_END_RE.search(words[-1]):
                lead.insert(0, words.pop())
            if words and words[-1] in ("및", "또는", "와", "과") and not _CITE_END_RE.search(" ".join(words[:-1])):
                continue  # '도시 및 주거환경정비법': the name may start before the conjunction
            if any(re.search(r"(?:는|은|을|를|의|에|에서|으로|한|된|할|따라)$", w) or not re.fullmatch(r"[가-힣ㆍ·]+", w) for w in lead):
                continue
            name = " ".join([*lead, token]) + sub
        out.append((name, art))
    return out


def _clean_label(text: str | None, max_len: int = 64) -> str:
    s = _WS_RE.sub(" ", (text or "").strip())
    if len(s) <= max_len:
        return s
    return s[: max_len - 1].rstrip() + "…"


def _load_jsonl_any(
    path: str | Path | None,
    *,
    allow_missing: bool = False,
    recover_corrupt: bool = False,
) -> list[dict[str, Any]]:
    return cg.load_jsonl(path, allow_missing=allow_missing, recover_corrupt=recover_corrupt)


def _parse_unit_key(unit_key: str) -> tuple[str, str, str]:
    """불변 단위 키에서 (src_type, doc_id, rest)를 분해한다."""
    m = _UNIT_PREFIX_RE.match(unit_key or "")
    if m:
        return m.group(1), m.group(2), m.group(3) or ""
    parts = (unit_key or "").split("/")
    if len(parts) >= 2:
        return "LAW", parts[0], "/".join(parts[1:])
    return "UNKNOWN", unit_key or "", ""


def _extract_article_segment(rest: str) -> str:
    if not rest:
        return ""
    first = rest.split("/", 1)[0]
    if first.startswith("제") and "조" in first:
        return first
    return ""


def _latest_blocked_identities(
    view_rows: list[dict[str, Any]],
    cert_rows: list[dict[str, Any]],
) -> set[str]:
    """view.jsonl 및 certifications.jsonl에서 기각(rejected)·범위 밖(out_of_scope) 식별자를 수집한다."""
    blocked: set[str] = set()
    active_vhs_by_ident: dict[str, set[str]] = defaultdict(set)
    active_tag_ids: set[str] = {
        str(r.get("tag_id") or "")
        for r in view_rows
        if r.get("state") not in SKIP_CLAIM_STATES and r.get("tag_id")
    }
    for r in view_rows:
        st = r.get("state")
        ident = str(r.get("identity") or "")
        tid = str(r.get("tag_id") or "")
        if st in BLOCKED_STATES:
            if ident:
                blocked.add(ident)
            # 다른 카테고리의 활성 태그가 동일 순번 tag_id('#1' 등)를 공유할 때 교차 오차단 방지(P1-7)
            if tid and tid not in active_tag_ids:
                blocked.add(tid)
        elif ident and st not in SKIP_CLAIM_STATES:
            active_vhs_by_ident[ident].add(certify.value_hash(r.get("fields")))

    by_ident: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for c in cert_rows:
        ident = str(c.get("identity") or "")
        if ident:
            by_ident[ident].append(c)

    for ident, recs in by_ident.items():
        if ident in blocked:
            continue
        tier_g = [c for c in recs if c.get("level") == "tier_g" and c.get("decision") != "pending_agency_reply"]
        if tier_g:
            folded = certify._fold_tier_g_history(certify.sort_tier_g(tier_g))
            if folded["out_of_scope_cert"] is not None:
                blocked.add(ident)
                continue
            if folded["gold_cert"] is None and folded["rejected_vhs"]:
                active_vhs = active_vhs_by_ident.get(ident)
                if active_vhs and any(vh not in folded["rejected_vhs"] for vh in active_vhs):
                    continue
                blocked.add(ident)
            continue
        non_pending = [c for c in recs if c.get("decision") != "pending_agency_reply"]
        if non_pending:
            if any(c.get("decision") == "out_of_scope" for c in non_pending):
                blocked.add(ident)
                continue
            if non_pending[-1].get("decision") == "reject":
                rej_vh = non_pending[-1].get("value_hash")
                active_vhs = active_vhs_by_ident.get(ident)
                if active_vhs and rej_vh and any(vh != rej_vh for vh in active_vhs):
                    continue
                blocked.add(ident)
    return blocked


def _row_confidence(row: dict[str, Any]) -> str:
    """view.jsonl 행의 상태·기계대조(근-1~4) 결과를 3단계 신뢰도로 변환한다."""
    state = str(row.get("state") or "")
    mech = row.get("mech")
    if state == "certified_g":
        return CONFIDENCE_CERTIFIED
    if state in ("reviewed", "checked"):
        if mech in ("pass", "warn", None):
            return CONFIDENCE_EXTRACTED
        return CONFIDENCE_INFERRED
    return CONFIDENCE_INFERRED


def _compact_tag_label(row: dict[str, Any]) -> str:
    cat = str(row.get("category") or "")
    fields = row.get("fields") or {}
    parts: list[str] = []
    if cat == "apply_duty":
        for k in ("kind", "receiver", "deadline", "cond"):
            v = fields.get(k)
            if v:
                parts.append(str(v))
    elif cat == "shared_docs":
        for k in ("doc", "sharing", "procedure"):
            v = fields.get(k)
            if v:
                parts.append(str(v))
    elif cat == "penalty":
        for k in ("sanction", "max_amount", "act"):
            v = fields.get(k)
            if v:
                parts.append(str(v))
    elif cat == "delegation":
        for k in ("to_norm", "to", "matter_type", "matter"):
            v = fields.get(k)
            if v and str(v) not in parts:
                parts.append(str(v))
    elif cat == "g24.benefit":
        for k in ("kind", "period", "amount_form", "desc"):
            v = fields.get(k)
            if v:
                parts.append("/".join(map(str, v)) if isinstance(v, list) else str(v))
    elif cat == "g24.cond.groups":
        axis = fields.get("axis")
        if axis:
            parts.append(str(axis))
        lst = fields.get("list")
        if isinstance(lst, list) and lst:
            parts.append(", ".join(map(str, lst[:2])))
    elif cat == "g24.cond.recipient":
        if fields.get("v"):
            parts.append(str(fields["v"]))
    else:
        for k, v in fields.items():
            if k in certify.INQUIRY_META_KEYS or v in (None, "", []):
                continue
            if isinstance(v, (str, int, float)):
                parts.append(str(v))
            elif isinstance(v, list):
                parts.append(", ".join(map(str, v[:2])))
            if len(parts) >= 3:
                break
        if not parts and fields.get("question_summary"):
            parts.append(str(fields["question_summary"]))
    summary = " · ".join(parts) if parts else str(row.get("tag_id") or "")
    prefix = f"[{cat}] " if cat else ""
    return _clean_label(prefix + summary, max_len=64)


class KnowledgeGraph:
    """Graphify 패턴 경량 지식 그래프(순수 Python + SQLite).

    - 결정론적 그래프 구축(LLM 호출 0회)
    - 모든 엣지에 3단계 신뢰도(CERTIFIED / EXTRACTED / INFERRED) 부여
    - rejected / out_of_scope 항목 완전 차단
    - 모듈러리티 기반 Louvain 커뮤니티 탐지, God Nodes 추출, 신뢰도 가중 Dijkstra 최단 경로
    """

    def __init__(self) -> None:
        self.nodes: dict[str, dict[str, Any]] = {}
        # (src, dst, rel) -> edge dict
        self.edges: dict[tuple[str, str, str], dict[str, Any]] = {}
        # 인접 리스트(무방향 탐색 + 방향 정보 보존): node_id -> list[tuple[neighbor_id, edge_key, dir_str]]
        self.adj: dict[str, list[tuple[str, tuple[str, str, str], str]]] = defaultdict(list)
        # 별칭·명칭 -> node_id
        self.aliases: dict[str, str] = {}
        self._label_index: dict[str, list[str]] = defaultdict(list)
        self._resolve_grams: dict[str, list[str]] = defaultdict(list)
        self._blocked_ids: set[str] = set()
        self.communities_meta: list[dict[str, Any]] = []
        self.modularity_score: float = 0.0
        self.press_matched_targets: dict[str, list[str]] = {}
        self._louvain_done: bool = False

    # --- 노드/엣지 등록 헬퍼 --------------------------------------------------

    def _upsert_node(
        self,
        node_id: str,
        kind: str,
        label: str,
        *,
        human_key: str = "",
        src_type: str = "",
        doc_id: str = "",
        state: str = "",
        confidence: str = CONFIDENCE_INFERRED,
        meta: dict[str, Any] | None = None,
        aliases: list[str] | None = None,
    ) -> str | None:
        if not node_id or node_id in self._blocked_ids:
            return None
        if state in BLOCKED_STATES:
            self._blocked_ids.add(node_id)
            return None

        # 비구속 보충 컨텍스트(PRESS)는 절대 EXTRACTED/CERTIFIED로 승격 불가(INFERRED + context_only 고정)
        is_press = (
            kind == "press"
            or (src_type or "").upper() == "PRESS"
            or cg.is_non_binding_key(node_id)
            or bool(meta and (meta.get("non_binding") is True or meta.get("source_role") == cg.SOURCE_ROLE_CONTEXT_ONLY))
        )
        node_meta = dict(meta or {})
        if is_press:
            kind = "press"
            src_type = "PRESS"
            confidence = CONFIDENCE_INFERRED
            state = cg.SOURCE_ROLE_CONTEXT_ONLY
            node_meta["source_role"] = cg.SOURCE_ROLE_CONTEXT_ONLY
            node_meta["non_binding"] = True

        clean_lbl = _clean_label(label or node_id, max_len=72)
        nk_lbl = _norm_key(clean_lbl)
        nk_hk = _norm_key(human_key) if human_key else ""
        existing = self.nodes.get(node_id)
        if existing is None:
            self.nodes[node_id] = {
                "node_id": node_id,
                "kind": kind,
                "label": clean_lbl,
                "human_key": human_key or "",
                "src_type": src_type or "",
                "doc_id": doc_id or "",
                "state": state or "",
                "confidence": confidence,
                "degree": 0,
                "w_degree": 0.0,
                "community_id": -1,
                "meta": node_meta,
                "_norm_label": nk_lbl,
                "_norm_hk": nk_hk,
            }
        else:
            # 규범 계층에서 재등장한 기관 노드는 press_only 표식을 해제
            if not is_press and not node_meta.get("press_only") and existing["meta"].get("press_only"):
                existing["meta"].pop("press_only", None)
            # 더 높은 신뢰도나 구체적 정보로 보강(기존 정본 유지; 단 PRESS는 INFERRED 고정)
            if existing["kind"] == "press" or is_press:
                existing["confidence"] = CONFIDENCE_INFERRED
                existing["meta"]["source_role"] = cg.SOURCE_ROLE_CONTEXT_ONLY
                existing["meta"]["non_binding"] = True
            elif CONFIDENCE_RANK.get(confidence, 0) > CONFIDENCE_RANK.get(existing["confidence"], 0):
                existing["confidence"] = confidence
            if label and (not existing["label"] or existing["label"] == node_id):
                existing["label"] = clean_lbl
                existing["_norm_label"] = nk_lbl
            if human_key and not existing["human_key"]:
                existing["human_key"] = human_key
                existing["_norm_hk"] = nk_hk
            if src_type and not existing["src_type"]:
                existing["src_type"] = src_type
            if doc_id and not existing["doc_id"]:
                existing["doc_id"] = doc_id
            if state and existing["kind"] != "press" and (not existing["state"] or state == "certified_g"):
                existing["state"] = state
            if node_meta:
                for mk, mv in node_meta.items():
                    if mk == "press_only":
                        continue
                    if mv not in (None, "", []):
                        existing["meta"][mk] = mv

        for al in [human_key, *(aliases or [])]:
            if al:
                self.aliases[al] = node_id
                nk = _norm_key(al)
                if nk:
                    self.aliases.setdefault(nk, node_id)
        if nk_lbl and node_id not in self._label_index[nk_lbl]:
            self._label_index[nk_lbl].append(node_id)
        return node_id

    def _add_edge(
        self,
        src: str | None,
        dst: str | None,
        rel: str,
        confidence: str,
        evidence: str = "",
        meta: dict[str, Any] | None = None,
    ) -> None:
        if not src or not dst or src == dst:
            return
        if src in self._blocked_ids or dst in self._blocked_ids:
            return
        if src not in self.nodes or dst not in self.nodes:
            return
        if confidence not in CONFIDENCE_RANK:
            confidence = CONFIDENCE_INFERRED

        # PRESS(비구속 보충 컨텍스트) 엣지는 반드시 INFERRED + non_binding=True로 고정
        edge_meta = dict(meta or {})
        is_press_edge = (
            self.nodes[src]["kind"] == "press"
            or self.nodes[dst]["kind"] == "press"
            or cg.is_non_binding_key(src)
            or cg.is_non_binding_key(dst)
            or edge_meta.get("non_binding") is True
            or edge_meta.get("source_role") == cg.SOURCE_ROLE_CONTEXT_ONLY
        )
        if is_press_edge:
            confidence = CONFIDENCE_INFERRED
            edge_meta["source_role"] = cg.SOURCE_ROLE_CONTEXT_ONLY
            edge_meta["non_binding"] = True

        key = (src, dst, rel)
        existing = self.edges.get(key)
        if existing is None:
            self.edges[key] = {
                "src": src,
                "dst": dst,
                "rel": rel,
                "confidence": confidence,
                "weight": CONFIDENCE_COST[confidence],
                "evidence": _clean_label(evidence, max_len=64),
                "meta": edge_meta,
            }
        else:
            # 상위 신뢰도 우선 승격(CERTIFIED > EXTRACTED > INFERRED; 단 PRESS 엣지는 INFERRED 고정)
            if is_press_edge:
                existing["confidence"] = CONFIDENCE_INFERRED
                existing["weight"] = CONFIDENCE_COST[CONFIDENCE_INFERRED]
            elif CONFIDENCE_RANK[confidence] > CONFIDENCE_RANK[existing["confidence"]]:
                existing["confidence"] = confidence
                existing["weight"] = CONFIDENCE_COST[confidence]
                if evidence:
                    existing["evidence"] = _clean_label(evidence, max_len=64)
            elif evidence and not existing["evidence"]:
                existing["evidence"] = _clean_label(evidence, max_len=64)
            if edge_meta:
                existing["meta"].update({k: v for k, v in edge_meta.items() if v not in (None, "", [])})

    # --- 결정론적 그래프 구축 -------------------------------------------------

    @classmethod
    def build(
        cls,
        view_rows: list[dict[str, Any]],
        ledger_rows: list[dict[str, Any]],
        cert_rows: list[dict[str, Any]] | None = None,
        inquiry_rows: list[dict[str, Any]] | None = None,
        confirmed_rows: list[dict[str, Any]] | None = None,
        relation_rows: list[dict[str, Any]] | None = None,
        press_rows: list[dict[str, Any]] | None = None,
        include_press_stubs: bool = False,
        expc_rows: list[dict[str, Any]] | None = None,
        expc_db: str | Path | None = None,
        expc_limit: int | None = None,
        lawids_db: str | Path | None = None,
        include_unmatched_expc: bool = False,
        bridges_db: str | Path | None = None,
        run_louvain: bool = True,
    ) -> "KnowledgeGraph":
        g = cls()
        certs = cert_rows or []
        inquiries = inquiry_rows or []
        g._blocked_ids = _latest_blocked_identities(view_rows, certs)

        # 빠른 이름 조회 테이블
        doc_by_norm_name: dict[str, str] = {}
        doc_name_by_id: dict[str, str] = {}
        service_by_norm_name: dict[str, str] = {}
        service_by_id: dict[str, str] = {}
        article_keys: set[str] = set()

        def ensure_unit_chain(
            unit_key: str,
            *,
            label: str = "",
            human_key: str = "",
            law_name: str = "",
            article: str = "",
            confidence: str = CONFIDENCE_EXTRACTED,
            evidence: str = "",
            extra_meta: dict[str, Any] | None = None,
        ) -> str | None:
            src_type, doc_id, rest = _parse_unit_key(unit_key)
            if src_type in ("G24", "BOKJI"):
                svc_label = label or law_name or doc_id
                nid = g._upsert_node(
                    unit_key,
                    "service",
                    svc_label,
                    human_key=human_key,
                    src_type=src_type,
                    doc_id=doc_id,
                    confidence=confidence,
                    meta=extra_meta,
                    aliases=[f"{src_type}:{doc_id}", f"{src_type}:{doc_id}/card"],
                )
                if nid:
                    service_by_id[doc_id] = nid
                    if svc_label:
                        service_by_norm_name.setdefault(_norm_key(svc_label), nid)
                return nid

            if src_type == "ORDANNEX":
                form_label = label or f"{law_name} {article}".strip() or doc_id
                nid = g._upsert_node(
                    unit_key,
                    "form",
                    form_label,
                    human_key=human_key,
                    src_type=src_type,
                    doc_id=doc_id,
                    confidence=confidence,
                    meta=extra_meta,
                    aliases=[f"ORDANNEX:{doc_id}", f"ORDANNEX:{doc_id}/form"],
                )
                return nid

            doc_kind = src_type.lower() if src_type in ("LAW", "ORDIN", "ADMRUL") else "law"
            doc_key = f"{src_type}:{doc_id}" if src_type in ("LAW", "ORDIN", "ADMRUL") else doc_id
            doc_lbl = law_name or doc_name_by_id.get(doc_key) or doc_id
            g._upsert_node(
                doc_key,
                doc_kind,
                doc_lbl,
                human_key=doc_lbl,
                src_type=src_type,
                doc_id=doc_id,
                confidence=confidence,
            )
            doc_name_by_id.setdefault(doc_key, doc_lbl)
            if doc_lbl:
                doc_by_norm_name.setdefault(_norm_key(doc_lbl), doc_key)

            art = article or _extract_article_segment(rest)
            parent_id = doc_key
            if art:
                art_key = f"{doc_key}/{art}"
                art_hk = f"{cg.slug(doc_lbl)}/{art}" if doc_lbl else ""
                g._upsert_node(
                    art_key,
                    "article",
                    f"{doc_lbl} {art}".strip(),
                    human_key=art_hk,
                    src_type=src_type,
                    doc_id=doc_id,
                    confidence=confidence,
                )
                article_keys.add(art_key)
                g._add_edge(doc_key, art_key, "HAS_ARTICLE", confidence, evidence=evidence or art_key)
                parent_id = art_key

            if unit_key == doc_key or unit_key == parent_id:
                if extra_meta and unit_key in g.nodes:
                    g.nodes[unit_key]["meta"].update({k: v for k, v in extra_meta.items() if v not in (None, "", [])})
                return unit_key

            unit_lbl = label or f"{doc_lbl} {art} {rest.split('/', 1)[-1] if '/' in rest else rest}".strip()
            uid = g._upsert_node(
                unit_key,
                "unit",
                unit_lbl,
                human_key=human_key,
                src_type=src_type,
                doc_id=doc_id,
                confidence=confidence,
                meta=extra_meta,
            )
            g._add_edge(parent_id, uid, "HAS_UNIT", confidence, evidence=evidence or unit_key)
            return uid

        # 1) Layer 1: ledger.jsonl → LAW/ORDIN/ADMRUL/G24 노드 및 구조 엣지
        #    비구속 보충 컨텍스트(PRESS / context_only)는 Layer 1 규범 노드에서 제외
        ledger_by_key: dict[str, dict[str, Any]] = {}
        ledger_by_hk: dict[str, dict[str, Any]] = {}
        for row in ledger_rows:
            if cg.is_non_binding_row(row):
                continue
            uk = str(row.get("unit_key") or "")
            if not uk or cg.is_non_binding_key(uk):
                continue
            ledger_by_key.setdefault(uk, row)
            hk_val = str(row.get("human_key") or "")
            if hk_val:
                ledger_by_hk.setdefault(hk_val, row)
            src_type = str(row.get("src_type") or "")
            if not src_type:
                if row.get("kind") == "gov24_service" or uk.startswith("G24:"):
                    src_type = "G24"
                elif row.get("kind") == "bokjiro_service" or uk.startswith("BOKJI:"):
                    src_type = "BOKJI"
                elif row.get("kind") == "ordin_annex_form" or uk.startswith("ORDANNEX:"):
                    src_type = "ORDANNEX"
                elif uk.startswith("ORDIN:"):
                    src_type = "ORDIN"
                elif uk.startswith("ADMRUL:"):
                    src_type = "ADMRUL"
                else:
                    src_type = "LAW"
            law_name = str(row.get("law_name") or row.get("title") or "")
            article = str(row.get("article") or "")
            unit_part = str(row.get("unit") or "")
            lbl = (
                law_name if src_type in ("G24", "BOKJI")
                else f"{law_name} {article}".strip() if src_type == "ORDANNEX"
                else f"{law_name} {article} {unit_part}".strip()
            )
            meta: dict[str, Any] = {}
            if row.get("effective"):
                meta["effective"] = row["effective"]
            if row.get("work_id"):
                meta["work_id"] = row["work_id"]
            if row.get("org"):
                meta["org"] = row["org"]
            uid = ensure_unit_chain(
                uk,
                label=lbl,
                human_key=str(row.get("human_key") or ""),
                law_name=law_name,
                article=article,
                confidence=CONFIDENCE_EXTRACTED,
                evidence=uk,
                extra_meta=meta,
            )
            if src_type in ("G24", "BOKJI", "ORDANNEX") and uid:
                org = str(row.get("org") or "").strip()
                if org:
                    ag_id = f"AGENCY:{_norm_key(org)}"
                    g._upsert_node(ag_id, "agency", org, confidence=CONFIDENCE_EXTRACTED)
                    g._add_edge(uid, ag_id, "HANDLED_BY", CONFIDENCE_EXTRACTED, evidence=uk)

        # 1b) ledger 원문 기반 결정론적 법령 근거·교차 인용 엣지
        for row in ledger_rows:
            if cg.is_non_binding_row(row):
                continue
            uk = str(row.get("unit_key") or "")
            text = str(row.get("text") or "")
            if not uk or not text or uk not in g.nodes:
                continue
            src_type, doc_id, _ = _parse_unit_key(uk)

            if src_type in ("G24", "BOKJI"):
                for sec_kind, body in _G24_BASIS_SEC_RE.findall(text):
                    for raw_item in body.split("||"):
                        item = raw_item.strip()
                        if not item or item in ("해당없음", "없음"):
                            continue
                        m = _G24_BASIS_ITEM_RE.match(item)
                        if not m:
                            continue
                        ref_name = _WS_RE.sub(" ", m.group(1)).strip()
                        paren = m.group(2) or ""
                        if len(ref_name) < 2:
                            continue
                        nref = _norm_key(ref_name)
                        art_m = _ARTICLE_IN_PAREN_RE.search(paren)
                        art_str = art_m.group(1) if art_m else ""

                        target_doc = doc_by_norm_name.get(nref)
                        if target_doc:
                            if art_str:
                                target_art = f"{target_doc}/{art_str}"
                                if target_art not in g.nodes:
                                    g._upsert_node(
                                        target_art,
                                        "article",
                                        f"{doc_name_by_id.get(target_doc, ref_name)} {art_str}",
                                        src_type=target_doc.split(":")[0],
                                        doc_id=target_doc.split(":", 1)[-1],
                                        confidence=CONFIDENCE_EXTRACTED,
                                    )
                                    g._add_edge(target_doc, target_art, "HAS_ARTICLE", CONFIDENCE_EXTRACTED, evidence=uk)
                                g._add_edge(uk, target_art, "LEGAL_BASIS", CONFIDENCE_EXTRACTED, evidence=uk)
                            else:
                                g._add_edge(uk, target_doc, "LEGAL_BASIS", CONFIDENCE_EXTRACTED, evidence=uk)
                        else:
                            ref_prefix = {"법령": "LAW_REF", "자치법규": "ORDIN_REF", "행정규칙": "ADMRUL_REF"}[sec_kind]
                            ref_id = f"{ref_prefix}:{nref}"
                            g._upsert_node(ref_id, "law_ref", ref_name, confidence=CONFIDENCE_EXTRACTED)
                            doc_by_norm_name.setdefault(nref, ref_id)
                            doc_name_by_id.setdefault(ref_id, ref_name)
                            g._add_edge(uk, ref_id, "LEGAL_BASIS", CONFIDENCE_EXTRACTED, evidence=uk)
            else:
                doc_key = f"{src_type}:{doc_id}" if src_type in ("LAW", "ORDIN", "ADMRUL") else doc_id
                own_art = str(row.get("article") or "")
                # 타 법령 인용: 「법령명」 제N조
                for cited_law, cited_art in _CROSS_LAW_CITE_RE.findall(text):
                    cited_law_clean = _WS_RE.sub(" ", cited_law).strip()
                    if not _STATUTE_SUFFIX_RE.search(cited_law_clean):
                        continue
                    nlaw = _norm_key(cited_law_clean)
                    target_doc = doc_by_norm_name.get(nlaw)
                    if target_doc and target_doc != doc_key:
                        if cited_art and f"{target_doc}/{cited_art}" in g.nodes:
                            g._add_edge(uk, f"{target_doc}/{cited_art}", "CITES_ARTICLE", CONFIDENCE_EXTRACTED, evidence=uk)
                        else:
                            g._add_edge(uk, target_doc, "CITES_LAW", CONFIDENCE_EXTRACTED, evidence=uk)
                    elif not target_doc:
                        ref_id = f"LAW_REF:{nlaw}"
                        g._upsert_node(ref_id, "law_ref", cited_law_clean, confidence=CONFIDENCE_EXTRACTED)
                        doc_by_norm_name.setdefault(nlaw, ref_id)
                        doc_name_by_id.setdefault(ref_id, cited_law_clean)
                        g._add_edge(uk, ref_id, "CITES_LAW", CONFIDENCE_EXTRACTED, evidence=uk)

                # 동일 법령 내 다른 조문 인용: 제N조(의M) — 장부에 실존하는 조문만 연결
                for art_no, branch in _SAME_LAW_ART_RE.findall(text):
                    art_str = f"제{art_no}조" + (f"의{branch}" if branch else "")
                    if art_str == own_art:
                        continue
                    target_art = f"{doc_key}/{art_str}"
                    if target_art in article_keys:
                        g._add_edge(uk, target_art, "CITES_ARTICLE", CONFIDENCE_EXTRACTED, evidence=uk)

        def _find_ledger_unit(uk_hint: str, tag_id_hint: str = "") -> dict[str, Any] | None:
            for cand in (uk_hint, tag_id_hint.split("~")[0] if tag_id_hint else ""):
                if not cand:
                    continue
                if cand in ledger_by_key:
                    return ledger_by_key[cand]
                if cand in ledger_by_hk:
                    return ledger_by_hk[cand]
                parts = cand.split("/")
                if len(parts) >= 3:
                    norm_cand = "/".join([parts[0], parts[1], cg.unit_label(parts[2])])
                    if norm_cand in ledger_by_key:
                        return ledger_by_key[norm_cand]
                    if norm_cand in ledger_by_hk:
                        return ledger_by_hk[norm_cand]
            return None

        # 2) Layer 2: ACTIVE view.jsonl → slot_key 태그·회-1 인증·근-1~4 추출 엣지
        #    rejected / out_of_scope / overridden 완전 차단
        view_states_by_ident: dict[str, set[str]] = defaultdict(set)
        for r in view_rows:
            r_ident = str(r.get("identity") or "")
            r_state = str(r.get("state") or "")
            if r_ident and r_state:
                view_states_by_ident[r_ident].add(r_state)

        certified_g_identities: set[str] = {
            ident for ident, states in view_states_by_ident.items() if "certified_g" in states
        }
        for row in view_rows:
            state = str(row.get("state") or "")
            ident = str(row.get("identity") or "")
            tag_id = str(row.get("tag_id") or "")
            if state in SKIP_CLAIM_STATES or ident in g._blocked_ids or tag_id in g._blocked_ids:
                continue
            if cg.is_non_binding_row(row) or cg.is_non_binding_key(row.get("unit_key")) or cg.is_non_binding_key(ident):
                continue
            if not ident:
                ident = f"{row.get('category', '')}::{tag_id}"

            conf = _row_confidence(row)
            uk = str(row.get("unit_key") or "")
            # P0-1 ②: 장부에서 삭제된 stale 단위는 ensure_unit_chain으로 부활시키지 않는다
            if uk and uk not in g.nodes and state != "stale" and _find_ledger_unit(uk, tag_id) is not None:
                ensure_unit_chain(
                    uk,
                    human_key=str(row.get("human_key") or ""),
                    confidence=conf,
                    evidence=tag_id or ident,
                )
            uk_active = uk if (uk and uk in g.nodes) else ""

            cat = str(row.get("category") or "")
            fields = row.get("fields") or {}
            cert = row.get("cert") or {}
            inq_ref = ""
            if isinstance(cert, dict):
                inq_ref = _extract_reply_ref(cert.get("ref"), cert.get("inquiry_id"))

            ev_ref = inq_ref or tag_id or ident
            tag_meta: dict[str, Any] = {"category": cat, "state": state}
            if row.get("mech") is not None:
                tag_meta["mech"] = row["mech"]
            if inq_ref:
                tag_meta["inq_id"] = inq_ref
            # 저토큰 핵심 필드만 요약 보관
            compact_fields = {
                k: v for k, v in fields.items()
                if k not in certify.INQUIRY_META_KEYS
                and v not in (None, "", [])
            }
            if compact_fields:
                tag_meta["fields"] = dict(list(compact_fields.items())[:5])

            tid_node = g._upsert_node(
                ident,
                "tag",
                _compact_tag_label(row),
                human_key=tag_id,
                state=state,
                confidence=conf,
                meta=tag_meta,
                aliases=[tag_id] if tag_id else None,
            )
            if uk_active and tid_node:
                g._add_edge(uk_active, tid_node, "HAS_TAG", conf, evidence=ev_ref)

            st_u, did_u, _ = _parse_unit_key(uk_active) if uk_active else ("", "", "")
            doc_scope = f"{st_u}:{did_u}" if (st_u and did_u) else (uk_active or ident)

            # 카테고리별 의미 엣지(신뢰도는 태그의 conf를 그대로 상속: 회-1이면 CERTIFIED!)
            if cat == "apply_duty":
                receiver = str(fields.get("receiver") or "").strip()
                if receiver:
                    ag_id = f"AGENCY:{_norm_key(receiver)}"
                    g._upsert_node(ag_id, "agency", receiver, confidence=conf)
                    if uk_active:
                        g._add_edge(uk_active, ag_id, "HANDLED_BY", conf, evidence=ev_ref)
                    if tid_node:
                        g._add_edge(tid_node, ag_id, "HANDLED_BY", conf, evidence=ev_ref)
                cond = str(fields.get("cond") or "").strip()
                if cond:
                    ncond = _norm_key(cond)
                    # P1-4.2: 범용 상투어('허가요건', '제출명령' 등) 전역 가짜 허브 단락 방지
                    pre_id = f"PRE:{doc_scope}:{ncond}" if ncond in _GENERIC_COND_LABELS else f"PRE:{ncond}"
                    g._upsert_node(pre_id, "prerequisite", cond, confidence=conf)
                    if uk_active:
                        g._add_edge(uk_active, pre_id, "REQUIRES_COND", conf, evidence=ev_ref)
                    if tid_node:
                        g._add_edge(tid_node, pre_id, "REQUIRES_COND", conf, evidence=ev_ref)

            elif cat == "shared_docs":
                doc_name = str(fields.get("doc") or "").strip()
                if doc_name:
                    sharing = str(fields.get("sharing") or "").strip()
                    target = str(fields.get("target") or "").strip()
                    procedure = str(fields.get("procedure") or "").strip()
                    dn_id = f"DOC:{_norm_key(doc_name)}"
                    g._upsert_node(
                        dn_id,
                        "doc",
                        doc_name,
                        confidence=conf,
                        meta={"sharing": sharing} if sharing else None,
                    )
                    edge_meta = {
                        k: v for k, v in (
                            ("sharing", sharing),
                            ("target", target),
                            ("procedure", procedure),
                        ) if v
                    }
                    if uk_active:
                        g._add_edge(uk_active, dn_id, "REQUIRES_DOC", conf, evidence=ev_ref, meta=edge_meta)
                    if tid_node:
                        g._add_edge(tid_node, dn_id, "REQUIRES_DOC", conf, evidence=ev_ref, meta=edge_meta)

            elif cat == "penalty":
                cited_raw = str(fields.get("cited_article") or "").strip()
                if cited_raw and "「" not in cited_raw and st_u in ("LAW", "ORDIN", "ADMRUL") and did_u:
                    own_art_p = _extract_article_segment(_parse_unit_key(uk_active)[2]) if uk_active else ""
                    pen_meta = {
                        k: v for k, v in (
                            ("sanction", str(fields.get("sanction") or "").strip()),
                            ("max_amount", str(fields.get("max_amount") or "").strip()),
                        ) if v
                    }
                    seen_p_arts: set[str] = set()
                    for art_str, in_range in _own_cited_articles(cited_raw, doc_name_by_id.get(doc_scope, "")):
                        if art_str == own_art_p or art_str in seen_p_arts:
                            continue
                        seen_p_arts.add(art_str)
                        target_art = f"{doc_scope}/{art_str}"
                        if target_art not in g.nodes:
                            ensure_unit_chain(
                                target_art,
                                law_name=doc_name_by_id.get(doc_scope, ""),
                                article=art_str,
                                confidence=conf,
                                evidence=ev_ref,
                            )
                        if target_art in g.nodes:
                            edge_meta = {**pen_meta, "via": "article_range"} if in_range else pen_meta
                            if uk_active:
                                g._add_edge(uk_active, target_art, "PENALIZES", conf, evidence=ev_ref, meta=edge_meta)
                            if tid_node:
                                g._add_edge(tid_node, target_art, "PENALIZES", conf, evidence=ev_ref, meta=edge_meta)

            elif cat == "law_defs":
                ref_str = str(fields.get("ref") or "").strip()
                if ref_str:
                    cites_found = list(_CROSS_LAW_CITE_RE.findall(ref_str))
                    if not cites_found:
                        cites_found = _unbracketed_statute_cites(ref_str, doc_by_norm_name)
                    def_meta: dict[str, Any] = {"via": "law_defs_ref"}
                    if fields.get("term"):
                        def_meta["term"] = str(fields["term"]).strip()[:64]
                    seen_refs: set[tuple[str, str]] = set()
                    for cited_law, cited_art in cites_found:
                        cited_law_clean = _WS_RE.sub(" ", cited_law).strip()
                        if not _STATUTE_SUFFIX_RE.search(cited_law_clean):
                            continue
                        nlaw = _norm_key(cited_law_clean)
                        if not nlaw or nlaw in _BARE_STATUTE_ALIASES:
                            continue
                        rkey = (nlaw, cited_art or "")
                        if rkey in seen_refs:
                            continue
                        seen_refs.add(rkey)
                        target_doc = doc_by_norm_name.get(nlaw)
                        if target_doc and target_doc != doc_scope:
                            if cited_art and f"{target_doc}/{cited_art}" in g.nodes:
                                dst_node = f"{target_doc}/{cited_art}"
                                rel_name = "CITES_ARTICLE"
                            else:
                                dst_node = target_doc
                                rel_name = "CITES_LAW"
                        elif not target_doc:
                            is_ordin_ref = cited_law_clean.endswith(("조례", "조례 시행규칙", "조례시행규칙"))
                            ref_prefix = "ORDIN_REF" if is_ordin_ref else "LAW_REF"
                            dst_node = f"{ref_prefix}:{nlaw}"
                            g._upsert_node(dst_node, "law_ref", cited_law_clean, confidence=conf)
                            doc_by_norm_name.setdefault(nlaw, dst_node)
                            doc_name_by_id.setdefault(dst_node, cited_law_clean)
                            rel_name = "CITES_LAW"
                        else:
                            continue
                        if uk_active:
                            g._add_edge(uk_active, dst_node, rel_name, conf, evidence=ev_ref, meta=def_meta)
                        if tid_node:
                            g._add_edge(tid_node, dst_node, rel_name, conf, evidence=ev_ref, meta=def_meta)

            elif cat == "delegation":
                to_norm = str(fields.get("to_norm") or fields.get("to") or "").strip()
                if to_norm:
                    linked_decree = False
                    if uk_active and st_u and did_u:
                        base_name = doc_name_by_id.get(f"{st_u}:{did_u}", "")
                        if base_name:
                            suffix = "시행령" if "대통령령" in to_norm else ("시행규칙" if "부령" in to_norm or "총리령" in to_norm else "")
                            if suffix:
                                cand = doc_by_norm_name.get(_norm_key(f"{base_name}{suffix}"))
                                if cand:
                                    g._add_edge(uk_active, cand, "DELEGATES_TO", conf, evidence=ev_ref)
                                    linked_decree = True
                    if not linked_decree:
                        # P1-4.2: 미해결 위임 대상을 문서별로 격리해 무관한 법률 간 2홉 단락을 원천 차단
                        del_id = f"DELEG:{doc_scope}:{_norm_key(to_norm)}"
                        g._upsert_node(del_id, "prerequisite", f"위임({to_norm})", confidence=conf)
                        if uk_active:
                            g._add_edge(uk_active, del_id, "DELEGATES_TO", conf, evidence=ev_ref)
                        if tid_node:
                            g._add_edge(tid_node, del_id, "DELEGATES_TO", conf, evidence=ev_ref)

            elif cat == "g24.cond.groups":
                axis = str(fields.get("axis") or "").strip()
                if axis and axis not in ("없음", "기타"):
                    grp_id = f"GROUP:{_norm_key(axis)}"
                    g._upsert_node(grp_id, "group", f"대상군:{axis}", confidence=conf)
                    if uk_active:
                        g._add_edge(uk_active, grp_id, "TARGET_GROUP", conf, evidence=ev_ref)
            else:
                # P1-11 & Plug-in Spec v2: 커스텀 스키마 JSON의 graph.org_fields 및 선언적 graph_mapping 자동 매핑
                spec = cg.get_schema_spec(cat)
                org_fields = ((spec.get("graph") or {}).get("org_fields") or []) if spec else []
                for org_f in org_fields:
                    org_val = str(fields.get(org_f) or "").strip()
                    if org_val:
                        ag_id = f"AGENCY:{_norm_key(org_val)}"
                        g._upsert_node(ag_id, "agency", org_val, confidence=conf)
                        if uk_active:
                            g._add_edge(uk_active, ag_id, "HANDLED_BY", conf, evidence=ev_ref)
                        if tid_node:
                            g._add_edge(tid_node, ag_id, "HANDLED_BY", conf, evidence=ev_ref)
                if spec and ((spec.get("guards") or {}).get("graph_mapping") or spec.get("graph_mapping")):
                    merged_for_map = dict(fields)
                    if "q" not in merged_for_map and row.get("cite"):
                        merged_for_map["q"] = row.get("cite")
                    for mp in cg.resolve_graph_mapping(merged_for_map, spec, row_meta={"unit_key": uk}):
                        rel_m = mp["relation"]
                        target_id = ""
                        if mp["unit_key"] and mp["unit_key"] in g.nodes:
                            target_id = mp["unit_key"]
                        elif mp["law_name"]:
                            doc_hit = doc_by_norm_name.get(_norm_key(mp["law_name"]))
                            if doc_hit:
                                art_cand = f"{doc_hit}/{mp['article']}" if mp["article"] else ""
                                target_id = art_cand if (art_cand and art_cand in g.nodes) else doc_hit
                        if not target_id:
                            target_id = mp["target_key"]
                            lbl = f"{mp['law_name']} {mp['article']}".strip() if mp["law_name"] else target_id
                            g._upsert_node(
                                target_id,
                                "law_ref",
                                lbl,
                                human_key=mp["human_key"],
                                confidence=conf,
                            )
                        if tid_node and target_id != tid_node:
                            g._add_edge(tid_node, target_id, rel_m, conf, evidence=ev_ref)
                        if uk_active and target_id != uk_active:
                            g._add_edge(uk_active, target_id, rel_m, conf, evidence=ev_ref)

            if inq_ref:
                inq_node = g._upsert_node(
                    inq_ref,
                    "inquiry",
                    f"{inq_ref} ({cert.get('by') or ''})".strip(),
                    state="answered" if conf == CONFIDENCE_CERTIFIED else state,
                    confidence=conf,
                )
                rel_name = "CERTIFIES" if conf == CONFIDENCE_CERTIFIED else "QUERIES"
                if tid_node:
                    g._add_edge(inq_node, tid_node, rel_name, conf, evidence=inq_ref)
                if uk_active:
                    g._add_edge(inq_node, uk_active, "QUERIES_UNIT", conf, evidence=inq_ref)

        # 3) Layer 3a: certifications.jsonl → 회-1(tier_g) 공식 회신 직접 반영(승격 보장, 단 stale·삭제·reject·미입력 차단)
        answered_inq_ids: set[str] = set()
        rejected_inq_ids: set[str] = set()
        stale_inq_ids: set[str] = set()

        certs_by_ident: dict[str, list[dict[str, Any]]] = defaultdict(list)
        pending_certs_by_inq: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for c in certs:
            c_ident = str(c.get("identity") or "")
            if c_ident:
                certs_by_ident[c_ident].append(c)
            ref_all = _extract_reply_ref(c.get("ref"), c.get("inquiry_id"))
            if ref_all and c.get("decision") == "pending_agency_reply":
                pending_certs_by_inq[ref_all].append(c)

        for ident, ident_certs in certs_by_ident.items():
            g_list = [
                c for c in ident_certs
                if c.get("level") == "tier_g" and c.get("decision") != "pending_agency_reply"
            ]
            if not g_list:
                continue
            folded = certify._fold_tier_g_history(certify.sort_tier_g(g_list))
            if folded["out_of_scope_cert"] is not None:
                continue
            last = folded["gold_cert"]
            if last is None:
                for rc in folded["rejected_vhs"].values():
                    rmw = _extract_reply_ref(rc.get("ref"), rc.get("inquiry_id"))
                    if rmw:
                        rejected_inq_ids.add(rmw)
                continue
            dec = str(last.get("decision") or "")
            inq_id = _extract_reply_ref(last.get("ref"), last.get("inquiry_id"))

            if ident in g._blocked_ids:
                continue
            if dec not in ("certify", "dispute", "supplement"):
                continue
            if folded["gold_missing_af"]:
                continue

            # P0-1 ②: view_rows 상태 및 현재 장부(unit_sha/watched_sha/실존 여부) 대조 → stale·삭제 단위는 CERTIFIED 역승격·부활 금지
            uk = str(last.get("unit_key") or "")
            v_states = view_states_by_ident.get(ident, set())
            unit_row = _find_ledger_unit(uk, str(last.get("tag_id") or ""))
            is_stale_cert, _ = certify._check_staleness(last, unit_row)
            is_stale_view = bool(v_states) and ("certified_g" not in v_states) and ("stale" in v_states)
            if is_stale_cert or is_stale_view or unit_row is None:
                if inq_id:
                    stale_inq_ids.add(inq_id)
                continue
            if v_states and "certified_g" not in v_states:
                continue

            eff_uk = str(unit_row.get("unit_key") or uk)
            if inq_id:
                answered_inq_ids.add(inq_id)
            if ident and ident in g.nodes:
                g.nodes[ident]["confidence"] = CONFIDENCE_CERTIFIED
                if eff_uk and eff_uk in g.nodes:
                    g._add_edge(eff_uk, ident, "HAS_TAG", CONFIDENCE_CERTIFIED, evidence=inq_id or ident)
            if inq_id:
                inq_node = g._upsert_node(
                    inq_id,
                    "inquiry",
                    f"{inq_id} ({last.get('by') or ''})".strip(),
                    state="answered",
                    confidence=CONFIDENCE_CERTIFIED,
                )
                if eff_uk and eff_uk in g.nodes:
                    g._add_edge(inq_node, eff_uk, "CERTIFIES_UNIT", CONFIDENCE_CERTIFIED, evidence=inq_id)
                if ident in g.nodes:
                    g._add_edge(inq_node, ident, "CERTIFIES", CONFIDENCE_CERTIFIED, evidence=inq_id)
                if last.get("by"):
                    ag_id = f"AGENCY:{_norm_key(str(last['by']))}"
                    g._upsert_node(ag_id, "agency", str(last["by"]), confidence=CONFIDENCE_CERTIFIED)
                    g._add_edge(inq_node, ag_id, "ANSWERED_BY", CONFIDENCE_CERTIFIED, evidence=inq_id)

        # 4) Layer 3b: inquiries.jsonl → INQ-xxx 다중 근거 단위(G24 ↔ LAW ↔ ORDIN) 교량
        #    P0-1 ②: reject된 질의, stale 질의, 삭제된 근거 단위는 CERTIFIED 승격 및 ensure_unit_chain 부활 금지
        for p in inquiries:
            status = str(p.get("status") or "")
            if status not in ("pending_agency_reply", "answered", "stale"):
                continue
            inq_id = str(p.get("inq_id") or "")
            if not inq_id or inq_id in g._blocked_ids or inq_id in rejected_inq_ids:
                continue

            primary_uk = str(p.get("primary_unit_key") or "")
            is_unmapped_uk = primary_uk.startswith("UNMAPPED:")
            primary_in_graph = bool(primary_uk and not is_unmapped_uk and primary_uk in g.nodes)

            # pending_agency_reply 기록이 있으면 해당 시점 unit_sha 대조로 개정·삭제 감지
            pending_stale = False
            for pc in pending_certs_by_inq.get(inq_id, ()):
                p_unit = _find_ledger_unit(str(pc.get("unit_key") or primary_uk), str(pc.get("tag_id") or ""))
                if certify._check_staleness(pc, p_unit)[0]:
                    pending_stale = True
                    break

            linked_golds = [str(gid) for gid in (p.get("linked_gold_identities") or []) if gid]
            linked_stale = bool(linked_golds) and all(
                "stale" in view_states_by_ident.get(gid, set())
                and "certified_g" not in view_states_by_ident.get(gid, set())
                for gid in linked_golds
            )

            is_stale_inq = (
                status == "stale"
                or inq_id in stale_inq_ids
                or (inq_id not in answered_inq_ids and pending_stale)
                or (bool(primary_uk) and not is_unmapped_uk and not primary_in_graph)
                or linked_stale
            )
            if is_stale_inq:
                p_conf = CONFIDENCE_INFERRED
                eff_status = "stale"
            elif inq_id in answered_inq_ids:
                # P1-4.1: inquiries.jsonl의 status='answered' 단독으로는 절대 CERTIFIED를 발급하지 않고,
                # 반드시 certifications.jsonl 검증(answered_inq_ids)을 통과한 경우에만 CERTIFIED 부여
                p_conf = CONFIDENCE_CERTIFIED
                eff_status = "answered"
            else:
                p_conf = CONFIDENCE_INFERRED
                eff_status = "pending_agency_reply" if status == "answered" else status

            qsum = str(p.get("question_summary") or inq_id)
            inq_node = g._upsert_node(
                inq_id,
                "inquiry",
                qsum,
                state=eff_status,
                confidence=p_conf,
                meta={"agency": p.get("agency_name") or "", "category": p.get("category") or ""},
            )
            if primary_uk and primary_in_graph:
                g._add_edge(inq_node, primary_uk, "INQUIRY_FOR", p_conf, evidence=inq_id)
            for tu in p.get("target_units") or []:
                tu_s = str(tu or "")
                if not tu_s or tu_s.startswith("UNMAPPED:"):
                    continue
                if tu_s not in g.nodes:
                    # 삭제·개정·회신완료 질의는 장부에 없는 단위를 부활시키지 않으며, 회신 대기 중 부속 근거 참조만 INFERRED로 허용
                    if not is_stale_inq and p_conf == CONFIDENCE_INFERRED and tu_s != primary_uk:
                        ensure_unit_chain(tu_s, confidence=CONFIDENCE_INFERRED, evidence=inq_id)
                    else:
                        continue
                g._add_edge(inq_node, tu_s, "QUERIES_UNIT", p_conf, evidence=inq_id)
            ag_name = str(p.get("agency_name") or "").strip()
            if ag_name and not ag_name.startswith("["):
                ag_id = f"AGENCY:{_norm_key(ag_name)}"
                g._upsert_node(ag_id, "agency", ag_name, confidence=p_conf)
                g._add_edge(inq_node, ag_id, "SUBMITTED_TO", p_conf, evidence=inq_id)
            for gid_s in linked_golds:
                if gid_s not in g._blocked_ids and gid_s in g.nodes:
                    g._add_edge(inq_node, gid_s, "LINKED_GOLD", p_conf, evidence=inq_id)

        # 5) 선택적 확정 데이터(data/confirmed: shared_docs, gov24_income_unit) → EXTRACTED
        for cr in confirmed_rows or []:
            task = str(cr.get("task") or "")
            grade = str(cr.get("grade") or "")
            conf = CONFIDENCE_EXTRACTED if grade == "확정" else CONFIDENCE_INFERRED
            ev = str(cr.get("id") or "")
            src_info = cr.get("src") or {}
            if task == "shared_docs":
                val = cr.get("value") or {}
                doc_name = str(val.get("doc") or "").strip()
                law_id = str(src_info.get("law_id") or "").strip()
                art = str(src_info.get("art") or "").strip()
                law_name = str(src_info.get("law") or cr.get("subject_name") or "").strip()
                if not doc_name or not law_id:
                    continue
                uk = f"LAW:{law_id}/{art}" if art else f"LAW:{law_id}"
                ensure_unit_chain(
                    uk,
                    law_name=law_name.replace(f" {art}", "").strip() if art else law_name,
                    article=art,
                    confidence=conf,
                    evidence=ev,
                )
                dn_id = f"DOC:{_norm_key(doc_name)}"
                g._upsert_node(
                    dn_id,
                    "doc",
                    doc_name,
                    confidence=conf,
                    meta={"sharing": val.get("sharing") or ""},
                )
                g._add_edge(uk, dn_id, "REQUIRES_DOC", conf, evidence=ev)
            elif task == "gov24_services" and cr.get("field"):
                sid = str(cr.get("subject_id") or src_info.get("service_id") or "").strip()
                sname = str(cr.get("subject_name") or "").strip()
                if not sid:
                    continue
                uk = service_by_id.get(sid) or f"G24:{sid}/card"
                ensure_unit_chain(uk, label=sname, confidence=conf, evidence=ev)
                cond_val = f"{cr.get('field')}={cr.get('value')}"
                cid = f"COND:{_norm_key(cond_val)}"
                g._upsert_node(cid, "condition", cond_val, confidence=conf)
                g._add_edge(uk, cid, "HAS_CONDITION", conf, evidence=ev)

        # 6) 선택적 후보 관계 데이터(data/candidate/relations.part01.jsonl.gz) → INFERRED
        for rr in relation_rows or []:
            task = str(rr.get("task") or "")
            ev = str(rr.get("id") or "")
            val = rr.get("value") or {}
            q_text = str(rr.get("q") or "")
            if task == "gov24_relations":
                sid = str(rr.get("subject_id") or "").strip()
                sname = str(rr.get("subject_name") or "").strip()
                rel_type = str(val.get("rel") or "LINK").strip().upper()
                other = str(val.get("other") or "").strip()
                if not sid or not other:
                    continue
                uk = service_by_id.get(sid) or f"G24:{sid}/card"
                ensure_unit_chain(uk, label=sname, confidence=CONFIDENCE_INFERRED, evidence=ev)

                # 대상 제도가 기존 G24 서비스와 일치하면 직접 연결, 아니면 PROC/PRE 노드 생성
                n_other = _norm_key(other)
                dst_id = service_by_norm_name.get(n_other)
                if not dst_id:
                    dst_kind = "prerequisite" if rel_type in ("PRE", "ORDER") else "procedure"
                    prefix = "PRE" if dst_kind == "prerequisite" else "PROC"
                    dst_id = f"{prefix}:{n_other}"
                    g._upsert_node(dst_id, dst_kind, other, confidence=CONFIDENCE_INFERRED)
                g._add_edge(uk, dst_id, rel_type, CONFIDENCE_INFERRED, evidence=ev)

                # 인용문 q에 명시된 법령 조문도 추론 연계로 연결
                for cited_law, cited_art in _CROSS_LAW_CITE_RE.findall(q_text):
                    cited_law_clean = _WS_RE.sub(" ", cited_law).strip()
                    if not _STATUTE_SUFFIX_RE.search(cited_law_clean):
                        continue
                    nlaw = _norm_key(cited_law_clean)
                    target_doc = doc_by_norm_name.get(nlaw)
                    if not target_doc:
                        target_doc = f"LAW_REF:{nlaw}"
                        g._upsert_node(target_doc, "law_ref", cited_law_clean, confidence=CONFIDENCE_INFERRED)
                        doc_by_norm_name.setdefault(nlaw, target_doc)
                        doc_name_by_id.setdefault(target_doc, cited_law_clean)
                    g._add_edge(uk, target_doc, "CITES_LAW", CONFIDENCE_INFERRED, evidence=ev)
            elif task == "relations" and rr.get("cell") == "app_links.rels":
                # 익명 신청:NNN 노드는 원문 인용에 명시적 법령(「...」)이 있을 때만 법령↔선행조건 연결
                other = str(val.get("other") or "").strip()
                rel_ko = str(val.get("type") or "").strip()
                if not other or "「" not in q_text:
                    continue
                rel_map = {"선행": "PRE", "대체": "ALT", "중복제한": "DUP_BAN"}
                rel_type = rel_map.get(rel_ko, "LINK")
                for cited_law, _ in _CROSS_LAW_CITE_RE.findall(q_text):
                    cited_law_clean = _WS_RE.sub(" ", cited_law).strip()
                    if not _STATUTE_SUFFIX_RE.search(cited_law_clean):
                        continue
                    nlaw = _norm_key(cited_law_clean)
                    target_doc = doc_by_norm_name.get(nlaw)
                    if not target_doc:
                        target_doc = f"LAW_REF:{nlaw}"
                        g._upsert_node(target_doc, "law_ref", cited_law_clean, confidence=CONFIDENCE_INFERRED)
                        doc_by_norm_name.setdefault(nlaw, target_doc)
                        doc_name_by_id.setdefault(target_doc, cited_law_clean)
                    pre_id = f"PRE:{_norm_key(other)}"
                    g._upsert_node(pre_id, "prerequisite", other, confidence=CONFIDENCE_INFERRED)
                    g._add_edge(target_doc, pre_id, rel_type, CONFIDENCE_INFERRED, evidence=ev)

        # 7) 법령 3단 위계 자동 연계(시행령/시행규칙 → 모법, INFERRED)
        all_law_nodes = [
            (nid, n["label"])
            for nid, n in list(g.nodes.items())
            if n["kind"] in ("law", "law_ref")
        ]
        for nid, lbl in all_law_nodes:
            for suf in ("시행규칙", "시행령"):
                if lbl.endswith(suf) and len(lbl) > len(suf) + 1:
                    parent_name = lbl[: -len(suf)].strip()
                    parent_id = doc_by_norm_name.get(_norm_key(parent_name))
                    if parent_id and parent_id != nid:
                        g._add_edge(nid, parent_id, "IMPLEMENTS", CONFIDENCE_INFERRED, evidence="auto_hierarchy")
                    break

        # 8) 보도자료(PRESS) 선택적 투영(Selective Projection) → 비구속 INFERRED 엣지 전용
        if press_rows:
            _pi = _get_press_ingest()
            press_matcher = _pi.PressTargetMatcher(
                doc_by_norm_name=doc_by_norm_name,
                service_by_norm_name=service_by_norm_name,
                article_keys=article_keys,
            )
            for raw_press in press_rows:
                rec = _pi.normalize_press_record(raw_press)
                if rec is None:
                    continue
                if rec["is_stub"] and not include_press_stubs:
                    continue
                matches = _pi.match_press_targets(
                    rec,
                    doc_by_norm_name=doc_by_norm_name,
                    service_by_norm_name=service_by_norm_name,
                    article_keys=article_keys,
                    matcher=press_matcher,
                )
                valid_matches = [
                    m for m in matches
                    if m["target_id"] in g.nodes and g.nodes[m["target_id"]]["kind"] != "press"
                ]
                if not valid_matches:
                    continue

                p_nid = g._upsert_node(
                    rec["unit_key"],
                    "press",
                    rec["title"] or rec["unit_key"],
                    human_key=rec["human_key"],
                    src_type="PRESS",
                    doc_id=rec["news_item_id"],
                    state=cg.SOURCE_ROLE_CONTEXT_ONLY,
                    confidence=CONFIDENCE_INFERRED,
                    meta={
                        "source_role": cg.SOURCE_ROLE_CONTEXT_ONLY,
                        "non_binding": True,
                        "pub_date": rec["pub_date"],
                        "norm_agency": rec["norm_agency"],
                        "raw_ministry": rec["raw_ministry"],
                        "original_url": rec["original_url"],
                        "is_stub": rec["is_stub"],
                    },
                    aliases=[rec["doc_key"], rec["human_key"]],
                )
                if not p_nid:
                    continue

                matched_ids: list[str] = []
                for m in valid_matches:
                    tid = m["target_id"]
                    matched_ids.append(tid)
                    g._add_edge(
                        p_nid,
                        tid,
                        m["rel"],
                        CONFIDENCE_INFERRED,
                        evidence=p_nid,
                        meta={
                            "source_role": cg.SOURCE_ROLE_CONTEXT_ONLY,
                            "non_binding": True,
                            "match_kind": m["match_kind"],
                        },
                    )
                for ag_name in rec["agencies"]:
                    ag_id = f"AGENCY:{_norm_key(ag_name)}"
                    ag_meta = {"press_only": True} if ag_id not in g.nodes else None
                    g._upsert_node(ag_id, "agency", ag_name, confidence=CONFIDENCE_INFERRED, meta=ag_meta)
                    g._add_edge(
                        p_nid,
                        ag_id,
                        "PUBLISHED_BY",
                        CONFIDENCE_INFERRED,
                        evidence=p_nid,
                        meta={"source_role": cg.SOURCE_ROLE_CONTEXT_ONLY, "non_binding": True},
                    )
                g.press_matched_targets[p_nid] = matched_ids

        # 9) 공식 유권해석(EXPC: 법제처 법령해석례 / CGM: 중앙부처 1차 해석) 주석 계층 양방향 연결
        if expc_rows or expc_db:
            _ei = _get_expc_ingest()
            catalog = _ei.StatuteCatalog()
            catalog.load_ledger_rows(ledger_rows)
            for n_law, nid in doc_by_norm_name.items():
                if nid.startswith("LAW:"):
                    catalog.register_law(nid.split(":", 1)[1], doc_name_by_id.get(nid, n_law))
            if lawids_db and Path(lawids_db).exists():
                catalog.load_lawids_db(lawids_db)
            catalog.load_builtin_aliases()
            if expc_db and Path(expc_db).exists():
                catalog.harvest_aliases_from_expc_db(expc_db)
            catalog.build_indexes()

            raw_iter = (
                expc_rows
                if expc_rows is not None
                else _ei.iter_expc_db_rows(expc_db, limit=expc_limit)
            )
            for raw_expc in raw_iter:
                rec = (
                    raw_expc
                    if (isinstance(raw_expc, dict) and "citations" in raw_expc and "authority_tier" in raw_expc)
                    else _ei.normalize_expc_row(raw_expc, catalog)
                )
                cites = rec.get("citations") or []
                if not cites and not include_unmatched_expc:
                    continue

                dkey = rec["doc_key"]
                tier = rec["authority_tier"]
                rank = int(rec.get("authority_rank") or _ei.AUTHORITY_RANK.get(tier, 1))
                src_layer = rec["source_layer"]
                node_kind = rec["kind"]  # 'expc' | 'cgm_expc'
                node_conf = CONFIDENCE_EXTRACTED if tier == _ei.AUTHORITY_TIER_EXPC else CONFIDENCE_INFERRED
                node_meta = {
                    "source_role": cg.SOURCE_ROLE_OFFICIAL_INTERP,
                    "source_layer": src_layer,
                    "interp_layer": "interp",
                    "non_normative": True,
                    "authority_tier": tier,
                    "authority_rank": rank,
                    "annotation_layer": True,
                    "target": rec["target"],
                    "case_no": rec["case_no"],
                    "interp_date": rec["interp_date"],
                    "interp_year": rec["interp_year"],
                    "interp_org": rec["norm_interp_org"],
                    "inquiry_org": rec["inquiry_org"],
                }
                if rec.get("authority_badge"):
                    node_meta["authority_badge"] = rec["authority_badge"]
                if rec.get("holding_count"):
                    node_meta["holding_count"] = int(rec["holding_count"])
                if rec.get("holding_labels"):
                    node_meta["holding_labels"] = list(rec["holding_labels"])
                if rec.get("schema"):
                    node_meta["schema"] = str(rec["schema"])
                if rec.get("audit_gate"):
                    node_meta["audit_gate"] = str(rec["audit_gate"])
                interp_nid = g._upsert_node(
                    dkey,
                    node_kind,
                    rec["title"] or dkey,
                    human_key=f"{rec['norm_interp_org']}/{rec['case_no'] or rec['serial_no']}",
                    src_type=rec["src_type"],
                    doc_id=rec["serial_no"],
                    state=src_layer,
                    confidence=node_conf,
                    meta=node_meta,
                    aliases=[rec["case_no"]] if rec.get("case_no") else None,
                )
                if not interp_nid:
                    continue

                for c in cites:
                    lkey = c["law_key"]
                    lname = c["law_name"]
                    akey = c["article_key"]
                    art = c["article"]
                    e_conf = c["confidence"] if c["confidence"] in CONFIDENCE_RANK else CONFIDENCE_EXTRACTED
                    law_kind = "law" if lkey.startswith("LAW:") else ("ordin" if lkey.startswith("ORDIN") else ("admrul" if lkey.startswith("ADMRUL") else "law_ref"))
                    l_src_type = lkey.split(":", 1)[0]
                    l_doc_id = lkey.split(":", 1)[1] if ":" in lkey else lkey
                    if lkey not in g.nodes:
                        g._upsert_node(
                            lkey,
                            law_kind,
                            lname,
                            human_key=lname,
                            src_type=l_src_type,
                            doc_id=l_doc_id,
                            confidence=e_conf,
                        )
                        doc_by_norm_name.setdefault(_norm_key(lname), lkey)
                        doc_name_by_id.setdefault(lkey, lname)

                    target_nid = lkey
                    fwd_rel = "INTERPRETS_LAW"
                    if akey and art:
                        if akey not in g.nodes:
                            g._upsert_node(
                                akey,
                                "article",
                                f"{lname} {art}".strip(),
                                human_key=f"{cg.slug(lname)}/{art}",
                                src_type=l_src_type,
                                doc_id=l_doc_id,
                                confidence=e_conf,
                            )
                            article_keys.add(akey)
                            g._add_edge(
                                lkey,
                                akey,
                                "HAS_ARTICLE",
                                e_conf,
                                evidence=dkey,
                                meta={
                                    "source_role": cg.SOURCE_ROLE_OFFICIAL_INTERP,
                                    "interp_layer": "interp",
                                    "non_normative": True,
                                    "annotation_layer": True,
                                },
                            )
                        target_nid = akey
                        fwd_rel = "INTERPRETS_ARTICLE"

                    e_meta = {
                        "source_role": cg.SOURCE_ROLE_OFFICIAL_INTERP,
                        "source_layer": src_layer,
                        "interp_layer": "interp",
                        "non_normative": True,
                        "authority_tier": tier,
                        "authority_rank": rank,
                        "annotation_layer": True,
                        "is_primary": bool(c.get("is_primary")),
                        "match_source": c.get("match_source", ""),
                    }
                    # 양방향 참조 엣지: EXPC/CGM -> LAW(조문) 및 LAW(조문) -> EXPC/CGM
                    g._add_edge(interp_nid, target_nid, fwd_rel, e_conf, evidence=dkey, meta=e_meta)
                    g._add_edge(target_nid, interp_nid, "HAS_INTERPRETATION", e_conf, evidence=dkey, meta=e_meta)

                ag_name = rec.get("norm_interp_org") or ""
                if ag_name:
                    ag_id = f"AGENCY:{_norm_key(ag_name)}"
                    g._upsert_node(ag_id, "agency", ag_name, confidence=CONFIDENCE_EXTRACTED)
                    g._add_edge(
                        interp_nid,
                        ag_id,
                        "ISSUED_BY",
                        CONFIDENCE_EXTRACTED,
                        evidence=dkey,
                        meta={
                            "source_role": cg.SOURCE_ROLE_OFFICIAL_INTERP,
                            "authority_tier": tier,
                            "annotation_layer": True,
                        },
                    )

        if bridges_db and Path(bridges_db).is_file():
            _get_deterministic_bridges().attach_bridges_to_graph(
                g,
                bridges_db,
                only_matching_nodes=True,
            )

        g._finalize(run_louvain=run_louvain)
        return g

    @classmethod
    def from_governance_dir(
        cls,
        view_path: str | Path | None = None,
        ledger_path: str | Path | None = None,
        versions_dir: str | Path | None = None,
        cert_path: str | Path | None = None,
        inquiries_path: str | Path | None = None,
        confirmed_dir: str | Path | None = None,
        relations_path: str | Path | None = None,
        include_repo_data: bool = False,
        press_dir: str | Path | None = None,
        press_jsonl: str | Path | None = None,
        include_press_stubs: bool = False,
        expc_db: str | Path | None = None,
        expc_limit: int | None = None,
        lawids_db: str | Path | None = None,
        bridges_db: str | Path | None = None,
        run_louvain: bool = True,
    ) -> "KnowledgeGraph":
        """ACTIVE 버전 폴더 또는 개별 JSONL 경로에서 그래프를 구축한다."""
        base_dir: Path | None = None
        if versions_dir is not None:
            resolved = cg.resolve_active_version_dir(versions_dir)
            if resolved is None:
                raise FileNotFoundError(f"ACTIVE 포인터 파일이 없습니다: {Path(versions_dir) / 'ACTIVE'}")
            _, base_dir = resolved
            vp = base_dir / "view.jsonl"
            lp = base_dir / "ledger.jsonl"
        else:
            if not view_path or not ledger_path:
                raise ValueError("view_path+ledger_path 또는 versions_dir 중 하나를 지정해야 합니다.")
            vp = Path(view_path)
            lp = Path(ledger_path)
            base_dir = vp.parent

        cp = Path(cert_path) if cert_path else (base_dir / "certifications.jsonl" if base_dir else None)
        pp = Path(inquiries_path) if inquiries_path else (base_dir / "inquiries.jsonl" if base_dir else None)

        conf_dir = Path(confirmed_dir) if confirmed_dir else None
        rel_path = Path(relations_path) if relations_path else None
        if include_repo_data and versions_dir is not None:
            data_root = Path(versions_dir).resolve().parent.parent
            if conf_dir is None and (data_root / "confirmed").is_dir():
                conf_dir = data_root / "confirmed"
            if rel_path is None and (data_root / "candidate" / "relations.part01.jsonl.gz").exists():
                rel_path = data_root / "candidate" / "relations.part01.jsonl.gz"

        confirmed_rows: list[dict[str, Any]] = []
        if conf_dir and conf_dir.is_dir():
            for fp in sorted(conf_dir.glob("*.jsonl")):
                confirmed_rows.extend(_load_jsonl_any(fp, allow_missing=True))

        relation_rows = _load_jsonl_any(rel_path) if rel_path else []
        eff_press_jsonl = Path(press_jsonl) if press_jsonl else (
            (base_dir / "press.jsonl") if base_dir and (base_dir / "press.jsonl").exists() else None
        )
        if press_dir or eff_press_jsonl:
            press_rows = _get_press_ingest().load_press_source(
                press_dir=press_dir,
                press_jsonl=eff_press_jsonl,
            )
        else:
            press_rows = []

        eff_interp_jsonl = (
            (base_dir / "interp.jsonl") if base_dir and (base_dir / "interp.jsonl").exists() else None
        )
        interp_rows = _load_jsonl_any(eff_interp_jsonl) if (eff_interp_jsonl and not expc_db) else None

        return cls.build(
            view_rows=_load_jsonl_any(vp),
            ledger_rows=_load_jsonl_any(lp),
            cert_rows=_load_jsonl_any(cp, allow_missing=True, recover_corrupt=True) if cp and cp.exists() else [],
            inquiry_rows=_load_jsonl_any(pp, allow_missing=True) if pp and pp.exists() else [],
            confirmed_rows=confirmed_rows,
            relation_rows=relation_rows,
            press_rows=press_rows,
            include_press_stubs=include_press_stubs,
            expc_rows=interp_rows,
            expc_db=expc_db,
            expc_limit=expc_limit,
            lawids_db=lawids_db,
            include_unmatched_expc=bool(interp_rows),
            bridges_db=bridges_db,
            run_louvain=run_louvain,
        )

    # --- 인접 리스트·차수·Louvain 커뮤니티 탐지 --------------------------------

    def _rebuild_resolve_index(self) -> None:
        self._resolve_grams = defaultdict(list)
        for nid, n in self.nodes.items():
            nl = n.get("_norm_label")
            if nl is None:
                nl = _norm_key(n["label"])
                n["_norm_label"] = nl
            nhk = n.get("_norm_hk")
            if nhk is None:
                nhk = _norm_key(n["human_key"]) if n.get("human_key") else ""
                n["_norm_hk"] = nhk
            grams: set[str] = set()
            for s in (nl, nhk):
                if len(s) >= 2:
                    for i in range(len(s) - 1):
                        grams.add(s[i:i + 2])
                elif len(s) == 1:
                    grams.add(s)
            for g2 in grams:
                self._resolve_grams[g2].append(nid)

    def _finalize(self, *, run_louvain: bool = True) -> None:
        self.adj = defaultdict(list)
        for n in self.nodes.values():
            n["degree"] = 0
            n["w_degree"] = 0.0

        for ekey, edge in self.edges.items():
            u, v = edge["src"], edge["dst"]
            self.adj[u].append((v, ekey, "out"))
            self.adj[v].append((u, ekey, "in"))
            # P1-3 ②: 비구속 PRESS 및 유권해석 주석층(annotation_layer)은 규범 노드의 기본 degree/w_degree를 오염시키지 않음
            is_aux = bool(
                edge["meta"].get("non_binding")
                or edge["meta"].get("annotation_layer")
                or self.nodes[u]["kind"] == "press"
                or self.nodes[v]["kind"] == "press"
                or self.nodes[u]["kind"] in INTERP_NODE_KINDS
                or self.nodes[v]["kind"] in INTERP_NODE_KINDS
            )
            if not is_aux:
                aff = CONFIDENCE_AFFINITY.get(edge["confidence"], 1.0)
                self.nodes[u]["degree"] += 1
                self.nodes[v]["degree"] += 1
                self.nodes[u]["w_degree"] += aff
                self.nodes[v]["w_degree"] += aff

        # 결정론적 정렬(신뢰도 높은 엣지 우선 → 이웃 가중 차수 우선 → ID)
        for nid in self.adj:
            self.adj[nid].sort(
                key=lambda item: (
                    -CONFIDENCE_RANK.get(self.edges[item[1]]["confidence"], 0),
                    -self.nodes[item[0]]["w_degree"],
                    item[0],
                    item[1][2],
                )
            )

        self._rebuild_resolve_index()
        if run_louvain:
            self._detect_communities()
            self._louvain_done = True
        else:
            self._louvain_done = False

    def _ensure_communities(self) -> None:
        if not self._louvain_done:
            self._detect_communities()
            self._louvain_done = True

    def _is_non_binding_excluded_from_community(self, node: dict[str, Any]) -> bool:
        if node["kind"] == "press" or node["kind"] in INTERP_NODE_KINDS:
            return True
        if node["degree"] == 0 and node["meta"].get("press_only"):
            return True
        return False

    def _detect_communities(self, max_passes: int = 16, max_levels: int = 3) -> None:
        """순수 Python 결정론적 Louvain 모듈러리티 최적화 커뮤니티 탐지.

        비구속 보도자료(kind='press') 및 press_only 고립 기관 노드는 규범 그래프 커뮤니티 왜곡을 막기 위해
        Louvain 최적화와 communities_meta 집계에서 완전히 제외한다.
        """
        excluded_ids = sorted(nid for nid, n in self.nodes.items() if self._is_non_binding_excluded_from_community(n))
        node_ids = sorted(nid for nid, n in self.nodes.items() if not self._is_non_binding_excluded_from_community(n))
        if not node_ids:
            for pid in excluded_ids:
                self.nodes[pid]["community_id"] = -1
            self.communities_meta = []
            self.modularity_score = 0.0
            return

        # 무방향 가중 그래프 구성(규범 노드·엣지 전용): u -> {v: total_affinity}
        base_adj: dict[str, dict[str, float]] = {u: {} for u in node_ids}
        for edge in self.edges.values():
            u, v = edge["src"], edge["dst"]
            if u == v or u not in base_adj or v not in base_adj:
                continue
            if edge["meta"].get("non_binding") or edge["meta"].get("annotation_layer"):
                continue
            w = CONFIDENCE_AFFINITY.get(edge["confidence"], 1.0)
            base_adj[u][v] = base_adj[u].get(v, 0.0) + w
            base_adj[v][u] = base_adj[v].get(u, 0.0) + w

        total_w = sum(sum(nbrs.values()) for nbrs in base_adj.values()) / 2.0
        if total_w <= 0.0:
            for idx, nid in enumerate(node_ids):
                self.nodes[nid]["community_id"] = idx
            for pid in excluded_ids:
                self.nodes[pid]["community_id"] = -1
            self.modularity_score = 0.0
            self._build_communities_meta()
            return

        # 다단계 Louvain(지역 이동 + 슈퍼노드 응집)
        cur_nodes = list(node_ids)
        cur_adj: dict[str, dict[str, float]] = {u: dict(nbrs) for u, nbrs in base_adj.items()}
        self_loops: dict[str, float] = {u: 0.0 for u in cur_nodes}
        # 원래 노드 -> 현재 레벨 슈퍼노드
        origin_to_cur: dict[str, str] = {u: u for u in node_ids}
        two_m = 2.0 * total_w

        for _level in range(max_levels):
            comm: dict[str, str] = {u: u for u in cur_nodes}
            node_k: dict[str, float] = {
                u: sum(cur_adj[u].values()) + 2.0 * self_loops.get(u, 0.0)
                for u in cur_nodes
            }
            sigma_tot: dict[str, float] = dict(node_k)

            moved_any_level = False
            for _pass in range(max_passes):
                moved = False
                for u in cur_nodes:
                    c_old = comm[u]
                    k_u = node_k[u]
                    if k_u <= 0.0:
                        continue

                    # u의 이웃 커뮤니티별 결합 가중치 계산
                    comm_weights: dict[str, float] = defaultdict(float)
                    for v, w in cur_adj[u].items():
                        comm_weights[comm[v]] += w

                    # u를 기존 커뮤니티에서 임시 제거
                    sigma_tot[c_old] -= k_u
                    k_u_old = comm_weights.get(c_old, 0.0)
                    best_c = c_old
                    best_gain = 0.0

                    # 결정론적 타이브레이크를 위해 후보 커뮤니티 정렬
                    for c_cand in sorted(comm_weights.keys()):
                        if c_cand == c_old:
                            continue
                        k_u_in = comm_weights[c_cand]
                        # ΔQ = (k_{u,in} - k_{u,old}) / m - k_u * (Σ_cand - Σ_old) / (2 m^2)
                        gain = (k_u_in - k_u_old) / total_w - (
                            k_u * (sigma_tot[c_cand] - sigma_tot[c_old])
                        ) / (two_m * total_w)
                        if gain > best_gain + 1e-9:
                            best_gain = gain
                            best_c = c_cand

                    comm[u] = best_c
                    sigma_tot[best_c] += k_u
                    if best_c != c_old:
                        moved = True
                        moved_any_level = True
                if not moved:
                    break

            # 원래 노드 매핑 갱신
            for orig in node_ids:
                origin_to_cur[orig] = comm[origin_to_cur[orig]]

            if not moved_any_level:
                break

            # 다음 레벨 슈퍼노드 응집
            next_nodes = sorted(set(comm.values()))
            if len(next_nodes) >= len(cur_nodes):
                break
            next_adj: dict[str, dict[str, float]] = {c: {} for c in next_nodes}
            next_loops: dict[str, float] = {c: 0.0 for c in next_nodes}
            for u in cur_nodes:
                cu = comm[u]
                next_loops[cu] += self_loops.get(u, 0.0)
                for v, w in cur_adj[u].items():
                    cv = comm[v]
                    if cu == cv:
                        next_loops[cu] += w / 2.0
                    else:
                        next_adj[cu][cv] = next_adj[cu].get(cv, 0.0) + w
            cur_nodes = next_nodes
            cur_adj = next_adj
            self_loops = next_loops

        # 크기 내림차순으로 결정론적 커뮤니티 ID(0, 1, 2, ...) 부여
        members_by_raw: dict[str, list[str]] = defaultdict(list)
        for nid in node_ids:
            members_by_raw[origin_to_cur[nid]].append(nid)
        ordered_groups = sorted(
            members_by_raw.values(),
            key=lambda grp: (-len(grp), grp[0]),
        )
        for cid, grp in enumerate(ordered_groups):
            for nid in grp:
                self.nodes[nid]["community_id"] = cid

        # 비구속 보도자료(press) 노드는 연결된 주 규범 대상의 커뮤니티 ID를 참조용으로만 상속하며, communities_meta 집계에서는 배제
        for pid in excluded_ids:
            norm_nbrs = [
                nbr for nbr, _ekey, _dir in self.adj.get(pid, ())
                if nbr in self.nodes
                and not self._is_non_binding_excluded_from_community(self.nodes[nbr])
                and self.nodes[nbr]["community_id"] >= 0
            ]
            if norm_nbrs:
                norm_nbrs.sort(key=lambda nid: (-self.nodes[nid]["w_degree"], nid))
                self.nodes[pid]["community_id"] = self.nodes[norm_nbrs[0]]["community_id"]
            else:
                self.nodes[pid]["community_id"] = -1

        # 최종 모듈러리티 Q 계산(규범 그래프 기준)
        comm_in: dict[int, float] = defaultdict(float)
        comm_tot: dict[int, float] = defaultdict(float)
        for u in node_ids:
            cu = self.nodes[u]["community_id"]
            for v, w in base_adj[u].items():
                comm_tot[cu] += w
                if self.nodes[v]["community_id"] == cu:
                    comm_in[cu] += w
        q = sum((comm_in[c] / two_m) - (comm_tot[c] / two_m) ** 2 for c in comm_tot)
        self.modularity_score = round(q, 4)
        self._build_communities_meta()

    def _build_communities_meta(self) -> None:
        by_comm: dict[int, list[dict[str, Any]]] = defaultdict(list)
        for n in self.nodes.values():
            if self._is_non_binding_excluded_from_community(n) or n["community_id"] < 0:
                continue
            by_comm[n["community_id"]].append(n)

        comm_edge_conf: dict[int, Counter[str]] = defaultdict(Counter)
        for e in self.edges.values():
            if e["meta"].get("non_binding"):
                continue
            nu = self.nodes[e["src"]]
            nv = self.nodes[e["dst"]]
            if self._is_non_binding_excluded_from_community(nu) or self._is_non_binding_excluded_from_community(nv):
                continue
            cu = nu["community_id"]
            cv = nv["community_id"]
            if cu >= 0 and cu == cv:
                comm_edge_conf[cu][e["confidence"]] += 1

        meta_list: list[dict[str, Any]] = []
        for cid in sorted(by_comm.keys()):
            members = by_comm[cid]
            preferred = [m for m in members if m["kind"] in ("law", "law_ref", "service", "ordin", "admrul", "agency")]
            pool = preferred or members
            pool.sort(key=lambda m: (-m["w_degree"], -m["degree"], m["node_id"]))
            hubs = pool[:3]
            lbl = " · ".join(_clean_label(h["label"], 26) for h in hubs[:2])
            ec = comm_edge_conf[cid]
            meta_list.append({
                "comm": cid,
                "size": len(members),
                "label": lbl,
                "hubs": [h["node_id"] for h in hubs],
                "cert_edges": ec[CONFIDENCE_CERTIFIED],
                "ext_edges": ec[CONFIDENCE_EXTRACTED],
                "inf_edges": ec[CONFIDENCE_INFERRED],
            })
        self.communities_meta = meta_list

    # --- SQLite 저장/조회 및 graph.json 내보내기/불러오기 ----------------------

    def save_sqlite(self, conn: sqlite3.Connection) -> None:
        """현재 그래프와 사전 계산된 커뮤니티 메타·별칭 인덱스를 SQLite에 저장한다(런타임 0-RAM 직접 질의 지원)."""
        cur = conn.cursor()
        cur.executescript("""
            DROP TABLE IF EXISTS graph_aliases;
            DROP TABLE IF EXISTS graph_meta;
            DROP TABLE IF EXISTS graph_edges;
            DROP TABLE IF EXISTS graph_nodes;
            CREATE TABLE graph_nodes (
                node_id      TEXT PRIMARY KEY,
                kind         TEXT NOT NULL,
                label        TEXT NOT NULL,
                human_key    TEXT NOT NULL DEFAULT '',
                norm_label   TEXT NOT NULL DEFAULT '',
                norm_hk      TEXT NOT NULL DEFAULT '',
                src_type     TEXT NOT NULL DEFAULT '',
                doc_id       TEXT NOT NULL DEFAULT '',
                state        TEXT NOT NULL DEFAULT '',
                confidence   TEXT NOT NULL DEFAULT 'INFERRED',
                degree       INTEGER NOT NULL DEFAULT 0,
                w_degree     REAL NOT NULL DEFAULT 0.0,
                community_id INTEGER NOT NULL DEFAULT -1,
                meta_json    TEXT NOT NULL DEFAULT '{}'
            );
            CREATE TABLE graph_edges (
                src        TEXT NOT NULL,
                dst        TEXT NOT NULL,
                rel        TEXT NOT NULL,
                confidence TEXT NOT NULL,
                weight     REAL NOT NULL,
                evidence   TEXT NOT NULL DEFAULT '',
                meta_json  TEXT NOT NULL DEFAULT '{}',
                PRIMARY KEY (src, dst, rel)
            );
            CREATE TABLE graph_aliases (
                alias_key TEXT PRIMARY KEY,
                node_id   TEXT NOT NULL
            );
            CREATE TABLE graph_meta (
                k TEXT PRIMARY KEY,
                v TEXT NOT NULL
            );
            CREATE INDEX idx_graph_edges_src ON graph_edges(src);
            CREATE INDEX idx_graph_edges_dst ON graph_edges(dst);
            CREATE INDEX idx_graph_edges_conf ON graph_edges(confidence);
            CREATE INDEX idx_graph_nodes_kind ON graph_nodes(kind);
            CREATE INDEX idx_graph_nodes_comm ON graph_nodes(community_id);
            CREATE INDEX idx_graph_nodes_norm_label ON graph_nodes(norm_label);
            CREATE INDEX idx_graph_nodes_norm_hk ON graph_nodes(norm_hk);
            CREATE INDEX idx_graph_nodes_wdeg ON graph_nodes(w_degree DESC);
            CREATE INDEX idx_graph_aliases_node ON graph_aliases(node_id);
        """)
        if self.nodes:
            cur.executemany(
                """INSERT INTO graph_nodes
                   (node_id, kind, label, human_key, norm_label, norm_hk, src_type, doc_id, state, confidence, degree, w_degree, community_id, meta_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                [
                    (
                        n["node_id"],
                        n["kind"],
                        n["label"],
                        n["human_key"],
                        n.get("_norm_label") or _norm_key(n["label"]),
                        n.get("_norm_hk") or (_norm_key(n["human_key"]) if n["human_key"] else ""),
                        n["src_type"],
                        n["doc_id"],
                        n["state"],
                        n["confidence"],
                        n["degree"],
                        round(n["w_degree"], 4),
                        n["community_id"],
                        json.dumps(n["meta"], ensure_ascii=False),
                    )
                    for n in self.nodes.values()
                ],
            )
        if self.edges:
            cur.executemany(
                """INSERT INTO graph_edges (src, dst, rel, confidence, weight, evidence, meta_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                [
                    (
                        e["src"],
                        e["dst"],
                        e["rel"],
                        e["confidence"],
                        e["weight"],
                        e["evidence"],
                        json.dumps(e["meta"], ensure_ascii=False),
                    )
                    for e in self.edges.values()
                ],
            )
        if self.aliases:
            cur.executemany(
                "INSERT OR REPLACE INTO graph_aliases (alias_key, node_id) VALUES (?, ?)",
                list(self.aliases.items()),
            )
        cur.executemany(
            "INSERT INTO graph_meta (k, v) VALUES (?, ?)",
            [
                ("modularity_score", json.dumps(self.modularity_score)),
                ("communities_meta", json.dumps(self.communities_meta, ensure_ascii=False)),
                ("blocked_ids", json.dumps(sorted(self._blocked_ids), ensure_ascii=False)),
                ("stats_summary", json.dumps(self.stats(), ensure_ascii=False)),
                ("press_matched_targets", json.dumps(self.press_matched_targets, ensure_ascii=False)),
            ],
        )
        conn.commit()

    def to_dict(self) -> dict[str, Any]:
        self._ensure_communities()
        return {
            "schema": "public-admin-ontology-graph-v1",
            "disclaimer": DISCLAIMER,
            "stats": self.stats(),
            "nodes": [
                {
                    "id": n["node_id"],
                    "kind": n["kind"],
                    "label": n["label"],
                    "human_key": n["human_key"],
                    "src_type": n["src_type"],
                    "doc_id": n["doc_id"],
                    "state": n["state"],
                    "confidence": n["confidence"],
                    "degree": n["degree"],
                    "w_degree": round(n["w_degree"], 4),
                    "community_id": n["community_id"],
                    "meta": n["meta"],
                }
                for n in sorted(self.nodes.values(), key=lambda x: x["node_id"])
            ],
            "edges": [
                {
                    "src": e["src"],
                    "dst": e["dst"],
                    "rel": e["rel"],
                    "confidence": e["confidence"],
                    "weight": e["weight"],
                    "evidence": e["evidence"],
                    "meta": e["meta"],
                }
                for e in sorted(self.edges.values(), key=lambda x: (x["src"], x["dst"], x["rel"]))
            ],
            "communities": self.communities_meta,
            "aliases": dict(sorted(self.aliases.items())),
            "blocked_ids": sorted(self._blocked_ids),
        }

    def export_json(self, path: str | Path) -> Path:
        return cg.atomic_write_text(path, json.dumps(self.to_dict(), ensure_ascii=False, indent=2) + "\n")

    @classmethod
    def from_json(cls, path: str | Path) -> "KnowledgeGraph":
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        g = cls()
        g._blocked_ids = set(data.get("blocked_ids") or [])
        for n in data.get("nodes") or []:
            nid = n["id"]
            g._upsert_node(
                nid,
                n["kind"],
                n["label"],
                human_key=n.get("human_key", ""),
                src_type=n.get("src_type", ""),
                doc_id=n.get("doc_id", ""),
                state=n.get("state", ""),
                confidence=n.get("confidence", CONFIDENCE_INFERRED),
                meta=n.get("meta") or {},
            )
            if nid in g.nodes and "community_id" in n:
                g.nodes[nid]["community_id"] = int(n["community_id"])
        for e in data.get("edges") or []:
            g._add_edge(
                e["src"],
                e["dst"],
                e["rel"],
                e.get("confidence", CONFIDENCE_INFERRED),
                evidence=e.get("evidence", ""),
                meta=e.get("meta") or {},
            )
        if isinstance(data.get("aliases"), dict):
            g.aliases.update(data["aliases"])
        has_saved_comms = isinstance(data.get("communities"), list) and bool(data.get("communities"))
        g._finalize(run_louvain=not has_saved_comms)
        if has_saved_comms:
            g.communities_meta = list(data["communities"])
            g.modularity_score = float((data.get("stats") or {}).get("modularity") or 0.0)
            g._louvain_done = True
        return g

    # --- 노드 해석 및 질의 API (초저토큰 응답) ----------------------------------

    def stats(self) -> dict[str, Any]:
        self._ensure_communities()
        ec = Counter(e["confidence"] for e in self.edges.values())
        press_nodes = sum(1 for n in self.nodes.values() if n["kind"] == "press")
        press_edges = sum(
            1 for e in self.edges.values()
            if e["meta"].get("non_binding") or self.nodes[e["src"]]["kind"] == "press" or self.nodes[e["dst"]]["kind"] == "press"
        )
        expc_nodes = sum(1 for n in self.nodes.values() if n["kind"] == "expc")
        cgm_nodes = sum(1 for n in self.nodes.values() if n["kind"] == "cgm_expc")
        interp_edges = sum(
            1 for e in self.edges.values()
            if e["meta"].get("annotation_layer")
            or self.nodes[e["src"]]["kind"] in INTERP_NODE_KINDS
            or self.nodes[e["dst"]]["kind"] in INTERP_NODE_KINDS
        )
        return {
            "nodes": len(self.nodes),
            "edges": len(self.edges),
            "certified_edges": ec[CONFIDENCE_CERTIFIED],
            "extracted_edges": ec[CONFIDENCE_EXTRACTED],
            "inferred_edges": ec[CONFIDENCE_INFERRED],
            "press_nodes": press_nodes,
            "press_edges": press_edges,
            "expc_nodes": expc_nodes,
            "cgm_nodes": cgm_nodes,
            "interp_edges": interp_edges,
            "communities": len(self.communities_meta),
            "modularity": self.modularity_score,
        }

    def interpretation_god_nodes(
        self,
        *,
        limit: int = 20,
        level: str = "article",
        recent_since_year: int = 2024,
    ) -> list[dict[str, Any]]:
        """EXPC/CGM 공식 유권해석 집중도 기준으로 현장 혼선 조문(해석 God Nodes) 랭킹을 산출한다."""
        target_kinds = {"article"} if level == "article" else {"law", "law_ref"}
        scored: list[tuple[float, int, str, dict[str, Any]]] = []
        for nid, node in self.nodes.items():
            if node["kind"] not in target_kinds:
                continue
            expc_ids: set[str] = set()
            cgm_ids: set[str] = set()
            interp_orgs: set[str] = set()
            inquiry_orgs: set[str] = set()
            recent_cnt = 0
            for nbr, ekey, _dir in self.adj.get(nid, ()):
                if ekey[2] != "HAS_INTERPRETATION":
                    continue
                n_int = self.nodes.get(nbr)
                if not n_int or n_int["kind"] not in INTERP_NODE_KINDS:
                    continue
                if n_int["kind"] == "expc":
                    expc_ids.add(nbr)
                else:
                    cgm_ids.add(nbr)
                meta = n_int.get("meta") or {}
                if meta.get("interp_org"):
                    interp_orgs.add(str(meta["interp_org"]))
                if meta.get("inquiry_org"):
                    inquiry_orgs.add(str(meta["inquiry_org"]))
                if int(meta.get("interp_year") or 0) >= recent_since_year:
                    recent_cnt += 1
            total = len(expc_ids) + len(cgm_ids)
            if total == 0:
                continue
            expc_ratio = len(expc_ids) / total
            recent_ratio = recent_cnt / total
            score = round(
                (len(expc_ids) * 2.5 + len(cgm_ids) * 1.0)
                * (1.0 + 0.25 * max(0, len(interp_orgs) - 1) + 0.15 * recent_ratio + 0.30 * expc_ratio),
                3,
            )
            scored.append((
                score,
                total,
                nid,
                {
                    "node_id": nid,
                    "kind": node["kind"],
                    "label": node["label"],
                    "total_interps": total,
                    "expc_count": len(expc_ids),
                    "cgm_count": len(cgm_ids),
                    "expc_escalation_ratio": round(expc_ratio, 4),
                    "interp_org_count": len(interp_orgs),
                    "inquiry_org_count": len(inquiry_orgs),
                    "recent_count": recent_cnt,
                    "recent_ratio": round(recent_ratio, 4),
                    "confusion_score": score,
                },
            ))
        scored.sort(key=lambda x: (-x[0], -x[1], x[2]))
        return [item[3] for item in scored[: max(1, int(limit))]]

    def resolve_node(self, query: str, *, include_non_binding: bool = True) -> str | None:
        """불변 키·별칭·법령명·제도명으로 그래프 노드를 결정론적으로 찾는다(규범 노드 우선, P2-1)."""
        q = (query or "").strip()
        if not q or q in self._blocked_ids:
            return None
        if q in self.nodes:
            return q
        explicit_press = q.upper().startswith("PRESS:")
        if q in self.aliases and self.aliases[q] in self.nodes:
            aid = self.aliases[q]
            if include_non_binding or explicit_press or self.nodes[aid]["kind"] != "press":
                return aid

        nq = _norm_key(q)
        if nq in self.aliases and self.aliases[nq] in self.nodes:
            aid = self.aliases[nq]
            if include_non_binding or explicit_press or self.nodes[aid]["kind"] != "press":
                return aid
        if nq in self._label_index:
            cands = [
                nid for nid in self._label_index[nq]
                if nid in self.nodes and (include_non_binding or self.nodes[nid]["kind"] != "press")
            ]
            if cands:
                cands.sort(key=lambda nid: (self.nodes[nid]["kind"] == "press", -self.nodes[nid]["w_degree"], nid))
                return cands[0]

        if len(nq) >= 2:
            p1 = self._resolve_grams.get(nq[:2], [])
            p2 = self._resolve_grams.get(nq[-2:], [])
            if not p1 or not p2:
                cand_ids: list[str] = []
            else:
                s2 = set(p2)
                cand_ids = [
                    nid for nid in p1
                    if nid in s2 and nid in self.nodes and (include_non_binding or self.nodes[nid]["kind"] != "press")
                ]
        else:
            cand_ids = [
                nid for nid in self._resolve_grams.get(nq, [])
                if nid in self.nodes and (include_non_binding or self.nodes[nid]["kind"] != "press")
            ]

        prefix_hits: list[str] = []
        sub_hits: list[str] = []
        for nid in cand_ids:
            n = self.nodes[nid]
            nl = n.get("_norm_label", "")
            nhk = n.get("_norm_hk", "")
            if nl.startswith(nq) or (nhk and nhk.startswith(nq)):
                prefix_hits.append(nid)
            elif len(nq) >= 2 and (nq in nl or (nhk and nq in nhk)):
                sub_hits.append(nid)
        for pool in (prefix_hits, sub_hits):
            if pool:
                pool.sort(
                    key=lambda nid: (
                        self.nodes[nid]["kind"] == "press",
                        -self.nodes[nid]["w_degree"],
                        len(self.nodes[nid]["label"]),
                        nid,
                    )
                )
                return pool[0]
        return None

    def _compact_node(self, nid: str) -> dict[str, Any]:
        n = self.nodes[nid]
        return {
            "id": n["node_id"],
            "kind": n["kind"],
            "label": _clean_label(n["label"], 56),
            "comm": n["community_id"],
            "deg": n["degree"],
        }

    def neighbors(
        self,
        node: str,
        *,
        hops: int = 1,
        rel: str | None = None,
        min_confidence: str = CONFIDENCE_INFERRED,
        limit: int = 10,
        include_non_binding: bool = False,
    ) -> dict[str, Any]:
        """특정 노드의 1~2홉 이웃을 초저토큰 형식으로 반환하며 다중 홉 최소 신뢰도를 전파한다(P1-4.4)."""
        if min_confidence not in CONFIDENCE_RANK:
            return {"error": {"code": "BAD_INPUT", "message": "min_confidence는 CERTIFIED|EXTRACTED|INFERRED 중 하나여야 합니다"}}
        nid = self.resolve_node(node, include_non_binding=include_non_binding)
        if not nid:
            return {"error": {"code": "NOT_FOUND", "message": f"그래프에 없는 노드: {node}"}}

        hops = max(1, min(int(hops), MAX_GRAPH_HOPS))
        limit = max(1, min(int(limit), MAX_GRAPH_LIMIT))
        min_rank = CONFIDENCE_RANK[min_confidence]
        rel_filter = rel.strip().upper() if isinstance(rel, str) and rel.strip() else None

        visited: set[str] = {nid}
        frontier: deque[tuple[str, int, str | None, str]] = deque([(nid, 0, None, CONFIDENCE_CERTIFIED)])
        collected: list[dict[str, Any]] = []

        while frontier:
            cur, depth, via, path_conf = frontier.popleft()
            if depth >= hops:
                continue
            for nbr, ekey, direction in self.adj.get(cur, ()):
                if nbr in self._blocked_ids or nbr not in self.nodes:
                    continue
                edge = self.edges[ekey]
                ninfo = self.nodes[nbr]
                is_nb = bool(ninfo["kind"] == "press" or edge["meta"].get("non_binding"))
                if not include_non_binding and is_nb:
                    continue
                edge_conf = edge["confidence"]
                eff_conf = (
                    edge_conf
                    if (depth == 0 or CONFIDENCE_RANK[edge_conf] <= CONFIDENCE_RANK[path_conf])
                    else path_conf
                )
                if CONFIDENCE_RANK[eff_conf] < min_rank:
                    continue
                if rel_filter and edge["rel"] != rel_filter:
                    continue
                if nbr in visited:
                    continue
                visited.add(nbr)
                item: dict[str, Any] = {
                    "hop": depth + 1,
                    "rel": edge["rel"],
                    "dir": direction,
                    "conf": eff_conf,
                    "id": nbr,
                    "kind": ninfo["kind"],
                    "label": _clean_label(ninfo["label"], 56),
                }
                if depth > 0 and eff_conf != edge_conf:
                    item["edge_conf"] = edge_conf
                if is_nb:
                    item["non_binding"] = True
                    item["source_role"] = cg.SOURCE_ROLE_CONTEXT_ONLY
                if edge["evidence"]:
                    item["ev"] = edge["evidence"]
                if via:
                    item["via"] = via
                collected.append(item)
                if depth + 1 < hops and ninfo["kind"] != "press":
                    frontier.append((nbr, depth + 1, nbr, eff_conf))

        collected.sort(
            key=lambda x: (
                -CONFIDENCE_RANK[x["conf"]],
                x["hop"],
                -self.nodes[x["id"]]["w_degree"],
                x["id"],
            )
        )
        total = len(collected)
        shown = collected[:limit]
        return {
            "node": self._compact_node(nid),
            "neighbors": shown,
            "total_neighbors": total,
            "truncated": total > limit,
        }

    def shortest_path(
        self,
        source: str,
        target: str,
        *,
        min_confidence: str = CONFIDENCE_INFERRED,
        max_hops: int = 6,
        include_non_binding: bool = False,
    ) -> dict[str, Any]:
        """신뢰도 가중 Dijkstra 최단 경로(역방향 화살표 <--[REL|CONF]-- 정확 표기, P1-4.3)."""
        if min_confidence not in CONFIDENCE_RANK:
            return {"error": {"code": "BAD_INPUT", "message": "min_confidence는 CERTIFIED|EXTRACTED|INFERRED 중 하나여야 합니다"}}
        src_id = self.resolve_node(source, include_non_binding=include_non_binding)
        if not src_id:
            return {"error": {"code": "NOT_FOUND", "message": f"출발 노드를 찾을 수 없습니다: {source}"}}
        dst_id = self.resolve_node(target, include_non_binding=include_non_binding)
        if not dst_id:
            return {"error": {"code": "NOT_FOUND", "message": f"도착 노드를 찾을 수 없습니다: {target}"}}

        max_hops = max(1, min(int(max_hops), MAX_PATH_HOPS))
        min_rank = CONFIDENCE_RANK[min_confidence]

        if not include_non_binding and (
            self.nodes[src_id]["kind"] == "press" or self.nodes[dst_id]["kind"] == "press"
        ):
            return {
                "found": False,
                "source": self._compact_node(src_id),
                "target": self._compact_node(dst_id),
                "min_confidence": min_confidence,
                "max_hops": max_hops,
                "reason": "비구속 보도자료(press) 노드는 기본 최단 경로 탐색(include_non_binding=False)에서 제외됩니다",
            }

        if src_id == dst_id:
            n = self._compact_node(src_id)
            return {
                "found": True,
                "hops": 0,
                "cost": 0.0,
                "min_confidence": CONFIDENCE_CERTIFIED,
                "summary": n["label"],
                "nodes": [n],
                "edges": [],
            }

        pq: list[tuple[float, int, str]] = [(0.0, 0, src_id)]
        best_cost: dict[tuple[str, int], float] = {(src_id, 0): 0.0}
        best_node_cost: dict[str, float] = {src_id: 0.0}
        prev: dict[tuple[str, int], tuple[tuple[str, int], tuple[str, str, str]]] = {}
        goal_state: tuple[str, int] | None = None
        goal_cost = float("inf")

        while pq:
            cost, hops, u = heapq.heappop(pq)
            if cost > best_cost.get((u, hops), float("inf")) + 1e-12:
                continue
            if u == dst_id:
                goal_state = (u, hops)
                goal_cost = cost
                break
            if hops >= max_hops:
                continue
            for v, ekey, _direction in self.adj.get(u, ()):
                if v in self._blocked_ids or v not in self.nodes:
                    continue
                edge = self.edges[ekey]
                if not include_non_binding:
                    if self.nodes[v]["kind"] == "press" or edge["meta"].get("non_binding"):
                        continue
                if CONFIDENCE_RANK[edge["confidence"]] < min_rank:
                    continue
                ncost = cost + edge["weight"]
                if ncost >= best_node_cost.get(v, float("inf")) + 1e-12 and hops + 1 >= max_hops:
                    continue
                nstate = (v, hops + 1)
                if ncost + 1e-12 < best_cost.get(nstate, float("inf")) and ncost < best_node_cost.get(v, float("inf")) + 2.5:
                    best_cost[nstate] = ncost
                    if ncost < best_node_cost.get(v, float("inf")):
                        best_node_cost[v] = ncost
                    prev[nstate] = ((u, hops), ekey)
                    heapq.heappush(pq, (ncost, hops + 1, v))

        if goal_state is None:
            return {
                "found": False,
                "source": self._compact_node(src_id),
                "target": self._compact_node(dst_id),
                "min_confidence": min_confidence,
                "max_hops": max_hops,
                "reason": "지정된 신뢰도·홉 제한 내에서 연결 경로가 없습니다",
            }

        path_nodes: list[str] = []
        path_ekeys: list[tuple[str, str, str]] = []
        cur_state = goal_state
        while cur_state in prev:
            path_nodes.append(cur_state[0])
            parent_state, ekey = prev[cur_state]
            path_ekeys.append(ekey)
            cur_state = parent_state
        path_nodes.append(src_id)
        path_nodes.reverse()
        path_ekeys.reverse()

        edge_dicts: list[dict[str, Any]] = []
        min_edge_rank = 99
        min_edge_conf = CONFIDENCE_CERTIFIED
        summary_parts: list[str] = [_clean_label(self.nodes[path_nodes[0]]["label"], 32)]
        for idx, ekey in enumerate(path_ekeys):
            e = self.edges[ekey]
            u_step = path_nodes[idx]
            v_step = path_nodes[idx + 1]
            is_forward = e["src"] == u_step and e["dst"] == v_step
            r = CONFIDENCE_RANK[e["confidence"]]
            if r < min_edge_rank:
                min_edge_rank = r
                min_edge_conf = e["confidence"]
            edge_dicts.append({
                "src": e["src"],
                "dst": e["dst"],
                "rel": e["rel"],
                "dir": "out" if is_forward else "in",
                "conf": e["confidence"],
                "ev": e["evidence"],
            })
            nxt_lbl = _clean_label(self.nodes[v_step]["label"], 32)
            arrow = (
                f"--[{e['rel']}|{e['confidence']}]-->"
                if is_forward
                else f"<--[{e['rel']}|{e['confidence']}]--"
            )
            summary_parts.append(f"{arrow} {nxt_lbl}")

        return {
            "found": True,
            "hops": len(path_ekeys),
            "cost": round(goal_cost, 3),
            "min_confidence": min_edge_conf,
            "summary": " ".join(summary_parts),
            "nodes": [self._compact_node(nid) for nid in path_nodes],
            "edges": edge_dicts,
        }

    def god_nodes(
        self,
        *,
        limit: int = 10,
        kinds: list[str] | None = None,
        min_confidence: str = CONFIDENCE_INFERRED,
        include_communities: bool = True,
    ) -> dict[str, Any]:
        """연결 차수·신뢰도 가중 중심성·커뮤니티 교량 점수가 가장 높은 핵심 허브(God Nodes)를 추출한다."""
        if min_confidence not in CONFIDENCE_RANK:
            return {"error": {"code": "BAD_INPUT", "message": "min_confidence는 CERTIFIED|EXTRACTED|INFERRED 중 하나여야 합니다"}}
        self._ensure_communities()
        limit = max(1, min(int(limit), MAX_GRAPH_LIMIT))
        min_rank = CONFIDENCE_RANK[min_confidence]
        # P1-3 ②: 비구속 보도자료(press)는 kinds=['press']가 전달되어도 God Nodes에서 영구 배제
        allowed_kinds = (set(kinds) if kinds else set(DEFAULT_GOD_NODE_KINDS)) - {"press"}

        scored: list[tuple[float, int, str, dict[str, Any]]] = []
        for nid, n in self.nodes.items():
            if n["kind"] not in allowed_kinds or self._is_non_binding_excluded_from_community(n):
                continue
            deg = 0
            w_deg = 0.0
            c_cert = c_ext = c_inf = 0
            nbr_comms: set[int] = set()
            for nbr, ekey, _ in self.adj.get(nid, ()):
                edge = self.edges[ekey]
                if self.nodes[nbr]["kind"] == "press" or edge["meta"].get("non_binding"):
                    continue
                conf = edge["confidence"]
                if CONFIDENCE_RANK[conf] < min_rank:
                    continue
                deg += 1
                rel_factor = _GOD_REL_FACTOR.get(edge["rel"], 1.0)
                w_deg += CONFIDENCE_AFFINITY[conf] * rel_factor
                if conf == CONFIDENCE_CERTIFIED:
                    c_cert += 1
                elif conf == CONFIDENCE_EXTRACTED:
                    c_ext += 1
                else:
                    c_inf += 1
                nbr_comms.add(self.nodes[nbr]["community_id"])
            if deg == 0:
                continue
            bridge = max(0, len(nbr_comms) - 1)
            hub_score = round(w_deg * (1.0 + 0.15 * bridge), 3)
            scored.append((
                hub_score,
                deg,
                nid,
                {
                    "id": nid,
                    "kind": n["kind"],
                    "label": _clean_label(n["label"], 56),
                    "deg": deg,
                    "score": hub_score,
                    "cert": c_cert,
                    "ext": c_ext,
                    "inf": c_inf,
                    "comm": n["community_id"],
                },
            ))

        scored.sort(key=lambda item: (-item[0], -item[1], item[2]))
        out: dict[str, Any] = {
            "stats": self.stats(),
            "god_nodes": [item[3] for item in scored[:limit]],
        }
        if include_communities:
            out["communities"] = self.communities(limit=min(limit, 10), min_size=2)
        return out

    def communities(self, *, limit: int = 10, min_size: int = 2) -> list[dict[str, Any]]:
        self._ensure_communities()
        limit = max(1, min(int(limit), MAX_GRAPH_LIMIT))
        return [c for c in self.communities_meta if c["size"] >= min_size][:limit]


class SQLiteGraphBackend:
    """graph_nodes / graph_edges / graph_aliases 테이블을 파이썬 RAM 전체 복원 없이 SQLite 인덱스로 직접 질의한다(P0-6.2)."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        meta_rows = dict(conn.execute("SELECT k, v FROM graph_meta").fetchall())
        self._blocked_ids: set[str] = set(json.loads(meta_rows.get("blocked_ids", "[]")))
        self.modularity_score: float = float(json.loads(meta_rows.get("modularity_score", "0.0")))
        self.communities_meta: list[dict[str, Any]] = json.loads(meta_rows.get("communities_meta", "[]"))
        self.press_matched_targets: dict[str, list[str]] = json.loads(
            meta_rows.get("press_matched_targets", "{}")
        )
        self._stats_cache: dict[str, Any] | None = (
            json.loads(meta_rows["stats_summary"]) if "stats_summary" in meta_rows else None
        )
        self._has_aliases_table = bool(
            conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='graph_aliases'").fetchone()
        )
        cols = {r[1] for r in conn.execute("PRAGMA table_info(graph_nodes)").fetchall()}
        self._has_norm_cols = "norm_label" in cols

    def _fetch_node(self, nid: str) -> dict[str, Any] | None:
        if not nid or nid in self._blocked_ids:
            return None
        row = self.conn.execute(
            "SELECT node_id, kind, label, human_key, degree, w_degree, community_id, meta_json "
            "FROM graph_nodes WHERE node_id = ?",
            (nid,),
        ).fetchone()
        if not row:
            return None
        return {
            "node_id": row[0],
            "kind": row[1],
            "label": row[2],
            "human_key": row[3],
            "degree": int(row[4]),
            "w_degree": float(row[5]),
            "community_id": int(row[6]),
            "meta": json.loads(row[7] or "{}"),
        }

    def _compact_node_from_dict(self, n: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": n["node_id"],
            "kind": n["kind"],
            "label": _clean_label(n["label"], 56),
            "comm": n["community_id"],
            "deg": n["degree"],
        }

    def stats(self) -> dict[str, Any]:
        if self._stats_cache is not None:
            return dict(self._stats_cache)
        n_total = self.conn.execute("SELECT COUNT(*) FROM graph_nodes").fetchone()[0]
        p_nodes = self.conn.execute("SELECT COUNT(*) FROM graph_nodes WHERE kind = 'press'").fetchone()[0]
        ec = dict(self.conn.execute("SELECT confidence, COUNT(*) FROM graph_edges GROUP BY confidence").fetchall())
        e_total = sum(ec.values())
        p_edges = self.conn.execute(
            "SELECT COUNT(*) FROM graph_edges e "
            "LEFT JOIN graph_nodes ns ON ns.node_id = e.src "
            "LEFT JOIN graph_nodes nd ON nd.node_id = e.dst "
            "WHERE ns.kind = 'press' OR nd.kind = 'press' OR e.meta_json LIKE '%\"non_binding\": true%'"
        ).fetchone()[0]
        expc_nodes = self.conn.execute("SELECT COUNT(*) FROM graph_nodes WHERE kind = 'expc'").fetchone()[0]
        cgm_nodes = self.conn.execute("SELECT COUNT(*) FROM graph_nodes WHERE kind = 'cgm_expc'").fetchone()[0]
        interp_edges = self.conn.execute(
            "SELECT COUNT(*) FROM graph_edges e "
            "LEFT JOIN graph_nodes ns ON ns.node_id = e.src "
            "LEFT JOIN graph_nodes nd ON nd.node_id = e.dst "
            "WHERE ns.kind IN ('expc', 'cgm_expc') OR nd.kind IN ('expc', 'cgm_expc') "
            "OR e.meta_json LIKE '%\"annotation_layer\": true%'"
        ).fetchone()[0]
        res = {
            "nodes": int(n_total),
            "edges": int(e_total),
            "certified_edges": int(ec.get(CONFIDENCE_CERTIFIED, 0)),
            "extracted_edges": int(ec.get(CONFIDENCE_EXTRACTED, 0)),
            "inferred_edges": int(ec.get(CONFIDENCE_INFERRED, 0)),
            "press_nodes": int(p_nodes),
            "press_edges": int(p_edges),
            "expc_nodes": int(expc_nodes),
            "cgm_nodes": int(cgm_nodes),
            "interp_edges": int(interp_edges),
            "communities": len(self.communities_meta),
            "modularity": self.modularity_score,
        }
        self._stats_cache = res
        return dict(res)

    def resolve_node(self, query: str, *, include_non_binding: bool = True) -> str | None:
        q = (query or "").strip()
        if not q or q in self._blocked_ids:
            return None
        exact = self.conn.execute("SELECT node_id FROM graph_nodes WHERE node_id = ?", (q,)).fetchone()
        if exact:
            return str(exact[0])

        explicit_press = q.upper().startswith("PRESS:")
        nq = _norm_key(q)
        if self._has_aliases_table:
            for akey in (q, nq):
                if not akey:
                    continue
                arow = self.conn.execute(
                    "SELECT n.node_id, n.kind FROM graph_aliases a "
                    "JOIN graph_nodes n ON n.node_id = a.node_id WHERE a.alias_key = ?",
                    (akey,),
                ).fetchone()
                if arow and arow[0] not in self._blocked_ids:
                    if include_non_binding or explicit_press or arow[1] != "press":
                        return str(arow[0])

        press_filter = "" if include_non_binding else "AND kind != 'press'"
        if self._has_norm_cols and nq:
            row = self.conn.execute(
                f"SELECT node_id FROM graph_nodes WHERE norm_label = ? {press_filter} "
                "ORDER BY (kind = 'press') ASC, w_degree DESC, node_id ASC LIMIT 1",
                (nq,),
            ).fetchone()
            if row and row[0] not in self._blocked_ids:
                return str(row[0])

            esc = nq.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            pref = self.conn.execute(
                f"SELECT node_id FROM graph_nodes "
                f"WHERE (norm_label LIKE ? ESCAPE '\\' OR (norm_hk != '' AND norm_hk LIKE ? ESCAPE '\\')) {press_filter} "
                "ORDER BY (kind = 'press') ASC, w_degree DESC, length(label) ASC, node_id ASC LIMIT 1",
                (f"{esc}%", f"{esc}%"),
            ).fetchone()
            if pref and pref[0] not in self._blocked_ids:
                return str(pref[0])

            if len(nq) >= 2:
                sub = self.conn.execute(
                    f"SELECT node_id FROM graph_nodes "
                    f"WHERE (norm_label LIKE ? ESCAPE '\\' OR (norm_hk != '' AND norm_hk LIKE ? ESCAPE '\\')) {press_filter} "
                    "ORDER BY (kind = 'press') ASC, w_degree DESC, length(label) ASC, node_id ASC LIMIT 1",
                    (f"%{esc}%", f"%{esc}%"),
                ).fetchone()
                if sub and sub[0] not in self._blocked_ids:
                    return str(sub[0])
        return None

    def _incident_edges(self, node_id: str) -> list[tuple[str, str, str, str, str, float, str, dict[str, Any], dict[str, Any]]]:
        """지정 노드에 연결된 양방향 엣지 + 이웃 노드 요약을 SQLite 인덱스로 조회한다."""
        rows = self.conn.execute(
            """
            SELECT 'out' AS dir, e.dst AS nbr, e.src, e.dst, e.rel, e.confidence, e.weight, e.evidence, e.meta_json,
                   n.kind, n.label, n.w_degree, n.community_id, n.degree, n.meta_json
            FROM graph_edges e
            JOIN graph_nodes n ON n.node_id = e.dst
            WHERE e.src = ?
            UNION ALL
            SELECT 'in' AS dir, e.src AS nbr, e.src, e.dst, e.rel, e.confidence, e.weight, e.evidence, e.meta_json,
                   n.kind, n.label, n.w_degree, n.community_id, n.degree, n.meta_json
            FROM graph_edges e
            JOIN graph_nodes n ON n.node_id = e.src
            WHERE e.dst = ?
            """,
            (node_id, node_id),
        ).fetchall()
        out = []
        for r in rows:
            direction, nbr, src, dst, rel, conf, weight, ev, emjson, nkind, nlbl, nwdeg, ncomm, ndeg, nmjson = r
            ninfo = {
                "node_id": nbr,
                "kind": nkind,
                "label": nlbl,
                "w_degree": float(nwdeg),
                "community_id": int(ncomm),
                "degree": int(ndeg),
                "meta": json.loads(nmjson or "{}"),
            }
            out.append((direction, nbr, src, dst, rel, conf, float(weight), ev, json.loads(emjson or "{}"), ninfo))
        out.sort(key=lambda x: (-CONFIDENCE_RANK.get(x[5], 0), -x[9]["w_degree"], x[1], x[4]))
        return out

    def neighbors(
        self,
        node: str,
        *,
        hops: int = 1,
        rel: str | None = None,
        min_confidence: str = CONFIDENCE_INFERRED,
        limit: int = 10,
        include_non_binding: bool = False,
    ) -> dict[str, Any]:
        if min_confidence not in CONFIDENCE_RANK:
            return {"error": {"code": "BAD_INPUT", "message": "min_confidence는 CERTIFIED|EXTRACTED|INFERRED 중 하나여야 합니다"}}
        nid = self.resolve_node(node, include_non_binding=include_non_binding)
        if not nid:
            return {"error": {"code": "NOT_FOUND", "message": f"그래프에 없는 노드: {node}"}}
        root_node = self._fetch_node(nid)
        if not root_node:
            return {"error": {"code": "NOT_FOUND", "message": f"그래프에 없는 노드: {node}"}}

        hops = max(1, min(int(hops), MAX_GRAPH_HOPS))
        limit = max(1, min(int(limit), MAX_GRAPH_LIMIT))
        min_rank = CONFIDENCE_RANK[min_confidence]
        rel_filter = rel.strip().upper() if isinstance(rel, str) and rel.strip() else None

        visited: set[str] = {nid}
        frontier: deque[tuple[str, int, str | None, str]] = deque([(nid, 0, None, CONFIDENCE_CERTIFIED)])
        collected: list[dict[str, Any]] = []
        wdeg_map: dict[str, float] = {}

        while frontier:
            cur, depth, via, path_conf = frontier.popleft()
            if depth >= hops:
                continue
            for direction, nbr, _src, _dst, erel, econf, _w, ev, emeta, ninfo in self._incident_edges(cur):
                if nbr in self._blocked_ids:
                    continue
                is_nb = bool(ninfo["kind"] == "press" or emeta.get("non_binding"))
                if not include_non_binding and is_nb:
                    continue
                eff_conf = (
                    econf
                    if (depth == 0 or CONFIDENCE_RANK[econf] <= CONFIDENCE_RANK[path_conf])
                    else path_conf
                )
                if CONFIDENCE_RANK[eff_conf] < min_rank:
                    continue
                if rel_filter and erel != rel_filter:
                    continue
                if nbr in visited:
                    continue
                visited.add(nbr)
                wdeg_map[nbr] = ninfo["w_degree"]
                item: dict[str, Any] = {
                    "hop": depth + 1,
                    "rel": erel,
                    "dir": direction,
                    "conf": eff_conf,
                    "id": nbr,
                    "kind": ninfo["kind"],
                    "label": _clean_label(ninfo["label"], 56),
                }
                if depth > 0 and eff_conf != econf:
                    item["edge_conf"] = econf
                if is_nb:
                    item["non_binding"] = True
                    item["source_role"] = cg.SOURCE_ROLE_CONTEXT_ONLY
                if ev:
                    item["ev"] = ev
                if via:
                    item["via"] = via
                collected.append(item)
                if depth + 1 < hops and ninfo["kind"] != "press":
                    frontier.append((nbr, depth + 1, nbr, eff_conf))

        collected.sort(
            key=lambda x: (
                -CONFIDENCE_RANK[x["conf"]],
                x["hop"],
                -wdeg_map.get(x["id"], 0.0),
                x["id"],
            )
        )
        total = len(collected)
        return {
            "node": self._compact_node_from_dict(root_node),
            "neighbors": collected[:limit],
            "total_neighbors": total,
            "truncated": total > limit,
        }

    def shortest_path(
        self,
        source: str,
        target: str,
        *,
        min_confidence: str = CONFIDENCE_INFERRED,
        max_hops: int = 6,
        include_non_binding: bool = False,
    ) -> dict[str, Any]:
        if min_confidence not in CONFIDENCE_RANK:
            return {"error": {"code": "BAD_INPUT", "message": "min_confidence는 CERTIFIED|EXTRACTED|INFERRED 중 하나여야 합니다"}}
        src_id = self.resolve_node(source, include_non_binding=include_non_binding)
        if not src_id:
            return {"error": {"code": "NOT_FOUND", "message": f"출발 노드를 찾을 수 없습니다: {source}"}}
        dst_id = self.resolve_node(target, include_non_binding=include_non_binding)
        if not dst_id:
            return {"error": {"code": "NOT_FOUND", "message": f"도착 노드를 찾을 수 없습니다: {target}"}}

        src_node = self._fetch_node(src_id)
        dst_node = self._fetch_node(dst_id)
        if not src_node or not dst_node:
            return {"error": {"code": "NOT_FOUND", "message": "노드 정보를 읽을 수 없습니다"}}

        max_hops = max(1, min(int(max_hops), MAX_PATH_HOPS))
        min_rank = CONFIDENCE_RANK[min_confidence]

        if not include_non_binding and (src_node["kind"] == "press" or dst_node["kind"] == "press"):
            return {
                "found": False,
                "source": self._compact_node_from_dict(src_node),
                "target": self._compact_node_from_dict(dst_node),
                "min_confidence": min_confidence,
                "max_hops": max_hops,
                "reason": "비구속 보도자료(press) 노드는 기본 최단 경로 탐색(include_non_binding=False)에서 제외됩니다",
            }

        if src_id == dst_id:
            n = self._compact_node_from_dict(src_node)
            return {
                "found": True,
                "hops": 0,
                "cost": 0.0,
                "min_confidence": CONFIDENCE_CERTIFIED,
                "summary": n["label"],
                "nodes": [n],
                "edges": [],
            }

        node_cache: dict[str, dict[str, Any]] = {src_id: src_node, dst_id: dst_node}
        inc_cache: dict[str, list[Any]] = {}
        pq: list[tuple[float, int, str]] = [(0.0, 0, src_id)]
        best_cost: dict[tuple[str, int], float] = {(src_id, 0): 0.0}
        best_node_cost: dict[str, float] = {src_id: 0.0}
        prev: dict[tuple[str, int], tuple[tuple[str, int], tuple[str, str, str, str, str]]] = {}
        goal_state: tuple[str, int] | None = None
        goal_cost = float("inf")

        while pq:
            cost, hops, u = heapq.heappop(pq)
            if cost > best_cost.get((u, hops), float("inf")) + 1e-12:
                continue
            if u == dst_id:
                goal_state = (u, hops)
                goal_cost = cost
                break
            if hops >= max_hops:
                continue
            inc = inc_cache.get(u)
            if inc is None:
                inc = self._incident_edges(u)
                inc_cache[u] = inc
            for _dir, v, esrc, edst, erel, econf, eweight, eev, emeta, ninfo in inc:
                if v in self._blocked_ids:
                    continue
                if not include_non_binding and (ninfo["kind"] == "press" or emeta.get("non_binding")):
                    continue
                if CONFIDENCE_RANK[econf] < min_rank:
                    continue
                ncost = cost + eweight
                nstate = (v, hops + 1)
                if ncost + 1e-12 < best_cost.get(nstate, float("inf")) and ncost < best_node_cost.get(v, float("inf")) + 2.5:
                    best_cost[nstate] = ncost
                    if ncost < best_node_cost.get(v, float("inf")):
                        best_node_cost[v] = ncost
                    node_cache.setdefault(v, ninfo)
                    prev[nstate] = ((u, hops), (esrc, edst, erel, econf, eev))
                    heapq.heappush(pq, (ncost, hops + 1, v))

        if goal_state is None:
            return {
                "found": False,
                "source": self._compact_node_from_dict(src_node),
                "target": self._compact_node_from_dict(dst_node),
                "min_confidence": min_confidence,
                "max_hops": max_hops,
                "reason": "지정된 신뢰도·홉 제한 내에서 연결 경로가 없습니다",
            }

        path_nodes: list[str] = []
        path_edges: list[tuple[str, str, str, str, str]] = []
        cur_state = goal_state
        while cur_state in prev:
            path_nodes.append(cur_state[0])
            parent_state, einfo = prev[cur_state]
            path_edges.append(einfo)
            cur_state = parent_state
        path_nodes.append(src_id)
        path_nodes.reverse()
        path_edges.reverse()

        edge_dicts: list[dict[str, Any]] = []
        min_edge_rank = 99
        min_edge_conf = CONFIDENCE_CERTIFIED
        first_node = node_cache.get(path_nodes[0]) or self._fetch_node(path_nodes[0]) or src_node
        summary_parts: list[str] = [_clean_label(first_node["label"], 32)]
        for idx, (esrc, edst, erel, econf, eev) in enumerate(path_edges):
            u_step = path_nodes[idx]
            v_step = path_nodes[idx + 1]
            is_forward = esrc == u_step and edst == v_step
            r = CONFIDENCE_RANK[econf]
            if r < min_edge_rank:
                min_edge_rank = r
                min_edge_conf = econf
            edge_dicts.append({
                "src": esrc,
                "dst": edst,
                "rel": erel,
                "dir": "out" if is_forward else "in",
                "conf": econf,
                "ev": eev,
            })
            v_node = node_cache.get(v_step) or self._fetch_node(v_step) or {"label": v_step}
            nxt_lbl = _clean_label(v_node["label"], 32)
            arrow = f"--[{erel}|{econf}]-->" if is_forward else f"<--[{erel}|{econf}]--"
            summary_parts.append(f"{arrow} {nxt_lbl}")

        return {
            "found": True,
            "hops": len(path_edges),
            "cost": round(goal_cost, 3),
            "min_confidence": min_edge_conf,
            "summary": " ".join(summary_parts),
            "nodes": [
                self._compact_node_from_dict(node_cache.get(nid) or self._fetch_node(nid) or {"node_id": nid, "kind": "", "label": nid, "community_id": -1, "degree": 0})
                for nid in path_nodes
            ],
            "edges": edge_dicts,
        }

    def communities(self, *, limit: int = 10, min_size: int = 2) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), MAX_GRAPH_LIMIT))
        return [c for c in self.communities_meta if c["size"] >= min_size][:limit]

    def god_nodes(
        self,
        *,
        limit: int = 10,
        kinds: list[str] | None = None,
        min_confidence: str = CONFIDENCE_INFERRED,
        include_communities: bool = True,
    ) -> dict[str, Any]:
        if min_confidence not in CONFIDENCE_RANK:
            return {"error": {"code": "BAD_INPUT", "message": "min_confidence는 CERTIFIED|EXTRACTED|INFERRED 중 하나여야 합니다"}}
        limit = max(1, min(int(limit), MAX_GRAPH_LIMIT))
        min_rank = CONFIDENCE_RANK[min_confidence]
        allowed_kinds = sorted((set(kinds) if kinds else set(DEFAULT_GOD_NODE_KINDS)) - {"press"})
        if not allowed_kinds:
            out_empty: dict[str, Any] = {"stats": self.stats(), "god_nodes": []}
            if include_communities:
                out_empty["communities"] = self.communities(limit=min(limit, 10), min_size=2)
            return out_empty

        placeholders = ", ".join("?" for _ in allowed_kinds)
        cand_cap = max(limit * 12, 300)
        cand_rows = self.conn.execute(
            f"SELECT node_id, kind, label, degree, community_id, meta_json FROM graph_nodes "
            f"WHERE kind IN ({placeholders}) AND degree > 0 ORDER BY w_degree DESC LIMIT ?",
            [*allowed_kinds, cand_cap],
        ).fetchall()

        scored: list[tuple[float, int, str, dict[str, Any]]] = []
        for nid, nkind, nlbl, ndeg, ncomm, nmjson in cand_rows:
            nmeta = json.loads(nmjson or "{}")
            if int(ndeg) == 0 and nmeta.get("press_only"):
                continue
            deg = 0
            w_deg = 0.0
            c_cert = c_ext = c_inf = 0
            nbr_comms: set[int] = set()
            for _dir, _nbr, _src, _dst, erel, econf, _w, _ev, emeta, nbr_info in self._incident_edges(nid):
                if nbr_info["kind"] == "press" or emeta.get("non_binding"):
                    continue
                if CONFIDENCE_RANK[econf] < min_rank:
                    continue
                deg += 1
                rel_factor = _GOD_REL_FACTOR.get(erel, 1.0)
                w_deg += CONFIDENCE_AFFINITY[econf] * rel_factor
                if econf == CONFIDENCE_CERTIFIED:
                    c_cert += 1
                elif econf == CONFIDENCE_EXTRACTED:
                    c_ext += 1
                else:
                    c_inf += 1
                nbr_comms.add(nbr_info["community_id"])
            if deg == 0:
                continue
            bridge = max(0, len(nbr_comms) - 1)
            hub_score = round(w_deg * (1.0 + 0.15 * bridge), 3)
            scored.append((
                hub_score,
                deg,
                nid,
                {
                    "id": nid,
                    "kind": nkind,
                    "label": _clean_label(nlbl, 56),
                    "deg": deg,
                    "score": hub_score,
                    "cert": c_cert,
                    "ext": c_ext,
                    "inf": c_inf,
                    "comm": int(ncomm),
                },
            ))

        scored.sort(key=lambda item: (-item[0], -item[1], item[2]))
        out: dict[str, Any] = {
            "stats": self.stats(),
            "god_nodes": [item[3] for item in scored[:limit]],
        }
        if include_communities:
            out["communities"] = self.communities(limit=min(limit, 10), min_size=2)
        return out


# --- CLI 진입점 ---------------------------------------------------------------

def main() -> None:
    cg.use_utf8_stdio()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    def add_src_args(p: argparse.ArgumentParser) -> None:
        p.add_argument("--governance", help="view.jsonl/ledger.jsonl(및 선택적 certifications.jsonl·inquiries.jsonl)이 있는 거버넌스 디렉토리")
        p.add_argument("--versions", help="ACTIVE 포인터가 있는 버전 폴더(생략 시 저장소 data/governance/versions 자동 사용)")
        p.add_argument("--view", help="view.jsonl 경로")
        p.add_argument("--ledger", help="ledger.jsonl 경로")
        p.add_argument("--cert", help="certifications.jsonl 경로")
        p.add_argument("--inquiries", help="inquiries.jsonl 경로")
        p.add_argument("--confirmed-dir", help="data/confirmed 폴더 경로")
        p.add_argument("--relations", help="relations.part01.jsonl.gz 경로")
        p.add_argument("--include-repo-data", action="store_true", help="confirmed/relations 데이터 자동 포함")
        p.add_argument("--press-dir", help="gov-press-md 보도자료 디렉토리(선택적 INFERRED 투영)")
        p.add_argument("--press-jsonl", help="사전 수집된 press.jsonl 경로(선택적 INFERRED 투영)")
        p.add_argument("--expc-db", help="법령해석례·중앙부처 1차 해석 SQLite(expc.db) 경로")
        p.add_argument("--expc-limit", type=int, default=None, help="expc.db 적재 건수 상한(테스트용)")
        p.add_argument("--lawids-db", help="법령 ID 마스터 SQLite(lawids.db) 경로")
        p.add_argument("--bridges-db", help="결정론 브리지 SQLite(bridges.sqlite) 경로(선택, 행정규칙·별지서식 엣지 연결)")

    p_build = sub.add_parser("build", help="결정론적 그래프 구축 및 SQLite/JSON 저장")
    add_src_args(p_build)
    p_build.add_argument("--out-db", help="출력 SQLite DB 경로")
    p_build.add_argument("--out-json", help="출력 graph.json 경로")

    p_nbr = sub.add_parser("neighbors", help="노드 이웃 조회")
    add_src_args(p_nbr)
    p_nbr.add_argument("node")
    p_nbr.add_argument("--hops", type=int, default=1)
    p_nbr.add_argument("--rel", default=None)
    p_nbr.add_argument("--min-confidence", default=CONFIDENCE_INFERRED)
    p_nbr.add_argument("--limit", type=int, default=10)
    p_nbr.add_argument("--include-non-binding", action="store_true", help="비구속 보도자료(press) 이웃 포함")

    p_path = sub.add_parser("path", help="두 노드 간 최단 경로 탐색")
    add_src_args(p_path)
    p_path.add_argument("source")
    p_path.add_argument("target")
    p_path.add_argument("--min-confidence", default=CONFIDENCE_INFERRED)
    p_path.add_argument("--max-hops", type=int, default=6)

    p_god = sub.add_parser("god-nodes", help="핵심 허브(God Nodes) 및 커뮤니티 요약")
    add_src_args(p_god)
    p_god.add_argument("--limit", type=int, default=10)
    p_god.add_argument("--min-confidence", default=CONFIDENCE_INFERRED)
    p_god.add_argument("--kinds", nargs="*", default=None)

    p_comm = sub.add_parser("communities", help="커뮤니티 군집 목록")
    add_src_args(p_comm)
    p_comm.add_argument("--limit", type=int, default=15)
    p_comm.add_argument("--min-size", type=int, default=2)

    a = ap.parse_args()
    if a.governance:
        gdir = Path(a.governance)
        if not gdir.is_dir():
            sys.exit(f"오류: 거버넌스 디렉토리를 찾을 수 없습니다: {gdir}")
        if not a.versions and (gdir / "versions" / "ACTIVE").is_file() and not (gdir / "view.jsonl").is_file():
            a.versions = str(gdir / "versions")
        else:
            if not a.view and (gdir / "view.jsonl").is_file():
                a.view = str(gdir / "view.jsonl")
            if not a.ledger and (gdir / "ledger.jsonl").is_file():
                a.ledger = str(gdir / "ledger.jsonl")
            if not a.cert and (gdir / "certifications.jsonl").is_file():
                a.cert = str(gdir / "certifications.jsonl")
            if not a.inquiries and (gdir / "inquiries.jsonl").is_file():
                a.inquiries = str(gdir / "inquiries.jsonl")
    elif not a.versions and not a.view and not a.ledger:
        repo_root = Path(__file__).resolve().parent.parent
        default_vdir = repo_root / "data" / "governance" / "versions"
        if not (default_vdir / "ACTIVE").is_file() and (Path.cwd() / "data" / "governance" / "versions" / "ACTIVE").is_file():
            default_vdir = Path.cwd() / "data" / "governance" / "versions"
        if (default_vdir / "ACTIVE").is_file():
            a.versions = str(default_vdir)

    try:
        # A path the user named must exist; library callers keep the silent clean-clone fallback
        if a.bridges_db and not Path(a.bridges_db).is_file():
            raise FileNotFoundError(f"지정한 --bridges-db 파일이 없습니다: {a.bridges_db}")
        g = KnowledgeGraph.from_governance_dir(
            view_path=a.view,
            ledger_path=a.ledger,
            versions_dir=a.versions,
            cert_path=a.cert,
            inquiries_path=a.inquiries,
            confirmed_dir=a.confirmed_dir,
            relations_path=a.relations,
            include_repo_data=a.include_repo_data,
            press_dir=a.press_dir,
            press_jsonl=a.press_jsonl,
            expc_db=a.expc_db,
            expc_limit=a.expc_limit,
            lawids_db=a.lawids_db,
            bridges_db=a.bridges_db,
        )

        if a.cmd == "build":
            if a.out_db:
                Path(a.out_db).parent.mkdir(parents=True, exist_ok=True)
                con = sqlite3.connect(a.out_db)
                try:
                    g.save_sqlite(con)
                finally:
                    con.close()
            if a.out_json:
                Path(a.out_json).parent.mkdir(parents=True, exist_ok=True)
                g.export_json(a.out_json)
            print(json.dumps({"stats": g.stats(), "disclaimer": DISCLAIMER}, ensure_ascii=False))
        elif a.cmd == "neighbors":
            out = g.neighbors(
                a.node,
                hops=a.hops,
                rel=a.rel,
                min_confidence=a.min_confidence,
                limit=a.limit,
                include_non_binding=a.include_non_binding,
            )
            out["disclaimer"] = DISCLAIMER
            print(json.dumps(out, ensure_ascii=False, indent=2))
        elif a.cmd == "path":
            out = g.shortest_path(a.source, a.target, min_confidence=a.min_confidence, max_hops=a.max_hops)
            out["disclaimer"] = DISCLAIMER
            print(json.dumps(out, ensure_ascii=False, indent=2))
        elif a.cmd == "god-nodes":
            out = g.god_nodes(limit=a.limit, kinds=a.kinds, min_confidence=a.min_confidence)
            out["disclaimer"] = DISCLAIMER
            print(json.dumps(out, ensure_ascii=False, indent=2))
        elif a.cmd == "communities":
            print(json.dumps({"stats": g.stats(), "communities": g.communities(limit=a.limit, min_size=a.min_size), "disclaimer": DISCLAIMER}, ensure_ascii=False, indent=2))
    except (FileNotFoundError, ValueError, KeyError, RuntimeError, sqlite3.Error, OSError) as exc:
        sys.exit(f"오류: {exc}")


if __name__ == "__main__":
    main()
