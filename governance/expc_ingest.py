#!/usr/bin/env python3
"""법령해석례(EXPC)·중앙부처 1차 해석(CGM) 공식 유권해석 수집·정규화·양방향 그래프·SQLite FTS5 모듈.

법제처 법령해석례(expc, 정부 최종 유권해석)와 중앙행정기관 1차 해석(cgm_expc, 부처 유권해석)의
관련법령(related_laws) 및 본문 인용을 정규화 파싱하여:
  1. 권위 등급(tier/source_layer)이 명확히 분리된 공식 유권해석 노드(EXPC:<id>, CGM:<target>:<id>)를 생성하고,
  2. 기존 불변 법령·조문 키(LAW:<law_id>, LAW:<law_id>/제N조 및 미등록 법령 LAW_REF:<norm>)와
     양방향 참조 엣지(LAW ↔ EXPC/CGM)로 연결하며,
  3. SQLite FTS5 + 조문 인덱스 DB(expc_docs, expc_fts, expc_links, expc_law_nodes)를 구축한다.

원칙:
  - 공식 유권해석(EXPC/CGM)은 최종 사용자에게 그대로 서빙하기 위한 것이 아니라,
    태깅·감사의 판단 기준(규칙책·골드 기준점)을 확정·교정하고 현장 혼선 조문을 식별하기 위한
    공식 근거층(source_role='official_interpretation')이다.
  - 기존 Layer 1 규범 대조(근-1~4)·Layer 3 민원 인증(회-1)·PRESS 비구속 컨텍스트와 계층을 명확히 분리한다.

외부 패키지 의존성 없이 Python 3.11+ 표준 라이브러리와 SQLite FTS5만 사용한다.
서호성 개인 실험 도구 · 행정안전부 공식 서비스 아님.

실행:
  python3 -m governance.expc_ingest build-db --expc-db <expc.db> --out-db <expc_index.db> [--lawids-db <lawids.db>] [--out-stats <stats.json>]
  python3 -m governance.expc_ingest lookup --db <expc_index.db> --law-key LAW:001592/제37조
  python3 -m governance.expc_ingest search "<질의>" --db <expc_index.db> [--k 10]
"""

from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import json
import re
import sqlite3
import sys
from urllib.parse import quote as _url_quote
import unicodedata
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator

try:
    from . import DISCLAIMER, citation_guard as cg, press_ingest as pi
except ImportError:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import citation_guard as cg  # type: ignore[no-redef]
    import press_ingest as pi  # type: ignore[no-redef]
    DISCLAIMER = "서호성 개인 실험 도구 · 행정안전부 공식 서비스 아님"

# --- 권위 등급 및 계층 상수 ---------------------------------------------------

SOURCE_ROLE_OFFICIAL_INTERP = cg.SOURCE_ROLE_OFFICIAL_INTERP  # "official_interpretation"

SOURCE_LAYER_EXPC = "official_expc"
SOURCE_LAYER_CGM = "ministry_cgm_expc"

AUTHORITY_TIER_EXPC = "moleg_expc"     # 권위 등급 1: 법제처 법령해석례 (법령해석심의위원회 심의)
AUTHORITY_TIER_CGM = "ministry_cgm"    # 권위 등급 2: 중앙부처 1차 유권해석 (37개 중앙행정기관)

AUTHORITY_RANK: dict[str, int] = {
    AUTHORITY_TIER_EXPC: 2,
    AUTHORITY_TIER_CGM: 1,
}

# 38개 수집 대상 코드 → 공식 중앙행정기관명 폴백 사전
TARGET_AGENCY_FALLBACK: dict[str, str] = {
    "expc": "법제처",
    "moelCgmExpc": "고용노동부",
    "molitCgmExpc": "국토교통부",
    "mfdsCgmExpc": "식품의약품안전처",
    "moisCgmExpc": "행정안전부",
    "meCgmExpc": "기후에너지환경부",
    "mohwCgmExpc": "보건복지부",
    "kfsCgmExpc": "산림청",
    "kcsCgmExpc": "관세청",
    "mofCgmExpc": "해양수산부",
    "kipoCgmExpc": "지식재산처",
    "ppsCgmExpc": "조달청",
    "motieCgmExpc": "산업통상부",
    "khsCgmExpc": "국가유산청",
    "nfaCgmExpc": "소방청",
    "npaCgmExpc": "경찰청",
    "dapaCgmExpc": "방위사업청",
    "mpvaCgmExpc": "국가보훈부",
    "mndCgmExpc": "국방부",
    "msitCgmExpc": "과학기술정보통신부",
    "mojCgmExpc": "법무부",
    "mafraCgmExpc": "농림축산식품부",
    "moeCgmExpc": "교육부",
    "mpmCgmExpc": "인사혁신처",
    "rdaCgmExpc": "농촌진흥청",
    "mmaCgmExpc": "병무청",
    "mouCgmExpc": "통일부",
    "mogefCgmExpc": "성평등가족부",
    "kmaCgmExpc": "기상청",
    "mofaCgmExpc": "외교부",
    "mcstCgmExpc": "문화체육관광부",
    "molegCgmExpc": "법제처",
    "naaccCgmExpc": "행정중심복합도시건설청",
    "kcgCgmExpc": "해양경찰청",
    "mssCgmExpc": "중소벤처기업부",
    "kostatCgmExpc": "국가데이터처",
    "kdcaCgmExpc": "질병관리청",
    "okaCgmExpc": "재외동포청",
}

# 약칭 등록에서 배제할 일반어·지시어
_GENERIC_ALIAS_STOP = frozenset({
    "법", "영", "규칙", "시행령", "시행규칙", "이법", "이영", "이규칙",
    "구법", "구영", "구규칙", "현행법", "개정법", "종전법", "관련법", "관계법",
    "관련법령", "관계법령", "관련규정", "해당법", "해당법령", "해당규정",
    "상위법", "하위법", "특별법", "특례법", "기본법", "일반법", "개별법",
    "일반조건", "특수조건", "계약조건", "시행규정", "운영규정", "관리규정",
    "처리규정", "지급규정", "설치규정", "지정기준", "평가기준", "심사기준",
    "적용기준", "산정기준", "작성기준", "인정기준", "허가기준", "등록기준",
    "세부기준", "표준기준", "예규", "훈령", "고시", "지침", "규정", "기준",
    "법률", "대통령령", "총리령", "부령", "조례", "규칙", "행정규칙", "자치법규",
    "방법", "기법", "수법", "화법", "문법", "어법", "헌법", "민법", "형법", "상법",
})

# 자주 쓰이는 법령 관용 약칭(코퍼스 자동 수집과 함께 기본 제공)
BUILTIN_LAW_ALIASES: dict[str, str] = {
    "국토계획법": "국토의 계획 및 이용에 관한 법률",
    "국계법": "국토의 계획 및 이용에 관한 법률",
    "토지보상법": "공익사업을 위한 토지 등의 취득 및 보상에 관한 법률",
    "공익사업법": "공익사업을 위한 토지 등의 취득 및 보상에 관한 법률",
    "도시정비법": "도시 및 주거환경정비법",
    "도정법": "도시 및 주거환경정비법",
    "기간제법": "기간제 및 단시간근로자 보호 등에 관한 법률",
    "파견법": "파견근로자 보호 등에 관한 법률",
    "공유재산법": "공유재산 및 물품 관리법",
    "옥외광고물법": "옥외광고물 등의 관리와 옥외광고산업 진흥에 관한 법률",
    "국가계약법": "국가를 당사자로 하는 계약에 관한 법률",
    "지방계약법": "지방자치단체를 당사자로 하는 계약에 관한 법률",
    "정보공개법": "공공기관의 정보공개에 관한 법률",
    "공유수면법": "공유수면 관리 및 매립에 관한 법률",
    "산림자원법": "산림자원의 조성 및 관리에 관한 법률",
    "산업입지법": "산업입지 및 개발에 관한 법률",
    "산업집적법": "산업집적활성화 및 공장설립에 관한 법률",
    "개발제한구역법": "개발제한구역의 지정 및 관리에 관한 특별조치법",
    "소규모주택정비법": "빈집 및 소규모주택 정비에 관한 특례법",
    "근기법": "근로기준법",
    "노조법": "노동조합 및 노동관계조정법",
    "산안법": "산업안전보건법",
    "근참법": "근로자참여 및 협력증진에 관한 법률",
    "고보법": "고용보험법",
    "산재법": "산업재해보상보험법",
    "건기법": "건설기술 진흥법",
    "건산법": "건설산업기본법",
    "주거기본법": "주거기본법",
    "민간임대주택법": "민간임대주택에 관한 특별법",
    "재난안전법": "재난 및 안전관리 기본법",
    "자본시장법": "자본시장과 금융투자업에 관한 법률",
    "여객자동차법": "여객자동차 운수사업법",
    "화물자동차법": "화물자동차 운수사업법",
    "화관법": "화학물질관리법",
    "화평법": "화학물질의 등록 및 평가 등에 관한 법률",
    "국가유공자법": "국가유공자 등 예우 및 지원에 관한 법률",
    "공무원노조법": "공무원의 노동조합 설립 및 운영 등에 관한 법률",
    "남녀고용평등법": "남녀고용평등과 일·가정 양립 지원에 관한 법률",
    "퇴직급여법": "근로자퇴직급여 보장법",
    "식위법": "식품위생법",
    "약사법": "약사법",
    "의료법": "의료법",
    "건강기능식품법": "건강기능식품에 관한 법률",
    "연구실안전법": "연구실 안전환경 조성에 관한 법률",
    "지방공무원수당규정": "지방공무원 수당 등에 관한 규정",
    "공무원수당규정": "공무원수당 등에 관한 규정",
    "공무원보수규정": "공무원보수규정",
    "행정절차법": "행정절차법",
    "민원처리법": "민원 처리에 관한 법률",
    "개인정보보호법": "개인정보 보호법",
}

# --- 정규식 -------------------------------------------------------------------

_WS_RE = re.compile(r"\s+")
_DOT_RE = re.compile(r"[ㆍ·∙•‧․]")
_WORD_RE = re.compile(r"[가-힣\u4e00-\u9fffA-Za-z0-9]+")
_HANGUL_3PLUS_RE = re.compile(r"^[가-힣]{3,}$")

# 꺾쇠 인용: 「법령명」 [시행령|시행규칙] [제N조(의M) ...]
_BRACKET_CITE_RE = re.compile(
    r"「([^」]{2,80})」\s*(시행령|시행규칙)?"
    r"((?:\s*(?:별표\s*\d+(?:의\d+)?|부칙\s*제\d+조(?:의\d+)?|제\d+조(?:의\d+)?(?:제\d+항)?(?:제\d+호)?(?:[가-힣]목)?)"
    r"(?:\s*(?:,|및|·|ㆍ|내지|~|∼|또는)\s*(?:제\d+조(?:의\d+)?(?:제\d+항)?(?:제\d+호)?|제\d+항|제\d+호))*)*)"
)
_ARTICLE_RE = re.compile(r"(제\d+조(?:의\d+)?)")
_ARTICLE_FULL_RE = re.compile(r"(제\d+조(?:의\d+)?)(?:(제\d+항))?(?:(제\d+호))?")
_LOCAL_ALIAS_RE = re.compile(
    r"「([^」]{2,80})」\s*(시행령|시행규칙)?\s*\(\s*이하\s*[“\"\'‘]([가-힣A-Za-z0-9·ㆍ\s]{1,40}?)[”\"\'’](?:이?라\s*한?다|이?라\s*함)"
)
_SAME_LAW_REF_RE = re.compile(
    r"(같은\s*(?:법|법률|영|시행령|규칙|시행규칙)|동\s*(?:법|영|규칙))"
    r"(?:\s*(시행령|시행규칙))?\s*(제\d+조(?:의\d+)?(?:제\d+항)?(?:제\d+호)?)"
)
_UNBRACKET_LAW_ART_RE = re.compile(
    r"([가-힣A-Za-z0-9·ㆍ]{2,36}(?:법률|법|시행령|시행규칙|특례법|기본법|특별법|규정))\s*(제\d+조(?:의\d+)?)"
)
_STATUTE_SUFFIX_RE = re.compile(
    r"(?:법률|법|시행령|시행규칙|조례|규칙|규정|특례법|기본법|특별법|훈령|예규|고시|지침)$"
)
_OLD_PREFIX_RE = re.compile(r"^(?:구|현행|종전|개정|신|구법|폐지)\s+")
_PAREN_TAIL_RE = re.compile(r"\([^)]*\)\s*$")
_RL_SPLIT_RE = re.compile(r"\s*(?:/|;|\n|\|)\s*")
_RIGHT_ATTACHED_OK_RE = re.compile(
    r"^(?:은|는|이|가|을|를|의|에|으로|로|과|와|및|등|도|만|부터|까지|상|중|개정|제정|폐지|위반|준수|적용|제\d|별표|부칙)"
)

# PII 정화용 정규식(tools/check_public.sh 준수)
_PII_PHONE_RE = re.compile(
    r"(?<![0-9])(?:0[0-9]{1,2}|1[5-9][0-9]{2})[-.)]\s?[0-9]{3,4}[-.\s][0-9]{4}(?![0-9])"
    r"|(?<![A-Za-z0-9])(?:\+820?|0)(?:2[0-9]{7,8}|(?:1[016789]|[3-6][1-5]|70)[0-9]{7,8})(?![A-Za-z0-9])"
    r"|(?<![A-Za-z0-9])0(?:2|[3-6][1-5])-[0-9]{4}(?![A-Za-z0-9-])"
)
_PII_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_PII_RRN_RE = re.compile(r"(?<![0-9])[0-9]{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12][0-9]|3[01])\s?-\s?[1-4][0-9]{6}(?![0-9])")

_EXPC_STOP = frozenset({
    "어디", "누가", "누구", "무엇", "언제", "어떻", "얼마", "하나", "인가요", "있나", "되나",
    "관한", "대한", "경우", "때는", "합니다", "한다", "해야", "하여야", "있습니다", "있다", "없다",
    "따라", "따른", "위해", "위한", "통해", "대해", "관련", "사항", "내용", "기준", "방법",
    "여부", "질의", "회신", "해석", "민원인", "사안", "경우에", "있는지", "해당하는지", "보아야",
    "아니라", "아니하고", "규정하고", "말하는", "포함되는지", "가능한지", "적용되는지",
})
_PARTICLE_GRAMS = frozenset({
    "으로", "에게", "에서", "부터", "까지", "이며", "이고", "이나",
    "에는", "에도", "에만", "에서는", "으로의",
})


def _norm_key(text: str | None) -> str:
    s = unicodedata.normalize("NFC", text or "")
    s = _DOT_RE.sub("·", s)
    return _WS_RE.sub("", s).lower()


def _clean_text(text: str | None, max_len: int = 280) -> str:
    s = _WS_RE.sub(" ", (text or "").strip())
    if len(s) <= max_len:
        return s
    return s[: max_len - 1].rstrip() + "…"


def sanitize_public_text(text: str | None) -> str:
    """공개 산출물(JSON/JSONL/MD)에 전화번호·내선꼬리·이메일·주민등록번호가 남지 않도록 마스킹한다."""
    s = str(text or "")
    if not s:
        return ""
    s = _PII_EMAIL_RE.sub("[이메일 생략]", s)
    s = _PII_RRN_RE.sub("[식별번호 생략]", s)
    s = _PII_PHONE_RE.sub("[연락처 생략]", s)
    s = re.sub(r"\[연락처 생략\](?:[, ~/∼-]+[0-9]{1,4})+", "[연락처 생략]", s)
    return s


def normalize_interp_date(raw_date: str | None) -> tuple[str, int]:
    """YYYYMMDD 또는 YYYY-MM-DD 해석일자를 (ISO YYYY-MM-DD, year_int)로 정규화한다."""
    s = (raw_date or "").strip()
    if not s:
        return "", 0
    digits = re.sub(r"[^0-9]", "", s)
    if len(digits) >= 8:
        y = int(digits[:4])
        m = int(digits[4:6])
        d = int(digits[6:8])
        if 1948 <= y <= 2035 and 1 <= m <= 12 and 1 <= d <= 31:
            return f"{y:04d}-{m:02d}-{d:02d}", y
    if len(digits) >= 4:
        y = int(digits[:4])
        if 1948 <= y <= 2035:
            return f"{y:04d}", y
    return "", 0


def classify_authority(target: str) -> tuple[str, str, str, str, int]:
    """대상 코드(target)로 (kind, src_type, source_layer, authority_tier, authority_rank)를 반환한다."""
    t = (target or "").strip()
    if t == "expc":
        return ("expc", "EXPC", SOURCE_LAYER_EXPC, AUTHORITY_TIER_EXPC, AUTHORITY_RANK[AUTHORITY_TIER_EXPC])
    return ("cgm_expc", "CGM", SOURCE_LAYER_CGM, AUTHORITY_TIER_CGM, AUTHORITY_RANK[AUTHORITY_TIER_CGM])


def normalize_agency_name(raw_org: str | None, *, target: str = "") -> str:
    """해석기관·질의기관명을 중앙행정기관 화이트리스트 우선으로 정규화한다."""
    raw = unicodedata.normalize("NFC", (raw_org or "").strip())
    if raw:
        normed = pi.normalize_agencies(raw)
        if normed:
            return normed[0]
    if target and target in TARGET_AGENCY_FALLBACK:
        return TARGET_AGENCY_FALLBACK[target]
    return raw


def _expc_fts_tokenize(text: str) -> str:
    """SQLite FTS5 unicode61용 한국어 토큰화(어절 + 2음절보호 어간 + 한글 3자 이상 2-gram)."""
    norm_words = _WORD_RE.findall(cg.strip_hist(text or ""))
    tokens: list[str] = []
    for w in norm_words:
        wl = w.lower()
        tokens.append(wl)
        stem = cg.strip_particle(wl)
        if stem and stem != wl and len(stem) >= 2:
            tokens.append(stem)
        base = stem if len(stem) >= 2 else wl
        if _HANGUL_3PLUS_RE.match(base):
            for i in range(len(base) - 1):
                tokens.append(base[i:i + 2])
    return " ".join(tokens)


def build_expc_fts_query(query: str, *, max_terms: int = 28) -> str:
    """자연어 질의를 SQLite FTS5 MATCH 표현식으로 안전하게 변환한다."""
    raw_words = _WORD_RE.findall(query or "")
    primary_terms: list[str] = []
    gram_terms: list[str] = []
    seen: set[str] = set()

    for w in raw_words:
        wl = w.lower()
        stem = cg.strip_particle(wl)
        base = stem if len(stem) >= 2 else wl
        for c in (wl, stem):
            if c and len(c) >= 2 and c not in seen and c not in _EXPC_STOP:
                seen.add(c)
                primary_terms.append(f'"{c.replace(chr(34), "")}"')
        if _HANGUL_3PLUS_RE.match(base) and base not in _EXPC_STOP:
            for i in range(len(base) - 1):
                g2 = base[i:i + 2]
                if g2 not in _PARTICLE_GRAMS and g2 not in _EXPC_STOP and g2 not in seen:
                    seen.add(g2)
                    gram_terms.append(f'"{g2}"')

    terms = primary_terms[:max_terms]
    if len(terms) < max_terms:
        terms.extend(gram_terms[: max_terms - len(terms)])
    if not terms:
        for w in raw_words[:12]:
            wl = w.lower().replace('"', "")
            if wl:
                terms.append(f'"{wl}"')
    return " OR ".join(terms)


# --- 법령명·약칭 → 불변 LAW:<law_id> 카탈로그 ----------------------------------

class StatuteCatalog:
    """법령명·약칭을 불변 키(LAW:<law_id>) 또는 참조 키(LAW_REF:<norm>)로 정규화하는 결정론적 카탈로그."""

    def __init__(self) -> None:
        # norm_name -> (law_key, canonical_name)
        self.norm_to_law: dict[str, tuple[str, str]] = {}
        # law_key -> canonical_name
        self.key_to_name: dict[str, str] = {}
        # norm_alias -> (law_key, canonical_name)
        self.alias_to_law: dict[str, tuple[str, str]] = {}
        # 길이별 접미사 인덱스(오염된 related_laws 접두어 정제용)
        self._suffix_keys: dict[str, tuple[str, str]] = {}
        self._suffix_lens: list[int] = []
        self._trie: dict[str, Any] = {}
        self._max_depth: int = 0
        self._built: bool = False

    def register_law(self, law_id: str, law_name: str, *, src_type: str = "LAW") -> None:
        lid = str(law_id or "").strip()
        lname = _WS_RE.sub(" ", unicodedata.normalize("NFC", str(law_name or "").strip()))
        if not lid or not lname:
            return
        lkey = lid if ":" in lid else f"{src_type}:{lid}"
        nk = _norm_key(lname)
        if not nk or len(nk) < 2:
            return
        # 불변 LAW:<id> 우선 보존(LAW_REF로 덮어쓰지 않음)
        prev = self.norm_to_law.get(nk)
        if prev is None or (prev[0].startswith("LAW_REF:") and lkey.startswith("LAW:")):
            self.norm_to_law[nk] = (lkey, lname)
        self.key_to_name.setdefault(lkey, lname)
        self._built = False

    def register_alias(self, alias: str, target_law_name: str) -> bool:
        na = _norm_key(alias)
        if not na or len(na) < 3 or na in _GENERIC_ALIAS_STOP:
            return False
        if na in self.norm_to_law:
            return False
        nt = _norm_key(target_law_name)
        hit = self.norm_to_law.get(nt)
        if not hit:
            return False
        self.alias_to_law.setdefault(na, hit)
        # 시행령/시행규칙 파생 약칭 자동 등록
        if not na.endswith(("시행령", "시행규칙")):
            for suf in ("시행령", "시행규칙"):
                sub_hit = self.norm_to_law.get(nt + suf)
                if sub_hit:
                    self.alias_to_law.setdefault(na + suf, sub_hit)
        self._built = False
        return True

    def load_ledger_rows(self, ledger_rows: Iterable[dict[str, Any]]) -> int:
        added = 0
        for row in ledger_rows:
            if cg.is_non_binding_row(row) or cg.is_official_interp_row(row):
                continue
            st = str(row.get("src_type") or "").upper()
            if st != "LAW":
                continue
            doc_id = str(row.get("doc_id") or "")
            law_name = str(row.get("law_name") or "")
            if doc_id and law_name:
                self.register_law(doc_id, law_name)
                added += 1
        return added

    def load_repo_catalog(self, repo_root: str | Path | None = None) -> int:
        """저장소 내 ledger.jsonl · confirmed/snapshot.csv · candidate/law_maps.part01.jsonl.gz에서 법령 카탈로그를 적재한다."""
        root = Path(repo_root) if repo_root else Path(__file__).resolve().parents[1]
        before = len(self.norm_to_law)

        ledger_p = root / "data" / "governance" / "ledger.jsonl"
        if ledger_p.exists():
            self.load_ledger_rows(cg.load_jsonl(ledger_p, allow_missing=True))

        snap_p = root / "data" / "confirmed" / "snapshot.csv"
        if snap_p.exists():
            with snap_p.open("r", encoding="utf-8-sig", newline="") as f:
                for row in csv.DictReader(f):
                    sid = str(row.get("subject_id") or "")
                    sname = str(row.get("subject_name") or "")
                    m = re.match(r"^LAW:(\d+):", sid)
                    if m and sname:
                        lname = re.sub(r"\s+제\d+조.*$", "", sname).strip()
                        self.register_law(m.group(1), lname)

        maps_p = root / "data" / "candidate" / "law_maps.part01.jsonl.gz"
        if maps_p.exists():
            with gzip.open(maps_p, "rt", encoding="utf-8") as f:
                for line in f:
                    if not line.strip():
                        continue
                    r = json.loads(line)
                    sid = str(r.get("subject_id") or "")
                    sname = str(r.get("subject_name") or "")
                    m = re.match(r"^LAW:(\d+):", sid)
                    if m and sname:
                        lname = re.sub(r"\s+제\d+조.*$", "", sname).strip()
                        self.register_law(m.group(1), lname)

        return len(self.norm_to_law) - before

    def load_lawids_db(self, lawids_db: str | Path) -> int:
        """외부 법령 ID 마스터 SQLite(law 테이블: law_id, name)에서 전체 법령 카탈로그를 적재한다."""
        p = Path(lawids_db)
        if not p.exists():
            return 0
        before = len(self.norm_to_law)
        con = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
        try:
            for lid, name in con.execute("SELECT law_id, name FROM law"):
                self.register_law(str(lid or ""), str(name or ""))
        finally:
            con.close()
        return len(self.norm_to_law) - before

    def load_builtin_aliases(self) -> int:
        cnt = 0
        for short, full in BUILTIN_LAW_ALIASES.items():
            if self.register_alias(short, full):
                cnt += 1
        return cnt

    def harvest_aliases_from_expc_db(self, expc_db: str | Path, *, min_freq: int = 2) -> int:
        """expc.db 본문의 '「정식법령명」(이하 "약칭"이라 함)' 패턴에서 공식 약칭 사전을 결정론적으로 수집한다."""
        p = Path(expc_db)
        if not p.exists():
            return 0
        counts: dict[str, Counter[str]] = defaultdict(Counter)
        con = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
        try:
            for qs, rsn, ans in con.execute("SELECT query_summary, reason, answer FROM bodies"):
                txt = f"{qs or ''}\n{rsn or ''}\n{ans or ''}"
                if "이하" not in txt or "「" not in txt:
                    continue
                for full, sub, short in _LOCAL_ALIAS_RE.findall(txt):
                    full_name = _WS_RE.sub(" ", full).strip()
                    if sub and not full_name.endswith(sub):
                        full_name = f"{full_name} {sub}"
                    na = _norm_key(short)
                    if (
                        len(na) < 3
                        or na in _GENERIC_ALIAS_STOP
                        or not _STATUTE_SUFFIX_RE.search(na)
                    ):
                        continue
                    counts[na][full_name] += 1
        finally:
            con.close()

        added = 0
        for na, ctr in counts.items():
            best_full, freq = ctr.most_common(1)[0]
            total = sum(ctr.values())
            if freq >= min_freq and freq / max(1, total) >= 0.65:
                if self.register_alias(na, best_full):
                    added += 1
        return added

    def build_indexes(self) -> None:
        """트라이 및 접미사 조회 인덱스를 구축한다."""
        self._suffix_keys = {}
        self._trie = {}
        self._max_depth = 0

        combined: dict[str, tuple[str, str]] = {}
        for nk, val in self.norm_to_law.items():
            combined[nk] = val
        for na, val in self.alias_to_law.items():
            combined.setdefault(na, val)

        lens: set[int] = set()
        for k, val in combined.items():
            if len(k) >= 3 and k not in _GENERIC_ALIAS_STOP:
                self._suffix_keys[k] = val
                lens.add(len(k))
                node = self._trie
                for ch in k:
                    nxt = node.get(ch)
                    if nxt is None:
                        nxt = {}
                        node[ch] = nxt
                    node = nxt
                node[""] = (val[0], val[1], k)
                if len(k) > self._max_depth:
                    self._max_depth = len(k)
        self._suffix_lens = sorted(lens, reverse=True)
        self._built = True

    def resolve_name(
        self,
        raw_name: str,
        *,
        allow_suffix_cleanup: bool = False,
    ) -> tuple[str, str, bool] | None:
        """법령명 후보를 (law_key, canonical_name, catalog_matched)로 정규화한다."""
        if not self._built:
            self.build_indexes()
        s = unicodedata.normalize("NFC", str(raw_name or "").strip())
        if not s:
            return None
        # 꺾쇠·따옴표·말미 괄호 부연 정리
        s = s.replace("「", "").replace("」", "").replace("『", "").replace("』", "")
        s = _PAREN_TAIL_RE.sub("", s).strip()
        s = _WS_RE.sub(" ", s).strip(" ,.;:·ㆍ-[]()")
        s = _OLD_PREFIX_RE.sub("", s).strip()
        if len(s) < 2:
            return None

        nk = _norm_key(s)
        if not nk or len(nk) < 2:
            return None

        # 1) 카탈로그 정확 일치
        hit = self.norm_to_law.get(nk)
        if hit:
            return hit[0], hit[1], True

        # 2) 공식 약칭 일치
        hit = self.alias_to_law.get(nk)
        if hit:
            return hit[0], hit[1], True

        # 3) "구법령명" 붙어쓰기('구건축법' 등) 처리
        if nk.startswith("구") and len(nk) >= 4:
            hit_old = self.norm_to_law.get(nk[1:]) or self.alias_to_law.get(nk[1:])
            if hit_old:
                return hit_old[0], hit_old[1], True

        # 4) 오염된 related_laws 접두어 정제('경우에는지방세법시행규칙', '의료행위는의료법' 등)
        if allow_suffix_cleanup and len(nk) >= 5:
            for length in self._suffix_lens:
                if length >= len(nk):
                    continue
                if length < 3:
                    break
                cand = nk[-length:]
                sh = self._suffix_keys.get(cand)
                if sh:
                    # 접미사가 유효한 공식 법령이고 앞부분이 조사/어미·일반어로 끝날 때 채택
                    prefix = nk[:-length]
                    if len(prefix) <= 18 and re.fullmatch(r"[가-힣a-z0-9·]+", prefix):
                        return sh[0], sh[1], True

        # 5) 미등록 법령 폴백(유효한 법령 접미사를 가진 경우만)
        if _STATUTE_SUFFIX_RE.search(s) and nk not in _GENERIC_ALIAS_STOP and len(nk) >= 3:
            if s.endswith("조례"):
                return f"ORDIN_REF:{nk}", s, False
            if s.endswith(("훈령", "예규", "고시", "지침")):
                return f"ADMRUL_REF:{nk}", s, False
            return f"LAW_REF:{nk}", s, False

        return None

    def scan_trie_laws(self, text: str, *, max_hits: int = 4) -> list[tuple[str, str]]:
        """텍스트에서 카탈로그에 등재된 법령명을 단어 경계·시행령 보호를 적용해 최장 일치 스캔한다."""
        if not self._built:
            self.build_indexes()
        if not self._trie or not text:
            return []
        norm_text, word_starts = pi.PressTargetMatcher._norm_with_word_starts(text)
        if not norm_text:
            return []
        n_len = len(norm_text)
        hits: list[tuple[str, str]] = []
        seen: set[str] = set()
        root = self._trie
        i = 0
        while i < n_len and len(hits) < max_hits:
            if not word_starts[i]:
                i += 1
                continue
            node = root.get(norm_text[i])
            if node is None:
                i += 1
                continue
            best: tuple[str, str, str] | None = None
            best_end = -1
            end_lim = min(n_len, i + self._max_depth)
            for j in range(i, end_lim):
                if j > i:
                    node = node.get(norm_text[j])
                    if node is None:
                        break
                term = node.get("")
                if term is not None:
                    lkey, lname, mkey = term
                    if pi.PressTargetMatcher._right_boundary_ok(mkey, norm_text, j + 1, word_starts):
                        best = (lkey, lname, mkey)
                        best_end = j + 1
            if best is not None and best_end > i:
                if best[0] not in seen:
                    seen.add(best[0])
                    hits.append((best[0], best[1]))
                i = best_end
            else:
                i += 1
        return hits


# --- 법령·조문 인용 정규화 파서 ------------------------------------------------

def _extract_articles_from_tail(tail: str) -> list[tuple[str, str]]:
    """인용 꼬리 문자열에서 (제N조(의M), 세부항호) 목록을 추출한다."""
    if not tail:
        return []
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for art, hang, ho in _ARTICLE_FULL_RE.findall(tail):
        sub = "/".join(x for x in (hang, ho) if x)
        if art not in seen:
            seen.add(art)
            out.append((art, sub))
    return out


def _parse_related_laws_field(
    related_laws: str,
    catalog: StatuteCatalog,
) -> list[dict[str, Any]]:
    """CGM related_laws 구조화 필드를 파싱해 법령·조문 인용 목록을 반환한다."""
    if not related_laws or not related_laws.strip():
        return []
    results: list[dict[str, Any]] = []
    for raw_seg in _RL_SPLIT_RE.split(related_laws.strip()):
        seg = raw_seg.strip()
        if not seg or seg in ("해당없음", "없음", "-"):
            continue
        # 「법령명」시행규칙 제19조 형태 정규화
        seg_clean = re.sub(r"「([^」]+)」\s*(시행령|시행규칙)?", lambda m: f"{m.group(1)} {m.group(2) or ''}".strip(), seg)
        # 괄호 안 조문 제목 제거: "제34조(아동ㆍ청소년대상 성범죄의 신고)" -> "제34조"
        seg_no_paren = re.sub(r"\([^)]*\)", " ", seg_clean)
        m_first_art = _ARTICLE_RE.search(seg_no_paren)
        if m_first_art:
            law_part = seg_no_paren[: m_first_art.start()].strip(" ,.;:[]()")
            art_tail = seg_no_paren[m_first_art.start():]
            resolved = catalog.resolve_name(law_part, allow_suffix_cleanup=True)
            if not resolved:
                continue
            lkey, lname, cat_matched = resolved
            arts = _extract_articles_from_tail(art_tail)
            if not arts:
                arts = [(m_first_art.group(1), "")]
            for art, sub in arts:
                results.append({
                    "law_key": lkey,
                    "article_key": f"{lkey}/{art}",
                    "law_name": lname,
                    "article": art,
                    "sub_unit": sub,
                    "catalog_matched": cat_matched,
                    "is_primary": True,
                    "match_source": "related_laws",
                    "confidence": "EXTRACTED",
                })
        else:
            resolved = catalog.resolve_name(seg_no_paren, allow_suffix_cleanup=True)
            if resolved:
                lkey, lname, cat_matched = resolved
                results.append({
                    "law_key": lkey,
                    "article_key": "",
                    "law_name": lname,
                    "article": "",
                    "sub_unit": "",
                    "catalog_matched": cat_matched,
                    "is_primary": True,
                    "match_source": "related_laws",
                    "confidence": "EXTRACTED",
                })
    return results


def _resolve_local_alias_name(
    alias_token: str,
    local_aliases: dict[str, str],
    last_law_name: str,
    last_base_law: str,
) -> str:
    tok = _WS_RE.sub("", alias_token)
    if tok in local_aliases:
        return local_aliases[tok]
    if tok in ("같은법", "같은법률", "동법", "법"):
        return last_base_law or last_law_name
    if tok in ("같은영", "같은시행령", "동영", "영", "시행령"):
        if "영" in local_aliases:
            return local_aliases["영"]
        if last_base_law:
            return f"{last_base_law} 시행령"
    if tok in ("같은규칙", "같은시행규칙", "동규칙", "규칙", "시행규칙"):
        if "규칙" in local_aliases:
            return local_aliases["규칙"]
        if last_base_law:
            return f"{last_base_law} 시행규칙"
    return ""


def extract_statute_citations(
    record: dict[str, Any],
    catalog: StatuteCatalog,
    *,
    max_citations: int = 16,
) -> tuple[list[dict[str, Any]], str]:
    """유권해석 1건에서 정규화된 법령·조문 인용 목록과 (미매칭 시) 미매칭 사유를 추출한다.

    추출 우선순위:
      1. related_laws 구조화 필드 (EXTRACTED, is_primary=True)
      2. title 꺾쇠 인용 「법령명」 제N조 (EXTRACTED, is_primary=True)
      3. query_summary / reason / answer 꺾쇠 인용 + 문서내 약칭/같은 법 추적 (EXTRACTED)
      4. 비꺾쇠 '<카탈로그 법령/약칭> 제N조' 패턴 (카탈로그 등재 시 EXTRACTED, 미등재 시 INFERRED)
      5. 미매칭 잔여 건에 대한 title+query 카탈로그 트라이 법령명 매칭 (INFERRED)
    """
    title = str(record.get("title") or "")
    related_laws = str(record.get("related_laws") or "")
    qs = str(record.get("query_summary") or "")
    rsn = str(record.get("reason") or "")
    ans = str(record.get("answer") or "")

    # (law_key, article) -> best citation dict
    by_key: dict[tuple[str, str], dict[str, Any]] = {}
    order: list[tuple[str, str]] = []

    def _add(item: dict[str, Any]) -> None:
        k = (item["law_key"], item["article"])
        prev = by_key.get(k)
        if prev is None:
            if len(order) >= max_citations and not item["is_primary"]:
                return
            by_key[k] = item
            order.append(k)
        else:
            if item["is_primary"] and not prev["is_primary"]:
                prev["is_primary"] = True
            if item["confidence"] == "EXTRACTED" and prev["confidence"] != "EXTRACTED":
                prev["confidence"] = "EXTRACTED"
                prev["match_source"] = item["match_source"]
            if item["sub_unit"] and not prev["sub_unit"]:
                prev["sub_unit"] = item["sub_unit"]

    # Stage 1: related_laws
    for item in _parse_related_laws_field(related_laws, catalog):
        _add(item)

    # 문서 내 약칭 수집 및 활성 법령 추적
    local_aliases: dict[str, str] = {}
    last_law_name = ""
    last_base_law = ""

    def _scan_bracket_section(text: str, *, is_primary: bool, source_tag: str) -> None:
        nonlocal last_law_name, last_base_law
        if not text:
            return
        # 문서 내 (이하 "법"/"영"/"약칭"이라 함) 선파악
        for full, sub, short in _LOCAL_ALIAS_RE.findall(text):
            fname = _WS_RE.sub(" ", full).strip()
            if sub and not fname.endswith(sub):
                fname = f"{fname} {sub}"
            s_key = _WS_RE.sub("", short)
            if s_key:
                local_aliases.setdefault(s_key, fname)

        for m in _BRACKET_CITE_RE.finditer(text):
            raw_law = _WS_RE.sub(" ", m.group(1)).strip()
            sub_suf = (m.group(2) or "").strip()
            tail = m.group(3) or ""
            full_cand = f"{raw_law} {sub_suf}".strip() if sub_suf and not raw_law.endswith(sub_suf) else raw_law
            resolved = catalog.resolve_name(full_cand, allow_suffix_cleanup=False)
            if not resolved and sub_suf:
                # 괄호 밖 시행령/시행규칙 결합 실패 시 모법이라도 시도
                resolved = catalog.resolve_name(raw_law, allow_suffix_cleanup=False)
            if not resolved:
                continue
            lkey, lname, cat_matched = resolved
            last_law_name = lname
            base = re.sub(r"\s*(?:시행령|시행규칙)$", "", lname).strip()
            if base:
                last_base_law = base

            arts = _extract_articles_from_tail(tail)
            if arts:
                for art, sub_u in arts:
                    _add({
                        "law_key": lkey,
                        "article_key": f"{lkey}/{art}",
                        "law_name": lname,
                        "article": art,
                        "sub_unit": sub_u,
                        "catalog_matched": cat_matched,
                        "is_primary": is_primary,
                        "match_source": source_tag,
                        "confidence": "EXTRACTED",
                    })
            else:
                _add({
                    "law_key": lkey,
                    "article_key": "",
                    "law_name": lname,
                    "article": "",
                    "sub_unit": "",
                    "catalog_matched": cat_matched,
                    "is_primary": is_primary,
                    "match_source": source_tag,
                    "confidence": "EXTRACTED",
                })

        # 같은 법 / 같은 영 / 같은 규칙 제N조 추적
        if last_law_name or local_aliases:
            for ref_tok, sub_suf, art_full in _SAME_LAW_REF_RE.findall(text):
                resolved_name = _resolve_local_alias_name(ref_tok, local_aliases, last_law_name, last_base_law)
                if not resolved_name:
                    continue
                if sub_suf and not resolved_name.endswith(sub_suf):
                    resolved_name = f"{resolved_name} {sub_suf}"
                res = catalog.resolve_name(resolved_name, allow_suffix_cleanup=False)
                if not res:
                    continue
                lkey, lname, cat_matched = res
                arts = _extract_articles_from_tail(art_full)
                for art, sub_u in arts:
                    _add({
                        "law_key": lkey,
                        "article_key": f"{lkey}/{art}",
                        "law_name": lname,
                        "article": art,
                        "sub_unit": sub_u,
                        "catalog_matched": cat_matched,
                        "is_primary": is_primary,
                        "match_source": "same_law_ref",
                        "confidence": "EXTRACTED",
                    })

    # Stage 2: 제목 꺾쇠 인용 (가장 정확한 대표 조문)
    _scan_bracket_section(title, is_primary=True, source_tag="title_bracket")

    # Stage 3: 질의요지 → 이유 → 회답 꺾쇠 인용
    _scan_bracket_section(qs, is_primary=(len(order) == 0), source_tag="body_bracket")
    _scan_bracket_section(rsn[:4000], is_primary=False, source_tag="body_bracket")
    _scan_bracket_section(ans[:4000], is_primary=False, source_tag="body_bracket")

    # Stage 4: 비꺾쇠 '<법령명/약칭> 제N조' 패턴 (제목·질의·회답 앞부분)
    if len(order) < 6:
        for sec_text, is_prim in ((title, True), (qs[:1200], len(order) == 0), (ans[:2000], False)):
            if not sec_text:
                continue
            for raw_law, art in _UNBRACKET_LAW_ART_RE.findall(sec_text):
                res = catalog.resolve_name(raw_law, allow_suffix_cleanup=True)
                if not res:
                    continue
                lkey, lname, cat_matched = res
                # 비꺾쇠는 카탈로그 일치(공식 법령/약칭)만 높은 정밀도로 채택하거나, 최소 4자 이상 법령명만 허용
                if not cat_matched and len(_norm_key(lname)) < 4:
                    continue
                _add({
                    "law_key": lkey,
                    "article_key": f"{lkey}/{art}",
                    "law_name": lname,
                    "article": art,
                    "sub_unit": "",
                    "catalog_matched": cat_matched,
                    "is_primary": is_prim,
                    "match_source": "unbracket_article",
                    "confidence": "EXTRACTED" if cat_matched else "INFERRED",
                })

    # Stage 5: 아직 0건이면 제목+질의요지 카탈로그 트라이 스캔(법령 단위)
    if not order:
        trie_hits = catalog.scan_trie_laws(f"{title}\n{qs[:800]}\n{ans[:1200]}", max_hits=3)
        for lkey, lname in trie_hits:
            _add({
                "law_key": lkey,
                "article_key": "",
                "law_name": lname,
                "article": "",
                "sub_unit": "",
                "catalog_matched": lkey.startswith("LAW:"),
                "is_primary": True,
                "match_source": "trie_law_only",
                "confidence": "INFERRED",
            })

    # 같은 법령에 조문 인용이 있으면, 중복된 조문 없는 법령-단독 행은 제거해 그래프 밀집도 깔끔하게 유지
    laws_with_article = {k[0] for k in order if k[1]}
    cleaned: list[dict[str, Any]] = []
    for k in order:
        if k[1] == "" and k[0] in laws_with_article:
            continue
        cleaned.append(by_key[k])

    # 주(primary) 인용이 앞에 오도록 정렬(결정론적)
    cleaned.sort(
        key=lambda c: (
            0 if c["is_primary"] else 1,
            0 if c["article"] else 1,
            0 if c["catalog_matched"] else 1,
            0 if c["confidence"] == "EXTRACTED" else 1,
            c["law_key"],
            c["article"],
        )
    )

    if cleaned:
        return cleaned, ""

    # 미매칭 사유 분류
    combined = f"{title} {qs} {ans}"
    if not combined.strip():
        return [], "empty_text"
    if re.search(r"(?:조례|규칙|지침|훈령|예규|내규|고시)", combined):
        return [], "ordinance_or_internal_rule_only"
    if re.search(r"(?:제\d+조|법령|법률|시행령|시행규칙)", combined):
        return [], "unrecognized_statute_pattern"
    return [], "general_policy_or_faq"


def normalize_expc_row(
    raw: dict[str, Any],
    catalog: StatuteCatalog,
) -> dict[str, Any]:
    """expc.db의 bodies 1행을 정규화 + 인용 추출된 공식 유권해석 레코드로 변환한다."""
    target = str(raw.get("target") or "").strip()
    serial_no = str(raw.get("serial_no") or "").strip()
    kind, src_type, source_layer, auth_tier, auth_rank = classify_authority(target)
    doc_key = str(raw.get("doc_key") or "").strip()
    if not doc_key:
        doc_key = f"EXPC:{serial_no}" if src_type == "EXPC" else f"CGM:{target}:{serial_no}"

    title = unicodedata.normalize("NFC", str(raw.get("title") or "").strip())
    case_no = str(raw.get("case_no") or "").strip()
    interp_date, interp_year = normalize_interp_date(raw.get("interp_date"))
    interp_org = unicodedata.normalize("NFC", str(raw.get("interp_org") or "").strip())
    norm_interp_org = normalize_agency_name(interp_org, target=target)
    inquiry_org = unicodedata.normalize("NFC", str(raw.get("inquiry_org") or "").strip())
    norm_inquiry_org = normalize_agency_name(inquiry_org) if inquiry_org else ""

    qs = unicodedata.normalize("NFC", str(raw.get("query_summary") or "").strip())
    ans = unicodedata.normalize("NFC", str(raw.get("answer") or "").strip())
    rsn = unicodedata.normalize("NFC", str(raw.get("reason") or "").strip())
    rel_laws = unicodedata.normalize("NFC", str(raw.get("related_laws") or "").strip())

    citations, unmatched_reason = extract_statute_citations(
        {
            "title": title,
            "related_laws": rel_laws,
            "query_summary": qs,
            "reason": rsn,
            "answer": ans,
        },
        catalog,
    )

    primary_law_key = citations[0]["law_key"] if citations else ""
    primary_law_name = citations[0]["law_name"] if citations else ""
    primary_article_key = next((c["article_key"] for c in citations if c["article_key"]), "")
    if primary_article_key:
        match_status = "matched_article"
    elif primary_law_key:
        match_status = "matched_law"
    else:
        match_status = "unmatched"

    sha256 = str(raw.get("sha256") or "").strip()
    if not sha256:
        sha256 = hashlib.sha256(f"{doc_key}|{title}|{qs}|{ans}".encode("utf-8")).hexdigest()[:16]

    return {
        "doc_key": doc_key,
        "unit_key": doc_key,
        "target": target,
        "serial_no": serial_no,
        "kind": kind,
        "src_type": src_type,
        "source_role": SOURCE_ROLE_OFFICIAL_INTERP,
        "source_layer": source_layer,
        "authority_tier": auth_tier,
        "authority_rank": auth_rank,
        "title": title,
        "case_no": case_no,
        "interp_date": interp_date,
        "interp_year": interp_year,
        "interp_org": interp_org or norm_interp_org,
        "norm_interp_org": norm_interp_org,
        "inquiry_org": inquiry_org,
        "norm_inquiry_org": norm_inquiry_org,
        "query_summary": qs,
        "answer": ans,
        "reason": rsn,
        "related_laws": rel_laws,
        "citations": citations,
        "primary_law_key": primary_law_key,
        "primary_law_name": primary_law_name,
        "primary_article_key": primary_article_key,
        "match_status": match_status,
        "unmatched_reason": unmatched_reason,
        "sha256": sha256,
    }


def iter_expc_db_rows(
    expc_db: str | Path,
    *,
    limit: int | None = None,
    targets: list[str] | None = None,
) -> Iterator[dict[str, Any]]:
    """expc.db의 bodies 테이블을 읽기 전용으로 스트리밍한다."""
    p = Path(expc_db)
    if not p.exists():
        raise FileNotFoundError(f"expc.db를 찾을 수 없습니다: {p}")
    con = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        where = ""
        params: list[Any] = []
        if targets:
            placeholders = ", ".join("?" for _ in targets)
            where = f"WHERE target IN ({placeholders})"
            params.extend(targets)
        lim_sql = f"LIMIT {int(limit)}" if limit is not None else ""
        sql = f"""
            SELECT target, serial_no, doc_key, title, case_no, interp_date,
                   interp_org, inquiry_org, query_summary, answer, reason,
                   related_laws, sha256
            FROM bodies
            {where}
            ORDER BY CASE WHEN target = 'expc' THEN 0 ELSE 1 END, target, serial_no
            {lim_sql}
        """
        for row in con.execute(sql, params):
            yield dict(row)
    finally:
        con.close()


# --- SQLite FTS5 + 양방향 LAW ↔ EXPC/CGM 인덱스 DB ----------------------------

def init_expc_sqlite(conn: sqlite3.Connection) -> None:
    """공식 유권해석 전용 SQLite 테이블(expc_docs, expc_fts, expc_links, expc_law_nodes, expc_meta)을 초기화한다."""
    conn.executescript("""
        DROP TABLE IF EXISTS expc_holdings;
        DROP TABLE IF EXISTS expc_links;
        DROP TABLE IF EXISTS expc_law_nodes;
        DROP TABLE IF EXISTS expc_fts;
        DROP TABLE IF EXISTS expc_docs;
        DROP TABLE IF EXISTS expc_meta;

        CREATE TABLE expc_docs (
            rowid               INTEGER PRIMARY KEY AUTOINCREMENT,
            doc_key             TEXT UNIQUE NOT NULL,
            target              TEXT NOT NULL,
            serial_no           TEXT NOT NULL,
            kind                TEXT NOT NULL CHECK (kind IN ('expc', 'cgm_expc')),
            src_type            TEXT NOT NULL CHECK (src_type IN ('EXPC', 'CGM')),
            source_role         TEXT NOT NULL DEFAULT 'official_interpretation'
                                CHECK (source_role = 'official_interpretation'),
            source_layer        TEXT NOT NULL CHECK (source_layer IN ('official_expc', 'ministry_cgm_expc')),
            authority_tier      TEXT NOT NULL CHECK (authority_tier IN ('moleg_expc', 'ministry_cgm')),
            authority_rank      INTEGER NOT NULL CHECK (authority_rank IN (1, 2)),
            title               TEXT NOT NULL DEFAULT '',
            case_no             TEXT NOT NULL DEFAULT '',
            interp_date         TEXT NOT NULL DEFAULT '',
            interp_year         INTEGER NOT NULL DEFAULT 0,
            interp_org          TEXT NOT NULL DEFAULT '',
            norm_interp_org     TEXT NOT NULL DEFAULT '',
            inquiry_org         TEXT NOT NULL DEFAULT '',
            norm_inquiry_org    TEXT NOT NULL DEFAULT '',
            query_summary       TEXT NOT NULL DEFAULT '',
            answer              TEXT NOT NULL DEFAULT '',
            reason              TEXT NOT NULL DEFAULT '',
            related_laws        TEXT NOT NULL DEFAULT '',
            primary_law_key     TEXT NOT NULL DEFAULT '',
            primary_law_name    TEXT NOT NULL DEFAULT '',
            primary_article_key TEXT NOT NULL DEFAULT '',
            citation_count      INTEGER NOT NULL DEFAULT 0,
            match_status        TEXT NOT NULL DEFAULT 'unmatched',
            unmatched_reason    TEXT NOT NULL DEFAULT '',
            sha256              TEXT NOT NULL DEFAULT '',
            holdings_json       TEXT NOT NULL DEFAULT '[]',
            holding_count       INTEGER NOT NULL DEFAULT 0,
            holding_labels      TEXT NOT NULL DEFAULT '',
            non_normative       INTEGER NOT NULL DEFAULT 1 CHECK (non_normative = 1),
            interp_layer        TEXT NOT NULL DEFAULT 'interp' CHECK (interp_layer = 'interp')
        );
        CREATE INDEX idx_expc_docs_target ON expc_docs(target);
        CREATE INDEX idx_expc_docs_tier ON expc_docs(authority_tier);
        CREATE INDEX idx_expc_docs_org ON expc_docs(norm_interp_org);
        CREATE INDEX idx_expc_docs_year ON expc_docs(interp_year);
        CREATE INDEX idx_expc_docs_law ON expc_docs(primary_law_key);
        CREATE INDEX idx_expc_docs_art ON expc_docs(primary_article_key);
        CREATE INDEX idx_expc_docs_status ON expc_docs(match_status);

        CREATE TABLE expc_holdings (
            holding_id            TEXT PRIMARY KEY,
            doc_key               TEXT NOT NULL,
            item_idx              INTEGER NOT NULL,
            holding               TEXT NOT NULL DEFAULT '',
            q_conclusion_sentence TEXT NOT NULL DEFAULT '',
            condition             TEXT NOT NULL DEFAULT '',
            is_multi_query        INTEGER NOT NULL DEFAULT 0,
            quote                 TEXT NOT NULL DEFAULT '',
            schema_name           TEXT NOT NULL DEFAULT 'expc_holding_v20',
            audit_gate            TEXT NOT NULL DEFAULT '',
            source_role           TEXT NOT NULL DEFAULT 'official_interpretation'
                                  CHECK (source_role = 'official_interpretation'),
            non_normative         INTEGER NOT NULL DEFAULT 1 CHECK (non_normative = 1),
            interp_layer          TEXT NOT NULL DEFAULT 'interp' CHECK (interp_layer = 'interp')
        );
        CREATE INDEX idx_expc_holdings_doc ON expc_holdings(doc_key);
        CREATE INDEX idx_expc_holdings_label ON expc_holdings(holding);

        CREATE TABLE expc_links (
            doc_key          TEXT NOT NULL,
            law_key          TEXT NOT NULL,
            article_key      TEXT NOT NULL DEFAULT '',
            law_name         TEXT NOT NULL DEFAULT '',
            article          TEXT NOT NULL DEFAULT '',
            sub_unit         TEXT NOT NULL DEFAULT '',
            catalog_matched  INTEGER NOT NULL DEFAULT 0,
            is_primary       INTEGER NOT NULL DEFAULT 0,
            match_source     TEXT NOT NULL DEFAULT '',
            confidence       TEXT NOT NULL DEFAULT 'EXTRACTED',
            authority_tier   TEXT NOT NULL DEFAULT 'ministry_cgm',
            authority_rank   INTEGER NOT NULL DEFAULT 1,
            PRIMARY KEY (doc_key, law_key, article_key)
        );
        CREATE INDEX idx_expc_links_doc ON expc_links(doc_key);
        CREATE INDEX idx_expc_links_law ON expc_links(law_key);
        CREATE INDEX idx_expc_links_art ON expc_links(article_key);
        CREATE INDEX idx_expc_links_tier ON expc_links(authority_tier);

        CREATE TABLE expc_law_nodes (
            node_key         TEXT PRIMARY KEY,
            node_kind        TEXT NOT NULL,
            law_key          TEXT NOT NULL,
            law_name         TEXT NOT NULL,
            article          TEXT NOT NULL DEFAULT '',
            catalog_matched  INTEGER NOT NULL DEFAULT 0,
            expc_count       INTEGER NOT NULL DEFAULT 0,
            cgm_count        INTEGER NOT NULL DEFAULT 0,
            total_count      INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX idx_expc_law_nodes_law ON expc_law_nodes(law_key);
        CREATE INDEX idx_expc_law_nodes_total ON expc_law_nodes(total_count DESC);

        CREATE TABLE expc_meta (
            k TEXT PRIMARY KEY,
            v TEXT NOT NULL
        );

        CREATE VIRTUAL TABLE expc_fts USING fts5(tokens, tokenize='unicode61');
    """)
    conn.commit()


def build_expc_index_db(
    expc_db: str | Path,
    out_db: str | Path,
    *,
    lawids_db: str | Path | None = None,
    ledger_path: str | Path | None = None,
    include_repo_catalog: bool = True,
    harvest_aliases: bool = True,
    limit: int | None = None,
    out_stats: str | Path | None = None,
) -> dict[str, Any]:
    """expc.db 전수(51,291건)를 정규화·매칭해 SQLite FTS5 + 양방향 링크 DB와 매칭 통계 리포트를 생성한다."""
    catalog = StatuteCatalog()
    if include_repo_catalog:
        catalog.load_repo_catalog()
    if ledger_path and Path(ledger_path).exists():
        catalog.load_ledger_rows(cg.load_jsonl(ledger_path, allow_missing=True))
    if lawids_db and Path(lawids_db).exists():
        catalog.load_lawids_db(lawids_db)
    builtin_alias_cnt = catalog.load_builtin_aliases()
    harvested_alias_cnt = catalog.harvest_aliases_from_expc_db(expc_db) if harvest_aliases else 0
    catalog.build_indexes()

    out_p = Path(out_db)
    out_p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(out_p))
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    init_expc_sqlite(conn)

    # 통계 누적기
    total = 0
    by_tier: dict[str, Counter[str]] = defaultdict(Counter)
    by_target: dict[str, Counter[str]] = defaultdict(Counter)
    match_source_counts: Counter[str] = Counter()
    unmatched_reasons: Counter[str] = Counter()
    unmatched_samples: list[dict[str, str]] = []

    # law/article 노드 집계: node_key -> [node_kind, law_key, law_name, article, cat_matched, expc_c, cgm_c]
    law_node_stats: dict[str, list[Any]] = {}
    unique_law_keys: set[str] = set()
    unique_catalog_law_keys: set[str] = set()
    unique_article_keys: set[str] = set()
    total_links = 0
    catalog_matched_links = 0
    article_links = 0
    law_only_links = 0

    cur = conn.cursor()
    docs_batch: list[tuple[Any, ...]] = []
    fts_batch: list[tuple[int, str]] = []
    links_batch: list[tuple[Any, ...]] = []
    next_rowid = 0

    def _flush() -> None:
        if docs_batch:
            cur.executemany(
                """INSERT OR REPLACE INTO expc_docs
                   (rowid, doc_key, target, serial_no, kind, src_type, source_role, source_layer,
                    authority_tier, authority_rank, title, case_no, interp_date, interp_year,
                    interp_org, norm_interp_org, inquiry_org, norm_inquiry_org,
                    query_summary, answer, reason, related_laws,
                    primary_law_key, primary_law_name, primary_article_key,
                    citation_count, match_status, unmatched_reason, sha256)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                docs_batch,
            )
            docs_batch.clear()
        if fts_batch:
            cur.executemany("INSERT INTO expc_fts(rowid, tokens) VALUES (?, ?)", fts_batch)
            fts_batch.clear()
        if links_batch:
            cur.executemany(
                """INSERT OR IGNORE INTO expc_links
                   (doc_key, law_key, article_key, law_name, article, sub_unit,
                    catalog_matched, is_primary, match_source, confidence, authority_tier, authority_rank)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                links_batch,
            )
            links_batch.clear()

    for raw in iter_expc_db_rows(expc_db, limit=limit):
        rec = normalize_expc_row(raw, catalog)
        total += 1
        next_rowid += 1
        tier = rec["authority_tier"]
        tgt = rec["target"]
        st = rec["match_status"]

        by_tier[tier]["total"] += 1
        by_tier[tier][st] += 1
        by_target[tgt]["total"] += 1
        by_target[tgt][st] += 1

        if st == "unmatched":
            unmatched_reasons[rec["unmatched_reason"]] += 1
            if len(unmatched_samples) < 25:
                unmatched_samples.append({
                    "doc_key": rec["doc_key"],
                    "target": tgt,
                    "title": sanitize_public_text(_clean_text(rec["title"], 90)),
                    "reason": rec["unmatched_reason"],
                })
        else:
            has_cat = any(c["catalog_matched"] for c in rec["citations"])
            if has_cat:
                by_tier[tier]["catalog_matched_docs"] += 1
                by_target[tgt]["catalog_matched_docs"] += 1

        docs_batch.append((
            next_rowid,
            rec["doc_key"],
            tgt,
            rec["serial_no"],
            rec["kind"],
            rec["src_type"],
            rec["source_role"],
            rec["source_layer"],
            tier,
            rec["authority_rank"],
            rec["title"],
            rec["case_no"],
            rec["interp_date"],
            rec["interp_year"],
            rec["interp_org"],
            rec["norm_interp_org"],
            rec["inquiry_org"],
            rec["norm_inquiry_org"],
            rec["query_summary"],
            rec["answer"],
            rec["reason"],
            rec["related_laws"],
            rec["primary_law_key"],
            rec["primary_law_name"],
            rec["primary_article_key"],
            len(rec["citations"]),
            st,
            rec["unmatched_reason"],
            rec["sha256"],
        ))

        fts_text = " ".join(filter(None, [
            rec["doc_key"],
            rec["case_no"],
            rec["title"],
            rec["norm_interp_org"],
            rec["related_laws"],
            rec["primary_law_name"],
            rec["query_summary"][:900],
            rec["answer"][:900],
            rec["reason"][:600],
        ]))
        fts_batch.append((next_rowid, _expc_fts_tokenize(fts_text)))

        seen_doc_laws: set[str] = set()
        seen_doc_arts: set[str] = set()
        for c in rec["citations"]:
            lkey = c["law_key"]
            akey = c["article_key"]
            lname = c["law_name"]
            art = c["article"]
            cat_m = 1 if c["catalog_matched"] else 0

            links_batch.append((
                rec["doc_key"],
                lkey,
                akey,
                lname,
                art,
                c["sub_unit"],
                cat_m,
                1 if c["is_primary"] else 0,
                c["match_source"],
                c["confidence"],
                tier,
                rec["authority_rank"],
            ))
            total_links += 1
            if cat_m:
                catalog_matched_links += 1
            if akey:
                article_links += 1
                unique_article_keys.add(akey)
            else:
                law_only_links += 1
            unique_law_keys.add(lkey)
            if lkey.startswith("LAW:"):
                unique_catalog_law_keys.add(lkey)
            match_source_counts[c["match_source"]] += 1

            # 법령 단위 노드 집계(문서당 1회)
            if lkey not in seen_doc_laws:
                seen_doc_laws.add(lkey)
                nkind = "law" if lkey.startswith("LAW:") else "law_ref"
                st_l = law_node_stats.get(lkey)
                if st_l is None:
                    st_l = [nkind, lkey, lname, "", cat_m, 0, 0]
                    law_node_stats[lkey] = st_l
                if tier == AUTHORITY_TIER_EXPC:
                    st_l[5] += 1
                else:
                    st_l[6] += 1

            # 조문 단위 노드 집계(문서당 1회)
            if akey and akey not in seen_doc_arts:
                seen_doc_arts.add(akey)
                st_a = law_node_stats.get(akey)
                if st_a is None:
                    st_a = ["article", lkey, lname, art, cat_m, 0, 0]
                    law_node_stats[akey] = st_a
                if tier == AUTHORITY_TIER_EXPC:
                    st_a[5] += 1
                else:
                    st_a[6] += 1

        if len(docs_batch) >= 2000:
            _flush()
            conn.commit()

    _flush()

    # expc_law_nodes 적재
    if law_node_stats:
        cur.executemany(
            """INSERT OR REPLACE INTO expc_law_nodes
               (node_key, node_kind, law_key, law_name, article, catalog_matched, expc_count, cgm_count, total_count)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                (nkey, v[0], v[1], v[2], v[3], v[4], v[5], v[6], v[5] + v[6])
                for nkey, v in law_node_stats.items()
            ],
        )

    matched_article_docs = sum(c["matched_article"] for c in by_tier.values())
    matched_law_docs = sum(c["matched_law"] for c in by_tier.values())
    matched_any_docs = matched_article_docs + matched_law_docs
    unmatched_docs = sum(c["unmatched"] for c in by_tier.values())
    catalog_matched_docs = sum(c["catalog_matched_docs"] for c in by_tier.values())

    def _tier_summary(ctr: Counter[str]) -> dict[str, Any]:
        t = ctr["total"]
        ma = ctr["matched_article"]
        ml = ctr["matched_law"]
        um = ctr["unmatched"]
        cm = ctr["catalog_matched_docs"]
        return {
            "total": t,
            "matched_any": ma + ml,
            "matched_any_rate": round((ma + ml) / max(1, t), 4),
            "matched_article": ma,
            "matched_article_rate": round(ma / max(1, t), 4),
            "matched_law_only": ml,
            "catalog_matched_docs": cm,
            "catalog_matched_rate": round(cm / max(1, t), 4),
            "unmatched": um,
            "unmatched_rate": round(um / max(1, t), 4),
        }

    target_breakdown: list[dict[str, Any]] = []
    for tgt, ctr in sorted(by_target.items(), key=lambda x: (-x[1]["total"], x[0])):
        s = _tier_summary(ctr)
        s["target"] = tgt
        s["agency_name"] = TARGET_AGENCY_FALLBACK.get(tgt, tgt)
        target_breakdown.append(s)

    stats: dict[str, Any] = {
        "generated_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "disclaimer": DISCLAIMER,
        "catalog": {
            "official_laws_loaded": len(catalog.norm_to_law),
            "builtin_aliases": builtin_alias_cnt,
            "harvested_aliases": harvested_alias_cnt,
            "total_aliases": len(catalog.alias_to_law),
        },
        "totals": {
            "documents": total,
            "matched_any_docs": matched_any_docs,
            "matched_any_rate": round(matched_any_docs / max(1, total), 4),
            "matched_article_docs": matched_article_docs,
            "matched_article_rate": round(matched_article_docs / max(1, total), 4),
            "matched_law_only_docs": matched_law_docs,
            "catalog_matched_docs": catalog_matched_docs,
            "catalog_matched_rate": round(catalog_matched_docs / max(1, total), 4),
            "unmatched_docs": unmatched_docs,
            "unmatched_rate": round(unmatched_docs / max(1, total), 4),
        },
        "graph_projection": {
            "expc_nodes": by_tier[AUTHORITY_TIER_EXPC]["total"],
            "cgm_nodes": by_tier[AUTHORITY_TIER_CGM]["total"],
            "total_interp_nodes": total,
            "unique_law_nodes": len(unique_law_keys),
            "unique_catalog_law_nodes": len(unique_catalog_law_keys),
            "unique_article_nodes": len(unique_article_keys),
            "directed_interprets_links": total_links,
            "bidirectional_edges_count": total_links * 2,
            "article_level_links": article_links,
            "law_level_links": law_only_links,
            "catalog_matched_links": catalog_matched_links,
            "catalog_matched_link_rate": round(catalog_matched_links / max(1, total_links), 4),
        },
        "by_authority_tier": {
            tier: _tier_summary(ctr) for tier, ctr in sorted(by_tier.items())
        },
        "by_match_source": dict(match_source_counts.most_common()),
        "unmatched_patterns": dict(unmatched_reasons.most_common()),
        "unmatched_samples": unmatched_samples,
        "by_target": target_breakdown,
    }

    cur.executemany(
        "INSERT OR REPLACE INTO expc_meta(k, v) VALUES (?, ?)",
        [
            ("stats_json", json.dumps(stats, ensure_ascii=False)),
            ("schema_version", "1.0"),
            ("source_role", SOURCE_ROLE_OFFICIAL_INTERP),
        ],
    )
    conn.commit()
    conn.close()

    if out_stats:
        sp = Path(out_stats)
        sp.parent.mkdir(parents=True, exist_ok=True)
        sp.write_text(json.dumps(stats, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    return stats


def save_expc_sqlite(
    conn: sqlite3.Connection,
    records: Iterable[dict[str, Any]],
    *,
    extra_meta: dict[str, str] | None = None,
) -> dict[str, int]:
    """정규화된 공식 유권해석(EXPC/CGM + 선택적 expc_holding_v20 결론)을 SQLite 전용 테이블에 적재한다.

    모든 레코드는 비규범 행정청 해석층(source_role='official_interpretation', interp_layer='interp',
    non_normative=1)으로만 저장되며, 규범층 view_docs / ledger_docs / tags_fts를 절대 건드리지 않는다.
    """
    init_expc_sqlite(conn)
    cur = conn.cursor()
    docs_batch: list[tuple[Any, ...]] = []
    holdings_batch: list[tuple[Any, ...]] = []
    fts_batch: list[tuple[int, str]] = []
    links_batch: list[tuple[Any, ...]] = []
    law_node_stats: dict[str, list[Any]] = {}

    doc_cnt = 0
    holding_cnt = 0
    link_cnt = 0
    next_rowid = 0

    def _flush() -> None:
        if docs_batch:
            cur.executemany(
                """INSERT OR REPLACE INTO expc_docs
                   (rowid, doc_key, target, serial_no, kind, src_type, source_role, source_layer,
                    authority_tier, authority_rank, title, case_no, interp_date, interp_year,
                    interp_org, norm_interp_org, inquiry_org, norm_inquiry_org,
                    query_summary, answer, reason, related_laws,
                    primary_law_key, primary_law_name, primary_article_key,
                    citation_count, match_status, unmatched_reason, sha256,
                    holdings_json, holding_count, holding_labels, non_normative, interp_layer)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                docs_batch,
            )
            docs_batch.clear()
        if holdings_batch:
            cur.executemany(
                """INSERT OR REPLACE INTO expc_holdings
                   (holding_id, doc_key, item_idx, holding, q_conclusion_sentence, condition,
                    is_multi_query, quote, schema_name, audit_gate, source_role, non_normative, interp_layer)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                holdings_batch,
            )
            holdings_batch.clear()
        if fts_batch:
            cur.executemany("INSERT INTO expc_fts(rowid, tokens) VALUES (?, ?)", fts_batch)
            fts_batch.clear()
        if links_batch:
            cur.executemany(
                """INSERT OR IGNORE INTO expc_links
                   (doc_key, law_key, article_key, law_name, article, sub_unit,
                    catalog_matched, is_primary, match_source, confidence, authority_tier, authority_rank)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                links_batch,
            )
            links_batch.clear()

    # One row per document: the last row for a doc_key wins, like the REPLACE on expc_docs.
    by_doc: dict[str, dict[str, Any]] = {}
    for rec in records:
        if isinstance(rec, dict):
            by_doc[str(rec.get("doc_key") or rec.get("unit_key") or "").strip()] = rec

    for dkey, rec in by_doc.items():
        if not dkey or not cg.is_official_interp_key(dkey):
            raise RuntimeError(f"공식 유권해석 키(EXPC:/CGM:)가 아닌 레코드가 interp 층에 혼입됨: {dkey!r}")
        if rec.get("source_role") != SOURCE_ROLE_OFFICIAL_INTERP:
            raise RuntimeError(f"source_role이 official_interpretation이 아닙니다: {dkey}")
        if rec.get("non_normative") is False:
            raise RuntimeError(f"해석례 레코드는 비규범(non_normative=True)이어야 합니다: {dkey}")

        next_rowid += 1
        doc_cnt += 1
        target = str(rec.get("target") or ("expc" if dkey.startswith("EXPC:") else "cgm")).strip()
        kind = str(rec.get("kind") or ("expc" if dkey.startswith("EXPC:") else "cgm_expc")).strip()
        src_type = str(rec.get("src_type") or ("EXPC" if kind == "expc" else "CGM")).strip()
        source_layer = str(rec.get("source_layer") or (SOURCE_LAYER_EXPC if kind == "expc" else SOURCE_LAYER_CGM)).strip()
        tier = str(rec.get("authority_tier") or (AUTHORITY_TIER_EXPC if kind == "expc" else AUTHORITY_TIER_CGM)).strip()
        rank = int(rec.get("authority_rank") or AUTHORITY_RANK.get(tier, 1))
        serial_no = str(rec.get("serial_no") or dkey.split(":")[-1]).strip()
        cites = rec.get("citations") or []
        holdings = rec.get("holdings") or []
        holding_labels_list = [str(h.get("holding") or "").strip() for h in holdings if isinstance(h, dict) and str(h.get("holding") or "").strip()]
        holding_labels_str = ",".join(holding_labels_list)
        schema_name = str(rec.get("schema") or "expc_holding_v20").strip()
        audit_gate = str(rec.get("audit_gate") or "").strip()

        docs_batch.append((
            next_rowid,
            dkey,
            target,
            serial_no,
            kind,
            src_type,
            SOURCE_ROLE_OFFICIAL_INTERP,
            source_layer,
            tier,
            rank,
            str(rec.get("title") or ""),
            str(rec.get("case_no") or ""),
            str(rec.get("interp_date") or ""),
            int(rec.get("interp_year") or 0),
            str(rec.get("interp_org") or ""),
            str(rec.get("norm_interp_org") or rec.get("interp_org") or ""),
            str(rec.get("inquiry_org") or ""),
            str(rec.get("norm_inquiry_org") or ""),
            str(rec.get("query_summary") or ""),
            str(rec.get("answer") or ""),
            str(rec.get("reason") or ""),
            str(rec.get("related_laws") or ""),
            str(rec.get("primary_law_key") or ""),
            str(rec.get("primary_law_name") or ""),
            str(rec.get("primary_article_key") or ""),
            len(cites),
            str(rec.get("match_status") or "unmatched"),
            str(rec.get("unmatched_reason") or ""),
            str(rec.get("sha256") or ""),
            json.dumps(holdings, ensure_ascii=False),
            len(holdings),
            holding_labels_str,
            1,
            "interp",
        ))

        holding_fts_parts: list[str] = []
        for idx, h in enumerate(holdings):
            if not isinstance(h, dict):
                continue
            holding_cnt += 1
            h_lbl = str(h.get("holding") or "").strip()
            h_concl = str(h.get("q_conclusion_sentence") or "").strip()
            h_cond = str(h.get("condition") or "").strip()
            h_q = str(h.get("q") or "").strip()
            h_multi = 1 if h.get("is_multi_query") else 0
            holdings_batch.append((
                f"{dkey}#H{idx + 1}",
                dkey,
                idx,
                h_lbl,
                h_concl,
                h_cond,
                h_multi,
                h_q,
                schema_name,
                audit_gate,
                SOURCE_ROLE_OFFICIAL_INTERP,
                1,
                "interp",
            ))
            holding_fts_parts.extend(x for x in (h_lbl, h_concl, h_cond) if x)

        fts_text = " ".join(filter(None, [
            dkey,
            str(rec.get("case_no") or ""),
            str(rec.get("title") or ""),
            str(rec.get("norm_interp_org") or ""),
            str(rec.get("related_laws") or ""),
            str(rec.get("primary_law_name") or ""),
            str(rec.get("query_summary") or "")[:900],
            str(rec.get("answer") or "")[:900],
            str(rec.get("reason") or "")[:600],
            " ".join(holding_fts_parts)[:900],
        ]))
        fts_batch.append((next_rowid, _expc_fts_tokenize(fts_text)))

        seen_doc_laws: set[str] = set()
        seen_doc_arts: set[str] = set()
        for c in cites:
            if not isinstance(c, dict):
                continue
            lkey = str(c.get("law_key") or "").strip()
            if not lkey:
                continue
            akey = str(c.get("article_key") or "").strip()
            lname = str(c.get("law_name") or "").strip()
            art = str(c.get("article") or "").strip()
            cat_m = 1 if c.get("catalog_matched") else 0
            links_batch.append((
                dkey,
                lkey,
                akey,
                lname,
                art,
                str(c.get("sub_unit") or ""),
                cat_m,
                1 if c.get("is_primary") else 0,
                str(c.get("match_source") or ""),
                str(c.get("confidence") or "EXTRACTED"),
                tier,
                rank,
            ))
            link_cnt += 1

            if lkey not in seen_doc_laws:
                seen_doc_laws.add(lkey)
                nkind = "law" if lkey.startswith("LAW:") else "law_ref"
                st_l = law_node_stats.get(lkey)
                if st_l is None:
                    st_l = [nkind, lkey, lname, "", cat_m, 0, 0]
                    law_node_stats[lkey] = st_l
                if tier == AUTHORITY_TIER_EXPC:
                    st_l[5] += 1
                else:
                    st_l[6] += 1

            if akey and akey not in seen_doc_arts:
                seen_doc_arts.add(akey)
                st_a = law_node_stats.get(akey)
                if st_a is None:
                    st_a = ["article", lkey, lname, art, cat_m, 0, 0]
                    law_node_stats[akey] = st_a
                if tier == AUTHORITY_TIER_EXPC:
                    st_a[5] += 1
                else:
                    st_a[6] += 1

        if len(docs_batch) >= 2000:
            _flush()

    _flush()

    if law_node_stats:
        cur.executemany(
            """INSERT OR REPLACE INTO expc_law_nodes
               (node_key, node_kind, law_key, law_name, article, catalog_matched, expc_count, cgm_count, total_count)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                (nkey, v[0], v[1], v[2], v[3], v[4], v[5], v[6], v[5] + v[6])
                for nkey, v in law_node_stats.items()
            ],
        )

    meta_rows = [
        ("schema_version", "1.1"),
        ("source_role", SOURCE_ROLE_OFFICIAL_INTERP),
        ("interp_layer", "interp"),
        ("non_normative", "true"),
        ("doc_count", str(doc_cnt)),
        ("holding_count", str(holding_cnt)),
        ("link_count", str(link_cnt)),
    ]
    if extra_meta:
        for mk, mv in extra_meta.items():
            meta_rows.append((str(mk), str(mv)))
    cur.executemany("INSERT OR REPLACE INTO expc_meta(k, v) VALUES (?, ?)", meta_rows)
    conn.commit()
    return {
        "docs": doc_cnt,
        "holdings": holding_cnt,
        "links": link_cnt,
        "law_nodes": len(law_node_stats),
    }


# --- SQLite 조회 API ----------------------------------------------------------

def lookup_interpretations_by_law(
    conn: sqlite3.Connection,
    law_or_article_key: str,
    *,
    limit: int = 20,
    authority_tier: str | None = None,
) -> list[dict[str, Any]]:
    """LAW:<law_id> 또는 LAW:<law_id>/제N조 키로 양방향 연결된 공식 유권해석(EXPC 우선)을 조회한다."""
    key = (law_or_article_key or "").strip()
    if not key:
        return []
    limit = max(1, min(int(limit), 100))
    where = []
    params: list[Any] = []
    if "/" in key:
        where.append("l.article_key = ?")
        params.append(key)
    else:
        where.append("l.law_key = ?")
        params.append(key)
    if authority_tier:
        where.append("d.authority_tier = ?")
        params.append(authority_tier)

    cols_info = {r[1] for r in conn.execute("PRAGMA table_info(expc_docs)").fetchall()}
    has_holdings = "holdings_json" in cols_info
    extra_sel = ", d.holdings_json, d.holding_count" if has_holdings else ""
    sql = f"""
        SELECT d.doc_key, d.kind, d.source_layer, d.authority_tier, d.authority_rank,
               d.title, d.case_no, d.interp_date, d.norm_interp_org, d.inquiry_org,
               d.query_summary, d.answer, l.law_key, l.article_key, l.law_name, l.article,
               l.is_primary, l.match_source, l.confidence{extra_sel}
        FROM expc_links l
        JOIN expc_docs d ON d.doc_key = l.doc_key
        WHERE {' AND '.join(where)}
        ORDER BY d.authority_rank DESC, l.is_primary DESC, d.interp_date DESC, d.doc_key ASC
        LIMIT ?
    """
    params.append(limit)
    rows = conn.execute(sql, params).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        item: dict[str, Any] = {
            "doc_key": r[0],
            "kind": r[1],
            "source_layer": r[2],
            "authority_tier": r[3],
            "authority_rank": int(r[4]),
            "title": r[5],
            "case_no": r[6],
            "interp_date": r[7],
            "interp_org": r[8],
            "inquiry_org": r[9],
            "query_summary": _clean_text(r[10], 240),
            "answer_summary": _clean_text(r[11], 280),
            "law_key": r[12],
            "article_key": r[13],
            "law_name": r[14],
            "article": r[15],
            "is_primary": bool(r[16]),
            "match_source": r[17],
            "confidence": r[18],
            "source_role": SOURCE_ROLE_OFFICIAL_INTERP,
            "interp_layer": "interp",
            "non_normative": True,
        }
        if has_holdings:
            item["holdings"] = json.loads(r[19] or "[]")
            item["holding_count"] = int(r[20] or 0)
        out.append(item)
    return out


def search_expc_sqlite(
    conn: sqlite3.Connection,
    query: str,
    *,
    k: int = 10,
    authority_tier: str | None = None,
    law_key: str | None = None,
    article_key: str | None = None,
) -> list[dict[str, Any]]:
    """SQLite expc_fts에서 공식 유권해석을 검색한다(권위 등급·법령/조문 필터 지원)."""
    k = max(1, min(int(k), 50))
    match_expr = build_expc_fts_query(query)
    if not match_expr:
        return []

    where = ["expc_fts MATCH ?"]
    params: list[Any] = [match_expr]
    if authority_tier:
        where.append("d.authority_tier = ?")
        params.append(authority_tier)
    if article_key:
        where.append("EXISTS (SELECT 1 FROM expc_links l WHERE l.doc_key = d.doc_key AND l.article_key = ?)")
        params.append(article_key)
    elif law_key:
        where.append("EXISTS (SELECT 1 FROM expc_links l WHERE l.doc_key = d.doc_key AND l.law_key = ?)")
        params.append(law_key)

    cols_info = {r[1] for r in conn.execute("PRAGMA table_info(expc_docs)").fetchall()}
    has_holdings = "holdings_json" in cols_info
    extra_sel = ", d.holdings_json, d.holding_count" if has_holdings else ""
    sql = f"""
        SELECT d.doc_key, d.kind, d.source_layer, d.authority_tier, d.authority_rank,
               d.title, d.case_no, d.interp_date, d.norm_interp_org,
               d.primary_law_key, d.primary_law_name, d.primary_article_key,
               d.query_summary, d.answer, bm25(expc_fts) AS score{extra_sel}
        FROM expc_fts
        JOIN expc_docs d ON d.rowid = expc_fts.rowid
        WHERE {' AND '.join(where)}
        ORDER BY bm25(expc_fts) ASC, d.authority_rank DESC, d.interp_date DESC
        LIMIT ?
    """
    params.append(k)
    try:
        rows = conn.execute(sql, params).fetchall()
    except sqlite3.OperationalError:
        return []
    out: list[dict[str, Any]] = []
    for r in rows:
        item: dict[str, Any] = {
            "doc_key": r[0],
            "kind": r[1],
            "source_layer": r[2],
            "authority_tier": r[3],
            "authority_rank": int(r[4]),
            "title": r[5],
            "case_no": r[6],
            "interp_date": r[7],
            "interp_org": r[8],
            "primary_law_key": r[9],
            "primary_law_name": r[10],
            "primary_article_key": r[11],
            "query_summary": _clean_text(r[12], 220),
            "answer_summary": _clean_text(r[13], 260),
            "bm25": round(float(r[14]), 4),
            "source_role": SOURCE_ROLE_OFFICIAL_INTERP,
            "interp_layer": "interp",
            "non_normative": True,
        }
        if has_holdings:
            item["holdings"] = json.loads(r[15] or "[]")
            item["holding_count"] = int(r[16] or 0)
        out.append(item)
    return out


# --- CLI 진입점 ---------------------------------------------------------------

def main() -> None:
    cg.use_utf8_stdio()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_db = sub.add_parser("build-db", help="expc.db를 정규화·매칭해 SQLite FTS5 + 양방향 링크 DB 구축")
    p_db.add_argument("--expc-db", required=True, help="원본 expc.db 경로")
    p_db.add_argument("--out-db", required=True, help="출력 expc_index.db 경로")
    p_db.add_argument("--lawids-db", default=None, help="선택적 법령 ID 마스터 SQLite(law 테이블)")
    p_db.add_argument("--ledger", default=None, help="선택적 governance ledger.jsonl 경로")
    p_db.add_argument("--out-stats", default=None, help="매칭 통계 JSON 출력 경로")
    p_db.add_argument("--limit", type=int, default=None)
    p_db.add_argument("--no-repo-catalog", action="store_true")
    p_db.add_argument("--no-harvest-aliases", action="store_true")

    p_lk = sub.add_parser("lookup", help="법령/조문 키로 연결된 공식 유권해석 조회")
    p_lk.add_argument("--db", required=True)
    p_lk.add_argument("--law-key", required=True, help="예: LAW:001592 또는 LAW:001592/제37조")
    p_lk.add_argument("--tier", choices=[AUTHORITY_TIER_EXPC, AUTHORITY_TIER_CGM], default=None)
    p_lk.add_argument("--limit", type=int, default=15)

    p_q = sub.add_parser("search", help="SQLite expc_fts 공식 유권해석 검색")
    p_q.add_argument("query")
    p_q.add_argument("--db", required=True)
    p_q.add_argument("--k", type=int, default=10)
    p_q.add_argument("--tier", choices=[AUTHORITY_TIER_EXPC, AUTHORITY_TIER_CGM], default=None)
    p_q.add_argument("--law-key", default=None)
    p_q.add_argument("--article-key", default=None)

    a = ap.parse_args()

    def _open_ro(db_arg: str) -> sqlite3.Connection:
        p = Path(db_arg).resolve()
        if not p.is_file():
            raise FileNotFoundError(f"expc SQLite DB를 찾을 수 없습니다: {db_arg}")
        return sqlite3.connect(f"file:{_url_quote(str(p), safe='/')}?mode=ro", uri=True)

    try:
        if a.cmd == "build-db":
            if not Path(a.expc_db).is_file():
                raise FileNotFoundError(f"원본 expc.db를 찾을 수 없습니다: {a.expc_db}")
            Path(a.out_db).parent.mkdir(parents=True, exist_ok=True)
            stats = build_expc_index_db(
                a.expc_db,
                a.out_db,
                lawids_db=a.lawids_db,
                ledger_path=a.ledger,
                include_repo_catalog=not a.no_repo_catalog,
                harvest_aliases=not a.no_harvest_aliases,
                limit=a.limit,
                out_stats=a.out_stats,
            )
            print(json.dumps({
                "totals": stats["totals"],
                "graph_projection": stats["graph_projection"],
                "by_authority_tier": stats["by_authority_tier"],
                "disclaimer": DISCLAIMER,
            }, ensure_ascii=False, indent=2))
        elif a.cmd == "lookup":
            con = _open_ro(a.db)
            try:
                hits = lookup_interpretations_by_law(con, a.law_key, limit=a.limit, authority_tier=a.tier)
            finally:
                con.close()
            print(json.dumps({"law_key": a.law_key, "count": len(hits), "results": hits, "disclaimer": DISCLAIMER}, ensure_ascii=False, indent=2))
        elif a.cmd == "search":
            con = _open_ro(a.db)
            try:
                hits = search_expc_sqlite(
                    con, a.query, k=a.k, authority_tier=a.tier, law_key=a.law_key, article_key=a.article_key
                )
            finally:
                con.close()
            print(json.dumps({"query": a.query, "count": len(hits), "results": hits, "disclaimer": DISCLAIMER}, ensure_ascii=False, indent=2))
    except (FileNotFoundError, ValueError, RuntimeError, sqlite3.Error, OSError) as exc:
        sys.exit(f"오류: {exc}")


if __name__ == "__main__":
    main()
