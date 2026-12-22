#!/usr/bin/env python3
"""SQLite FTS5 기반 읽기 전용 서빙 계층 + 회-1 인증 우선 + check_answerable + 세션 분리 MCP.

표준 라이브러리(sqlite3 FTS5 포함)만 사용하며 외부 패키지 의존성이 없다.
서호성 개인 실험 도구 · 행정안전부 공식 서비스 아님.

주요 설계 특징:
  1. O(N) 인메모리 선형 BM25 → SQLite FTS5 역인덱스(bm25()) + RRF 하이브리드 검색
  2. rejected / out_of_scope 항목 검색 색인 완전 차단 + check_citations에서도 rejected 차단
  3. 회-1 인증 우선(certified_g > reviewed > checked ... > overridden) 및
     overridden 매칭 시 대응 ~회신(certified_g) 골드 자동 승격
  4. MCP 단일 전역 state["issued"] 오염 제거 → EvidenceRegistry(세션별 누적·query_id별 격리, 단조 증가 [eN])
  5. 한국어 문장 분리기 보강(날짜 '2026. 10. 8.', 번호 '1. 신고서', 소수 '3.5%' 오분할 방지) +
     조사 제거 토큰 덮음(cover) + 선택적 외부 지지 판정기(Jev 등) 훅
  6. ACTIVE 포인터 핫리로드, k 상한(1~50) 검증, MCP 모드 --log 순위 로그 수집 지원

실행:
  python3 -m governance.serve search "<질문>" --view view.jsonl --ledger ledger.jsonl [--log queries.jsonl]
  python3 -m governance.serve answerable "<질문>" --view view.jsonl --ledger ledger.jsonl
  python3 -m governance.serve mcp --view view.jsonl --ledger ledger.jsonl [--log queries.jsonl]
  python3 -m governance.serve mcp --versions <versions_dir> [--log queries.jsonl]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sqlite3
import sys
import threading
import uuid
from collections import Counter, OrderedDict
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

try:
    from . import DISCLAIMER, citation_guard as cg, graph, ingest, replies as agency_replies, source_search
except ImportError:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import citation_guard as cg  # type: ignore[no-redef]
    import graph  # type: ignore[no-redef]
    import ingest  # type: ignore[no-redef]
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from governance import replies as agency_replies, source_search
    DISCLAIMER = "서호성 개인 실험 도구 · 행정안전부 공식 서비스 아님"


def _get_press_ingest():
    """선택적 비구속 보도자료 모듈(press_ingest)을 실제 사용 시점에만 지연 적재한다(Phase 2)."""
    try:
        from . import press_ingest as _pi
    except ImportError:
        import press_ingest as _pi  # type: ignore[no-redef]
    return _pi


def _get_digest_loop():
    """위키 환류 digest 모듈(digest_loop)을 실제 사용 시점에만 지연 적재한다."""
    try:
        from . import digest_loop as _dl
    except ImportError:
        import digest_loop as _dl  # type: ignore[no-redef]
    return _dl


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


DEFAULT_DIGEST_STORE = Path("runs/digests.jsonl")
DEFAULT_CANONICAL_ROOT = Path("runs/canonical")
DEFAULT_BRIDGES_DB = Path("runs/canonical/deterministic_bridges/bridges.sqlite")
DEFAULT_CANONICAL_MANIFEST = Path("data/governance/canonical_manifest.json")
DEFAULT_VERSIONS_DIR = Path("data/governance/versions")

DEFAULT_MAX_TOKENS = 1200
MIN_MAX_TOKENS = 120
MAX_MAX_TOKENS = 8000

TIER1_BADGE = "[공식회신/법령규범]"
TIER2_BADGE = "[검증태그정본]"
TIER4_CONTEXT_BADGE = "[비규범참고·보도자료]"
# Material the user added (GUIDE: etc.) is neither an agency reply nor a statute, so it never wears TIER1_BADGE
USER_MATERIAL_BADGES = {"certified_g": TIER1_BADGE, "reviewed": "[기관자료·담당자확인]", "원문": "[기관자료·미검토원문]"}
USER_MATERIAL_BADGE = "[기관자료]"
UNSURE_STATUTE_BADGE = "[규정·법령여부확인]"
MAX_QUERY_CHARS = 2000

TIER2_INTENT_KEYWORDS: dict[str, tuple[str, ...]] = {
    "shared_docs": ("서류", "첨부", "공동이용", "등본", "초본", "증명서", "대체", "무서류", "대장", "구비서류"),
    "penalty": ("벌칙", "과태료", "벌금", "징역", "금고", "처벌", "위반", "제재", "과징금", "이행강제금", "처분"),
    "sanction_detail": ("과태료", "영업정지", "감경", "면제", "과징금", "처분", "제재", "행정처분"),
    "apply_duty": ("신청", "신고", "의무", "기한", "이내", "제출", "보고", "통지", "납부", "반납", "절차"),
}

TIER2_FIELD_PRIORITY: dict[str, tuple[str, ...]] = {
    "shared_docs": ("doc", "sharing", "procedure", "target"),
    "penalty": ("sanction", "max_amount", "cited_article", "act"),
    "penalty_link": ("duty_article", "duty", "polarity", "duty_kind", "sanction", "max_amount", "exemption_proviso"),
    "apply_duty": ("kind", "duty_holder", "receiver", "deadline", "trigger", "target", "cond"),
    "ministry_permits": ("kind", "duty_holder", "what", "authority", "target", "max_fine"),
    "deadline_fee_appeal_v11": ("category", "sub_kind", "subject", "duration", "start_point", "fee_amount", "fee_exemption", "appeal_org", "condition"),
    "law_defs": ("term", "meaning", "proviso", "sub_items", "scope", "ref"),
}


# 23·25사이클: 대형 정본(위임·서식 기재항목·용어정의·민원 신청기준·인허가 요건)은
# 질의가 그 측면을 명시적으로 겨냥할 때만 조회한다(오프인텐트 시 FTS 조회 자체를 생략해 슬롯 잠식·지연 증가 차단).
# 기존 TIER2_INTENT_KEYWORDS(오프인텐트 감쇠 기준)와 분리해 기존 11대 정본 순위에 영향을 주지 않는다.
GATED_TIER2_INTENT_KEYWORDS: dict[str, tuple[str, ...]] = {
    "delegation": ("위임", "하위법령", "대통령령으로", "총리령으로", "부령으로", "시행령으로 정", "위임조문", "위임사항", "고시로", "훈령으로", "예규로"),
    "forms_fields": ("기재", "작성", "적어야", "적는", "입력", "기입", "써야", "칸"),
    "law_defs": ("정의", "용어", "뜻", "이란 무엇", "란 무엇", "의미"),
    "minwon_std": ("신청방법", "신청 방법", "신청기준", "신청 기준", "어디서", "어디에", "접수기관", "경유기관", "처리기간", "처리 기간", "수수료", "신청기간", "신청 기간"),
    "ministry_permits": (
        "인허가", "허가", "허가요건", "허가 요건",
        "인가요건", "인가 요건", "인가받", "인가를 받", "설립인가", "사업인가",
        "승인요건", "승인 요건", "승인받", "승인을 받",
        "등록요건", "등록 요건", "등록대상", "등록 대상", "등록하여야", "등록을 하려",
        "지정요건", "지정 요건", "지정받", "지정을 받",
    ),
    "deadline_fee_appeal_v11": (
        "처리기간", "처리 기간", "기간", "며칠", "몇일", "마감",
        "제출기한", "보완기한", "납부기한", "신고기한", "신청기한", "유효기간", "갱신기간", "기산",
        "사용료", "점용료",
        "불복", "이의신청", "이의 신청", "심사청구", "재심사", "행정심판", "청구기간",
    ),
}
GATED_TIER2_BATCHES: dict[str, str] = {
    "delegation_v2": "delegation",
    "forms_fields": "forms_fields",
    "admrul_defs_v2": "law_defs",
    "gov24_minwon_std": "minwon_std",
    "law_defs_pure_art2": "law_defs",
    "minwon_std": "minwon_std",
    "ministry_permits_citizen_g2": "ministry_permits",
    "admrul_deleg_g4": "delegation",
    "ordin_defs_g4_final": "law_defs",
    "ordin_rules_defs_g2": "law_defs",
    "ordin_deadline_v11": "deadline_fee_appeal_v11",
    "law_deadline_v11": "deadline_fee_appeal_v11",
    "shared_docs_law_decree": "shared_docs",
    "ordin_rules_shared_docs": "shared_docs",
    "penalty_link": "penalty",
}
GATED_INTENT_BOOST = 1.18


def _gated_query_intents(query: str) -> set[str]:
    q = query or ""
    return {cat for cat, kws in GATED_TIER2_INTENT_KEYWORDS.items() if any(kw in q for kw in kws)}


def _tier2_intent_match(query: str, category: str) -> bool:
    kws = TIER2_INTENT_KEYWORDS.get(category)
    if not kws:
        return False
    q = query or ""
    return any(kw in q for kw in kws)


def _tier2_query_intents(query: str) -> set[str]:
    """질의가 명시적으로 겨냥한 Tier 2 측면(category) 집합."""
    q = query or ""
    return {cat for cat, kws in TIER2_INTENT_KEYWORDS.items() if any(kw in q for kw in kws)}


# Tier 1 관련성 관문 상수(21사이클 AutoRAG 40문항 벤치마크로 보정)
TIER2_OFF_INTENT_FACTOR = 0.7
TIER_RESERVE_MIN_BUDGET = 450
TIER2_LAW_ANCHOR_BOOST = 1.5
_FORM_INTENT_RE = re.compile(r"서식|신청서|신고서|고시|훈령|예규|지침|규정")
# Administrative-rule intent: standalone bridge cards are only built for these queries
_ADMRUL_INTENT_RE = re.compile(r"고시|훈령|예규|지침|행정규칙")
TIER1_NON_AUTHORITATIVE_STATES = frozenset(
    {"pending_agency_reply", "rejected", "draft", "stale", "overridden", "out_of_scope"}
)
TIER1_MIN_COVER = 0.5
TIER1_STRONG_COVER = 0.75
TIER1_MIN_REL_SCORE = 0.3
TIER1_REGIONAL_MAX_NONLOCAL = 1
SHORT_QUERY_WORDS = 6
HIDDEN_LOCAL_PEEK = 8
_TIER1_GENERIC_TOKENS = frozenset({
    "신청", "신청서", "신고", "신고서", "청구", "청구서", "서류", "구비서류", "첨부", "첨부서류",
    "제출", "제출서류", "성명", "주소", "연락처", "서식", "별지", "별지서식", "조례", "규정",
    "법령", "기준", "방법", "절차", "지원", "지급", "감면", "등록", "변경", "발급", "재발급",
    "의무", "교부", "허가", "승인", "확인", "안내", "대상", "요건", "기한", "기간", "이내", "여부",
    "해당", "관련", "사항", "규칙", "시행령", "시행규칙", "필요", "경우", "따른", "관한",
})
# Words that name the aspect asked about (fine, fee, period) rather than its subject, reused from the intent lists
_ASPECT_WORDS = _TIER1_GENERIC_TOKENS | {
    w for kws in (*TIER2_INTENT_KEYWORDS.values(), *GATED_TIER2_INTENT_KEYWORDS.values()) for kw in kws for w in kw.split() if len(w) >= 2
}
# Verb and adjective endings, polite endings (…요, …니다), adverbs in -히/-게, "…인데/…라서" clauses, persons (…님, …께서, …한테)
_PREDICATE_WORD_RE = re.compile(
    r"(?:던|려면|려고|려는|으면|면서|니까|는지|은지|인지|한지|까|죠|니다|니다만|데|데도|줘|줄|주실|하는|되는|받는|하지|되지|지만"
    r"|[하되렇떻늦쉽르있없맞않]게|히|이라|라서|[아어해여셔]서|[내아어해여져려돼]야|[아어해]도|된|될|.{2}면|.{2}요|님(?:이|은|께서|께|도|을|의|들이|들)?|.(?:께서|께서는|께서도|한테|한테서))$"
    r"|^.는$|.(?<![기권제상하시북])한$|.(?<![피재침방가상손공유오이저장남동서])해$"
)
# Closed class of words that never name a subject: pronouns, demonstratives, question words, adverbs, connectives, greetings
_FUNCTION_WORDS = frozenset("""
저 제 나 내 우리 저희 본인 당신 그쪽 여기서 거기서 저기서 이것 그것 저것 이거 그거 저거 여기 거기 저기 이런 그런 저런 이렇게 그렇게 아무 누구 뭐 무슨 어느 어떤 몇 얼마 얼마나 언제 왜
혹시 혹시나 만약 만약에 만일 가령 아마 요즘 요새 최근 현재 지금 이제 이미 아직 벌써 방금 아까 오늘 어제 내일 모레 올해 작년 내년 이번 지난 다음 당장 일단 우선 먼저 나중 가끔 자주 항상 보통 원래
그냥 그저 단지 다만 대체 도대체 정말 진짜 사실 실제 너무 매우 아주 조금 많이 좀 거의 대충 대략 전부 모두 다시 또 또한 더 바로 빨리 얼른 꼭 반드시 절대 제발 서로 함께 같이 따로 직접 대신 혼자
그리고 그러면 그럼 그런데 근데 그래서 그러나 하지만 그래도 따라서 즉 아니면 안녕 여보세요 감사 죄송 수고 실례 부탁 문의 질문 답변 대답 설명 요약 정리 궁금 생각 말씀 이유 정도 이상 이하 부분 쪽 측 때문 덕분 경우 사람 분들 내용 이야기 얘기
""".split())
_ADVERBIAL_PARTICLE_RE = re.compile(r"(?:께서|께|에게|한테|에서|에|로|으로|이|가|라|랑|이랑|하고|보다|처럼|만큼|마다|부터|까지|에서는|에는|에도|도)$")
_BEFORE_TIME_NOUN_RE = re.compile(r"([가-힣]+)\s+(?:뒤|후|때|다음|경우)")
_BEFORE_AUXILIARY_RE = re.compile(r"([가-힣]+고)\s+(?:있|싶|계시|나서|나면)")
_QUERY_REGION_RE = re.compile(
    r"^([가-힣]{1,12}(?:시|도|군|구))(?:에서는|에서의|에서|에게|에는|에도|으로|의|에|을|를|은|는|이|가|도|과|와|로|민이?|민은|민도)?$"
)
# Short province names. Some are also ordinary words (경기 = match or economy, 세종 = the king, 대구 = cod, 전남), so alone they prove nothing
_PROVINCE_SHORT_NAMES = frozenset(k for k in (
    "서울 부산 대구 인천 광주 대전 울산 세종 경기 강원 충북 충남 전북 전남 경북 경남 제주".split()))
_AMBIGUOUS_PROVINCE_NAMES = frozenset({"경기", "세종", "대구", "전남"})
_SHORT_PROVINCE_WORD_RE = re.compile(
    r"^(" + "|".join(sorted(_PROVINCE_SHORT_NAMES)) + r")(에서는|에서의|에서|에는|에도|에|의|은|는|이|도|시민이?|시민도|도민이?|도민도|인데요?|이고|인)?$"
)
_SRC_LAW_NAME_RE = re.compile(r"^(.+?)\s+제\s*\d+\s*조")
_LAW_NAME_IN_QUERY_RE = re.compile(
    r"([가-힣ㆍ·]{2,}(?:법률|법|시행령|시행규칙|규칙|령))"
    r"(?=$|\s|[^가-힣]|(?:에서|으로부터|로부터|으로|로써|로서|으로써|으로서|에|의|을|를|은|는|이|가|과|와|도|만|상|이나|나|부터|까지)(?=$|\s|[^가-힣]))"
)


def _tier1_is_generic_only(query: str) -> bool:
    """질의의 내용어가 모두 범용 행정·서식 낱말뿐인지 판별한다(지역 명시 질의에서 무관 전국 카드 잠식 방지)."""
    toks = _content_tokens(query)
    if not toks:
        return True
    for w in toks:
        if w in _TIER1_GENERIC_TOKENS or _stem_korean(w) in _TIER1_GENERIC_TOKENS:
            continue
        return False
    return True


def _extract_law_name_for_bridge(item: dict[str, Any]) -> str:
    """LAW: 단위 키 항목의 출처 문자열에서 조문 번호 앞의 법령명만 추출한다(시행령·법률→시행규칙 브리지 확장용)."""
    uk = str(item.get("unit_key") or "")
    if not uk.startswith("LAW:"):
        return ""
    src = str(item.get("source") or "").strip()
    m = _SRC_LAW_NAME_RE.match(src)
    if m:
        return m.group(1).strip()
    hk = str(item.get("human_key") or "").strip()
    if "/" in hk:
        return hk.split("/", 1)[0].strip()
    return ""


def _query_law_anchors(query: str) -> list[str]:
    """질의 속 법령명(예: '식품위생법', '주민등록법 시행령')을 공백 제거·기본 법률명으로 정규화해 반환한다."""
    out: list[str] = []
    for m in _LAW_NAME_IN_QUERY_RE.finditer(query or ""):
        name = m.group(1)
        if name in ("시행령", "시행규칙", "규칙", "법령", "법률", "방법", "행정규칙"):
            continue
        if name.endswith("방법") and not re.search(r"[가-힣]{2,}예방법$", name):
            continue
        if name.endswith(("불법", "적법", "편법", "위법", "명령", "수령", "연령", "정령", "훈령", "예령", "법령")):
            continue
        base = re.sub(r"(시행령|시행규칙)$", "", name)
        if len(base) >= 3:
            out.append(re.sub(r"\s+", "", base))
    return out


def _anchor_in(anchor: str, flat: str) -> bool:
    """공백을 뺀 글(flat)이 질의의 법령명을 담는지 본다. '○○예방법'은 정식 명칭 '○○(의) 예방 및 …에 관한 법률'도 인정한다."""
    if anchor in flat:
        return True
    return anchor.endswith("예방법") and any(anchor[:-3] + mid + "예방" in flat for mid in ("", "의"))


_LAW_BASE_RE = re.compile(r"^(.+?)법(?:시행령|시행규칙)?(?:제\d+조.*)?$")


def _query_scheme_names(query: str) -> set[str]:
    """질의 속 제도 이름 후보: 내용어 어간과 이웃한 두 어간을 붙인 말(3자 이상). 예: '기초연금', '긴급복지 지원' → '긴급복지지원'."""
    stems = [_stem_korean(w) for w in _content_tokens(query)]
    names = stems + [a + b for a, b in zip(stems, stems[1:])]
    return {n for n in names if len(n) >= 3 and n not in _TIER1_GENERIC_TOKENS}


_AGENCY_SIDE_QUERY_RE = re.compile(r"통지|통보|처리|심사|결과|회신|지급일|언제\s*(?:나오|받)")
_PERSON_WORD_RE = re.compile(r"^(?:사람|분|경우|때)(?:이|가|은|는|의|을|를)?$")
TIER2_AGENCY_SIDE_FACTOR = 0.75


def _is_agency_side_tag(tdoc: dict[str, Any]) -> bool:
    """민원인이 아니라 기관이 하는 일(통지·처리기간)을 적은 태그인지 태그 칸만 보고 판정한다."""
    f = tdoc.get("fields") or {}
    return str(f.get("target") or "").startswith("기관") or f.get("sub_kind") == "처리기간"


def _tier2_cover_query(query: str) -> str:
    """'받는 사람'처럼 제도를 가리지 못하는 말을 뺀 질의. 남는 말이 없으면 원래 질의를 쓴다."""
    toks = [w for w in _content_tokens(query) if not _RECEIVE_VERB_RE.match(w) and not _PERSON_WORD_RE.match(w)]
    return " ".join(toks) or query


def _source_named_by_scheme(source: str, schemes: set[str]) -> bool:
    """출처 법령이 질의의 제도 이름 + '법'인지 판정한다(기초연금 → 기초연금법·시행령·시행규칙).

    앞에 '국민' 같은 말이 더 붙은 법령(건강보험 → 국민건강보험법)은 제도 이름이 4자 이상일 때만 인정한다.
    """
    m = _LAW_BASE_RE.match(re.sub(r"\s+", "", source or ""))
    if not m:
        return False
    base = m.group(1)
    return any(base == n or (len(n) >= 4 and base.endswith(n)) for n in schemes)


def _tier1_item_text(r: dict[str, Any]) -> str:
    source = str(r.get("source") or "").split(" | 자료 수집일:", 1)[0]
    parts = [source, r.get("human_key"), r.get("cite"), r.get("agency_cite"), r.get("text"), r.get("title")]
    flds = r.get("fields")
    if isinstance(flds, dict):
        parts.extend(str(v) for v in flds.values())
    return " ".join(str(p) for p in parts if p)


_UNIT_NAME_TAIL_RE = re.compile(r"\s+(?:제\s*\d+\s*조|card\b|\|).*$", re.S)
_NAME_NORM_RE = re.compile(r"[^가-힣A-Za-z0-9]")
_RECEIVE_VERB_RE = re.compile(r"^(?:받|하려|되려)")


def _tier1_reply_matches(query: str, src: dict[str, Any], reply: dict[str, Any]) -> bool:
    """통과한 원문(src)에 확정 회신을 함께 붙일지 판정한다.

    질의가 그 법령·서비스 이름을 그대로 부르거나, 범용 행정 낱말(신청·서류·제출 등)과
    '받으려면' 같은 기능 동사를 뺀 고유 낱말의 절반 이상이 원문·회신에 있어야 한다.
    """
    name = _NAME_NORM_RE.sub("", _UNIT_NAME_TAIL_RE.sub("", str(src.get("source") or "")))
    if len(name) >= 4 and name in _NAME_NORM_RE.sub("", query or ""):
        return True
    return _specific_cover(_specific_tokens(query), f"{_tier1_item_text(src)} {_tier1_item_text(reply)}") >= TIER1_MIN_COVER


def _specific_tokens(query: str) -> list[str]:
    """범용 행정 낱말과 '받으려면' 같은 기능 동사를 뺀 질의 고유 낱말."""
    return [
        w for w in _content_tokens(query)
        if w not in _TIER1_GENERIC_TOKENS
        and _stem_korean(w) not in _TIER1_GENERIC_TOKENS
        and not _RECEIVE_VERB_RE.match(w)
    ]


def _specific_cover(toks: list[str], text: str) -> float:
    if not toks:
        return 0.0
    tn = cg.qnorm(text).lower()
    return sum(_token_match_score(w, tn) for w in toks) / len(toks)


_LOCAL_NAME_TAIL_RE = re.compile(r"\s*(?:\([^()]*(?:시|군|구|도)[^()]*\)|별지.*|제\s*\d+\s*조.*|card\b.*|\|.*)$", re.S)


def _hidden_local_relevant(query: str, hidden: list[tuple[str, str]], shown: list[dict[str, Any]]) -> bool:
    """지역 미지정으로 숨긴 지자체 후보 (이름, 본문) 가운데 질문과 실제로 관련된 것이 있는지 판정한다.

    질의가 사업·조례 이름을 그대로 부르거나, 고유 낱말이 이름에 걸리면서 본문이 이미 보여 준 카드보다 질의를 더 잘 덮어야 한다.
    """
    toks = _specific_tokens(query)
    if not hidden or not toks:
        return False
    q_norm = _NAME_NORM_RE.sub("", query or "")
    best_shown = max((_specific_cover(toks, _tier1_item_text(r)) for r in shown), default=0.0)
    for source, text in hidden:
        name = _LOCAL_NAME_TAIL_RE.sub("", source)
        name_norm = _NAME_NORM_RE.sub("", name)
        if len(name_norm) >= 4 and name_norm in q_norm:
            return True
        cov = _specific_cover(toks, text)
        if cov < TIER1_MIN_COVER or cov <= best_shown:
            continue
        if any(_token_match_score(w, name_norm.lower()) >= 1.0 for w in toks):
            return True
    return False


def _is_aspect_word(word: str) -> bool:
    """'과태료·수수료·납부기한'처럼 묻는 측면만 가리키고 대상은 가리지 못하는 낱말(범용 낱말끼리 붙은 말 포함)인지 판정한다."""
    stem = _stem_korean(word)
    return stem in _ASPECT_WORDS or any(
        stem[:i] in _ASPECT_WORDS and stem[i:] in _ASPECT_WORDS for i in range(2, len(stem) - 1)
    )


def _region_words(query: str) -> list[str]:
    """질의에 적힌 실제 행정구역 이름을 순서대로 뽑는다.

    '경기·세종'처럼 일반 낱말이기도 한 시·도 약칭은 '경기에서'나 '경기 수원시'처럼 지역으로 쓰인 자리에서만 센다.
    """
    out: list[str] = []
    words = _WORD_RE.findall(query or "")
    for w, following in zip(words, [*words[1:], ""]):
        short = _SHORT_PROVINCE_WORD_RE.match(w)
        if short:
            if short.group(1) not in _AMBIGUOUS_PROVINCE_NAMES or (
                str(short.group(2) or "").startswith(("에서", "시민", "도민")) or _full_region_name(following)
            ):
                out.append(short.group(1))
        elif name := _full_region_name(w):
            out.append(name)
    return out


def _full_region_name(word: str) -> str:
    """시·도, 시·군·구 글자까지 갖춘 실제 행정구역 이름이면 조사를 뗀 이름, 아니면 빈 문자열."""
    m = _QUERY_REGION_RE.match(word or "")
    if not m:
        return ""
    prov, locs = _parse_region(m.group(1))
    return m.group(1) if (prov or locs) and locs <= _ALL_KNOWN_LOCALITIES else ""


def _core_tokens(query: str) -> list[str]:
    """질의가 묻는 대상을 가리킬 수 있는 핵심어: 범용·측면 낱말, 지역 이름, 숫자가 든 말, 용언, 기능어를 뺀 내용어."""
    adnominal = {w for w in _BEFORE_TIME_NOUN_RE.findall(query or "") if (ord(w[-1]) - 0xAC00) % 28 in (4, 8)}
    adnominal.update(_BEFORE_AUXILIARY_RE.findall(query or ""))
    return [
        w for w in _specific_tokens(query)
        if w not in adnominal and not _is_aspect_word(w) and not re.search(r"\d", w)
        and not _full_region_name(w) and not _SHORT_PROVINCE_WORD_RE.match(w)
        and w not in _FUNCTION_WORDS and _stem_korean(w) not in _FUNCTION_WORDS
        and _ADVERBIAL_PARTICLE_RE.sub("", w) not in _FUNCTION_WORDS
        and not _PREDICATE_WORD_RE.search(w) and not any((ord(c) - 0xAC00) % 28 == 20 for c in w if "가" <= c <= "힣")
    ]


def _core_in_text(word: str, text_norm: str) -> bool:
    """핵심어가 글에 있는지 본다. 붙여 쓴 말은 두 글자 이상 조각이 모두 같은 글에 있으면 있는 것으로 본다."""
    if _token_match_score(word, text_norm) > 0.0:
        return True
    stem = cg.qnorm(_stem_korean(word)).lower()
    return any(
        stem[:i] in text_norm and (stem[i:] in text_norm or _core_in_text(stem[i:], text_norm))
        for i in range(2, len(stem) - 1)
    )


def _names_a_subject(word: str, query_words: list[str], core: list[str]) -> bool:
    """핵심어가 대상 자리에 있는지 본다: '드론을·드론은·드론의'이거나, 조사 없이 뒤의 명사와 이어진 '드론 비행'.

    '회사에서·어머니께서·친구가'처럼 배경을 말하는 자리는 대상으로 보지 않는다.
    """
    i = next((n for n, w in enumerate(query_words) if w.startswith(word)), -1)
    particle = query_words[i][len(word):] if i >= 0 else ""
    if particle in ("을", "를", "은", "는", "의"):
        return True
    # The last letter of a long name (요술지팡이, 슈퍼히어로) looks like a particle but is usually part of the name
    if particle and not (len(particle) == 1 and len(word) >= 4):
        return False
    following = query_words[i + 1] if i + 1 < len(query_words) else ""
    return bool(following) and (_is_aspect_word(following) or any(following.startswith(w) for w in core))


def _missing_core_terms(query: str, texts: Iterable[str], names: Iterable[str] = ()) -> tuple[list[str], str]:
    """(보여 준 카드 어디에도 없는 대상 낱말, 카드와 질문 대상의 맞음 정도)를 돌려준다.

    정도는 'absent'(짧은 질문의 핵심어가 하나도 없음), 'unsure'(대상으로 보이는 말이 없고 질문이 부른 법령의 카드도 없음), 'ok'.
    말투·배경 설명을 대상으로 잘못 읽을 수 있으므로, 핵심어 하나라도 카드에 있거나 질문이 길면 'absent'로 보지 않는다.
    """
    norms = [re.sub(r"[ㆍ·]", "", cg.qnorm(t)).lower() for t in texts]
    core = list(dict.fromkeys(_core_tokens(query)))
    missing = [w for w in core if not any(_core_in_text(w, t) for t in norms)]
    words = _WORD_RE.findall(query or "")
    subjects = [w for w in missing if _names_a_subject(w, words, core)]
    if core and len(missing) == len(core):
        level = "absent" if len(subjects) == len(core) and len(words) <= SHORT_QUERY_WORDS else "unsure"
        return [_stem_korean(w) for w in subjects or missing], level
    found = {_stem_korean(w) for w in core if w not in missing}
    anchors = _query_law_anchors(query)
    named = any(
        _source_named_by_scheme(name, found) or any(_anchor_in(a, re.sub(r"\s+", "", name)) for a in anchors) for name in names
    )
    level = "unsure" if subjects and not named and len(missing) * 3 >= len(core) else "ok"
    if level == "ok" and len(words) > SHORT_QUERY_WORDS:
        return [], level  # in a long sentence the leftovers are mostly background, not something to report
    if level == "ok" and not subjects and words and words[-1] in missing:
        subjects = [words[-1]]  # keyword-style query ending in a bare noun: '토양오염검사 시설 굴착기'
    return [_stem_korean(w) for w in subjects], level


_WORD_LIST_RE = re.compile(r"(?<![가-힣])[가-힣]{1,20}(?:\([^()]*\))?(?:\s*(?:[,ㆍ·]|\s및\s|\s또는\s)\s*[가-힣]{1,20}(?:\([^()]*\))?)+")
_PERSONAL_FIELD_RE = re.compile(r"성명|이름|주소|연락처")


def _names_other_province(source: str, region: str | None) -> bool:
    """전국 법령 이름에 질의 지역과 다른 시·도의 정식 이름이 들어 있는지(강원 질의의 '제주특별자치도 … 특별법') 판정한다."""
    named = {_PROVINCE_CANON[m.group(0)] for m in _full_provinces(source or "")} if region else set()
    if not named:
        return False
    prov, locs = _parse_region(region)
    here = [prov] if prov else [p for p, basics in _METRO_BASIC_LOCALITIES.items() if locs & basics]
    return bool(here) and not any(_same_province(h, n) for h in here for n in named)


def _national_card_fits_regional_query(query: str, item: dict[str, Any]) -> bool:
    """지역을 지정한 질의에 전국 Tier 1 카드를 함께 보일지 판정한다.

    흔한 행정 낱말만 겹친 카드는 빼고, 법령·서비스 이름이 걸리거나 핵심어 절반 이상이 본문에 있는 카드는 남긴다.
    '성명, 생년월일, 주소'처럼 신청서에 적을 인적사항을 늘어놓은 자리는 어느 서식에나 있으므로 본문 일치로 치지 않는다.
    회신은 본문이 짧은 요지라 회신이 붙은 조문·서비스의 이름과 원문까지 함께 본다.
    """
    toks = _core_tokens(query)
    text = f"{_tier1_item_text(item)} {item.get('_unit_text') or ''}"
    if item.get("kind") != "tag" and _specific_cover(toks, str(item.get("source") or "")) > 0.0:
        return True
    text = _WORD_LIST_RE.sub(lambda m: " " if _PERSONAL_FIELD_RE.search(m.group(0)) else m.group(0), text)
    return _specific_cover(toks, text) >= TIER1_MIN_COVER


def _tier1_relevance_gate(query: str, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Tier 1 후보에서 비권위 상태·저관련 항목을 걸러 내고 피복률(_t1_cover)을 기록한다."""
    anchors = _query_law_anchors(query)
    specific = _specific_tokens(query)
    kept: list[dict[str, Any]] = []
    for r in items:
        if r.get("kind") == "tag" and str(r.get("state") or "") in TIER1_NON_AUTHORITATIVE_STATES:
            continue
        # An exact unit_key query asks for that unit, so its agency reply passes without a word-cover check
        if r.get("state") == "certified_g" and r.get("unit_key") and r.get("unit_key") == (query or "").strip():
            r["_t1_cover"] = 1.0
            kept.append(r)
            continue
        text = _tier1_item_text(r)
        cov = text_cover(query, text)
        if cov < TIER1_MIN_COVER:
            continue
        if anchors:
            flat = re.sub(r"\s+", "", text)
            if not any(_anchor_in(a, flat) for a in anchors):
                continue
        # An agency reply that has none of the query's own words matched on generic ones (신청·신고·의무) only
        if r.get("state") == "certified_g" and specific and _specific_cover(specific, text) <= 0.0:
            continue
        r["_t1_cover"] = round(cov, 3)
        kept.append(r)
    if not kept:
        return []
    best = max(float(r.get("score") or 0.0) for r in kept)
    kept = [r for r in kept if float(r.get("score") or 0.0) >= best * TIER1_MIN_REL_SCORE]
    tag_keys = {str(r.get("unit_key") or "") for r in kept if r.get("kind") == "tag"}
    kept = [r for r in kept if r.get("kind") == "tag" or str(r.get("unit_key") or "") not in tag_keys]
    # Reply-first: when a unit's source text passes, its certified agency reply passes with it. The match must rest
    # on query-specific words, so a source that matched only on generic words (신청·서류·제출) does not pull its reply in.
    sources = {str(r.get("unit_key") or ""): r for r in kept if r.get("kind") == "source_text"}
    for r in items:
        src = sources.get(str(r.get("unit_key") or ""))
        if src is None or r.get("kind") != "tag" or r.get("state") != "certified_g":
            continue
        if _tier1_reply_matches(query, src, r):
            r["_t1_cover"] = src["_t1_cover"]
            kept.append(r)
    return kept
TIER3_INTERP_NOTICE = (
    "행정청 해석층(비규범 · 법제처 유권해석/부처 1차 해석) — 법령 규범층·소관부처 공식 회신을 덮어쓰거나 대체할 수 없음"
)
DIGEST_NOTICE = (
    "승격된 위키 digest 참고 노트(검토·원문 인용 대조 통과) — 원문 조문·소관부처 공식 회신을 대체하지 않으며 규범층([eN])과 분리 조회됨"
)
PRESS_NOTICE_FALLBACK = (
    "비구속 보충 컨텍스트(보도자료) 전용 — 법령 원문·소관부처 공식 회신을 대체하거나 구속력 있는 근거로 인용할 수 없음"
)
REGION_ISOLATION_NOTICE = (
    "조례·지자체 항목은 지역(--region / region)을 명시했을 때만 해당 지역 항목에 한해 노출됩니다."
)

LOCAL_HINT_NOTICE = (
    "이 질문과 관련된 지자체 자료가 있습니다. 사는 곳(시·도, 시·군·구)을 알려 주면 찾아 드립니다."
)

AMBIGUOUS_REGION_NOTICE = (
    "같은 이름의 지역이 여러 시·도에 있어 지자체 자료를 조회하지 않았습니다. 어느 시·도인지 확인해 주세요(예: '서울특별시 중구')."
)

LOCAL_UNIT_KEY_PREFIXES = ("ORDIN:", "ORDANNEX:", "BOKJI:L:", "ORDRULE:")
LOCAL_ONLY_BATCHES = frozenset({"ordin_annex_forms", "ordin_defs_g4_final", "ordin_rules_defs_g2", "ordin_deadline_v11", "ordin_rules_shared_docs"})
NATIONAL_UNIT_KEY_PREFIXES = ("LAW:", "ADMRUL:", "BOKJI:C:")
LOCAL_LAW_LEVEL_KEYWORDS = ("조례", "지자체", "자치법규")

_SOGWAN_ORG_RE = re.compile(r"\[소관기관명\]\s*([^\[\n]+)")
_ORDIN_TITLE_RE = re.compile(r"조례(?:\s*시행규칙)?(?:\s|$|\[|제)")
_LOCAL_ADMIN_TOKEN_RE = re.compile(
    r"[가-힣]{1,12}(?:특별자치시|특별자치도|통합특별시|특별시|광역시|도|시|군|구)"
)
_REGION_DISPLAY_TOKEN_RE = re.compile(
    r"(?:[가-힣]{1,12}?(?:특별자치시|특별자치도|통합특별시|특별시|광역시|도)"
    r"(?=$|[\s\[\]\(\),·ㆍ/:;]|[가-힣]{1,6}(?:시|군|구)(?:$|[\s\[\]\(\),·ㆍ/:;]))"
    r"|[가-힣]{1,12}(?:시|군|구)(?=$|[\s\[\]\(\),·ㆍ/:;]))"
)
_CENTRAL_AGENCY_RE = re.compile(r"^[가-힣]{2,14}(?:부|처|청|위원회)$")
_NATIONAL_ORG_EXCEPTIONS = frozenset({
    "신용보증재단중앙회",
    "한국환경공단",
    "국립중앙의료원",
    "한국전통문화대학교",
    "한국장학재단",
})
_LOCAL_ORG_SUFFIX_RE = re.compile(
    r"(?:공공시설관리공단|시설관리공단|도시관리공단|시설공단|도시관리공사|도시공사|교통공사|관광개발공사|관광공사|개발공사|"
    r"신용보증재단|문화관광재단|문화재연구원|문화재단|복지가족진흥사회서비스원|사회서비스원|복지재단|"
    r"여성가족재단|청소년육성재단|청소년청년재단|청소년미래재단|청소년재단|"
    r"인재육성장학재단|인재육성재단|인재평생교육진흥원|평생교육장학진흥원|평생교육진흥원|"
    r"교육재단|장학재단|장학회|경제진흥원|정보문화산업진흥원|농식품유통교육진흥원|콘텐츠융합진흥원|"
    r"평화재단|수산식품지원센터|국제축구센터|지방의료원|의료원|환경공단|"
    r"전통문화전당|녹색에너지연구원)"
)
_LOCAL_ORG_HEAD_STRIP_RE = re.compile(r"^(?:\(\s*재\s*\)|\(\s*사\s*\)|재단법인|사단법인|\(주\)|주식회사)\s*")
_JACHIBUPGYU_SEC_RE = re.compile(r"\[자치법규\]\s*([^\[\n]+)")
_PROV_PREFIX_SHORT_RE = re.compile(
    r"^(서울특별시|부산광역시|대구광역시|인천광역시|광주광역시|대전광역시|울산광역시|"
    r"세종특별자치시|제주특별자치도|강원특별자치도|전북특별자치도|전남광주통합특별시|"
    r"경기도|강원도|충청북도|충청남도|전라북도|전라남도|경상북도|경상남도|제주도|"
    r"서울시|부산시|대구시|인천시|대전시|울산시|세종시|제주|"
    r"서울|부산|대구|인천|대전|울산|세종|경기|강원|충북|충남|전북|전남|경북|경남)"
)
_METRO_GWANGJU_ORG_RE = re.compile(r"^광주(?:광역시|환경공단|교통공사|도시공사|관광공사|신용보증재단|경제진흥원|문화재단|복지재단)")
_PROVINCE_LEAD_ONLY_RE = re.compile(
    r"^(?:서울|부산|대구|인천|광주|대전|울산|세종|경기|강원|충북|충남|전북|전남|경북|경남|제주)"
)
_FULL_PROVINCE_RE = re.compile(
    r"서울특별시|부산광역시|대구광역시|인천광역시|광주광역시|대전광역시|울산광역시|세종특별자치시|제주특별자치도|강원특별자치도|전북특별자치도"
    r"|전남광주통합특별시|경기도|강원도|충청북도|충청남도|전라북도|전라남도|경상북도|경상남도|제주도|서울시|부산시|대구시|인천시|대전시|울산시|세종시(?!대)"
)
_G24_LOCAL_UNIT_SUFFIX_RE = re.compile(r"(?:특별시|광역시|특별자치시|특별자치도|통합특별시|도|시|군|구)$")
_G24_LOC_STEM_RE = re.compile(r"^([가-힣]{2,6}?)(?:시민|구민|군민|도민)?(?:공공|미래|여성|청년|청소년|인재|평생|문화|복지|장학|교육|경제|정보|관광|환경|교통|도시|시설|수산|국제|4\.3)")

_PROVINCE_CANON: dict[str, str] = {
    "서울": "서울특별시",
    "서울시": "서울특별시",
    "서울특별시": "서울특별시",
    "부산": "부산광역시",
    "부산시": "부산광역시",
    "부산광역시": "부산광역시",
    "대구": "대구광역시",
    "대구시": "대구광역시",
    "대구광역시": "대구광역시",
    "인천": "인천광역시",
    "인천시": "인천광역시",
    "인천광역시": "인천광역시",
    "광주": "광주광역시",
    "광주시": "광주광역시",
    "광주광역시": "광주광역시",
    "전남광주통합특별시": "전남광주통합특별시",
    "대전": "대전광역시",
    "대전시": "대전광역시",
    "대전광역시": "대전광역시",
    "울산": "울산광역시",
    "울산시": "울산광역시",
    "울산광역시": "울산광역시",
    "세종": "세종특별자치시",
    "세종시": "세종특별자치시",
    "세종특별자치시": "세종특별자치시",
    "경기": "경기도",
    "경기도": "경기도",
    "강원": "강원특별자치도",
    "강원도": "강원특별자치도",
    "강원특별자치도": "강원특별자치도",
    "충북": "충청북도",
    "충청북도": "충청북도",
    "충남": "충청남도",
    "충청남도": "충청남도",
    "전북": "전북특별자치도",
    "전라북도": "전북특별자치도",
    "전북특별자치도": "전북특별자치도",
    "전남": "전라남도",
    "전라남도": "전라남도",
    "경북": "경상북도",
    "경상북도": "경상북도",
    "경남": "경상남도",
    "경상남도": "경상남도",
    "제주": "제주특별자치도",
    "제주도": "제주특별자치도",
    "제주특별자치도": "제주특별자치도",
}

# 17개 광역자치단체 ↔ 기초자치단체(시·군·구, 제주 행정시 2곳 및 2026 인천 신설 자치구 4곳 포함) 공식 소속 매핑.
# 키는 _PROVINCE_CANON 정규명, 값은 _norm_locality_token 정규화 토큰이다.
_METRO_BASIC_LOCALITIES: dict[str, frozenset[str]] = {
    "서울특별시": frozenset({
        "강남", "강동", "강북", "강서", "관악", "광진", "구로", "금천", "노원", "도봉",
        "동대문", "동작", "마포", "서대문", "서초", "성동", "성북", "송파", "양천", "영등포",
        "용산", "은평", "종로", "중구", "중랑",
    }),
    "부산광역시": frozenset({
        "강서", "금정", "기장", "남구", "동구", "동래", "부산진", "북구", "사상", "사하",
        "서구", "수영", "연제", "영도", "중구", "해운대",
    }),
    "대구광역시": frozenset({
        "군위", "남구", "달서", "달성", "동구", "북구", "서구", "수성", "중구",
    }),
    "인천광역시": frozenset({
        "강화", "검단", "계양", "남동", "동구", "미추홀", "부평", "서구", "서해", "연수",
        "영종", "옹진", "제물포", "중구",
    }),
    "광주광역시": frozenset({"광산", "남구", "동구", "북구", "서구"}),
    "대전광역시": frozenset({"대덕", "동구", "서구", "유성", "중구"}),
    "울산광역시": frozenset({"남구", "동구", "북구", "울주", "중구"}),
    "세종특별자치시": frozenset(),
    "경기도": frozenset({
        "가평", "고양", "과천", "광명", "광주", "구리", "군포", "김포", "남양주", "동두천",
        "부천", "성남", "수원", "시흥", "안산", "안성", "안양", "양주", "양평", "여주",
        "연천", "오산", "용인", "의왕", "의정부", "이천", "파주", "평택", "포천", "하남",
        "화성",
    }),
    "강원특별자치도": frozenset({
        "강릉", "고성", "동해", "삼척", "속초", "양구", "양양", "영월", "원주", "인제",
        "정선", "철원", "춘천", "태백", "평창", "홍천", "화천", "횡성",
    }),
    "충청북도": frozenset({
        "괴산", "단양", "보은", "영동", "옥천", "음성", "제천", "증평", "진천", "청주",
        "충주",
    }),
    "충청남도": frozenset({
        "계룡", "공주", "금산", "논산", "당진", "보령", "부여", "서산", "서천", "아산",
        "예산", "천안", "청양", "태안", "홍성",
    }),
    "전북특별자치도": frozenset({
        "고창", "군산", "김제", "남원", "무주", "부안", "순창", "완주", "익산", "임실",
        "장수", "전주", "정읍", "진안",
    }),
    "전라남도": frozenset({
        "강진", "고흥", "곡성", "광양", "구례", "나주", "담양", "목포", "무안", "보성",
        "순천", "신안", "여수", "영광", "영암", "완도", "장성", "장흥", "진도", "함평",
        "해남", "화순",
    }),
    "경상북도": frozenset({
        "경산", "경주", "고령", "구미", "김천", "문경", "봉화", "상주", "성주", "안동",
        "영덕", "영양", "영주", "영천", "예천", "울릉", "울진", "의성", "청도", "청송",
        "칠곡", "포항",
    }),
    "경상남도": frozenset({
        "거제", "거창", "고성", "김해", "남해", "밀양", "사천", "산청", "양산", "의령",
        "진주", "창녕", "창원", "통영", "하동", "함안", "함양", "합천",
    }),
    "제주특별자치도": frozenset({"서귀포", "제주"}),
}

# 일반시 산하 비자치 일반구(행정구): 상위 시 토큰이 함께 있을 때만 해당 광역 조합으로 허용한다.
_NON_AUTONOMOUS_DISTRICTS: dict[str, frozenset[str]] = {
    "수원": frozenset({"장안", "권선", "팔달", "영통"}),
    "성남": frozenset({"수정", "중원", "분당"}),
    "안양": frozenset({"만안", "동안"}),
    "안산": frozenset({"상록", "단원"}),
    "고양": frozenset({"덕양", "일산동", "일산서"}),
    "용인": frozenset({"처인", "기흥", "수지"}),
    "부천": frozenset({"원미", "소사", "오정"}),
    "화성": frozenset({"만세", "효행", "병점", "동탄"}),
    "청주": frozenset({"상당", "서원", "흥덕", "청원"}),
    "천안": frozenset({"동남", "서북"}),
    "전주": frozenset({"완산", "덕진"}),
    "포항": frozenset({"남구", "북구"}),
    "창원": frozenset({"의창", "성산", "마산합포", "마산회원", "진해"}),
}

_ALL_KNOWN_BASIC_LOCALITIES: frozenset[str] = frozenset().union(*_METRO_BASIC_LOCALITIES.values())
_ALL_KNOWN_ADMIN_DISTRICTS: frozenset[str] = frozenset().union(*_NON_AUTONOMOUS_DISTRICTS.values())
_ALL_KNOWN_LOCALITIES: frozenset[str] = _ALL_KNOWN_BASIC_LOCALITIES | _ALL_KNOWN_ADMIN_DISTRICTS
_JEONNAM_GWANGJU_MERGED_LABEL = "전남광주통합특별시"
_JEONNAM_GWANGJU_LOCALITIES: frozenset[str] = (
    _METRO_BASIC_LOCALITIES["광주광역시"] | _METRO_BASIC_LOCALITIES["전라남도"]
)
# The merged city keeps its own label: which old province applies depends on the municipality next to it.
_MERGED_OLD_PROVINCES = ("광주광역시", "전라남도")


def _province_names(prov: str) -> list[str]:
    """같은 관할을 가리키는 광역 표기 목록(통합특별시 ↔ 옛 광주광역시·전라남도)."""
    if prov == _JEONNAM_GWANGJU_MERGED_LABEL:
        return [prov, *_MERGED_OLD_PROVINCES]
    return [prov, _JEONNAM_GWANGJU_MERGED_LABEL] if prov in _MERGED_OLD_PROVINCES else [prov]


def _same_province(a: str | None, b: str | None) -> bool:
    return bool(a and b and b in _province_names(a))


_QUERY_CLAUSE_SPLIT_RE = re.compile(r"[,/|;·ㆍ()\[\]{}]+")
_QUERY_ADMIN_WITH_PARTICLE_RE = re.compile(
    r"^([가-힣]{1,12}(?:특별자치시|특별자치도|통합특별시|특별시|광역시|시|군|구))"
    r"(?:에서는|으로부터|로부터|에서의|으로|에게|에서|부터|까지|에는|에도|에만|이며|이고|이나|와|과|의|에|을|를|은|는|이|가|도|만)?$"
)

_HOLDING_POLARITY_MAP: dict[str, str] = {
    "긍정": "Positive",
    "부정": "Negative",
    "조건부": "Conditional",
    "안내·기타": "Guidance",
    "안내": "Guidance",
    "기타": "Guidance",
    "positive": "Positive",
    "negative": "Negative",
    "conditional": "Conditional",
    "guidance": "Guidance",
}

KST = timezone(timedelta(hours=9))
RRF_K = 60
MAX_K = 50
DEFAULT_MCP_SEARCH_K = 5
DEFAULT_SNIPPET_CHARS = 280
ANSWERABLE_COVER = 0.55
CITATION_MIN_COVER = 0.50
MAX_CITATION_ANSWER_CHARS = 100_000
UNIT_CORROBORATION_WEIGHT = 0.35  # 원문 갈래가 태그에 과도하게 묻히지 않도록 보정

# P1-1: 회신에 밀린 오답 원문 줄(overridden)은 ~회신이 stale로 강등된 뒤에도 절대 서빙·[eN] 발급으로 부활하지 않도록 색인 제외
EXCLUDED_STATES = {"out_of_scope", "rejected", "overridden"}

TIER_BOOST: dict[str, float] = {
    "certified_g": 1.50,
    "reviewed": 1.35,
    "checked": 1.15,
    "contested": 1.00,
    "stale": 0.85,
    "draft": 0.75,
    "pending_agency_reply": 0.70,
    "overridden": 0.50,
}

STATE_LABEL: dict[str, str] = {
    "certified_g": "인증(소관부처 확인)",
    "reviewed": "인증(사람 검토)",
    "checked": "자동 검증 통과",
    "contested": "충돌(양쪽 보존)",
    "stale": "낡음(원문 개정·삭제, 재검토 필요)",
    "draft": "초안",
    "pending_agency_reply": "회신 대기(소관부처 질의 중)",
    "overridden": "회신에 밀린 원문 판정(기록)",
    "rejected": "기각",
    "out_of_scope": "범위 밖",
}

STOP = {
    "어디", "누가", "누구", "무엇", "뭐가", "언제", "어떻", "어떻게", "어떠한", "얼마", "하나", "인가요", "있나", "되나",
    "관한", "대한", "경우", "때는", "합니다", "한다", "해야", "하여야", "있습니다", "있다", "없다",
    "따라", "따른", "위해", "위한", "통해", "대해", "관련", "사항", "내용", "기준", "방법", "또는",
    "알려", "주세요", "알려주세요", "답해",
}

_PARTICLE_GRAMS = frozenset({
    "으로", "에게", "에서", "부터", "까지", "이며", "이고", "이나",
    "에는", "에도", "에만", "에서는", "으로의",
})
_PREDICATE_SUFFIX_RE = re.compile(
    r"(하여야|되어야|합니까|됩니까|입니까|습니까|합니다|됩니다|입니다|하였다|되었다|했다|됐다"
    r"|하나요|되나요|인가요|신가요|나요|까요|어요|아요|해요|돼요|지요|죠"
    r"|한다|된다|하여|되어|해야|돼야|하는|되는|하고|되고|하며|되며|하면|되면|할|될)$"
)

_WORD_RE = re.compile(r"[가-힣\u4e00-\u9fffA-Za-z0-9]+")
_HANGUL_3PLUS_RE = re.compile(r"^[가-힣]{3,}$")
REF_RE = re.compile(r"\[(e\d+)\]")
_NON_NORMATIVE_REF_RE = re.compile(r"\[([ic]\d+)\]")
_ONLY_REFS_RE = re.compile(r"^(?:\[[eic]\d+\][\s,.;]*)+$")

# 한국어 문장 분리 보호 패턴: 날짜(2026. 10. 8.), 번호(1~999. 신고서), 소수(3.5%) 및 마침표 직후 [eN] 귀속(P1-3)
_DATE_DOT_RE = re.compile(r"(\d{2,4})\.\s*(\d{1,2})\.\s*(\d{1,2})\.?")
_DECIMAL_RE = re.compile(r"(\d+)\.(\d+)")
_LIST_NUM_RE = re.compile(r"(^|[\n\r]\s*|\s)(\d{1,3})\.(?=\s)")
_SENT_END_RE = re.compile(r"([.!?。](?:\s*\[[eic]\d+\])+\.?|[.!?。])(?:\s+|$)")
_PLACEHOLDER = "\uE000"


def split_sentences(text: str) -> list[str]:
    """날짜·번호 목록·소수점의 마침표에서 쪼개지지 않고 마침표 뒤 [eN]을 앞 문장에 귀속하는 한국어 문장 분리기(P1-3)."""
    if not text or not text.strip():
        return []
    protected = text
    protected = _DATE_DOT_RE.sub(
        lambda m: f"{m.group(1)}{_PLACEHOLDER}{m.group(2)}{_PLACEHOLDER}{m.group(3)}"
        + (_PLACEHOLDER if m.group(0).endswith(".") else ""),
        protected,
    )
    protected = _DECIMAL_RE.sub(lambda m: f"{m.group(1)}{_PLACEHOLDER}{m.group(2)}", protected)
    protected = _LIST_NUM_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}{_PLACEHOLDER}", protected)

    out: list[str] = []
    for line in protected.splitlines():
        line = line.strip()
        if not line:
            continue
        pos = 0
        chunks: list[str] = []
        for m in _SENT_END_RE.finditer(line):
            seg = (line[pos:m.start()] + m.group(1)).replace(_PLACEHOLDER, ".").strip()
            if seg:
                chunks.append(seg)
            pos = m.end()
        if pos < len(line):
            tail = line[pos:].replace(_PLACEHOLDER, ".").strip()
            if tail:
                chunks.append(tail)
        for s in chunks:
            if out and _ONLY_REFS_RE.match(s):
                out[-1] = f"{out[-1]} {s}"
            else:
                out.append(s)
    return out


def _stem_korean(word: str) -> str:
    """2음절 법률명사(허가·인가·도로·동의 등)를 보호하면서 조사와 용언·의문형 어미를 제거한 어간을 반환한다(P0-4, P1-9)."""
    w = cg.strip_particle(word or "")
    if len(w) >= 3:
        cand = _PREDICATE_SUFFIX_RE.sub("", w)
        if len(cand) >= 2:
            w2 = cg.strip_particle(cand) if len(cand) >= 3 else cand
            w = w2 if len(w2) >= 2 else cand
    return w


def _content_tokens(text: str) -> list[str]:
    """조사·어미 제거 후 불용어를 제외한 2글자 이상 내용어 추출."""
    out: list[str] = []
    for w in cg._tokens(text):
        st = _stem_korean(w)
        if w not in STOP and st not in STOP and len(st) >= 2:
            out.append(w)
    return out


def _token_match_score(word: str, target_norm: str) -> float:
    """단어-근거 매칭 점수(영문 대소문자 통일 + 2음절 접두어 환각 매칭 차단, P1-9)."""
    if not target_norm:
        return 0.0
    tn = target_norm.lower()
    wn = cg.qnorm(word).lower()
    if wn and wn in tn:
        return 1.0
    sn = cg.qnorm(_stem_korean(word)).lower()
    if len(sn) >= 2 and sn in tn:
        return 1.0
    if len(sn) >= 4 and sn[:3] in tn:
        return 0.5
    return 0.0


def fts_tokenize(text: str) -> str:
    """SQLite FTS5 unicode61용 한국어 토큰화 문자열(어절 + 2음절보호 어간 + 한글 3자 이상 2-gram, P1-9)."""
    norm_words = _WORD_RE.findall(cg.strip_hist(text or ""))
    tokens: list[str] = []
    for w in norm_words:
        wl = w.lower()
        tokens.append(wl)
        stem = _stem_korean(wl)
        if stem and stem != wl and len(stem) >= 2:
            tokens.append(stem)
        base = stem if len(stem) >= 2 else wl
        if _HANGUL_3PLUS_RE.match(base):
            for i in range(len(base) - 1):
                g2 = base[i:i + 2]
                if g2 not in _PARTICLE_GRAMS:
                    tokens.append(g2)
    return " ".join(tokens)


def _fts_query(query: str) -> str:
    """질의를 SQLite FTS5 MATCH 표현식으로 변환한다(대괄호 질의 보존·숫자 2-gram 억제·2단계 예산 배분, P1-9)."""
    raw_words = _WORD_RE.findall(query or "")
    primary_terms: list[str] = []
    gram_terms: list[str] = []
    seen: set[str] = set()
    for w in raw_words:
        wl = w.lower()
        stem = _stem_korean(wl)
        base = stem if len(stem) >= 2 else wl
        for c in (wl, stem):
            if c and len(c) >= 2 and c not in seen and c not in STOP:
                seen.add(c)
                primary_terms.append(f'"{c.replace(chr(34), "")}"')
        if _HANGUL_3PLUS_RE.match(base) and base not in STOP:
            for i in range(len(base) - 1):
                g2 = base[i:i + 2]
                if g2 not in _PARTICLE_GRAMS and g2 not in STOP and g2 not in seen:
                    seen.add(g2)
                    gram_terms.append(f'"{g2}"')
    terms = primary_terms[:32]
    if len(terms) < 32:
        terms.extend(gram_terms[: 32 - len(terms)])
    if not terms:
        for w in raw_words[:12]:
            wl = w.lower().replace('"', "")
            if wl:
                terms.append(f'"{wl}"')
    return " OR ".join(terms)


def text_cover(query: str, text: str) -> float:
    """질문의 내용어가 대상 텍스트에 포함되는 비율(영문 소문자 통일·어간 일치 기준)."""
    q_toks = _content_tokens(query)
    if not q_toks:
        q_toks = [w for w in _WORD_RE.findall(query or "") if len(w) >= 2]
    if not q_toks:
        return 0.0
    tn = cg.qnorm(text).lower()
    hit = sum(_token_match_score(w, tn) for w in q_toks)
    return hit / len(q_toks)


def _extract_query_snippet(text: str, query: str, max_chars: int = DEFAULT_SNIPPET_CHARS) -> str:
    """장문 원문에서 질의 핵심어가 가장 먼저·밀집해 등장하는 구간을 중심으로 발췌본을 만든다."""
    clean = re.sub(r"\s+", " ", (text or "").strip())
    if len(clean) <= max_chars:
        return clean
    q_stems = [_stem_korean(w) for w in _content_tokens(query)]
    q_stems = [s for s in q_stems if len(s) >= 2]
    best_pos = -1
    lower_clean = clean.lower()
    for st in q_stems:
        idx = lower_clean.find(st.lower())
        if idx >= 0 and (best_pos < 0 or idx < best_pos):
            best_pos = idx
    if best_pos <= 0:
        return clean[: max_chars - 1].rstrip() + "…"
    half = max_chars // 3
    start = max(0, best_pos - half)
    if start + max_chars > len(clean):
        start = max(0, len(clean) - max_chars)
    end = min(len(clean), start + max_chars)
    chunk = clean[start:end].strip()
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(clean) else ""
    body_budget = max(1, max_chars - len(prefix) - len(suffix))
    if len(chunk) > body_budget:
        chunk = chunk[:body_budget].rstrip()
    return f"{prefix}{chunk}{suffix}"


def _compact_search_item(
    r: dict[str, Any],
    query: str,
    max_snippet_chars: int = DEFAULT_SNIPPET_CHARS,
) -> dict[str, Any]:
    """Solar 등 저용량 모델용 MCP search 응답 경량화(중복 메타 제거 + 원문 질의 중심 발췌)."""
    if r.get("kind") == "tag":
        fields = {
            k: v for k, v in (r.get("fields") or {}).items()
            if v not in (None, "", [])
        }
        ag_cite = str(r.get("agency_cite") or "").strip()
        src_cite = str(r.get("source_cite") or "").strip()
        primary_cite = ag_cite or str(r.get("cite") or "")
        # When both agency_cite and source_cite are emitted (with cite mirroring agency_cite),
        # split the snippet budget across all three emitted strings so compact payloads stay bounded even at 5/5 certified_g.
        has_dual_cite = bool(ag_cite and src_cite and src_cite != primary_cite)
        cite_budget = min(max_snippet_chars, max(100, int(max_snippet_chars * 0.4))) if has_dual_cite else max_snippet_chars
        src_budget = min(max_snippet_chars, max(80, int(max_snippet_chars * 0.3))) if has_dual_cite else max_snippet_chars
        primary_snip = _extract_query_snippet(primary_cite, query, max_chars=cite_budget)
        item_out: dict[str, Any] = {
            "ref": r["ref"],
            "kind": "tag",
            "state": r["state"],
            "certified": bool(r.get("certified")),
            "tag_id": r["tag_id"],
            "category": r.get("category", ""),
            "unit_key": r.get("unit_key"),
            "fields": fields,
            "cite": primary_snip,
            "source": r.get("source", ""),
            "score": r["score"],
            "cover": r["cover"],
        }
        if r.get("is_local"):
            item_out["region"] = r.get("region", "")
        if ag_cite:
            item_out["agency_cite"] = primary_snip
        if src_cite and src_cite != primary_cite:
            item_out["source_cite"] = _extract_query_snippet(src_cite, query, max_chars=src_budget)
        return item_out
    full_text = str(r.get("text") or "")
    snippet = _extract_query_snippet(full_text, query, max_chars=max_snippet_chars)
    out: dict[str, Any] = {
        "ref": r["ref"],
        "kind": "source_text",
        "state": "원문",
        "unit_key": r["unit_key"],
        "source": r["source"],
        "text": snippet,
        "score": r["score"],
        "cover": r["cover"],
    }
    if r.get("is_local"):
        out["region"] = r.get("region", "")
    if len(re.sub(r"\s+", " ", full_text.strip())) > len(snippet):
        out["truncated"] = True
    if r.get("url"):
        out["url"] = r["url"]
    return out


def _tag_search_text(r: dict[str, Any]) -> str:
    fields = r.get("fields") or {}
    parts = [
        str(r.get("tag_id", "")),
        str(r.get("unit_key") or ""),
        str(r.get("human_key") or ""),
        str(r.get("category", "")),
        *(str(v) for v in fields.values()),
        str(r.get("cite", "")),
        str(r.get("source", "")),
        str(r.get("region", "")),
    ]
    sc = str(r.get("source_cite") or "")
    if sc and sc != r.get("cite"):
        parts.append(sc)
    ac = str(r.get("agency_cite") or "")
    if ac and ac != r.get("cite"):
        parts.append(ac)
    return " ".join(parts)


def _unit_search_text(u: dict[str, Any]) -> str:
    return f"{u.get('unit_key', '')} {u.get('human_key', '')} {u.get('law_name', '')} {u.get('article', '')}({u.get('title', '')}) {u.get('text', '')}"


def _digest_search_text(d: dict[str, Any]) -> str:
    parts = [
        str(d.get("digest_id") or ""),
        str(d.get("source_key") or ""),
        str(d.get("kind") or ""),
        str(d.get("title") or ""),
        str(d.get("body") or ""),
        str(d.get("quote") or ""),
        str(d.get("agency_ref") or ""),
        " ".join(str(t) for t in (d.get("tags") or [])),
        " ".join(str(r) for r in (d.get("related") or [])),
    ]
    return " ".join(p for p in parts if p)


def _build_digest_tables(conn: sqlite3.Connection, digest_rows: list[dict[str, Any]]) -> int:
    """승격된 digest(reviewed/certified_g)만 규범층과 분리된 전용 테이블(digest_docs + digests_fts)에 구축한다."""
    cur = conn.cursor()
    cur.executescript("""
        DROP TABLE IF EXISTS digest_docs;
        DROP TABLE IF EXISTS digests_fts;

        CREATE TABLE digest_docs (
            rowid      INTEGER PRIMARY KEY,
            digest_id  TEXT NOT NULL UNIQUE,
            identity   TEXT NOT NULL DEFAULT '',
            source_key TEXT NOT NULL DEFAULT '',
            state      TEXT NOT NULL,
            layer      TEXT NOT NULL,
            kind       TEXT NOT NULL DEFAULT '',
            doc_json   TEXT NOT NULL
        );
        CREATE INDEX idx_digest_docs_id ON digest_docs(digest_id);
        CREATE INDEX idx_digest_docs_sk ON digest_docs(source_key);
        CREATE INDEX idx_digest_docs_layer ON digest_docs(layer);
        CREATE VIRTUAL TABLE digests_fts USING fts5(tokens, tokenize='unicode61');
    """)
    if not digest_rows:
        conn.commit()
        return 0
    doc_inserts = []
    fts_inserts = []
    for i, d in enumerate(digest_rows):
        doc_inserts.append((
            i,
            str(d.get("digest_id") or ""),
            str(d.get("identity") or ""),
            str(d.get("source_key") or ""),
            str(d.get("state") or ""),
            str(d.get("layer") or "normative"),
            str(d.get("kind") or ""),
            json.dumps(d, ensure_ascii=False),
        ))
        fts_inserts.append((i, fts_tokenize(_digest_search_text(d))))
    cur.executemany(
        "INSERT INTO digest_docs(rowid, digest_id, identity, source_key, state, layer, kind, doc_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        doc_inserts,
    )
    cur.executemany(
        "INSERT INTO digests_fts(rowid, tokens) VALUES (?, ?)",
        fts_inserts,
    )
    conn.commit()
    return len(doc_inserts)


class EvidenceRegistry:
    """세션별·질의별로 격리된 경량 근거 ID([eN]) 발급 장부."""

    def __init__(self, max_sessions: int = 128, max_queries_per_session: int = 32):
        self._lock = threading.Lock()
        self._max_sessions = max_sessions
        self._max_queries = max_queries_per_session
        self._sessions: OrderedDict[str, dict[str, Any]] = OrderedDict()

    def _get_session(self, session_id: str) -> dict[str, Any]:
        sid = session_id or "default"
        if sid in self._sessions:
            self._sessions.move_to_end(sid)
            return self._sessions[sid]
        sess = {
            "eid_seq": 0,
            "qid_seq": 0,
            "by_query": OrderedDict(),
            "all_issued": {},
        }
        self._sessions[sid] = sess
        while len(self._sessions) > self._max_sessions:
            self._sessions.popitem(last=False)
        return sess

    @staticmethod
    def _slim_evidence(res: dict[str, Any]) -> dict[str, Any]:
        """세션 장부 누적 메모리 상한을 위해 검증에 필요한 경량 메타만 저장한다(P1-1)."""
        slim = {
            k: res[k]
            for k in (
                "ref", "kind", "state", "certified", "tag_id", "identity",
                "category", "unit_key", "unit_sha", "source", "fields", "title", "human_key", "region",
                "non_binding", "non_normative", "source_role", "interp_layer",
                "batch", "tier",
            )
            if k in res
        }
        for tk in ("cite", "source_cite", "agency_cite", "text"):
            if res.get(tk):
                val = str(res[tk])
                slim[tk] = val[:16384] if len(val) > 16384 else val
        return slim

    def issue(self, results: list[dict[str, Any]], session_id: str = "default") -> tuple[str, dict[str, dict[str, Any]]]:
        """결과 목록에 세션 내 고유 [eN]을 부여하고 (query_id, issued_for_query) 반환."""
        with self._lock:
            sess = self._get_session(session_id)
            sess["qid_seq"] += 1
            qid = f"q{sess['qid_seq']}"
            issued: dict[str, dict[str, Any]] = {}
            slim_issued: dict[str, dict[str, Any]] = {}
            for res in results:
                sess["eid_seq"] += 1
                ref = f"e{sess['eid_seq']}"
                res["ref"] = ref
                issued[ref] = res
                slim_issued[ref] = self._slim_evidence(res)
            sess["by_query"][qid] = slim_issued
            sess["all_issued"].update(slim_issued)
            while len(sess["by_query"]) > self._max_queries:
                _, old_issued = sess["by_query"].popitem(last=False)
                for k in old_issued:
                    sess["all_issued"].pop(k, None)
            return qid, issued

    def revoke(self, refs: Iterable[str], session_id: str, query_id: str) -> None:
        """응답에 싣지 못한 근거 ID를 장부에서 지운다."""
        with self._lock:
            sess = self._sessions.get(session_id or "default")
            if sess:
                for ref in refs:
                    sess["by_query"].get(query_id, {}).pop(ref, None)
                    sess["all_issued"].pop(ref, None)

    def resolve(self, session_id: str = "default", query_id: str | None = None) -> dict[str, dict[str, Any]]:
        """세션 전체 또는 특정 query_id의 발급 근거 맵을 복사 반환한다."""
        with self._lock:
            sess = self._sessions.get(session_id or "default")
            if not sess:
                return {}
            src = sess["by_query"].get(query_id, {}) if query_id is not None else sess["all_issued"]
            return {k: dict(v) for k, v in src.items()}


def _readonly_sqlite_uri(db_file: Path) -> str:
    """크로스플랫폼(Windows 드라이브 경로 포함) 읽기 전용 SQLite URI를 생성한다(P1-11)."""
    return f"{db_file.resolve().as_uri()}?mode=ro"


def _is_interp_view_row(r: dict[str, Any]) -> bool:
    """행정청 해석층(EXPC/CGM/expc_holding*) 레코드가 규범층 view에 혼입되는지 판별한다."""
    if cg.is_official_interp_row(r):
        return True
    if cg.is_official_interp_key(r.get("unit_key")) or cg.is_official_interp_key(r.get("identity")):
        return True
    cat = str(r.get("category") or "").strip().lower()
    if cat.startswith("expc_holding"):
        return True
    return False


def _filter_active_view(raw_view: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        r for r in raw_view
        if r.get("state") not in EXCLUDED_STATES
        and not cg.is_non_binding_row(r)
        and not cg.is_non_binding_key(r.get("unit_key"))
        and not cg.is_non_binding_key(r.get("identity"))
        and not _is_interp_view_row(r)
    ]


def _build_fts_tables(
    conn: sqlite3.Connection,
    view_rows: list[dict[str, Any]],
    unit_rows: list[dict[str, Any]],
    *,
    all_raw_view: Iterable[dict[str, Any]] | None = None,
) -> None:
    """SQLite 내부에 view_docs, ledger_docs, tag_states 및 FTS5 테이블을 함께 구축해 런타임 3중 RAM 상주를 제거한다(P0-6.2, P1-10)."""
    cur = conn.cursor()
    cur.executescript("""
        DROP TABLE IF EXISTS tag_states;
        DROP TABLE IF EXISTS view_docs;
        DROP TABLE IF EXISTS ledger_docs;
        DROP TABLE IF EXISTS tags_fts;
        DROP TABLE IF EXISTS units_fts;

        CREATE TABLE view_docs (
            rowid      INTEGER PRIMARY KEY,
            tag_id     TEXT NOT NULL,
            identity   TEXT NOT NULL DEFAULT '',
            unit_key   TEXT NOT NULL DEFAULT '',
            state      TEXT NOT NULL DEFAULT '',
            doc_json   TEXT NOT NULL
        );
        CREATE INDEX idx_view_docs_ident ON view_docs(identity);
        CREATE INDEX idx_view_docs_tid ON view_docs(tag_id);
        CREATE INDEX idx_view_docs_uk ON view_docs(unit_key);

        CREATE TABLE tag_states (
            tag_id     TEXT NOT NULL,
            identity   TEXT NOT NULL DEFAULT '',
            state      TEXT NOT NULL
        );
        CREATE INDEX idx_tag_states_ident ON tag_states(identity);
        CREATE INDEX idx_tag_states_tid ON tag_states(tag_id);

        CREATE TABLE ledger_docs (
            rowid          INTEGER PRIMARY KEY,
            unit_key       TEXT NOT NULL,
            human_key      TEXT NOT NULL DEFAULT '',
            sha            TEXT NOT NULL DEFAULT '',
            searchable_fts INTEGER NOT NULL DEFAULT 1,
            doc_json       TEXT NOT NULL
        );
        CREATE INDEX idx_ledger_docs_uk ON ledger_docs(unit_key);
        CREATE INDEX idx_ledger_docs_hk ON ledger_docs(human_key);

        CREATE VIRTUAL TABLE tags_fts USING fts5(tokens, tokenize='unicode61');
        CREATE VIRTUAL TABLE units_fts USING fts5(tokens, tokenize='unicode61');
    """)
    if view_rows:
        cur.executemany(
            "INSERT INTO view_docs(rowid, tag_id, identity, unit_key, state, doc_json) VALUES (?, ?, ?, ?, ?, ?)",
            (
                (
                    i,
                    str(r.get("tag_id") or ""),
                    str(r.get("identity") or ""),
                    str(r.get("unit_key") or ""),
                    str(r.get("state") or ""),
                    json.dumps(r, ensure_ascii=False),
                )
                for i, r in enumerate(view_rows)
            ),
        )
        cur.executemany(
            "INSERT INTO tags_fts(rowid, tokens) VALUES (?, ?)",
            ((i, fts_tokenize(_tag_search_text(r))) for i, r in enumerate(view_rows)),
        )

    state_source = all_raw_view if all_raw_view is not None else view_rows
    cur.executemany(
        "INSERT INTO tag_states(tag_id, identity, state) VALUES (?, ?, ?)",
        (
            (str(r.get("tag_id") or ""), str(r.get("identity") or ""), str(r.get("state") or ""))
            for r in state_source
            if not cg.is_non_binding_row(r) and not _is_interp_view_row(r)
        ),
    )

    if unit_rows:
        # P1-10: 동일 조문에 분절된 하위 항·호·목이 존재하면 '조문전체' 중복 행은 ledger_docs에만 보존하고 units_fts 색인에서는 제외
        articles_with_subunits = {
            (str(u.get("doc") or ""), str(u.get("article") or ""))
            for u in unit_rows
            if u.get("unit") != "조문전체"
        }
        ledger_inserts = []
        fts_inserts = []
        for j, u in enumerate(unit_rows):
            is_dup_whole = (
                u.get("unit") == "조문전체"
                and (str(u.get("doc") or ""), str(u.get("article") or "")) in articles_with_subunits
            )
            searchable = 0 if is_dup_whole else 1
            ledger_inserts.append((
                j,
                str(u.get("unit_key") or ""),
                str(u.get("human_key") or ""),
                str(u.get("sha") or ""),
                searchable,
                json.dumps(u, ensure_ascii=False),
            ))
            if searchable:
                fts_inserts.append((j, fts_tokenize(_unit_search_text(u))))
        cur.executemany(
            "INSERT INTO ledger_docs(rowid, unit_key, human_key, sha, searchable_fts, doc_json) VALUES (?, ?, ?, ?, ?, ?)",
            ledger_inserts,
        )
        if fts_inserts:
            cur.executemany(
                "INSERT INTO units_fts(rowid, tokens) VALUES (?, ?)",
                fts_inserts,
            )
    conn.commit()


def _fast_file_digest(p: Path) -> str:
    """대용량 파일에서도 O(1)에 동작하는 앞·뒤 4KB SHA-256 다이제스트(동일 길이 덮어쓰기 감지, P2-4)."""
    h = hashlib.sha256()
    with open(p, "rb") as fh:
        head = fh.read(4096)
        h.update(head)
        end = fh.seek(0, os.SEEK_END)
        if end > 4096:
            fh.seek(max(4096, end - 4096))
            h.update(fh.read(4096))
    return h.hexdigest()[:16]


def _version_dir_source_sig(vdir: Path) -> str:
    parts: list[Any] = []
    for fn in ("view.jsonl", "ledger.jsonl", "certifications.jsonl", "inquiries.jsonl", "press.jsonl"):
        p = vdir / fn
        if p.exists():
            st = p.stat()
            parts.append((fn, st.st_size, _fast_file_digest(p)))
        else:
            parts.append((fn, None, None))
    dp = vdir / "digests.jsonl"
    if dp.exists():
        st = dp.stat()
        parts.append(("digests.jsonl", st.st_size, _fast_file_digest(dp)))
    ip = vdir / "interp.jsonl"
    if ip.exists():
        st = ip.stat()
        parts.append(("interp.jsonl", st.st_size, _fast_file_digest(ip)))
    return json.dumps(parts, ensure_ascii=False)


def prebuild_version_index(version_dir: str | Path, *, digest_store: str | Path | None = None) -> Path:
    """승격(promote) 시 버전 디렉토리 내 디스크 SQLite(index.db)를 원자적으로 사전 빌드한다."""
    vdir = Path(version_dir)
    vp = vdir / "view.jsonl"
    lp = vdir / "ledger.jsonl"
    cp = vdir / "certifications.jsonl"
    pp = vdir / "inquiries.jsonl"
    prp = vdir / "press.jsonl"
    ip = vdir / "interp.jsonl"
    dp = Path(digest_store) if digest_store else (vdir / "digests.jsonl")

    raw_view = cg.load_jsonl(vp)
    active_view = _filter_active_view(raw_view)
    ledger = cg.EvidenceLedger(cg.iter_jsonl(lp), build_gram_index=False)

    promoted_digests: list[dict[str, Any]] = []
    if dp.exists():
        promoted_digests = _get_digest_loop().load_promoted_digests(
            dp, ledger=ledger, verify_ledger_presence=True, certifications=cp,
            interp_rows=cg.iter_jsonl(ip) if ip.exists() else (),
        )

    press_records: list[dict[str, Any]] = []
    if prp.exists() or ledger.context_only_rows:
        _pi = _get_press_ingest()
        press_records = _pi.load_press_source(press_jsonl=prp if prp.exists() else None)
        seen_press = {r["unit_key"] for r in press_records}
        for ctx_row in ledger.context_only_rows:
            rec = _pi.normalize_press_record(ctx_row)
            if rec and rec["unit_key"] not in seen_press:
                seen_press.add(rec["unit_key"])
                press_records.append(rec)

    interp_records: list[dict[str, Any]] = []
    if ip.exists():
        interp_records = cg.load_jsonl(ip)

    g = graph.KnowledgeGraph.build(
        view_rows=raw_view,
        ledger_rows=ledger.rows,
        cert_rows=cg.load_jsonl(cp, allow_missing=True, recover_corrupt=True) if cp.exists() else [],
        inquiry_rows=cg.load_jsonl(pp, allow_missing=True) if pp.exists() else [],
        press_rows=press_records,
        include_press_stubs=False,
        expc_rows=interp_records if interp_records else None,
        include_unmatched_expc=bool(interp_records),
        run_louvain=True,
    )

    out_db = vdir / "index.db"
    tmp_db = vdir / f".index.db.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        conn = sqlite3.connect(str(tmp_db))
        try:
            _build_fts_tables(conn, active_view, ledger.rows, all_raw_view=raw_view)
            digest_cnt = _build_digest_tables(conn, promoted_digests)
            g.save_sqlite(conn)
            press_cnt = 0
            if press_records:
                press_cnt = _get_press_ingest().save_press_sqlite(
                    conn,
                    press_records,
                    matched_by_unit=g.press_matched_targets,
                )
            interp_cnt = 0
            interp_holding_cnt = 0
            if interp_records:
                interp_saved = _get_expc_ingest().save_expc_sqlite(conn, interp_records)
                interp_cnt = int(interp_saved["docs"])
                interp_holding_cnt = int(interp_saved["holdings"])
            conn.executescript("""
                DROP TABLE IF EXISTS index_meta;
                CREATE TABLE index_meta (k TEXT PRIMARY KEY, v TEXT NOT NULL);
            """)
            meta_items = [
                ("schema_version", "3.1"),
                ("source_sig", _version_dir_source_sig(vdir)),
                ("press_count", str(press_cnt)),
                ("digest_count", str(digest_cnt)),
                ("view_count", str(len(active_view))),
                ("ledger_count", str(len(ledger.rows))),
            ]
            if interp_cnt > 0:
                meta_items.append(("interp_count", str(interp_cnt)))
                meta_items.append(("interp_holding_count", str(interp_holding_cnt)))
            conn.executemany("INSERT INTO index_meta (k, v) VALUES (?, ?)", meta_items)
            conn.commit()
        finally:
            conn.close()
        os.replace(tmp_db, out_db)
    finally:
        if tmp_db.exists():
            try:
                tmp_db.unlink()
            except OSError:
                pass
    return out_db


class _SQLiteDocSequence:
    """view_docs / ledger_docs 테이블을 전량 RAM 적재 없이 필요한 행만 지연 조회하는 시퀀스 프록시(P0-6.2)."""

    def __init__(self, conn: sqlite3.Connection, table: str, lock: threading.RLock, count: int | None = None):
        self._conn = conn
        self._table = table
        self._lock = lock
        if count is None:
            with self._lock:
                row = self._conn.execute(f"SELECT COUNT(*) FROM {self._table}").fetchone()
                self._count = int(row[0]) if row else 0
        else:
            self._count = int(count)

    def __len__(self) -> int:
        return self._count

    def __getitem__(self, idx: int) -> dict[str, Any]:
        if idx < 0:
            idx += self._count
        if idx < 0 or idx >= self._count:
            raise IndexError(idx)
        with self._lock:
            row = self._conn.execute(
                f"SELECT doc_json FROM {self._table} WHERE rowid = ?",
                (idx,),
            ).fetchone()
        if not row:
            raise IndexError(idx)
        return json.loads(row[0])

    def __iter__(self) -> Iterator[dict[str, Any]]:
        batch_size = 512
        offset = 0
        while offset < self._count:
            with self._lock:
                rows = self._conn.execute(
                    f"SELECT doc_json FROM {self._table} ORDER BY rowid ASC LIMIT ? OFFSET ?",
                    (batch_size, offset),
                ).fetchall()
            if not rows:
                break
            for (djson,) in rows:
                yield json.loads(djson)
            offset += len(rows)

    def fetch_many(self, rowids: Iterable[int]) -> dict[int, dict[str, Any]]:
        ids = sorted({int(x) for x in rowids})
        if not ids:
            return {}
        out: dict[int, dict[str, Any]] = {}
        with self._lock:
            for start in range(0, len(ids), 400):
                chunk = ids[start:start + 400]
                ph = ", ".join("?" for _ in chunk)
                for rid, djson in self._conn.execute(
                    f"SELECT rowid, doc_json FROM {self._table} WHERE rowid IN ({ph})",
                    chunk,
                ):
                    out[int(rid)] = json.loads(djson)
        return out


class _SQLiteKeyLookup:
    """ledger.by_key / ledger.by_human_key 호환 지연 SQLite 매핑."""

    def __init__(self, conn: sqlite3.Connection, col: str, lock: threading.RLock):
        self._conn = conn
        self._col = col
        self._lock = lock

    def get(self, key: Any, default: Any = None) -> Any:
        if not isinstance(key, str) or not key:
            return default
        with self._lock:
            row = self._conn.execute(
                f"SELECT doc_json FROM ledger_docs WHERE {self._col} = ? ORDER BY rowid ASC LIMIT 1",
                (key,),
            ).fetchone()
        return json.loads(row[0]) if row else default

    def __contains__(self, key: Any) -> bool:
        return self.get(key) is not None

    def __getitem__(self, key: str) -> dict[str, Any]:
        val = self.get(key)
        if val is None:
            raise KeyError(key)
        return val


class _SQLiteLedgerProxy:
    """EvidenceLedger 호환 0-RAM SQLite 프록시."""

    def __init__(self, conn: sqlite3.Connection, lock: threading.RLock, count: int | None = None):
        self.rows = _SQLiteDocSequence(conn, "ledger_docs", lock, count=count)
        self.by_key = _SQLiteKeyLookup(conn, "unit_key", lock)
        self.by_human_key = _SQLiteKeyLookup(conn, "human_key", lock)
        self._gram_index_built: bool = False
        self._gram_index: dict[str, list[int]] = {}


class _IndexSnapshot:
    """버전 핫리로드 시 요청 도중 교차 오염·DB 조기 종료를 막는 참조 카운팅 불변 스냅샷(P0-7.2)."""

    def __init__(
        self,
        *,
        version: str | None,
        sig: tuple[Any, ...],
        conn: sqlite3.Connection,
        conn_lock: threading.RLock,
        view: _SQLiteDocSequence,
        ledger: _SQLiteLedgerProxy,
        graph_backend: Any,
        press_count: int,
        digest_count: int = 0,
        interp_count: int = 0,
    ):
        self.version = version
        self.sig = sig
        self.conn = conn
        self.conn_lock = conn_lock
        self.view = view
        self.ledger = ledger
        self.graph = graph_backend
        self.press_count = press_count
        self.digest_count = digest_count
        self.interp_count = interp_count
        self._ref_lock = threading.Lock()
        self._refs = 1
        self._retired = False

    def acquire(self) -> "_IndexSnapshot | None":
        with self._ref_lock:
            if self._retired and self._refs <= 0:
                return None
            self._refs += 1
            return self

    def release(self) -> None:
        should_close = False
        with self._ref_lock:
            self._refs -= 1
            if self._retired and self._refs <= 0:
                should_close = True
        if should_close:
            try:
                self.conn.close()
            except sqlite3.Error:
                pass

    def retire(self) -> None:
        should_close = False
        with self._ref_lock:
            self._retired = True
            self._refs -= 1
            if self._refs <= 0:
                should_close = True
        if should_close:
            try:
                self.conn.close()
            except sqlite3.Error:
                pass


def estimate_tokens(text: str) -> int:
    """저용량 모델(Solar 등)용 보수적·단조 증가 토큰 수 추정기(표준 라이브러리 전용)."""
    if not text:
        return 0
    cjk = 0
    other = 0
    for ch in text:
        cp = ord(ch)
        if (
            0xAC00 <= cp <= 0xD7A3
            or 0x3131 <= cp <= 0x318E
            or 0x4E00 <= cp <= 0x9FFF
        ):
            cjk += 1
        elif not ch.isspace():
            other += 1
    if cjk == 0 and other == 0:
        return 0
    return max(1, math.ceil(cjk * 0.95 + other * 0.35))


def estimate_json_tokens(obj: Any) -> int:
    """JSON 직렬화 기준 보수적 토큰 수를 추정한다."""
    if not obj:
        return 0
    return estimate_tokens(json.dumps(obj, ensure_ascii=False, separators=(",", ":")))


def _norm_locality_token(tok: str) -> str:
    t = (tok or "").strip()
    if len(t) >= 3 and t[-1] in ("시", "군", "구"):
        return t[:-1]
    return t


def _parse_region(text: str) -> tuple[str | None, set[str]]:
    """한국 행정구역 문자열을 (광역 시·도 정규명, 기초 시·군·구 정규 토큰 집합)으로 분해한다.

    통합특별시 표기는 함께 적힌 기초지자체에 따라 광주광역시·전라남도로 풀고, 기초가 없으면 통합 표기 그대로 둔다.
    """
    province, localities = _split_region_tokens(text)
    if province == _JEONNAM_GWANGJU_MERGED_LABEL:
        for old in _MERGED_OLD_PROVINCES:
            if localities & _METRO_BASIC_LOCALITIES[old]:
                return old, localities
    return province, localities


def _split_region_tokens(text: str) -> tuple[str | None, set[str]]:
    raw = re.sub(r"[,/|()\[\]·ㆍ]+", " ", (text or "").strip())
    if not raw:
        return None, set()
    words = [w for w in raw.split() if w]
    province: str | None = None
    localities: set[str] = set()
    for w in words[:8]:
        # '경기도 광주시'처럼 이미 광역 시·도가 잡힌 뒤 나오는 '광주시'는 기초지자체로 처리
        if province is None and w in _PROVINCE_CANON:
            province = _PROVINCE_CANON[w]
            continue
        if w in _PROVINCE_CANON and _PROVINCE_CANON[w] == province:
            continue
        # '경북태백시', '서울수원시', '강원도태백시'처럼 광역+기초가 공백 없이 붙은 표기 분리
        pm_attached = _PROV_PREFIX_SHORT_RE.match(w)
        if pm_attached and pm_attached.group(1) in _PROVINCE_CANON:
            rest_att = w[pm_attached.end():]
            if rest_att:
                rest_norm = _norm_locality_token(rest_att)
                if rest_norm in _ALL_KNOWN_LOCALITIES or (
                    len(rest_att) >= 3
                    and rest_att.endswith(("시", "군", "구"))
                    and _LOCAL_ADMIN_TOKEN_RE.fullmatch(rest_att)
                    and pm_attached.group(1).endswith(("도", "특별시", "광역시", "자치시", "자치도"))
                ):
                    cand_prov = _PROVINCE_CANON[pm_attached.group(1)]
                    if province is None:
                        province = cand_prov
                    localities.add(rest_norm)
                    continue
        # A town or neighbourhood after its municipality only narrows the address; it is not a jurisdiction of its own
        if localities and len(w) >= 3 and re.fullmatch(r"[가-힣]+[읍면동리]", w) and w not in _ALL_KNOWN_LOCALITIES:
            continue
        # '충청남도천안시'처럼 붙어 쓴 경우 내부 행정구역 토큰 추출
        sub_tokens = _LOCAL_ADMIN_TOKEN_RE.findall(w)
        if sub_tokens:
            for st in sub_tokens:
                if province is None and st in _PROVINCE_CANON:
                    province = _PROVINCE_CANON[st]
                elif st in _PROVINCE_CANON and _PROVINCE_CANON[st] == province:
                    continue
                elif not st.endswith(("도", "특별시", "광역시", "자치시", "자치도")):
                    localities.add(_norm_locality_token(st))
            continue
        # 광역·행정기관 접미사 없는 단독 지역명 입력(예: '천안', '옥천', '태백')
        if len(w) >= 2 and re.fullmatch(r"[가-힣]{2,10}", w) and not w.endswith(("조례", "규칙", "지원", "사업", "정책과", "국", "과", "부", "청")):
            localities.add(_norm_locality_token(w))
    return province, localities


def _extract_gov24_org(doc: dict[str, Any], ledger_doc: dict[str, Any] | None = None, text: str = "") -> str:
    """정부24 항목에서 [소관기관명]을 일관되게 추출한다."""
    if ledger_doc:
        org = str(ledger_doc.get("org") or "").strip()
        if org:
            return org
    fields = doc.get("fields") or {}
    if isinstance(fields, dict):
        for fk in ("org", "agency_name"):
            v = str(fields.get(fk) or "").strip()
            if v:
                return v
    src_text = text or str((ledger_doc or {}).get("text") or "")
    if src_text:
        m = _SOGWAN_ORG_RE.search(src_text)
        if m:
            return m.group(1).strip()
    return ""


def _extract_gov24_region(org: str, text: str = "") -> str:
    """지자체/지방공기업 정부24 소관기관명·자치법규 섹션에서 관할 지역을 정밀 추출한다."""
    prov: str | None = None
    locs: list[str] = []

    raw_org = _LOCAL_ORG_HEAD_STRIP_RE.sub("", (org or "").strip())
    # 1) '교육청' 처리
    if raw_org.endswith("교육청"):
        base_edu = raw_org[: -len("교육청")].strip()
        pm = _PROV_PREFIX_SHORT_RE.match(base_edu)
        if pm and pm.group(1) in _PROVINCE_CANON:
            return _PROVINCE_CANON[pm.group(1)]

    # 2) 공백 구분 행정구역 표기 우선 (예: '서울특별시 중랑구', '충청남도 천안시', '전북특별자치도 무주군')
    if " " in raw_org and not _LOCAL_ORG_SUFFIX_RE.search(raw_org):
        p_parsed, l_parsed = _parse_region(raw_org)
        if p_parsed or l_parsed:
            admin_toks = _LOCAL_ADMIN_TOKEN_RE.findall(" ".join(raw_org.split()[:3]))
            if admin_toks:
                return " ".join(dict.fromkeys(admin_toks[:3]))
            if p_parsed:
                return p_parsed

    # 3) 지방공기업·출자출연기관 복합명 분해 (예: '중랑구시설관리공단', '시흥도시공사', '전남신용보증재단')
    suf_m = _LOCAL_ORG_SUFFIX_RE.search(raw_org)
    if suf_m:
        prefix = raw_org[: suf_m.start()].strip()
        # '강원특별자치도삼척의료원' 등 붙어쓴 광역+기초 표기
        if prefix:
            pm = _PROV_PREFIX_SHORT_RE.match(prefix)
            if pm and pm.group(1) in _PROVINCE_CANON:
                prov_raw = pm.group(1)
                prov = _PROVINCE_CANON[prov_raw]
                rest = prefix[pm.end():].strip()
                if rest:
                    rest_stem = _G24_LOC_STEM_RE.match(rest)
                    if rest_stem and len(rest_stem.group(1)) >= 2:
                        locs.append(rest_stem.group(1))
                    elif re.fullmatch(r"[가-힣]{2,6}(?:시|군|구)?", rest) and rest not in ("공공", "시설", "도시", "문화", "복지", "경제", "환경"):
                        locs.append(rest)
                    if prov_raw == _JEONNAM_GWANGJU_MERGED_LABEL and locs:
                        prov = _JEONNAM_GWANGJU_MERGED_LABEL
            elif _METRO_GWANGJU_ORG_RE.match(raw_org):
                prov = "광주광역시"
            else:
                # '광진구', '시흥시', '안산인재육성' → '광진구', '시흥', '안산'
                m_loc_full = re.match(r"^([가-힣]{2,6}(?:시|군|구))(?:민|청년|청소년|여성|인재|미래|평생|공공|시민|구민|군민)?", prefix)
                if m_loc_full:
                    locs.append(m_loc_full.group(1))
                else:
                    m_stem = _G24_LOC_STEM_RE.match(prefix)
                    cand = m_stem.group(1) if m_stem else prefix
                    cand = re.sub(r"(?:시민|구민|군민|도민)$", "", cand)
                    if (
                        2 <= len(cand) <= 6
                        and re.fullmatch(r"[가-힣]+", cand)
                        and cand not in ("한국", "대한", "국립", "중앙", "녹색", "전통", "공공", "시설", "도시", "문화", "복지", "경제", "환경")
                    ):
                        locs.append(cand)
        # '광주도시관리공사' 등은 접두어만으로 광역 '광주광역시' 단정 금지, [자치법규]에 명시적 광역 시·도명이 있을 때만 보강
        if not prov and text:
            jm = _JACHIBUPGYU_SEC_RE.search(text)
            if jm:
                j_head = jm.group(1).split("||", 1)[0].strip()
                j_first = j_head.split()[0] if j_head else ""
                if j_first in _PROVINCE_CANON and j_first != "광주시":
                    prov = _PROVINCE_CANON[j_first]
                if not locs:
                    j_toks = [t for t in j_head.split()[:3] if re.fullmatch(r"[가-힣]{2,6}(?:시|군|구)", t) and t not in _PROVINCE_CANON]
                    if j_toks:
                        locs.append(j_toks[0])
        parts = ([prov] if prov else []) + list(dict.fromkeys(locs))
        if parts:
            return " ".join(parts)

    # 4) 일반 행정구역 토큰 폴백 (공백 기반 토큰 우선, 비정상 절단 방지)
    if raw_org:
        toks = [t for t in raw_org.split()[:3] if _G24_LOCAL_UNIT_SUFFIX_RE.search(t) or t in _PROVINCE_CANON]
        if toks:
            out_toks = [_PROVINCE_CANON.get(t, t) for t in toks]
            return " ".join(dict.fromkeys(out_toks[:3]))
    if text:
        jm = _JACHIBUPGYU_SEC_RE.search(text)
        if jm:
            j_prov, j_locs = _parse_region(jm.group(1).split("||", 1)[0])
            if j_prov:
                return " ".join([j_prov] + sorted(j_locs)[:1])
    return ""


def classify_gov24_scope(doc_id: str, org: str, text: str = "") -> tuple[str, str]:
    """정부24 서비스의 관할 범위('national' | 'local')와 지역 문자열을 결정론적으로 판정한다.

    불변식: 중앙부처·전국 공공기관만 'national'로 두고, 지자체·교육청·지방공기업·미분류 기관은 fail-closed 'local' 처리한다.
    """
    code = str(doc_id or "").strip()
    if code.upper().startswith("G24:"):
        code = code[4:]
    code = code.split("/", 1)[0]
    org_clean = _LOCAL_ORG_HEAD_STRIP_RE.sub("", (org or "").strip())
    if not org_clean and text:
        m = _SOGWAN_ORG_RE.search(text)
        if m:
            org_clean = _LOCAL_ORG_HEAD_STRIP_RE.sub("", m.group(1).strip())
    raw_org = (org or "").strip() or org_clean

    # 1) 명시적 전국 공공기관 예외
    if org_clean in _NATIONAL_ORG_EXCEPTIONS or raw_org in _NATIONAL_ORG_EXCEPTIONS:
        return "national", ""

    # 2) 중앙부처·처·청·위원회 (교육청 및 지자체 소속 제외)
    if (
        org_clean
        and _CENTRAL_AGENCY_RE.match(org_clean)
        and not org_clean.endswith("교육청")
        and not _PROVINCE_LEAD_ONLY_RE.match(org_clean)
        and not code.startswith("O")
    ):
        return "national", ""

    # 3) 지방 출자·출연·공기업('O' 접두어, 지방 교육청, 지방 공기업 접미어)
    if code.startswith("O") or org_clean.endswith("교육청") or _LOCAL_ORG_SUFFIX_RE.search(org_clean):
        return "local", _extract_gov24_region(raw_org, text)

    # 4) 전국 공공기관 'B' 접두어 (지방 접미어 부재 확인 후 전국 처리)
    if code.startswith("B"):
        return "national", ""

    # 5) 광역·기초 지자체 본청 표기
    p_org, l_org = _parse_region(org_clean)
    if p_org or (l_org and any(_G24_LOCAL_UNIT_SUFFIX_RE.search(t) for t in org_clean.split())):
        return "local", _extract_gov24_region(raw_org, text)

    # 6) 기타 중앙 공공기관(예: 한국주택금융공사 등, 광역/기초·지방공기업 표지 부재)
    if org_clean and (
        org_clean.startswith(("한국", "대한", "국민", "국립", "중앙", "근로복지", "중소벤처", "소상공인", "신용보증기금", "신용회복", "서민금융", "창업진흥", "사립학교", "북한이탈", "건설근로자", "학교법인", "한전", "공영홈쇼핑"))
        and not code.startswith("O")
    ):
        return "national", ""

    # 7) Fail-closed: 불확실한 G24 항목은 local로 격리
    return "local", _extract_gov24_region(raw_org, text)


_USER_REGION_TAIL = r"(?:$|청|의회|립|보건소|교육|시설관리공단|도시공사)"


def _is_user_material(unit_key: Any) -> bool:
    """법령·행정규칙·정부24·복지로·자치법규가 아니라 사용자가 직접 넣은 자료(GUIDE: 등)의 단위 키인지 판정한다."""
    uk = str(unit_key or "").strip().upper()
    if ":" not in uk:
        # A row ingested without a source prefix is keyed by its title (가상구지침/제1조); statute titles stay official
        title, slash, _ = uk.partition("/")
        return bool(slash) and not title.endswith(("법", "법률", "령", "규칙", "조례"))
    return not uk.startswith((*NATIONAL_UNIT_KEY_PREFIXES, *LOCAL_UNIT_KEY_PREFIXES, "BOKJI:", "G24:"))


def _user_material_region(doc: dict[str, Any], ledger_doc: dict[str, Any] | None = None) -> str:
    """사용자가 넣은 자료의 소관 기관·자료명에 적힌 실제 시·도, 시·군·구. 없으면 빈 문자열(전국 자료)."""
    return _read_user_region(doc, ledger_doc)[0]


def _read_user_region(doc: dict[str, Any], ledger_doc: dict[str, Any] | None = None) -> tuple[str, str]:
    """(지역, 지역인지 알 수 없는 낱말)을 돌려준다.

    자료명에서는 정식 시·도 이름, 시·군·구가 이어지는 약칭, '부산'처럼 지역으로만 쓰는 약칭을 지역으로 본다.
    '경기·전남'처럼 일반 낱말일 수 있는 약칭만 있으면 숨기지 않고 확인할 낱말로 돌려준다. 중앙행정기관 자료는 정식 이름만 인정한다.
    """
    fields = doc.get("fields") if isinstance(doc.get("fields"), dict) else {}
    led = ledger_doc or {}
    orgs = [str(v).strip() for v in (led.get("org"), fields.get("org"), fields.get("agency_name")) if str(v or "").strip()]
    central = any(
        o in _NATIONAL_ORG_EXCEPTIONS
        or (_CENTRAL_AGENCY_RE.match(o) and not o.endswith("교육청") and not _PROVINCE_LEAD_ONLY_RE.match(o) and not _user_locality(o))
        for o in orgs
    )
    province, locality, unsure = "", "", ""
    for text, is_org in [(o, True) for o in orgs] + [(str(led.get("law_name") or doc.get("source") or ""), False)]:
        words = re.findall(r"[가-힣]+", text)
        for w, following in zip(words, [*words[1:], ""]):
            full = next(_full_provinces(w), None)
            if full and full.start() == 0:
                province, w = province or _PROVINCE_CANON[full.group(0)], w[full.end():]
            elif w in _PROVINCE_SHORT_NAMES:
                if _user_locality(following) or is_org or (w not in _AMBIGUOUS_PROVINCE_NAMES and not central):
                    province = province or _PROVINCE_CANON[w]
                elif not central:
                    unsure = unsure or w
                continue
            found = _user_locality(w)
            # '서구 문화 교류'의 서구처럼 시·도 없이 겹치는 이름은 중앙행정기관 자료에서 지역으로 보지 않는다
            if found and not locality and (province or not central or not _is_ambiguous_region(found)):
                locality = found
    region = f"{province} {locality}".strip()
    return region, "" if region else unsure


def _full_provinces(text: str) -> Iterator[re.Match[str]]:
    """글에서 정식 시·도 이름을 찾는다. '경기도구·경기도중'처럼 다른 낱말의 일부이면 뺀다."""
    for m in _FULL_PROVINCE_RE.finditer(text):
        rest = re.match(r"[가-힣]*", text[m.end():])
        if m.group(0) == "경기도" and rest and re.match(r"구|중(?!앙)|록", rest.group(0)) and not _user_locality(rest.group(0)):
            continue
        yield m


def _user_locality(word: str) -> str:
    m = re.match(r"([가-힣]{1,5}?[시군구])" + _USER_REGION_TAIL, word or "")
    return m.group(1) if m and _norm_locality_token(m.group(1)) in _ALL_KNOWN_LOCALITIES else ""


def is_local_item(
    doc: dict[str, Any],
    ledger_doc: dict[str, Any] | None = None,
    batch_name: str = "",
) -> bool:
    """조례·지자체(지방정부) 항목 여부를 판별한다(지역 격리 불변식 판정기)."""
    if doc.get("scope") == "local" or doc.get("local") is True:
        return True
    uk = str(doc.get("unit_key") or (ledger_doc or {}).get("unit_key") or "").strip().upper()
    if uk.startswith(LOCAL_UNIT_KEY_PREFIXES):
        return True
    if batch_name in LOCAL_ONLY_BATCHES:
        return True
    if doc.get("scope") == "national":
        return False
    if _is_user_material(uk) and _user_material_region(doc, ledger_doc):
        return True
    if uk.startswith(NATIONAL_UNIT_KEY_PREFIXES):
        return False
    if uk.startswith("G24:"):
        text = str((ledger_doc or {}).get("text") or "")
        org = _extract_gov24_org(doc, ledger_doc, text)
        scope, _ = classify_gov24_scope(uk, org, text)
        return scope == "local"
    law_level = str((ledger_doc or {}).get("law_level") or doc.get("law_level") or "")
    if any(kw in law_level for kw in LOCAL_LAW_LEVEL_KEYWORDS):
        return True
    fields = doc.get("fields") or {}
    if isinstance(fields, dict) and str(fields.get("region") or "").strip() not in ("", "전국"):
        return True
    law_name = str((ledger_doc or {}).get("law_name") or doc.get("source") or "")
    if _ORDIN_TITLE_RE.search(law_name) and "법률" not in law_name:
        return True
    return False


_OLD_PROVINCE_HEAD_RE = re.compile(r"^(?:\([^()]*\)\s*)?(?:(광주)|(전라남도|전남(?!광주)))")


def extract_item_region(
    doc: dict[str, Any],
    ledger_doc: dict[str, Any] | None = None,
) -> str:
    """조례·지자체 항목에서 관할 지역(광역·기초지자체명)을 추출한다.

    통합특별시 본청 항목은 이름이 옛 시·도로 시작하면(전라남도 …, 광주 …) 그 시·도의 자료로 본다.
    """
    region = _extract_item_region_raw(doc, ledger_doc)
    if _JEONNAM_GWANGJU_MERGED_LABEL in region and _parse_region(region) == (_JEONNAM_GWANGJU_MERGED_LABEL, set()):
        m = _OLD_PROVINCE_HEAD_RE.match(str((ledger_doc or {}).get("law_name") or doc.get("source") or "").strip())
        if m:
            return "광주광역시" if m.group(1) else "전라남도"
    return region


def _extract_item_region_raw(
    doc: dict[str, Any],
    ledger_doc: dict[str, Any] | None = None,
) -> str:
    direct = str(doc.get("region") or "").strip()
    if direct:
        return direct
    uk = str(doc.get("unit_key") or (ledger_doc or {}).get("unit_key") or "").strip().upper()
    if _is_user_material(uk) and (own := _user_material_region(doc, ledger_doc)):
        return own
    if uk.startswith("G24:"):
        text = str((ledger_doc or {}).get("text") or "")
        org = _extract_gov24_org(doc, ledger_doc, text)
        g_reg = _extract_gov24_region(org, text)
        if g_reg:
            return g_reg
    parts: list[str] = []
    fields = doc.get("fields") or {}
    if isinstance(fields, dict):
        for fk in ("region", "agency_name", "org"):
            v = str(fields.get(fk) or "").strip()
            if v and v not in parts:
                parts.append(v)
    if ledger_doc:
        org = str(ledger_doc.get("org") or "").strip()
        if org and org not in parts:
            parts.append(org)
        m = _SOGWAN_ORG_RE.search(str(ledger_doc.get("text") or ""))
        if m:
            sogwan = m.group(1).strip()
            if sogwan and sogwan not in parts:
                parts.append(sogwan)
        lname = str(ledger_doc.get("law_name") or "").strip()
        if lname:
            head_span = " ".join(lname.split()[:4])
            head_tokens = _REGION_DISPLAY_TOKEN_RE.findall(head_span) or _LOCAL_ADMIN_TOKEN_RE.findall(head_span)
            if head_tokens:
                head = " ".join(head_tokens[:2])
                if head not in parts:
                    parts.append(head)
    if not parts:
        src = str(doc.get("source") or "").strip()
        head_span = " ".join(src.split()[:4])
        head_tokens = _REGION_DISPLAY_TOKEN_RE.findall(head_span) or _LOCAL_ADMIN_TOKEN_RE.findall(head_span)
        if head_tokens:
            parts.append(" ".join(head_tokens[:2]))
    # ledger.org에 유효한 관할 지자체 표기가 있으면 조례명 오절단('기반시설'→'기반시' 등)보다 우선한다.
    if ledger_doc:
        org_direct = str(ledger_doc.get("org") or "").strip()
        if org_direct:
            o_prov, o_locs = _parse_region(org_direct)
            if o_prov or o_locs:
                admin_toks = _REGION_DISPLAY_TOKEN_RE.findall(org_direct) or _LOCAL_ADMIN_TOKEN_RE.findall(org_direct)
                if admin_toks:
                    return " ".join(dict.fromkeys(admin_toks[:3]))
                return org_direct[:48]
    # 가장 구체적인 지역 표기를 앞세워 간결하게 반환
    if not parts:
        return ""
    best = parts[0]
    for p in parts[1:]:
        p_prov, p_locs = _parse_region(p)
        b_prov, b_locs = _parse_region(best)
        if (bool(p_prov) + len(p_locs)) > (bool(b_prov) + len(b_locs)):
            best = p
    # 부서명 등 꼬리 제거: 광역/기초 행정토큰만 깔끔하게 추림('전통시장'→'전통시' 오절단 방지)
    admin_toks = _REGION_DISPLAY_TOKEN_RE.findall(best) or _LOCAL_ADMIN_TOKEN_RE.findall(best)
    if admin_toks:
        return " ".join(dict.fromkeys(admin_toks[:3]))
    return best[:48]


# 전국에 둘 이상 존재하는 기초지자체 정규 토큰(_norm_locality_token 기준).
HOMONYM_LOCALITIES: frozenset[str] = frozenset({"중구", "동구", "서구", "남구", "북구", "강서", "고성", "광주"})


def _allowed_localities_for_region(province: str) -> frozenset[str]:
    """광역자치단체 산하 허용 기초자치단체 집합을 반환한다."""
    if province == _JEONNAM_GWANGJU_MERGED_LABEL:
        return _JEONNAM_GWANGJU_LOCALITIES
    return _METRO_BASIC_LOCALITIES.get(province, frozenset())


def _has_known_metro_basic_mismatch(region_text: str | None) -> bool:
    """광역과 알려진 기초(시·군·구·행정구)가 함께 지정됐으나 공식 소속이 불일치하면 True."""
    raw = str(region_text or "").strip()
    if not raw:
        return False
    prov, locs = _parse_region(raw)
    if not prov or not locs:
        return False
    allowed = _allowed_localities_for_region(prov)
    admin_ok: set[str] = set()
    for loc in locs:
        if loc in allowed and loc in _NON_AUTONOMOUS_DISTRICTS:
            admin_ok.update(_NON_AUTONOMOUS_DISTRICTS[loc])
    for loc in locs:
        if loc in allowed or loc in admin_ok:
            continue
        if loc in _ALL_KNOWN_LOCALITIES:
            return True
    return False


def is_valid_region_combo(region_text: str | None) -> bool:
    """--region 입력의 광역+기초 행정구역 조합 유효성을 엄격히 검증한다(불일치·미존재 시 fail-closed)."""
    raw = str(region_text or "").strip()
    if not raw:
        return False
    prov, locs = _parse_region(raw)
    if not prov and not locs:
        return False
    if prov and locs:
        allowed = _allowed_localities_for_region(prov)
        admin_ok: set[str] = set()
        for loc in locs:
            if loc in allowed and loc in _NON_AUTONOMOUS_DISTRICTS:
                admin_ok.update(_NON_AUTONOMOUS_DISTRICTS[loc])
        for loc in locs:
            if loc in allowed or loc in admin_ok:
                continue
            return False
    return True


def _query_has_invalid_region_pair(query: str | None) -> bool:
    """질의 본문에 인접·결합된 '<광역> <기초시/군/구>' 표기의 공식 소속 불일치를 탐지한다."""
    text = str(query or "").strip()
    if not text:
        return False
    for clause in _QUERY_CLAUSE_SPLIT_RE.split(text):
        toks = [t for t in clause.split() if t]
        for i, tok in enumerate(toks):
            # 1) 공백 없는 결합 표기(예: '경북태백시', '서울수원시', '강원도태백시의')
            tok_m = _QUERY_ADMIN_WITH_PARTICLE_RE.match(tok)
            if tok_m:
                base_tok = tok_m.group(1)
                if base_tok not in _PROVINCE_CANON:
                    pm = _PROV_PREFIX_SHORT_RE.match(base_tok)
                    if pm and pm.group(1) in _PROVINCE_CANON:
                        rest = base_tok[pm.end():]
                        if rest.endswith(("시", "군", "구")):
                            rest_norm = _norm_locality_token(rest)
                            prov = _PROVINCE_CANON[pm.group(1)]
                            allowed = _allowed_localities_for_region(prov)
                            if rest_norm in _ALL_KNOWN_LOCALITIES and rest_norm not in allowed:
                                return True
            # 2) 공백 구분 인접 표기(예: '경북 태백시', '서울 수원시', '경기도 수원시 분당구')
            if tok not in _PROVINCE_CANON:
                continue
            prov = _PROVINCE_CANON[tok]
            allowed = _allowed_localities_for_region(prov)
            admin_ok: set[str] = set()
            j = i + 1
            while j < len(toks):
                m_next = _QUERY_ADMIN_WITH_PARTICLE_RE.match(toks[j])
                if not m_next:
                    break
                unit = m_next.group(1)
                if unit in _PROVINCE_CANON:
                    if _PROVINCE_CANON[unit] == prov:
                        j += 1
                        continue
                    # '경기도 광주시'처럼 이미 광역이 잡힌 뒤의 '광주시'는 기초시로 검사
                    if unit != "광주시":
                        break
                if not unit.endswith(("시", "군", "구")):
                    break
                loc_norm = _norm_locality_token(unit)
                if loc_norm in allowed:
                    if loc_norm in _NON_AUTONOMOUS_DISTRICTS:
                        admin_ok.update(_NON_AUTONOMOUS_DISTRICTS[loc_norm])
                    j += 1
                    continue
                if loc_norm in admin_ok:
                    j += 1
                    continue
                if loc_norm in _ALL_KNOWN_LOCALITIES:
                    return True
                break
    return False


def _unresolved_homonyms(locs: set[str]) -> set[str]:
    """시·도 없이는 어디인지 알 수 없는 동명 기초지자체. 상위 시가 함께 적힌 일반구(포항시 남구)는 뺀다."""
    return {
        loc for loc in locs & HOMONYM_LOCALITIES
        if not any(loc in _NON_AUTONOMOUS_DISTRICTS.get(parent, ()) for parent in locs)
    }


def _is_ambiguous_region(region_text: str | None) -> bool:
    """'중구'처럼 시·도 없이 동명 지역만 적어 관할을 정할 수 없으면 True."""
    prov, locs = _parse_region(str(region_text or ""))
    return not prov and bool(_unresolved_homonyms(locs))


def region_matches(query_region: str | None, item_region: str | None) -> bool:
    """질의 지역과 항목 관할 지역이 일치하는지 엄격하게 판별한다."""
    if not query_region or not str(query_region).strip():
        return False
    if not item_region or not str(item_region).strip():
        return False
    if not is_valid_region_combo(query_region):
        return False
    if _has_known_metro_basic_mismatch(item_region):
        return False
    q_prov, q_locs = _parse_region(str(query_region))
    i_prov, i_locs = _parse_region(str(item_region))
    if not q_prov and not q_locs:
        return False
    if not i_prov and not i_locs:
        return False
    # 동명 기초지자체(중구·동구·서구·남구·북구·강서구·고성군·광주) 격리:
    # 광역 시·도가 없는 쪽이 있으면 어느 시·도인지 확정할 수 없으므로 차단한다.
    if not q_prov or not i_prov:
        if _unresolved_homonyms(q_locs) or (_unresolved_homonyms(i_locs) and q_locs & i_locs):
            return False
    # 양쪽 모두 광역 시·도가 명시됐는데 서로 다르면 즉시 차단(예: 부산 중구 vs 서울 중구)
    if q_prov and i_prov and not _same_province(q_prov, i_prov):
        return False
    if q_locs:
        if i_locs:
            # A city's own items also cover its non-autonomous districts (수원시 → 영통구), not the other way round
            for parent in q_locs & i_locs:
                districts = _NON_AUTONOMOUS_DISTRICTS.get(parent, frozenset())
                if not i_locs & districts:
                    q_locs = q_locs - districts
            return q_locs.issubset(i_locs)
        # 항목이 광역지자체 본청 사업(예: 대전광역시 본청)이고 광역 시·도가 일치하면 관할 포함
        return _same_province(q_prov, i_prov)
    # 질의가 광역 시·도 단독(예: '충남', '서울')이면 항목 광역 시·도 일치 필요
    return _same_province(q_prov, i_prov)


def interp_authority_badge(
    authority_tier: str | None,
    holdings: list[dict[str, Any]] | None = None,
) -> tuple[str, str]:
    """행정청 해석층(Tier 3)의 명시적 권위 딱지([법제처해석 Positive/Negative/Conditional])와 대표 극성을 반환한다."""
    prefix = "부처1차해석" if str(authority_tier or "") == "ministry_cgm" else "법제처해석"
    pols: list[str] = []
    for h in holdings or []:
        if not isinstance(h, dict):
            continue
        raw = str(h.get("holding") or "").strip()
        pol = _HOLDING_POLARITY_MAP.get(raw) or _HOLDING_POLARITY_MAP.get(raw.lower())
        if pol and pol not in pols:
            pols.append(pol)
    if not pols:
        return f"[{prefix} Guidance]", "Guidance"
    primary = pols[0]
    label = "/".join(pols[:3])
    return f"[{prefix} {label}]", primary


def _compact_fields_summary(
    fields: dict[str, Any] | None,
    max_chars: int = 150,
    *,
    category: str = "",
) -> str:
    """저용량 모델용 핵심 필드 1줄 요약(빈값·중복 서브쿼트 제거 + 카테고리별 핵심 필드 우선 배치)."""
    if not isinstance(fields, dict) or not fields:
        return ""
    pri = TIER2_FIELD_PRIORITY.get(category) or ()
    ordered_items: list[tuple[Any, Any]] = []
    seen_keys: set[Any] = set()
    for pk in pri:
        if pk in fields:
            ordered_items.append((pk, fields[pk]))
            seen_keys.add(pk)
    for k, v in fields.items():
        if k not in seen_keys:
            ordered_items.append((k, v))
    parts: list[str] = []
    for k, v in ordered_items:
        if v in (None, "", [], {}):
            continue
        if str(k).startswith("q_") or str(k) in ("basis_units", "target_works"):
            continue
        vs = ", ".join(str(x) for x in v[:4]) if isinstance(v, list) else str(v)
        vs = re.sub(r"\s+", " ", vs).strip()
        if not vs:
            continue
        if len(vs) > 64:
            vs = vs[:63].rstrip() + "…"
        parts.append(f"{k}={vs}")
        if len(" | ".join(parts)) >= max_chars:
            break
    out = " | ".join(parts)
    if len(out) > max_chars:
        out = out[: max_chars - 1].rstrip() + "…"
    return out


def _trim_text(text: str, max_chars: int) -> str:
    clean = re.sub(r"\s+", " ", (text or "").strip())
    if len(clean) <= max_chars:
        return clean
    return clean[: max(1, max_chars - 1)].rstrip() + "…"


def _region_fts_terms(region: str) -> list[str]:
    """지역 문자열에서 SQLite FTS5용 검색 토큰 목록을 생성한다."""
    prov, locs = _parse_region(region)
    terms: list[str] = []
    seen: set[str] = set()
    for raw_w in re.findall(r"[가-힣A-Za-z0-9]{2,}", region or ""):
        if raw_w not in seen:
            seen.add(raw_w)
            terms.append(raw_w)
    for name in _province_names(prov) if prov else ():
        if name not in seen:
            seen.add(name)
            terms.append(name)
    for loc in sorted(locs):
        if loc and loc not in seen:
            seen.add(loc)
            terms.append(loc)
        for suf in ("시", "군", "구"):
            cand = f"{loc}{suf}"
            if len(loc) >= 2 and not loc.endswith(("시", "군", "구")) and cand not in seen:
                seen.add(cand)
                terms.append(cand)
    return terms[:12]


class _CanonicalBatchHandle:
    """단일 로컬 승격 정본 배치의 지연 읽기 전용 SQLite 핸들."""

    def __init__(
        self,
        name: str,
        *,
        kind: str,
        source: str,
        version: str | None = None,
        schema_version: str = "",
        gate_id: str = "",
        db_path: Path | None = None,
        version_dir: Path | None = None,
        manifest_stats: dict[str, Any] | None = None,
    ):
        self.name = name
        self.kind = kind  # "tags" | "interp" | "press"
        self.source = source  # "manifest" | "custom"
        self.version = version
        self.schema_version = schema_version
        self.gate_id = gate_id
        self.db_path = db_path
        self.version_dir = version_dir
        self.manifest_stats = manifest_stats or {}
        self.available: bool = bool(
            (db_path and db_path.is_file())
            or (version_dir and (version_dir / "view.jsonl").is_file() and (version_dir / "ledger.jsonl").is_file())
        )
        self.error: str | None = None if self.available else "local_db_missing"
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        self._tables: set[str] = set()
        self._has_national: bool | None = None
        self._has_local: bool | None = None

    def open(self) -> sqlite3.Connection | None:
        if not self.available:
            return None
        with self._lock:
            if self._conn is not None:
                return self._conn
            try:
                if self.db_path and self.db_path.is_file():
                    con = sqlite3.connect(_readonly_sqlite_uri(self.db_path), uri=True, check_same_thread=False)
                elif self.version_dir and (self.version_dir / "view.jsonl").is_file() and (self.version_dir / "ledger.jsonl").is_file():
                    con = sqlite3.connect(":memory:", check_same_thread=False)
                    raw_view = cg.load_jsonl(self.version_dir / "view.jsonl")
                    active_view = _filter_active_view(raw_view)
                    raw_ledger = cg.EvidenceLedger(cg.iter_jsonl(self.version_dir / "ledger.jsonl"), build_gram_index=False)
                    _build_fts_tables(con, active_view, raw_ledger.rows, all_raw_view=raw_view)
                    ip = self.version_dir / "interp.jsonl"
                    if ip.is_file():
                        _get_expc_ingest().save_expc_sqlite(con, cg.load_jsonl(ip))
                    prp = self.version_dir / "press.jsonl"
                    if prp.is_file():
                        _get_press_ingest().save_press_sqlite(con, _get_press_ingest().load_press_source(press_jsonl=prp))
                else:
                    self.available = False
                    self.error = "local_db_missing"
                    return None
                self._tables = {
                    str(r[0])
                    for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                }
                if self.kind == "auto":
                    self.kind = self._infer_kind(con, self._tables)
                if "view_docs" in self._tables:
                    nat_row = con.execute(
                        "SELECT 1 FROM view_docs WHERE state IN ('checked', 'reviewed', 'certified_g') "
                        "AND unit_key NOT LIKE 'ORDIN:%' AND unit_key NOT LIKE 'ORDANNEX:%' "
                        "AND unit_key NOT LIKE 'BOKJI:L:%' "
                        "AND COALESCE(json_extract(doc_json, '$.scope'), '') != 'local' LIMIT 1"
                    ).fetchone()
                    loc_row = con.execute(
                        "SELECT 1 FROM view_docs WHERE state IN ('checked', 'reviewed', 'certified_g') "
                        "AND (unit_key LIKE 'ORDIN:%' OR unit_key LIKE 'ORDANNEX:%' "
                        "OR unit_key LIKE 'BOKJI:L:%' "
                        "OR json_extract(doc_json, '$.scope') = 'local') LIMIT 1"
                    ).fetchone()
                    self._has_national = bool(nat_row) and self.name not in LOCAL_ONLY_BATCHES
                    self._has_local = bool(loc_row) or self.name in LOCAL_ONLY_BATCHES
                else:
                    self._has_national = False
                    self._has_local = False
                self._conn = con
                return con
            except (sqlite3.Error, OSError, ValueError) as exc:
                self.available = False
                self.error = f"{type(exc).__name__}: {exc}"
                return None

    @staticmethod
    def _infer_kind(con: sqlite3.Connection, tables: set[str]) -> str:
        meta: dict[str, str] = {}
        if "index_meta" in tables:
            try:
                meta = dict(con.execute("SELECT k, v FROM index_meta").fetchall())
            except sqlite3.Error:
                meta = {}
        if "press_docs" in tables:
            try:
                if int(meta.get("press_count", "0")) > 0 or con.execute("SELECT 1 FROM press_docs LIMIT 1").fetchone():
                    return "press"
            except (sqlite3.Error, ValueError):
                pass
        if "expc_docs" in tables:
            try:
                if int(meta.get("interp_count", "0")) > 0 or con.execute("SELECT 1 FROM expc_docs LIMIT 1").fetchone():
                    return "interp"
            except (sqlite3.Error, ValueError):
                pass
        return "tags"

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except sqlite3.Error:
                    pass
                self._conn = None


class CanonicalBatchRegistry:
    """canonical_manifest.json + 로컬 runs/canonical/ + 사용자 커스텀 정본을 통합 관리하는 0-RAM 레지스트리.

    runs/canonical/가 없는 클린 오픈소스 클론 환경에서도 오류 없이 우아하게 기본 원장만으로 폴백한다.
    """

    def __init__(
        self,
        *,
        canonical_root: str | Path | None = None,
        manifest_path: str | Path | None = None,
        extra_dirs: Iterable[str | Path] | None = None,
    ):
        self.canonical_root = Path(canonical_root) if canonical_root else None
        self.manifest_path = Path(manifest_path) if manifest_path else None
        self.extra_dirs = [Path(p) for p in (extra_dirs or []) if p]
        self._lock = threading.RLock()
        self.batches: dict[str, _CanonicalBatchHandle] = {}
        self.manifest_loaded: bool = False
        self.discover()

    @staticmethod
    def _locate_batch_artifacts(batch_dir: Path) -> tuple[str | None, Path | None, Path | None]:
        """배치 폴더에서 (active_version, index.db, version_dir)을 찾는다."""
        if not batch_dir.is_dir():
            return None, None, None
        versions_dir = batch_dir / "versions"
        if versions_dir.is_dir():
            resolved = cg.resolve_active_version_dir(versions_dir)
            if resolved is not None:
                ver, vdir = resolved
                dbp = vdir / "index.db"
                return ver, (dbp if dbp.is_file() else None), vdir
        direct_db = batch_dir / "index.db"
        if direct_db.is_file():
            return batch_dir.name, direct_db, batch_dir
        if (batch_dir / "view.jsonl").is_file() and (batch_dir / "ledger.jsonl").is_file():
            return batch_dir.name, None, batch_dir
        return None, None, None

    def discover(self) -> None:
        with self._lock:
            self.close()
            self.batches = {}
            self.manifest_loaded = False

            manifest_batches: dict[str, dict[str, Any]] = {}
            if self.manifest_path and self.manifest_path.is_file():
                try:
                    raw = json.loads(self.manifest_path.read_text(encoding="utf-8"))
                    if isinstance(raw, dict) and isinstance(raw.get("batches"), dict):
                        manifest_batches = raw["batches"]
                        self.manifest_loaded = True
                except (OSError, json.JSONDecodeError):
                    manifest_batches = {}

            # 1) canonical_manifest.json에 등록된 정본 배치 등록
            for bname, meta in manifest_batches.items():
                if not isinstance(meta, dict):
                    continue
                kind = str(meta.get("kind") or "tags")
                ver: str | None = meta.get("version")
                dbp: Path | None = None
                vdir: Path | None = None
                if self.canonical_root and self.canonical_root.is_dir():
                    loc_ver, dbp, vdir = self._locate_batch_artifacts(self.canonical_root / bname)
                    if loc_ver:
                        ver = loc_ver
                self.batches[bname] = _CanonicalBatchHandle(
                    bname,
                    kind=kind,
                    source="manifest",
                    version=ver,
                    schema_version=str(meta.get("schema_version") or ""),
                    gate_id=str(meta.get("gate_id") or ""),
                    db_path=dbp,
                    version_dir=vdir,
                    manifest_stats=meta.get("build_stats") if isinstance(meta.get("build_stats"), dict) else {},
                )

            # 2) runs/canonical/ 아래 미등록 사용자 커스텀 승격 정본 자동 감지
            if self.canonical_root and self.canonical_root.is_dir():
                for sub in sorted(self.canonical_root.iterdir()):
                    if not sub.is_dir() or sub.name.startswith(".") or sub.name in self.batches:
                        continue
                    ver, dbp, vdir = self._locate_batch_artifacts(sub)
                    if dbp is None and vdir is None:
                        continue
                    self.batches[sub.name] = _CanonicalBatchHandle(
                        sub.name,
                        kind="auto",
                        source="custom",
                        version=ver,
                        db_path=dbp,
                        version_dir=vdir,
                    )

            # 3) --canonical-dir 로 전달된 사용자 커스텀 정본 경로 등록
            for extra in self.extra_dirs:
                if not extra.is_dir():
                    continue
                ver, dbp, vdir = self._locate_batch_artifacts(extra)
                if dbp is not None or vdir is not None:
                    bname = extra.name
                    self.batches[bname] = _CanonicalBatchHandle(
                        bname,
                        kind="auto",
                        source="custom",
                        version=ver,
                        db_path=dbp,
                        version_dir=vdir,
                    )
                    continue
                for sub in sorted(extra.iterdir()):
                    if not sub.is_dir() or sub.name.startswith("."):
                        continue
                    s_ver, s_dbp, s_vdir = self._locate_batch_artifacts(sub)
                    if s_dbp is None and s_vdir is None:
                        continue
                    self.batches[sub.name] = _CanonicalBatchHandle(
                        sub.name,
                        kind="auto",
                        source="custom",
                        version=s_ver,
                        db_path=s_dbp,
                        version_dir=s_vdir,
                    )

    def _ensure_kind_resolved(self, h: _CanonicalBatchHandle) -> str:
        if h.kind == "auto" and h.available:
            h.open()
        return h.kind

    def status(self) -> dict[str, Any]:
        loaded: list[dict[str, Any]] = []
        missing: list[str] = []
        custom: list[str] = []
        for bname, h in sorted(self.batches.items()):
            kind = self._ensure_kind_resolved(h) if h.available else h.kind
            if h.available:
                loaded.append({
                    "batch": bname,
                    "kind": kind,
                    "source": h.source,
                    "version": h.version,
                    "schema_version": h.schema_version,
                    "gate_id": h.gate_id,
                })
                if h.source == "custom":
                    custom.append(bname)
            else:
                missing.append(bname)
        if not loaded:
            mode = "fallback_base_only"
        elif missing:
            mode = "partial"
        else:
            mode = "full"
        return {
            "mode": mode,
            "manifest_loaded": self.manifest_loaded,
            "loaded_count": len(loaded),
            "missing_count": len(missing),
            "loaded_batches": loaded,
            "missing_batches": missing,
            "custom_batches": custom,
        }

    def close(self) -> None:
        with self._lock:
            for h in self.batches.values():
                h.close()

    def _iter_handles(self, kind: str, batches: list[str] | None = None) -> list[_CanonicalBatchHandle]:
        allow = set(batches) if batches else None
        out: list[_CanonicalBatchHandle] = []
        for bname, h in self.batches.items():
            if allow is not None and bname not in allow:
                continue
            if not h.available:
                continue
            if h.kind == "auto":
                h.open()
            if h.kind == kind and h.available:
                out.append(h)
        return out

    def search_tier2(
        self,
        query: str,
        *,
        k: int = 4,
        region: str | None = None,
        batches: list[str] | None = None,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """Tier 2(검증 태그 정본 · checked) 통합 검색 + 조례/지자체 지역 격리 불변식 적용."""
        k = max(1, min(int(k), MAX_K))
        match_expr = _fts_query(query)
        region_clean = str(region or "").strip() or None
        region_invalid = bool(region_clean and not is_valid_region_combo(region_clean))
        effective_region = None if region_invalid else region_clean
        reg_terms = _region_fts_terms(effective_region) if effective_region else []
        q_prov_r, q_locs_r = _parse_region(effective_region) if effective_region else (None, set())
        if not match_expr:
            meta_empty: dict[str, Any] = {
                "local_isolated": not bool(effective_region),
                "filtered_local_count": 0,
                "skipped_local_batches": [],
            }
            if region_invalid:
                meta_empty["region"] = region_clean
                meta_empty["invalid_region_combo"] = True
            return [], meta_empty
        if q_prov_r and q_locs_r:
            prov_alts = list(dict.fromkeys([t for t in _region_fts_terms(q_prov_r)] + [q_prov_r[:2]]))
            loc_alts = list(dict.fromkeys(t for loc in sorted(q_locs_r) for t in _region_fts_terms(loc)))
            reg_match = (
                "(" + " OR ".join(f'"{t}"' for t in prov_alts) + ") AND "
                "(" + " OR ".join(f'"{t}"' for t in loc_alts) + ") AND (" + match_expr + ")"
                if prov_alts and loc_alts
                else ""
            )
        else:
            reg_match = (
                "(" + " OR ".join(f'"{t}"' for t in reg_terms) + ") AND (" + match_expr + ")"
                if reg_terms
                else ""
            )
        reg_only_match = " OR ".join(f'"{t}"' for t in reg_terms) if reg_terms else ""

        candidates: list[tuple[float, bool, dict[str, Any]]] = []
        q_intents = _tier2_query_intents(query)
        q_anchors = _query_law_anchors(query)
        cover_query = _tier2_cover_query(query)
        agency_side_ok = bool(_AGENCY_SIDE_QUERY_RE.search(query or ""))
        q_schemes = set() if q_anchors else _query_scheme_names(query)
        g_intents = _gated_query_intents(query)
        filtered_local_count = 0
        skipped_local_batches: list[str] = []
        queried_batches: list[str] = []
        gated_off_batches: list[str] = []
        hidden_local: list[tuple[str, str]] = []

        for h in self._iter_handles("tags", batches=batches):
            gated_cat = GATED_TIER2_BATCHES.get(h.name)
            gate_ok = (not gated_cat) or (gated_cat in g_intents) or (
                h.name == "ordin_deadline_v11" and ("minwon_std" in g_intents or "apply_duty" in q_intents)
            ) or (
                h.name == "law_deadline_v11" and any(kw in (query or "") for kw in ("기한", "수수료"))
            ) or (
                gated_cat == "shared_docs" and ("shared_docs" in q_intents)
            ) or (
                gated_cat == "penalty" and any(kw in (query or "") for kw in ("벌칙", "과태료", "벌금", "징역", "금고", "처벌", "형벌"))
            )
            if not gate_ok and not (batches and h.name in batches):
                gated_off_batches.append(h.name)
                continue
            con = h.open()
            if con is None or "tags_fts" not in h._tables or "view_docs" not in h._tables:
                continue
            # Region not given: peek at the top hidden local rows only to decide whether to ask for a region (never served)
            if not region_clean and h._has_local:
                try:
                    with h._lock:
                        peek = con.execute(
                            "SELECT d.doc_json FROM tags_fts JOIN view_docs d ON d.rowid = tags_fts.rowid "
                            "WHERE tags_fts MATCH ? AND d.state IN ('checked', 'reviewed', 'certified_g') "
                            "  AND (d.unit_key LIKE 'ORD%' OR d.unit_key LIKE 'BOKJI:L:%' "
                            "       OR json_extract(d.doc_json, '$.scope') = 'local') "
                            "ORDER BY bm25(tags_fts) ASC LIMIT ?",
                            (match_expr, HIDDEN_LOCAL_PEEK),
                        ).fetchall()
                except sqlite3.Error:
                    peek = []
                for (dj,) in peek:
                    pdoc = json.loads(dj)
                    hidden_local.append((str(pdoc.get("source") or ""), _tier1_item_text(pdoc)))
            # 지역 미지정 또는 잘못된 광역+기초 조합 시 100% 지자체 전용 배치는 조회 자체를 차단
            if not effective_region and not h._has_national:
                skipped_local_batches.append(h.name)
                continue
            queried_batches.append(h.name)

            cand_limit = max(24, k * 8)
            if len(_province_names(q_prov_r or "")) > 1:
                cand_limit *= 2  # the merged label also recalls the other old province, which the region filter then drops
            rows_map: dict[int, tuple[dict[str, Any], int, bool]] = {}
            with h._lock:
                try:
                    if not effective_region:
                        sql = (
                            "SELECT d.rowid, d.doc_json "
                            "FROM tags_fts JOIN view_docs d ON d.rowid = tags_fts.rowid "
                            "WHERE tags_fts MATCH ? "
                            "  AND d.state IN ('checked', 'reviewed', 'certified_g') "
                            "  AND d.unit_key NOT LIKE 'ORDIN:%' "
                            "  AND d.unit_key NOT LIKE 'ORDANNEX:%' "
                            "  AND d.unit_key NOT LIKE 'BOKJI:L:%' "
                            "  AND COALESCE(json_extract(d.doc_json, '$.scope'), '') != 'local' "
                            "ORDER BY bm25(tags_fts) ASC LIMIT ?"
                        )
                        for rank_i, (rid, dj) in enumerate(con.execute(sql, (match_expr, cand_limit)).fetchall()):
                            rows_map[int(rid)] = (json.loads(dj), rank_i, False)
                    else:
                        # 1) 질의+지역 결합 태그 검색 (조례명·기관명이 태그에 있는 경우 우선 회수)
                        if reg_match:
                            sql_r = (
                                "SELECT d.rowid, d.doc_json "
                                "FROM tags_fts JOIN view_docs d ON d.rowid = tags_fts.rowid "
                                "WHERE tags_fts MATCH ? "
                                "  AND d.state IN ('checked', 'reviewed', 'certified_g') "
                                "ORDER BY bm25(tags_fts) ASC LIMIT ?"
                            )
                            for rank_i, (rid, dj) in enumerate(con.execute(sql_r, (reg_match, cand_limit)).fetchall()):
                                rows_map[int(rid)] = (json.loads(dj), rank_i, True)
                        # 2) units_fts([소관기관명]·원문) + view_docs 조인 검색 (bokjiro_*·ordin_annex_forms 회수)
                        if h._has_local and "units_fts" in h._tables and "ledger_docs" in h._tables and reg_match:
                            sql_u = (
                                "SELECT DISTINCT d.rowid, d.doc_json "
                                "FROM units_fts "
                                "JOIN ledger_docs l ON l.rowid = units_fts.rowid "
                                "JOIN view_docs d ON d.unit_key = l.unit_key "
                                "WHERE units_fts MATCH ? "
                                "  AND d.state IN ('checked', 'reviewed', 'certified_g') "
                                "ORDER BY bm25(units_fts) ASC LIMIT ?"
                            )
                            for rank_i, (rid, dj) in enumerate(con.execute(sql_u, (reg_match, cand_limit)).fetchall()):
                                if int(rid) not in rows_map:
                                    rows_map[int(rid)] = (json.loads(dj), rank_i, True)
                        # 3) 광역 시·도 단독 질의(예: '충남')에서 ledger.org가 원문에 없는 경우 보강
                        if h._has_local and len(rows_map) < k * 2 and "ledger_docs" in h._tables:
                            q_prov, q_locs = _parse_region(effective_region)
                            like_vals = _province_names(q_prov) if q_prov else sorted(q_locs)[:1]
                            if like_vals:
                                sql_org = (
                                    "SELECT d.rowid, d.doc_json "
                                    "FROM tags_fts "
                                    "JOIN view_docs d ON d.rowid = tags_fts.rowid "
                                    "JOIN ledger_docs l ON l.unit_key = d.unit_key "
                                    "WHERE tags_fts MATCH ? "
                                    "  AND d.state IN ('checked', 'reviewed', 'certified_g') "
                                    f"  AND ({' OR '.join('l.doc_json LIKE ?' for _ in like_vals)}) "
                                    "ORDER BY bm25(tags_fts) ASC LIMIT ?"
                                )
                                for rank_i, (rid, dj) in enumerate(
                                    con.execute(sql_org, (match_expr, *(f"%{v}%" for v in like_vals), cand_limit)).fetchall()
                                ):
                                    if int(rid) not in rows_map:
                                        rows_map[int(rid)] = (json.loads(dj), rank_i, True)
                        # 4) 일반 질의 태그 검색(전국 법령 + 지역 일치 항목 보강)
                        sql_g = (
                            "SELECT d.rowid, d.doc_json "
                            "FROM tags_fts JOIN view_docs d ON d.rowid = tags_fts.rowid "
                            "WHERE tags_fts MATCH ? "
                            "  AND d.state IN ('checked', 'reviewed', 'certified_g') "
                            "ORDER BY bm25(tags_fts) ASC LIMIT ?"
                        )
                        for rank_i, (rid, dj) in enumerate(con.execute(sql_g, (match_expr, cand_limit)).fetchall()):
                            if int(rid) not in rows_map:
                                rows_map[int(rid)] = (json.loads(dj), rank_i + 4, False)
                        # 5) 지역명만 강한 경우(예: 질의어에 조례명이 덜 들어간 경우) units_fts 지역 보조 회수
                        if not rows_map and h._has_local and "units_fts" in h._tables and reg_only_match:
                            sql_ro = (
                                "SELECT DISTINCT d.rowid, d.doc_json "
                                "FROM units_fts "
                                "JOIN ledger_docs l ON l.rowid = units_fts.rowid "
                                "JOIN view_docs d ON d.unit_key = l.unit_key "
                                "WHERE units_fts MATCH ? "
                                "  AND d.state IN ('checked', 'reviewed', 'certified_g') "
                                "ORDER BY bm25(units_fts) ASC LIMIT ?"
                            )
                            for rank_i, (rid, dj) in enumerate(con.execute(sql_ro, (reg_only_match, cand_limit)).fetchall()):
                                rows_map[int(rid)] = (json.loads(dj), rank_i + 8, True)
                except sqlite3.Error:
                    continue

                # 필요한 unit_key만 일괄 조회해 지역 메타 확인
                uks = sorted({str(doc.get("unit_key") or "") for doc, _, _ in rows_map.values() if doc.get("unit_key")})
                ledger_map: dict[str, dict[str, Any]] = {}
                if uks and "ledger_docs" in h._tables:
                    for start in range(0, len(uks), 200):
                        chunk = uks[start : start + 200]
                        ph = ", ".join("?" for _ in chunk)
                        try:
                            for uk_v, ljson in con.execute(
                                f"SELECT unit_key, doc_json FROM ledger_docs WHERE unit_key IN ({ph})",
                                chunk,
                            ):
                                if uk_v not in ledger_map:
                                    ledger_map[str(uk_v)] = json.loads(ljson)
                        except sqlite3.Error:
                            pass

            for _, (tdoc, rank_i, region_hit_boost) in rows_map.items():
                if tdoc.get("state") not in ("checked", "reviewed", "certified_g"):
                    continue
                if tdoc.get("mech") == "fail":
                    continue
                if cg.is_non_binding_row(tdoc) or _is_interp_view_row(tdoc):
                    continue
                uk = str(tdoc.get("unit_key") or "")
                ldoc = ledger_map.get(uk)
                local_flag = is_local_item(tdoc, ldoc, batch_name=h.name)
                item_region = extract_item_region(tdoc, ldoc) if local_flag else ""
                if local_flag:
                    if not effective_region or not region_matches(effective_region, item_region):
                        filtered_local_count += 1
                        if not region_clean:
                            hidden_local.append((str(tdoc.get("source") or ""), _tier1_item_text(tdoc)))
                        continue
                elif not q_anchors and _names_other_province(str(tdoc.get("source") or ""), effective_region):
                    continue
                cov = text_cover(cover_query, _tag_search_text(tdoc))
                if cov <= 0.0 and not (local_flag and region_hit_boost):
                    continue
                boost = TIER_BOOST.get(str(tdoc.get("state") or "checked"), 1.0)
                if local_flag and effective_region:
                    boost *= 1.25  # 명시적 지역 지정 시 해당 지역 검증 태그 우선
                intent_hit = _tier2_intent_match(query, str(tdoc.get("category") or ""))
                if gated_cat:
                    intent_hit = True
                    boost *= GATED_INTENT_BOOST  # 게이트를 통과한 대형 정본은 질의가 겨냥한 측면
                elif intent_hit:
                    boost *= 1.18  # 질의 측면(신청의무·공동이용서류·벌칙/과태료) 일치 가중
                elif q_intents and not (local_flag and effective_region):
                    boost *= TIER2_OFF_INTENT_FACTOR  # 질의가 다른 측면을 겨냥하면 대형 배치(벌칙·현장조사 등) 잠식 억제
                if q_anchors and any(_anchor_in(a, re.sub(r"\s+", "", str(tdoc.get("source") or ""))) for a in q_anchors):
                    boost *= TIER2_LAW_ANCHOR_BOOST  # 질의에 명시된 법령의 태그 우선
                elif q_schemes and _source_named_by_scheme(str(tdoc.get("source") or ""), q_schemes):
                    boost *= TIER2_LAW_ANCHOR_BOOST  # '기초연금'처럼 제도 이름만 말해도 그 제도의 법령 우선
                if not agency_side_ok and _is_agency_side_tag(tdoc):
                    boost *= TIER2_AGENCY_SIDE_FACTOR
                score = (1.0 / (RRF_K + rank_i + 1)) * boost * (0.25 + cov)
                item_dict: dict[str, Any] = {
                    "kind": "tag",
                    "tier": 2,
                    "authority_badge": TIER2_BADGE,
                    "batch": h.name,
                    "score": round(score, 5),
                    "cover": round(cov, 2),
                    "state": str(tdoc.get("state") or "checked"),
                    "state_label": STATE_LABEL.get(str(tdoc.get("state") or "checked"), "자동 검증 통과"),
                    "certified": bool(tdoc.get("certified")),
                    "tag_id": str(tdoc.get("tag_id") or ""),
                    "identity": tdoc.get("identity"),
                    "category": str(tdoc.get("category") or ""),
                    "fields": tdoc.get("fields") or {},
                    "cite": str(tdoc.get("cite") or ""),
                    "source_cite": str(tdoc.get("source_cite") or ""),
                    "agency_cite": str(tdoc.get("agency_cite") or ""),
                    "source": _CARD_WORD_RE.sub("", str(tdoc.get("source") or "")),
                    "unit_key": uk,
                    "is_local": local_flag,
                }
                if local_flag and item_region:
                    item_dict["region"] = item_region
                candidates.append((score, intent_hit, item_dict))

        def _t2_sort_key(entry: tuple[float, bool, dict[str, Any]]) -> tuple[int, float, str, str]:
            sc, _ih, it = entry
            reg_pri = 0 if (effective_region and it.get("is_local")) else 1
            return (reg_pri, -sc, str(it["batch"]), str(it["tag_id"]))

        candidates.sort(key=_t2_sort_key)
        deduped: list[dict[str, Any]] = []
        seen_keys: set[str] = set()
        if candidates and k >= 2:
            best_score = max(sc for sc, _ih, _it in candidates)
            first_by_batch: dict[str, tuple[float, bool, dict[str, Any]]] = {}
            for entry in candidates:
                sc, intent_hit, it = entry
                bn = str(it.get("batch") or "")
                if bn not in first_by_batch:
                    if sc >= best_score * 0.55 or (intent_hit and sc >= best_score * 0.40) or (effective_region and it.get("is_local")):
                        first_by_batch[bn] = entry
            # 1패스: 관련 기준을 통과한 각 배치의 최상위 1건씩 우선 배정(명시적 지역 일치 우선, 복합 질의 시 신청·서류·벌칙 균형 서빙)
            for _sc, _ih, it in sorted(first_by_batch.values(), key=_t2_sort_key):
                dkey = str(it.get("identity") or f"{it['batch']}::{it['tag_id']}::{it['unit_key']}")
                if dkey in seen_keys:
                    continue
                seen_keys.add(dkey)
                deduped.append(it)
                if len(deduped) >= k:
                    break
        if len(deduped) < k:
            for _sc, _intent, it in candidates:
                dkey = str(it.get("identity") or f"{it['batch']}::{it['tag_id']}::{it['unit_key']}")
                if dkey in seen_keys:
                    continue
                seen_keys.add(dkey)
                deduped.append(it)
                if len(deduped) >= k:
                    break

        meta_out: dict[str, Any] = {
            "local_isolated": not bool(effective_region),
            "region": region_clean,
            "filtered_local_count": filtered_local_count,
            "skipped_local_batches": skipped_local_batches,
            "queried_batches": queried_batches,
            "gated_off_batches": gated_off_batches,
            "hidden_local": hidden_local,
            "limited_by_count": len(deduped) >= k and any(
                str(it.get("identity") or f"{it['batch']}::{it['tag_id']}::{it['unit_key']}") not in seen_keys
                for _sc, _ih, it in candidates
            ),
        }
        if region_invalid:
            meta_out["invalid_region_combo"] = True
        return deduped, meta_out

    def search_tier3(
        self,
        query: str,
        *,
        k: int = 3,
        authority_tier: str | None = None,
        law_key: str | None = None,
        article_key: str | None = None,
        batches: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Tier 3(행정청 해석층 · interp) 통합 검색 — 권위 딱지 명시, 규범층 덮어쓰기 금지."""
        k = max(1, min(int(k), MAX_K))
        out: list[dict[str, Any]] = []
        seen_docs: set[str] = set()
        _ei = _get_expc_ingest()
        for h in self._iter_handles("interp", batches=batches):
            con = h.open()
            if con is None or "expc_fts" not in h._tables:
                continue
            with h._lock:
                hits = _ei.search_expc_sqlite(
                    con,
                    query,
                    k=k,
                    authority_tier=authority_tier,
                    law_key=law_key,
                    article_key=article_key,
                )
            for hit in hits:
                dk = str(hit.get("doc_key") or "")
                if not dk or dk in seen_docs:
                    continue
                seen_docs.add(dk)
                badge, pol = interp_authority_badge(hit.get("authority_tier"), hit.get("holdings"))
                enriched = dict(hit)
                enriched["tier"] = 3
                enriched["batch"] = h.name
                enriched["authority_badge"] = badge
                enriched["holding_polarity"] = pol
                enriched["source_role"] = cg.SOURCE_ROLE_OFFICIAL_INTERP
                enriched["interp_layer"] = "interp"
                enriched["non_normative"] = True
                enriched["overwrites_normative"] = False
                out.append(enriched)
        out.sort(key=lambda r: (-int(r.get("authority_rank", 0)), float(r.get("bm25", 0.0)), str(r.get("doc_key", ""))))
        return out[:k]

    def lookup_tier3_by_law(
        self,
        law_or_article_key: str,
        *,
        limit: int = 20,
        authority_tier: str | None = None,
        batches: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        seen_docs: set[str] = set()
        _ei = _get_expc_ingest()
        for h in self._iter_handles("interp", batches=batches):
            con = h.open()
            if con is None or "expc_links" not in h._tables:
                continue
            with h._lock:
                hits = _ei.lookup_interpretations_by_law(
                    con,
                    law_or_article_key,
                    limit=limit,
                    authority_tier=authority_tier,
                )
            for hit in hits:
                dk = str(hit.get("doc_key") or "")
                if not dk or dk in seen_docs:
                    continue
                seen_docs.add(dk)
                badge, pol = interp_authority_badge(hit.get("authority_tier"), hit.get("holdings"))
                enriched = dict(hit)
                enriched["tier"] = 3
                enriched["batch"] = h.name
                enriched["authority_badge"] = badge
                enriched["holding_polarity"] = pol
                enriched["source_role"] = cg.SOURCE_ROLE_OFFICIAL_INTERP
                enriched["interp_layer"] = "interp"
                enriched["non_normative"] = True
                enriched["overwrites_normative"] = False
                out.append(enriched)
        out.sort(key=lambda r: (-int(r.get("authority_rank", 0)), str(r.get("doc_key", ""))))
        return out[:limit]

    def search_tier4(
        self,
        query: str,
        *,
        k: int = 3,
        include_stubs: bool = False,
        agency: str | None = None,
        target_key: str | None = None,
        batches: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Tier 4(비규범 참고층 · context_only PRESS) 전용 검색."""
        k = max(1, min(int(k), 20))
        out: list[dict[str, Any]] = []
        seen_uks: set[str] = set()
        _pi = _get_press_ingest()
        for h in self._iter_handles("press", batches=batches):
            con = h.open()
            if con is None or "press_fts" not in h._tables:
                continue
            with h._lock:
                hits = _pi.search_press_sqlite(
                    con,
                    query,
                    k=k,
                    include_stubs=include_stubs,
                    agency=agency,
                    target_key=target_key,
                )
            for hit in hits:
                if hit.get("source_role") != cg.SOURCE_ROLE_CONTEXT_ONLY or not hit.get("non_binding"):
                    continue
                uk = str(hit.get("unit_key") or "")
                if not uk or uk in seen_uks:
                    continue
                seen_uks.add(uk)
                enriched = dict(hit)
                enriched["tier"] = 4
                enriched["batch"] = h.name
                enriched["authority_badge"] = TIER4_CONTEXT_BADGE
                enriched["non_binding"] = True
                enriched["binding"] = False
                out.append(enriched)
        return out[:k]

    def get_tier4(self, unit_key: str) -> dict[str, Any] | None:
        _pi = _get_press_ingest()
        for h in self._iter_handles("press"):
            con = h.open()
            if con is None or "press_docs" not in h._tables:
                continue
            with h._lock:
                item = _pi.get_press_sqlite(con, unit_key)
            if item:
                enriched = dict(item)
                enriched["tier"] = 4
                enriched["batch"] = h.name
                enriched["authority_badge"] = TIER4_CONTEXT_BADGE
                return enriched
        return None

    def get_normative_unit(self, unit_key: str) -> dict[str, Any] | None:
        """승격 정본(kind=tags) SQLite ledger_docs에서 unit_key/human_key로 원문 단위를 조회한다."""
        key = str(unit_key or "").strip()
        if not key:
            return None
        for h in self._iter_handles("tags"):
            con = h.open()
            if con is None or "ledger_docs" not in h._tables:
                continue
            with h._lock:
                row = con.execute(
                    "SELECT doc_json FROM ledger_docs WHERE unit_key = ? OR human_key = ? LIMIT 1",
                    (key, key),
                ).fetchone()
            if row:
                try:
                    doc = json.loads(row[0])
                except (TypeError, json.JSONDecodeError):
                    continue
                if isinstance(doc, dict):
                    doc.setdefault("canonical_batch", h.name)
                    return doc
        return None


def _statute_standing(unit_key: Any, ledger_doc: dict[str, Any] | None = None) -> str:
    """사용자 자료가 법령인지 가린다: 'statute'(종류가 법령으로 적힘), 'unsure'(이름만 법령 꼴), ''(기관 자료).

    출처 접두어가 없는 자료('국가공무원 복무규정')는 대통령령인지 기관 내부 규정인지 이름만으로 알 수 없다.
    """
    uk, led = str(unit_key or "").strip(), ledger_doc or {}
    if ":" in uk and not uk.startswith("DOC:"):
        return ""
    if cg._is_law_level_kind(led.get("law_level")):
        return "statute"
    title = str(led.get("law_name") or re.split(r"[:/]", uk.removeprefix("DOC:"))[0]).strip()
    return "unsure" if re.search(r"(?:(?<!방)법|법률|(?<!요)령|규정|규칙|세칙|조례)$", title) else ""


def _tier1_badge(item: dict[str, Any], ledger_doc: dict[str, Any] | None = None) -> str:
    if not _is_user_material(item.get("unit_key")):
        return TIER1_BADGE
    standing = _statute_standing(item.get("unit_key"), ledger_doc)
    if standing == "statute":
        return TIER1_BADGE
    if standing == "unsure" and str(item.get("state") or "") != "certified_g":
        return UNSURE_STATUTE_BADGE
    return USER_MATERIAL_BADGES.get(str(item.get("state") or ""), USER_MATERIAL_BADGE)


def _build_fact_card(
    item: dict[str, Any],
    query: str,
    *,
    tier: int,
    fact_chars: int = 150,
    quote_chars: int = 220,
) -> dict[str, Any]:
    """Solar 등 저용량 모델용 초경량 팩트카드 1건을 생성한다."""
    if tier == 1:
        badge = str(item.get("authority_badge") or _tier1_badge(item))
        if item.get("kind") == "tag":
            ag_cite = str(item.get("agency_cite") or "").strip()
            raw_cite = ag_cite or str(item.get("cite") or "")
            card: dict[str, Any] = {
                "ref": item.get("ref", ""),
                "tier": 1,
                "badge": badge,
                "state": str(item.get("state") or ""),
                "certified": bool(item.get("certified")),
                "batch": "governance",
                "unit_key": str(item.get("unit_key") or ""),
                "source": _trim_text(str(item.get("source") or ""), 84),
                "fact": _compact_fields_summary(item.get("fields"), max_chars=fact_chars),
                "quote": _extract_query_snippet(raw_cite, query, max_chars=quote_chars),
            }
            if item.get("tag_id"):
                card["tag_id"] = str(item["tag_id"])
            for key in ("region", "region_unsure"):
                if item.get(key):
                    card[key] = str(item[key])
            return card
        return {
            "ref": item.get("ref", ""),
            "tier": 1,
            "badge": badge,
            "state": "원문",
            "certified": False,
            "batch": "governance",
            "unit_key": str(item.get("unit_key") or ""),
            "source": _trim_text(str(item.get("source") or ""), 84),
            "fact": "규정 원문(담당자 검토 전)" if badge == UNSURE_STATUTE_BADGE
            else "기관이 넣은 자료의 원문(담당자 검토 전)" if badge != TIER1_BADGE else "법령·서비스 원문",
            "quote": _extract_query_snippet(str(item.get("text") or ""), query, max_chars=quote_chars),
            **{key: str(item[key]) for key in ("region", "region_unsure") if item.get(key)},
        }

    if tier == 2:
        cat_s = str(item.get("category") or "")
        card = {
            "ref": item.get("ref", ""),
            "tier": 2,
            "badge": TIER2_BADGE,
            "state": str(item.get("state") or "checked"),
            "batch": str(item.get("batch") or ""),
            "category": cat_s,
            "unit_key": str(item.get("unit_key") or ""),
            "source": _trim_text(str(item.get("source") or ""), 84),
            "fact": _compact_fields_summary(item.get("fields"), max_chars=fact_chars, category=cat_s),
            "quote": _extract_query_snippet(str(item.get("cite") or ""), query, max_chars=quote_chars),
        }
        if item.get("region"):
            card["region"] = str(item["region"])
        return card

    if tier == 3:
        holdings = item.get("holdings") or []
        badge, pol = interp_authority_badge(item.get("authority_tier"), holdings)
        first_h = holdings[0] if holdings and isinstance(holdings[0], dict) else {}
        h_lbl = str(first_h.get("holding") or "")
        concl = str(first_h.get("q_conclusion_sentence") or first_h.get("q") or item.get("answer_summary") or "")
        cond = str(first_h.get("condition") or "").strip()
        fact_parts = [p for p in (f"결론={h_lbl}" if h_lbl else "", f"조건={cond}" if cond else "", str(item.get("title") or "")) if p]
        card = {
            "ref": item.get("ref", ""),
            "tier": 3,
            "badge": badge,
            "holding_polarity": pol,
            "non_normative": True,
            "source_role": cg.SOURCE_ROLE_OFFICIAL_INTERP,
            "interp_layer": "interp",
            "batch": str(item.get("batch") or "expc"),
            "doc_key": str(item.get("doc_key") or ""),
            "source": _trim_text(
                f"{item.get('interp_org') or '법제처'} {item.get('case_no') or item.get('doc_key') or ''} ({item.get('interp_date') or ''})".strip(),
                84,
            ),
            "fact": _trim_text(" | ".join(fact_parts), fact_chars),
            "quote": _extract_query_snippet(concl, query, max_chars=quote_chars),
        }
        if item.get("primary_article_key") or item.get("primary_law_key"):
            card["law_ref"] = str(item.get("primary_article_key") or item.get("primary_law_key"))
        return card

    # Tier 4: 비규범 참고층 (context_only PRESS)
    return {
        "ref": item.get("ref", ""),
        "tier": 4,
        "badge": TIER4_CONTEXT_BADGE,
        "source_role": cg.SOURCE_ROLE_CONTEXT_ONLY,
        "non_binding": True,
        "binding": False,
        "batch": str(item.get("batch") or "press"),
        "unit_key": str(item.get("unit_key") or ""),
        "agency": str(item.get("agency") or item.get("raw_ministry") or ""),
        "pub_date": str(item.get("pub_date") or ""),
        "fact": _trim_text(str(item.get("title") or ""), fact_chars),
        "quote": _extract_query_snippet(str(item.get("snippet") or item.get("body") or ""), query, max_chars=quote_chars),
    }


REPEAT_SEARCH_OVERLAP = 0.5
MAX_SEEN_SESSIONS = 128


def format_fact_cards_text(payload: dict[str, Any], repeat_overlap: float | None = None) -> str:
    """4계층 검색 결과를 저용량 모델 프롬프트·터미널 출력용 초경량 팩트카드로 렌더링한다."""
    lines: list[str] = []
    tier_headers = {
        "user": "=== Tier 1 | 기관이 직접 넣은 자료 [기관자료] (공식 회신·법령 아님 · 인용 시 자료 이름과 '기관 자료'임을 명시) ===",
        "unsure": "=== Tier 1 | 법령인지 확인할 규정 [규정·법령여부확인] (법령일 수도, 기관 내부 규정일 수도 있음 · 법령이라고 단정하지 말고 이름을 그대로 인용) ===",
        1: "=== Tier 1 | 소관부처 공식 회신·인증 규범 [공식회신/법령규범] (최우선 근거 · 기관 답변은 답변 번호와 '공식 회신' 명시) ===",
        2: "=== Tier 2 | 검증 태그 정본 [검증태그정본] ===",
        3: "=== Tier 3 | 행정청 해석층 [비규범 · 법령/공식회신 대체·덮어쓰기 금지 · get_evidence 호출 불가(아래 요약이 전부)] ===",
    }
    results = payload.get("results") or []
    def _group(c: dict[str, Any]) -> Any:
        badge = str(c.get("badge") or "")
        if c.get("tier") == 1 and badge == UNSURE_STATUTE_BADGE:
            return "unsure"
        return "user" if c.get("tier") == 1 and badge.startswith("[기관자료") else c.get("tier")

    for group in (1, "unsure", "user", 2, 3):
        t = group if isinstance(group, int) else 1
        t_cards = [c for c in results if _group(c) == group]
        if not t_cards:
            continue
        lines.append(tier_headers[group])
        for c in t_cards:
            reg_s = f" [지역:{c['region']}]" if c.get("region") else ""
            if c.get("region_unsure"):
                reg_s = f" [지역 확인: 이름의 '{c['region_unsure']}'이(가) 시·도라면 그 지역에만 적용]"
            if t == 1:
                st = str(c.get("state") or "")
                batch_s = "(certified_g·최우선)" if st == "certified_g" else (f"({st})" if st else "")
            elif t == 3:
                batch_s = ""
            else:
                batch_s = f"({c['batch']})" if c.get("batch") else ""
            dk_s = f" [{c['doc_key']}]" if t == 3 and c.get("doc_key") else ""
            uk_s = f" key={c['unit_key']}" if t in (1, 2) and c.get("unit_key") else ""
            card_lines = [
                f"[{c.get('ref', '')}] {c.get('badge', '')}{batch_s}{reg_s}{dk_s}{uk_s} {c.get('source', '')}",
                f"    요약: {c.get('fact', '')}",
                f"    근거: {c.get('quote', '')}",
            ]
            if c.get("related_admrul"):
                card_lines.append("    하위규칙: " + " | ".join(str(x) for x in c["related_admrul"]))
            if c.get("related_forms"):
                card_lines.append("    별지서식: " + " | ".join(str(x) for x in c["related_forms"]))
            lines.append("\n".join(card_lines))
    ctx_cards = payload.get("context_only") or []
    if ctx_cards:
        lines.append("=== Tier 4 | 비규범 참고층 [비규범참고·보도자료] (명시 요청 시만 노출 · 법적 구속력 없음 · 법령 근거 인용 불가 · get_press_context 불필요) ===")
        for c in ctx_cards:
            p_key = f" key={c['unit_key']}" if c.get("unit_key") else ""
            lines.append(
                f"[{c.get('ref', '')}] {c.get('badge', '')}{p_key} {c.get('agency', '')} ({c.get('pub_date', '')}) | {c.get('fact', '')}\n"
                f"    발췌: {c.get('quote', '')}"
            )
    digests = payload.get("digests") or []
    if digests:
        lines.append("=== 승격 Digest 참고 (규범층 [eN]과 분리) ===")
        for d in digests:
            lines.append(
                f"[{d.get('digest_id', '')}] ({d.get('state_label', d.get('state', ''))}, layer={d.get('layer', '')}) "
                f"{d.get('title', '')} | 근거={d.get('unit_key', '')}\n"
                f"    인용: {str(d.get('cite') or '')[:140]}"
            )
    tb = payload.get("token_budget") or {}
    cs = payload.get("canonical_status") or {}
    reg_meta = payload.get("region_isolation") or {}
    if reg_meta.get("unknown_region"):
        reg_lbl = f"모르는 지역({reg_meta.get('region')})"
    elif reg_meta.get("invalid_region_combo"):
        reg_lbl = f"차단(광역·기초 불일치={reg_meta.get('region') or '질의'})"
    elif reg_meta.get("local_isolated"):
        reg_lbl = "활성(미지정)"
    else:
        reg_lbl = f"지역={reg_meta.get('region')}"
    ctx_lbl = "포함(분리구획)" if payload.get("include_context") else "숨김(기본)"
    lines.append(
        f"[예산] {tb.get('used_tokens', 0)}/{tb.get('max_tokens', 0)} tok "
        f"(절삭 {tb.get('dropped_by_budget', 0)}건) | 정본모드={cs.get('mode', 'base')} "
        f"| 지역격리={reg_lbl} | 보도자료={ctx_lbl}"
    )
    unknown = reg_meta.get("unknown_batches") or []
    if unknown:
        lines.append(f"[배치 이름] 등록되지 않은 배치라 조회하지 못했습니다: {', '.join(unknown)}")
    missing = reg_meta.get("missing_batches") or []
    if missing:
        lines.append(f"[배치 미설치] 이 환경에 설치되지 않아 조회하지 못했습니다: {', '.join(missing)}")
    mode = str(cs.get("mode") or "")
    mode_note = "" if mode in ("", "full") else f" 이 환경에는 정본 일부 또는 전부가 설치되지 않았으므로(정본모드={mode}) 여기 없다고 규정이 없는 것은 아닙니다."
    dropped = int(tb.get("dropped_by_budget") or 0)
    missing_terms = ", ".join(f"'{w}'" for w in payload.get("missing_terms") or [])
    subject_missing = bool(payload.get("subject_missing"))
    subject_unsure = bool(payload.get("subject_unsure"))
    region_note = _region_guidance(reg_meta)
    if results or ctx_cards:
        if subject_missing:
            lines.append(
                f"[대상 확인] 질문의 {missing_terms}은(는) 위 카드 어디에도 없습니다. 다른 대상에 관한 규정일 수 있으니 그대로 답으로 인용하지 마세요. "
                "같은 대상을 다른 이름으로 적은 카드인지 확인해 그럴 때만 인용하고, 아니면 "
                + ("아래 지역 안내를 먼저 따르세요." if region_note else "법령·제도에서 쓰는 이름으로 다시 조회하거나 '이번 조회에서 찾지 못함'으로 밝히세요.")
            )
        elif region_note:
            lines.append("[안내] 아래 지역 안내를 먼저 따르세요. 위 카드만으로 답이 되는 질문일 때만 [eN]/[iN]/[cN]을 인용해 한국어로 답변하세요.")
        elif subject_unsure:
            lines.append(
                f"[안내] 질문의 {missing_terms}은(는) 위 카드에 없습니다. 카드가 질문에 맞는지 한 번 확인하고, 맞으면 [eN]/[iN]/[cN]을 인용해 한국어로 답변하세요."
            )
        else:
            lines.append("[안내] 카드는 조문의 일부입니다. 카드로 답이 되면 [eN]/[iN]/[cN]을 인용해 한국어로 답변하고, 숫자·조건이 잘렸거나 다른 규정도 봐야 하면 find_articles·grep_articles로 원문을 찾으세요.")
        if missing_terms and not subject_missing and not subject_unsure:
            lines.append(f"[빠진 낱말] {missing_terms}은(는) 위 카드에 없습니다. 그 부분은 단정하지 말고 '이번 조회에서 확인되지 않음'으로 밝히세요.")
    elif dropped:
        lines.append(f"[예산 부족] 찾은 근거 {dropped}건이 max_tokens={tb.get('max_tokens', 0)} 안에 들어가지 않아 한 장도 표시하지 못했습니다. '근거 없음'으로 답하지 말고 max_tokens를 늘려 다시 조회하세요.")
    else:
        lines.append(f"[결과 없음] 이번 조회에서 인용할 근거 카드가 0건입니다. 추측으로 답하지 말고, 찾지 못했다고 밝히거나 법령·제도 이름을 넣어 다시 조회하세요.{mode_note}")
    scope = _match_scope_label(results)
    if region_note:
        lines.append(region_note)
        if scope:
            lines.append(f"[매칭 범위] {scope}" + ("" if reg_meta.get("unknown_region") else " (지자체 자료 제외)"))
    elif scope and subject_missing:
        lines.append(f"[매칭 범위] {scope}.{mode_note}")
    elif scope:
        # Cycle 31 signal: discourage reworded re-searches, without claiming that an unseen item is absent from the corpus
        if dropped or payload.get("limited_by_count", True) or mode_note or reg_meta.get("batches_filtered"):
            lines.append(
                f"[매칭 범위] {scope} — 상위 카드만 보인 결과입니다. 세부 항목(첨부서류 목록·하위 조문·세부 사유 등)이 위 카드에 없어도 자료가 없다는 뜻은 아닙니다.{mode_note} "
                "같은 질문을 같은 조건으로 다시 검색하면 결과가 같으니 반복하지 말고, 꼭 필요하면 k·max_tokens를 늘려 1회만 더 조회하세요. 그래도 없으면 '이번 조회에서 확인되지 않음'으로 밝혀 답변하세요."
            )
        else:
            lines.append(
                f"[매칭 범위] {scope} — 개수·예산 때문에 빠진 규범 카드는 없습니다. 같은 질문을 다시 검색해도 결과가 같으니 재검색하지 말고, "
                "위 카드에 없는 세부 항목은 '이번 조회에서 확인되지 않음'으로 밝혀 바로 답변하세요."
            )
    if repeat_overlap is not None and not region_note and not subject_missing and not subject_unsure:
        pct = int(round(repeat_overlap * 100))
        new_note = "새로 나온 카드가 없습니다." if repeat_overlap >= 1.0 else "새로 나온 카드도 있으니 함께 확인하세요."
        lines.append(f"[완결] 이 세션의 앞선 검색과 결과 {pct}%가 같습니다. {new_note} 단어만 바꾼 검색을 되풀이하지 말고 지금까지의 카드로 최종 답변하세요.")
    return "\n".join(lines)


def _region_guidance(reg_meta: dict[str, Any]) -> str:
    """지역 때문에 다시 조회해야 할 때의 안내 한 줄. 필요 없으면 빈 문자열."""
    if reg_meta.get("unknown_region"):
        return (
            f"[지역 확인] '{reg_meta.get('region')}'은(는) 모르는 지역 이름입니다. 행정구역 목록에 없고 이 지역 자료도 찾지 못했습니다. "
            "오타나 옛 이름이 아닌지 사용자에게 확인하고 시·도부터 적어 다시 조회하세요(예: '충청남도 천안시')."
        )
    named = str(reg_meta.get("query_region") or "")
    if named and _is_ambiguous_region(named):
        return f"[지역 안내] {AMBIGUOUS_REGION_NOTICE}"
    if named:
        return (
            f"[지역 안내] 질문에 '{named}'이(가) 있지만 region이 비어 있어 지자체 자료를 찾지 않았습니다. "
            f"region='{named}'로 다시 조회하세요."
        )
    hint = str(reg_meta.get("local_hint") or "")
    return hint and (
        f"[지역 안내] {hint} 위 카드에 답이 없어도 '자료 없음'이나 '미수록'으로 답하지 말고, "
        "사용자에게 지역을 묻거나 이미 말한 지역을 region에 넣어 다시 조회하세요."
    )


def _match_scope_label(results: list[dict[str, Any]], limit: int = 3) -> str:
    """Return a one-line label of distinct top sources (law/ordinance names) for the scope signal."""
    seen: list[str] = []
    for c in results:
        src = str(c.get("source") or "").strip()
        if not src:
            continue
        name = re.split(r"\s*(?:제\d|\(|\[)", src, maxsplit=1)[0].strip() or src
        name = _trim_text(name, 40)
        if name not in seen:
            seen.append(name)
        if len(seen) >= limit:
            break
    if not seen:
        return ""
    return f"상위 근거 {len(results)}장: " + " · ".join(seen)


def _result_signature(payload: dict[str, Any]) -> set[str]:
    """Stable identity set of search_4tier results, used to detect reworded re-searches."""
    keys: set[str] = set()
    for c in payload.get("results") or []:
        k = c.get("unit_key") or c.get("doc_key") or c.get("source")
        if k:
            keys.add(str(k))
    return keys


def _admrul_purpose_text(bridges: Any, mst: str) -> str:
    """행정규칙 목적 조항의 저장된 원문 발췌. 인용 자리에는 만든 문장이 아니라 이 원문만 쓴다."""
    con = bridges.open()
    if con is None:
        return ""
    with bridges._lock:
        row = con.execute("SELECT art1_snip FROM admrul_nodes WHERE mst = ?", (mst,)).fetchone()
    return str(row[0] or "") if row else ""


_CARD_WORD_RE = re.compile(r"\s+card(?=\s|$)")


def _unit_source_label(u: dict[str, Any]) -> str:
    """원문 카드의 출처 표시. 서비스 카드의 날짜는 시행일이 아니라 자료를 모은 날이다."""
    parts = list(dict.fromkeys(str(u.get(k) or "") for k in ("article", "unit")))
    name = " ".join(p for p in (str(u["law_name"]), *parts) if p and p != "card")
    label = "자료 수집일" if str(u.get("unit_key") or "").startswith(("G24:", "BOKJI:")) else "시행"
    return f"{name} | {label}: {u['effective']}"


class FTSIndex:
    """SQLite FTS5 기반 이중 갈래(태그 + 원문) 하이브리드 색인.

    - rejected / out_of_scope 항목은 색인 단계에서 완전히 제외된다.
    - versions_dir를 주면 ACTIVE 포인터 변경 시 락 밖에서 새 색인을 준비한 뒤 포인터만 원자적으로 스왑한다.
    """

    def __init__(
        self,
        view_path: str | Path | None = None,
        ledger_path: str | Path | None = None,
        versions_dir: str | Path | None = None,
        db_path: str | Path = ":memory:",
        cert_path: str | Path | None = None,
        inquiries_path: str | Path | None = None,
        confirmed_dir: str | Path | None = None,
        relations_path: str | Path | None = None,
        include_repo_data: bool = False,
        press_dir: str | Path | None = None,
        press_jsonl: str | Path | None = None,
        include_press_stubs: bool = False,
        digest_store: str | Path | None = None,
        interp_jsonl: str | Path | None = None,
        canonical_root: str | Path | None = None,
        canonical_manifest: str | Path | None = None,
        extra_canonical_dirs: Iterable[str | Path] | None = None,
        auto_canonical: bool = False,
        bridges_db: str | Path | None = None,
        enable_bridges: bool = True,
        replies: "agency_replies.ReplyStore | None" = None,
    ):
        self._replies = replies  # answers the using agency put in itself
        self._lock = threading.RLock()
        self._reload_lock = threading.Lock()
        self._log_lock = threading.Lock()
        self.versions_dir = Path(versions_dir) if versions_dir else None
        self.view_path = Path(view_path) if view_path else None
        self.ledger_path = Path(ledger_path) if ledger_path else None
        self.cert_path = Path(cert_path) if cert_path else None
        self.inquiries_path = Path(inquiries_path) if inquiries_path else None
        self.confirmed_dir = Path(confirmed_dir) if confirmed_dir else None
        self.relations_path = Path(relations_path) if relations_path else None
        self.press_dir = Path(press_dir) if press_dir else None
        self.press_jsonl = Path(press_jsonl) if press_jsonl else None
        self.digest_store = Path(digest_store) if digest_store else None
        self.interp_jsonl = Path(interp_jsonl) if interp_jsonl else None
        self.include_press_stubs = bool(include_press_stubs)
        self.include_repo_data = bool(include_repo_data)
        self.db_path = str(db_path)
        self._active_version: str | None = None
        self._loaded_sig: tuple[Any, ...] | None = None
        self._snapshot: _IndexSnapshot | None = None
        self._reload_error: str | None = None
        self.conn: sqlite3.Connection | None = None
        self.view: Any = []
        self.ledger: Any = cg.EvidenceLedger([], build_gram_index=False)
        self.graph: Any = graph.KnowledgeGraph()
        self.press_count: int = 0
        self.digest_count: int = 0
        self.interp_count: int = 0
        self._canonical: CanonicalBatchRegistry | None = None
        if auto_canonical or canonical_root is not None or canonical_manifest is not None or extra_canonical_dirs:
            repo_root = Path(__file__).resolve().parent.parent
            c_root = Path(canonical_root) if canonical_root is not None else (repo_root / DEFAULT_CANONICAL_ROOT)
            c_man = Path(canonical_manifest) if canonical_manifest is not None else (repo_root / DEFAULT_CANONICAL_MANIFEST)
            self._canonical = CanonicalBatchRegistry(
                canonical_root=c_root,
                manifest_path=c_man,
                extra_dirs=extra_canonical_dirs,
            )
        self._bridges: Any = None
        if enable_bridges:
            if bridges_db:
                self._bridges = _get_deterministic_bridges().DeterministicBridgeStore(bridges_db)
            elif canonical_root is not None:
                cand_b = Path(canonical_root) / "deterministic_bridges" / "bridges.sqlite"
                if cand_b.is_file():
                    self._bridges = _get_deterministic_bridges().DeterministicBridgeStore(cand_b)
        self.reload(force=True)

    def _acquire_snapshot(self) -> _IndexSnapshot:
        self.maybe_reload()
        with self._lock:
            snap = self._snapshot.acquire() if self._snapshot is not None else None
        if snap is None:
            raise RuntimeError("색인이 이미 닫혔거나 초기화되지 않았습니다.")
        return snap

    def _resolve_paths(self) -> tuple[Path, Path, str | None]:
        if self.versions_dir is not None:
            resolved = cg.resolve_active_version_dir(self.versions_dir)
            if resolved is None:
                raise FileNotFoundError(f"ACTIVE 포인터 파일이 없습니다: {self.versions_dir / 'ACTIVE'}")
            ver, vdir = resolved
            return vdir / "view.jsonl", vdir / "ledger.jsonl", ver
        if not self.view_path or not self.ledger_path:
            raise ValueError("view_path+ledger_path 또는 versions_dir 중 하나를 지정해야 합니다.")
        return self.view_path, self.ledger_path, None

    def _resolve_graph_sidecars(self, vp: Path) -> tuple[Path | None, Path | None, Path | None]:
        base = vp.parent
        cp = self.cert_path if self.cert_path else (base / "certifications.jsonl")
        pp = self.inquiries_path if self.inquiries_path else (base / "inquiries.jsonl")
        prp = self.press_jsonl if self.press_jsonl else (base / "press.jsonl")
        return (
            cp if cp.exists() else None,
            pp if pp.exists() else None,
            prp if prp.exists() else None,
        )

    def _resolve_digest_store(self, vp: Path) -> Path | None:
        if self.digest_store is not None:
            return self.digest_store if self.digest_store.exists() else None
        sidecar = vp.parent / "digests.jsonl"
        return sidecar if sidecar.exists() else None

    def _resolve_interp_store(self, vp: Path) -> Path | None:
        if self.interp_jsonl is not None:
            return self.interp_jsonl if self.interp_jsonl.exists() else None
        sidecar = vp.parent / "interp.jsonl"
        return sidecar if sidecar.exists() else None

    def _current_sig(self) -> tuple[Any, ...]:
        vp, lp, ver = self._resolve_paths()
        cp, pp, prp = self._resolve_graph_sidecars(vp)
        dp = self._resolve_digest_store(vp)
        ip = self._resolve_interp_store(vp)
        v_stat = vp.stat() if vp.exists() else None
        l_stat = lp.stat() if lp.exists() else None
        c_stat = cp.stat() if cp and cp.exists() else None
        p_stat = pp.stat() if pp and pp.exists() else None
        pr_stat = prp.stat() if prp and prp.exists() else None
        pd_stat = self.press_dir.stat() if self.press_dir and self.press_dir.exists() else None
        d_stat = dp.stat() if dp and dp.exists() else None
        i_stat = ip.stat() if ip and ip.exists() else None
        return (
            ver,
            str(vp),
            v_stat.st_mtime_ns if v_stat else 0,
            v_stat.st_size if v_stat else 0,
            str(lp),
            l_stat.st_mtime_ns if l_stat else 0,
            l_stat.st_size if l_stat else 0,
            c_stat.st_mtime_ns if c_stat else 0,
            p_stat.st_mtime_ns if p_stat else 0,
            pr_stat.st_mtime_ns if pr_stat else 0,
            pr_stat.st_size if pr_stat else 0,
            pd_stat.st_mtime_ns if pd_stat else 0,
            str(dp) if dp else (str(self.digest_store) if self.digest_store else ""),
            d_stat.st_mtime_ns if d_stat else 0,
            d_stat.st_size if d_stat else 0,
            str(ip) if ip else (str(self.interp_jsonl) if self.interp_jsonl else ""),
            i_stat.st_mtime_ns if i_stat else 0,
            i_stat.st_size if i_stat else 0,
        )

    def maybe_reload(self) -> bool:
        """ACTIVE 포인터나 소스 파일이 바뀌었으면 락 밖에서 새 색인을 구축해 핫리로드한다."""
        try:
            sig = self._current_sig()
            if sig != self._loaded_sig:
                self.reload(force=False)
                return True
        except (OSError, ValueError, sqlite3.Error) as exc:
            if self._snapshot is None:
                raise
            # Keep serving the last good version, but say so: its certification states may be out of date
            msg = f"{type(exc).__name__}: {exc}"
            if msg != self._reload_error:
                self._reload_error = msg
                print(f"경고: 새 버전을 열지 못해 이전 버전({self._active_version})으로 계속 응답합니다. {msg}", file=sys.stderr)
            return False
        self._reload_error = None
        return False

    def _can_use_prebuilt_db(self, vp: Path) -> Path | None:
        if self.db_path != ":memory:":
            return None
        if (
            self.cert_path is not None
            or self.inquiries_path is not None
            or self.confirmed_dir is not None
            or self.relations_path is not None
            or self.include_repo_data
            or self.press_dir is not None
            or self.press_jsonl is not None
            or self.include_press_stubs
            or self.digest_store is not None
            or self.interp_jsonl is not None
        ):
            return None
        cand = vp.parent / "index.db"
        if not cand.exists():
            return None
        try:
            ro_uri = _readonly_sqlite_uri(cand)
            con = sqlite3.connect(ro_uri, uri=True)
            try:
                tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                required = {"index_meta", "view_docs", "ledger_docs", "tag_states", "tags_fts", "units_fts", "graph_nodes", "graph_edges"}
                if not required.issubset(tables):
                    return None
                meta = dict(con.execute("SELECT k, v FROM index_meta").fetchall())
            finally:
                con.close()
            if meta.get("source_sig") == _version_dir_source_sig(vp.parent):
                return cand
        except (sqlite3.Error, OSError):
            return None
        return None

    def reload(self, force: bool = False) -> None:
        with self._reload_lock:
            sig = self._current_sig()
            if not force and sig == self._loaded_sig:
                return
            vp, lp, ver = self._resolve_paths()
            conn_lock = threading.RLock()
            prebuilt = self._can_use_prebuilt_db(vp)
            if prebuilt is not None:
                # P0-6.2: 사전 빌드된 index.db가 있으면 JSONL 파싱 및 그래프 파이썬 객체 복원을 완전히 생략(0-RAM 상주)
                ro_uri = _readonly_sqlite_uri(prebuilt)
                new_conn = sqlite3.connect(ro_uri, uri=True, check_same_thread=False)
                meta = dict(new_conn.execute("SELECT k, v FROM index_meta").fetchall())
                v_cnt = int(meta.get("view_count", "0"))
                l_cnt = int(meta.get("ledger_count", "0"))
                new_view = _SQLiteDocSequence(new_conn, "view_docs", conn_lock, count=v_cnt)
                new_ledger = _SQLiteLedgerProxy(new_conn, conn_lock, count=l_cnt)
                new_graph: Any = graph.SQLiteGraphBackend(new_conn)
                new_press_count = int(meta.get("press_count", "0"))
                new_digest_count = int(meta.get("digest_count", "0"))
                new_interp_count = int(meta.get("interp_count", "0"))
            else:
                raw_view = cg.load_jsonl(vp)
                raw_ledger = cg.EvidenceLedger(cg.iter_jsonl(lp), build_gram_index=False)
                active_view = _filter_active_view(raw_view)
                ledger_rows = list(raw_ledger.rows)

                cp, pp, prp = self._resolve_graph_sidecars(vp)
                dp = self._resolve_digest_store(vp)
                ip = self._resolve_interp_store(vp)
                interp_records = cg.load_jsonl(ip) if ip and ip.exists() else []
                promoted_digests = (
                    _get_digest_loop().load_promoted_digests(
                        dp, ledger=raw_ledger, verify_ledger_presence=True, certifications=cp or (),
                        interp_rows=interp_records, canonical=self._canonical,
                    )
                    if dp and dp.exists()
                    else []
                )
                conf_dir = self.confirmed_dir
                rel_path = self.relations_path
                if self.include_repo_data:
                    if self.versions_dir is not None:
                        data_root = self.versions_dir.resolve().parent.parent
                    else:
                        data_root = vp.resolve().parent.parent
                    if conf_dir is None and (data_root / "confirmed").is_dir():
                        conf_dir = data_root / "confirmed"
                    if rel_path is None and (data_root / "candidate" / "relations.part01.jsonl.gz").exists():
                        rel_path = data_root / "candidate" / "relations.part01.jsonl.gz"

                confirmed_rows: list[dict[str, Any]] = []
                if conf_dir and conf_dir.is_dir():
                    for fp in sorted(conf_dir.glob("*.jsonl")):
                        confirmed_rows.extend(cg.load_jsonl(fp, allow_missing=True))
                relation_rows = cg.load_jsonl(rel_path) if rel_path else []

                # P0-5.3: data/confirmed 확정 데이터도 그래프뿐 아니라 tags_fts / view_docs 검색 색인에 통합 적재
                all_state_rows = list(raw_view)
                if confirmed_rows:
                    existing_uks = {str(u.get("unit_key") or "") for u in ledger_rows}
                    conf_view_rows, conf_ledger_rows = ingest.convert_confirmed_rows(
                        confirmed_rows,
                        existing_unit_keys=existing_uks,
                        eid_offset=len(ledger_rows) + 100000,
                    )
                    active_view.extend(_filter_active_view(conf_view_rows))
                    all_state_rows.extend(conf_view_rows)
                    ledger_rows.extend(conf_ledger_rows)

                if self.db_path != ":memory:":
                    Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
                new_conn = sqlite3.connect(self.db_path, check_same_thread=False)
                _build_fts_tables(new_conn, active_view, ledger_rows, all_raw_view=all_state_rows)
                new_digest_count = _build_digest_tables(new_conn, promoted_digests)

                press_records: list[dict[str, Any]] = []
                if self.press_dir or prp or raw_ledger.context_only_rows:
                    _pi = _get_press_ingest()
                    press_records = _pi.load_press_source(
                        press_dir=self.press_dir,
                        press_jsonl=prp,
                    )
                    seen_press = {r["unit_key"] for r in press_records}
                    for ctx_row in raw_ledger.context_only_rows:
                        rec = _pi.normalize_press_record(ctx_row)
                        if rec and rec["unit_key"] not in seen_press:
                            seen_press.add(rec["unit_key"])
                            press_records.append(rec)

                # Phase 2: 핫리로드 임계 경로에서 Louvain 커뮤니티 탐지를 생략하고 SQLite에 저장 후 SQLiteGraphBackend로 전환
                built_graph = graph.KnowledgeGraph.build(
                    view_rows=raw_view,
                    ledger_rows=ledger_rows,
                    cert_rows=cg.load_jsonl(cp, allow_missing=True, recover_corrupt=True) if cp else [],
                    inquiry_rows=cg.load_jsonl(pp, allow_missing=True) if pp else [],
                    confirmed_rows=confirmed_rows,
                    relation_rows=relation_rows,
                    press_rows=press_records,
                    include_press_stubs=self.include_press_stubs,
                    expc_rows=interp_records if interp_records else None,
                    include_unmatched_expc=bool(interp_records),
                    run_louvain=len(raw_view) + len(ledger_rows) <= 5000,
                )
                built_graph.save_sqlite(new_conn)
                new_press_count = 0
                if press_records:
                    new_press_count = _get_press_ingest().save_press_sqlite(
                        new_conn,
                        press_records,
                        matched_by_unit=built_graph.press_matched_targets,
                    )
                new_interp_count = 0
                if interp_records:
                    new_interp_count = int(_get_expc_ingest().save_expc_sqlite(new_conn, interp_records)["docs"])
                new_view = _SQLiteDocSequence(new_conn, "view_docs", conn_lock, count=len(active_view))
                new_ledger = _SQLiteLedgerProxy(new_conn, conn_lock, count=len(ledger_rows))
                new_graph = graph.SQLiteGraphBackend(new_conn)
                # 인메모리 빌드 임시 파이썬 리스트 참조 즉시 해제
                del raw_view, raw_ledger, active_view, ledger_rows, built_graph

            new_snap = _IndexSnapshot(
                version=ver,
                sig=sig,
                conn=new_conn,
                conn_lock=conn_lock,
                view=new_view,
                ledger=new_ledger,
                graph_backend=new_graph,
                press_count=new_press_count,
                digest_count=new_digest_count,
                interp_count=new_interp_count,
            )
            with self._lock:
                old_snap = self._snapshot
                self._snapshot = new_snap
                self.view = new_snap.view
                self.ledger = new_snap.ledger
                self.graph = new_snap.graph
                self.conn = new_snap.conn
                self.press_count = new_snap.press_count
                self.digest_count = new_snap.digest_count
                self.interp_count = new_snap.interp_count
                self._active_version = ver
                self._loaded_sig = sig
            if old_snap is not None:
                old_snap.retire()

    def close(self) -> None:
        with self._lock:
            old_snap = self._snapshot
            self._snapshot = None
            self.conn = None
            canon = self._canonical
            bridges = self._bridges
        if old_snap is not None:
            old_snap.retire()
        if canon is not None:
            canon.close()
        if bridges is not None:
            bridges.close()

    def bridges_status(self) -> dict[str, Any]:
        """결정론 브리지(bridges.sqlite: 행정규칙·법정별지서식) 적재 상태를 반환한다."""
        if self._bridges is None:
            return {
                "available": False,
                "reason": "not_configured",
                "minwon_form_links": 0,
                "admrul_nodes": 0,
                "admrul_law_links": 0,
            }
        return self._bridges.status()

    def _standalone_admrul_bridge_item(
        self, query: str, t2_items: list[dict[str, Any]]
    ) -> dict[str, Any] | None:
        """행정규칙 의도 질의에서 질의 법령 앵커 + 규칙명 어휘로 위임 조문 1건을 Tier 2 브리지 항목으로 만든다.

        이미 Tier 2 결과에 같은 조문 카드가 있거나(중복), 질의에 법령명 앵커가 없으면 만들지 않는다.
        """
        if self._bridges is None or not self._bridges.available:
            return None
        if not _ADMRUL_INTENT_RE.search(query or ""):
            return None
        anchors = _query_law_anchors(query)
        if not anchors:
            return None
        hits = self._bridges.search_admrul_by_query(query, anchors, limit=1)
        if not hits:
            return None
        h = hits[0]
        ak = str(h.get("article_key") or "")
        if not ak:
            return None
        for it in t2_items:
            uk = str(it.get("unit_key") or "")
            if uk == ak or uk.startswith(ak + "/"):
                return None
        src = f"{h.get('law_name')} {h.get('art')}"
        return {
            "kind": "bridge",
            "category": "admrul_bridge",
            "batch": "deterministic_bridges",
            "state": "checked",
            "unit_key": ak,
            "identity": f"bridge:{h.get('mst')}:{ak}",
            "source": src,
            "human_key": f"{h.get('law_name')}/{h.get('art')}",
            "fields": {
                "위임": f"{src} → {h.get('kind') or '행정규칙'}",
                "규칙": str(h.get("name") or ""),
                "연결": "규칙 목적 조항의 조문 인용을 읽어 이음",
                "소관": str(h.get("ministry") or ""),
            },
            "cite": _admrul_purpose_text(self._bridges, str(h.get("mst") or "")),
        }

    def canonical_status(self) -> dict[str, Any]:
        """등록된 로컬 승격 정본(11대 정본 + 커스텀 정본) 적재 상태 및 폴백 모드를 반환한다."""
        if self._canonical is None:
            out: dict[str, Any] = {
                "mode": "fallback_base_only",
                "manifest_loaded": False,
                "loaded_count": 0,
                "missing_count": 0,
                "loaded_batches": [],
                "missing_batches": [],
                "custom_batches": [],
            }
        else:
            out = self._canonical.status()
        out["bridges"] = self.bridges_status()
        return out

    @staticmethod
    def _fts_rank_on(conn: sqlite3.Connection, lock: threading.RLock, table: str, match_expr: str, limit: int = 50) -> list[int]:
        if not match_expr:
            return []
        with lock:
            cur = conn.execute(
                f"SELECT rowid FROM {table} WHERE {table} MATCH ? ORDER BY bm25({table}) ASC LIMIT ?",
                (match_expr, limit),
            )
            return [int(row[0]) for row in cur.fetchall()]

    def _rank_with_snapshot(
        self,
        snap: _IndexSnapshot,
        query: str,
        k: int,
    ) -> tuple[list[dict[str, Any]], list[str], list[str], str | None]:
        """단일 불변 스냅샷 안에서 상위 cand_limit건만 SQLite rowid로 조회해 RRF + 인증 우선 점수를 계산한다(P0-6.2, P0-7.2)."""
        k = max(1, min(int(k), MAX_K))
        cand_limit = max(120, k * 4)
        match_expr = _fts_query(query)
        tag_rank = self._fts_rank_on(snap.conn, snap.conn_lock, "tags_fts", match_expr, limit=cand_limit)
        unit_rank = self._fts_rank_on(snap.conn, snap.conn_lock, "units_fts", match_expr, limit=cand_limit)

        tag_docs = snap.view.fetch_many(tag_rank)
        unit_docs = snap.ledger.rows.fetch_many(unit_rank)

        fused: dict[tuple[str, int], float] = Counter()
        unit_of_tag: dict[int, str | None] = {}
        for r, i in enumerate(tag_rank):
            doc = tag_docs.get(i)
            # A quote that failed the check against its source never gets a reference number
            if doc is None or doc.get("mech") == "fail":
                continue
            fused[("tag", i)] += 1.0 / (RRF_K + r + 1)
            unit_of_tag[i] = doc.get("unit_key")
        for r, j in enumerate(unit_rank):
            if j in unit_docs:
                fused[("unit", j)] += 1.0 / (RRF_K + r + 1)

        unit_pos = {
            str(unit_docs[j].get("unit_key") or ""): r
            for r, j in enumerate(unit_rank)
            if j in unit_docs and unit_docs[j].get("unit_key")
        }
        for i, uk in unit_of_tag.items():
            if uk and uk in unit_pos:
                fused[("tag", i)] += UNIT_CORROBORATION_WEIGHT / (RRF_K + unit_pos[uk] + 1)

        covers: dict[tuple[str, int], float] = {}
        for key in list(fused):
            kind, idx = key
            if kind == "tag":
                tdoc = tag_docs[idx]
                cov = text_cover(query, _tag_search_text(tdoc))
                boost = TIER_BOOST.get(tdoc.get("state", ""), 1.0)
            else:
                udoc = unit_docs[idx]
                cov = text_cover(query, _unit_search_text(udoc))
                boost = 1.0
            covers[key] = cov
            fused[key] *= boost * (0.25 + cov)

        top = [key for key, _ in sorted(fused.items(), key=lambda kv: (-kv[1], kv[0]))[:k]]
        results: list[dict[str, Any]] = []
        for kind, i in top:
            if kind == "tag":
                r = tag_docs[i]
                uk = r.get("unit_key") or ""
                unit = snap.ledger.by_key.get(uk) if uk else None
                results.append({
                    "kind": "tag",
                    "score": round(fused[(kind, i)], 5),
                    "cover": round(covers[(kind, i)], 2),
                    "state": r["state"],
                    "state_label": STATE_LABEL.get(r["state"], r["state"]),
                    "certified": bool(r.get("certified")),
                    "tag_id": r["tag_id"],
                    "identity": r.get("identity"),
                    "category": r.get("category", ""),
                    "fields": r.get("fields", {}),
                    "cite": r.get("cite", ""),
                    "source_cite": r.get("source_cite", ""),
                    "agency_cite": r.get("agency_cite", ""),
                    "source": _CARD_WORD_RE.sub("", r.get("source") or ""),
                    "why": r.get("why", []),
                    "unit_key": r.get("unit_key"),
                    "unit_sha": unit["sha"] if unit else None,
                })
            else:
                u = unit_docs[i]
                results.append({
                    "kind": "source_text",
                    "score": round(fused[(kind, i)], 5),
                    "cover": round(covers[(kind, i)], 2),
                    "state": "원문",
                    "unit_key": u["unit_key"],
                    "source": _unit_source_label(u),
                    "url": u.get("url", ""),
                    "text": u["text"],
                    "unit_sha": u["sha"],
                })

        logged_tag_ids = [str(tag_docs[i]["tag_id"]) for i in tag_rank[:20] if i in unit_of_tag]
        logged_unit_keys = [str(unit_docs[j]["unit_key"]) for j in unit_rank[:20] if j in unit_docs]
        return results, logged_tag_ids, logged_unit_keys, snap.version

    def revalidate_issued(self, issued: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
        """핫리로드 후 check_citations 호출 시 발급된 [eN]의 최신 활성 스냅샷 상태(rejected/overridden/stale)를 재검증한다(P1-1)."""
        if not issued:
            return {}
        snap = self._acquire_snapshot()
        try:
            refreshed: dict[str, dict[str, Any]] = {}
            with snap.conn_lock:
                for ref, item in issued.items():
                    cur_item = dict(item)
                    if cur_item.get("kind") == "tag":
                        batch_name = str(cur_item.get("batch") or "")
                        if batch_name and batch_name != "governance":
                            # 승격 정본(Tier 2) 배치는 기본 view tag_states에 없으므로 검증 상태를 유지
                            refreshed[ref] = cur_item
                            continue
                        ident = str(cur_item.get("identity") or "")
                        tid = str(cur_item.get("tag_id") or "")
                        rows = []
                        if tid:
                            rows = snap.conn.execute(
                                "SELECT state FROM tag_states WHERE tag_id = ?",
                                (tid,),
                            ).fetchall()
                        if not rows and ident:
                            rows = snap.conn.execute(
                                "SELECT state FROM tag_states WHERE identity = ?",
                                (ident,),
                            ).fetchall()
                        if rows:
                            states = {str(r[0]) for r in rows}
                            if "certified_g" in states:
                                cur_item["state"] = "certified_g"
                            elif "reviewed" in states:
                                cur_item["state"] = "reviewed"
                            elif "checked" in states:
                                cur_item["state"] = "checked"
                            elif "rejected" in states or "out_of_scope" in states:
                                cur_item["state"] = "rejected"
                            elif "overridden" in states:
                                cur_item["state"] = "overridden"
                            elif "stale" in states:
                                cur_item["state"] = "stale"
                            else:
                                cur_item["state"] = next(iter(states))
                        elif ident or tid:
                            # 최신 스냅샷에서 삭제된 태그
                            cur_item["state"] = "stale"
                    elif cur_item.get("kind") == "source_text":
                        uk = str(cur_item.get("unit_key") or "")
                        saved_sha = cur_item.get("unit_sha")
                        if uk:
                            lrow = snap.conn.execute(
                                "SELECT sha FROM ledger_docs WHERE unit_key = ? LIMIT 1",
                                (uk,),
                            ).fetchone()
                            if not lrow or (saved_sha and lrow[0] != saved_sha):
                                cur_item["state"] = "stale"
                    refreshed[ref] = cur_item
            return refreshed
        finally:
            snap.release()

    def search(
        self,
        query: str,
        k: int = 8,
        log: str | Path | None = None,
        registry: EvidenceRegistry | None = None,
        session_id: str = "default",
    ) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]], str]:
        """하이브리드 검색 실행 → (results, issued, query_id) 반환."""
        snap = self._acquire_snapshot()
        try:
            results, tag_ids_snap, unit_keys_snap, ver_snap = self._rank_with_snapshot(snap, query, k=k)
            self._mark_local_regions(snap, results)
        finally:
            snap.release()

        if registry is not None:
            query_id, issued = registry.issue(results, session_id=session_id)
        else:
            query_id = "q1"
            issued = {}
            for n, res in enumerate(results, 1):
                res["ref"] = f"e{n}"
                issued[res["ref"]] = res

        if log:
            entry = {
                "at": datetime.now(KST).isoformat(timespec="seconds"),
                "version": ver_snap,
                "session_id": session_id,
                "query_id": query_id,
                "query": query,
                "tag_rank": tag_ids_snap,
                "unit_rank": unit_keys_snap,
                "shown": [(r["ref"], r.get("tag_id") or r["unit_key"], r["state"]) for r in results],
            }
            with self._log_lock:
                cg.append_jsonl_locked(log, entry)
        return results, issued, query_id

    @staticmethod
    def _mark_local_regions(snap: _IndexSnapshot, results: list[dict[str, Any]]) -> None:
        """기본 원장 검색 결과 가운데 지자체 항목에 is_local·region을 적는다."""
        for r in results:
            uk = str(r.get("unit_key") or "")
            ldoc = snap.ledger.by_key.get(uk) if uk else None
            if is_local_item(r, ldoc, batch_name="governance"):
                r["is_local"] = True
                r["region"] = extract_item_region(r, ldoc)

    def check_answerable(self, query: str, region: str | None = None) -> dict[str, Any]:
        """답하기 전 사전 점검: 인증된 태그 / 자동 검증 / 충돌·낡음 / 초안 / 원문만 / 근거 없음."""
        snap = self._acquire_snapshot()
        try:
            results, _, _, _ = self._rank_with_snapshot(snap, query, k=MAX_K)
            self._mark_local_regions(snap, results)
        finally:
            snap.release()
        # Same isolation as search_4tier: a municipality's item cannot answer a question that names no region
        hidden = [r for r in results if r.get("is_local") and not (region and region_matches(region, r.get("region")))]
        results = [r for r in results if r not in hidden][:8]
        authoritative = [r for r in results if r["kind"] != "tag" or r["state"] not in TIER1_NON_AUTHORITATIVE_STATES]
        passed = {id(r) for r in _tier1_relevance_gate(query, authoritative)}
        results = [r for r in results if id(r) in passed or (r["kind"] == "tag" and r["state"] in TIER1_NON_AUTHORITATIVE_STATES)]
        tags = [r for r in results if r["kind"] == "tag" and r["cover"] >= ANSWERABLE_COVER]
        texts = [r for r in results if r["kind"] == "source_text" and r["cover"] >= ANSWERABLE_COVER]
        non_overridden = [r for r in tags if r["state"] != "overridden"]
        best = max(non_overridden, key=lambda r: TIER_BOOST.get(r["state"], 0.0))["state"] if non_overridden else None

        if _tier1_is_generic_only(query):
            code, verdict = "unanswerable", "질의가 '신청·서류' 같은 범용 낱말뿐이라 근거를 가릴 수 없음: 제도·서비스·법령 이름을 넣을 것"
        elif best in ("certified_g", "reviewed"):
            code, verdict = "answerable_certified", "답할 수 있음(인증된 태그)"
        elif best == "checked":
            code, verdict = "answerable_checked", "답할 수 있음(자동 검증만, 사람 인증 전)"
        elif best in ("contested", "stale"):
            code, verdict = "conditional", "조건부(충돌 또는 낡음: 양쪽을 함께 보여야 함)"
        elif best == "draft":
            code, verdict = "draft_only", "초안만 있음: 원문을 직접 인용하고 초안임을 밝힐 것"
        elif best == "pending_agency_reply":
            code, verdict = "pending_agency_reply", "소관부처 회신 대기 중: 원문을 직접 인용하고 회신 대기 중임을 밝힐 것"
        elif texts:
            code, verdict = "source_only", "원문만 있음(관련 태그 없음): 원문을 직접 인용해 답할 것"
        elif tags:
            # overridden만 매칭된 경우에도 "답할 근거 없음"으로 오판하지 않고 회신 확인 안내
            code, verdict = "overridden_only", "회신에 밀린 원문 판정만 매칭됨: 소관부처 회신(~회신) 또는 원문을 확인할 것"
            best = "overridden"
        elif not region and _hidden_local_relevant(query, [(str(r.get("source") or ""), _tier1_item_text(r)) for r in hidden], []):
            code, verdict = "region_required", "지자체 자료가 있음: 사용자에게 지역(시·도, 시·군·구)을 확인해 region과 함께 다시 조회할 것"
        else:
            code, verdict = "unanswerable", "기본 원장에서 답할 근거를 찾지 못함"

        # The base ledger alone cannot rule out an answer while promoted canonicals are attached
        extra: dict[str, Any] = {}
        if self._canonical is not None and code in ("unanswerable", "region_required") and not _tier1_is_generic_only(query):
            hits, meta = self._canonical.search_tier2(query, k=8, region=region)
            terms = _citation_terms(query)
            flats = [_evidence_flat(h) for h in hits]
            found = [sum(_term_in(noun, core, flat) for noun, core, _ in terms) for flat in flats]
            full = [h for h, n in zip(hits, found) if n and n == len(terms) and h["cover"] >= ANSWERABLE_COVER]
            extra = {
                "next_tool": "search_4tier",
                "matched_canonical": [{"batch": h["batch"], "unit_key": h["unit_key"], "source": h["source"]} for h in full],
            }
            if full:
                best = max(full, key=lambda h: TIER_BOOST.get(h["state"], 0.0))["state"]
                code = "answerable_certified" if best in ("certified_g", "reviewed") else "answerable_checked"
                verdict = "붙인 정본에 질문의 핵심 낱말이 든 근거가 있음: search_4tier로 카드를 받아 인용해 답할 것"
            elif code == "region_required" or (not region and _hidden_local_relevant(query, meta.get("hidden_local") or [], hits)):
                code, verdict = "region_required", "지자체 자료가 있음: 사용자에게 지역(시·도, 시·군·구)을 확인해 region과 함께 search_4tier로 조회할 것"
            elif hits and (
                not terms or any(found)
                or any(_anchor_in(a, _evidence_flat(h)) for a in _query_law_anchors(query) for h in hits)
            ):
                code, verdict = "search_required", "붙인 정본에 질문과 일부 겹치는 카드가 있으나 이 점검만으로는 판단할 수 없음: 답이 없다고 하지 말고 search_4tier를 호출해 확인할 것"
            elif hits:
                verdict = (
                    f"질문의 핵심 낱말({', '.join(t[0] for t in terms[:5])})이 든 근거를 찾지 못함. 붙인 정본에는 다른 낱말만 겹치는 카드가 있으니 "
                    "search_4tier로 한 번 확인한 뒤 답할 것"
                )
            else:
                verdict = "기본 원장과 붙인 정본에서 질문의 낱말이 든 근거를 찾지 못함: 다른 말로 적혀 있을 수 있으니 search_4tier로 한 번 확인한 뒤 답할 것"

        return {
            "query": query,
            "code": code,
            "verdict": verdict,
            "best_state": best,
            "matched_tags": [r["tag_id"] for r in tags],
            "matched_text": [r["unit_key"] for r in texts],
            **extra,
        }

    def search_digests(
        self,
        query: str,
        k: int = 5,
        *,
        layer: str | None = None,
        source_key: str | None = None,
    ) -> list[dict[str, Any]]:
        """승격된 위키 digest(reviewed/certified_g)만 규범층과 분리된 전용 FTS5 테이블에서 조회한다."""
        snap = self._acquire_snapshot()
        try:
            if snap.digest_count <= 0:
                return []
            k = max(1, min(int(k), MAX_K))
            match_expr = _fts_query(query)
            if not match_expr:
                return []
            cand_limit = max(40, k * 6)
            rank_ids = self._fts_rank_on(snap.conn, snap.conn_lock, "digests_fts", match_expr, limit=cand_limit)
            if not rank_ids:
                return []
            docs: dict[int, dict[str, Any]] = {}
            with snap.conn_lock:
                ph = ", ".join("?" for _ in rank_ids)
                for rid, djson in snap.conn.execute(
                    f"SELECT rowid, doc_json FROM digest_docs WHERE rowid IN ({ph})",
                    rank_ids,
                ):
                    docs[int(rid)] = json.loads(djson)
            scored: list[tuple[float, int, dict[str, Any], float]] = []
            for r_idx, rowid in enumerate(rank_ids):
                d = docs.get(rowid)
                if not d:
                    continue
                if d.get("state") not in ("reviewed", "certified_g") or d.get("non_binding") is True:
                    continue
                if layer and d.get("layer") != layer:
                    continue
                if source_key and d.get("source_key") != source_key:
                    continue
                cov = text_cover(query, _digest_search_text(d))
                boost = TIER_BOOST.get(str(d.get("state") or ""), 1.0)
                score = (1.0 / (RRF_K + r_idx + 1)) * boost * (0.25 + cov)
                scored.append((score, rowid, d, cov))
            scored.sort(key=lambda x: (-x[0], x[1]))
            out: list[dict[str, Any]] = []
            for score, _, d, cov in scored[:k]:
                out.append(self._format_digest_hit(d, score=round(score, 5), cover=round(cov, 2)))
            return out
        finally:
            snap.release()

    def get_digest(self, digest_id: str) -> dict[str, Any] | None:
        """승격된 digest 1건을 digest_id 또는 identity로 조회한다(draft/rejected/PRESS 미반환)."""
        snap = self._acquire_snapshot()
        try:
            if snap.digest_count <= 0:
                return None
            key = str(digest_id or "").strip()
            if not key:
                return None
            with snap.conn_lock:
                row = snap.conn.execute(
                    "SELECT doc_json FROM digest_docs WHERE digest_id = ? OR identity = ? LIMIT 1",
                    (key, key),
                ).fetchone()
            if not row:
                return None
            d = json.loads(row[0])
            if d.get("state") not in ("reviewed", "certified_g") or d.get("non_binding") is True:
                return None
            return self._format_digest_hit(d)
        finally:
            snap.release()

    def agency_replies_for_unit(self, unit_key: str) -> list[dict[str, Any]]:
        """해당 단위에 붙은 확정 소관부처 회신(certified_g)을 전문 그대로 반환한다."""
        snap = self._acquire_snapshot()
        try:
            with snap.conn_lock:
                rows = snap.conn.execute(
                    "SELECT doc_json FROM view_docs WHERE unit_key = ? AND state = 'certified_g' ORDER BY rowid ASC",
                    (unit_key,),
                ).fetchall()
            unit = snap.ledger.by_key.get(unit_key)
        finally:
            snap.release()
        out: list[dict[str, Any]] = []
        for row in rows:
            d = json.loads(row[0])
            item = {
                "badge": TIER1_BADGE,
                "state": "certified_g",
                "tag_id": str(d.get("tag_id") or ""),
                "source": str(d.get("source") or ""),
                "agency_cite": str(d.get("agency_cite") or d.get("cite") or ""),
                "fields": d.get("fields") or {},
            }
            if is_local_item(d, unit, batch_name="governance"):
                item["region"] = extract_item_region(d, unit)
            out.append(item)
        return out

    def agency_replies_for_article(self, doc_key: str, article: str, name: str = "") -> list[dict[str, Any]]:
        """조문과 그 아래 항·호에 붙은 소관기관 회신. 장부는 (규정 키, 조)로, 기관이 넣은 답변은 (규정 이름, 조)로 찾는다."""
        if not doc_key or not article:
            return []
        base = f"{doc_key}/{article}"
        own = self._replies.for_article(name, article) if self._replies else []
        return [h for h in self._certified_replies() if h["unit_key"] == base or h["unit_key"].startswith(base + "/")] + own

    def has_agency_replies(self) -> bool:
        return bool(self._replies and self._replies.rows()) or bool(self._certified_replies())

    def _certified_replies(self) -> list[dict[str, Any]]:
        snap = self._acquire_snapshot()
        try:
            with snap.conn_lock:
                rows = snap.conn.execute("SELECT doc_json FROM view_docs WHERE state = 'certified_g' ORDER BY rowid ASC").fetchall()
            docs = [json.loads(r[0]) for r in rows]
            units = {k: snap.ledger.by_key.get(k) for k in {str(d.get("unit_key") or "") for d in docs}}
        finally:
            snap.release()
        out = []
        for d in docs:
            uk = str(d.get("unit_key") or "")
            if _is_user_material(uk):
                continue  # material the user certified is not a ministry's reply
            unit = units.get(uk) or {}
            item = {
                "kind": "tag", "state": "certified_g", "certified": True, "tag_id": str(d.get("tag_id") or ""),
                "identity": str(d.get("identity") or ""), "category": d.get("category"), "unit_key": uk,
                "unit_sha": unit.get("sha"), "source": str(d.get("source") or ""),
                "target": _unit_source_label(unit) if unit else uk, "title": str(unit.get("title") or ""),
                "agency_cite": str(d.get("agency_cite") or d.get("cite") or ""),
                "source_cite": str(d.get("source_cite") or ""), "fields": d.get("fields") or {},
            }
            if is_local_item(d, unit or None, batch_name="governance"):
                item["region"] = extract_item_region(d, unit or None)
            out.append(item)
        return out

    def search_agency_replies(self, query: str, k: int = 5) -> list[dict[str, Any]]:
        """확정된 소관기관 공식 회신만 두 글자 낱말 조각(BM25)으로 찾는다. 질문의 절반도 겹치지 않는 회신은 버린다."""
        terms = set(source_search.tokens(query).split())
        docs = self._certified_replies() + (self._replies.rows() if self._replies else [])
        if not terms or not docs:
            return []
        bags = [Counter(source_search.tokens(f"{d['target']} {d['title']} {d['agency_cite']} {d['source_cite']}").split()) for d in docs]
        avg = sum(b.total() for b in bags) / len(bags)
        idf = {t: math.log(1 + (len(bags) - df + 0.5) / (df + 0.5)) for t in terms for df in [sum(t in b for b in bags)]}
        weight = sum(idf.values())
        scored = []
        for d, b in zip(docs, bags):
            if sum(idf[t] for t in terms if t in b) < weight * 0.4:
                continue
            scored.append((sum(idf[t] * b[t] * 2.2 / (b[t] + 1.2 * (0.25 + 0.75 * b.total() / avg)) for t in terms), d))
        scored.sort(key=lambda x: -x[0])
        return [d for _, d in scored[:k]]

    def digests_for_unit(self, unit_key: str, *, limit: int = 5) -> list[dict[str, Any]]:
        """특정 근거 단위(unit_key)에 연결된 승격 digest 목록을 조회한다."""
        snap = self._acquire_snapshot()
        try:
            if snap.digest_count <= 0:
                return []
            uk = str(unit_key or "").strip()
            if not uk or cg.is_non_binding_key(uk):
                return []
            with snap.conn_lock:
                rows = snap.conn.execute(
                    "SELECT doc_json FROM digest_docs WHERE source_key = ? ORDER BY CASE state WHEN 'certified_g' THEN 0 ELSE 1 END, rowid ASC LIMIT ?",
                    (uk, max(1, min(int(limit), 20))),
                ).fetchall()
            out: list[dict[str, Any]] = []
            for (djson,) in rows:
                d = json.loads(djson)
                if d.get("state") in ("reviewed", "certified_g") and d.get("non_binding") is not True:
                    out.append(self._format_digest_hit(d))
            return out
        finally:
            snap.release()

    @staticmethod
    def _format_digest_hit(
        d: dict[str, Any],
        *,
        score: float | None = None,
        cover: float | None = None,
    ) -> dict[str, Any]:
        state = str(d.get("state") or "")
        hit: dict[str, Any] = {
            "kind": "digest",
            "digest_id": d.get("digest_id", ""),
            "identity": d.get("identity", ""),
            "state": state,
            "state_label": STATE_LABEL.get(state, state),
            "certified": state in ("reviewed", "certified_g"),
            "layer": d.get("layer", "normative"),
            "digest_kind": d.get("kind", ""),
            "title": d.get("title", ""),
            "body": d.get("body", ""),
            "unit_key": d.get("source_key", ""),
            "cite": d.get("quote", ""),
            "agency_ref": d.get("agency_ref", ""),
            "reviewed_by": d.get("reviewed_by", ""),
            "tags": list(d.get("tags") or []),
            "related": list(d.get("related") or []),
            "normative_isolated": True,
        }
        if score is not None:
            hit["score"] = score
        if cover is not None:
            hit["cover"] = cover
        return hit

    def search_press_context(
        self,
        query: str,
        k: int = 5,
        *,
        include_stubs: bool = False,
        agency: str | None = None,
        target_key: str | None = None,
    ) -> list[dict[str, Any]]:
        """비구속 보충 컨텍스트(PRESS) 전용 테이블(press_fts) 및 승격 press 정본에서 보도자료를 조회한다."""
        hits: list[dict[str, Any]] = []
        seen_uks: set[str] = set()
        snap = self._acquire_snapshot()
        try:
            if snap.press_count > 0:
                with snap.conn_lock:
                    for h in _get_press_ingest().search_press_sqlite(
                        snap.conn,
                        query,
                        k=k,
                        include_stubs=include_stubs,
                        agency=agency,
                        target_key=target_key,
                    ):
                        uk = str(h.get("unit_key") or "")
                        if uk and uk not in seen_uks:
                            seen_uks.add(uk)
                            hits.append(h)
        finally:
            snap.release()
        if self._canonical is not None and len(hits) < k:
            for h in self._canonical.search_tier4(
                query,
                k=k,
                include_stubs=include_stubs,
                agency=agency,
                target_key=target_key,
            ):
                uk = str(h.get("unit_key") or "")
                if uk and uk not in seen_uks:
                    seen_uks.add(uk)
                    hits.append(h)
                if len(hits) >= k:
                    break
        return hits[:k]

    def get_press_context(self, unit_key: str) -> dict[str, Any] | None:
        """비구속 보도자료 1건(PRESS:<news_item_id>/<loc> 또는 PRESS:<news_item_id>)의 원문·메타를 조회한다."""
        snap = self._acquire_snapshot()
        try:
            if snap.press_count > 0:
                with snap.conn_lock:
                    res = _get_press_ingest().get_press_sqlite(snap.conn, unit_key)
                    if res is not None:
                        return res
        finally:
            snap.release()
        if self._canonical is not None:
            return self._canonical.get_tier4(unit_key)
        return None

    def press_context_for_node(
        self,
        node: str,
        *,
        limit: int = 5,
        include_stubs: bool = False,
    ) -> list[dict[str, Any]]:
        """특정 규범 노드에 연결된 보충 보도자료 컨텍스트를 조회한다."""
        snap = self._acquire_snapshot()
        try:
            if snap.press_count <= 0:
                return []
            with snap.conn_lock:
                resolved = snap.graph.resolve_node(node, include_non_binding=False) or node
                return _get_press_ingest().list_press_by_target_sqlite(
                    snap.conn,
                    resolved,
                    limit=limit,
                    include_stubs=include_stubs,
                )
        finally:
            snap.release()

    def search_interp(
        self,
        query: str,
        k: int = 5,
        *,
        authority_tier: str | None = None,
        law_key: str | None = None,
        article_key: str | None = None,
        batches: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """행정청 공식 유권해석층(Tier 3 · interp / expc_fts)에서 법령해석례를 조회한다(규범층 view와 완전 분리)."""
        hits: list[dict[str, Any]] = []
        seen_docs: set[str] = set()
        snap = self._acquire_snapshot()
        try:
            if snap.interp_count > 0:
                with snap.conn_lock:
                    for h in _get_expc_ingest().search_expc_sqlite(
                        snap.conn,
                        query,
                        k=k,
                        authority_tier=authority_tier,
                        law_key=law_key,
                        article_key=article_key,
                    ):
                        dk = str(h.get("doc_key") or "")
                        if dk and dk not in seen_docs:
                            seen_docs.add(dk)
                            badge, pol = interp_authority_badge(h.get("authority_tier"), h.get("holdings"))
                            enriched = dict(h)
                            enriched["tier"] = 3
                            enriched["batch"] = "governance"
                            enriched["authority_badge"] = badge
                            enriched["holding_polarity"] = pol
                            enriched["overwrites_normative"] = False
                            hits.append(enriched)
        finally:
            snap.release()
        if self._canonical is not None:
            for h in self._canonical.search_tier3(
                query,
                k=k,
                authority_tier=authority_tier,
                law_key=law_key,
                article_key=article_key,
                batches=batches,
            ):
                dk = str(h.get("doc_key") or "")
                if dk and dk not in seen_docs:
                    seen_docs.add(dk)
                    hits.append(h)
        hits.sort(key=lambda r: (float(r.get("bm25", 0.0)), -int(r.get("authority_rank", 0)), str(r.get("doc_key", ""))))
        return hits[:k]

    def lookup_interp_by_law(
        self,
        law_or_article_key: str,
        *,
        limit: int = 20,
        authority_tier: str | None = None,
        batches: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """법령/조문 키(LAW:<id> 또는 LAW:<id>/제N조)에 양방향 연결된 공식 유권해석을 조회한다."""
        hits: list[dict[str, Any]] = []
        seen_docs: set[str] = set()
        snap = self._acquire_snapshot()
        try:
            if snap.interp_count > 0:
                with snap.conn_lock:
                    for h in _get_expc_ingest().lookup_interpretations_by_law(
                        snap.conn,
                        law_or_article_key,
                        limit=limit,
                        authority_tier=authority_tier,
                    ):
                        dk = str(h.get("doc_key") or "")
                        if dk and dk not in seen_docs:
                            seen_docs.add(dk)
                            badge, pol = interp_authority_badge(h.get("authority_tier"), h.get("holdings"))
                            enriched = dict(h)
                            enriched["tier"] = 3
                            enriched["batch"] = "governance"
                            enriched["authority_badge"] = badge
                            enriched["holding_polarity"] = pol
                            enriched["overwrites_normative"] = False
                            hits.append(enriched)
        finally:
            snap.release()
        if self._canonical is not None:
            for h in self._canonical.lookup_tier3_by_law(
                law_or_article_key,
                limit=limit,
                authority_tier=authority_tier,
                batches=batches,
            ):
                dk = str(h.get("doc_key") or "")
                if dk and dk not in seen_docs:
                    seen_docs.add(dk)
                    hits.append(h)
        return hits[:limit]

    def get_canonical_evidence(self, unit_key: str) -> dict[str, Any] | None:
        """기본 장부에 없는 Tier 2 승격 정본(LAW/G24/BOKJI/ORDIN) 또는 결정론 브리지 링크를 지연 조회한다."""
        if self._canonical is not None:
            doc = self._canonical.get_normative_unit(unit_key)
            if doc is not None:
                return doc
        uk = str(unit_key or "").strip()
        if uk.startswith("LAW:") and self._bridges is not None and self._bridges.available:
            ad_lbls, fm_lbls = self._bridges.format_compact_labels(
                uk, max_admrul=5, max_forms=5, max_label_chars=80
            )
            if ad_lbls or fm_lbls:
                return {
                    "unit_key": uk,
                    "canonical_batch": "deterministic_bridges",
                    "kind": "bridge_summary",
                    "related_admrul": ad_lbls,
                    "related_forms": fm_lbls,
                    "note": "조문 원문 태그는 미수록이나, deterministic_bridges에 연결된 하위 행정규칙·별지서식 링크입니다.",
                }
        return None

    def search_4tier(
        self,
        query: str,
        *,
        k: int = 8,
        tier1_k: int | None = None,
        tier2_k: int | None = None,
        tier3_k: int | None = None,
        tier4_k: int | None = 3,
        region: str | None = None,
        include_context: bool = False,
        include_digests: bool = False,
        digest_k: int = 3,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        batches: list[str] | None = None,
        registry: EvidenceRegistry | None = None,
        session_id: str = "default",
        log: str | Path | None = None,
    ) -> dict[str, Any]:
        """AutoRAG 2.0 4계층 권위 통합 조회 + 저용량 모델용 초경량 팩트카드(토큰 예산 엄수).

        계층 순서 불변식:
          - Tier 1 ([공식회신/법령규범]): 기본 원장의 certified_g · reviewed · 법령 규범층 view/ledger
          - Tier 2 ([검증태그정본]): 승격 checked 태그 정본 (조례·지자체 항목은 region 지정 시에만 일치 지역 노출)
          - Tier 3 ([법제처해석 Positive/Negative/Conditional]): 행정청 해석층(비규범, 규범층 덮어쓰기 금지)
          - Tier 4 ([비규범참고·보도자료]): 기본 100% 숨김, include_context=True일 때만 별도 context_only 구획으로 노출
        """
        k_clamped = max(1, min(int(k), MAX_K))
        t1_k = max(1, min(int(tier1_k if tier1_k is not None else min(4, max(2, k_clamped // 2))), MAX_K))
        t2_k = max(1, min(int(tier2_k if tier2_k is not None else min(4, max(2, k_clamped // 2))), MAX_K))
        t3_k = max(1, min(int(tier3_k if tier3_k is not None else min(3, max(2, k_clamped // 3))), MAX_K))
        t4_k = max(1, min(int(tier4_k if tier4_k is not None else 3), 10))
        budget_max = max(MIN_MAX_TOKENS, min(int(max_tokens), MAX_MAX_TOKENS))
        region_clean = str(region or "").strip() or None
        region_invalid = bool(
            (region_clean and not is_valid_region_combo(region_clean))
            or _query_has_invalid_region_pair(query)
        )
        effective_region = None if region_invalid else region_clean

        # --- Tier 1: 기본 인증 원장·법령 규범층 ---
        snap = self._acquire_snapshot()
        try:
            raw_t1, tag_ids_snap, unit_keys_snap, ver_snap = self._rank_with_snapshot(
                snap, query, k=min(MAX_K, max(t1_k * 3, 12))
            )
            t1_filtered: list[dict[str, Any]] = []
            t1_local_filtered = 0
            hidden_local: list[tuple[str, str]] = []
            for r in raw_t1:
                uk = str(r.get("unit_key") or "")
                ldoc = snap.ledger.by_key.get(uk) if uk else None
                if is_local_item(r, ldoc, batch_name="governance"):
                    ireg = extract_item_region(r, ldoc)
                    if not effective_region or not region_matches(effective_region, ireg):
                        t1_local_filtered += 1
                        if not region_clean:
                            hidden_local.append((
                                str((ldoc or {}).get("law_name") or r.get("source") or ""),
                                f"{_tier1_item_text(r)} {(ldoc or {}).get('text') or ''}",
                            ))
                        continue
                    r = dict(r)
                    if ireg:
                        r["region"] = ireg
                r = dict(r)
                if _is_user_material(uk) and not r.get("region") and (word := _read_user_region(r, ldoc)[1]):
                    r["region_unsure"] = word
                r["tier"] = 1
                r["authority_badge"] = _tier1_badge(r, ldoc)
                r["_unit_text"] = f"{(ldoc or {}).get('law_name') or ''} {(ldoc or {}).get('text') or ''}"
                r["batch"] = "governance"
                t1_filtered.append(r)
        finally:
            snap.release()

        # Tier 1 관련성 관문(21사이클): 공식회신 등급이 점수를 무시하고 무관 질의의 상위를 잠식하지 않도록
        # (1) 회신 대기·기각 등 비권위 상태 제외 (2) 내용어 피복률 하한 (3) 최고점 대비 상대 점수 하한
        # (4) 질의에 법령명이 있으면 그 법령 카드만 통과 (5) 같은 unit_key의 원문 중복 제거
        t1_filtered = _tier1_relevance_gate(query, t1_filtered)

        # Tier 1 내부 정렬: 관련성 밴드 > certified_g > reviewed > checked > 기타 규범(원문 포함), 동일 등급 내 score 순
        t1_best = max((float(it.get("score") or 0.0) for it in t1_filtered), default=0.0)

        def _t1_rank_key(item: dict[str, Any]) -> tuple[int, int, float]:
            strong = float(item.get("_t1_cover") or 0.0) >= TIER1_STRONG_COVER
            band = 0 if (strong or float(item.get("score") or 0.0) >= t1_best * 0.6) else 1
            st = str(item.get("state") or "")
            if st == "certified_g":
                pri = 0
            elif st == "reviewed":
                pri = 1
            elif st == "checked":
                pri = 2
            elif item.get("kind") == "source_text":
                pri = 3
            else:
                pri = 4
            return (band, pri, -float(item.get("score") or 0.0))

        t1_filtered.sort(key=_t1_rank_key)
        # 지역 명시 + 법령명 앵커 없음(22사이클): 범용 어휘만의 질의에서 전국 Tier 1이 지역 Tier 2 슬롯을 잠식하지 않도록 조정
        if region_clean and not _query_law_anchors(query):
            generic_only = _tier1_is_generic_only(query)
            balanced_t1: list[dict[str, Any]] = []
            national_units: list[str] = []  # a reply and the text it answers about count as one
            for it in t1_filtered:
                if it.get("region"):
                    balanced_t1.append(it)
                elif (
                    not generic_only and not _names_other_province(str(it.get("source") or ""), effective_region)
                    and _national_card_fits_regional_query(query, it)
                ):
                    uk = str(it.get("unit_key") or "")
                    if uk not in national_units:
                        national_units.append(uk)
                    if national_units.index(uk) < TIER1_REGIONAL_MAX_NONLOCAL:
                        balanced_t1.append(it)
            t1_items = balanced_t1[:t1_k]
            limited_by_count = len(balanced_t1) > t1_k or len(national_units) > TIER1_REGIONAL_MAX_NONLOCAL
        else:
            t1_items = t1_filtered[:t1_k]
            limited_by_count = len(t1_filtered) > t1_k

        # --- Tier 2: 검증 태그 정본 (checked + 지역 격리) ---
        t2_items: list[dict[str, Any]] = []
        t2_meta: dict[str, Any] = {
            "local_isolated": not bool(effective_region),
            "region": region_clean,
            "filtered_local_count": t1_local_filtered,
            "skipped_local_batches": [],
            "queried_batches": [],
        }
        if region_invalid:
            t2_meta["invalid_region_combo"] = True
        t2_fetch_k = min(6, max(t2_k, k_clamped - len(t1_items))) if effective_region else t2_k
        if self._canonical is not None:
            raw_t2, reg_meta = self._canonical.search_tier2(
                query,
                k=t2_fetch_k,
                region=effective_region,
                batches=batches,
            )
            hidden_local.extend(reg_meta.get("hidden_local") or [])
            limited_by_count = limited_by_count or bool(reg_meta.get("limited_by_count"))
            t1_idents = {str(r.get("identity") or "") for r in t1_items if r.get("identity")}
            for item in raw_t2:
                ident = str(item.get("identity") or "")
                if ident and ident in t1_idents:
                    continue
                t2_items.append(item)
            t2_meta = {
                "local_isolated": bool(reg_meta.get("local_isolated", not bool(effective_region))),
                "region": region_clean,
                "filtered_local_count": t1_local_filtered + int(reg_meta.get("filtered_local_count", 0)),
                "skipped_local_batches": list(reg_meta.get("skipped_local_batches") or []),
                "queried_batches": list(reg_meta.get("queried_batches") or []),
            }
            if region_invalid or reg_meta.get("invalid_region_combo"):
                t2_meta["local_isolated"] = True
                t2_meta["invalid_region_combo"] = True
        if batches:
            t2_meta["batches_filtered"] = True
            known = self._canonical.batches if self._canonical is not None else {}
            extra = [b for b in dict.fromkeys(batches) if b != "deterministic_bridges" and not (b in known and known[b].available)]
            t2_meta["unknown_batches"] = [b for b in extra if b not in known]
            t2_meta["missing_batches"] = [b for b in extra if b in known]

        # --- Tier 2 보강: 태그 행이 없는 위임 조문도 bridges.sqlite에서 직접 스탠드얼론 브리지 카드로 서빙 ---
        if not region_clean and (not batches or "deterministic_bridges" in batches):
            sa_item = self._standalone_admrul_bridge_item(query, t2_items)
            if sa_item is not None:
                t2_items.insert(0, sa_item)

        # Only a yes/no goes out: never which municipality or what the hidden row says
        if not region_clean and not region_invalid and _hidden_local_relevant(query, hidden_local, t1_items + t2_items):
            t2_meta["local_hint"] = LOCAL_HINT_NOTICE
        elif effective_region and _is_ambiguous_region(effective_region):
            t2_meta["ambiguous_region"] = True
            t2_meta["local_hint"] = AMBIGUOUS_REGION_NOTICE

        named = _region_words(query)
        if named and not region_clean:
            t2_meta["query_region"] = " ".join(dict.fromkeys(named))
        if region_clean:
            r_prov, r_locs = _parse_region(region_clean)
            if (not r_prov and not r_locs) or (
                r_locs - _ALL_KNOWN_LOCALITIES and not any(it.get("region") for it in t1_items + t2_items)
            ):
                t2_meta["unknown_region"] = True

        # --- Tier 3: 행정청 해석층 (interp · 비규범) ---
        t3_items = self.search_interp(query, k=t3_k * 2 if (effective_region or region_invalid) else t3_k, batches=batches)
        if (effective_region or region_invalid) and t3_items:
            t3_filtered: list[dict[str, Any]] = []
            for h in t3_items:
                title = str(h.get("title") or "").strip()
                prefix = title.split("-", 1)[0].strip() if "-" in title else ""
                if prefix and len(prefix) <= 30:
                    h_prov, h_locs = _parse_region(prefix)
                    if (h_prov is not None or h_locs) and (region_invalid or not region_matches(effective_region, prefix)):
                        continue
                t3_filtered.append(h)
                if len(t3_filtered) >= t3_k:
                    break
            t3_items = t3_filtered

        # --- Tier 4: 비규범 참고층 (context_only PRESS — 기본 100% 숨김) ---
        t4_items: list[dict[str, Any]] = []
        if include_context:
            t4_items = self.search_press_context(query, k=t4_k)

        # --- 근거 ID 발급: [eN]은 Tier 1~2 규범/검증 태그 전용, [iN]은 Tier 3 해석층, [cN]은 Tier 4 참고층 ---
        normative_candidates = list(t1_items) + list(t2_items)
        if registry is not None:
            query_id, issued = registry.issue(normative_candidates, session_id=session_id)
        else:
            query_id = "q1"
            issued = {}
            for idx_n, res in enumerate(normative_candidates, 1):
                res["ref"] = f"e{idx_n}"
                issued[res["ref"]] = res

        for idx_i, h in enumerate(t3_items, 1):
            h["ref"] = f"i{idx_i}"
        for idx_c, c in enumerate(t4_items, 1):
            c["ref"] = f"c{idx_c}"

        # --- 초경량 팩트카드 패킹 + 토큰 예산 엄수 (Tier 1 > Tier 2 > Tier 3 > 별도 Tier 4) ---
        packed_results: list[dict[str, Any]] = []
        packed_context: list[dict[str, Any]] = []
        dropped_by_budget = 0
        used_tokens = 2  # JSON 배열 오버헤드 '[]'

        form_intent = bool(_FORM_INTENT_RE.search(query or ""))

        def _try_pack(
            raw_item: dict[str, Any],
            tier: int,
            target_list: list[dict[str, Any]],
            cap: int,
            *,
            wide_quote: bool = False,
        ) -> bool:
            nonlocal used_tokens, dropped_by_budget
            law_nm = _extract_law_name_for_bridge(raw_item) if tier == 2 else ""
            # 핵심 카드(각 계층 1순위·Tier 1 공식회신·Tier 3 해석 결론·Tier 4)는 220자까지 넓혀 1회 호출 완결성을 높인다.
            # 보조 카드는 110자 기본 사다리로 묶어 타 배치·계층 예산 잠식을 막는다.
            if wide_quote:
                form_ladder = (
                    (120, 220, 2, 44),
                    (115, 175, 2, 44),
                    (115, 110, 2, 44),
                    (80, 76, 2, 44),
                    (52, 48, 2, 40),
                    (52, 48, 1, 36),
                )
                base_ladder = ((120, 220), (115, 175), (115, 110), (80, 76), (52, 48))
            else:
                form_ladder = (
                    (115, 110, 2, 44),
                    (80, 76, 2, 44),
                    (52, 48, 2, 40),
                    (52, 48, 1, 36),
                )
                base_ladder = ((115, 110), (80, 76), (52, 48))
            # 서식·행정규칙을 묻는 질의는 브리지 라벨이 핵심 답이므로, 축약 크기의 라벨 카드를 라벨 없는 큰 카드보다 먼저 시도
            if tier == 2 and form_intent and self._bridges is not None and self._bridges.available:
                for f_ch, q_ch, n_lbl, lbl_ch in form_ladder:
                    card = _build_fact_card(raw_item, query, tier=tier, fact_chars=f_ch, quote_chars=q_ch)
                    ad_lbls, fm_lbls = self._bridges.format_compact_labels(
                        card.get("unit_key"), law_name=law_nm, query=query,
                        max_admrul=n_lbl, max_forms=n_lbl, max_label_chars=lbl_ch,
                    )
                    if not (ad_lbls or fm_lbls):
                        break
                    if ad_lbls:
                        card["related_admrul"] = ad_lbls
                    if fm_lbls:
                        card["related_forms"] = fm_lbls
                    e_cost = estimate_json_tokens(card) + 1
                    if used_tokens + e_cost <= cap:
                        target_list.append(card)
                        used_tokens += e_cost
                        return True
            for f_ch, q_ch in base_ladder:
                card = _build_fact_card(raw_item, query, tier=tier, fact_chars=f_ch, quote_chars=q_ch)
                if tier == 2 and self._bridges is not None and self._bridges.available:
                    ad_lbls, fm_lbls = self._bridges.format_compact_labels(
                        card.get("unit_key"),
                        law_name=law_nm,
                        query=query,
                        max_admrul=2,
                        max_forms=2,
                        max_label_chars=44,
                    )
                    if ad_lbls or fm_lbls:
                        enriched = dict(card)
                        if ad_lbls:
                            enriched["related_admrul"] = ad_lbls
                        if fm_lbls:
                            enriched["related_forms"] = fm_lbls
                        e_cost = estimate_json_tokens(enriched) + 1
                        if used_tokens + e_cost <= cap:
                            target_list.append(enriched)
                            used_tokens += e_cost
                            return True
                cost = estimate_json_tokens(card) + 1
                if used_tokens + cost <= cap:
                    target_list.append(card)
                    used_tokens += cost
                    return True
            dropped_by_budget += 1
            return False

        # 충분한 예산(>=600 tok)에서는 Tier 1 우선권을 유지하면서도 Tier 2·Tier 3(해석층)에 최소 슬롯을 예약,
        # 잔여 예산은 Tier 1 -> Tier 2 -> Tier 3 순으로 자동 이월한다. 초저예산(<600 tok)은 Tier 1부터 순수 우선 배정.
        ctx_cap = min(budget_max // 4, 260) if (include_context and t4_items) else 0
        main_cap = max(MIN_MAX_TOKENS, budget_max - ctx_cap) if ctx_cap else budget_max

        if main_cap >= TIER_RESERVE_MIN_BUDGET and (t2_items or t3_items):
            t3_reserve = min(int(main_cap * 0.25), 290) if t3_items else 0
            if t3_items:
                # 저예산에서도 해석층 최소 1장이 실제로 들어가도록 가장 작은 카드 비용 이상을 예약(본문 35% 상한)
                t3_min = estimate_json_tokens(_build_fact_card(t3_items[0], query, tier=3, fact_chars=52, quote_chars=48)) + 1
                t3_reserve = min(max(t3_reserve, t3_min), int(main_cap * 0.35))
            t2_reserve = min(int(main_cap * 0.30), 360) if t2_items else 0
            t1_cap = max(MIN_MAX_TOKENS, main_cap - t2_reserve - t3_reserve)
            t2_cap = max(t1_cap, main_cap - t3_reserve)
        else:
            t1_cap = main_cap
            t2_cap = main_cap

        for i_t1, item in enumerate(t1_items):
            _try_pack(item, 1, packed_results, t1_cap, wide_quote=(i_t1 == 0 or item.get("state") == "certified_g"))
        for i_t2, item in enumerate(t2_items):
            _try_pack(item, 2, packed_results, t2_cap, wide_quote=(i_t2 < 2))
        for i_t3, item in enumerate(t3_items):
            _try_pack(item, 3, packed_results, main_cap, wide_quote=(i_t3 == 0))

        if include_context and t4_items:
            for i_t4, item in enumerate(t4_items):
                _try_pack(item, 4, packed_context, budget_max, wide_quote=(i_t4 == 0))

        # 수학적 예산 상한 최종 검증 (직렬화 오버헤드까지 포함해 used_tokens <= budget_max 절대 보장)
        def _actual_cards_tokens() -> int:
            return estimate_json_tokens(packed_results) + (estimate_json_tokens(packed_context) if packed_context else 0)

        while _actual_cards_tokens() > budget_max:
            if packed_context:
                packed_context.pop()
                dropped_by_budget += 1
            elif packed_results:
                packed_results.pop()
                dropped_by_budget += 1
            else:
                break
        final_tokens = _actual_cards_tokens()
        if registry is not None:
            shown_refs = {c.get("ref") for c in packed_results}
            registry.revoke([r for r in issued if r not in shown_refs], session_id, query_id)

        shown_items = {c.get("ref"): c for c in packed_results}
        missing_terms, subject_level = _missing_core_terms(query, [
            f"{_tier1_item_text(it)} {it.get('_unit_text') or ''} {it.get('answer_summary') or ''} {it.get('holdings') or ''} "
            f"{shown_items[it['ref']].get('related_admrul') or ''} {shown_items[it['ref']].get('related_forms') or ''}"
            for it in (*t1_items, *t2_items, *t3_items) if it.get("ref") in shown_items
        ] + [f"{it.get('title') or ''} {it.get('body') or it.get('snippet') or ''}" for it in t4_items], [str(c.get("source") or "") for c in packed_results]) if packed_results else ([], "ok")

        tier_counts = {
            "tier1_normative": sum(1 for c in packed_results if c["tier"] == 1),
            "tier2_checked": sum(1 for c in packed_results if c["tier"] == 2),
            "tier3_interp": sum(1 for c in packed_results if c["tier"] == 3),
            "tier4_context": len(packed_context),
        }

        payload: dict[str, Any] = {
            "query": query,
            "query_id": query_id,
            "session_id": session_id,
            "results": packed_results,
            "tier_counts": tier_counts,
            "missing_terms": missing_terms,
            "subject_missing": subject_level == "absent",
            "subject_unsure": subject_level == "unsure",
            "limited_by_count": limited_by_count,
            "include_context": bool(include_context),
            "region_isolation": {
                **t2_meta,
                "notice": REGION_ISOLATION_NOTICE,
            },
            "token_budget": {
                "max_tokens": budget_max,
                "used_tokens": final_tokens,
                "dropped_by_budget": dropped_by_budget,
                "within_budget": final_tokens <= budget_max,
            },
            "canonical_status": self.canonical_status(),
            "disclaimer": DISCLAIMER,
        }
        if tier_counts["tier3_interp"] > 0:
            payload["interp_notice"] = TIER3_INTERP_NOTICE
        if include_context:
            payload["context_only"] = packed_context
            payload["context_only_notice"] = PRESS_NOTICE_FALLBACK
        if include_digests and self.digest_count > 0:
            dhits = self.search_digests(query, k=min(int(digest_k), 10))
            if dhits:
                payload["digests"] = dhits
                payload["digests_notice"] = DIGEST_NOTICE

        if log:
            entry = {
                "at": datetime.now(KST).isoformat(timespec="seconds"),
                "version": ver_snap,
                "mode": "4tier",
                "session_id": session_id,
                "query_id": query_id,
                "query": query,
                "region": region_clean,
                "include_context": bool(include_context),
                "tier_counts": tier_counts,
                "tag_rank": tag_ids_snap,
                "unit_rank": unit_keys_snap,
                "shown": [(c.get("ref"), c.get("unit_key") or c.get("doc_key"), f"T{c.get('tier')}") for c in packed_results],
            }
            with self._log_lock:
                cg.append_jsonl_locked(log, entry)
        return payload

    def graph_neighbors(
        self,
        node: str,
        *,
        hops: int = 1,
        rel: str | None = None,
        min_confidence: str = graph.CONFIDENCE_INFERRED,
        limit: int = 10,
        include_non_binding: bool = False,
    ) -> dict[str, Any]:
        """특정 노드의 1~2홉 연계 이웃을 초저토큰 형식으로 조회한다(핫리로드 지원, 기본 PRESS 제외)."""
        snap = self._acquire_snapshot()
        try:
            with snap.conn_lock:
                return snap.graph.neighbors(
                    node,
                    hops=hops,
                    rel=rel,
                    min_confidence=min_confidence,
                    limit=limit,
                    include_non_binding=include_non_binding,
                )
        finally:
            snap.release()

    def graph_shortest_path(
        self,
        source: str,
        target: str,
        *,
        min_confidence: str = graph.CONFIDENCE_INFERRED,
        max_hops: int = 6,
    ) -> dict[str, Any]:
        """제도·선행조건·근거 조문 간 신뢰도 가중 최단 경로를 탐색한다(핫리로드 지원)."""
        snap = self._acquire_snapshot()
        try:
            with snap.conn_lock:
                return snap.graph.shortest_path(
                    source,
                    target,
                    min_confidence=min_confidence,
                    max_hops=max_hops,
                )
        finally:
            snap.release()

    def graph_god_nodes(
        self,
        *,
        limit: int = 10,
        kinds: list[str] | None = None,
        min_confidence: str = graph.CONFIDENCE_INFERRED,
        include_communities: bool = True,
    ) -> dict[str, Any]:
        """핵심 허브 법령·제도(God Nodes) 및 연계 커뮤니티 요약을 반환한다(핫리로드 지원)."""
        snap = self._acquire_snapshot()
        try:
            with snap.conn_lock:
                return snap.graph.god_nodes(
                    limit=limit,
                    kinds=kinds,
                    min_confidence=min_confidence,
                    include_communities=include_communities,
                )
        finally:
            snap.release()


_ARTICLE_NO_RE = re.compile(r"제\s*(\d+)\s*조(?:의\s*(\d+))?")
_LAW_WITH_ARTICLE_RE = re.compile(r"([가-힣ㆍ·]*[가-힣]법)(?:률)?(?:\s*시행령|\s*시행규칙)?[」』\s]*제\s*\d+\s*조")
# Calendar dates are left out: the same date is written many ways (2026년 1월 1일, 2026-01-01)
_DATE_RE = re.compile(r"(?:\d{4}\s*년\s*)?\d{1,2}\s*월\s*\d{1,2}\s*일|\d{4}\s*년(?:\s*\d{1,2}\s*월)?")
_AMOUNT_RE = re.compile(
    r"((?:\d[\d,]*(?:\.\d+)?\s*[조억만천백]+\s*)*\d[\d,]*(?:\.\d+)?\s*[조억만천백]*)\s*"
    r"(원|퍼센트|%|개월|월|일|년|주(?!택)|시간|세(?!대))"
)
_AMOUNT_PART_RE = re.compile(r"(\d[\d,]*(?:\.\d+)?)\s*([조억만천백]*)")
_SMALL_SCALE = {"백": 100, "천": 1_000}
_BIG_SCALE = {"만": 10_000, "억": 10**8, "조": 10**12}
# unit -> (canonical unit, multiplier)
_AMOUNT_UNIT = {"퍼센트": ("%", 1), "월": ("개월", 1), "년": ("개월", 12), "주": ("일", 7)}
_FRACTION_RE = re.compile(r"(?<!\d)(\d{1,6})\s*분의\s*(\d{1,6}(?:\.\d{1,6})?)")
# "소득의 2/3를": read as a fraction only where a date (2/3까지), an article or a quarter cannot stand
_SLASH_FRACTION_RE = re.compile(
    r"(?<![\d./-])(?<!제)(?<!제 )(?P<of>의\s{0,2})?(?<!\d)(?P<num>\d{1,3})\s?/\s?(?P<den>\d{1,3})(?![\d/.-]*\d)"
    r"(?!\s*(?:부터|까지|일|자\b|월|분기|호|조|항|목|쪽|면|차|[(]\s*[월화수목금토일]))"
    r"(?P<after>\s*(?:이상|이하|이내|미만|초과|범위|수준|상당|정도|감면|할인|공제|경감|부담|에\s*(?:해당|상당))|[를을의만씩])?"
)
# "(단위: 만원) 100": a table header gives the unit of the bare numbers that follow it
_UNIT_HEADER_RE = re.compile(r"단위\s*[:：]?\s*([십백천만억]{0,3})\s*(원|퍼센트|%|개월|일|년)")
_BARE_NUMBER_RE = re.compile(r"(?<![\d.,제])(\d{1,3}(?:,\d{3})+|\d{1,15})(?:\.\d+)?(?![\d.,)]*\d)(?=\s|$|[|/),]|이하|이상|미만|초과)")
_NEGATION_RE = re.compile(r"아니|않|못하|없[다는이으]|제외")


def _amounts(text: str) -> dict[tuple[float, str], str]:
    """글 속 '숫자+단위'(금액·기간·비율·나이)를 표기와 무관한 값으로 모은다. 예: 3천5백만원 = 35,000,000원, 100분의 50 = 50%, 1년 = 12개월."""
    out: dict[tuple[float, str], str] = {}
    for m in _AMOUNT_RE.finditer(_DATE_RE.sub(" ", _ARTICLE_NO_RE.sub(" ", text))):
        total = section = 0.0
        for num, scales in _AMOUNT_PART_RE.findall(m.group(1)):
            value = float(num.replace(",", ""))
            for ch in scales:
                if ch in _SMALL_SCALE:
                    value *= _SMALL_SCALE[ch]
                else:
                    total += (section + value) * _BIG_SCALE[ch]
                    section = value = 0.0
            section += value
        unit, factor = _AMOUNT_UNIT.get(m.group(2), (m.group(2), 1))
        out.setdefault(((total + section) * factor, unit), m.group(0).strip())
    for den, num in _FRACTION_RE.findall(text):
        if int(den):
            out.setdefault((round(float(num) * 100 / int(den), 6), "%"), f"{den}분의 {num}")
    headers = list(_UNIT_HEADER_RE.finditer(text))
    for m, following in zip(headers, [*headers[1:], None]):
        scale = 1
        for ch in m.group(1):
            scale *= {"십": 10, **_SMALL_SCALE, **_BIG_SCALE}[ch]
        unit, factor = _AMOUNT_UNIT.get(m.group(2), (m.group(2), 1))
        for bare in _BARE_NUMBER_RE.finditer(text[m.end(): following.start() if following else None]):
            out.setdefault((float(bare.group(0).replace(",", "")) * scale * factor, unit), f"{bare.group(0)}{m.group(1)}{m.group(2)}")
    return out


def _slash_fractions(text: str) -> set[tuple[float, str]]:
    """근거의 '2/3' 꼴 분수를 비율로 읽는다. 날짜·조문·분기일 수 있는 것은 뺀다."""
    return {
        (round(float(m["num"]) * 100 / int(m["den"]), 6), "%")
        for m in _SLASH_FRACTION_RE.finditer(text)
        if (m["of"] or m["after"]) and 0 < int(m["num"]) < int(m["den"])
    }


def _same_quantity_written_otherwise(label: str, evidence: str) -> bool:
    """'삼십일'처럼 근거가 한글 수로 적은 같은 값인지 태그 검사의 환산으로 본다. 단위까지 같아야 한다."""
    want = {(n, unit) for n, unit, _ in cg._quantities(label, lenient=False) if unit}
    return bool(want) and want <= {(n, unit) for n, unit, _ in cg._quantities(evidence, lenient=True)}


def _is_subsequence(short: str, long: str) -> bool:
    it = iter(long)
    return all(ch in it for ch in short)


def _citation_mismatches(body: str, evidence: str, names: list[str]) -> list[str]:
    """문장의 금액·기간, 조문 번호, 조문 앞 법령명이 근거에 없으면 그 사유를 돌려준다."""
    issues: list[str] = []
    known = _amounts(evidence).keys() | _slash_fractions(evidence)
    missing = [label for key, label in _amounts(body).items() if key not in known and not _same_quantity_written_otherwise(label, evidence)]
    if missing:
        issues.append("근거에 없는 숫자: " + ", ".join(missing))
    articles = set(_ARTICLE_NO_RE.findall(evidence))
    wrong = [m.group(0) for m in _ARTICLE_NO_RE.finditer(body) if m.groups(default="") not in articles]
    if wrong:
        issues.append("근거에 없는 조문 번호: " + ", ".join(dict.fromkeys(wrong)))
    flat = re.sub(r"\s+", "", evidence)
    for m in _LAW_WITH_ARTICLE_RE.finditer(body):
        law = m.group(1)
        if law in ("동법", "이법", "본법", "구법", "신법"):
            continue
        # Short names are fine when their letters appear in order in the cited law's own name (도시정비법 → 도시 및 주거환경정비법)
        if not _anchor_in(law, flat) and not (len(law) >= 3 and any(_is_subsequence(law, n) for n in names)):
            issues.append(f"근거와 다른 법령명: {law}")
    return issues


CITATION_NOTICE = (
    "이 검사는 낱말·숫자·조문 번호·부정 표현만 기계로 견줍니다. ok:true는 '기계가 찾은 문제가 없음'일 뿐 "
    "답이 맞다는 보증이 아니므로, 주어·조건·예외가 카드 인용문과 같은지 직접 읽고 확인하세요."
)

# Words too common in administrative text to show what a sentence is about
_CITATION_GENERIC = _TIER1_GENERIC_TOKENS | frozenset({
    "사람", "본인", "누구", "국민", "신청인", "신청자", "신고인", "신고자", "당사자", "담당", "담당자", "기관", "관할", "관청", "행정청",
    "시장", "군수", "구청장", "시도지사", "도지사", "장관", "시청", "군청", "구청", "도청", "주민센터", "행정복지센터", "지자체", "지방자치단체",
    "과태료", "벌금", "과징금", "징역", "벌칙", "처벌", "처분", "위반", "부과", "징수", "납부", "면제", "수수료", "금액", "비용",
    "이하", "이상", "미만", "초과", "범위", "최대", "최소", "정도", "유효기간", "다음", "이전", "이후", "사이", "동안", "지체", "즉시", "바로", "미리",
    "작성", "접수", "통지", "통보", "결정", "처리", "적용", "시행", "실시", "운영", "관리", "이용", "사용", "포함", "제외", "제한", "금지",
    "법률", "조항", "조문", "근거", "내용", "서면", "문서", "자료", "이유", "사유", "정당", "규정", "제도", "업무", "지역", "장소", "시설",
    "가능", "불가능", "원칙", "일부", "전부", "전체", "모두", "각각", "이것", "그것", "이를", "이때", "여기", "우리", "따라서", "또한", "그리고",
    "다만", "하지만", "그러나", "반드시", "직접", "별도", "따로", "다시", "새로", "처음", "함께", "같이", "혼자", "계속", "매년", "매월", "별도로",
})
_CITATION_GENERIC_BY_LEN = sorted((w for w in _CITATION_GENERIC if len(w) >= 2), key=len, reverse=True)
_LAW_WORD_RE = re.compile(r"(?:(?<!방)법|법률|시행령|시행규칙|조례)$")
_HADA_RE = re.compile(
    r"(?:하|되)(?:여|여야|면|며|고|거나|지|지만|는|던|려면|려는|려고|기|도록|였다|나요|므로|였을)?$"
    r"|(?:한|된|할|될|함|됨|해|돼|했|됐|합|됩|했을|됐을)(?:다|다면|니다|서|야|도|요|때)?$"
)
# Words that may be verbs: never used alone to say "the card is about something else"
_VERBISH_RE = re.compile(
    r"(?:다|요|죠|까|면|며|고|서|지|게|히|도록|거나|지만|는데|려는|려고|으로써|[아어여해]야|[긴른린던킨힌친낸뺀운울릴]|.야|[가-힣]려)$"
    r"|(?:받|않|있|없|싶|같|못하)(?:은|는|을|기|아|어)?$"
    r"|(?:^.[은는을]|[기리이니히치키우르내되추꾸]는|[기리이니히치키우르내추꾸](?:어|워))$"
)


def _citation_terms(body: str) -> list[tuple[str, str, bool]]:
    """문장이 무엇에 관한 것인지 보여 주는 낱말 (표기, 범용 낱말을 뗀 부분, 명사가 분명한지)을 모은다."""
    text = _AMOUNT_RE.sub(" ", _DATE_RE.sub(" ", _ARTICLE_NO_RE.sub(" ", body)))
    out: list[tuple[str, str, bool]] = []
    seen: set[str] = set()
    for raw in _WORD_RE.findall(text):
        raw = raw[:30]  # no real word is longer; keeps crafted input cheap
        # Digits, one-syllable nouns with a particle (안에·날을) and negation words say nothing about the subject
        if any(ch.isdigit() for ch in raw) or _HADA_RE.fullmatch(cg.strip_particle(raw)) or re.search(r"^.[에을를은는]$|^(?:않|아니|없|있)", raw):
            continue
        w = cg.strip_particle(re.sub(r"(?<=[가-힣]{2})(?:이?란|에게는?|에는|에서는|부터|까지)$", "", raw))
        hada = _HADA_RE.search(w) if len(w) >= 3 else None
        if hada and hada.start() < 2:  # 대하여·정하는: a one-syllable verb, not a subject
            continue
        noun = w[: hada.start()] if hada and hada.start() >= 2 else w
        verbish = noun == w and not w.endswith(tuple(_CITATION_GENERIC)) and bool(
            _VERBISH_RE.search(raw) or (w == raw or w.endswith(("받", "않", "있", "없"))) and _VERBISH_RE.search(w)
        )
        if verbish or noun in STOP or _LAW_WORD_RE.search(noun):
            continue
        core, prev = noun, ""
        while core != prev:
            prev = core
            for g in _CITATION_GENERIC_BY_LEN:
                if core.endswith(g):
                    core = core[: -len(g)]
                    break
                if core.startswith(g):
                    core = core[len(g):]
                    break
        if len(core) < 2 or core in seen:
            continue
        seen.add(core)
        out.append((noun, core, noun == w))
    return out


def _term_in(noun: str, core: str, flat: str) -> bool:
    if core.lower() in flat or _token_match_score(noun, flat) > 0.0:
        return True
    grams = [core[i:i + 2] for i in range(len(core) - 1)]
    return len(core) >= 4 and sum(g in flat for g in grams) * 2 >= len(grams)


def _evidence_flat(g: dict[str, Any]) -> str:
    """카드의 법령명·제목·지역·인용문·요약 칸을 이어 붙여 공백 없이 정규화한다."""
    parts = [g.get(k) for k in ("source", "title", "human_key", "region", "text", "cite", "source_cite", "agency_cite", "unit_key")]
    return _flat_norm(" ".join(str(p) for p in [*parts, *(g.get("fields") or {}).values()] if p))


@lru_cache(maxsize=512)
def _flat_norm(text: str) -> str:
    return cg.qnorm(text).lower()


def _citation_topic_check(
    body: str, good: list[dict[str, Any]], others: list[dict[str, Any]],
) -> tuple[list[str], list[str], bool]:
    """문장의 핵심 낱말이 인용 카드에 있는지 본다. (문제, 주의, 빠진 낱말 없음)을 돌려준다."""
    terms = _citation_terms(body)
    flat = " ".join(_evidence_flat(g) for g in good)
    missing = [t for t in terms if not _term_in(t[0], t[1], flat)]
    if not missing:
        return [], [], True
    names = ", ".join(t[0] for t in missing[:5])
    if len(missing) < len(terms) or not any(t[2] for t in missing):
        return [], [f"근거 카드에 없는 낱말: {names}: 카드의 어느 말을 바꿔 쓴 것인지 원문 확인"], False
    # A penalty card often names its duty by article number only, so the word may sit in another card of the same law
    laws = {str(g.get("unit_key") or "").split("/")[0] for g in good} - {""}
    same_law = [g for g in others if str(g.get("unit_key") or "").split("/")[0] in laws]
    for g in same_law:
        other = _evidence_flat(g)
        if all(_term_in(t[0], t[1], other) for t in missing):
            return [], [f"'{names}'은(는) 인용한 카드가 아니라 같은 법령의 [{g.get('ref') or '다른 카드'}]에 있음: 두 조문이 이어지는지 확인하고 함께 인용할 것"], False
    return [f"근거 카드에 문장의 핵심 낱말이 하나도 없음({names}): 다른 대상의 근거로 보임. 맞는 카드를 인용하거나 카드에 쓰인 말로 고쳐 쓸 것"], [], False


# Order matters: the first pattern that matches at a position wins
_DONE = r"\s*(?:된|됩|되|돼|좋|무방|괜찮)"
_MODAL_RE = re.compile(
    r"(?P<must2>지\s*(?:않|아니하)(?:으)?면\s*(?:안|아니)\s*[된됩되돼])"
    rf"|(?P<free>지\s*(?:않아|아니하여|아니해)도{_DONE}|(?<![가-힣])안\s*(?:하여|해|내|받아)도{_DONE}|(?:필요|의무)(?:가|는|도|까지)?\s*없)"
    r"|(?P<ban>(?:하여|해|아|어|여)(?:서는|선)\s*(?:아니|안)\s*[된됩되돼]|[할을될낼]?\s*수(?:는|가|도)?\s*없|지\s*(?:못\s*[하한합함]|말아야)|(?:를|을|이|가)?\s*금지\s*(?:한다|된다|합니다|됩니다|하며))"
    rf"|(?P<may>[할을될낼]?\s*수(?:는|가|도)?\s*있|(?<!않아)(?<!니하여)(?<!니해)(?<!안 해)(?<!안해)(?:하여|해|아|어)도{_DONE})"
    r"|(?P<must>(?:하여|해|아|어|여|내)야\s*(?:만\s*)?[한합하해된됩돼])"
    r"|(?P<deny>지(?:는|도)?\s*(?:아니\s*[한합하함]|않[는습아았음]))"
    r"|(?P<affirm>(?:한다|된다|합니다|됩니다|하며|되며|했다|됐다)(?![가-힣]))"
)
_OPPOSITE = {
    "free": {"must"}, "ban": {"must", "may"}, "must": {"ban"}, "may": {"ban"}, "deny": {"affirm"}, "affirm": {"deny"},
}
_MODAL_TEXT = {
    "must": "하여야 한다", "free": "하지 않아도 된다", "ban": "할 수 없다·하여서는 아니 된다", "may": "할 수 있다",
    "deny": "하지 않는다", "affirm": "한다",
}
_OBJECT_RE = re.compile(r"([가-힣]{2,20}?)(?:\([^()]*\))?(?:에게는|에는|을|를|은|는|이|가|도)(?=[\s,)]|$)")
# Exceptions, partial negation and thresholds change what an opposite wording means, so only a warning is safe there
_EXCEPTION_RE = re.compile(r"다만|단,|제외|그러하지\s*아니|외에는|한정|생략|경우에만")
_PARTIAL_RE = re.compile(r"직접|따로|별도|다시|모두|전부|반드시|매번|미리|굳이|추가|중복|만(?=\s)|미만|이상|이하|초과|외에|제외(?:하고|한\s)|다만|아니면|아니라|않으면|않은|아니한|없으면|없는|못한|이미|때까지|전까지")


# "신청할 수 없으면", "받지 못한 자", "낼 수 있도록": the wording sets a condition or modifies a noun, it is not the conclusion
_EMBEDDED_END_RE = re.compile(r"(?:면|은|는|던|을|한|할|된|될|인지|는지|을지|거나|도록|더라도|라도|어도|다고|때)$")
_NOUN_CONCLUSION_RE = re.compile(r"\s*것(?:입니다|이다|이에요|임|으로\s*(?:본|봅|규정|정))")
# "~다고 규정하고 있습니다" reports the conclusion; "~다고 해서", "~다고 하더라도" sets a condition
_REPORTED_RE = re.compile(r"\s*(?:[가-힣]{1,10}(?:에|에서|에는|은|는|이|가)\s*)?(?:규정|명시|안내|설명|정하|정해|정한|적혀|적고|적었|나와|되어|돼|봅|본다|보고|합니다|한다|했|하였|하고)"
                          r"(?![가-힣]{0,6}(?:면|더라도|어도|라도)(?![가-힣]))(?![가-힣]{0,4}\s*(?:경우|때|자[는가은를]))")
_WORD_TAIL_RE = re.compile(r"[가-힣]{0,10}")


def _is_embedded(text: str, end: int) -> bool:
    """end에서 끝난 의무·가능·부정 표현이 결론이 아니라 조건절·관형절 안에 있는지 어절 끝으로 본다."""
    tail = _WORD_TAIL_RE.match(text, end)
    stop = tail.end() if tail else end
    if _REPORTED_RE.match(text, stop) and text[:stop].endswith("다고"):
        return False
    return bool(_EMBEDDED_END_RE.search(text[max(0, end - 3): stop])) and not _NOUN_CONCLUSION_RE.match(text, stop)


@lru_cache(maxsize=512)
def _modal_acts(text: str) -> tuple[tuple[str, str, str, bool], ...]:
    """글에서 (의무·금지·가능·부정 종류, 행위 낱말, 목적어, 조건·관형 꼴인지)를 차례로 뽑는다."""
    out: list[tuple[str, str, str, bool]] = []
    pos = 0
    for m in _MODAL_RE.finditer(text):
        kind = "must" if m.lastgroup == "must2" else str(m.lastgroup)
        # A modal belongs to its own sentence only
        before = re.split(r"[.;/]\s", text[pos:m.start()])[-1]
        pos = m.end()
        tail = re.search(r"(?:([가-힣]{1,20})|\))\s{0,3}$", before)
        verb = (tail.group(1) or "") if tail else ""
        if re.search(r"[을를은는도에]$", verb):  # "신고를 하여야": the act is the object, the verb itself is empty
            verb = ""
        verb = re.sub(r"(?:하여|하|되|할|될|해|한|안)$", "", verb)
        objs = _OBJECT_RE.findall(re.sub(r"\s*등(?=[을이은도]\s)", "", before))
        obj = objs[-1] if objs else ""
        if len(verb) < 2:
            verb = ""
        # "제외한다" says the opposite of "포함한다" about the same thing
        if verb == "제외" and kind in ("deny", "affirm"):
            verb, kind = "포함", "affirm" if kind == "deny" else "deny"
        out.append((kind, verb, obj, _is_embedded(text, m.end())))
    return tuple(out)


def _same_act(a: tuple[str, str, str, bool], b: tuple[str, str, str, bool]) -> bool:
    def same(x: str, y: str) -> bool:
        return bool(x and y) and (x.endswith(y) or y.endswith(x))

    if a[1] and b[1]:
        if not same(a[1], b[1]):
            return False
        # What is included or imposed matters as much as the verb itself
        return a[0] not in ("deny", "affirm") or same(a[2], b[2])
    return same(a[1] or a[2], b[1] or b[2])


def _citation_polarity_check(body: str, good: list[dict[str, Any]], all_terms_found: bool) -> tuple[list[str], list[str]]:
    """같은 행위를 두고 근거와 반대로 말하는지(의무↔면제, 가능↔금지, 포함↔제외) 본다. 확실하지 않으면 주의만 낸다."""
    quotes = [str(g.get(k) or "") for g in good for k in ("agency_cite", "cite", "source_cite", "text") if g.get(k)]
    known = [a for q in dict.fromkeys(quotes) for a in _modal_acts(q)]
    issues: list[str] = []
    warnings: list[str] = []
    for act in _modal_acts(body):
        same = [k for k in known if _same_act(act, k)]
        kinds = {k[0] for k in same}
        clash = kinds & _OPPOSITE[act[0]]
        if not clash or act[0] in kinds:
            continue
        what = act[1] or act[2]
        text = f"'{what}'에 대해 근거는 '{_MODAL_TEXT[sorted(clash)[0]]}'인데 문장은 '{_MODAL_TEXT[act[0]]}'로 씀"
        # "신고하여야 하는 자" still states the duty; other embedded wordings in the source state nothing by themselves
        stated = any(k[0] in clash and (not k[3] or k[0] == "must") for k in same)
        unsure = (
            act[3]
            or not stated
            or not all_terms_found
            or any(_EXCEPTION_RE.search(q) for q in quotes)
            or _PARTIAL_RE.search(_MODAL_RE.sub(" ", body))
            or (act[0] in ("deny", "affirm") and any(re.search(r"아니한|않은|않는|못한|없는", q) for q in quotes))
        )
        if unsure:
            warnings.append(text + ": 예외·조건 때문인지 원문 확인")
        else:
            issues.append(text + ": 뜻이 뒤집힘")
    return issues, warnings


def check_citations(
    answer: str,
    issued: dict[str, dict[str, Any]],
    support_fn: Callable[[str, str], tuple[bool, str]] | None = None,
) -> list[dict[str, Any]]:
    """답의 문장마다 근거 ID([eN]) 유무·발급 여부·상태(rejected/overridden/draft)·내용 지지를 검사한다."""
    if len(answer or "") > MAX_CITATION_ANSWER_CHARS:
        return [{
            "sentence": (answer or "")[:120] + "…",
            "refs": [],
            "ok": False,
            "issues": [f"답변 길이 상한({MAX_CITATION_ANSWER_CHARS}자) 초과"],
        }]
    report: list[dict[str, Any]] = []
    for s in split_sentences(answer):
        # P0-8.4: 동일 문장 내 [e1] 수천 회 반복 입력에 의한 문자열 결합·정규화 증폭 DoS 차단
        refs = list(dict.fromkeys(REF_RE.findall(s)))
        non_normative_refs = _NON_NORMATIVE_REF_RE.findall(s)
        body = _NON_NORMATIVE_REF_RE.sub("", REF_RE.sub("", s)).strip()
        issues: list[str] = []
        warnings: list[str] = []
        if not refs and non_normative_refs:
            issues.append("해석례([iN])·보도자료([cN])만 인용함: 비규범 자료이므로 법령·공식 회신 근거([eN])와 함께 쓰고 해석례·보도자료임을 밝힐 것")
        elif not refs:
            issues.append("근거 ID 없음")
        bad = [r for r in refs if r not in issued]
        if bad:
            issues.append("발급되지 않은 ID: " + ", ".join(bad))
        good = [issued[r] for r in refs if r in issued]
        if good:
            if any(
                g.get("non_binding") is True
                or g.get("source_role") == cg.SOURCE_ROLE_CONTEXT_ONLY
                or g.get("kind") == "press_context"
                or cg.is_non_binding_key(g.get("unit_key"))
                for g in good
            ):
                issues.append("비구속 보충 컨텍스트(PRESS/context_only)는 구속력 있는 법적 근거로 인용할 수 없음")
            if any(
                g.get("non_normative") is True
                or g.get("source_role") == cg.SOURCE_ROLE_OFFICIAL_INTERP
                or g.get("interp_layer") == "interp"
                or cg.is_official_interp_key(g.get("unit_key"))
                for g in good
            ):
                issues.append("행정청 해석층(interp/비규범)은 법령 규범층([eN])을 대체할 수 없음: 법령·공식 회신 근거와 함께 해석례임을 명시할 것")
            if any(g.get("kind") == "digest" for g in good):
                issues.append("위키 digest는 참고 요약이므로 원문·공식 태그([eN])를 대체하는 구속력 있는 근거로 단독 인용할 수 없음")
            if any(g.get("state") in ("rejected", "out_of_scope") for g in good):
                issues.append("기각(rejected)된 항목을 근거로 씀: 기각 항목은 인용할 수 없음")
            if any(g.get("state") == "overridden" for g in good):
                issues.append("회신에 밀린 원문 판정을 근거로 씀(회-1): 회신 값(~회신 줄)을 쓸 것")
            if any(g.get("state") in ("contested", "stale", "draft", "pending_agency_reply") for g in good):
                issues.append("인증·검증 전 근거를 씀: 문장에 그 상태를 밝힐 것")

            ev = " ".join(
                f"{g.get('source') or ''} {g.get('text') or ''} {g.get('cite') or ''} "
                f"{g.get('source_cite') or ''} {g.get('agency_cite') or ''} "
                + " ".join(str(v) for v in (g.get("fields") or {}).values())
                for g in good
            )
            if support_fn is not None:
                supported, detail = support_fn(body, ev)
                if not supported:
                    issues.append(f"근거 지지 판정 실패: {detail}")
            else:
                words = _content_tokens(body)
                if not words:
                    # P0-4: 불용어 제거 후 빈 토큰이라도 2자 이상 실질 어절이 있으면 무임 통과 금지
                    words = [w for w in _WORD_RE.findall(body) if len(w) >= 2 and w.lower() not in STOP]
                if not words:
                    issues.append("근거로 확인할 내용이 없는 문장")
                else:
                    ev_norm = cg.qnorm(ev).lower()
                    score = sum(_token_match_score(w, ev_norm) for w in words)
                    cover = score / len(words)
                    if cover < CITATION_MIN_COVER:
                        issues.append(f"근거와 겹치는 낱말이 적음({cover:.0%}): 근거가 이 문장을 받치는지 확인")
                    names = [re.sub(r"\s+", "", str(g.get("source") or "")) for g in good]
                    issues.extend(_citation_mismatches(body, f"{ev} " + " ".join(str(g.get("unit_key") or "") for g in good), names))
                    others = [
                        dict(v, ref=r) for r, v in issued.items()
                        if r not in refs and v.get("non_binding") is not True and v.get("state") not in EXCLUDED_STATES
                    ]
                    topic_issues, topic_warnings, all_found = _citation_topic_check(body, good, others)
                    flip_issues, flip_warnings = _citation_polarity_check(body, good, all_found)
                    issues.extend(topic_issues + flip_issues)
                    warnings.extend(topic_warnings + flip_warnings)
                    if not flip_warnings and _NEGATION_RE.search(body) and not _NEGATION_RE.search(ev):
                        warnings.append("문장은 부정형인데 근거에는 부정 표현이 없음: 뜻이 뒤집히지 않았는지 원문 확인")
        row = {"sentence": s, "refs": refs, "ok": not issues, "issues": issues}
        if warnings:
            row["warnings"] = warnings
        report.append(row)
    return report


# --- 읽기 전용 MCP JSON-RPC 2.0 핸들러 (표준 라이브러리 전용 · Solar 저토큰) ----

MCP_GUIDE = (
    "쓰는 순서: ① find_articles(낱말)와 grep_articles(정규식)로 조문을 찾는다. 한 번에 끝내지 말고 말을 바꿔 여러 번 찾는다. "
    "질문의 말과 법령의 말은 다를 때가 많으니 비슷한 말, 법령식 표현, 상위·하위 규정 이름으로도 찾는다. "
    "해당하는 규정을 모두 모아야 하면 grep_articles의 전체 개수를 보고 끝까지 넘겨 본다. "
    "② 후보는 read_articles로 전문을 읽는다. 단서와 예외, 시행일을 확인한다. "
    "③ search_replies로 소관기관이 공식으로 답한 적이 있는지 본다. "
    "④ 읽은 조문과 회신의 [eN]을 문장마다 붙여 답하고 check_citations로 검사한다. "
    "찾지 못했으면 이 자료에서 찾지 못했다고 답한다. 규정이 없다고 단정하지 않는다."
)

_SCOPE_PROPS: dict[str, Any] = {
    "kind": {"type": "string", "default": "", "description": "종류. 쉼표로 여러 개: 법령,조례,조례규칙,행정규칙,내규"},
    "name": {"type": "string", "default": "", "description": "규정 이름 정규식(띄어쓰기 무시). 예: '^식품위생법'"},
    "n": {"type": "integer", "minimum": 1, "maximum": source_search.MAX_N, "default": source_search.DEFAULT_N},
}

SOURCE_TOOLS: list[dict[str, Any]] = [
    {
        "name": "find_articles",
        "description": (
            "원문 색인 검색. 법령·조례·행정규칙·기관 내규의 조문을 낱말로 찾아 관련도 순으로 준다. "
            "조사와 띄어쓰기가 달라도 찾지만 뜻이 같은 다른 말은 찾지 못하므로 말을 바꿔 여러 번 부른다."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "찾을 낱말들. 조문에 쓰였을 법한 말로 적는다"},
                "org": {"type": "string", "default": "", "description": "지역이나 기관 이름 하나. 예: '평택시'"},
                **_SCOPE_PROPS,
            },
            "required": ["query"],
        },
    },
    {
        "name": "grep_articles",
        "description": (
            "원문 정규식 검색. 범위 안의 조문을 모두 훑어 정규식이 전부 맞는 조문과 총 개수를 준다. "
            "빠짐없이 모을 때, 표현을 정확히 알 때 쓴다. 비슷한 말은 '과태료|벌금'처럼 묶고, 함께 나와야 하는 말은 정규식을 나눠 적는다."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "patterns": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": source_search.MAX_PATTERNS,
                             "description": "정규식들(모두 맞아야 함). 이름·제목·본문을 함께 본다"},
                "org": {"type": "string", "default": "", "description": "지역이나 기관 이름 정규식. 예: '전라남도|목포시'"},
                "offset": {"type": "integer", "minimum": 0, "default": 0, "description": "이어 보기 시작 위치"},
                **_SCOPE_PROPS,
            },
            "required": ["patterns"],
        },
    },
    {
        "name": "read_articles",
        "description": "찾은 조문의 전문을 읽고 인용 번호 [eN]을 받는다. 답은 읽은 조문으로만 쓴다. 그 조문에 대한 소관기관 공식 회신이 있으면 함께 준다.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "ids": {"type": "array", "items": {"type": "integer"}, "minItems": 1, "maxItems": source_search.MAX_READ_IDS,
                        "description": "find_articles·grep_articles가 준 맨 앞 번호"},
                "offset": {"type": "integer", "minimum": 0, "default": 0, "description": "긴 조문을 이어 읽을 위치"},
                "session_id": {"type": "string", "default": "default"},
            },
            "required": ["ids"],
        },
    },
    {
        "name": "search_replies",
        "description": "기관이 넣어 둔 공식 답변(요지)을 찾고 인용 번호 [eN]을 받는다. 없으면 넣어 둔 답변에 없다는 뜻이다.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "k": {"type": "integer", "minimum": 1, "maximum": 20, "default": 5},
                "session_id": {"type": "string", "default": "default"},
            },
            "required": ["query"],
        },
    },
]

TOOLS = [
    *SOURCE_TOOLS,
    {
        "name": "check_citations",
        "description": (
            "세션(또는 query_id)에서 발급된 [eN] 근거만 인정해 답변 문장별 내용 지지율과 "
            "소관부처 회신 우선 원칙 위반·기각 항목 인용 여부를 검증한다. "
            "핵심 낱말이 카드에 없거나 의무·금지·가능을 뒤집은 문장도 잡지만, 기계 검사이므로 ok:true가 정답 보증은 아니다."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "answer": {"type": "string"},
                "query_id": {"type": "string"},
                "session_id": {"type": "string", "default": "default"},
            },
            "required": ["answer"],
        },
    },
    {
        "name": "search_4tier",
        "description": (
            "[선택 · 태그 묶음] 정리해 둔 카드를 권위 순서(Tier1 소관부처 공식회신/법령규범 > Tier2 검증태그 > "
            "Tier3 법제처해석[비규범] > 선택적 Tier4 보도자료[비구속])로 짧게 훑는다. 카드는 원문의 일부만 담고 빠진 것이 많다. "
            "조문을 찾을 때는 find_articles·grep_articles를 쓴다."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "핵심 법령·제도·키워드 중심 검색 질의"},
                "k": {"type": "integer", "minimum": 1, "maximum": MAX_K, "default": 8, "description": "권장 8(과도한 확대 불필요)"},
                "tier1_k": {"type": "integer", "minimum": 1, "maximum": MAX_K},
                "tier2_k": {"type": "integer", "minimum": 1, "maximum": MAX_K},
                "tier3_k": {"type": "integer", "minimum": 1, "maximum": MAX_K},
                "tier4_k": {"type": "integer", "minimum": 1, "maximum": 10, "default": 3},
                "region": {
                    "type": "string",
                    "description": (
                        "조례·지자체 항목 조회 시 관할 지역. 동명 시·군·구(중구·동구·서구·남구·북구·강서구·고성군·광주시)는 "
                        "반드시 광역 시·도까지 포함(예: '부산광역시 강서구', '경상남도 고성군', '서울특별시 중구')."
                    ),
                },
                "include_context": {
                    "type": "boolean",
                    "default": False,
                    "description": "사용자가 명시적으로 보도자료를 요청할 때만 true(기본 false · 법령 질문에 사용 금지)",
                },
                "include_digests": {"type": "boolean", "default": False},
                "max_tokens": {
                    "type": "integer",
                    "minimum": MIN_MAX_TOKENS,
                    "maximum": MAX_MAX_TOKENS,
                    "default": DEFAULT_MAX_TOKENS,
                    "description": "팩트카드(JSON 기준) 토큰 예산 상한, 머리말·안내문 제외(일반 질의 800~1200 권장)",
                },
                "batches": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "조회할 승격 정본 배치 이름 필터(생략 시 전체)",
                },
                "session_id": {"type": "string", "default": "default"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "search",
        "description": (
            "[선택 · 태그 묶음] 기본 원장 전용 검색(하위 호환용). 조문을 찾을 때는 find_articles·grep_articles를 쓴다."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "k": {"type": "integer", "minimum": 1, "maximum": MAX_K, "default": DEFAULT_MCP_SEARCH_K},
                "compact": {
                    "type": "boolean",
                    "default": True,
                    "description": "True(기본)이면 중복 메타를 생략하고 원문을 질의 중심 발췌본으로 반환",
                },
                "max_snippet_chars": {
                    "type": "integer",
                    "minimum": 80,
                    "maximum": 4000,
                    "default": DEFAULT_SNIPPET_CHARS,
                },
                "session_id": {"type": "string", "default": "default"},
                "include_press_context": {
                    "type": "boolean",
                    "default": False,
                    "description": "True이면 비구속 보도자료(context_only)를 press_context 필드에 분리 반환([eN] 미발급)",
                },
                "press_k": {"type": "integer", "minimum": 1, "maximum": 10, "default": 3},
                "include_digests": {
                    "type": "boolean",
                    "default": True,
                    "description": "True(기본)이면 승격된 위키 digest(reviewed/certified_g)를 digests 필드에 규범층([eN])과 분리해 함께 반환",
                },
                "digest_k": {"type": "integer", "minimum": 1, "maximum": 10, "default": 3},
                "digest_layer": {
                    "type": "string",
                    "enum": ["normative", "interpretation"],
                    "description": "승격 digest 층 필터(normative | interpretation, 생략 시 전체)",
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "check_answerable",
        "description": (
            "[선택 · 태그 묶음] 원장에 확인된 답이 있는지만 본다. "
            "code가 search_required이면 답이 없다는 뜻이 아니니 find_articles로 찾는다."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "region": {"type": "string", "description": "조례·지자체 자료를 볼 때의 관할 지역(생략 시 지자체 자료 제외)"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "get_evidence",
        "description": (
            "[보조·예외 전용] search_4tier 팩트카드 인용문이 '…'로 잘려 핵심 숫자·결론을 알 수 없을 때만 "
            "Tier 1/2의 key= 값으로 원문 전문을 조회한다(EXPC:/CGM:/PRESS:/INQ-·배치명 조회 금지)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"unit_key": {"type": "string"}},
            "required": ["unit_key"],
        },
    },
    {
        "name": "graph_neighbors",
        "description": "불변 키 또는 법령·제도명의 1~2홉 연계 이웃(근거 조문·선행조건·담당기관·연계 제도)과 신뢰도(CERTIFIED/EXTRACTED/INFERRED)를 조회한다.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "node": {"type": "string", "description": "노드 ID(예: G24:999000000001/card, LAW:001592/제37조) 또는 명칭"},
                "hops": {"type": "integer", "minimum": 1, "maximum": graph.MAX_GRAPH_HOPS, "default": 1},
                "rel": {"type": "string", "description": "관계 필터(LEGAL_BASIS, REQUIRES_COND, REQUIRES_DOC, DELEGATES_TO, HANDLED_BY, PRE 등)"},
                "min_confidence": {"type": "string", "enum": ["CERTIFIED", "EXTRACTED", "INFERRED"], "default": "INFERRED"},
                "limit": {"type": "integer", "minimum": 1, "maximum": graph.MAX_GRAPH_LIMIT, "default": 10},
                "include_non_binding": {"type": "boolean", "default": False, "description": "비구속 보도자료(press) 이웃 포함 여부"},
            },
            "required": ["node"],
        },
    },
    {
        "name": "graph_shortest_path",
        "description": "두 제도·선행조건·근거 조문 사이의 신뢰도 가중 최단 경로(CERTIFIED > EXTRACTED > INFERRED)를 찾는다.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "source": {"type": "string", "description": "출발 노드 ID 또는 명칭"},
                "target": {"type": "string", "description": "도착 노드 ID 또는 명칭"},
                "min_confidence": {"type": "string", "enum": ["CERTIFIED", "EXTRACTED", "INFERRED"], "default": "INFERRED"},
                "max_hops": {"type": "integer", "minimum": 1, "maximum": graph.MAX_PATH_HOPS, "default": 6},
            },
            "required": ["source", "target"],
        },
    },
    {
        "name": "graph_god_nodes",
        "description": "신뢰도 가중 중심성이 가장 높은 핵심 허브 법령·제도(God Nodes)와 연계 커뮤니티 군집 요약을 반환한다.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "minimum": 1, "maximum": graph.MAX_GRAPH_LIMIT, "default": 10},
                "kinds": {"type": "array", "items": {"type": "string"}, "description": "노드 종류 필터(law, service, agency, doc, prerequisite 등)"},
                "min_confidence": {"type": "string", "enum": ["CERTIFIED", "EXTRACTED", "INFERRED"], "default": "INFERRED"},
                "include_communities": {"type": "boolean", "default": True},
            },
        },
    },
    {
        "name": "search_press_context",
        "description": "보도자료(PRESS) 비구속 보충 컨텍스트 전용 조회(사용자가 보도자료를 명시 요청할 때만 사용, [eN] 법령 근거 인용 불가).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "검색 질의 또는 제도·법령명"},
                "k": {"type": "integer", "minimum": 1, "maximum": 20, "default": 3},
                "include_stubs": {"type": "boolean", "default": False, "description": "첨부 의존 요약 스텁 포함 여부"},
                "agency": {"type": "string", "description": "부처명 필터(예: 교육부, 식품의약품안전처)"},
                "target_key": {"type": "string", "description": "연계된 규범 키 필터(예: LAW:001592, G24:999000000003/card)"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "get_press_context",
        "description": (
            "[보조·예외 전용] 사용자가 보도자료 원문 전문을 명시 요구할 때만 "
            "search_press_context 결과의 PRESS:<news_item_id>/body 키로 조회한다(search_4tier의 [cN]에는 사용 금지)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "unit_key": {"type": "string", "description": "PRESS:<news_item_id>/<loc> 또는 PRESS:<news_item_id>"},
            },
            "required": ["unit_key"],
        },
    },
    {
        "name": "search_digests",
        "description": "[보조] 승격된 위키 digest(reviewed/certified_g) 추가 조회 전용. ",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "검색 질의 또는 경계 사례 키워드"},
                "k": {"type": "integer", "minimum": 1, "maximum": 20, "default": 3},
                "layer": {"type": "string", "enum": ["normative", "interpretation"], "description": "digest 층 필터"},
                "source_key": {"type": "string", "description": "특정 근거 단위 키(source_key) 필터"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "get_digest",
        "description": "승격된 위키 digest 1건(DG-xxxxxxxxxx 또는 identity)을 조회한다(draft/rejected/PRESS 미노출).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "digest_id": {"type": "string", "description": "digest_id(DG-...) 또는 identity"},
            },
            "required": ["digest_id"],
        },
    },
    {
        "name": "search_interp",
        "description": (
            "[보조] Tier 3 법제처·부처 유권해석례(비규범) 심화 조회 전용(일반 질문은 search_4tier에 이미 Tier 3 포함, k=3~5 권장). "
            "법령 규범층·소관부처 공식 회신을 대체하거나 덮어쓸 수 없음."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "k": {"type": "integer", "minimum": 1, "maximum": 20, "default": 3},
                "authority_tier": {"type": "string", "enum": ["moleg_expc", "ministry_cgm"]},
                "law_key": {"type": "string", "description": "법령 키 필터(예: LAW:001823)"},
                "article_key": {"type": "string", "description": "조문 키 필터(예: LAW:001823/제2조)"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "lookup_interp_by_law",
        "description": "법령 또는 조문 키(LAW:<id> / LAW:<id>/제N조)에 양방향 연결된 Tier 3 공식 유권해석(비규범) 목록을 조회한다.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "law_key": {"type": "string", "description": "LAW:<id> 또는 LAW:<id>/제N조"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 5},
                "authority_tier": {"type": "string", "enum": ["moleg_expc", "ministry_cgm"]},
            },
            "required": ["law_key"],
        },
    },
    {
        "name": "canonical_status",
        "description": "등록된 로컬 승격 정본(매니페스트 등록 정본 및 사용자 커스텀 정본) 적재 현황과 클린 환경 폴백 모드를 확인한다.",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def _query_too_long(query: str) -> str:
    return f"질문이 너무 깁니다({len(query):,}자). {MAX_QUERY_CHARS:,}자 이하로 줄여, 찾으려는 제도·법령 이름과 물을 점만 적어 주세요."


class MCPApp:
    """상태 격리형 읽기 전용 MCP 서버 애플리케이션."""

    def __init__(self, index: FTSIndex, log_path: str | Path | None = None, source_db: str | Path | None = None):
        self.index = index
        self._source: source_search.SourceIndex | None = source_search.SourceIndex(source_db) if source_db else None
        self._source_loaded = bool(source_db)
        self.log_path = Path(log_path) if log_path else None
        self.registry = EvidenceRegistry()
        self._search_seen: OrderedDict[str, set[str]] = OrderedDict()  # session_id -> card keys already returned

    def use_source(self, source: source_search.SourceIndex) -> None:
        self._source, self._source_loaded = source, True

    @property
    def source(self) -> source_search.SourceIndex:
        """원문 색인. 처음 쓸 때 연다."""
        if not self._source_loaded:
            self._source, self._source_loaded = source_search.default_index(), True
        if self._source is None:
            raise source_search.SourceError("원문 색인이 없습니다. python3 -m governance.source_search build로 먼저 만드세요.")
        return self._source

    def _call_source(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        def bad(message: str) -> dict[str, Any]:
            return {"error": {"code": "BAD_INPUT", "message": message}, "disclaimer": DISCLAIMER}

        for key in ("query", "kind", "org", "name", "session_id"):
            if args.get(key) is not None and not isinstance(args[key], str):
                return bad(f"{key}는 문자열이어야 합니다")
        for key, low in (("n", 1), ("k", 1), ("offset", 0)):
            v = args.get(key)
            if v is not None and (not isinstance(v, int) or isinstance(v, bool) or v < low):
                return bad(f"{key}는 {low} 이상 정수여야 합니다")
        sid = args.get("session_id") or "default"
        scope = {k: args.get(k) or "" for k in ("kind", "org", "name")}
        n = args.get("n") or source_search.DEFAULT_N
        try:
            if name in ("find_articles", "search_replies") and not (args.get("query") or "").strip():
                return bad("query(문자열)가 필요합니다")
            if name == "find_articles":
                return {**self.source.find(args["query"], n=n, **scope), "disclaimer": DISCLAIMER}
            if name == "grep_articles":
                pats = args.get("patterns")
                if not isinstance(pats, list) or not pats or not all(isinstance(p, str) for p in pats):
                    return bad("patterns(정규식 문자열 목록)가 필요합니다")
                return {**self.source.grep(pats, n=n, offset=args.get("offset") or 0, **scope), "disclaimer": DISCLAIMER}
            if name == "read_articles":
                ids = args.get("ids")
                if not isinstance(ids, list) or not ids or not all(isinstance(i, int) and not isinstance(i, bool) for i in ids):
                    return bad("ids(조문 번호 목록)가 필요합니다")
                out = self.source.read(ids, offset=args.get("offset") or 0)
                try:
                    self.index.has_agency_replies()
                    broken = ""
                except (source_search.SourceError, OSError) as exc:  # a bad answer file must not block reading the rules
                    broken = f"넣어 둔 공식 답변을 읽지 못해 조문만 보여 줍니다: {exc}"
                evidence, targets = [], []
                for r in out["articles"]:
                    evidence.append(source_search.evidence_from_article(r))
                    targets.append(r)
                    r["agency_replies"] = [] if broken else self.index.agency_replies_for_article(r["key"], r["art"], r["name"])
                    evidence += [dict(x) for x in r["agency_replies"]]
                    targets += r["agency_replies"]
                qid, _ = self.registry.issue(evidence, session_id=sid)
                for t, e in zip(targets, evidence):
                    t["ref"] = e["ref"]
                if broken:
                    out["note"] = broken
                return {**out, "query_id": qid, "session_id": sid, "disclaimer": DISCLAIMER}
            hits = self.index.search_agency_replies(args["query"], k=min(args.get("k") or 5, 20))
            qid, _ = self.registry.issue(hits, session_id=sid)
            out = {"mode": "replies", "query_id": qid, "session_id": sid, "results": hits, "disclaimer": DISCLAIMER}
            return out if hits else {**out, "note": no_replies_text(self.index)}
        except (source_search.SourceError, sqlite3.Error, OSError) as exc:
            return bad(str(exc))

    def call_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if isinstance(args.get("query"), str) and len(args["query"]) > MAX_QUERY_CHARS:
            return {"error": {"code": "QUERY_TOO_LONG", "message": _query_too_long(args["query"])}, "disclaimer": DISCLAIMER}
        if name in {t["name"] for t in SOURCE_TOOLS}:
            return self._call_source(name, args)
        if name == "search":
            q = args.get("query")
            if not isinstance(q, str) or not q.strip():
                return {"error": {"code": "BAD_INPUT", "message": "query(문자열)가 필요합니다"}, "disclaimer": DISCLAIMER}
            k = args.get("k", DEFAULT_MCP_SEARCH_K)
            if not isinstance(k, int) or isinstance(k, bool) or k < 1:
                return {"error": {"code": "BAD_INPUT", "message": "k는 1 이상 정수여야 합니다"}, "disclaimer": DISCLAIMER}
            k = min(k, MAX_K)
            compact = args.get("compact", True)
            if not isinstance(compact, bool):
                return {"error": {"code": "BAD_INPUT", "message": "compact는 불리언이어야 합니다"}, "disclaimer": DISCLAIMER}
            max_snip = args.get("max_snippet_chars", DEFAULT_SNIPPET_CHARS)
            if not isinstance(max_snip, int) or isinstance(max_snip, bool) or max_snip < 80:
                return {"error": {"code": "BAD_INPUT", "message": "max_snippet_chars는 80 이상 정수여야 합니다"}, "disclaimer": DISCLAIMER}
            max_snip = min(max_snip, 4000)
            sid = str(args.get("session_id") or "default")
            inc_press = args.get("include_press_context", False)
            if not isinstance(inc_press, bool):
                return {"error": {"code": "BAD_INPUT", "message": "include_press_context는 불리언이어야 합니다"}, "disclaimer": DISCLAIMER}
            press_k = args.get("press_k", 3)
            if not isinstance(press_k, int) or isinstance(press_k, bool) or press_k < 1:
                return {"error": {"code": "BAD_INPUT", "message": "press_k는 1 이상 정수여야 합니다"}, "disclaimer": DISCLAIMER}
            inc_digests = args.get("include_digests", True)
            if not isinstance(inc_digests, bool):
                return {"error": {"code": "BAD_INPUT", "message": "include_digests는 불리언이어야 합니다"}, "disclaimer": DISCLAIMER}
            digest_k = args.get("digest_k", 3)
            if not isinstance(digest_k, int) or isinstance(digest_k, bool) or digest_k < 1:
                return {"error": {"code": "BAD_INPUT", "message": "digest_k는 1 이상 정수여야 합니다"}, "disclaimer": DISCLAIMER}
            digest_layer = args.get("digest_layer")
            if digest_layer is not None and digest_layer not in ("normative", "interpretation"):
                return {"error": {"code": "BAD_INPUT", "message": "digest_layer는 normative|interpretation 중 하나여야 합니다"}, "disclaimer": DISCLAIMER}
            results, _, qid = self.index.search(q, k=k, log=self.log_path, registry=self.registry, session_id=sid)
            out_results = (
                [_compact_search_item(r, q, max_snippet_chars=max_snip) for r in results]
                if compact
                else results
            )
            payload: dict[str, Any] = {"query_id": qid, "session_id": sid, "results": out_results, "disclaimer": DISCLAIMER}
            if inc_press:
                payload["press_context"] = self.index.search_press_context(q, k=min(press_k, 10))
                payload["press_context_notice"] = PRESS_NOTICE_FALLBACK
            if inc_digests and (self.index.digest_count > 0 or "include_digests" in args):
                digest_hits = self.index.search_digests(q, k=min(digest_k, 10), layer=digest_layer)
                if digest_hits or "include_digests" in args:
                    payload["digests"] = digest_hits
                    payload["digests_notice"] = DIGEST_NOTICE
            return payload

        if name == "check_answerable":
            q = args.get("query")
            if not isinstance(q, str) or not q.strip():
                return {"error": {"code": "BAD_INPUT", "message": "query(문자열)가 필요합니다"}, "disclaimer": DISCLAIMER}
            region = args.get("region")
            if region is not None and not isinstance(region, str):
                return {"error": {"code": "BAD_INPUT", "message": "region은 문자열이어야 합니다"}, "disclaimer": DISCLAIMER}
            out = self.index.check_answerable(q, region=region)
            out["disclaimer"] = DISCLAIMER
            return out

        if name == "get_evidence":
            uk = args.get("unit_key")
            if not isinstance(uk, str) or not uk.strip():
                return {"error": {"code": "BAD_INPUT", "message": "unit_key(문자열)가 필요합니다"}, "disclaimer": DISCLAIMER}
            if cg.is_non_binding_key(uk):
                return {
                    "error": {
                        "code": "NON_BINDING_SOURCE",
                        "message": "PRESS는 비구속 보충 컨텍스트(context_only)입니다. get_press_context 도구를 사용하세요.",
                    },
                    "disclaimer": DISCLAIMER,
                }
            uk_s = uk.strip()
            if uk_s.startswith(("EXPC:", "CGM:")) or uk_s in ("expc_holding_v20", "expc_holding"):
                return {
                    "error": {
                        "code": "NON_NORMATIVE_INTERP",
                        "message": "EXPC/CGM은 Tier 3 비규범 행정청 해석층입니다. search_interp 또는 lookup_interp_by_law 도구를 사용하세요.",
                    },
                    "disclaimer": DISCLAIMER,
                }
            if re.fullmatch(r"[a-z0-9]+_[a-z0-9_]+", uk_s):
                return {
                    "error": {
                        "code": "INVALID_UNIT_KEY",
                        "message": f"{uk_s}는 배치 이름입니다. search_4tier 결과의 key= 값(예: LAW:..., G24:..., ORDIN:...)을 그대로 전달하세요.",
                    },
                    "disclaimer": DISCLAIMER,
                }
            snap = self.index._acquire_snapshot()
            try:
                row = snap.ledger.by_key.get(uk) or snap.ledger.by_human_key.get(uk)
            finally:
                snap.release()
            if not row and re.fullmatch(r"INQ-\d+", uk.strip()):
                return {
                    "error": {
                        "code": "USE_UNIT_KEY",
                        "message": f"{uk}는 회신 ID입니다. search_4tier 결과의 같은 줄 key= 값(예: LAW:... 또는 G24:...)을 사용하세요. 이미 팩트카드에 충분한 내용이 있으면 바로 답변하세요.",
                    },
                    "disclaimer": DISCLAIMER,
                }
            if not row:
                row = self.index.get_canonical_evidence(uk)
            if not row:
                return {"error": {"code": "NOT_FOUND", "message": f"장부에 없는 단위: {uk}"}, "disclaimer": DISCLAIMER}
            ev_out: dict[str, Any] = {"evidence": row, "disclaimer": DISCLAIMER}
            replies = self.index.agency_replies_for_unit(str(row.get("unit_key") or uk))
            if replies:
                ev_out["agency_replies"] = replies
            rel_digests = self.index.digests_for_unit(str(row.get("unit_key") or uk), limit=5)
            if rel_digests:
                ev_out["related_digests"] = rel_digests
                ev_out["digests_notice"] = DIGEST_NOTICE
            return ev_out

        if name in ("check_citations", "check_citations_tool"):
            ans = args.get("answer")
            if not isinstance(ans, str):
                return {"error": {"code": "BAD_INPUT", "message": "answer(문자열)가 필요합니다"}, "disclaimer": DISCLAIMER}
            sid = str(args.get("session_id") or "default")
            qid = args.get("query_id")
            if qid is not None and not isinstance(qid, str):
                return {"error": {"code": "BAD_INPUT", "message": "query_id는 문자열이어야 합니다"}, "disclaimer": DISCLAIMER}
            raw_issued = self.registry.resolve(session_id=sid, query_id=qid)
            live_issued = self.index.revalidate_issued(raw_issued)
            report = check_citations(ans, live_issued)
            return {
                "session_id": sid,
                "query_id": qid,
                "ok": all(r["ok"] for r in report) if report else False,
                "report": report,
                "notice": CITATION_NOTICE,
                "disclaimer": DISCLAIMER,
            }

        if name == "graph_neighbors":
            node = args.get("node")
            if not isinstance(node, str) or not node.strip():
                return {"error": {"code": "BAD_INPUT", "message": "node(문자열)가 필요합니다"}, "disclaimer": DISCLAIMER}
            hops = args.get("hops", 1)
            if not isinstance(hops, int) or isinstance(hops, bool) or hops < 1 or hops > graph.MAX_GRAPH_HOPS:
                return {"error": {"code": "BAD_INPUT", "message": f"hops는 1~{graph.MAX_GRAPH_HOPS} 정수여야 합니다"}, "disclaimer": DISCLAIMER}
            limit = args.get("limit", 10)
            if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
                return {"error": {"code": "BAD_INPUT", "message": "limit은 1 이상 정수여야 합니다"}, "disclaimer": DISCLAIMER}
            rel = args.get("rel")
            if rel is not None and not isinstance(rel, str):
                return {"error": {"code": "BAD_INPUT", "message": "rel은 문자열이어야 합니다"}, "disclaimer": DISCLAIMER}
            min_conf = args.get("min_confidence", graph.CONFIDENCE_INFERRED)
            if not isinstance(min_conf, str) or min_conf not in graph.CONFIDENCE_RANK:
                return {"error": {"code": "BAD_INPUT", "message": "min_confidence는 CERTIFIED|EXTRACTED|INFERRED 중 하나여야 합니다"}, "disclaimer": DISCLAIMER}
            inc_nb = args.get("include_non_binding", False)
            if not isinstance(inc_nb, bool):
                return {"error": {"code": "BAD_INPUT", "message": "include_non_binding은 불리언이어야 합니다"}, "disclaimer": DISCLAIMER}
            out = self.index.graph_neighbors(
                node,
                hops=hops,
                rel=rel,
                min_confidence=min_conf,
                limit=limit,
                include_non_binding=inc_nb,
            )
            out["disclaimer"] = DISCLAIMER
            return out

        if name == "graph_shortest_path":
            src = args.get("source")
            dst = args.get("target")
            if not isinstance(src, str) or not src.strip() or not isinstance(dst, str) or not dst.strip():
                return {"error": {"code": "BAD_INPUT", "message": "source와 target(문자열)이 필요합니다"}, "disclaimer": DISCLAIMER}
            max_hops = args.get("max_hops", 6)
            if not isinstance(max_hops, int) or isinstance(max_hops, bool) or max_hops < 1:
                return {"error": {"code": "BAD_INPUT", "message": "max_hops는 1 이상 정수여야 합니다"}, "disclaimer": DISCLAIMER}
            min_conf = args.get("min_confidence", graph.CONFIDENCE_INFERRED)
            if not isinstance(min_conf, str) or min_conf not in graph.CONFIDENCE_RANK:
                return {"error": {"code": "BAD_INPUT", "message": "min_confidence는 CERTIFIED|EXTRACTED|INFERRED 중 하나여야 합니다"}, "disclaimer": DISCLAIMER}
            out = self.index.graph_shortest_path(src, dst, min_confidence=min_conf, max_hops=max_hops)
            out["disclaimer"] = DISCLAIMER
            return out

        if name == "graph_god_nodes":
            limit = args.get("limit", 10)
            if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
                return {"error": {"code": "BAD_INPUT", "message": "limit은 1 이상 정수여야 합니다"}, "disclaimer": DISCLAIMER}
            kinds = args.get("kinds")
            if kinds is not None and (not isinstance(kinds, list) or not all(isinstance(x, str) for x in kinds)):
                return {"error": {"code": "BAD_INPUT", "message": "kinds는 문자열 목록이어야 합니다"}, "disclaimer": DISCLAIMER}
            min_conf = args.get("min_confidence", graph.CONFIDENCE_INFERRED)
            if not isinstance(min_conf, str) or min_conf not in graph.CONFIDENCE_RANK:
                return {"error": {"code": "BAD_INPUT", "message": "min_confidence는 CERTIFIED|EXTRACTED|INFERRED 중 하나여야 합니다"}, "disclaimer": DISCLAIMER}
            inc_comm = args.get("include_communities", True)
            if not isinstance(inc_comm, bool):
                return {"error": {"code": "BAD_INPUT", "message": "include_communities는 불리언이어야 합니다"}, "disclaimer": DISCLAIMER}
            out = self.index.graph_god_nodes(
                limit=limit,
                kinds=kinds,
                min_confidence=min_conf,
                include_communities=inc_comm,
            )
            out["disclaimer"] = DISCLAIMER
            return out

        if name == "search_press_context":
            q = args.get("query")
            if not isinstance(q, str) or not q.strip():
                return {"error": {"code": "BAD_INPUT", "message": "query(문자열)가 필요합니다"}, "disclaimer": DISCLAIMER}
            k = args.get("k", 5)
            if not isinstance(k, int) or isinstance(k, bool) or k < 1:
                return {"error": {"code": "BAD_INPUT", "message": "k는 1 이상 정수여야 합니다"}, "disclaimer": DISCLAIMER}
            inc_stubs = args.get("include_stubs", False)
            if not isinstance(inc_stubs, bool):
                return {"error": {"code": "BAD_INPUT", "message": "include_stubs는 불리언이어야 합니다"}, "disclaimer": DISCLAIMER}
            agency = args.get("agency")
            if agency is not None and not isinstance(agency, str):
                return {"error": {"code": "BAD_INPUT", "message": "agency는 문자열이어야 합니다"}, "disclaimer": DISCLAIMER}
            tkey = args.get("target_key")
            if tkey is not None and not isinstance(tkey, str):
                return {"error": {"code": "BAD_INPUT", "message": "target_key는 문자열이어야 합니다"}, "disclaimer": DISCLAIMER}
            hits = self.index.search_press_context(
                q,
                k=min(k, 20),
                include_stubs=inc_stubs,
                agency=agency,
                target_key=tkey,
            )
            return {
                "query": q,
                "source_role": cg.SOURCE_ROLE_CONTEXT_ONLY,
                "non_binding": True,
                "binding": False,
                "notice": PRESS_NOTICE_FALLBACK,
                "results": hits,
                "disclaimer": DISCLAIMER,
            }

        if name == "get_press_context":
            uk = args.get("unit_key")
            if not isinstance(uk, str) or not uk.strip():
                return {"error": {"code": "BAD_INPUT", "message": "unit_key(문자열)가 필요합니다"}, "disclaimer": DISCLAIMER}
            item = self.index.get_press_context(uk)
            if not item:
                return {"error": {"code": "NOT_FOUND", "message": f"보도자료 컨텍스트에 없는 키: {uk}"}, "disclaimer": DISCLAIMER}
            return {
                "source_role": cg.SOURCE_ROLE_CONTEXT_ONLY,
                "non_binding": True,
                "binding": False,
                "notice": PRESS_NOTICE_FALLBACK,
                "context": item,
                "disclaimer": DISCLAIMER,
            }

        if name == "search_digests":
            q = args.get("query")
            if not isinstance(q, str) or not q.strip():
                return {"error": {"code": "BAD_INPUT", "message": "query(문자열)가 필요합니다"}, "disclaimer": DISCLAIMER}
            k = args.get("k", 5)
            if not isinstance(k, int) or isinstance(k, bool) or k < 1:
                return {"error": {"code": "BAD_INPUT", "message": "k는 1 이상 정수여야 합니다"}, "disclaimer": DISCLAIMER}
            layer = args.get("layer")
            if layer is not None and layer not in ("normative", "interpretation"):
                return {"error": {"code": "BAD_INPUT", "message": "layer는 normative|interpretation 중 하나여야 합니다"}, "disclaimer": DISCLAIMER}
            skey = args.get("source_key")
            if skey is not None and not isinstance(skey, str):
                return {"error": {"code": "BAD_INPUT", "message": "source_key는 문자열이어야 합니다"}, "disclaimer": DISCLAIMER}
            hits = self.index.search_digests(q, k=min(k, 20), layer=layer, source_key=skey)
            return {
                "query": q,
                "normative_isolated": True,
                "notice": DIGEST_NOTICE,
                "results": hits,
                "disclaimer": DISCLAIMER,
            }

        if name == "get_digest":
            did = args.get("digest_id")
            if not isinstance(did, str) or not did.strip():
                return {"error": {"code": "BAD_INPUT", "message": "digest_id(문자열)가 필요합니다"}, "disclaimer": DISCLAIMER}
            item = self.index.get_digest(did)
            if not item:
                return {"error": {"code": "NOT_FOUND", "message": f"승격된 digest에 없는 ID: {did}"}, "disclaimer": DISCLAIMER}
            return {
                "normative_isolated": True,
                "notice": DIGEST_NOTICE,
                "digest": item,
                "disclaimer": DISCLAIMER,
            }

        if name == "search_4tier":
            q = args.get("query")
            if not isinstance(q, str) or not q.strip():
                return {"error": {"code": "BAD_INPUT", "message": "query(문자열)가 필요합니다"}, "disclaimer": DISCLAIMER}
            k = args.get("k", 8)
            if not isinstance(k, int) or isinstance(k, bool) or k < 1:
                return {"error": {"code": "BAD_INPUT", "message": "k는 1 이상 정수여야 합니다"}, "disclaimer": DISCLAIMER}
            for tk_name in ("tier1_k", "tier2_k", "tier3_k", "tier4_k"):
                tv = args.get(tk_name)
                if tv is not None and (not isinstance(tv, int) or isinstance(tv, bool) or tv < 1):
                    return {"error": {"code": "BAD_INPUT", "message": f"{tk_name}는 1 이상 정수여야 합니다"}, "disclaimer": DISCLAIMER}
            region = args.get("region")
            if region is not None and not isinstance(region, str):
                return {"error": {"code": "BAD_INPUT", "message": "region은 문자열이어야 합니다"}, "disclaimer": DISCLAIMER}
            inc_ctx = args.get("include_context", False)
            if not isinstance(inc_ctx, bool):
                return {"error": {"code": "BAD_INPUT", "message": "include_context는 불리언이어야 합니다"}, "disclaimer": DISCLAIMER}
            inc_dig = args.get("include_digests", False)
            if not isinstance(inc_dig, bool):
                return {"error": {"code": "BAD_INPUT", "message": "include_digests는 불리언이어야 합니다"}, "disclaimer": DISCLAIMER}
            max_tok = args.get("max_tokens", DEFAULT_MAX_TOKENS)
            if not isinstance(max_tok, int) or isinstance(max_tok, bool) or max_tok < MIN_MAX_TOKENS:
                return {
                    "error": {"code": "BAD_INPUT", "message": f"max_tokens는 {MIN_MAX_TOKENS} 이상 정수여야 합니다"},
                    "disclaimer": DISCLAIMER,
                }
            batches = args.get("batches")
            if batches is not None and (not isinstance(batches, list) or not all(isinstance(x, str) for x in batches)):
                return {"error": {"code": "BAD_INPUT", "message": "batches는 문자열 목록이어야 합니다"}, "disclaimer": DISCLAIMER}
            sid = str(args.get("session_id") or "default")
            return self.index.search_4tier(
                q,
                k=min(k, MAX_K),
                tier1_k=args.get("tier1_k"),
                tier2_k=args.get("tier2_k"),
                tier3_k=args.get("tier3_k"),
                tier4_k=args.get("tier4_k", 3),
                region=region,
                include_context=inc_ctx,
                include_digests=inc_dig,
                max_tokens=min(max_tok, MAX_MAX_TOKENS),
                batches=batches,
                registry=self.registry,
                session_id=sid,
                log=self.log_path,
            )

        if name == "search_interp":
            q = args.get("query")
            if not isinstance(q, str) or not q.strip():
                return {"error": {"code": "BAD_INPUT", "message": "query(문자열)가 필요합니다"}, "disclaimer": DISCLAIMER}
            k = args.get("k", 3)
            if not isinstance(k, int) or isinstance(k, bool) or k < 1:
                return {"error": {"code": "BAD_INPUT", "message": "k는 1 이상 정수여야 합니다"}, "disclaimer": DISCLAIMER}
            atier = args.get("authority_tier")
            if atier is not None and atier not in ("moleg_expc", "ministry_cgm"):
                return {"error": {"code": "BAD_INPUT", "message": "authority_tier는 moleg_expc|ministry_cgm 중 하나여야 합니다"}, "disclaimer": DISCLAIMER}
            lkey = args.get("law_key")
            if lkey is not None and not isinstance(lkey, str):
                return {"error": {"code": "BAD_INPUT", "message": "law_key는 문자열이어야 합니다"}, "disclaimer": DISCLAIMER}
            akey = args.get("article_key")
            if akey is not None and not isinstance(akey, str):
                return {"error": {"code": "BAD_INPUT", "message": "article_key는 문자열이어야 합니다"}, "disclaimer": DISCLAIMER}
            hits = self.index.search_interp(q, k=min(k, 20), authority_tier=atier, law_key=lkey, article_key=akey)
            return {
                "query": q,
                "tier": 3,
                "source_role": cg.SOURCE_ROLE_OFFICIAL_INTERP,
                "interp_layer": "interp",
                "non_normative": True,
                "notice": TIER3_INTERP_NOTICE,
                "results": hits,
                "disclaimer": DISCLAIMER,
            }

        if name == "lookup_interp_by_law":
            lkey = args.get("law_key")
            if not isinstance(lkey, str) or not lkey.strip():
                return {"error": {"code": "BAD_INPUT", "message": "law_key(문자열)가 필요합니다"}, "disclaimer": DISCLAIMER}
            limit = args.get("limit", 10)
            if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
                return {"error": {"code": "BAD_INPUT", "message": "limit은 1 이상 정수여야 합니다"}, "disclaimer": DISCLAIMER}
            atier = args.get("authority_tier")
            if atier is not None and atier not in ("moleg_expc", "ministry_cgm"):
                return {"error": {"code": "BAD_INPUT", "message": "authority_tier는 moleg_expc|ministry_cgm 중 하나여야 합니다"}, "disclaimer": DISCLAIMER}
            hits = self.index.lookup_interp_by_law(lkey, limit=min(limit, 50), authority_tier=atier)
            return {
                "law_key": lkey,
                "tier": 3,
                "source_role": cg.SOURCE_ROLE_OFFICIAL_INTERP,
                "interp_layer": "interp",
                "non_normative": True,
                "notice": TIER3_INTERP_NOTICE,
                "results": hits,
                "disclaimer": DISCLAIMER,
            }

        if name == "canonical_status":
            st = self.index.canonical_status()
            st["disclaimer"] = DISCLAIMER
            return st

        return {"error": {"code": "UNKNOWN_TOOL", "message": f"알 수 없는 도구: {name}"}, "disclaimer": DISCLAIMER}

    def _handle_single_rpc(self, req: Any) -> dict[str, Any] | None:
        if not isinstance(req, dict):
            return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid request: expected object"}}

        has_id = "id" in req
        rid = req.get("id")
        if has_id and rid is not None and (isinstance(rid, bool) or not isinstance(rid, (str, int, float))):
            return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid request id"}}

        method = req.get("method")
        if not isinstance(method, str) or not method.strip():
            if not has_id:
                return None
            return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32600, "message": "invalid request: missing method"}}

        raw_params = req.get("params")
        if raw_params is not None and not isinstance(raw_params, dict):
            if not has_id:
                return None
            return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32602, "message": "invalid params: expected object"}}
        params: dict[str, Any] = raw_params or {}

        # JSON-RPC 2.0 알림(id 키 자체가 없는 요청)은 응답을 반환하지 않음("id": null은 정상 요청으로 응답)
        if not has_id:
            return None

        try:
            if method == "initialize":
                proto = params.get("protocolVersion")
                res: dict[str, Any] = {
                    "protocolVersion": proto if isinstance(proto, str) and proto else "2025-03-26",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "public-admin-ontology-governance", "version": "3.0.0"},
                    "instructions": f"{DISCLAIMER}\n{MCP_GUIDE}",
                }
            elif method == "tools/list":
                res = {"tools": TOOLS}
            elif method == "tools/call":
                tname = params.get("name")
                if not isinstance(tname, str) or tname not in {t["name"] for t in TOOLS} | {"check_citations_tool"}:
                    return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32602, "message": "unknown tool"}}
                raw_args = params.get("arguments")
                if raw_args is not None and not isinstance(raw_args, dict):
                    return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32602, "message": "invalid arguments: expected object"}}
                out = self.call_tool(tname, raw_args or {})
                if tname == "search_4tier" and "error" not in out:
                    sig = _result_signature(out)
                    seen = self._search_seen.pop(out["session_id"], None)
                    overlap: float | None = None
                    if seen is not None and sig:
                        ratio = len(sig & seen) / len(sig)
                        if ratio >= REPEAT_SEARCH_OVERLAP:
                            overlap = ratio
                    self._search_seen[out["session_id"]] = (seen or set()) | sig
                    while len(self._search_seen) > MAX_SEEN_SESSIONS:
                        self._search_seen.popitem(last=False)
                    rendered = format_fact_cards_text(out, repeat_overlap=overlap)
                elif tname == "search_replies" and "error" not in out:
                    rendered = format_replies_text(out["results"]) or out["note"]
                elif out.get("mode") in ("find", "grep", "read"):
                    rendered = source_search.format_text(out, self.source.label)
                elif tname in ("search_interp", "lookup_interp_by_law") and "error" not in out:
                    slim_hits = []
                    for h in out.get("results") or []:
                        hs = h.get("holdings") or []
                        h0 = hs[0] if hs and isinstance(hs[0], dict) else {}
                        slim_hits.append({
                            "doc_key": h.get("doc_key"),
                            "badge": h.get("authority_badge"),
                            "polarity": h.get("holding_polarity"),
                            "source": f"{h.get('interp_org') or '법제처'} {h.get('case_no') or ''} ({h.get('interp_date') or ''})".strip(),
                            "law_ref": h.get("primary_article_key") or h.get("primary_law_key"),
                            "title": _trim_text(str(h.get("title") or ""), 120),
                            "condition": _trim_text(str(h0.get("condition") or ""), 80),
                            "conclusion": _trim_text(str(h0.get("q_conclusion_sentence") or h.get("answer_summary") or ""), 160),
                            "non_normative": True,
                        })
                    rendered = json.dumps({
                        "tier": 3,
                        "non_normative": True,
                        "notice": out.get("notice", TIER3_INTERP_NOTICE),
                        "results": slim_hits,
                    }, ensure_ascii=False)
                elif tname == "search_press_context" and "error" not in out:
                    slim_press = [
                        {
                            "unit_key": p.get("unit_key"),
                            "news_item_id": p.get("news_item_id"),
                            "agency": p.get("agency") or p.get("raw_ministry"),
                            "pub_date": p.get("pub_date"),
                            "title": _trim_text(str(p.get("title") or ""), 120),
                            "snippet": _trim_text(str(p.get("snippet") or p.get("body") or ""), 220),
                        }
                        for p in (out.get("results") or [])
                    ]
                    rendered = json.dumps({
                        "tier": 4,
                        "non_binding": True,
                        "notice": out.get("notice", PRESS_NOTICE_FALLBACK),
                        "results": slim_press,
                    }, ensure_ascii=False)
                else:
                    rendered = json.dumps(out, ensure_ascii=False)
                res = {"content": [{"type": "text", "text": rendered}], "isError": "error" in out}
            elif method == "ping":
                res = {}
            else:
                return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "method not found"}}
            return {"jsonrpc": "2.0", "id": rid, "result": res}
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": rid,
                "error": {"code": -32603, "message": f"internal error ({type(exc).__name__})"},
            }

    def handle_rpc(self, req: Any) -> dict[str, Any] | list[dict[str, Any]] | None:
        if isinstance(req, list):
            if not req:
                return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid request: empty batch"}}
            responses = [resp for item in req if (resp := self._handle_single_rpc(item)) is not None]
            return responses if responses else None
        return self._handle_single_rpc(req)

    def serve_stdio(self) -> None:
        # Read bytes when possible: one undecodable line must not end the server
        for line in getattr(sys.stdin, "buffer", sys.stdin):
            if not line.strip():
                continue
            try:
                req = json.loads(line.decode("utf-8") if isinstance(line, bytes) else line)
            except (ValueError, RecursionError):
                _write_rpc({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}})
                continue
            try:
                out = self.handle_rpc(req)
            except Exception as exc:
                out = {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32603, "message": f"internal error ({type(exc).__name__})"},
                }
            if out is not None:
                _write_rpc(out)


def _write_rpc(out: Any) -> None:
    text = json.dumps(out, ensure_ascii=False)
    try:
        text.encode(getattr(sys.stdout, "encoding", None) or "utf-8")
    except UnicodeEncodeError:
        text = json.dumps(out)
    sys.stdout.write(text + "\n")
    sys.stdout.flush()


def no_replies_text(index: FTSIndex) -> str:
    if index.has_agency_replies():
        return "맞는 공식 답변이 없습니다. 넣어 둔 답변에 없다는 뜻이지 규정이 없다는 뜻이 아닙니다."
    return ("넣어 둔 공식 답변이 없습니다. 이 키트에는 답변 자료가 들어 있지 않습니다. "
            "기관이 가진 답변을 data/replies/에 넣으면 여기에 나옵니다(모양: examples/replies_sample/).")


def format_replies_text(hits: list[dict[str, Any]]) -> str:
    """소관기관 공식 회신 목록을 사람과 모델이 함께 읽는 글로 만든다."""
    lines = []
    for h in hits:
        region = f" [지역:{h['region']}]" if h.get("region") else ""
        lines.append(f"[{h['ref']}] {h['source']}{region} | 대상: {h['target']}\n  {source_search._clean(h['agency_cite'])}")
    return "\n".join(lines)


def print_results(results: list[dict[str, Any]]) -> None:
    for r in results:
        region = f" [지역:{r['region']}]" if r.get("region") else ""
        if r["kind"] == "tag":
            vals = ", ".join(f"{k}={v}" for k, v in (r.get("fields") or {}).items() if v)
            print(
                f"[{r['ref']}] {r['state_label']} | {r['tag_id']} | {vals}\n"
                f"      인용: {r['cite'][:120]}\n"
                f"      출처: {r['source']}{region}"
            )
        else:
            print(f"[{r['ref']}] 원문 | {r['source']}{region}\n      {r['text'][:140]}")


def _print_citation_report(report: list[dict[str, Any]]) -> None:
    for r in report:
        notes = r["issues"] + [f"주의: {w}" for w in r.get("warnings", [])]
        print(("통과 " if r["ok"] else "문제 ") + r["sentence"] + ("  ← " + "; ".join(notes) if notes else ""))
    if report:
        print(f"[안내] {CITATION_NOTICE}")


def _resolve_cli_digest_store(args: argparse.Namespace) -> str | None:
    if getattr(args, "no_digests", False):
        return None
    if getattr(args, "digest_store", None):
        return str(args.digest_store)
    repo_root = Path(__file__).resolve().parent.parent
    repo_gov = (repo_root / "data" / "governance").resolve()
    target = Path(args.versions or args.view or "").resolve() if (args.versions or args.view) else None
    default_store = repo_root / DEFAULT_DIGEST_STORE
    if target is not None and (target == repo_gov or repo_gov in target.parents) and default_store.exists():
        return str(default_store)
    return None


def _resolve_cli_canonical(args: argparse.Namespace) -> tuple[str | None, str | None, list[str], bool]:
    if getattr(args, "no_canonical", False):
        return None, None, [], False
    c_root = getattr(args, "canonical_root", None)
    c_man = getattr(args, "canonical_manifest", None)
    extra = list(getattr(args, "canonical_dir", None) or [])
    if c_root or c_man or extra:
        return c_root, c_man, extra, True
    repo_root = Path(__file__).resolve().parent.parent
    repo_gov = (repo_root / "data" / "governance").resolve()
    target = Path(args.versions or args.view or "").resolve() if (args.versions or args.view) else None
    if target is not None and (target == repo_gov or repo_gov in target.parents):
        return (
            str(repo_root / DEFAULT_CANONICAL_ROOT),
            str(repo_root / DEFAULT_CANONICAL_MANIFEST),
            [],
            True,
        )
    return None, None, [], False


def _resolve_cli_bridges(args: argparse.Namespace) -> str | None:
    if getattr(args, "no_bridges", False):
        return None
    if getattr(args, "bridges_db", None):
        return str(args.bridges_db)
    env_p = os.environ.get("ONTOLOGY_BRIDGES_DB")
    if env_p and Path(env_p).is_file():
        return env_p
    repo_root = Path(__file__).resolve().parent.parent
    repo_gov = (repo_root / "data" / "governance").resolve()
    target = Path(args.versions or args.view or "").resolve() if (args.versions or args.view) else None
    default_b = repo_root / DEFAULT_BRIDGES_DB
    if target is not None and (target == repo_gov or repo_gov in target.parents) and default_b.is_file():
        return str(default_b)
    return None


def main() -> None:
    cg.use_utf8_stdio()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument(
        "cmd",
        choices=[
            "mcp", "replies", "search", "query", "answerable", "neighbors", "path",
            "god-nodes", "press-context", "digests", "interp", "canonical-status",
        ],
    )
    ap.add_argument("query", nargs="?")
    ap.add_argument("target", nargs="?", help="path 명령의 도착 노드")
    ap.add_argument("--source-db", default=None, help="mcp가 쓸 원문 색인(생략 시 ONTOLOGY_SOURCE_DB → data/source/index.db → 예시 자료)")
    ap.add_argument("--replies", default=None, help="기관이 넣은 공식 답변 폴더나 파일(생략 시 ONTOLOGY_REPLIES → data/replies)")
    ap.add_argument("--view")
    ap.add_argument("--ledger")
    ap.add_argument("--versions", help="ACTIVE 포인터가 있는 버전 폴더(핫리로드 지원, 생략 시 저장소 data/governance/versions 자동 사용)")
    ap.add_argument("--db", default=":memory:", help="SQLite FTS5+Graph DB 파일 경로(기본 :memory:)")
    ap.add_argument("--k", type=int, default=8)
    ap.add_argument("--hops", type=int, default=1)
    ap.add_argument("--rel", default=None)
    ap.add_argument("--min-confidence", default=graph.CONFIDENCE_INFERRED)
    ap.add_argument("--include-repo-data", action="store_true", help="confirmed/relations 데이터 자동 포함")
    ap.add_argument("--press-dir", default=None, help="gov-press-md 보도자료 디렉토리(비구속 context_only)")
    ap.add_argument("--press-jsonl", default=None, help="사전 수집된 press.jsonl 경로(비구속 context_only)")
    ap.add_argument("--digest-store", default=None, help=f"승격 digest 저장소 JSONL 경로(기본 자동 감지: {DEFAULT_DIGEST_STORE})")
    ap.add_argument("--no-digests", action="store_true", help="승격 digest 함께 조회 비활성화")
    ap.add_argument("--digest-k", type=int, default=3, help="search 시 함께 조회할 승격 digest 건수(기본 3)")
    ap.add_argument("--digest-layer", choices=["normative", "interpretation"], default=None, help="승격 digest 층 필터")
    ap.add_argument("--include-stubs", action="store_true", help="press-context 조회 시 첨부 의존 스텁 포함")
    ap.add_argument("--include-non-binding", action="store_true", help="neighbors 조회 시 비구속 보도자료(press) 이웃 포함")
    ap.add_argument("--agency", default=None, help="press-context 부처명 필터")
    ap.add_argument("--target-key", default=None, help="press-context 연계 규범 키 필터")
    # AutoRAG 2.0 4계층 서빙 옵션
    ap.add_argument("--region", default=None, help="조례·지자체 항목 조회 시 관할 지역(미지정 시 조례·지자체 전면 격리)")
    ap.add_argument("--include-context", action="store_true", help="Tier 4 비규범 보도자료(context_only)를 별도 구획으로 명시 포함(기본 숨김)")
    ap.add_argument("--max-tokens", type=int, default=DEFAULT_MAX_TOKENS, help=f"팩트카드(JSON 기준) 토큰 예산 상한. 머리말·안내문은 따로 붙음(기본 {DEFAULT_MAX_TOKENS})")
    ap.add_argument("--batches", default=None, help="조회할 승격 정본 배치 이름(쉼표 구분, 생략 시 전체)")
    ap.add_argument("--canonical-root", default=None, help=f"승격 정본 루트 폴더(기본 자동 감지: {DEFAULT_CANONICAL_ROOT})")
    ap.add_argument("--canonical-dir", action="append", default=[], help="추가 사용자 커스텀 승격 정본 폴더(복수 지정 가능)")
    ap.add_argument("--canonical-manifest", default=None, help=f"정본 매니페스트 JSON 경로(기본 자동 감지: {DEFAULT_CANONICAL_MANIFEST})")
    ap.add_argument("--no-canonical", action="store_true", help="로컬 승격 정본(runs/canonical) 비활성화(기본 원장 단독)")
    ap.add_argument("--bridges-db", default=None, help=f"결정론 브리지 SQLite 경로(기본 자동 감지: {DEFAULT_BRIDGES_DB})")
    ap.add_argument("--no-bridges", action="store_true", help="Tier 2 하위 행정규칙·별지서식 브리지 조회 비활성화")
    ap.add_argument("--4tier", dest="four_tier", action="store_true", help="search에서 AutoRAG 2.0 4계층 초경량 팩트카드 모드 강제 사용")
    ap.add_argument("--legacy", action="store_true", help="search에서 구 단일층 출력 모드 사용")
    ap.add_argument("--law-key", default=None, help="interp 명령에서 법령/조문 키 필터 또는 양방향 조회(예: LAW:001823/제2조)")
    ap.add_argument("--authority-tier", choices=["moleg_expc", "ministry_cgm"], default=None, help="interp 권위 층 필터")
    ap.add_argument("--json", dest="as_json", action="store_true", help="결과를 JSON으로 출력")
    ap.add_argument("--format", choices=["json", "text"], default=None, help="query 출력 형식(기본 json)")
    ap.add_argument("--log", help="질의 순위 로그 JSONL 경로(CLI·MCP 모두 지원)")
    ap.add_argument("--answer", help="search 뒤 이 답의 문장별 근거를 검사")
    a = ap.parse_args()

    if not a.versions and not a.view and not a.ledger:
        repo_root = Path(__file__).resolve().parent.parent
        default_vdir = repo_root / DEFAULT_VERSIONS_DIR
        if not (default_vdir / "ACTIVE").is_file() and (Path.cwd() / DEFAULT_VERSIONS_DIR / "ACTIVE").is_file():
            default_vdir = Path.cwd() / DEFAULT_VERSIONS_DIR
        if (default_vdir / "ACTIVE").is_file():
            a.versions = str(default_vdir)

    if a.query and len(a.query) > MAX_QUERY_CHARS:
        sys.exit(f"오류: {_query_too_long(a.query)}")
    c_root, c_man, c_extra, c_auto = _resolve_cli_canonical(a)
    batch_filter = [b.strip() for b in (a.batches or "").split(",") if b.strip()] or None

    try:
        idx = FTSIndex(
            view_path=a.view,
            ledger_path=a.ledger,
            versions_dir=a.versions,
            db_path=a.db,
            include_repo_data=a.include_repo_data,
            press_dir=a.press_dir,
            press_jsonl=a.press_jsonl,
            digest_store=_resolve_cli_digest_store(a),
            canonical_root=c_root,
            canonical_manifest=c_man,
            extra_canonical_dirs=c_extra,
            auto_canonical=c_auto,
            bridges_db=_resolve_cli_bridges(a),
            enable_bridges=not a.no_bridges,
            replies=agency_replies.ReplyStore(a.replies),
        )
    except (FileNotFoundError, ValueError, KeyError, RuntimeError, sqlite3.Error, OSError) as exc:
        sys.exit(f"오류: {exc}")
    try:
        if a.cmd == "mcp":
            MCPApp(idx, log_path=a.log, source_db=a.source_db).serve_stdio()
            return
        if a.cmd == "canonical-status":
            st = idx.canonical_status()
            st["disclaimer"] = DISCLAIMER
            print(json.dumps(st, ensure_ascii=False, indent=2))
            return
        if a.cmd == "god-nodes":
            out = idx.graph_god_nodes(limit=a.k, min_confidence=a.min_confidence)
            out["disclaimer"] = DISCLAIMER
            print(json.dumps(out, ensure_ascii=False, indent=2))
            return
        if a.cmd == "interp":
            if (a.law_key or a.query) and not (idx._canonical and any(True for _ in idx._canonical._iter_handles("interp"))):
                print("붙어 있는 해석례 정본이 없어 결과가 비어 있습니다. 해석이 없다는 뜻이 아닙니다. "
                      "--canonical-root로 정본 폴더를 지정하세요.", file=sys.stderr)
            if a.law_key and not a.query:
                hits = idx.lookup_interp_by_law(a.law_key, limit=a.k, authority_tier=a.authority_tier, batches=batch_filter)
                print(json.dumps({
                    "law_key": a.law_key,
                    "tier": 3,
                    "source_role": cg.SOURCE_ROLE_OFFICIAL_INTERP,
                    "non_normative": True,
                    "notice": TIER3_INTERP_NOTICE,
                    "results": hits,
                    "disclaimer": DISCLAIMER,
                }, ensure_ascii=False, indent=2))
                return
            if not a.query:
                sys.exit("질문(query) 또는 --law-key를 입력하세요.")
            hits = idx.search_interp(
                a.query,
                k=a.k,
                authority_tier=a.authority_tier,
                law_key=a.law_key if (a.law_key and "/" not in a.law_key) else None,
                article_key=a.law_key if (a.law_key and "/" in a.law_key) else None,
                batches=batch_filter,
            )
            print(json.dumps({
                "query": a.query,
                "tier": 3,
                "source_role": cg.SOURCE_ROLE_OFFICIAL_INTERP,
                "non_normative": True,
                "notice": TIER3_INTERP_NOTICE,
                "results": hits,
                "disclaimer": DISCLAIMER,
            }, ensure_ascii=False, indent=2))
            return
        if not a.query:
            sys.exit("질문(query) 또는 노드 ID를 입력하세요.")
        if a.cmd == "replies":
            try:
                hits = idx.search_agency_replies(a.query, k=a.k)
            except (source_search.SourceError, OSError) as exc:
                sys.exit(f"오류: {exc}")
            EvidenceRegistry().issue(hits)
            print(json.dumps(hits, ensure_ascii=False, indent=2) if a.as_json else format_replies_text(hits) if hits else no_replies_text(idx))
            return
        if a.cmd == "digests":
            hits = idx.search_digests(a.query, k=a.k, layer=a.digest_layer)
            print(json.dumps({
                "query": a.query,
                "normative_isolated": True,
                "notice": DIGEST_NOTICE,
                "results": hits,
                "disclaimer": DISCLAIMER,
            }, ensure_ascii=False, indent=2))
            return
        if a.cmd == "press-context":
            hits = idx.search_press_context(
                a.query,
                k=a.k,
                include_stubs=a.include_stubs,
                agency=a.agency,
                target_key=a.target_key,
            )
            print(json.dumps({
                "query": a.query,
                "source_role": cg.SOURCE_ROLE_CONTEXT_ONLY,
                "non_binding": True,
                "notice": PRESS_NOTICE_FALLBACK,
                "results": hits,
                "disclaimer": DISCLAIMER,
            }, ensure_ascii=False, indent=2))
            return
        if a.cmd == "neighbors":
            out = idx.graph_neighbors(
                a.query,
                hops=a.hops,
                rel=a.rel,
                min_confidence=a.min_confidence,
                limit=a.k,
                include_non_binding=a.include_non_binding,
            )
            out["disclaimer"] = DISCLAIMER
            print(json.dumps(out, ensure_ascii=False, indent=2))
            return
        if a.cmd == "path":
            if not a.target:
                sys.exit("path 명령은 출발 노드와 도착 노드 두 개가 필요합니다.")
            out = idx.graph_shortest_path(a.query, a.target, min_confidence=a.min_confidence)
            out["disclaimer"] = DISCLAIMER
            print(json.dumps(out, ensure_ascii=False, indent=2))
            return
        if a.cmd == "answerable":
            print(json.dumps(idx.check_answerable(a.query, region=a.region), ensure_ascii=False))
            return
        if a.cmd == "query" or (not a.legacy and (a.four_tier or a.region or a.include_context or c_auto or idx._canonical is not None)):
            reg = EvidenceRegistry()
            out = idx.search_4tier(
                a.query,
                k=a.k,
                region=a.region,
                include_context=a.include_context,
                include_digests=not a.no_digests,
                digest_k=a.digest_k,
                max_tokens=a.max_tokens,
                batches=batch_filter,
                registry=reg,
                session_id="cli",
                log=a.log,
            )
            use_json = a.as_json or (a.cmd == "query" and a.format != "text")
            report = check_citations(a.answer, reg.resolve(session_id="cli", query_id=out["query_id"])) if a.answer else []
            if use_json:
                if a.answer:
                    out["citation_report"] = report
                    out["citation_notice"] = CITATION_NOTICE
                print(json.dumps(out, ensure_ascii=False, indent=2))
            else:
                print(format_fact_cards_text(out))
                _print_citation_report(report)
            return
        res, issued, _ = idx.search(a.query, k=a.k, log=a.log)
        print_results(res)
        if not a.no_digests and idx.digest_count > 0:
            dhits = idx.search_digests(a.query, k=a.digest_k, layer=a.digest_layer)
            if dhits:
                print("\n[승격 digest 참고 (규범층 [eN] 분리)]")
                for d in dhits:
                    print(f"  - {d['digest_id']} ({d['state_label']}, layer={d['layer']}) | {d['title']} | 근거={d['unit_key']}")
                    print(f"    인용: {str(d.get('cite') or '')[:120]}")
        print(json.dumps(idx.check_answerable(a.query, region=a.region), ensure_ascii=False))
        if a.answer:
            _print_citation_report(check_citations(a.answer, issued))
    except (FileNotFoundError, ValueError, KeyError, RuntimeError, sqlite3.Error, OSError) as exc:
        sys.exit(f"오류: {exc}")
    finally:
        idx.close()


if __name__ == "__main__":
    main()
