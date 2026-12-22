#!/usr/bin/env python3
"""인용 가드 v3 + 근거 장부(Evidence Ledger): 기계 근거 대조(근-1~4)와 칸 받침 검증.

표준 라이브러리만 사용하며 외부 패키지 의존성이 없다.
서호성 개인 실험 도구 · 행정안전부 공식 서비스 아님.

기계 대조 규칙(근-1~4, 판정 기준 v1.4 확정):
  근-1  태그의 단위 키(unit_key)가 장부에 없다(발급되지 않은 근거) → fail
  근-2  인용 구간이 없거나 원문 어디에도 없다(지어낸 인용·무의미 생략) → fail
  근-3  구간이 같은 조문의 다른 항·호·목에만 있다 → warn(사람 확인)
  근-4  구간이 다른 조문/문서에만 있다 → warn

주요 개선(v3):
  - 외부 상대 경로 의존성 제거(독립 실행 가능, 법령 항·호·목 및 정부24 카드 지원)
  - 법령 개정 이력 표기(<개정 ...>, [본조신설 ...]) 및 U+2024(․) 정규화 반영
  - EvidenceLedger의 norm_text 사전 캐싱 + 2-gram 역인덱스로 O(N) 정규식 재실행 제거
  - 생략 표기(… / ...) 최소 조각 길이 제한으로 무의미 통과(⟦제 … 다⟧) 차단
  - 복수 구간 인용(' / ', 리스트, ⟦...⟧ 공백 포함) 모두 지원
  - 중복 unit_key 무경고 덮어쓰기 방지
  - 기존 citation_guard v2 API(split_spans, spans_in_text, field_support, guard, feedback) 호환

실행:
  python3 -m governance.citation_guard build <articles.jsonl> --out ledger.jsonl
  python3 -m governance.citation_guard check --ledger ledger.jsonl --tags tags.jsonl --out checks.jsonl
  python3 -m governance.citation_guard from-mcp <resp.json> ... --level 법률 --retrieved 2026-12-14
  python3 -m governance.citation_guard --self-test
"""

from __future__ import annotations

import argparse
import contextlib
import gzip
import hashlib
import json
import os
import re
import sys
import threading
import unicodedata
import uuid
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from fractions import Fraction
from pathlib import Path
from typing import Any, Iterable, Iterator

try:
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - Windows
    _fcntl = None  # type: ignore[assignment]

try:
    import msvcrt as _msvcrt
except ImportError:  # pragma: no cover - POSIX
    _msvcrt = None  # type: ignore[assignment]

_KST = timezone(timedelta(hours=9))
_THREAD_LOCKS: dict[str, threading.RLock] = {}
_THREAD_LOCK_STATE: dict[str, list[Any]] = {}  # key -> [depth: int, fh: Any, is_exclusive: bool]
_THREAD_LOCKS_GUARD = threading.Lock()

SEP = " / "
MIN_ELLIPSIS_PIECE_LEN = 2
MIN_ELLIPSIS_TOTAL_LEN = 4

SOURCE_ROLE_CONTEXT_ONLY = "context_only"
SOURCE_ROLE_OFFICIAL_INTERP = "official_interpretation"
NON_BINDING_SRC_TYPES = frozenset({"PRESS"})
OFFICIAL_INTERP_SRC_TYPES = frozenset({"EXPC", "CGM"})


def is_official_interp_key(unit_key: str | None) -> bool:
    """단위 키 또는 identity가 공식 유권해석 근거층(EXPC/CGM)을 가리키는지 판별한다."""
    s = str(unit_key or "").strip()
    if not s:
        return False
    upper = s.upper()
    if upper.startswith(("EXPC:", "CGM:")):
        return True
    if "::EXPC:" in upper or "::CGM:" in upper:
        return True
    return False


def is_official_interp_row(row: dict[str, Any] | None) -> bool:
    """레코드 행이 공식 유권해석 근거층(EXPC/CGM)에 속하는지 판별한다."""
    if not isinstance(row, dict):
        return False
    if str(row.get("source_role") or "").strip().lower() == SOURCE_ROLE_OFFICIAL_INTERP:
        return True
    if str(row.get("src_type") or "").strip().upper() in OFFICIAL_INTERP_SRC_TYPES:
        return True
    if str(row.get("kind") or "").strip().lower() in ("expc", "cgm_expc"):
        return True
    if is_official_interp_key(row.get("unit_key")) or is_official_interp_key(row.get("doc_key")) or is_official_interp_key(row.get("doc")):
        return True
    return False


def is_non_binding_key(unit_key: str | None) -> bool:
    """단위 키 또는 identity가 비구속 보충 컨텍스트(PRESS)를 가리키는지 판별한다."""
    s = str(unit_key or "").strip()
    if not s:
        return False
    upper = s.upper()
    if upper.startswith("PRESS:"):
        return True
    if "::PRESS:" in upper:
        return True
    return False


def is_non_binding_row(row: dict[str, Any] | None) -> bool:
    """장부/레코드 행이 비구속 context_only(non_binding=True) 층에 속하는지 판별한다."""
    if not isinstance(row, dict):
        return False
    if row.get("non_binding") is True:
        return True
    if str(row.get("source_role") or "").strip().lower() == SOURCE_ROLE_CONTEXT_ONLY:
        return True
    if str(row.get("src_type") or "").strip().upper() in NON_BINDING_SRC_TYPES:
        return True
    if str(row.get("kind") or "").strip().lower() == "press_release":
        return True
    if is_non_binding_key(row.get("unit_key")) or is_non_binding_key(row.get("doc")):
        return True
    return False

# 유니코드 가운데점(ㆍ·∙•‧․)과 따옴표 정규화 (기존 "「": "「" 오타 제거, U+2024 ․ 추가)
DOTS = str.maketrans({
    "ㆍ": "·",
    "∙": "·",
    "•": "·",
    "‧": "·",
    "․": "·",  # U+2024 ONE DOT LEADER (법령 원문에 빈출)
    "“": '"',
    "”": '"',
    "‘": "'",
    "’": "'",
})

_HIST_ANGLE_RE = re.compile(r"<(?:개정|신설|전문개정|삭제|본조신설|타법개정|시행일|종전)[^>]*>")
_HIST_BRACKET_RE = re.compile(
    r"\[(?:본조\s*신설|전문\s*개정|제목\s*개정|타법\s*개정|신설|개정|삭제|종전[^\]]*|시행일[^\]]*)[^\]]*\]"
)
# 통짜 법령 조문 분절용 상수·정규식 (항 ①~㊿ · 호 1~999 · 목 가~허 28자 명시 집합)
CIRCLED = (
    "①②③④⑤⑥⑦⑧⑨⑩⑪⑫⑬⑭⑮⑯⑰⑱⑲⑳"
    "㉑㉒㉓㉔㉕㉖㉗㉘㉙㉚㉛㉜㉝㉞㉟"
    "㊱㊲㊳㊴㊵㊶㊷㊸㊹㊺㊻㊼㊽㊾㊿"
)
_CIRCLED_BLANK = str.maketrans(dict.fromkeys(CIRCLED, " "))
SUBITEM_CHARS = "가나다라마바사아자차카타파하거너더러머버서어저처커터퍼허"
_SUBITEM_IDX: dict[str, int] = {ch: idx for idx, ch in enumerate(SUBITEM_CHARS)}
_PROTECTED_SPAN_RE = re.compile(
    r"<(?:개정|신설|전문개정|삭제|본조신설|타법개정|시행일|종전|법률|대통령령)[^>]*>?"
    r"|<[^>\n]{1,160}>"
    r"|\[(?:본조\s*신설|전문\s*개정|제목\s*개정|타법\s*개정|종전|시행일|신설|개정|삭제)[^\]]*\]?"
    r"|\([^()\n]*[" + CIRCLED + r"][^()\n]*\)"
    r"|\[[^\[\]\n]*[" + CIRCLED + r"][^\[\]\n]*\]"
    r"|\b\d{4}\.\s*\d{1,2}\.\s*\d{1,2}\.?"
)
ELLIPSIS_RE = re.compile(r"\s*(?:…|\.\.\.)\s*")
SPAN_RE = re.compile(r"⟦([^⟧]*)⟧")
_WS_RE = re.compile(r"\s+")
_HWS_RE = re.compile(r"[^\S\n]+")
_PARTICLE_RE = re.compile(
    r"(으로|에게|에서|부터|까지|이며|이고|이나|에|의|을|를|은|는|이|가|와|과|및|등|중|로)$"
)
_STANDALONE_PARTICLES = frozenset({"으로", "에게", "에서", "부터", "까지", "이며", "이고", "이나"})
_WORD_TOKEN_RE = re.compile(r"[가-힣\u4e00-\u9fffA-Za-z0-9]+")

_PARA_MARK = re.compile(r"[" + CIRCLED + r"]")
_ITEM_MARK = re.compile(r"(?:(?<=\s)|(?<=다\.)|(?<=>)|(?<=\])|(?<=[가-힣)])|^)(\d{1,3}(?:의\d{1,2})?)\.(?=\s)")
_SUBITEM_MARK = re.compile(
    rf"(?:(?<=\s)|(?<=다\.)|(?<=>)|(?<=\])|(?<=[가-힣)])|^)([{SUBITEM_CHARS}](?:의\d{{1,2}})?)\.(?=\s)"
)
_PROVISO_HEAD_RE = re.compile(r"^\s*다만(?:\s|,)")
_ENGINE_ESCAPE = re.compile(r"\\<")
_SCHEMATAG_ID_RE = re.compile(
    r"^(LAW|ORDIN|ADMRUL|G24|PRESS):([^:@/]+)(?::([^@]+))?(?:@(\d{4}-?\d{2}-?\d{2}))?$"
)
LAW_LEVEL_KINDS = frozenset({
    "법률", "대통령령", "총리령", "부령", "대통령긴급명령",
    "대법원규칙", "헌법재판소규칙", "국회규칙", "감사원규칙",
    "중앙선거관리위원회규칙", "선거관리위원회규칙",
    "조례", "규칙", "자치법규", "행정규칙", "고시", "훈령", "예규",
})


def _is_law_level_kind(kind: Any, id_src: str = "") -> bool:
    """법령·부령·헌법기관규칙·자치법규·행정규칙의 kind 문자열 여부를 판별한다."""
    ks = str(kind or "").strip()
    if not ks:
        return False
    if ks in LAW_LEVEL_KINDS:
        return True
    if ks.endswith(("부령", "긴급명령")):
        return True
    if id_src == "LAW" and ks.endswith(("법률", "대통령령", "총리령", "규칙")):
        return True
    return False

G24_WATCHED_SECTIONS: dict[str, list[str]] = {
    "g24.benefit": ["benefit", "benefit_type"],
    "g24.cond.groups": ["target", "criteria"],
    "g24.cond.recipient": ["target", "criteria", "benefit"],
}

G24_SECTION_MAP: dict[str, str] = {
    "서비스명": "name",
    "소관기관명": "org",
    "서비스목적": "summary",
    "서비스목적요약": "summary",
    "지원대상": "target",
    "선정기준": "criteria",
    "지원내용": "benefit",
    "지원유형": "benefit_type",
    "신청방법": "apply_method",
    "온라인신청사이트URL": "apply_url",
    "신청기한": "apply_deadline",
    "구비서류": "docs",
    "본인확인필요구비서류": "docs",
    "공무원확인구비서류": "shared_docs",
    "문의처": "contact",
    "접수기관": "contact",
    "접수기관명": "contact",
    "법령": "basis_law",
    "자치법규": "basis_ordin",
    "행정규칙": "basis_admrul",
    "수정일시": "modified_at",
}

_EXTRA_SCHEMA_DIRS: list[Path] = []
_SCHEMA_REGISTRY_CACHE: dict[str, dict[str, Any]] | None = None
_SCHEMA_PATHS_CACHE: dict[str, Path] = {}


def register_schema_dir(path: str | Path) -> None:
    """외부 커스텀 스키마 디렉토리를 등록하고 스키마 레지스트리 캐시를 초기화한다."""
    global _SCHEMA_REGISTRY_CACHE
    p = Path(path).resolve()
    if p not in _EXTRA_SCHEMA_DIRS:
        _EXTRA_SCHEMA_DIRS.append(p)
        _SCHEMA_REGISTRY_CACHE = None


def load_schema_registry(*, refresh: bool = False) -> dict[str, dict[str, Any]]:
    """저장소 schemas/*.json, schemas/examples/*.json 및 추가 등록 폴더의 스키마 메타데이터를 적재한다."""
    global _SCHEMA_REGISTRY_CACHE, _SCHEMA_PATHS_CACHE
    if _SCHEMA_REGISTRY_CACHE is not None and not refresh:
        return _SCHEMA_REGISTRY_CACHE
    reg: dict[str, dict[str, Any]] = {}
    paths: dict[str, Path] = {}
    base_schemas = Path(__file__).resolve().parent.parent / "schemas"
    if not base_schemas.is_dir() and (Path.cwd() / "schemas").is_dir():
        base_schemas = (Path.cwd() / "schemas").resolve()
    dirs: list[Path] = [base_schemas]
    examples_dir = base_schemas / "examples"
    if examples_dir.is_dir():
        dirs.append(examples_dir)
    env_dir = os.environ.get("ONTOLOGY_SCHEMA_DIR", "").strip()
    if env_dir:
        for part in env_dir.split(os.pathsep):
            if part.strip():
                dirs.append(Path(part.strip()).resolve())
    dirs.extend(_EXTRA_SCHEMA_DIRS)
    # 1차로 모든 유효 JSON을 읽어 supersedes 대상을 파악한다.
    loaded_entries: list[tuple[Path, dict[str, Any], bool]] = []
    superseded_ids: set[str] = set()
    for d in dirs:
        if not d.is_dir():
            continue
        is_examples = d == examples_dir
        for fp in sorted(d.glob("*.json")):
            try:
                data = json.loads(fp.read_text(encoding="utf-8"))
            except Exception:
                continue
            if not isinstance(data, dict) or "fields" not in data:
                continue
            loaded_entries.append((fp, data, is_examples))
            sup = str(data.get("supersedes") or "").strip()
            if sup:
                superseded_ids.add(sup)
    # version/supersedes 기준 최신 스키마가 bare schema_id 조회에서 구버전을 덮어쓸 수 있도록 정렬한다.
    def _ver_tuple(v: str) -> tuple[int, ...]:
        nums = re.findall(r"\d+", v or "")
        return tuple(int(x) for x in nums) if nums else (0,)

    for fp, data, is_examples in loaded_entries:
        name = str(data.get("name") or data.get("schema_id") or fp.stem).strip()
        sid = str(data.get("schema_id") or "").strip()
        ver = str(data.get("version") or "").strip()
        stem = fp.stem.strip()
        sid_ver = f"{sid}@{ver}" if (sid and ver) else ""
        is_superseded = bool(sid_ver and sid_ver in superseded_ids)
        has_supersedes = bool(data.get("supersedes"))
        keys_to_add: list[tuple[str, bool]] = []
        if name:
            keys_to_add.append((name, not is_examples and not is_superseded))
        if sid:
            # 같은 schema_id의 신버전(supersedes 선언 또는 더 높은 version)이 구버전보다 우선한다.
            prev = reg.get(sid)
            prev_ver = str((prev or {}).get("version") or "")
            prefer_sid = (
                prev is None
                or (
                    not is_examples
                    and not is_superseded
                    and (has_supersedes or _ver_tuple(ver) > _ver_tuple(prev_ver))
                )
            )
            keys_to_add.append((sid, prefer_sid))
        if sid_ver:
            keys_to_add.append((sid_ver, False))
        if stem:
            keys_to_add.append((stem, False))
        for k, overwrite in keys_to_add:
            if overwrite or k not in reg:
                reg[k] = data
                paths[k] = fp
    _SCHEMA_REGISTRY_CACHE = reg
    _SCHEMA_PATHS_CACHE = paths
    return reg


def get_schema_spec(category: str) -> dict[str, Any] | None:
    if not category:
        return None
    reg = load_schema_registry()
    return reg.get(category) or reg.get(category.replace(".", "_"))


def get_schema_path(category: str) -> Path | None:
    """등록된 스키마 키에 대응하는 JSON 파일 경로를 반환한다."""
    if not category:
        return None
    load_schema_registry()
    return _SCHEMA_PATHS_CACHE.get(category) or _SCHEMA_PATHS_CACHE.get(category.replace(".", "_"))


def strip_hist(s: str | None) -> str:
    """법령 원문의 개정·신설 이력 표기를 제거한다."""
    s = _HIST_ANGLE_RE.sub("", s or "")
    return _HIST_BRACKET_RE.sub("", s)


_ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\u2060\ufeff\u00ad]")
_EXOTIC_HWS_RE = re.compile(r"[\u00a0\u1680\u2000-\u200a\u202f\u205f\u3000]")


def _normalize_guard_text(s: Any, *, preserve_newlines: bool = False) -> str:
    """선언적 가드용 유니코드 정규화: NFC + 제로폭 문자 제거 + 비표준 공백(NBSP/전각공백)을 ASCII 공백으로 통일."""
    if s is None:
        return ""
    text = unicodedata.normalize("NFC", str(s))
    text = _ZERO_WIDTH_RE.sub("", text)
    text = _EXOTIC_HWS_RE.sub(" ", text)
    if preserve_newlines:
        text = text.replace("\r\n", "\n").replace("\r", "\n")
    return text.strip()


_HIST_NOTE_TOKEN_RE = re.compile(
    r"본조\s*신설|(?:전문|제목|타법|일부|본항|본호)\s*개정|신설|개정|삭제|시행일|시행|종전|이동|"
    r"법률|대통령령|총리령|[가-힣]{1,12}부령|부령|조례|규칙|훈령|예규|고시|"
    r"제?\s*\d{1,8}\s*(?:조(?!례)|항|호|목)(?:의\s*\d+)?|제(?=\s*\d)|[" + SUBITEM_CHARS + r"]목|에서|으로|부터|까지|[은는로및과와]|"
    r"[\d\s.,:;·ㆍ․'’\-~∼()<>\[\]①-⑳]"
)


def _strip_hist_notes(s: str) -> str:
    """이력 낱말·날짜·조문 번호로만 된 이력 괄호만 제거한다. 그 밖의 말이 섞인 괄호는 남긴다."""
    def _sub(m: re.Match[str]) -> str:
        return m.group(0) if _HIST_NOTE_TOKEN_RE.sub("", m.group(0)) else ""

    return _HIST_BRACKET_RE.sub(_sub, _HIST_ANGLE_RE.sub(_sub, s))


def _norm_keep_ws(s: str | None, *, quote_side: bool = False) -> str:
    s = _strip_hist_notes(s or "") if quote_side else strip_hist(s)
    s = _ZERO_WIDTH_RE.sub("", unicodedata.normalize("NFC", s))
    return s.replace("[", "").replace("]", "").translate(DOTS)


def qnorm(s: str | None) -> str:
    """인용·원문 대조용 정규화: NFC, 제로폭 제거, 개정 이력 제거, 대괄호 제거, 기호 통일, 공백 제거."""
    return _WS_RE.sub("", _norm_keep_ws(s))


def qnorm_quote(s: str | None) -> str:
    """인용 쪽 정규화: qnorm과 같되, 이력 표기가 아닌 말이 든 괄호는 지우지 않는다(지어낸 삽입 문장 차단)."""
    return _WS_RE.sub("", _norm_keep_ws(s, quote_side=True))


norm = qnorm  # ledger.py 호환 별칭


def sha(text: str) -> str:
    """정규화 원문의 16자리 SHA-256 해시."""
    return hashlib.sha256(qnorm(text).encode("utf-8")).hexdigest()[:16]


def slug(name: str) -> str:
    """법령명 등을 단위 키의 문서 조각으로 정규화."""
    s = unicodedata.normalize("NFC", (name or "").strip())
    s = s.replace("/", "_")
    return _WS_RE.sub("", s)


def article_label(rec: dict[str, Any]) -> str:
    """조문 번호 레코드에서 '제N조' 또는 '제N조의M'을 만든다."""
    art = (rec.get("article") or rec.get("art") or "").strip()
    if art:
        return art if art.startswith("제") else f"제{art}"
    no = str(rec.get("article_no") or "").strip()
    branch = str(rec.get("branch") or "").strip()
    if not no:
        return "조문미상"
    base = no if no.startswith("제") else f"제{no}조"
    if branch and branch != "0" and f"의{branch}" not in base:
        base = f"{base}의{branch}"
    return base


def fmt_date(d: Any) -> str:
    """날짜 문자열을 ISO 'YYYY-MM-DD'로 정규화한다.

    지원 형식:
      - '20261008' → '2026-10-08'
      - '05/21/2026 00:23:35' / '05/21/2026' (gov-press-md approve_date) → '2026-05-21'
      - '2026-05-21 00:23:35' → '2026-05-21'
      - 이미 'YYYY-MM-DD'면 그대로 반환
    """
    s = str(d or "").strip()
    if re.fullmatch(r"\d{8}", s):
        return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
    m_us = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{4})(?:\s+\d{1,2}:\d{2}(?::\d{2})?)?", s)
    if m_us:
        mm, dd, yyyy = int(m_us.group(1)), int(m_us.group(2)), m_us.group(3)
        if 1 <= mm <= 12 and 1 <= dd <= 31:
            return f"{yyyy}-{mm:02d}-{dd:02d}"
    m_iso = re.fullmatch(r"(\d{4}-\d{2}-\d{2})(?:[T\s]\d{2}:\d{2}(?::\d{2})?.*)?", s)
    if m_iso:
        return m_iso.group(1)
    return s


def unit_label(label: str | None) -> str:
    """단위 이름('③', '⑫ 1호', '본문 1호 가목')에서 공백을 뗀다."""
    return _WS_RE.sub("", label or "") or "본문"


_CIRCLED_MAP: dict[str, int] = {ch: idx for idx, ch in enumerate(CIRCLED, 1)}


def canonical_loc(label: str | None) -> str:
    """원문자 항 표기 및 가지번호 호('제4호의2'→'제4의2호')를 Key Schema v1.0 표준 경로로 정규화한다."""
    raw = (label or "").strip()
    if not raw or raw == "본문":
        return "본문"
    tokens = [t for t in re.split(r"[\s/]+", raw) if t]
    parts: list[str] = []
    for tok in tokens:
        if tok == "본문":
            continue
        if len(tok) == 1 and tok in _CIRCLED_MAP:
            parts.append(f"제{_CIRCLED_MAP[tok]}항")
            continue
        m_para = re.fullmatch(r"제?(\d+)항", tok)
        if m_para:
            parts.append(f"제{m_para.group(1)}항")
            continue
        m_item = re.fullmatch(r"제?(\d+)(?:의(\d+))?호(?:의(\d+))?", tok)
        if m_item:
            base_no = m_item.group(1)
            br = m_item.group(2) or m_item.group(3)
            parts.append(f"제{base_no}의{br}호" if br else f"제{base_no}호")
            continue
        m_sub = re.fullmatch(rf"([{SUBITEM_CHARS}])(?:의(\d+))?목(?:의(\d+))?", tok)
        if m_sub:
            base_ch = m_sub.group(1)
            br = m_sub.group(2) or m_sub.group(3)
            parts.append(f"{base_ch}의{br}목" if br else f"{base_ch}목")
            continue
        parts.append(tok)
    return "/".join(parts) if parts else "본문"


def parse_g24_sections(text: str) -> dict[str, str]:
    """'[서비스명] ... [지원대상] ...' 형식 카드 본문을 표준 섹션 dict로 분해한다."""
    if not text:
        return {}
    headers = "|".join(re.escape(k) for k in G24_SECTION_MAP)
    pat = re.compile(rf"\[({headers})\]\s*")
    matches = list(pat.finditer(text))
    if not matches:
        return {"card": text.strip()}
    out: dict[str, str] = {}
    for idx, m in enumerate(matches):
        sec = G24_SECTION_MAP[m.group(1)]
        start = m.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(text)
        val = text[start:end].strip()
        if val:
            out[sec] = f"{out[sec]}\n{val}" if sec in out else val
    return out


def watched_sections_for_category(category: str) -> list[str]:
    """카테고리 기본 감시 섹션 목록(내장 테이블 또는 스키마 JSON 메타데이터)을 반환한다."""
    if category in G24_WATCHED_SECTIONS:
        return list(G24_WATCHED_SECTIONS[category])
    spec = get_schema_spec(category)
    if spec and isinstance(spec.get("watched_sections"), list):
        return [str(x) for x in spec["watched_sections"] if str(x).strip()]
    return []


def infer_cited_g24_sections(unit: dict[str, Any] | None, cite: Any) -> list[str]:
    """G24 카드 원문에서 인용 구간(cite)이 실제로 위치한 섹션 키 목록을 역추적한다."""
    if not isinstance(unit, dict):
        return []
    spans = split_spans(cite)
    if not spans:
        return []
    parsed = parse_g24_sections(str(unit.get("text") or ""))
    if not (set(parsed.keys()) - {"card"}):
        return []
    norm_secs = {sec: qnorm(val) for sec, val in parsed.items() if sec != "card" and val}
    found: list[str] = []
    for sp in spans:
        pieces, err = EvidenceLedger._parse_pieces(sp)
        if err is not None or not pieces:
            continue
        for sec, nt in norm_secs.items():
            if sec not in found and EvidenceLedger._has_pieces(nt, pieces):
                found.append(sec)
    return found


def effective_watched_sections(
    category: str,
    unit: dict[str, Any] | None = None,
    cite: Any = None,
    extra_sections: Iterable[str] | None = None,
) -> list[str]:
    """기본 감시 섹션에 실제 인용된 비감시 섹션(서비스목적·신청방법 등)을 합친 감시 대상 목록."""
    base = watched_sections_for_category(category)
    seen = set(base)
    out = list(base)
    if extra_sections:
        for s in extra_sections:
            sec = str(s).strip()
            if sec and sec not in seen:
                seen.add(sec)
                out.append(sec)
    if cite is not None and unit is not None:
        for sec in infer_cited_g24_sections(unit, cite):
            if sec not in seen:
                seen.add(sec)
                out.append(sec)
    return out


def compute_watched_sha(
    section_shas: dict[str, str] | None,
    category: str,
    *,
    watched_sections: Iterable[str] | None = None,
) -> str | None:
    """정부24 카드에서 해당 카테고리가 감시하는 섹션들의 결합 해시를 계산한다."""
    keys = list(watched_sections) if watched_sections is not None else watched_sections_for_category(category)
    if not keys or not section_shas:
        return None
    parts = [f"{k}:{section_shas[k]}" for k in keys if k in section_shas]
    if not parts:
        return None
    return sha("|".join(parts))


def unit_watched_sha(
    unit: dict[str, Any] | None,
    category: str,
    *,
    watched_sections: Iterable[str] | None = None,
    cite: Any = None,
) -> str | None:
    """G24 장부 단위에서 카테고리별 감시 섹션 해시(watched_sha)를 추출·계산한다."""
    if not isinstance(unit, dict):
        return None
    keys = (
        list(watched_sections)
        if watched_sections is not None
        else effective_watched_sections(category, unit=unit, cite=cite)
    )
    if not keys:
        return None
    uk = str(unit.get("unit_key") or "")
    is_g24 = (
        unit.get("src_type") in ("G24", "BOKJI")
        or unit.get("kind") in ("gov24_service", "gov24", "bokjiro_service", "bokjiro")
        or uk.startswith(("G24:", "BOKJI:"))
    )
    if not is_g24:
        return None
    sec_shas = unit.get("section_shas")
    if not isinstance(sec_shas, dict) or not sec_shas:
        parsed = parse_g24_sections(str(unit.get("text") or ""))
        if set(parsed.keys()) - {"card"}:
            sec_shas = {k: sha(v) for k, v in parsed.items()}
        else:
            return None
    return compute_watched_sha(sec_shas, category, watched_sections=keys)


def make_unit_key(
    src_type: str,
    doc_id: str,
    article: str = "",
    loc: str = "",
) -> str:
    """Key Schema v1.0/v1.1 불변 1차 단위 키(<SRC>:<doc_id>/<loc>)를 생성한다."""
    st = (src_type or "LAW").strip().upper()
    did = _WS_RE.sub("", str(doc_id or "").strip())
    if st in ("G24", "BOKJI"):
        sec = _WS_RE.sub("", str(loc or article or "card").strip())
        return f"{st}:{did}/{sec}"
    if st == "ORDANNEX":
        sec = _WS_RE.sub("", str(loc or article or "form").strip())
        return f"ORDANNEX:{did}/{sec}"
    if st == "PRESS":
        sec = _WS_RE.sub("", str(loc or article or "body").strip())
        return f"PRESS:{did}/{sec}"
    art = _WS_RE.sub("", str(article or "").strip())
    cloc = canonical_loc(loc) if loc else ""
    segs = [f"{st}:{did}"]
    if art:
        segs.append(art)
    if cloc:
        segs.append(cloc)
    return "/".join(segs)


def _prepare_multiline_engine_text(text: str | None) -> str:
    text = _ENGINE_ESCAPE.sub("<", text or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = [_HWS_RE.sub(" ", ln).strip() for ln in text.split("\n")]
    return "\n".join(ln for ln in lines if ln).strip()


def _protected_spans(text: str) -> list[tuple[int, int]]:
    return [(m.start(), m.end()) for m in _PROTECTED_SPAN_RE.finditer(text)]


def _in_spans(pos: int, spans: list[tuple[int, int]]) -> bool:
    for s, e in spans:
        if pos < s:
            return False
        if s <= pos < e:
            return True
    return False


def split_article_units(
    text: str,
    split_items: bool = True,
    split_subitems: bool = True,
) -> list[tuple[str, str]]:
    """통짜 조문 문자열을 [(단위 이름, 원문)] 목록으로 쪼갠다(항·호·목 모두 지원).

    안전 장치(P0-3):
      - 개정 이력(<개정 2024. 1. 2.>, [전문개정 ...], 절단된 꼬리 <개정 ...) 및 날짜(YYYY. M. D.) 스팬 내부는 분할 금지
      - 목 기호는 명시 28자(가~허)만 허용하며, 단서('…자. 다만, …') 오분할을 막기 위해
        '가' 시작 + 순차 진행(또는 가지번호 '가의2' / 줄시작) 조건을 만족할 때만 분할
      - 원문자 ①~㊿(50항) 및 세 자리 호(1~999호) 지원
    """
    prepared = _prepare_multiline_engine_text(text)
    if not prepared:
        return []

    prot = _protected_spans(prepared)
    raw_cuts: list[tuple[int, int, str, str]] = []
    for m in _PARA_MARK.finditer(prepared):
        if not _in_spans(m.start(), prot):
            raw_cuts.append((m.start(), m.end(), "para", m.group()))
    if split_items:
        for m in _ITEM_MARK.finditer(prepared):
            if not _in_spans(m.start(), prot):
                raw_cuts.append((m.start(), m.end(), "item", m.group(1)))
    if split_subitems:
        for m in _SUBITEM_MARK.finditer(prepared):
            if not _in_spans(m.start(), prot):
                raw_cuts.append((m.start(), m.end(), "sub", m.group(1)))
    raw_cuts.sort(key=lambda x: x[0])

    # 문맥 상태 기계로 가짜 호·목(단서 '것. 다만', '자. 다만', 산문 중 숫자 등) 제거
    cuts: list[tuple[int, str, str]] = []
    cur_item: str | None = None
    last_item_num: int = 0
    last_sub_idx: int | None = None

    for pos, end_pos, kind, mark in raw_cuts:
        at_line_start = pos == 0 or prepared[pos - 1] == "\n"
        after = prepared[end_pos:]
        if kind == "para":
            cur_item = None
            last_item_num = 0
            last_sub_idx = None
            cuts.append((pos, kind, mark))
        elif kind == "item":
            if _PROVISO_HEAD_RE.match(after) or after.lstrip().startswith(">"):
                continue
            base_str = mark.split("의", 1)[0]
            item_num = int(base_str)
            is_branch = "의" in mark
            if item_num <= 0:
                continue
            valid_item = (
                (last_item_num == 0 and item_num == 1 and not is_branch)
                or (is_branch and last_item_num >= 1 and item_num == last_item_num)
                or (not is_branch and last_item_num >= 1 and item_num == last_item_num + 1)
                or (at_line_start and (last_item_num == 0 or item_num > last_item_num))
            )
            if not valid_item:
                continue
            cur_item = mark
            last_item_num = item_num
            last_sub_idx = None
            cuts.append((pos, kind, mark))
        else:  # kind == "sub"
            if _PROVISO_HEAD_RE.match(after) or after.lstrip().startswith(">"):
                continue
            sub_ch = mark.split("의", 1)[0]
            sub_idx = _SUBITEM_IDX.get(sub_ch)
            if sub_idx is None:
                continue
            is_branch = "의" in mark
            if last_sub_idx is None:
                # 첫 목은 반드시 '가.'로 시작해야 하며 호 내부(또는 줄시작/호 미분할 모드)여야 함
                valid_sub = (
                    sub_ch == "가"
                    and not is_branch
                    and (cur_item is not None or not split_items or at_line_start)
                )
            else:
                valid_sub = (
                    (is_branch and sub_idx == last_sub_idx)
                    or (not is_branch and sub_idx == last_sub_idx + 1)
                    or (at_line_start and last_sub_idx < sub_idx <= last_sub_idx + 2)
                )
            if not valid_sub:
                continue
            last_sub_idx = sub_idx
            cuts.append((pos, kind, mark))

    units: list[tuple[str, str]] = []
    para: str | None = None
    item: str | None = None
    start = 0
    label = "본문"

    def close(end: int) -> None:
        chunk = _WS_RE.sub(" ", prepared[start:end]).strip()
        if chunk:
            units.append((label, chunk))

    for pos, kind, mark in cuts:
        if pos == 0 and kind == "para":
            para, item = mark, None
            label = mark
            continue
        close(pos)
        start = pos
        if kind == "para":
            para, item = mark, None
            label = mark
        elif kind == "item":
            item = mark
            label = f"{para or '본문'} {mark}호"
        else:
            base = f"{para or '본문'} {item}호" if item else (para or "본문")
            label = f"{base} {mark}목"
    close(len(prepared))
    return units


def _extract_item_no(item: Any, fallback_idx: int) -> tuple[str, str, list[Any]]:
    """호 원소(문자열 또는 dict)에서 (호번호, 본문, 목 리스트)를 추출."""
    if isinstance(item, dict):
        no = str(item.get("no") or item.get("호번호") or fallback_idx).strip().rstrip(".")
        text = str(item.get("text") or item.get("내용") or "").strip()
        subs = item.get("subitems") or item.get("목") or []
        return no, text, list(subs)
    text = str(item or "").strip()
    m = re.match(r"^(\d+(?:의\d+)?)\s*\.", text)
    no = m.group(1) if m else str(fallback_idx)
    return no, text, []


def _extract_subitem_no(sub: Any, fallback_idx: int) -> tuple[str, str]:
    """목 원소(문자열 또는 dict)에서 (목기호, 본문)을 추출."""
    if isinstance(sub, dict):
        no = str(sub.get("no") or sub.get("목번호") or fallback_idx).strip().rstrip(".")
        text = str(sub.get("text") or sub.get("내용") or "").strip()
        return no, text
    text = str(sub or "").strip()
    m = re.match(rf"^([{SUBITEM_CHARS}](?:의\d+)?)\s*\.", text)
    no = m.group(1) if m else str(fallback_idx)
    return no, text


def _is_just_header(body: str, article: dict[str, Any]) -> bool:
    """본문이 단순 조문 머리표('제N조(제목)')뿐인지 확인."""
    b = _WS_RE.sub("", body or "")
    art = _WS_RE.sub("", article_label(article))
    title = _WS_RE.sub("", article.get("title") or "")
    if not b:
        return True
    if b in (art, f"{art}({title})"):
        return True
    return False


def law_units(article: dict[str, Any]) -> list[tuple[str, str]]:
    """조문 레코드를 (단위 이름, 원문) 목록으로 푼다.

    - 항이 있어도 의미 있는 도입 본문(body)은 보존한다.
    - 항이 없는 조문의 호(article["items"])와 모든 목(subitems)도 빠짐없이 추출한다.
    - paragraphs/items가 없고 통짜 text만 있는 단일 조문 행도 split_article_units로 지원한다.
    """
    units: list[tuple[str, str]] = []
    body = (article.get("body") or "").strip()
    paragraphs = article.get("paragraphs") or []
    top_items = article.get("items") or []

    if body and not _is_just_header(body, article):
        units.append(("본문", body))

    # 항이 없는 조문의 최상위 호·목
    for idx, it in enumerate(top_items, 1):
        no, it_text, subs = _extract_item_no(it, idx)
        item_label = f"본문 {no}호"
        if it_text:
            units.append((item_label, it_text))
        for sidx, sub in enumerate(subs, 1):
            sno, sub_text = _extract_subitem_no(sub, sidx)
            if sub_text:
                units.append((f"{item_label} {sno}목", sub_text))

    # 항 및 항 하위 호·목
    for p in paragraphs:
        p_label = (p.get("no") or "본문").strip()
        if p.get("text"):
            units.append((p_label, p["text"].strip()))
        for idx, it in enumerate(p.get("items") or [], 1):
            no, it_text, subs = _extract_item_no(it, idx)
            item_label = f"{p_label} {no}호".strip()
            if it_text:
                units.append((item_label, it_text))
            for sidx, sub in enumerate(subs, 1):
                sno, sub_text = _extract_subitem_no(sub, sidx)
                if sub_text:
                    units.append((f"{item_label} {sno}목", sub_text))

    # 통짜 조문(text) 폴백 (PAPN schematag 입력 행 호환)
    if not units and article.get("text"):
        units.extend(split_article_units(str(article["text"])))

    return units


def gov24_units(service: dict[str, Any]) -> list[tuple[str, str]]:
    """정부24 서비스 레코드를 (섹션명, 본문) 목록으로 푼다."""
    units: list[tuple[str, str]] = []
    sections = service.get("sections") or service.get("fields") or {}
    if isinstance(sections, dict) and sections:
        for sec, val in sections.items():
            text = str(val or "").strip()
            if text:
                units.append((str(sec).strip(), text))
    elif service.get("text"):
        default_sec = "card" if str(service.get("id") or "").startswith("G24:") else "본문"
        units.append((str(service.get("section") or default_sec), str(service["text"]).strip()))
    return units


def press_units(press: dict[str, Any]) -> list[tuple[str, str]]:
    """보도자료(PRESS) 레코드를 비구속 보충 컨텍스트 (loc, text) 목록으로 푼다."""
    units: list[tuple[str, str]] = []
    raw_units = press.get("units")
    if isinstance(raw_units, dict):
        for loc, val in raw_units.items():
            txt = str(val or "").strip()
            if txt:
                units.append((str(loc).strip(), txt))
        return units
    if isinstance(raw_units, list):
        for item in raw_units:
            if isinstance(item, (list, tuple)) and len(item) >= 2:
                loc, txt = str(item[0]).strip(), str(item[1] or "").strip()
                if loc and txt:
                    units.append((loc, txt))
            elif isinstance(item, dict):
                loc = str(item.get("loc") or "body").strip()
                txt = str(item.get("text") or "").strip()
                if loc and txt:
                    units.append((loc, txt))
        return units
    body = str(press.get("body") or press.get("text") or "").strip()
    loc = str(press.get("loc") or ("body" if body else "meta")).strip()
    if body:
        units.append((loc, body))
    elif press.get("title"):
        units.append(("meta", str(press["title"]).strip()))
    return units


def convert_law_mcp(resp: dict[str, Any], level: str = "", retrieved: str = "") -> dict[str, Any]:
    """법제처 원문 MCP get_article 응답을 law_article 레코드로 변환한다.

    기존 from_mcp.py의 결함 수정:
    - resp["법령명"] KeyError 방지
    - 항과 함께 존재하는 도입 본문 보존
    - 항 없는 조문의 최상위 호 및 모든 목(가·나·다) 보존
    """
    paras = []
    for p in resp.get("항", []) or []:
        items = []
        for h in p.get("호", []) or []:
            subs = [
                {"no": m.get("목번호", ""), "text": m.get("내용", "")}
                for m in (h.get("목", []) or [])
                if (m.get("내용") or "").strip()
            ]
            items.append({
                "no": h.get("호번호", ""),
                "text": h.get("내용", ""),
                "subitems": subs,
            })
        paras.append({
            "no": p.get("항번호", ""),
            "text": p.get("내용", ""),
            "items": items,
        })

    top_items = []
    for h in resp.get("호", []) or []:
        subs = [
            {"no": m.get("목번호", ""), "text": m.get("내용", "")}
            for m in (h.get("목", []) or [])
            if (m.get("내용") or "").strip()
        ]
        top_items.append({
            "no": h.get("호번호", ""),
            "text": h.get("내용", ""),
            "subitems": subs,
        })

    body = (resp.get("본문") or "").strip()
    law_name = resp.get("법령명") or resp.get("law_name") or ""
    art_no = str(resp.get("조문번호") or "")
    branch = str(resp.get("가지번호") or "")
    title = resp.get("제목") or ""
    eff_raw = str(resp.get("시행일자") or resp.get("법령_시행일자") or "").strip()
    doc_id = str(resp.get("법령ID") or resp.get("doc_id") or resp.get("law_id") or "").strip()

    art_lbl = article_label({"article_no": art_no, "branch": branch, "article": resp.get("조문") or ""})
    header = f"{art_lbl}({title})" if title else art_lbl
    text_lines: list[str] = []
    if body:
        text_lines.append(body)
    elif header and (top_items or paras):
        text_lines.append(header)
    for it in top_items:
        if it["text"]:
            text_lines.append(it["text"])
        for s in it["subitems"]:
            if s["text"]:
                text_lines.append(s["text"])
    for p in paras:
        if p["text"]:
            text_lines.append(p["text"])
        for it in p["items"]:
            if it["text"]:
                text_lines.append(it["text"])
            for s in it["subitems"]:
                if s["text"]:
                    text_lines.append(s["text"])
    flat_text = "\n".join(ln for ln in text_lines if ln).strip()

    id_doc = doc_id or slug(law_name) or "unknown"
    eff_compact = re.sub(r"[^0-9]", "", eff_raw)[:8]
    row_id = f"LAW:{id_doc}:{art_lbl}" + (f"@{eff_compact}" if len(eff_compact) == 8 else "")
    out_rec: dict[str, Any] = {
        "id": row_id,
        "kind": "law_article",
        "law": law_name,
        "law_name": law_name,
        "law_level": level,
        "art": art_lbl,
        "article_no": art_no,
        "branch": branch,
        "title": title,
        "effective_date": eff_raw,
        "source_url": resp.get("출처") or "",
        "retrieved": retrieved,
        "retrieved_via": "법제처 원문 MCP get_article",
        "text": flat_text,
        "body": body,
        "items": top_items,
        "paragraphs": paras,
    }
    if doc_id:
        out_rec["doc_id"] = doc_id
    return out_rec


def build_ledger(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """법령 조문 및 정부24 서비스 레코드에서 근거 장부 행을 생성한다.

    중복 unit_key가 생기면 무경고 덮어쓰기 대신 '#2', '#3' 접미사를 붙여 보존한다.
    """
    rows: list[dict[str, Any]] = []
    seen_keys: Counter[str] = Counter()
    skipped_kinds: Counter[str] = Counter()
    n = 0
    for r in records:
        kind = r.get("kind")
        if (
            kind == "press_release"
            or str(r.get("src_type") or "").strip().upper() == "PRESS"
            or (kind is None and r.get("news_item_id"))
        ):
            nid = str(r.get("news_item_id") or r.get("doc_id") or r.get("id") or "").strip()
            if not nid:
                continue
            title = str(r.get("title") or "").strip()
            raw_min = str(r.get("raw_ministry") or r.get("ministry") or "").strip()
            norm_ag = str(r.get("norm_agency") or "").strip()
            pub_date = fmt_date(r.get("pub_date") or r.get("approve_date"))
            doc = f"PRESS:{nid}"
            h_prefix = f"{norm_ag or raw_min or '미분류'}/{pub_date}/{slug(title)[:40]}"
            for loc, text in press_units(r):
                n += 1
                base_key = make_unit_key("PRESS", nid, loc=loc)
                seen_keys[base_key] += 1
                ukey = base_key if seen_keys[base_key] == 1 else f"{base_key}#{seen_keys[base_key]}"
                rows.append({
                    "eid": f"ctx{n}",
                    "kind": "press_release",
                    "src_type": "PRESS",
                    "doc_id": nid,
                    "news_item_id": nid,
                    "unit_key": ukey,
                    "human_key": str(r.get("human_key") or h_prefix),
                    "doc": doc,
                    "law_name": title,
                    "law_level": "보도자료",
                    "article": loc,
                    "title": title,
                    "unit": loc,
                    "effective": pub_date,
                    "pub_date": pub_date,
                    "raw_ministry": raw_min,
                    "norm_agency": norm_ag,
                    "agencies": list(r.get("agencies") or ([norm_ag] if norm_ag else [])),
                    "is_stub": bool(r.get("is_stub", False)),
                    "source_role": SOURCE_ROLE_CONTEXT_ONLY,
                    "non_binding": True,
                    "url": str(r.get("original_url") or r.get("source_url") or r.get("url") or ""),
                    "retrieved": str(r.get("retrieved") or pub_date),
                    "via": str(r.get("source") or r.get("retrieved_via") or "gov-press-md"),
                    "sha": sha(text),
                    "text": text,
                })
            continue

        raw_id_pre = str(r.get("id") or "").strip()
        if (
            kind in ("gov24_service", "gov24", "정부24")
            or raw_id_pre.startswith("G24:")
            or (kind is None and r.get("service_id"))
        ):
            raw_sid = str(r.get("service_id") or raw_id_pre or "unknown").strip()
            sid = raw_sid[len("G24:"):] if raw_sid.startswith("G24:") else raw_sid
            sname = str(r.get("service_name") or r.get("law") or r.get("law_name") or r.get("name") or sid).strip()
            doc = f"G24:{sid}"
            explicit_org = str(r.get("org") or "").strip()
            for sec, text in gov24_units(r):
                n += 1
                ulbl = "card" if sec == "card" else unit_label(sec)
                base_key = f"{doc}/{ulbl}"
                seen_keys[base_key] += 1
                ukey = base_key if seen_keys[base_key] == 1 else f"{base_key}#{seen_keys[base_key]}"
                parsed_secs = parse_g24_sections(text)
                org_val = explicit_org or str(parsed_secs.get("org") or "").strip()
                g24_row: dict[str, Any] = {
                    "eid": f"e{n}",
                    "kind": "gov24_service",
                    "src_type": "G24",
                    "doc_id": sid,
                    "unit_key": ukey,
                    "human_key": f"G24:{slug(sname)}/{ulbl}",
                    "source_row_id": raw_id_pre or doc,
                    "doc": doc,
                    "law_name": sname,
                    "law_level": str(kind or "정부24"),
                    "article": ulbl,
                    "title": sname,
                    "unit": ulbl,
                    "effective": fmt_date(r.get("snapshot") or r.get("effective_date")),
                    "url": r.get("source_url") or r.get("url") or "",
                    "retrieved": r.get("retrieved") or r.get("snapshot") or "",
                    "via": r.get("retrieved_via") or "정부24",
                    "sha": sha(text),
                    "text": text,
                }
                if org_val:
                    g24_row["org"] = org_val
                if isinstance(r.get("section_shas"), dict) and r["section_shas"]:
                    g24_row["section_shas"] = dict(r["section_shas"])
                elif set(parsed_secs.keys()) - {"card"}:
                    g24_row["section_shas"] = {k: sha(v) for k, v in parsed_secs.items()}
                rows.append(g24_row)
            continue

        if (
            kind in ("bokjiro_service", "bokjiro", "복지로(중앙)", "복지로(지자체)")
            or raw_id_pre.startswith("BOKJI:")
        ):
            sid = raw_id_pre[len("BOKJI:"):] if raw_id_pre.startswith("BOKJI:") else str(r.get("service_id") or raw_id_pre or "unknown")
            sname = str(r.get("service_name") or r.get("law") or r.get("name") or sid)
            doc = f"BOKJI:{sid}"
            text = str(r.get("text") or "").strip()
            if text:
                n += 1
                base_key = f"{doc}/card"
                seen_keys[base_key] += 1
                ukey = base_key if seen_keys[base_key] == 1 else f"{base_key}#{seen_keys[base_key]}"
                bokji_row: dict[str, Any] = {
                    "eid": f"e{n}",
                    "kind": "bokjiro_service",
                    "src_type": "BOKJI",
                    "doc_id": sid,
                    "unit_key": ukey,
                    "human_key": f"BOKJI:{slug(sname)}/card",
                    "source_row_id": raw_id_pre or doc,
                    "doc": doc,
                    "law_name": sname,
                    "law_level": str(kind or "복지로"),
                    "article": "card",
                    "title": sname,
                    "unit": "card",
                    "effective": fmt_date(r.get("snapshot") or r.get("effective_date")),
                    "url": r.get("source_url") or r.get("url") or "",
                    "retrieved": r.get("retrieved") or r.get("snapshot") or "",
                    "via": r.get("retrieved_via") or "복지로",
                    "sha": sha(text),
                    "text": text,
                }
                parsed_secs = parse_g24_sections(text)
                if set(parsed_secs.keys()) - {"card"}:
                    bokji_row["section_shas"] = {k: sha(v) for k, v in parsed_secs.items()}
                rows.append(bokji_row)
            continue

        if kind in ("ordin_annex_form", "조례서식") or raw_id_pre.startswith("ORDANNEX:"):
            fid = (
                raw_id_pre[len("ORDANNEX:"):]
                if raw_id_pre.startswith("ORDANNEX:")
                else str(r.get("form_id") or raw_id_pre or "unknown")
            )
            lname = str(r.get("law") or r.get("law_name") or fid)
            ftitle = str(r.get("title") or r.get("art") or "form")
            doc = f"ORDANNEX:{fid}"
            text = str(r.get("text") or "").strip()
            if text:
                n += 1
                base_key = f"{doc}/form"
                seen_keys[base_key] += 1
                ukey = base_key if seen_keys[base_key] == 1 else f"{base_key}#{seen_keys[base_key]}"
                rows.append({
                    "eid": f"e{n}",
                    "kind": "ordin_annex_form",
                    "src_type": "ORDANNEX",
                    "doc_id": fid,
                    "unit_key": ukey,
                    "human_key": f"ORDANNEX:{slug(lname)}/{slug(ftitle)}",
                    "source_row_id": raw_id_pre or doc,
                    "doc": doc,
                    "law_name": lname,
                    "law_level": str(kind or "조례서식"),
                    "article": ftitle,
                    "title": ftitle,
                    "unit": "form",
                    "org": str(r.get("org") or "").strip(),
                    "effective": fmt_date(r.get("snapshot") or r.get("effective_date")),
                    "url": r.get("source_url") or r.get("url") or "",
                    "retrieved": r.get("retrieved") or r.get("snapshot") or "",
                    "via": r.get("retrieved_via") or "자치법규별지서식",
                    "sha": sha(text),
                    "text": text,
                })
            continue

        raw_id_parse = (
            "ORDIN:" + raw_id_pre[len("ORDRULE:"):]
            if raw_id_pre.startswith("ORDRULE:")
            else raw_id_pre
        )
        _custom_id_m = re.match(r"^([A-Z][A-Z0-9_]{1,15}):([^:@/]+)(?::([^@]+))?(?:@(\d{4}-?\d{2}-?\d{2}))?$", raw_id_parse)
        _is_custom_doc = (
            kind in ("document", "custom_doc", "notice", "form", "guide", "ux_doc", "subsidy_notice")
            or (
                _custom_id_m is not None
                and _custom_id_m.group(1) not in ("LAW", "ORDIN", "ADMRUL", "G24", "BOKJI", "ORDANNEX", "PRESS", "EXPC", "CGM")
            )
        )
        if _is_custom_doc:
            c_src = str(r.get("src_type") or (_custom_id_m.group(1) if _custom_id_m else "DOC")).strip().upper()
            c_did = str(r.get("doc_id") or (_custom_id_m.group(2) if _custom_id_m else slug(str(r.get("title") or raw_id_pre or "doc")))).strip()
            c_sec = str(r.get("section") or r.get("art") or (_custom_id_m.group(3) if _custom_id_m and _custom_id_m.group(3) else "본문")).strip()
            c_eff = fmt_date(r.get("effective_date") or r.get("effective") or (_custom_id_m.group(4) if _custom_id_m and _custom_id_m.group(4) else ""))
            c_name = str(r.get("title") or r.get("law") or r.get("law_name") or c_did).strip()
            text = str(r.get("text") or r.get("body") or "").strip()
            if text:
                n += 1
                doc = f"{c_src}:{c_did}"
                base_key = f"{doc}/{unit_label(c_sec)}"
                seen_keys[base_key] += 1
                ukey = base_key if seen_keys[base_key] == 1 else f"{base_key}#{seen_keys[base_key]}"
                rows.append({
                    "eid": f"e{n}",
                    "kind": str(kind or "custom_doc"),
                    "src_type": c_src,
                    "doc_id": c_did,
                    "unit_key": ukey,
                    "human_key": f"{c_src}:{slug(c_name)}/{unit_label(c_sec)}",
                    "source_row_id": raw_id_pre or ukey,
                    "doc": doc,
                    "law_name": c_name,
                    "law_level": str(r.get("law_level") or kind or c_src),
                    "article": c_sec,
                    "title": c_name,
                    "unit": unit_label(c_sec),
                    "effective": c_eff,
                    "url": r.get("source_url") or r.get("url") or "",
                    "retrieved": r.get("retrieved") or c_eff,
                    "via": r.get("retrieved_via") or "custom_schema",
                    "sha": sha(text),
                    "text": text,
                    **({"org": str(r["org"]).strip()} if r.get("org") else {}),
                })
            continue

        raw_id = str(r.get("id") or "").strip()
        m_sid = _SCHEMATAG_ID_RE.match(raw_id_parse) if raw_id_parse else None
        id_src = m_sid.group(1) if m_sid else ""
        id_doc_id = m_sid.group(2) if m_sid else ""
        id_art = (m_sid.group(3) or "").strip() if m_sid else ""
        id_eff = (m_sid.group(4) or "").strip() if m_sid else ""

        norm_kind = kind
        inferred_level = r.get("law_level", "")
        if _is_law_level_kind(kind, id_src):
            if not inferred_level:
                inferred_level = str(kind)
            if kind in ("조례", "자치법규") or id_src == "ORDIN" or (kind == "규칙" and id_src != "LAW"):
                norm_kind = "ordin_article"
            elif kind in ("행정규칙", "고시", "훈령", "예규") or id_src == "ADMRUL":
                norm_kind = "admrul_article"
            else:
                norm_kind = "law_article"
        elif kind is None and m_sid and id_src in ("LAW", "ORDIN", "ADMRUL"):
            norm_kind = (
                "ordin_article" if id_src == "ORDIN"
                else ("admrul_article" if id_src == "ADMRUL" else "law_article")
            )

        if norm_kind is not None and norm_kind not in ("law_article", "ordin_article", "admrul_article"):
            skipped_kinds[str(kind)] += 1
            continue

        law_name = r.get("law_name") or r.get("law") or ""
        auto_doc_id = id_doc_id if (id_doc_id and not re.search(r"[가-힣]", id_doc_id)) else ""
        doc_id = str(
            r.get("doc_id") or r.get("law_id") or r.get("ordin_id") or r.get("rule_id") or auto_doc_id or ""
        ).strip()
        if not law_name and not doc_id:
            continue
        src_type = str(r.get("src_type") or id_src or (
            "ORDIN" if (norm_kind == "ordin_article" or r.get("ordin_id")) else
            "ADMRUL" if (norm_kind == "admrul_article" or r.get("rule_id")) else
            "LAW"
        )).upper()
        doc = f"{src_type}:{doc_id}" if doc_id else slug(law_name)
        art = article_label(r)
        if art == "조문미상" and id_art:
            art = id_art if id_art.startswith("제") else f"제{id_art}"
        eff_val = fmt_date(r.get("effective_date") or r.get("effective") or id_eff)
        for label, text in law_units(r):
            n += 1
            if doc_id:
                ul = canonical_loc(label)
                base_key = make_unit_key(src_type, doc_id, art, label)
                human_key = f"{slug(law_name)}/{art}/{ul}" if law_name else base_key
            else:
                ul = unit_label(label)
                base_key = f"{doc}/{art}/{ul}"
                human_key = base_key
            seen_keys[base_key] += 1
            ukey = base_key if seen_keys[base_key] == 1 else f"{base_key}#{seen_keys[base_key]}"
            row_out = {
                "eid": f"e{n}",
                "kind": norm_kind or "law_article",
                "unit_key": ukey,
                "human_key": human_key,
                "doc": doc,
                "law_name": law_name,
                "law_level": inferred_level,
                "article": art,
                "title": r.get("title", ""),
                "unit": ul,
                "effective": eff_val,
                "url": r.get("source_url") or r.get("url") or "",
                "retrieved": r.get("retrieved", ""),
                "via": r.get("retrieved_via", ""),
                "sha": sha(text),
                "text": text,
            }
            if doc_id:
                row_out["doc_id"] = doc_id
                row_out["src_type"] = src_type
            if raw_id:
                row_out["source_row_id"] = raw_id
            if r.get("mst"):
                row_out["mst"] = str(r["mst"])
            if r.get("org"):
                row_out["org"] = str(r["org"]).strip()
            rows.append(row_out)
    if skipped_kinds:
        detail = ", ".join(f"{k} {v}건" for k, v in skipped_kinds.most_common())
        print(f"안내: 지원하지 않는 kind라 장부에 넣지 않은 행: {detail}", file=sys.stderr)
    return rows


build = build_ledger  # ledger.py 호환 별칭


def sidecar_lock_path(target_path: str | Path) -> Path:
    """inode 교체(os.replace)와 무관하게 유지되는 외부 사이드카 락 경로를 반환한다."""
    p = Path(target_path)
    if p.name.endswith(".lock"):
        return p
    return p.parent / f".{p.name}.lock"


def _thread_lock_for(path: Path) -> threading.RLock:
    key = str(path.resolve())
    with _THREAD_LOCKS_GUARD:
        lk = _THREAD_LOCKS.get(key)
        if lk is None:
            lk = threading.RLock()
            _THREAD_LOCKS[key] = lk
        return lk


@contextlib.contextmanager
def file_lock(lock_path: str | Path, *, shared: bool = False) -> Iterator[None]:
    """재진입 안전(re-entrant) 크로스플랫폼 파일 락(POSIX fcntl.flock / Windows msvcrt + 스레드 RLock)."""
    lp = sidecar_lock_path(lock_path)
    key = str(lp.resolve())
    tlk = _thread_lock_for(lp)
    with tlk:
        state = _THREAD_LOCK_STATE.get(key)
        if state is not None and state[0] > 0:
            # 동일 스레드 재진입: 새 fd를 열면 POSIX flock이 자기 자신과 교착되므로 기존 fd를 재사용한다
            existing_fh, was_excl = state[1], state[2]
            if not shared and not was_excl and existing_fh is not None and _fcntl is not None:
                _fcntl.flock(existing_fh.fileno(), _fcntl.LOCK_EX)
                state[2] = True
            state[0] += 1
            try:
                yield
            finally:
                state[0] -= 1
            return

        fh = None
        try:
            if not shared:
                lp.parent.mkdir(parents=True, exist_ok=True)
            elif not lp.parent.exists():
                yield
                return
            try:
                fh = open(lp, "a+b")
            except OSError:
                if shared:
                    yield
                    return
                raise
            if _fcntl is not None:
                mode = _fcntl.LOCK_SH if shared else _fcntl.LOCK_EX
                _fcntl.flock(fh.fileno(), mode)
                _THREAD_LOCK_STATE[key] = [1, fh, not shared]
                try:
                    yield
                finally:
                    _THREAD_LOCK_STATE.pop(key, None)
                    _fcntl.flock(fh.fileno(), _fcntl.LOCK_UN)
            elif _msvcrt is not None and not shared:  # pragma: no cover - Windows
                fh.seek(0)
                _msvcrt.locking(fh.fileno(), _msvcrt.LK_LOCK, 1)
                _THREAD_LOCK_STATE[key] = [1, fh, True]
                try:
                    yield
                finally:
                    _THREAD_LOCK_STATE.pop(key, None)
                    fh.seek(0)
                    _msvcrt.locking(fh.fileno(), _msvcrt.LK_UNLCK, 1)
            else:
                _THREAD_LOCK_STATE[key] = [1, fh, not shared]
                try:
                    yield
                finally:
                    _THREAD_LOCK_STATE.pop(key, None)
        finally:
            if fh is not None:
                try:
                    fh.close()
                except OSError:
                    pass


def resolve_active_version_dir(versions_dir: str | Path) -> tuple[str, Path] | None:
    """ACTIVE 포인터 파일을 읽어 경로 이탈(../, 절대경로)을 차단한 버전 폴더를 반환한다."""
    root = Path(versions_dir)
    active = root / "ACTIVE"
    if not active.exists():
        return None
    ver = active.read_text(encoding="utf-8").strip()
    if not ver:
        return None
    if (
        ver in (".", "..")
        or "/" in ver
        or "\\" in ver
        or Path(ver).is_absolute()
        or ".." in Path(ver).parts
    ):
        raise ValueError(f"안전하지 않은 ACTIVE 버전 식별자(경로 이탈 차단): {ver!r}")
    root_resolved = root.resolve()
    cand = (root / ver).resolve()
    if cand.parent != root_resolved:
        raise ValueError(f"안전하지 않은 ACTIVE 버전 경로(루트 이탈 차단): {ver!r}")
    return ver, root / ver


def iter_jsonl(
    path: str | Path | None,
    *,
    allow_missing: bool = False,
    recover_corrupt: bool = False,
) -> Iterator[dict[str, Any]]:
    """대용량 JSONL(.jsonl / .jsonl.gz)을 메모리 일괄 적재 없이 한 줄씩 스트리밍 파싱한다.

    기본값 allow_missing=False로 오타 경로 무음 빈 처리를 차단하며,
    recover_corrupt=True일 때는 크래시 등으로 깨진 줄을 건너뛰고 복구한다.
    """
    if path is None or path == "":
        return
    p = Path(path)
    if not p.exists():
        if allow_missing:
            return
        raise FileNotFoundError(f"JSONL 파일을 찾을 수 없습니다: {p}")
    lp = sidecar_lock_path(p)
    lock_ctx = file_lock(lp, shared=True) if lp.exists() else contextlib.nullcontext()
    opener = (
        (lambda fp: gzip.open(fp, "rt", encoding="utf-8", errors="replace" if recover_corrupt else "strict"))
        if p.suffix == ".gz"
        else (lambda fp: open(fp, encoding="utf-8", errors="replace" if recover_corrupt else "strict"))
    )
    with lock_ctx:
        corrupt_warned = 0
        corrupt_suppressed = 0
        with opener(p) as fh:
            for lineno, line in enumerate(fh, 1):
                s = line.strip()
                if not s:
                    continue
                try:
                    obj = json.loads(s)
                except json.JSONDecodeError:
                    if not recover_corrupt:
                        raise
                    if corrupt_warned < 20:
                        corrupt_warned += 1
                        sys.stderr.write(f"[citation_guard] 손상된 JSONL 줄 건너뜀 ({p}:{lineno})\n")
                    else:
                        corrupt_suppressed += 1
                    continue
                if isinstance(obj, dict):
                    yield obj
                elif not recover_corrupt:
                    raise ValueError(f"JSONL 행이 JSON 객체(dict)가 아닙니다 ({p}:{lineno})")
        if corrupt_suppressed:
            sys.stderr.write(f"[citation_guard] 추가 손상 줄 {corrupt_suppressed}건 경고 생략 ({p})\n")


def load_jsonl(
    path: str | Path | None,
    *,
    allow_missing: bool = False,
    recover_corrupt: bool = False,
) -> list[dict[str, Any]]:
    return list(iter_jsonl(path, allow_missing=allow_missing, recover_corrupt=recover_corrupt))


load = load_jsonl  # ledger.py 호환 별칭


def use_utf8_stdio() -> None:
    """파이프·파일로 넘길 때도 입출력을 UTF-8로 고정한다(한국어 Windows 기본값 CP949에서는 '—'·'₩'·MCP 문장이 깨진다)."""
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8")


def atomic_write_text(path: str | Path, content: str) -> Path:
    """임시 파일 + fsync + os.replace로 원자적으로 텍스트 파일을 기록한다."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.parent / f".{p.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    with file_lock(sidecar_lock_path(p), shared=False):
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write(content)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, p)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass
    return p


def atomic_write_jsonl(path: str | Path, rows: Iterable[dict[str, Any]]) -> Path:
    """사이드카 배타 락 아래 줄 단위 스트리밍 + fsync + os.replace로 원자적 JSONL 쓰기를 수행한다."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.parent / f".{p.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    with file_lock(sidecar_lock_path(p), shared=False):
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                for r in rows:
                    fh.write(json.dumps(r, ensure_ascii=False) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, p)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass
    return p


def _quarantine_corrupt_tail(target: Path, bad_bytes: bytes, offset: int) -> None:
    if not bad_bytes:
        return
    corrupt_path = target.with_name(target.name + ".corrupt")
    ts = datetime.now(_KST).isoformat(timespec="seconds")
    header = f"# quarantined_at={ts} offset={offset} bytes={len(bad_bytes)}\n".encode("utf-8")
    with open(corrupt_path, "ab") as cfh:
        cfh.write(header + bad_bytes + (b"" if bad_bytes.endswith(b"\n") else b"\n"))
        cfh.flush()
        os.fsync(cfh.fileno())


def _is_json_object_line(raw: bytes) -> bool:
    try:
        return isinstance(json.loads(raw.decode("utf-8")), dict)
    except ValueError:
        return False


def append_jsonl_locked(path: str | Path, rec: dict[str, Any]) -> None:
    """외부 사이드카 배타 락(.<name>.lock) + 불완전 꼬리 복구(ftruncate) 후 원자적으로 1줄 추가한다."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    payload = (json.dumps(rec, ensure_ascii=False) + "\n").encode("utf-8")
    with file_lock(sidecar_lock_path(p), shared=False):
        mode = "r+b" if p.exists() else "w+b"
        with open(p, mode) as fh:
            end_pos = fh.seek(0, os.SEEK_END)
            if end_pos > 0:
                # 마지막 개행 여부 및 마지막 비공백 줄의 유효 JSON 여부를 검사해 반쪽 줄을 격리·절단
                read_len = min(end_pos, 262144)
                base_off = end_pos - read_len
                fh.seek(base_off)
                chunk = fh.read(read_len)
                if not chunk.endswith(b"\n"):
                    last_nl = chunk.rfind(b"\n")
                    cut_off = (base_off + last_nl + 1) if last_nl >= 0 else (0 if base_off == 0 else end_pos)
                    if cut_off < end_pos:
                        fh.seek(cut_off)
                        bad = fh.read(end_pos - cut_off)
                        if _is_json_object_line(bad):
                            # Hand-edited or merged file: only the final newline is missing.
                            fh.write(b"\n")
                            end_pos += 1
                        else:
                            _quarantine_corrupt_tail(p, bad, cut_off)
                            fh.truncate(cut_off)
                            end_pos = cut_off
                        fh.flush()
                        os.fsync(fh.fileno())
                if end_pos > 0:
                    read_len2 = min(end_pos, 262144)
                    base_off2 = end_pos - read_len2
                    fh.seek(base_off2)
                    chunk2 = fh.read(read_len2)
                    stripped = chunk2.rstrip(b"\r\n")
                    prev_nl = stripped.rfind(b"\n")
                    if prev_nl >= 0 or base_off2 == 0:
                        line_start = (base_off2 + prev_nl + 1) if prev_nl >= 0 else 0
                        last_line = stripped[prev_nl + 1:] if prev_nl >= 0 else stripped
                        if last_line.strip():
                            try:
                                parsed = json.loads(last_line.decode("utf-8"))
                                if not isinstance(parsed, dict):
                                    raise ValueError("not dict")
                            except Exception:
                                fh.seek(line_start)
                                bad = fh.read(end_pos - line_start)
                                _quarantine_corrupt_tail(p, bad, line_start)
                                fh.truncate(line_start)
                                fh.flush()
                                os.fsync(fh.fileno())
                                end_pos = line_start
            fh.seek(0, os.SEEK_END)
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())


def _bigrams_of_norm(norm_text: str) -> set[str]:
    if len(norm_text) < 2:
        return {norm_text} if norm_text else set()
    return {norm_text[i:i + 2] for i in range(len(norm_text) - 1)}


_DIGIT_EDGE_RE = re.compile(r"^[0-9]|[0-9]$")
_HIST_LEAD_RE = re.compile(r"신설|개정|삭제|시행일|종전")


def _ellipsis_crosses_sentence(norm_text: str, pieces: list[str]) -> bool:
    """생략한 자리에 문장 끝('다.')이 들어가야만 조각이 이어지면 True."""
    pat = r"(?:(?!다\.).)*?".join(re.escape(p) for p in pieces)
    return len(pieces) > 1 and re.search(pat, norm_text) is None


def _pieces_on_digit_boundary(spaced_text: str, pieces: list[str]) -> bool:
    """공백을 살린 원문에서 조각을 순서대로 찾되, 숫자 중간에서 시작하거나 끝나는 위치는 인정하지 않는다."""
    pos = 0
    for p in pieces:
        pat = r"\s*".join(re.escape(ch) for ch in p)
        # Ledger text may glue the next item number to a figure ('100분의 502. 그 밖에'), so item marks are boundaries too.
        if re.match(r"[0-9]", p):
            pat = r"(?:(?<![0-9])(?<![0-9][,.])|(?=[1-9][0-9]?\.(?![0-9])))" + pat
        if re.search(r"[0-9]$", p):
            pat += r"(?:(?![0-9]|[,.][0-9])|(?=[1-9][0-9]?\.(?![0-9])))"
        m = re.compile(pat).search(spaced_text, pos)
        if m is None:
            return False
        pos = m.end()
    return True


class EvidenceLedger:
    """근거 장부: 사전 캐싱된 정규화 원문과 2-gram 역인덱스로 고속 대조한다.

    서빙 계층(serve.FTSIndex)처럼 locate() 역인덱스가 불필요한 대량 적재 경로에서는
    build_gram_index=False로 수 GB의 2-gram 포스팅 구축을 생략한다(이후 locate() 호출 시 지연 구축).
    """

    def __init__(self, rows: Iterable[dict[str, Any]], *, build_gram_index: bool = True):
        self.rows: list[dict[str, Any]] = []
        self.by_key: dict[str, dict[str, Any]] = {}
        self.by_human_key: dict[str, dict[str, Any]] = {}
        self.by_eid: dict[str, dict[str, Any]] = {}
        self.by_article: dict[tuple[str, str], list[int]] = defaultdict(list)
        self.duplicates: list[str] = []
        self.context_only_rows: list[dict[str, Any]] = []
        self.context_only_by_key: dict[str, dict[str, Any]] = {}
        self.official_interp_rows: list[dict[str, Any]] = []
        self.official_interp_by_key: dict[str, dict[str, Any]] = {}
        self._norm_texts: list[str] = []
        self._gram_index: dict[str, list[int]] = defaultdict(list)
        self._gram_index_built: bool = False

        for r in rows:
            # 비구속 보충 컨텍스트(PRESS / context_only / non_binding=True)는 규범 대조(근-1~4)에서 완전 격리
            if is_non_binding_row(r):
                self.context_only_rows.append(r)
                uk_ctx = str(r.get("unit_key") or "")
                if uk_ctx and uk_ctx not in self.context_only_by_key:
                    self.context_only_by_key[uk_ctx] = r
                continue
            # 공식 유권해석 근거층(EXPC / CGM)은 판정 기준·그래프 주석층으로 분리해 Layer 1 원문 대조(근-1~4)와 혼입 차단
            if is_official_interp_row(r):
                self.official_interp_rows.append(r)
                uk_int = str(r.get("unit_key") or r.get("doc_key") or "")
                if uk_int and uk_int not in self.official_interp_by_key:
                    self.official_interp_by_key[uk_int] = r
                continue
            idx = len(self.rows)
            self.rows.append(r)
            uk = r["unit_key"]
            if uk in self.by_key:
                self.duplicates.append(uk)
            else:
                self.by_key[uk] = r
            hk = r.get("human_key")
            if hk and hk not in self.by_human_key:
                self.by_human_key[hk] = r
            if r.get("eid"):
                self.by_eid[r["eid"]] = r
            self.by_article[(r.get("doc", ""), r.get("article", ""))].append(idx)
            if build_gram_index:
                nt = qnorm(r.get("text", ""))
                self._norm_texts.append(nt)
                for g in _bigrams_of_norm(nt):
                    self._gram_index[g].append(idx)

        if build_gram_index:
            self._gram_index_built = True

    def _ensure_gram_index(self) -> None:
        if self._gram_index_built:
            return
        self._norm_texts = []
        self._gram_index = defaultdict(list)
        for idx, r in enumerate(self.rows):
            nt = qnorm(r.get("text", ""))
            self._norm_texts.append(nt)
            for g in _bigrams_of_norm(nt):
                self._gram_index[g].append(idx)
        self._gram_index_built = True

    def unit_for_tag(self, tag_id: str, unit_key: str | None = None) -> dict[str, Any] | None:
        """명시적 unit_key 또는 태그 ID('<문서>/<제N조>/<항·호>/<번호>[~a]')로 장부 행을 찾는다."""
        if unit_key:
            if unit_key in self.by_key:
                return self.by_key[unit_key]
            if unit_key in self.by_human_key:
                return self.by_human_key[unit_key]
        if not tag_id:
            return None
        base = tag_id.split("~")[0]
        if base in self.by_key:
            return self.by_key[base]
        if base in self.by_human_key:
            return self.by_human_key[base]
        # identity 형식('<category>::<unit_key>::<slot_key>') 지원
        if "::" in base:
            segs = base.split("::")
            if len(segs) >= 2:
                cand_uk = segs[1]
                if cand_uk in self.by_key:
                    return self.by_key[cand_uk]
                if cand_uk in self.by_human_key:
                    return self.by_human_key[cand_uk]
        parts = base.split("/")
        if len(parts) >= 3:
            key = "/".join([parts[0], parts[1], unit_label(parts[2])])
            if key in self.by_key:
                return self.by_key[key]
            if key in self.by_human_key:
                return self.by_human_key[key]
            ckey = "/".join([parts[0], parts[1], canonical_loc(parts[2])])
            if ckey in self.by_key:
                return self.by_key[ckey]
            if ckey in self.by_human_key:
                return self.by_human_key[ckey]
        if len(parts) >= 2 and parts[0].startswith("G24:"):
            key = "/".join([parts[0], unit_label(parts[1])])
            if key in self.by_key:
                return self.by_key[key]
        # schematag 행 ID('LAW:000223:제9조@20260430') 또는 조문 단위('LAW:000223/제9조') 폴백
        for cand_str in (str(unit_key or ""), base):
            if not cand_str:
                continue
            m_sid = _SCHEMATAG_ID_RE.match(cand_str)
            if m_sid and m_sid.group(3):
                art_cand = m_sid.group(3).strip()
                if not art_cand.startswith("제"):
                    art_cand = f"제{art_cand}"
                idxs = self.by_article.get((f"{m_sid.group(1)}:{m_sid.group(2)}", art_cand))
                if idxs:
                    return self.rows[idxs[0]]
            elif "/" in cand_str:
                sp = cand_str.split("/")
                if len(sp) == 2 and ":" in sp[0]:
                    idxs = self.by_article.get((sp[0], sp[1]))
                    if idxs:
                        return self.rows[idxs[0]]
        return None

    @staticmethod
    def _parse_pieces(span: str) -> tuple[list[str], str | None]:
        """생략 표기(… / ...)로 나눈 조각 목록과 무효 사유(있으면 문자열) 반환."""
        has_ellipsis = bool(ELLIPSIS_RE.search(span))
        pieces = [qnorm_quote(p) for p in ELLIPSIS_RE.split(span) if qnorm_quote(p)]
        if not pieces:
            return [], "empty"
        if has_ellipsis:
            if len(pieces) < 2:
                return [], "ellipsis_degenerate"
            if any(len(p) < MIN_ELLIPSIS_PIECE_LEN for p in pieces):
                return [], "ellipsis_too_short"
            if sum(len(p) for p in pieces) < MIN_ELLIPSIS_TOTAL_LEN:
                return [], "ellipsis_too_short"
        elif sum(len(p) for p in pieces) < 2:
            return [], "span_too_short"
        return pieces, None

    @staticmethod
    def _has_pieces(norm_text: str, pieces: list[str], raw_text: str | None = None) -> bool:
        """조각이 순서대로 원문에 있는지 본다. raw_text를 주면 숫자 중간에서 잘린 조각과 지워진 괄호까지 확인한다."""
        pos = 0
        for p in pieces:
            i = norm_text.find(p, pos)
            if i < 0:
                break
            pos = i + len(p)
        else:
            if raw_text is None or not any(_DIGIT_EDGE_RE.search(p) for p in pieces):
                return True
            return _pieces_on_digit_boundary(_norm_keep_ws(raw_text), pieces)
        # The source side drops every history-looking bracket; retry with the brackets kept.
        if raw_text is None or not any(_HIST_LEAD_RE.search(p) for p in pieces):
            return False
        return _pieces_on_digit_boundary(_norm_keep_ws(raw_text, quote_side=True), pieces)

    def _candidate_indices(self, pieces: list[str]) -> list[int]:
        """구간 내 전체 2-gram 중 가장 희소한 포스팅부터 교집합해 후보 행을 좁힌다."""
        grams: set[str] = set()
        for p in pieces:
            if len(p) >= 2:
                grams.update(_bigrams_of_norm(p))
        if not grams:
            return list(range(len(self.rows)))

        postings: list[list[int]] = []
        for g in grams:
            pst = self._gram_index.get(g)
            if not pst:
                return []
            postings.append(pst)
        postings.sort(key=len)  # 가장 희소한 2-gram부터 교집합
        cand = set(postings[0])
        for pst in postings[1:12]:
            if len(cand) <= 16:
                break
            cand.intersection_update(pst)
            if not cand:
                return []
        return sorted(cand)

    def locate(self, span: str, unit: dict[str, Any] | None) -> tuple[str, list[str]]:
        """인용 구간 하나를 장부에서 찾는다. (where, unit_keys) 반환."""
        self._ensure_gram_index()
        pieces, err = self._parse_pieces(span)
        if err is not None:
            return err, []

        if unit is not None:
            uidx = self._index_of_unit(unit)
            if uidx is not None and self._has_pieces(self._norm_texts[uidx], pieces, self.rows[uidx].get("text")):
                return "unit", [unit["unit_key"]]
            same = [
                self.rows[i]["unit_key"]
                for i in self.by_article.get((unit.get("doc", ""), unit.get("article", "")), [])
                if self._has_pieces(self._norm_texts[i], pieces, self.rows[i].get("text"))
            ]
            if same:
                return "article", same

        cand = self._candidate_indices(pieces)
        anywhere = [self.rows[i]["unit_key"] for i in cand if self._has_pieces(self._norm_texts[i], pieces, self.rows[i].get("text"))]
        if not anywhere:
            return "missing", []
        return ("elsewhere" if unit else "no_unit"), anywhere

    def _index_of_unit(self, unit: dict[str, Any]) -> int | None:
        uk = unit.get("unit_key")
        for i in self.by_article.get((unit.get("doc", ""), unit.get("article", "")), []):
            if self.rows[i]["unit_key"] == uk:
                return i
        return None


Ledger = EvidenceLedger  # ledger.py 호환 별칭


# --- 인용 구간 분해 및 v2 가드 API (칸 받침) --------------------------------------

def split_spans(q: Any) -> list[str]:
    """인용 q(문자열·리스트·⟦...⟧ 표기)를 구간 목록으로 푼다.

    기존 ledger.py의 CITE 정규식 공백 누락 버그를 수정해 ⟦...⟧ 사이 공백·줄바꿈도 모두 파싱한다.
    """
    if q is None:
        return []
    if isinstance(q, (list, tuple)):
        out: list[str] = []
        for x in q:
            out.extend(split_spans(x))
        return out
    s = str(q).strip()
    if not s:
        return []
    if "⟦" in s and "⟧" in s:
        found = [m.strip() for m in SPAN_RE.findall(s) if m.strip()]
        if found:
            return found
    return [p.strip() for p in s.split(SEP) if p.strip()]


def join_spans(q: Any) -> str:
    return SEP.join(split_spans(q))


def spans_in_text(q: Any, text: str) -> tuple[bool, list[str]]:
    """v2 호환: (전부 원문에 있나, 원문에 없는 구간 목록). 생략(…/...) 및 최소 2글자 검증 포함."""
    spans = split_spans(q)
    if not spans:
        return False, [""]
    t = qnorm(text)
    miss: list[str] = []
    for s in spans:
        pieces, err = EvidenceLedger._parse_pieces(s)
        if err is not None or not EvidenceLedger._has_pieces(t, pieces, text):
            miss.append(s)
    return not miss, miss


def quote_ok(q: Any, text: str) -> bool:
    return spans_in_text(q, text)[0]


def strip_particle(word: str) -> str:
    """한국어 어절 끝 조사를 제거하되, 2음절 미만 축소를 금지해 2음절 법률명사(허가·인가·도로·동의 등)를 보존한다."""
    w = (word or "").strip()
    if not w:
        return ""
    if w in _STANDALONE_PARTICLES:
        return ""
    if len(w) <= 2:
        return w
    cand = _PARTICLE_RE.sub("", w)
    return cand if len(cand) >= 2 else w


def _tokens(s: str | None) -> list[str]:
    toks = _WORD_TOKEN_RE.findall(s or "")
    out: list[str] = []
    for raw in toks:
        t = strip_particle(raw)
        if len(t) >= 2:
            out.append(t)
    return out


# --- 숫자+단위 토큰 대조 (기간·금액·비율) ------------------------------------------
_KO_DIGITS = {ch: i for i, ch in enumerate("영일이삼사오육칠팔구")}
_KO_SMALL = {"십": 10, "백": 100, "천": 1000}
_KO_BIG = {"만": 10 ** 4, "억": 10 ** 8, "조": 10 ** 12}
# Bounded so that a pathological digit run cannot exceed the int parsing limit.
_NUM_D = r"[0-9]{1,30}(?:,[0-9]{3}){0,8}(?:\.[0-9]{1,30})?"
_NUM_SMALL = rf"(?:(?:{_NUM_D}|[일이삼사오육칠팔구])?\s?[십백천])+(?:[0-9]+|[일이삼사오육칠팔구])?"
_NUM_PART = rf"(?:{_NUM_SMALL}|{_NUM_D}|[일이삼사오육칠팔구])"
_NUM_BODY = rf"(?:{_NUM_PART}\s?(?:[만억]|조(?=\s*원|\s*[0-9][0-9,천백십]*\s*억))\s?)+{_NUM_PART}?|{_NUM_PART}"
_QTY_UNITS: dict[str, tuple[str, int]] = {
    "원": ("원", 1), "달러": ("달러", 1),
    "퍼센트": ("율", 1), "프로": ("율", 1), "%": ("율", 1), "％": ("율", 1),
    "개월": ("월", 1), "월": ("월", 1), "년": ("월", 12),
    "주일": ("일", 7), "주": ("일", 7), "일": ("일", 1),
    "시간": ("시간", 1), "시": ("시", 1), "분": ("분", 1),
    "회": ("회", 1), "차례": ("회", 1), "번": ("회", 1),
    "명": ("명", 1), "인": ("명", 1), "세": ("세", 1), "살": ("세", 1), "배": ("배", 1),
}
_REF_NO = r"[0-9]{1,6}(?:의\s*[0-9]{1,4})?"
_QTY_RE = re.compile(
    rf"(?P<ref>(?:제\s*)?{_REF_NO}(?:\s*(?:[·,~∼-]|및|또는)\s*(?:제\s*)?{_REF_NO}){{0,30}}\s*(?:조(?!\s*원)|항|호|목|장|절)"
    r"(?:의\s*[0-9]+)?|별[표지]\s*(?:제\s*)?[0-9]+(?:\s*[·,~∼-]\s*[0-9]+)*)|"
    # Digits right after a Latin letter are names or unit marks (m2, A4), not quantities.
    r"(?P<name>[A-Za-z]+[0-9]+)|"
    rf"(?P<den>{_NUM_BODY})\s*분의\s*(?P<numer>{_NUM_BODY})|"
    rf"(?P<n>{_NUM_BODY})\s*(?P<u>" + "|".join(sorted(_QTY_UNITS, key=len, reverse=True)) + r")?|"
    r"(?P<man>만)\s*원"
)
_DATE_DOT_RE = re.compile(r"([0-9]{4})\.\s*([0-9]{1,2})\.\s*([0-9]{1,2})\.?")
# Native Korean numerals ('다섯', '열두', '스물네') are rewritten to digits before quantities are read.
_NATIVE_ONES = {w: i for i, w in enumerate("한 두 세 네 다섯 여섯 일곱 여덟 아홉".split(), 1)}
_NATIVE_TENS = {w: i * 10 for i, w in enumerate("열 스물 서른 마흔 쉰 예순 일흔 여든 아흔".split(), 1)}
_NATIVE_NOUNS = {"하나": 1, "둘": 2, "셋": 3, "넷": 4}
_NATIVE_VALUE = {"": 0, **_NATIVE_ONES, **_NATIVE_TENS, **_NATIVE_NOUNS, "스무": 20, "석": 3, "넉": 4}
_NATIVE_TENS_ALT = "|".join(_NATIVE_TENS)
_NATIVE_LONG_ONES = "다섯|여섯|일곱|여덟|아홉"
# Counters that stay unambiguous even when glued to the numeral ('두달'; not '세대', '한도', '한해').
_COUNTER_GLUED = "번|차례|명|사람|배|시간|개월|개소|개|달|살|자녀|가구|가지|군데|곳|마리|학기"
_COUNTER_SPACED = (
    _COUNTER_GLUED
    + "|세대|종류|단계|학년|분기|과목|주(?!도)|해|분|시(?![가도])|건(?!의)|대(?![가로])|장|권|부(?![가과])|통(?![과로])|"
    "쌍|필|채|척|그루|병|잔|칸|층|줄|쪽|면|회"
)
# What may follow a counter: stacked suffixes, then one closing particle or a form of the copula ('뿐이다', '까지만', '입니다').
# Anything else means the syllable belongs to a longer word ('한 번호', '세 대상').
_COUNTER_SUFFIX = (
    "이상|이하|이내|미만|초과|이전|이후|내외|안팎|남짓|전|후|마다|까지|부터|에서|에게|에|씩|당|간|째|정도|가량|쯤|동안|만큼|만|"
    "뿐|밖에|짜리|보다|처럼|조차|마저|으로|로"
)
_COUNTER_CLOSER = "의|이|가|을|를|은|는|과|와|도|나|이나|이라도|라도|이든|든|이든지|든지|및|중"
_COPULA = (
    "(?:이|였|이었)?(?:다|면|며|고|거나|라|라면|라서|란|므로|니|지만|지|자|던|든|어야|여야|어서|여서|으면|으며|으나|으므로|음)|"
    "인|인데|인지|일|일지라도|임|임을|입니다|이었|이에요|예요|이요|요|이라는|라는|이라고|라고"
)
_COUNTER_END = (
    rf"(?:{_COUNTER_SUFFIX}){{0,3}}(?:{_COUNTER_CLOSER}|{_COPULA})?(?![가-힣])|"
    r"(?:이상|이하|이내|미만|초과|마다|까지|부터|에게|에서|이며|이거나|이고)"
)
_COUNTER_GLUED_RE = re.compile(rf"(?:{_COUNTER_GLUED})(?:{_COUNTER_END})")
_COUNTER_SPACED_RE = re.compile(rf"(?:{_COUNTER_SPACED})(?:{_COUNTER_END})")
_COUNTER_END_RE = re.compile(_COUNTER_END)
_COUNTER_ALIAS = {"사람": "명", "분": "명", "달": "개월", "해": "년"}
_NATIVE_COUNT_RE = re.compile(
    r"(?<![가-힣A-Za-z0-9])(?:"
    rf"(?P<tens>{_NATIVE_TENS_ALT})(?:\s(?=[한두세네]\s|[다여일아]))?(?P<ones>하나|둘|셋|넷|{_NATIVE_LONG_ONES}|[한두세네])|"
    rf"(?P<word>하나|둘|셋|넷|{_NATIVE_LONG_ONES}|{_NATIVE_TENS_ALT}|스무|[한두세네]|[석넉](?=\s?달))"
    rf")(?P<gap>\s*)(?P<alias>(?:사람|분|달|해)(?={_COUNTER_END}))?"
)
# '백 스무 명' continues a Sino-Korean number; '만 두 살' and '인천 두 곳' do not.
_SINO_HEAD_RE = re.compile(
    r"(?:[0-9일이삼사오육칠팔구십백천]\s?[만억]|(?<![가-힣])[일이삼사오육칠팔구십]*[백천])\s*$"
)
# '신고를 한 사람' and '방화(放火)한 사람' use the verb 하다; only these left contexts make '한' + noun a count of one.
_HAN_ONE_RE = re.compile(r'''(?:^|[^가-힣\s)\]」』"'”’]|[은는이가의에한각단매당중]|가운데|마다)\s*$''')
_HAN_COUNTER_RE = re.compile(r"번|차례|명|배|시간|개|달")
# '위원회를 둘 수 있다' uses the verb 두다.
_VERB_DUL_RE = re.compile(r"\s+(?:수|때|경우|필요|것|자|곳)(?![가-힣]{2})")
_HANGUL_RE = re.compile(r"[가-힣]")
_ANY_ONE_RE = re.compile(r"(?:어느|중|가운데)\s*$")
_NATIVE_MARK = "\x02"
_QTY_CHARS = str.maketrans("０１２３４５６７８９，．", "0123456789,.") | _CIRCLED_BLANK
_CLOCK_RE = re.compile(r"([0-9]{1,2}):([0-9]{2})(?![0-9])")


def _ko_number(s: str) -> Fraction:
    """'1,000만' · '1천만' · '삼십' 같은 수 표기를 값으로 바꾼다."""
    total = section = Fraction(0)
    cur: Fraction | None = None
    for tok in re.findall(rf"{_NUM_D}|[가-힣]", s):
        if tok in _KO_DIGITS:
            cur = Fraction(_KO_DIGITS[tok])
        elif tok in _KO_SMALL:
            section += (Fraction(1) if cur is None else cur) * _KO_SMALL[tok]
            cur = None
        elif tok in _KO_BIG:
            total += (section + (cur or 0) or Fraction(1)) * _KO_BIG[tok]
            section, cur = Fraction(0), None
        else:
            cur = Fraction(tok.replace(",", ""))
    return total + section + (cur or 0)


def _native_count(m: re.Match[str]) -> str:
    """고유어 수 후보 하나를 숫자로 바꾼다. 수가 아닌 낱말이면 그대로 돌려준다."""
    text, before = m.string, m.string[max(0, m.start() - 20):m.start()]
    word, gap, alias = m.group("ones") or m.group("word"), m.group("gap"), m.group("alias") or ""
    rest = m.end("gap")
    if _SINO_HEAD_RE.search(before) or text.startswith("째", rest):
        return m.group(0)
    if word in _NATIVE_NOUNS:
        # '어느 하나' means any one of a list, not a count.
        if not _COUNTER_END_RE.match(text, m.start("gap")) or (word == "하나" and _ANY_ONE_RE.search(before)):
            return m.group(0)
        if word == "둘" and _VERB_DUL_RE.match(text, m.start("gap")):
            return m.group(0)
        return f"{_NATIVE_MARK}{_NATIVE_VALUE[m.group('tens') or ''] + _NATIVE_VALUE[word]}{gap}{alias}"
    # These syllables are also ordinary words ('신고를 한', '세(稅)', '열(熱)', '네'), so a counter must follow.
    vague = not m.group("tens") and word in ("한", "세", "네", "열")
    if vague or not gap:
        glued = not gap and not m.group("tens") and len(word) == 1
        if not (_COUNTER_GLUED_RE if glued else _COUNTER_SPACED_RE).match(text, rest):
            return m.group(0)
    if not _HANGUL_RE.match(text, rest) or text[rest] in "십백천만억":
        return m.group(0)
    if word == "한" and vague and not _HAN_COUNTER_RE.match(text, rest) and not _HAN_ONE_RE.search(before):
        return m.group(0)
    if word == "한" and vague and text.startswith("개인", rest):  # '한 개인' is a person
        return m.group(0)
    if word == "세" and vague and re.search(r"[0-9]\s*$", before):  # '5 세 분' is an age
        return m.group(0)
    return f"{_NATIVE_MARK}{_NATIVE_VALUE[m.group('tens') or ''] + _NATIVE_VALUE[word]}{_COUNTER_ALIAS.get(alias, '')}"


def _native_to_digits(s: str) -> str:
    """'다섯 명'·'두 자녀'·'둘 이상'을 '5명'·'2자녀'·'2 이상'으로 바꾼다. 바꾼 수 앞에는 표시 문자를 둔다."""
    return _NATIVE_COUNT_RE.sub(_native_count, s)


def _quantities(text: Any, *, lenient: bool) -> set[tuple[Fraction, str, Fraction]]:
    """글에서 (환산한 수, 단위, 적힌 수)를 뽑는다. 조문 번호는 뺀다. lenient는 '삼십일' 같은 한글 수까지 뽑는다."""
    s = _norm_keep_ws(str(text or "")).translate(_QTY_CHARS)
    if lenient:
        s = _native_to_digits(s)
    s = _CLOCK_RE.sub(lambda m: m.group(1) + "시" + ("" if m.group(2) == "00" else m.group(2) + "분"), s)
    s = _DATE_DOT_RE.sub(r"\1년 \2월 \3일 ", s)
    out: set[tuple[Fraction, str, Fraction]] = set()
    for m in _QTY_RE.finditer(s):
        if m.group("ref") or m.group("name"):
            continue
        if m.group("man"):
            out.add((Fraction(10 ** 4), "원", Fraction(10 ** 4)))
            continue
        if m.group("den"):
            den = _ko_number(m.group("den"))
            if den:
                ratio = _ko_number(m.group("numer")) / den
                out.add((ratio, "율", ratio))
            continue
        body, unit = m.group("n").strip(), m.group("u") or ""
        if not re.search(r"[0-9]", body):
            scaled = re.search(r"[십백천만억]", body)
            if not (unit == "원" and scaled) and not lenient:
                continue
            if lenient and not unit and scaled and body[-1] == "일":
                # '삼십일 이내' means thirty days, not a bare thirty-one.
                body, unit = body[:-1], "일"
            if not unit or not (scaled or unit in ("년", "개월", "주일")):
                continue
        name, factor = _QTY_UNITS.get(unit, ("", 1))
        num = _ko_number(body)
        if not unit and s[m.start() - 1:m.start()] == _NATIVE_MARK:
            name = "개수"
        out.add((num / 100 if name == "율" else num * factor, name, num))
    return out


def numbers_supported(value: Any, quote: Any) -> bool:
    """값에 든 수(기간·금액·비율)가 모두 인용에 있는지 본다. 한쪽에 단위가 없으면 적힌 수만 비교한다."""
    want = _quantities(value, lenient=False)
    if not want:
        return True
    have = _quantities(quote, lenient=True)
    return all(
        # A native count without a listed unit ('두 자녀') may back '2자녀' or '2명', but not '2년'.
        any(
            (n == hn and u == hu) or ((not u or not hu or (hu == "개수" and u == "명")) and raw == hraw)
            for hn, hu, hraw in have
        )
        for n, u, raw in want
    )


def _native_token_in(tok: str, digits: str) -> bool:
    """'2자녀'·'20세' 같은 낱말이 인용의 고유어 수('두 자녀'·'스무 살')와 같은 수인지 본다."""
    m = re.match(r"([0-9]+)(.*)", tok)
    if m is None:
        return False
    # A plain counter may differ ('2개' for '둘', '20세' for '스무 살'); any other noun must match.
    noun = "" if re.fullmatch(rf"(?:{_COUNTER_SPACED}|세)", m.group(2)) else re.escape(m.group(2))
    return re.search(rf"{_NATIVE_MARK}{m.group(1)}(?![0-9]){noun}", digits) is not None


def text_supported(value: Any, quote: str, need: float = 0.6) -> bool:
    """글 칸: 값의 수가 모두 인용에 있고, 낱말(2자 이상, 조사 제거) 중 need 비율 이상이 인용에 있으면 받침."""
    raw_s = str(value or "").strip()
    if not raw_s:
        return True
    if not numbers_supported(raw_s, quote):
        return False
    qn = qnorm(quote).lower()
    toks = _tokens(raw_s)
    if not toks:
        norm_val = qnorm(raw_s).lower()
        return (norm_val in qn) if norm_val else True
    hit = sum(1 for t in toks if qnorm(t).lower() in qn)
    if hit / len(toks) < need and re.search(r"[0-9]", raw_s):
        digits = _WS_RE.sub("", _native_to_digits(_norm_keep_ws(quote))).lower()
        if _NATIVE_MARK in digits:
            hit = sum(1 for t in toks if qnorm(t).lower() in qn or _native_token_in(qnorm(t).lower(), digits))
    return hit / len(toks) >= need


ALLOWED_CODES: dict[str, frozenset[str]] = {
    "benefit.period": frozenset({"ONCE", "MONTH", "QUARTER", "YEAR", "USE", "EVENT", "OTHER_CYCLE", "UNK"}),
    "benefit.amount_form": frozenset({"FIXED", "CAP", "RATE", "ACTUAL", "DELEGATED", "NONE", "UNK"}),
    "benefit.kind": frozenset({
        "CASH", "KIND", "VOUCHER", "SERVICE", "EXEMPT", "THIRD_PAY", "LOAN", "FACILITY", "STATUS", "PERMIT", "INFO"
    }),
    "apply_duty.kind": frozenset({
        "신고(의무)", "신청(의무)", "신청(임의)", "제출·보고", "통지", "납부·반납", "기타"
    }),
    "delegation.to_norm": frozenset({
        "대통령령", "총리령", "부령", "총리령·부령", "조례",
        "규칙", "규칙(지자체·기관)", "행정규칙", "고시·훈령", "행정규칙(고시·훈령·예규)", "기타"
    }),
    "delegation.matter_type": frozenset({
        "기준·요건", "절차·서식", "범위·대상", "금액·수수료", "조직·운영", "기타"
    }),
    "recipient.v": frozenset({
        "본인", "자녀", "배우자", "부모·조부모", "가구 전체", "기타 가구원", "사업체", "단체·기관", "불명"
    }),
    "groups.axis": frozenset({
        "보훈", "장애", "한부모·조손", "저소득 자격", "다문화·탈북",
        "임신·출산", "학생", "농어업", "기타", "없음"
    }),
}

_USAGE_QUOTA_MONTH_RE = re.compile(
    r"(?:월|매월|매달)\s*(?:최대\s*|최소\s*|약\s*)?\d+(?:[.,]\d+)?(?:\s*[~∼-]\s*\d+(?:[.,]\d+)?)?\s*(?:시간|회)"
)
_USAGE_QUOTA_YEAR_RE = re.compile(
    r"(?:연|년|매년|해마다)\s*(?:최대\s*|최소\s*|약\s*)?\d+(?:[.,]\d+)?(?:\s*[~∼-]\s*\d+(?:[.,]\d+)?)?\s*(?:시간|회)"
)

CODE_CUES: dict[str, dict[str, str]] = {
    "benefit.period": {
        "MONTH": r"월|매달|매월",
        "YEAR": r"연|년|매년|해마다",
        "QUARTER": r"분기",
        "ONCE": r"1회|한\s*번|일시|최초",
        "EVENT": r"때|경우|발생|시|마다",
        "USE": r"이용|사용|시간|회|마다|월|연",
        "OTHER_CYCLE": r"격년|반기|격주|매주|주\s*\d+|2년|3년|주기|마다",
    },
    "benefit.amount_form": {
        "FIXED": r"\d|원",
        "RATE": r"%|퍼센트|비율|할인|감면",
        "CAP": r"이내|한도|최대|범위|까지|초과",
        "ACTUAL": r"실비|실제|소요|비용",
        "DELEGATED": r"정하는|공고|고시|따름|따라",
        "NONE": r".*",
    },
    "benefit.kind": {
        "CASH": r"지급|원|수당|급여|금|장려|보조",
        "KIND": r"물품|현물|제공|지원|키트|기기|용품",
        "VOUCHER": r"이용권|바우처|카드|쿠폰|상품권",
        "EXEMPT": r"감면|면제|할인|경감|공제",
        "THIRD_PAY": r"대납|대신\s*(?:내|납부|지급|부담)|보험료|본인\s*부담|자부담",
        "LOAN": r"대출|융자|대부|보증|대여",
        "SERVICE": r"서비스|지원|제공|상담|교육|치료|돌봄|방문|프로그램|검사|진료|훈련",
        "FACILITY": r"시설|이용|입소|쉼터|센터",
        "STATUS": r"자격|인정|지정|등록|발급",
        "PERMIT": r"허가|승인|면허",
        "INFO": r"정보|안내|알림|제공",
    },
    "apply_duty.kind": {
        "신고(의무)": r"신고",
        "신청(의무)": r"신청|허가|승인|인가|등록|받아야",
        "신청(임의)": r"신청|허가|승인|인가|등록|받아야|받으려|하려|제출",
        "제출·보고": r"제출|보고",
        "통지": r"통지|통보|알려|알리|공고|고시|열람",
        "납부·반납": r"납부|반납|반환|환수|내야",
        "기타": r".*",
    },
}


def _code_ok(key: str, code: str, quote: str) -> bool:
    allowed = ALLOWED_CODES.get(key)
    if allowed is not None and code not in allowed:
        return False
    text = quote or ""
    if key == "benefit.period":
        # 혜-2: '월 132시간', '연 10회' 등 이용 한도만 있는 인용에서 MONTH/YEAR 오분류를 차단
        if code == "MONTH":
            text = _USAGE_QUOTA_MONTH_RE.sub("", text)
        elif code == "YEAR":
            text = _USAGE_QUOTA_YEAR_RE.sub("", text)
    cue = CODE_CUES.get(key, {}).get(code)
    if cue is None:
        return allowed is not None
    return re.search(cue, text) is not None


def field_support(cell: str, value: dict[str, Any] | None, q: Any) -> list[str]:
    """채운 칸 중 인용에서 받쳐지지 않거나 허용 enum을 벗어난 칸 이름 목록(인-1·인-2)."""
    quote = " ".join(split_spans(q))
    miss: list[str] = []
    v = value or {}
    if cell in ("g24.cond.groups", "groups"):
        ax = v.get("axis")
        if ax and ax not in ALLOWED_CODES["groups.axis"]:
            miss.append("axis")
        for i, it in enumerate(v.get("list") or []):
            if not text_supported(it, quote, need=0.75):
                miss.append(f"list[{i}]")
    elif cell in ("g24.benefit", "benefit"):
        kinds = v.get("kind") or []
        for k in (kinds if isinstance(kinds, list) else [kinds]):
            if not _code_ok("benefit.kind", str(k), quote):
                miss.append(f"kind:{k}")
        for f in ("period", "amount_form"):
            c = v.get(f)
            if c is not None and c != "":
                sc = str(c)
                if sc not in ALLOWED_CODES["benefit." + f]:
                    miss.append(f)
                elif sc not in ("UNK", "NONE") and not _code_ok("benefit." + f, sc, quote):
                    miss.append(f)
        for f in ("desc", "period_text"):
            if v.get(f) and not text_supported(v[f], quote, need=0.4):
                miss.append(f)
    elif cell in ("g24.cond.recipient", "recipient"):
        rv = v.get("v")
        if rv and str(rv) not in ALLOWED_CODES["recipient.v"]:
            miss.append("v")
    elif cell == "apply_duty":
        if v.get("kind") and not _code_ok("apply_duty.kind", str(v["kind"]), quote):
            miss.append("kind")
        # trigger is a paraphrased 20-char summary, so only its numbers are checked.
        for f, need in (("duty_holder", 0.6), ("receiver", 0.5), ("deadline", 0.6), ("cond", 0.5), ("trigger", 0.0)):
            if v.get(f) and not text_supported(v[f], quote, need=need):
                miss.append(f)
    elif cell == "delegation":
        to_val = v.get("to_norm") or v.get("to")
        if to_val and str(to_val) not in ALLOWED_CODES["delegation.to_norm"]:
            miss.append("to_norm" if "to_norm" in v else "to")
        if v.get("matter_type") and str(v["matter_type"]) not in ALLOWED_CODES["delegation.matter_type"]:
            miss.append("matter_type")
        if v.get("from_body") and not text_supported(v["from_body"], quote, need=0.5):
            miss.append("from_body")
    else:
        spec = get_schema_spec(cell)
        if spec:
            raw_fields = spec.get("fields") or []
            if isinstance(raw_fields, dict):
                field_defs = [
                    {**fobj, "name": fname}
                    for fname, fobj in raw_fields.items()
                    if isinstance(fobj, dict)
                ]
            elif isinstance(raw_fields, list):
                field_defs = [fobj for fobj in raw_fields if isinstance(fobj, dict)]
            else:
                field_defs = []
            for fdef in field_defs:
                fname = str(fdef.get("name") or "")
                if not fname or fname in ("q", "cite", "note") or fname not in v or v[fname] in (None, ""):
                    continue
                ftype = fdef.get("type")
                fval = v[fname]
                if ftype == "enum" or isinstance(fdef.get("enum"), list):
                    allowed_vals = {str(x) for x in (fdef.get("values") or fdef.get("enum") or [])}
                    if allowed_vals and str(fval) not in allowed_vals:
                        miss.append(fname)
                elif fdef.get("skip_cite_check") or fdef.get("generated") or fdef.get("from_source") is False:
                    continue
                elif ftype in ("integer", "number") and not isinstance(fval, bool):
                    if not numbers_supported(fval, quote):
                        miss.append(fname)
                elif ftype == "string":
                    need = float(fdef.get("support_need", 0.5))
                    if need > 0 and not text_supported(fval, quote, need=need):
                        miss.append(fname)
                elif ftype == "array" and isinstance(fval, list):
                    item_spec = fdef.get("items") or {}
                    if item_spec.get("type") == "enum" or isinstance(item_spec.get("enum"), list):
                        allowed_vals = {str(x) for x in (item_spec.get("values") or item_spec.get("enum") or [])}
                        for idx, elem in enumerate(fval):
                            if allowed_vals and str(elem) not in allowed_vals:
                                miss.append(f"{fname}[{idx}]")
                    elif item_spec.get("type") == "string":
                        need = float(fdef.get("support_need", 0.5))
                        for idx, elem in enumerate(fval):
                            if need > 0 and not text_supported(elem, quote, need=need):
                                miss.append(f"{fname}[{idx}]")
            fdef_by_name = {str(fd.get("name") or ""): fd for fd in field_defs}
            subquotes = spec.get("subquotes") or {}
            if isinstance(subquotes, dict):
                for target_f, sq_cfg in subquotes.items():
                    if not isinstance(sq_cfg, dict):
                        continue
                    sq_f = str(sq_cfg.get("field") or "").strip()
                    if not sq_f:
                        continue
                    t_val = str(v.get(target_f) or "").strip()
                    sq_val = str(v.get(sq_f) or "").strip()
                    if t_val and sq_cfg.get("required_when_filled", True):
                        if not sq_val:
                            if sq_f not in miss:
                                miss.append(sq_f)
                        else:
                            if sq_cfg.get("must_be_in_q", True) and not spans_in_text(sq_val, quote)[0]:
                                if sq_f not in miss:
                                    miss.append(sq_f)
                            t_def = fdef_by_name.get(target_f) or {}
                            if t_def.get("type") == "string" and not isinstance(t_def.get("enum"), list):
                                if not text_supported(t_val, sq_val, need=0.5):
                                    if target_f not in miss:
                                        miss.append(target_f)
            guards_block = spec.get("guards")
            if isinstance(guards_block, dict) and guards_block.get("required_subquotes"):
                compiled_g = compile_declarative_guards(spec)
                for sq in compiled_g["required_subquotes"]:
                    if not _match_when(v, sq.get("when")):
                        continue
                    sq_f = sq["field"]
                    target_f = sq.get("for_field")
                    sq_val = str(v.get(sq_f) or "").strip()
                    t_val = str(v.get(target_f) or "").strip() if target_f else ""
                    must_have = sq["required"] or (bool(t_val) and sq["required_when_filled"])
                    if must_have and not sq_val:
                        if sq_f not in miss:
                            miss.append(sq_f)
                    elif sq_val and sq["must_be_in_q"] and not spans_in_text(sq_val, quote)[0]:
                        if sq_f not in miss:
                            miss.append(sq_f)
                    elif sq_val and target_f and t_val:
                        t_def = fdef_by_name.get(target_f) or {}
                        need = sq.get("support_need")
                        if (
                            need
                            and t_def.get("type") == "string"
                            and not isinstance(t_def.get("enum"), list)
                            and not text_supported(t_val, sq_val, need=float(need))
                        ):
                            if target_f not in miss:
                                miss.append(target_f)
    return miss


# --- 차기 재태깅용 결정론 스키마 검증기 (deadline_fee_appeal v1.1 · expc_holding v2.0) ---

_DFA11_CAT_SUBS: dict[str, frozenset[str]] = {
    "기한": frozenset({"처리기간", "신청·신고기한", "제출·보완·납부기한", "유효·갱신기간"}),
    "수수료": frozenset({"수수료(금액)", "수수료(면제·감면)", "수수료(위임·기준)"}),
    "불복": frozenset({"이의신청", "행정심판", "심사청구·재심사"}),
}
_DFA11_FEE_NON_FEE = re.compile(
    r"가산금|연체료|연체금|과태료|이행강제금|변상금|과징금|벌금|범칙금|"
    r"포상금|장려금|보상금|보조금|지원금|출연금|부담금|분담금|"
    r"징수비용|징수교부금|교부금|대행하여\s*징수|대행업자.{0,20}지급|"
    r"추징|환수|부정한\s*방법|감경\s*대상에서\s*제외|감면\s*대상에서\s*제외"
)
_DFA11_FEE_METHOD = re.compile(
    r"전자수입증지|수입증지|분납|분할\s*납부|계좌\s*이체|신용카드|현금으로\s*납부|납부\s*방법"
)
_DFA11_FEE_DOMAIN = re.compile(
    r"수수료|사용료|이용료|관람료|입장료|수강료|대여료|검사료|임대료|점용료|주차요금|요금|증명|열람|발급"
)
_DFA11_DUR_NOT_DEADLINE = re.compile(
    r"(?:이후|이상|초과|미만|부터|마다)\s*$|"
    r"\d+\s*년에\s*\d+\s*회|연\s*\d+\s*회|월\s*\d+\s*회|분기\s*\d+\s*회|매년\s*\d+\s*회|"
    r"이내에\s*\d+\s*(?:일|월|개월|년)\s*이내"
)
_DFA11_DUNNING_MIXED = re.compile(
    r"(?:기간|기한)을\s*붙인\s*독촉장|독촉장을\s*(?:발부|발급).*?(?:(?:기간|기한)을\s*붙인|납부(?:기간|기한))"
)
_DFA11_INSTALLMENT_DEFERRAL = re.compile(
    r"분할\s*납부|분납|납부\s*유예|징수\s*유예|납기\s*유예|유예\s*기간"
)
_DFA11_PROVISO_SPLIT = re.compile(r"(?:\.\s*|\s+)(?:다만|단,)\s*")
_DFA11_DELINQUENCY = re.compile(r"납부하지\s*아니한|완납하지\s*아니한|체납한|미납한|기일\s*내에\s*납부하지")
_DFA11_NONPROC = re.compile(r"착공|상환|융자|대출|반복하여\s*.*부과|인사청문")
_DFA11_REAPPLY_BAN = re.compile(r"재신청.{0,25}(?:할\s*수\s*없|불가|제한|금지)|(?:불가|제한|금지).{0,20}재신청")
_DFA11_CITIZEN_RETURN = re.compile(
    r"(?:임차인|사용자|수탁자|대여자|이용자|차용인)(?:은|는).{0,60}반환(?:하여야|해야|한다)"
)
_DFA11_FEE_REFUND = re.compile(r"반환|과오납|환불|되돌려")
_DFA11_FEE_EXEMPT_CUE = re.compile(r"면제|감면|감경|무료")
_DFA11_FEE_STUB_INTRO = re.compile(r"다음\s*각\s*호(?:의\s*어느\s*하나)?에\s*해당하는")
_DFA11_ITEM_ENUM_CUE = re.compile(r"(?:^|\s|\.|>)1\.\s|제1호")
_DFA11_FEE_BARE_PRED = re.compile(
    r"^(?:수수료|사용료|이용료|요금)(?:등)?(?:을|를|의)?"
    r"(?:\s*\d+(?:\.\d+)?%|\s*100분의\s*\d+|\s*전액|\s*일부)?"
    r"(?:을|를)?\s*(?:면제|감면|감경|감액)(?:한다|할\s*수\s*있다|하여야\s*한다)[.\s]*$"
)
_DFA11_AGENCY_PROC_SUBJ = re.compile(
    r"(?:고지서|통지서|허가증|증명서|등록증)\s*(?:발급|발부|교부)|"
    r"(?:보상금|지원금|장려금|보조금|수당|청구금액|환급금).{0,10}지급|"
    r"(?:환불|환급|과오납\s*반환)$|"
    r"처리결과.{0,10}(?:통보|통지)|"
    r"(?:사용료|요금|수수료)\s*고지$"
)
_DFA11_AGENCY_INTERNAL_SUBMIT = re.compile(
    r"^(?:[①-⑳]\s*)?(?:시장|군수|구청장|도지사|특별시장|광역시장|특별자치시장|특별자치도지사)(?:은|는)\s+"
    r".{0,90}(?:도지사|시장|장관|의회)에게\s*제출"
)
_DFA11_APPLY_CUE = re.compile(r"신청|신고|청구|등록|허가|승인|지정|접수")
_DFA11_APPEAL_IN_APPLY = re.compile(
    r"불복(?:이\s*있는|하는|하여)|이의\s*신청(?:을|은|할)|행정\s*심판(?:을|은|을\s*청구)|심사\s*청구(?:를|는|할)"
)
_DFA11_AGENCY_EX_OFFICIO_REVIEW = re.compile(
    r"(?:시장|군수|구청장|도지사|특별시장|광역시장|특별자치시장|특별자치도지사|기관장|장관)(?:은|는)\s+"
    r"[^.]{0,50}재심사(?:를|을)\s*요구할\s*수\s*있다"
)
_DFA11_CITIZEN_APPEAL_CUE = re.compile(
    r"이의(?:가|를)\s*있는|불채택\s*통지를\s*받은|신청인|청구인|당사자|민원인"
)
_DFA11_VALID_CUE = re.compile(
    r"유효\s*기간|갱신|지정\s*기간|위탁\s*기간|허가\s*기간|사용\s*기간|임대\s*기간|대부\s*기간|"
    r"등록\s*기간|인증\s*기간|면허\s*기간|존속\s*기간|재지정|재위탁|유효하며|유효하다"
)
_DFA11_START_END_DATE = re.compile(r"(?:종료일|만료일|마감일)\s*$")
_DFA11_START_FIXED_DATE = re.compile(r"^(?:매년\s*)?\d{1,2}월\s*\d{1,2}일(?:\s*까지)?$")
_DFA11_START_COND_ONLY = re.compile(r"(?:경우|경우에|경우에는|때에는)\s*$")
_DFA11_START_BASIS_ONLY = re.compile(r"기준으로\s*$")
_DFA11_START_ANCHOR = re.compile(r"부터|로부터|기산|다음\s*날|익일|이전|전\s*까지|전날|전일|날\s*이내|시\s*이내|후\s*\d+|경과한\s*날")


def validate_deadline_fee_appeal_v11(
    item: dict[str, Any],
    source_text: str,
) -> list[dict[str, str]]:
    """조례·법령 기한·수수료·불복 v1.1 결정론 검증기.

    기산점 추론(WRONG_VALUE)과 복합조문·비대상 혼동(WRONG_KIND/NON_TARGET)을 원천 차단한다.
    반환값: [{"code": ..., "field": ..., "detail": ...}] (빈 리스트면 통과).
    """
    issues: list[dict[str, str]] = []
    if not isinstance(item, dict):
        return [{"code": "invalid_item", "field": "item", "detail": "항목이 dict가 아님"}]

    def add(code: str, field: str, detail: str) -> None:
        issues.append({"code": code, "field": field, "detail": detail})

    cat = str(item.get("category") or "").strip()
    sub = str(item.get("sub_kind") or "").strip()
    subj = str(item.get("subject") or "").strip()
    dur = str(item.get("duration") or "").strip()
    q_dur = str(item.get("q_duration") or "").strip()
    sp = str(item.get("start_point") or "").strip()
    q_sp = str(item.get("q_start_point") or "").strip()
    fee = str(item.get("fee_amount") or "").strip()
    fex = str(item.get("fee_exemption") or "").strip()
    q_fee = str(item.get("q_fee") or "").strip()
    cond = str(item.get("condition") or "").strip()
    q = str(item.get("q") or "").strip()

    # 1. 기본 인용 및 대분류·세부유형 정합
    if len(q) < 15:
        add("short_quote", "q", "인용 q가 15자 미만")
    elif len(q) > 150:
        add("quote_too_long", "q", f"인용 q가 150자 초과({len(q)}자)")
    if len(q) >= 15 and not spans_in_text(q, source_text)[0]:
        add("quote_not_in_source", "q", "인용 q가 원문에 없음")

    if cat not in _DFA11_CAT_SUBS:
        add("invalid_category", "category", f"허용되지 않은 대분류: {cat}")
    elif sub not in _DFA11_CAT_SUBS[cat]:
        add("category_sub_kind_mismatch", "sub_kind", f"대분류({cat})와 세부유형({sub}) 불일치")

    if not subj:
        add("missing_subject", "subject", "subject 누락")
    elif len(subj) > 25:
        add("subject_too_long", "subject", "subject 25자 초과")
    if cond and len(cond) > 30:
        add("condition_too_long", "condition", "condition 30자 초과")

    # 2. q_start_point 원문 서브쿼트 의무화 + 기산점 추론·종료일·조건절 오기 차단
    if sp:
        if not q_sp:
            add("missing_q_start_point", "q_start_point", "start_point가 채워졌으나 q_start_point 서브쿼트가 비어 있음")
        else:
            if not spans_in_text(q_sp, source_text)[0]:
                add("q_start_point_not_in_source", "q_start_point", "q_start_point가 원문에 그대로 없음")
            if q and not spans_in_text(q_sp, q)[0]:
                add("q_start_point_not_in_q", "q_start_point", "q_start_point가 인용 q 안에 포함되지 않음")
            if not text_supported(sp, q_sp, need=0.6):
                add("start_point_not_in_subquote", "start_point", "start_point가 q_start_point 원문으로 받쳐지지 않음(추론 의심)")
        if _DFA11_START_FIXED_DATE.search(sp):
            add("fake_start_point_fixed_date", "start_point", f"고정 날짜는 기산점이 아님: {sp}")
        if _DFA11_START_END_DATE.search(sp) and not _DFA11_START_ANCHOR.search(sp):
            add("fake_start_point_end_date", "start_point", f"종료일/만료일을 기산점으로 오기: {sp}")
        if _DFA11_START_COND_ONLY.search(sp) and not _DFA11_START_ANCHOR.search(q_sp or sp):
            add("fake_start_point_condition", "start_point", f"단순 조건절을 기산점으로 오기: {sp}")
        if _DFA11_START_BASIS_ONLY.search(sp) and not _DFA11_START_ANCHOR.search(q_sp or sp):
            add("fake_start_point_basis_date", "start_point", f"작성·산정 기준 시점을 기산점으로 오기: {sp}")
    elif q_sp:
        add("orphan_q_start_point", "q_start_point", "start_point가 비어 있는데 q_start_point가 채워짐")

    # 3. q_duration 서브쿼트 및 비기한/복합독촉장 차단
    if dur:
        if not q_dur:
            add("missing_q_duration", "q_duration", "duration이 채워졌으나 q_duration 서브쿼트가 비어 있음")
        else:
            if not spans_in_text(q_dur, source_text)[0]:
                add("q_duration_not_in_source", "q_duration", "q_duration이 원문에 그대로 없음")
            if q and not spans_in_text(q_dur, q)[0]:
                add("q_duration_not_in_q", "q_duration", "q_duration이 인용 q 안에 포함되지 않음")
            if not text_supported(dur, q_dur, need=0.6):
                add("duration_not_in_subquote", "duration", "duration이 q_duration으로 받쳐지지 않음")
        if _DFA11_DUR_NOT_DEADLINE.search(dur):
            add("duration_not_deadline", "duration", f"임계값·주기·복합기한은 단일 절차기한이 아님: {dur}")
    elif q_dur:
        add("orphan_q_duration", "q_duration", "duration이 비어 있는데 q_duration이 채워짐")

    # 4. q_fee 서브쿼트 및 비수수료·납부방식·분납 차단
    if fee or fex:
        if not q_fee:
            add("missing_q_fee", "q_fee", "fee_amount/fee_exemption이 채워졌으나 q_fee 서브쿼트가 비어 있음")
        else:
            if not spans_in_text(q_fee, source_text)[0]:
                add("q_fee_not_in_source", "q_fee", "q_fee가 원문에 그대로 없음")
            if q and not spans_in_text(q_fee, q)[0]:
                add("q_fee_not_in_q", "q_fee", "q_fee가 인용 q 안에 포함되지 않음")
            if fee and not text_supported(fee, q_fee, need=0.5):
                add("fee_amount_not_in_subquote", "fee_amount", "fee_amount가 q_fee로 받쳐지지 않음")
            if fex and not text_supported(fex, q_fee, need=0.5):
                add("fee_exemption_not_in_subquote", "fee_exemption", "fee_exemption이 q_fee로 받쳐지지 않음")
    elif q_fee:
        add("orphan_q_fee", "q_fee", "수수료 칸이 비어 있는데 q_fee가 채워짐")

    blob = f"{subj} {q}"
    # 5. 교차 필드 격리 및 도메인·복합조문 가드
    if cat == "기한":
        if not dur:
            add("missing_duration", "duration", "기한 항목에 duration 누락")
        if fee or fex:
            add("cross_field_fee_in_deadline", "fee_amount", "기한 항목에 수수료 필드 혼입")
        if _DFA11_DUNNING_MIXED.search(q):
            add("compound_dunning_mixed", "q", "독촉장 발부기한과 납부기한이 단일 항목에 혼합됨")
        q_parts = _DFA11_PROVISO_SPLIT.split(q, maxsplit=1)
        q_target_clause = q_parts[0]
        if len(q_parts) > 1 and q_dur and not spans_in_text(q_dur, q_parts[0])[0]:
            q_target_clause = q_parts[1]
        if _DFA11_INSTALLMENT_DEFERRAL.search(subj) or _DFA11_INSTALLMENT_DEFERRAL.search(q_target_clause):
            add(
                "installment_or_deferral_not_deadline",
                "sub_kind",
                "분할납부 허용기간·납부/징수 유예기간은 절차 기한(제출·보완·납부기한 등)이 아님",
            )
        if _DFA11_NONPROC.search(blob):
            add("non_procedural_deadline", "q", "착공·대출상환·반복부과 등 비절차 기한")
        if _DFA11_REAPPLY_BAN.search(blob):
            add("reapply_ban_not_deadline", "sub_kind", "재신청 금지/제한 기간은 신청기한이 아님")
        if sub == "신청·신고기한" and not _DFA11_APPLY_CUE.search(q):
            add("apply_kind_missing_cue", "sub_kind", "신청·신고기한 q에 신청·신고 단서 없음")
        if sub == "신청·신고기한" and _DFA11_APPEAL_IN_APPLY.search(q):
            add(
                "appeal_misclassified_as_deadline",
                "category",
                "불복·이의신청·행정심판·심사청구 기한은 기한/신청·신고기한이 아니라 불복 대분류로 추출해야 함",
            )
        if sub == "제출·보완·납부기한" and _DFA11_DELINQUENCY.search(q):
            add("delinquency_not_deadline", "sub_kind", "체납·미납 요건절은 납부기한이 아님")
        if (
            sub == "제출·보완·납부기한"
            and _DFA11_AGENCY_PROC_SUBJ.search(subj)
            and not re.search(r"제출|보완|납부|입금|반납", subj)
        ):
            add(
                "agency_action_not_submit_deadline",
                "sub_kind",
                f"행정기관 발급·고지·지급·환불·처리결과 통보는 제출·보완·납부기한이 아니라 처리기간임: {subj}",
            )
        if sub == "제출·보완·납부기한" and _DFA11_AGENCY_INTERNAL_SUBMIT.search(q):
            add(
                "agency_internal_submit_not_citizen_deadline",
                "sub_kind",
                "행정기관장의 상급기관·의회 제출 의무는 민원인 제출·보완·납부기한이 아니라 처리기간임",
            )
        if sub == "처리기간" and _DFA11_CITIZEN_RETURN.search(q):
            add("citizen_return_not_processing", "sub_kind", "임차인·사용자 물품 반환은 행정기관 처리기간이 아님")
        if sub == "유효·갱신기간" and not _DFA11_VALID_CUE.search(q):
            add("validity_kind_missing_cue", "sub_kind", "유효·갱신기간 q에 유효·갱신 단서 없음")

    elif cat == "수수료":
        if dur or sp:
            add("cross_field_deadline_in_fee", "duration", "수수료 항목에 기한/기산점 혼입")
        if sub in ("수수료(금액)", "수수료(위임·기준)") and not fee:
            add("missing_fee_amount", "fee_amount", f"{sub} 항목에 fee_amount 누락")
        if sub == "수수료(면제·감면)" and not fex:
            add("missing_fee_exemption", "fee_exemption", "수수료(면제·감면) 항목에 fee_exemption 누락")
        if (
            sub == "수수료(면제·감면)"
            and _DFA11_FEE_STUB_INTRO.search(q)
            and not _DFA11_ITEM_ENUM_CUE.search(q)
            and _DFA11_FEE_BARE_PRED.search(fex)
        ):
            add(
                "fee_exemption_stub_without_items",
                "fee_exemption",
                "면제·감면 대상 각 호 없이 도입문구('다음 각 호...')만 단독 인용함",
            )
        if (
            sub == "수수료(면제·감면)"
            and _DFA11_FEE_REFUND.search(f"{subj} {fex} {q}")
            and not _DFA11_FEE_EXEMPT_CUE.search(f"{subj} {fex}")
        ):
            add("fee_refund_not_exemption", "sub_kind", "수수료 반환·과오납 환불 규정은 면제·감면이 아님")
        if _DFA11_FEE_NON_FEE.search(blob):
            add("non_fee_charge", "category", "가산금·과태료·포상금·대행지급 등 비수수료 항목")
        if _DFA11_FEE_METHOD.search(f"{fee} {q_fee}"):
            add("fee_payment_method_not_amount", "fee_amount", "전자수입증지·분납 등 납부방식은 수수료 금액·기준이 아님")
        if not _DFA11_FEE_DOMAIN.search(blob):
            add("fee_missing_domain_cue", "category", "수수료·사용료 도메인 단서 누락")

    elif cat == "불복":
        if fee or fex:
            add("cross_field_fee_in_appeal", "fee_amount", "불복 항목에 수수료 필드 혼입")
        if not re.search(r"이의|행정심판|심사청구|재심사|불복|재결", blob):
            add("appeal_missing_cue", "sub_kind", "불복 항목에 이의신청·행정심판·재심사 단서 없음")
        if _DFA11_AGENCY_EX_OFFICIO_REVIEW.search(q) and not _DFA11_CITIZEN_APPEAL_CUE.search(q):
            add(
                "agency_internal_review_not_appeal",
                "category",
                "행정기관장이 직권으로 요구하는 재심사는 민원인 불복절차가 아님",
            )

    # Cycle 20: central LAW/ADMRUL long-tail guards (no-regression verified).
    # Cycle 35: ordinance lane-D precision guards (기-18 ~ 기-21).
    seen_codes = {i["code"] for i in issues}
    for extra in law_scope_guards_v20(item) + ordin_scope_guards_v35(item, source_text):
        if extra["code"] not in seen_codes:
            issues.append(extra)
            seen_codes.add(extra["code"])
    return issues


# ---------------------------------------------------------------------------
# Cycle 20 (lane A follow-up): central LAW/ADMRUL deterministic guards for
# deadline_fee_appeal_v11 (g_law_v11 + R2 long-tail extensions).
# Every rule below was replayed on the previously audited OK/L items (ordinance
# C10 105 items, central-law B-7 R1/R2 OK/L items, lane D ordinance pass cache)
# and kept only when it blocked 0 of them (no-regression rule 감-4).
# ---------------------------------------------------------------------------
_C20_AGENCY_ACTOR = (
    r"(?:관계\s*행정기관|지정행정기관|소속기관|지방자치단체|행정기관|평가기관|전문기관|"
    r"담당부서|처리부서|관리기관|위탁기관|전담기관|인증기관|심사기관|"
    r"경찰관서|소방기관|등록관청|허가관청|처분청|감독관청|관서)"
    r"(?:의\s*장|장)?|"
    r"(?:[가-힣·ㆍ]{0,12})?(?:장관|청장|처장|원장|총장|본부장|"
    r"시장|군수|구청장|도지사|특별시장|광역시장|특별자치시장|특별자치도지사|"
    r"교육감|위원장|심판원장|관서장|공관장|세무서장|소장|국장|과장|실장|팀장|감사담당관)|"
    r"[가-힣]{0,12}위원회|감정단|징계의결\s*요구권?자|징계등\s*의결을\s*요구한\s*자|"
    r"건강보험공단|국민건강보험공단|근로복지공단|국민연금공단|공단"
)
_C20_AGENCY_TOPIC_RE = re.compile(rf"(?:^|[\s,①-⑳])(?:{_C20_AGENCY_ACTOR})(?:등)?(?:은|는)\s")
_C20_AGENCY_ACTION_VERB_RE = re.compile(
    r"통보|통지|확정|송부|발급|발부|교부|결정|처리|고시|공고|지급|환불|환급|"
    r"실시|수립|작성|검토|회신|집행|알려|보정을\s*명|배부|보완을\s*요청"
)
_C20_CENTRAL_ACTOR_RE = re.compile(r"(?:장관|청장|처장|위원회|감정단|공단)(?:등)?(?:은|는)\s$")
_C20_CENTRAL_ONLY_VERB_RE = re.compile(r"제출|요구|보고")
_C20_PRIVATE_ACTOR_EXCLUDE_RE = re.compile(
    r"(?:주관연구(?:개발)?기관|위탁연구기관|공동연구기관|협약.{0,6}기관|양성기관|"
    r"교육기관|연구기관|학교법인|대학|사업자|시행자|법인|단체|신청인|청구인|피신청인|등록사용자|수탁자|수탁기관)"
    r"(?:의\s*장)?(?:등)?(?:은|는)\s"
)
_C20_NEXT_PRIVATE_TOPIC_RE = re.compile(
    r"[,，]\s*[^,，]{0,15}(?:신청인|청구인|피신청인|사업자|등록자|허가받은\s*자|의무자)(?:은|는)\s"
)
_C20_INTERNAL_DISTRIB_RE = re.compile(r"(?:위원장|위원)(?:과|및|와)?.{0,15}에게\s*배부")
_C20_GRANT_PAYOUT_SUBJ_RE = re.compile(r"(?:지원금|보조금|보상금|장려금|포상금)\s*(?:지원|지급)(?:\s*시기)?$")
_C20_DEEMED_SERVICE_RE = re.compile(r"(?:도달|송달|통지|통보)(?:된|한)\s*것으로\s*본다|간주한다")
_C20_DUR_HAS_VALUE_RE = re.compile(
    r"\d|[일이삼사오육칠팔구십]\s*(?:일|개월|월|년|주)|즉시|지체\s*없이|말일|말까지|연말|월말|분기말|다음\s*날|익일|당일|"
    r"종료일|만료일|정기|매년|매월|매분기|매주|해당\s*연도|그\s*날|곧바로|기간\s*중|전날|전일|개시\s*전"
)
_C20_FEE_CONCRETE_RE = re.compile(r"\d[\d,\.]*\s*(?:원|만원|천원|백원|억원|달러|%|퍼센트)|별표|무료|면제|분의\s*\d+")
_C20_FEE_DELEGATION_RE = re.compile(
    r"(?:대통령령|총리령|부령|규칙|조례|고시|훈령|예규|장관|청장|처장|원장|위원회|실비의\s*범위)"
    r".{0,25}(?:정하(?:는|여)|정한|따른다|내야|납부|수수료)|"
    r"정한\s*금액|승인을\s*받아\s*정한|(?:기준|항목|건|종류)별$"
)
_C20_FEE_CAP_IN_QUOTE_RE = re.compile(r"초과할\s*수\s*없|이내(?:로|에서)|범위\s*내|범위에서|이하(?:로|의)|넘을\s*수\s*없")
_C20_FEE_CAP_IN_VAL_RE = re.compile(r"초과|이하|이내|범위|상한|한도|최대|미만|넘")
_C20_APPEAL_FILE_RE = re.compile(
    r"(?:이의\s*신청|이의\s*제기|이의를\s*신청|이의를\s*제기|행정\s*심판|심사\s*청구)"
    r"(?:을|를)?\s*(?:할\s*수\s*있|하여야|해야|한다|제기|청구)|"
    r"이의가\s*있(?:는|을)\s*(?:때|경우|자)|재심을\s*청구"
)
_C20_APPEAL_RECEIVED_RE = re.compile(
    r"(?:이의\s*신청|이의\s*제기|행정\s*심판|심사\s*청구)(?:을|를|서?를)?\s*(?:받은|접수한|제출받은)"
)
_C20_APPEAL_AGENCY_PROC_RE = re.compile(
    r"(?:(?:이의\s*신청|이의\s*제기|행정\s*심판|심사\s*청구)(?:을|를|서?를)?\s*(?:받은|접수한|제출받은)\s*(?:때|경우|날)|"
    r"그\s*이의\s*신청일부터\s*\d+\s*(?:일|월|개월|주)\s*이내).{0,50}"
    r"(?:조치|결정|처리|통지|통보|회신|기각|인용|심의|검토)"
)
_C20_DISCIPLINE_REQUESTER_REVIEW_RE = re.compile(r"징계(?:등\s*)?의결\s*(?:을\s*)?요구(?:권)?자.{0,40}(?:가볍다고|재심사|재심)")
_C20_APPLY_NON_APPLY_SUBJ_RE = re.compile(
    r"(?:소명|의사의?\s*통지|의사\s*통지|통보|보고|반납|이행|회신|개최\s*요구|보완\s*요구)$"
)
_C20_APPLY_NOISE_NOUNS_RE = re.compile(
    r"등록\s*사용자|등록증|허가증|신고\s*필증|지정서|승인서|자격증|"
    r"(?:조정|허가|등록|신고|지정|승인|인증)신청서를\s*(?:송달|접수|제출)?\s*받은"
)
_C20_APPLY_POS_CUE_RE = re.compile(r"신청서.{0,30}제출|신청|신고|청구|등록|허가|승인|지정|재지정|재인증|갱신|출원|응시")
_C20_SENT_SPLIT_RE = re.compile(r"(?<=[.다])\s+|\n+")


def _c20_target_sentence(q: str, q_dur: str) -> str:
    sents = [s.strip() for s in _C20_SENT_SPLIT_RE.split(q or "") if s.strip()]
    if q_dur:
        for s in sents:
            if q_dur in s:
                return s
    return q


def _c20_has_agency_subject(sent: str) -> bool:
    for m in _C20_AGENCY_TOPIC_RE.finditer(sent):
        prefix = sent[max(0, m.start() - 10) : m.end()]
        if _C20_PRIVATE_ACTOR_EXCLUDE_RE.search(prefix):
            continue
        after = sent[m.end() :]
        nxt = _C20_NEXT_PRIVATE_TOPIC_RE.search(after)
        clause = after[: nxt.start()] if nxt else after
        if _C20_AGENCY_ACTION_VERB_RE.search(clause):
            return True
        # Submit/request verbs count only for central-level actors; local heads
        # (시장·군수·원장) submitting upward stay valid 제출 deadlines in ordinances.
        if _C20_CENTRAL_ACTOR_RE.search(m.group(0)) and _C20_CENTRAL_ONLY_VERB_RE.search(clause):
            return True
    return False


# ---------------------------------------------------------------------------
# Cycle 35: ordinance lane-D (ordin_deadline_v11) precision guards.
# Built from the 8 true-H patterns of the lane-D 163-item full audit (§4-5).
# Replayed on lane-D 163 audited items and B-7 R1/R2 audited OK/L items:
# 0 OK/L newly blocked (감-4). Patterns are generic wording, never ordinance ids.
# ---------------------------------------------------------------------------
# Event-anchored relative deadline: at least one content word before the anchor.
_C35_DUR_EVENT_ANCHOR_RE = re.compile(
    r"[가-힣A-Za-z0-9]{2,}\s*(?:이?전|(?:유효|임차|계약|사용|허가|면허|지정|존속)기간)까지$"
)
# 기-18: officers inside one local government (fund officer, division head,
# participating officials) are not citizens; their submit duty is internal.
_C35_INTERNAL_OFFICER_RE = re.compile(
    r"(?:기금운용관|기금관리관|총괄기금관리관|분임[가-힣]{0,4}관|"
    r"소관\s*부서의?\s*장|담당\s*부서의?\s*장|관계\s*부서의?\s*장|"
    r"관계\s*공무원|소속\s*공무원|담당\s*공무원)(?:은|는|이|가)\s"
)
# 기-18: a head of local government remitting collected money to the treasury bank.
_C35_TREASURY_REMIT_RE = re.compile(
    r"(?:시장|군수|구청장|도지사|교육감)(?:은|는)\s.{0,60}?(?:납부받은|징수한|수납한).{0,30}?"
    r"(?:금융기관|금고)에\s*(?:납부|납입|예치|입금)"
)
# 기-19: an inspection checklist item ('… 이행 여부') under a 지도·점검 article.
_C35_INSPECTION_TITLE_RE = re.compile(r"^\s*제\d+조(?:의\d+)?\s*[(（][^)）]*지도\s*[·ㆍ]?\s*점검[^)）]*[)）]")
_C35_INSPECTION_ITEM_RE = re.compile(r"(?:이행|처리|준수|적정\s*재활용)\s*여부")
# 기-20: agent fees paid by the government to a delegated professional.
_C35_AGENT_FEE_RE = re.compile(
    r"업무\s*대행\s*수수료|(?:조사|검사|확인|감리)(?:\s*업무)?의?\s*대행\s*수수료"
)
# 기-21: private bank fee waivers arranged as a taxpayer benefit.
_C35_BANK_BENEFIT_RE = re.compile(
    r"(?:금융기관|금고|은행).{0,20}협의.{0,30}수수료\s*(?:면제|감면|우대)|"
    r"(?:대출\s*)?금리\s*인하.{0,10}수수료\s*(?:면제|감면|우대)"
)


def _c35_source_context(q: str, source_text: str, back: int = 80) -> str:
    """Return the source text from `back` chars before q through q's end."""
    if not q or not source_text:
        return q or ""
    head = q[:20]
    pos = source_text.find(head)
    if pos < 0:
        return q
    # Stop at the nearest enclosing item/paragraph boundary before q.
    window = source_text[max(0, pos - back) : pos]
    cut = max(window.rfind(c) for c in ("①", "②", "③", "④", "⑤", "⑥", "⑦", "⑧", "⑨", "\n"))
    if cut >= 0:
        window = window[cut:]
    return window + source_text[pos : pos + len(q)]


def _c35_source_tail(q: str, source_text: str, ahead: int = 60) -> str:
    """Return q plus up to `ahead` chars that follow it in the source (same list item)."""
    if not q or not source_text:
        return q or ""
    pos = source_text.find(q[:20])
    if pos < 0:
        return q
    tail = source_text[pos + len(q) : pos + len(q) + ahead]
    m = re.search(r"\d+\.\s|[①-⑳]", tail)
    return q + (tail[: m.start()] if m else tail)


def ordin_scope_guards_v35(item: dict[str, Any], source_text: str = "") -> list[dict[str, str]]:
    """Cycle-35 ordinance guards for deadline_fee_appeal_v11 (기-18 ~ 기-21)."""
    issues: list[dict[str, str]] = []

    def add(code: str, field: str, detail: str) -> None:
        issues.append({"code": code, "field": field, "detail": detail})

    cat = str(item.get("category") or "").strip()
    sub = str(item.get("sub_kind") or "").strip()
    subj = str(item.get("subject") or "").strip()
    q = str(item.get("q") or "").strip()
    q_fee = str(item.get("q_fee") or "").strip()
    fex = str(item.get("fee_exemption") or "").strip()

    if cat == "기한" and sub == "제출·보완·납부기한":
        ctx = _c35_source_context(q, source_text)
        if _C35_INTERNAL_OFFICER_RE.search(ctx) or _C35_TREASURY_REMIT_RE.search(q):
            add(
                "agency_internal_submit_not_citizen_deadline",
                "sub_kind",
                "기관 내부 공무원·부서 간 제출 또는 세입 금고 납입은 민원인 제출·보완·납부기한이 아님",
            )
    elif cat == "수수료":
        title_hit = bool(_C35_INSPECTION_TITLE_RE.search(source_text or ""))
        if title_hit and _C35_INSPECTION_ITEM_RE.search(_c35_source_tail(q, source_text)):
            add("non_fee_inspection_item", "category", "지도·점검 조문의 점검 항목(이행 여부)은 수수료 규정이 아님")
        if _C35_AGENT_FEE_RE.search(f"{subj} {q_fee}"):
            add("non_fee_charge", "category", "업무대행자에게 지급하는 대행수수료는 민원 수수료가 아님")
        if _C35_BANK_BENEFIT_RE.search(f"{q} {fex}"):
            add("non_fee_bank_benefit", "category", "금융기관 협의를 통한 은행 수수료 면제 우대는 행정 수수료 면제가 아님")
    return issues


def law_scope_guards_v20(item: dict[str, Any]) -> list[dict[str, str]]:
    """Cycle-20 central LAW/ADMRUL long-tail guards for deadline_fee_appeal_v11.

    Pure function on the tagged item (no source lookup). Called from
    validate_deadline_fee_appeal_v11 so ordinance and central-law runs share it.
    """
    issues: list[dict[str, str]] = []

    def add(code: str, field: str, detail: str) -> None:
        issues.append({"code": code, "field": field, "detail": detail})

    cat = str(item.get("category") or "").strip()
    sub = str(item.get("sub_kind") or "").strip()
    subj = str(item.get("subject") or "").strip()
    dur = str(item.get("duration") or "").strip()
    q_dur = str(item.get("q_duration") or "").strip()
    fee = str(item.get("fee_amount") or "").strip()
    q_fee = str(item.get("q_fee") or "").strip()
    q = str(item.get("q") or "").strip()
    sent = _c20_target_sentence(q, q_dur)

    if cat == "기한":
        if dur and not _C20_DUR_HAS_VALUE_RE.search(dur) and not (
            # Cycle 35: ordinance event-anchored deadlines ('농기계 출고 전까지',
            # '어업면허 유효기간까지') name a concrete event, unlike a bare '이전까지'.
            sub != "처리기간" and _C35_DUR_EVENT_ANCHOR_RE.search(dur)
        ):
            add("non_value_duration", "duration", f"구체 기간 수치·기일 없는 duration: {dur}")
        if _C20_DEEMED_SERVICE_RE.search(q_dur) or _C20_DEEMED_SERVICE_RE.search(q):
            add("deemed_service_not_deadline", "sub_kind", "도달·송달 간주 기간은 절차 기한이 아님")
        if sub in ("신청·신고기한", "처리기간", "제출·보완·납부기한"):
            if _C20_APPEAL_FILE_RE.search(sent) and not _C20_APPEAL_RECEIVED_RE.search(sent):
                add("appeal_deadline_misclassified", "category", "불복·이의신청·재심 청구 기한이 기한 대분류로 오분류됨")
        if sub in ("제출·보완·납부기한", "신청·신고기한"):
            if _c20_has_agency_subject(sent):
                add("agency_internal_not_submit_or_apply", "sub_kind", f"행정·공공기관 주체 의무를 {sub}으로 오분류")
            elif sub == "제출·보완·납부기한" and _C20_INTERNAL_DISTRIB_RE.search(sent):
                add("agency_internal_not_submit_or_apply", "sub_kind", "위원장·위원 내부 배부 기한은 민원인 제출기한이 아님")
            elif sub == "제출·보완·납부기한" and _C20_GRANT_PAYOUT_SUBJ_RE.search(subj):
                add("agency_payout_not_submit_deadline", "sub_kind", f"지원금·보상금 지급 시기는 제출·보완·납부기한이 아님: {subj}")
        if sub == "신청·신고기한":
            cleaned = _C20_APPLY_NOISE_NOUNS_RE.sub("", sent)
            if _C20_APPLY_NON_APPLY_SUBJ_RE.search(subj) and not re.search(r"신청|신고|청구|등록|허가|승인|지정", subj):
                add("apply_kind_predicate_mismatch", "sub_kind", f"신청·신고 행위가 아닌 subject: {subj}")
            elif not _C20_APPLY_POS_CUE_RE.search(cleaned):
                add("apply_kind_predicate_mismatch", "sub_kind", "노이즈 명사 제거 시 신청·신고 단서 없음")
    elif cat == "수수료":
        if sub == "수수료(금액)":
            if not _C20_FEE_CONCRETE_RE.search(fee) and _C20_FEE_DELEGATION_RE.search(fee):
                add("fee_delegation_not_amount", "sub_kind", f"위임·승인 기준을 수수료(금액)로 오분류: {fee}")
            elif fee and _C20_FEE_CAP_IN_QUOTE_RE.search(q_fee) and not _C20_FEE_CAP_IN_VAL_RE.search(fee):
                add("fee_cap_modifier_dropped", "fee_amount", f"상한·범위 표현 누락: {fee}")
    elif cat == "불복":
        if _C20_APPEAL_AGENCY_PROC_RE.search(sent):
            add("appeal_processing_not_appeal", "category", "기관의 이의신청 처리기한은 불복이 아니라 기한/처리기간임")
        if _C20_DISCIPLINE_REQUESTER_REVIEW_RE.search(q):
            add("agency_internal_review_not_appeal", "category", "징계의결 요구자(기관 측)의 재심사 청구는 민원인 불복이 아님")
    return issues


# ---------------------------------------------------------------------------
# Cycle 20: apply_duty g3 post-rules (B-5 backlog).
# ---------------------------------------------------------------------------
_AD_G3_NOTICE_CONJ_RE = re.compile(r"(?:공고|고시)(?:하고|하며|하여야\s*하며)(?:\s|$)")
_AD_G3_NOTICE_EXCL_RE = re.compile(r"정하여\s*고시")
_AD_G3_PAY_PRED_RE = re.compile(r"(?:납부|반납)(?:하여야|해야)\s*(?:한다|하며|하고)")
# Predicate position only: an action verb, not a noun such as '폐업신고를 한 날'.
_AD_G3_OTHER_PRED_RE = re.compile(
    r"(?:신청|신고|제출|보고|통지|통보|공고)(?:을|를|서를)?\s*(?:하여야|해야|할\s*수\s*있|하여야\s*하며)"
)
_AD_G3_CAUSATIVE_RE = re.compile(r"(?:으로|로)\s*하여금")
_AD_G3_WS_RE = re.compile(r"\s+")


def apply_duty_g3(value: dict[str, Any], q: str) -> tuple[dict[str, Any], list[str], str]:
    """Return (fixed value, fix tags, hold code) for one apply_duty item.

    hold code is "" when the item can be kept; otherwise the caller should keep
    it out of the canonical batch until re-tagged.
    """
    v = dict(value or {})
    q = str(q or "")
    tags: list[str] = []
    kind = str(v.get("kind") or "").strip()
    dh = _AD_G3_WS_RE.sub("", str(v.get("duty_holder") or ""))
    rc = _AD_G3_WS_RE.sub("", str(v.get("receiver") or ""))

    # g3-1 (의-5 extended): '공고하고' / '고시하며' connective forms are notices.
    if kind == "기타" and _AD_G3_NOTICE_CONJ_RE.search(q) and not (_AD_G3_OTHER_PRED_RE.search(q) or _AD_G3_NOTICE_EXCL_RE.search(q)):
        v["kind"] = "통지"
        tags.append("G3_AD_u5_notice_conj")
    # g3-3 (의-1 extended): pay/return predicate wins when no other action predicate exists.
    elif (
        kind in ("기타", "제출·보고")
        and _AD_G3_PAY_PRED_RE.search(q)
        and not _AD_G3_OTHER_PRED_RE.search(q)
    ):
        v["kind"] = "납부·반납"
        tags.append("G3_AD_u1_predicate_pos")

    # g3-2: duty holder == receiver under a causative frame ('A는 B로 하여금 ... A에
    # 보내도록') means the real sender (B) was dropped. Peer-to-peer duties between
    # different offices of the same type (상호 통보) only get a review tag.
    if dh and rc and dh == rc:
        if _AD_G3_CAUSATIVE_RE.search(q):
            return v, tags, "self_loop_duty_holder_receiver"
        tags.append("G3_AD_self_loop_review")
    return v, tags, ""


# ---------------------------------------------------------------------------
# Cycle 20: gov24 shared-docs g4 sharing normalisation (cycle-19 backlog).
# ---------------------------------------------------------------------------
_G24_G4_RESIDENT_REG_RE = re.compile(r"주민등록\s*(?:표\s*)?등\s*[(（]\s*초\s*[)）]\s*본")
_G24_G4_DOCS_SECTION_RE = re.compile(r"\[구비서류\](.*?)(?=\[[^\]\n]{1,20}\]|\Z)", re.S)
_G24_G4_ALT_CHUNK_RE = re.compile(r"([^,\[\]]{0,40}?)\s*또는\s*행정정보\s*공동이용\s*(?:사전\s*)?동의서")
_G24_G4_PAREN_RE = re.compile(r"[(（]([^)）]{2,12})[)）]")
_G24_G4_PRIVATE_DOC_RE = re.compile(
    r"증명하는\s*서류|소명|입증|통장|신분증|계약서|영수증|진단서|소견서|동의서|서약서|위임장|사본"
)


def gov24_shared_docs_g4(doc: str, sharing: str, source_text: str) -> tuple[str, list[str]]:
    """Return (sharing, tags) after the cycle-19 g4 fixes for one gov24 item."""
    doc = str(doc or "")
    tags: list[str] = []
    # g4-1: '주민등록등(초)본' paren form is the resident-register copy (shared by law).
    if sharing == "불명" and _G24_G4_RESIDENT_REG_RE.search(doc):
        return "대체 가능 후보", ["G4_SD_resident_reg_paren"]
    # g4-2: [구비서류] itself offers '<doc> 또는 행정정보공동이용동의서' -> explicit sharing.
    if sharing in ("대체 가능 후보", "불명") and doc and not _G24_G4_PRIVATE_DOC_RE.search(doc):
        m = _G24_G4_DOCS_SECTION_RE.search(source_text or "")
        if m:
            core = _AD_G3_WS_RE.sub("", re.sub(r"[(（][^)）]*[)）]", "", doc))
            for chunk in _G24_G4_ALT_CHUNK_RE.findall(m.group(1)):
                flat = _AD_G3_WS_RE.sub("", chunk)
                parens = [_AD_G3_WS_RE.sub("", x) for x in _G24_G4_PAREN_RE.findall(chunk)]
                if len(core) >= 2 and (core in flat or any(core.endswith(x) for x in parens)):
                    return "공동이용 확인 명시", ["G4_SD_docs_section_consent_alt"]
    return sharing, tags


_EXPC20_ALLOWED_HOLDINGS = frozenset({"긍정", "부정", "조건부", "안내·기타"})
_EXPC20_BAD_START = re.compile(
    r"^\s*(?:다만[,，]?|단,|예를\s*들어|예컨대|예\)|안녕하십니까|귀하께서\s*(?:질의|문의)하신|가\.\s*고객님)"
)
_EXPC20_MID_CUT = re.compile(
    r"(?:판단되며|사료되며|보여지나|바라며|되나|하나|으나|이며|있으며|없으며|하고|되며|하므로|이므로|바와\s*같이|다음과\s*같이)[,\s]*$"
)
_EXPC20_LAW_INTRO_END = re.compile(
    r"(?:규정하고\s*있(?:습니다|음|음을\s*알려드림|음을\s*알려드립니다)|규정되어\s*있(?:습니다|음)|명시되어\s*있(?:습니다|음)|정하고\s*있(?:습니다|음))[.\s]*$"
)
_EXPC20_RULING_PRED = re.compile(
    r"가능|불가|허용|해당|적용|포함|대상|제외|의무|거쳐야|받아야|하여야|할\s*수\s*(?:있|없)|볼\s*수\s*(?:있|없)|보기\s*어렵|판단|사료|보임|보입니다|타당|원인무효|바람직|곤란"
)
_EXPC20_MULTI_QUERY = re.compile(
    r"질의\s*[가나다123]|답변\s*[123]|(?:^|\s)\([123]\)|(?:^|\s)[123]\.\s*질의|질문\s*[123]"
)
_EXPC20_VALID_COND_MARK = re.compile(
    r"경우|라면|다면|하면|으시면|시면|한하여|한해|때(?:에는|에|만)?|요건|전제|다만|단,|제외|예외|조건|"
    r"이상|이하|미만|초과|이내|범위|아니한|않는\s*(?:한|이상)|없는\s*한|있는\s*한|충족|"
    r"없다면|있다면|않으면|않는다면|있으면|되면|에\s*따라|여부에\s*따라|달라|한정|국한|"
    r"상태에서|중에는|내에서|이외|외의|아닌|위임|승인|허가|동의|신고|등록|제출|확보|갖춘"
)
_EXPC20_BAD_COND_END = re.compile(
    r"(?:으므로|기\s*때문에|으로써|로서|적용하여|판단됩니다|판단됨|사료됩니다|사료됨|보입니다|보임|"
    r"볼\s*수\s*있(?:습니다|음|다)|보기\s*어렵(?:습니다|다|다고)|대상이\s*될\s*수\s*있(?:습니다|음|다)|"
    r"바람직\s*합니다|바람직합니다|바람직함|여부는|가능한지|해당하는지|인지\s*여부|"
    r"알려드립니다|알려드림|답변드립니다|해당합니다|해당함|해당됨|가능합니다|불가능합니다|할\s*수\s*없(?:습니다|음|다))[.\s]*$"
)
_EXPC20_DOUBLE_NEG_POS = re.compile(
    r"(?:지급|발급|수리|등록|신청|교부|제공|청구)을?\s*거부할\s*수\s*없|"
    r"(?:대상에서\s*)?제외되는\s*것은\s*아(?:니|닙)|제외된다고\s*볼\s*수\s*없|"
    r"(?:불가|부당|위법|위반)(?:한|하다고|으로|되는)\s*(?:것은\s*아(?:니|닙)|볼\s*수\s*없|보기\s*어렵)|"
    r"(?:해당하지\s*않|적용되지\s*않|안\s*되|없는)\s*(?:것은\s*아(?:니|닙)|다고\s*볼\s*수\s*없)|"
    r"(?:문제|지장|제한)(?:가|은|이)\s*(?:없|있다고\s*볼\s*수\s*없)"
)
_EXPC20_NEG_TAIL = re.compile(
    r"할\s*수는?\s*없|불가능|불가(?:합니다|함|할\s*것)|허용되지\s*않|인정할\s*수\s*없|인정하기\s*어렵|"
    r"안\s*됩|안\s*됨|원인무효|(?:해당|포함|적용|성립)되지\s*않|해당하지\s*않|대상이\s*아(?:니|닙)|"
    r"볼\s*수는?\s*없|보기는?\s*어렵|판단하기\s*어렵|타당하지\s*않|제외됩|제외됨|의무가?\s*없|"
    r"할\s*필요가?\s*없|않아도\s*(?:됩|됨|될|무방)|하지\s*않아도|"
    r"하지\s*않는\s*것이\s*바람직|바람직하지\s*않|곤란|"
    r"(?:인|는|ㄴ|한|된)\s*것은\s*아(?:니|닙)|(?:기|기는)\s*(?:어렵|어려울|어려운|힘들)"
)
_EXPC20_POS_TAIL = re.compile(
    r"할\s*수\s*있|가능(?:합니다|함|할\s*것|한\s*것)|허용(?:됩니다|된다|됨)|"
    r"해당(?:합니다|한다|됨|함)|포함(?:됩니다|된다|됨)|적용(?:됩니다|된다|됨)|"
    r"대상(?:입니다|임)|하여야\s*(?:합니다|한다|할\s*것)|의무가?\s*있"
)
_EXPC20_TERM_DEF_TAIL = re.compile(
    r"(?:을|를)\s*(?:의미|말|뜻|가리키|지칭)(?:합니다|한다|함|"
    r"하는\s*것(?:입니다|이다|으로\s*(?:보아야\s*합니다|볼\s*수\s*있습니다|해석됩니다))?|"
    r"한다고\s*(?:할\s*것입니다|보아야\s*합니다|볼\s*수\s*있습니다))[.\s]*$"
)
_EXPC20_DEFERRAL_TAIL = re.compile(
    r"(?:판단|결정|검토)(?:할|하여야\s*할|해야\s*할)\s*사항(?:입니다|임|이다|으로\s*(?:보입니다|판단됩니다))[.\s]*$"
)
_EXPC20_CRITERIA_GUIDE = re.compile(
    r"고려하여\s*[^\.\n]{0,30}(?:정하여야|결정하여야|산정하여야)"
)
_EXPC20_RECOMMEND_TAIL = re.compile(r"권고(?:됩니다|된다|됨|합니다|드립니다)[.\s]*$")
_EXPC20_PURE_GUIDE_TAIL = re.compile(
    r"(?:안내\s*드립니다|안내드립니다|안내해\s*드립니다|"
    r"참고하시기\s*바랍니다|참고하여\s*주시기\s*바랍니다|"
    r"문의하시기\s*바랍니다|문의하여\s*주시기\s*바랍니다|확인하시기\s*바랍니다)[.\s]*$"
)
_EXPC20_BOILERPLATE_INTRO = re.compile(
    r"(?:아래와\s*같이|다음과\s*같이|과정을|내용을|사항을|절차를)\s*안내\s*(?:해\s*)?드립니다[.\s]*$|"
    r"(?:아래|다음)(?:의)?\s*(?:사항|내용|그림|표|기준|절차).{0,25}(?:참조|참고|확인)(?:하시어|하여|하시기|바랍니다)|"
    r"(?:검토|질의)\s*(?:결과|내용)(?:를|는|에\s*대하여)?\s*(?:아래와|다음과)\s*같이\s*(?:알려|회신|답변|안내)"
)
_EXPC20_BOILERPLATE_CLOSING = re.compile(
    r"(?:궁금한\s*사항|문의\s*사항|자세한\s*사항|추가로\s*궁금한).{0,60}"
    r"(?:문의하|연락하).{0,30}(?:바랍니다|답변드리겠습니다|안내해\s*드리겠습니다)[.\s]*$"
)
_EXPC20_FOOTNOTE_START = re.compile(r"^\s*(?:※|\*|참고\s*[:：\)]|\(참고\)|주\))")
_EXPC20_ENUM_LATER_START = re.compile(r"^\s*[②③④⑤⑥⑦⑧⑨⑩]")
_EXPC20_QUERY_RESTATEMENT = re.compile(
    r"(?:질의|문의)(?:하셨습니다|주셨습니다|하신\s*것으로\s*(?:이해|사료|판단)됩니다|"
    r"하신\s*내용(?:입니다|으로\s*(?:이해|사료)됩니다))[.\s]*$|"
    r"(?:관한|여부에\s*대한)\s*(?:질의|문의)(?:입니다|로\s*(?:이해|사료|보입니다))[.\s]*$|"
    r"^\s*(?:\[?질의(?:요지|내용)\]?\s*[:：]|귀하의\s*(?:질의|문의)(?:요지|내용)?(?:는|은))"
)
_EXPC20_MID_START_PREV = re.compile(
    r"(?:바라며|있으며|없으며|되며|하며|이며|하고|되고|이므로|하므로|으나|되나|지만)\s*$"
)
_EXPC20_TRUNCATED_PROVISO_END = re.compile(
    r"(?:경우에도|경우에는|경우에|때에도|때에는|더라도|하더라도|다면|라면|하면|으나|지만|므로|며|고)[,\s]*$"
)
_EXPC20_EXCL_MARKER_IN_CONCL = re.compile(
    r"(?:경우에\s*한하여|경우에\s*한해|경우에만|때에만|때에\s*한하여|범위\s*내에서만|"
    r"요건을\s*(?:모두\s*)?충족(?:하는|한)\s*경우|조건을\s*충족(?:하는|한)\s*경우|을\s*전제로\s*(?:하여|만))"
)
_EXPC20_INLINE_PROVISO = re.compile(
    r"(?:다만|단,)\s*[^\.\n]{6,}(?:경우|한하여|제외|불가|아니|않|없|제한|별도)"
)
_EXPC20_NEXT_PROVISO_STRICT = re.compile(
    r"^\s*(?:[-•·○●]\s*)?(?:다만|단,)\s*[^\.\n]{5,200}"
    r"(?:제외|불가|할\s*수는?\s*없|해당하지\s*않|적용되지\s*않|한하여|한해|경우에만|요건을\s*충족|"
    r"별도\s*(?:허가|승인|신고)|승인을\s*받아야)"
)
_EXPC20_EXCL_LIMIT_IN_COND = re.compile(
    r"(?:에\s*대해서만|에\s*한하여|에\s*한해|범위\s*내에서만|경우에만|때에만|부분에\s*대해서만|지분에\s*대해서만)"
)
_EXPC20_ADDENDUM_START = re.compile(r"^\s*(?:아울러|참고로|덧붙여|추가로)[,\s]")
_EXPC20_PRIOR_DEFERRAL = re.compile(
    r"종합\s*검토(?:해야|하여야)\s*할\s*사안|구체적인\s*(?:내역|자료|사실관계)를?\s*(?:송부|제출|확인)|"
    r"사실관계에\s*따라\s*(?:판단|결정)"
)
_EXPC20_INDIRECT_NEG_PRE = re.compile(
    r"(?:사용할\s*수\s*없|적용할\s*수\s*없|이를\s*할\s*수\s*없|불가|허용되지\s*않)"
)
_EXPC20_NON_COMPETENT = re.compile(
    r"(?:해석\s*권한이\s*없|답변(?:할|하여야\s*할)\s*(?:사항이\s*아니|권한이\s*없)|"
    r"소관\s*(?:법령|사항|업무)이\s*아니|소관이\s*아니(?:므로|어서|라)|"
    r"소관\s*(?:부처|기관)(?:인|에|에서)\s*(?:문의|질의|답변))"
)
_EXPC20_REF_TRANSITION = re.compile(r"(?:참고로|참고\s*삼아|참고적으로)[,\s]")
_EXPC20_TIMING_WH_ACTION = re.compile(
    r"(?:언제(?:까지|부터|쯤)?|몇\s*월|어느\s*시기|시기(?:는|가)\s*(?:언제|어떻게|무엇))"
    r".{0,30}(?:가능|할\s*수\s*있|해야|하여야|제출|신청|신고|청구|접수|지급|받)"
)
_EXPC20_TIMING_SCHEDULE = re.compile(
    r"(?:매년|매월|매분기|분기별|반기별|\d+\s*월\s*중|\d+\s*일\s*(?:이내|전까지|까지)|개월\s*(?:이내|전까지|까지))"
)


def _extract_title_section(source_text: str) -> str:
    """원문에 [제목] 표지가 있으면 [제목] 첫 줄을 추출한다."""
    m = re.search(r"\[제목\]\s*([^\n]+)", source_text or "")
    return m.group(1).strip() if m else ""


def _extract_answer_section(source_text: str) -> str:
    """원문에 [회답] 표지가 있으면 [회답] 본문만 잘라낸다([제목]·[질의요지] 단독 인용 차단)."""
    m = re.search(r"\[회답\]\s*", source_text or "")
    if not m:
        return source_text or ""
    rest = source_text[m.end():]
    m_end = re.search(r"\n\s*\[(?:이유|관계법령|참고)\]", rest)
    return rest[:m_end.start()] if m_end else rest


def _extract_query_section(source_text: str) -> str:
    """원문에 [질의요지] 표지가 있으면 [질의요지] 본문만 잘라낸다."""
    m = re.search(r"\[질의요지\]\s*", source_text or "")
    if not m:
        return ""
    rest = source_text[m.end():]
    m_end = re.search(r"\n\s*\[(?:회답|이유|관계법령|참고)\]", rest)
    return rest[:m_end.start()] if m_end else rest


def validate_expc_holding_v20(
    item: dict[str, Any],
    source_text: str,
    *,
    items_in_row: list[dict[str, Any]] | None = None,
) -> list[dict[str, str]]:
    """법령해석례·부처 1차 해석 결론 v2.0 결정론 검증기.

    q_conclusion_sentence 직결 서브쿼트 의무화 + 4종 명확 분류(긍정/부정/조건부/안내·기타) +
    단일 질의 1건 상한 + 극성/조건/질의요지·도입문 위생을 기계적으로 검증한다.
    """
    issues: list[dict[str, str]] = []
    if not isinstance(item, dict):
        return [{"code": "invalid_item", "field": "item", "detail": "항목이 dict가 아님"}]

    def add(code: str, field: str, detail: str) -> None:
        issues.append({"code": code, "field": field, "detail": detail})

    holding = str(item.get("holding") or "").strip()
    q_concl = str(item.get("q_conclusion_sentence") or "").strip()
    cond = str(item.get("condition") or "").strip()
    q = str(item.get("q") or "").strip()
    is_multi = bool(item.get("is_multi_query"))
    ans_body = _extract_answer_section(source_text)
    query_body = _extract_query_section(source_text)
    q_concl_pos = ans_body.find(q_concl) if (q_concl and ans_body) else -1

    # 1. 4종 분류 검증
    if holding not in _EXPC20_ALLOWED_HOLDINGS:
        add("invalid_holding", "holding", f"4종 분류(긍정|부정|조건부|안내·기타) 위반: {holding}")

    # 2. q_conclusion_sentence 직결 서브쿼트 의무화 및 비결론·질의요지·도입문 차단
    if not q_concl:
        add("missing_q_conclusion_sentence", "q_conclusion_sentence", "q_conclusion_sentence 필수 서브쿼트 누락")
    else:
        if len(q_concl) < 6:
            add("short_q_conclusion_sentence", "q_conclusion_sentence", "q_conclusion_sentence가 6자 미만")
        elif len(q_concl) > 180:
            add("long_q_conclusion_sentence", "q_conclusion_sentence", "q_conclusion_sentence가 180자 초과")
        if not spans_in_text(q_concl, source_text)[0]:
            add("q_conclusion_not_in_source", "q_conclusion_sentence", "q_conclusion_sentence가 원문에 그대로 없음")
        elif ans_body and not spans_in_text(q_concl, ans_body)[0]:
            add("q_conclusion_not_in_answer", "q_conclusion_sentence", "q_conclusion_sentence가 [회답] 본문에 없음([제목]/[질의요지] 인용 금지)")
        if q and not spans_in_text(q_concl, q)[0]:
            add("q_conclusion_not_in_q", "q_conclusion_sentence", "q_conclusion_sentence가 인용 q 안에 포함되지 않음")
        if _EXPC20_BAD_START.search(q_concl):
            add("non_conclusion_start", "q_conclusion_sentence", "인사말·예시문·단독 '다만' 단서는 결론 문장이 아님")
        if _EXPC20_FOOTNOTE_START.search(q_concl):
            add("non_conclusion_footnote_or_tip", "q_conclusion_sentence", "주석·참고 기호(※/*/참고:)로 시작하는 부가 문장은 최종 결론이 아님")
        if _EXPC20_ENUM_LATER_START.search(q_concl) and not is_multi:
            if "①" in ans_body or not re.search(r"(?:다|요|음|함|됨|임)[.\s]*$", q_concl):
                add("enum_fragment_not_conclusion", "q_conclusion_sentence", "열거 항목(②~⑩) 1개만 발췌한 단편은 최종 결론이 아님")
        if _EXPC20_MID_CUT.search(q_concl):
            add("mid_sentence_cut", "q_conclusion_sentence", "연결어미에서 끊긴 미완결 문장")
        if q_concl_pos > 0 and _EXPC20_MID_START_PREV.search(ans_body[max(0, q_concl_pos - 20):q_concl_pos]):
            add("mid_sentence_start", "q_conclusion_sentence", "앞 절(필수 전제)을 잘라내고 문장 중간부터 인용함")
        if _EXPC20_LAW_INTRO_END.search(q_concl) and not _EXPC20_RULING_PRED.search(q_concl):
            add("law_intro_not_conclusion", "q_conclusion_sentence", "단순 법령 소개 문장은 최종 결론이 아님")
        if _EXPC20_BOILERPLATE_INTRO.search(q_concl):
            add("non_conclusion_intro", "q_conclusion_sentence", "도입 안내·참조 문장('~을 안내드립니다'/'아래 사항 참조')은 최종 결론이 아님")
        if _EXPC20_BOILERPLATE_CLOSING.search(q_concl):
            add("non_conclusion_closing", "q_conclusion_sentence", "말미 문의 연락처 안내 문장은 최종 결론이 아님")
        if q_concl.endswith("?") or _EXPC20_QUERY_RESTATEMENT.search(q_concl):
            add("query_restatement_not_conclusion", "q_conclusion_sentence", "민원 질의요지 재진술 또는 의문문은 회답 결론이 아님")
        elif query_body and q_concl in query_body and not _EXPC20_RULING_PRED.search(q_concl[-25:]):
            add("query_restatement_not_conclusion", "q_conclusion_sentence", "[질의요지] 구간 문구를 회답 결론으로 오인용함")

    # 3. 기본 인용 q 검증 (단서 접속절 절단 포함)
    if len(q) < 6:
        add("short_quote", "q", "인용 q가 6자 미만")
    elif not spans_in_text(q, source_text)[0]:
        add("quote_not_in_source", "q", "인용 q가 원문에 그대로 없음")
    elif ans_body and not spans_in_text(q, ans_body)[0]:
        add("quote_not_in_answer", "q", "인용 q가 [회답] 본문에 없음")
    else:
        for sp in split_spans(q):
            sp_s = sp.strip()
            if re.match(r"^(?:다만[,，]?|단,)", sp_s) and _EXPC20_TRUNCATED_PROVISO_END.search(sp_s):
                add("truncated_proviso_span", "q", f"단서 구간이 본론 없이 접속절에서 절단됨: {sp_s[:60]}")
                break

    # 4. condition 위생 검증 (예외 '제외' 절단·배타적 한정어 누락 포함)
    if holding == "조건부":
        if not cond:
            add("missing_condition", "condition", "조건부 항목에 condition 누락")
        else:
            if len(cond) > 60:
                add("condition_too_long", "condition", "condition 60자 초과")
            if not text_supported(cond, q or q_concl, need=0.6):
                add("condition_not_in_quote", "condition", "condition이 인용 원문으로 받쳐지지 않음")
            if _EXPC20_BAD_COND_END.search(cond):
                add("bogus_condition_predicate", "condition", f"이유절·질의문·결론 서술어는 조건이 아님: {cond}")
            elif not _EXPC20_VALID_COND_MARK.search(cond):
                add("condition_missing_marker", "condition", f"조건·예외·한정 표지 없음: {cond}")
            if not re.search(r"제외|아니|않|없|불가|외의|이외|제한|단,", cond):
                if re.search(
                    re.escape(cond) + r"[^\.\n/]{0,25}(?:제외|해당하지\s*않|적용되지\s*않|대상이\s*아니|불가)",
                    q or q_concl,
                ):
                    add("condition_drops_exclusion", "condition", f"예외·제외 서술어를 잘라내어 조건 의미가 반전됨: {cond}")
            if q_concl and _EXPC20_EXCL_LIMIT_IN_COND.search(q_concl) and not re.search(r"만|한하여|한해|범위|지분|한정", cond):
                add("condition_misses_exclusive_limit", "condition", f"결론 문장의 핵심 한정 조건('~에 대해서만/~에 한하여')이 condition에서 누락됨: {cond}")
    else:
        if cond:
            add("non_conditional_has_condition", "condition", f"{holding} 항목에는 condition이 비어 있어야 함")

    # 5. 결론 문장 말미 극성 정합성 및 조건 표지어 검사(이유절 부정어·이중부정·간접부정·조건절단 고려)
    if q_concl and holding in ("긍정", "부정"):
        # 이유절('~으므로', '~기 때문에') 뒤의 최종 결론 절만 본다
        clause_parts = re.split(r"(?:으므로|기\s*때문에|바,|므로)\s*", q_concl)
        final_clause = clause_parts[-1]
        tail = final_clause[-60:]
        is_double_neg = bool(_EXPC20_DOUBLE_NEG_POS.search(final_clause))
        neg_matches = list(_EXPC20_NEG_TAIL.finditer(tail))
        pos_matches = list(_EXPC20_POS_TAIL.finditer(tail))
        neg_end = neg_matches[-1].end() if neg_matches else -1
        pos_end = pos_matches[-1].end() if pos_matches else -1

        if holding == "긍정":
            if neg_end > 0 and not is_double_neg and neg_end > pos_end:
                add("polarity_reversal_affirm_on_neg", "holding", "결론 문장 최종 서술어가 부정(간접 부정 포함)인데 긍정으로 분류됨")
            elif len(clause_parts) >= 2:
                pre_clause = " ".join(clause_parts[:-1])
                if _EXPC20_INDIRECT_NEG_PRE.search(pre_clause) and re.search(r"하여야\s*(?:합니다|한다|함|할\s*것)", final_clause):
                    add("polarity_reversal_indirect_neg", "holding", "질의 대상 불가 후 대안 제시('~사용할 수 없으므로 ~하여야 함')를 긍정으로 반전함")
        elif holding == "부정":
            if is_double_neg:
                add("polarity_reversal_deny_on_double_neg", "holding", "이중부정(긍정 결론)을 부정으로 반전함")
            elif pos_end > 0 and pos_end > neg_end:
                add("polarity_reversal_deny_on_pos", "holding", "결론 문장 최종 서술어가 긍정인데 부정으로 반전함(이유절 부정어 오인 의심)")

        # 5-2. 조건 절단 검사: 배타적 조건 표지어·같은 문장/바로 뒤 단서('다만,')가 있는데 단순 긍정/부정으로 단정
        m_excl = _EXPC20_EXCL_MARKER_IN_CONCL.search(q_concl)
        if m_excl and (not query_body or m_excl.group(0) not in query_body):
            add("missing_conditional_marker", "holding", f"결론 문장에 배타적 조건 표지어('{m_excl.group(0)}')가 있는데 단순 {holding}으로 단정함")
        elif _EXPC20_INLINE_PROVISO.search(q_concl):
            add("missing_conditional_marker", "holding", f"결론 문장 안에 단서('다만/단,') 조건이 있는데 단순 {holding}으로 단정함")
        elif q_concl_pos >= 0:
            after_concl = ans_body[q_concl_pos + len(q_concl): q_concl_pos + len(q_concl) + 220]
            if _EXPC20_NEXT_PROVISO_STRICT.search(after_concl):
                add("missing_conditional_marker", "holding", f"결론 문장 직후에 제한·예외 단서('다만/단,')가 이어지는데 단순 {holding}으로 단정함")

        # 5-3. 단순 용어·기간 정의 및 단순 안내·판단유보·기준안내·권고의 긍정/부정 오분류 차단
        if _EXPC20_TERM_DEF_TAIL.search(final_clause) and not re.search(r"아니|않|없", final_clause[-20:]):
            add(
                "term_definition_not_ruling",
                "holding",
                "단순 용어·기간 정의('~을 의미합니다/~을 말합니다')는 긍정/부정이 아니라 '안내·기타'로 분류해야 함",
            )
        elif _EXPC20_DEFERRAL_TAIL.search(final_clause):
            add(
                "simple_guidance_not_ruling",
                "holding",
                "사실관계 판단 유보('~판단할 사항입니다')는 긍정/부정이 아니라 '안내·기타'로 분류해야 함",
            )
        elif _EXPC20_CRITERIA_GUIDE.search(final_clause):
            add(
                "simple_guidance_not_ruling",
                "holding",
                "일반 기준·규모 산정 안내('~을 고려하여 정하여야 함')는 긍정/부정이 아니라 '안내·기타'로 분류해야 함",
            )
        elif _EXPC20_RECOMMEND_TAIL.search(final_clause) and not re.search(r"아니|않|없", final_clause[-20:]):
            add(
                "simple_guidance_not_ruling",
                "holding",
                "단순 권고('~권고됩니다')는 긍정/부정이 아니라 '안내·기타'로 분류해야 함",
            )
        elif _EXPC20_PURE_GUIDE_TAIL.search(final_clause) and not _EXPC20_RULING_PRED.search(final_clause):
            add(
                "simple_guidance_not_ruling",
                "holding",
                "단순 안내·참고·문의 문장은 긍정/부정이 아니라 '안내·기타'로 분류해야 함",
            )
        elif _EXPC20_ADDENDUM_START.search(q_concl) and q_concl_pos > 0 and _EXPC20_PRIOR_DEFERRAL.search(ans_body[:q_concl_pos]):
            add(
                "addendum_overrides_deferral",
                "holding",
                "본문에서 종합검토·사실관계 판단 유보로 회신했는데 부가 문장('아울러/참고로')을 근거로 단정함",
            )

        # 5-4. 시기 의문사('언제 제출이 가능한가요?') 질의에 정기·기간 창구를 안내한 회신의 무조건 긍정 오분류 차단
        if holding == "긍정" and not is_multi:
            q_target = (query_body or _extract_title_section(source_text)).strip()
            if (
                q_target
                and len(q_target) <= 180
                and _EXPC20_TIMING_WH_ACTION.search(q_target)
                and not re.search(r"여부", q_target)
                and _EXPC20_TIMING_SCHEDULE.search(q_concl)
            ):
                add(
                    "timing_wh_query_not_affirm",
                    "holding",
                    "시기 의문사 질의('언제 ~ 가능한가요?')에 정기·기간 일정을 안내한 회신을 무조건 긍정으로 오분류함(안내·기타 또는 조건부 타당)",
                )

    # 5-5. 본문 선두에 비소관·해석 권한 없음을 명시한 뒤 이어진 '참고로' 문단의 단정(긍정/부정/조건부) 오분류 차단
    if q_concl and holding in ("긍정", "부정", "조건부") and q_concl_pos > 0 and not is_multi:
        pre_ans = ans_body[:q_concl_pos]
        m_nc = _EXPC20_NON_COMPETENT.search(pre_ans)
        if m_nc and (_EXPC20_ADDENDUM_START.search(q_concl) or _EXPC20_REF_TRANSITION.search(pre_ans[m_nc.start():])):
            add(
                "non_competent_ref_not_ruling",
                "holding",
                "본문에서 소관 외·해석 권한 없음을 명시한 뒤 이어진 '참고로' 문단을 단정(긍정/부정/조건부)으로 오분류함",
            )

    # 6. 단일 질의 1건 상한 및 복수 질의 최대 2건 상한 검증
    if items_in_row is not None and len(items_in_row) > 1:
        if not _EXPC20_MULTI_QUERY.search(ans_body or source_text):
            add("multi_item_on_single_query", "items", f"명시적 복수 질의 표지 없이 {len(items_in_row)}건 과잉 추출됨")
        elif len(items_in_row) > 2:
            add("max_items_exceeded", "items", f"명시적 복수 질의라도 1개 회신당 최대 2건 상한 초과({len(items_in_row)}건)")

    return issues


# --- 선언적 가드 내장형 플러그블 스키마 규격 (Auto-Ontology Plug-in Spec v2) --------

_DECL_GUARD_CACHE: dict[str, dict[str, Any]] = {}
_DECL_SECTION_HEADER_RE = re.compile(
    r"(?:^|\n)\s*(?:\[([^\]\n]{1,40})\]|【([^】\n]{1,40})】|#{1,3}\s+([^\n]{1,40})(?=\n|$))"
)
_DECL_INLINE_BRACKET_RE = re.compile(r"\[([^\]\n]{1,40})\]|【([^】\n]{1,40})】")
_DECL_DEFAULT_CLAUSE_SPLIT = r"(?:으므로|기\s*때문에|바,|므로)\s*"

_STATUTE_UNIT_KEY_RE = re.compile(
    r"(?:LAW|ORDIN|ADMRUL|G24|BOKJI|ORDANNEX):[^\s,;'\"()\]】]+"
)
_STATUTE_BRACKET_CITE_RE = re.compile(
    r"「([^」]{2,60})」(?:\s*(제\d+조(?:의\d+)?))?"
)
_STATUTE_BARE_CITE_RE = re.compile(
    r"([가-힣0-9·][가-힣0-9·\s]{1,42}?(?:법률|특별법|특례법|기본법|시행령|시행규칙|조례|규칙|법))\s*(제\d+조(?:의\d+)?)"
)
_STATUTE_LEAD_STRIP_RE = re.compile(
    r"^(?:(?:관련|해당|관계|현행|동|본|위|같은|다른|타)\s+|"
    r".*?(?:에\s*따른|에\s*의한|을\s*위반한|를\s*위반한|의\s*규정에\s*따른|에서\s*정한|및|또는|와|과)\s+)"
)


def _norm_section_header(raw: str | None) -> str:
    """섹션 헤더 표기('[제목]', '【제목】', '## 제목', '제목')를 정규화한다."""
    s = _normalize_guard_text(raw)
    s = re.sub(r"^#{1,6}\s*", "", s)
    if (s.startswith("[") and s.endswith("]")) or (s.startswith("【") and s.endswith("】")):
        s = s[1:-1]
    return _WS_RE.sub("", s)


def extract_text_sections(source_text: str) -> list[tuple[str, str, str]]:
    """원문에서 `[헤더]` / `【헤더】` / `## 헤더` 섹션을 분해해 [(norm_header, raw_header, body)]를 반환한다."""
    text = _normalize_guard_text(source_text, preserve_newlines=True) if source_text else ""
    matches = list(_DECL_SECTION_HEADER_RE.finditer(text))
    if not matches:
        # 한 줄에 '[제목] ... [회답] ...' 형태가 이어진 경우 인라인 대괄호 헤더 폴백
        inline = list(_DECL_INLINE_BRACKET_RE.finditer(text))
        if not inline:
            return []
        sections: list[tuple[str, str, str]] = []
        for idx, m in enumerate(inline):
            raw_h = (m.group(1) or m.group(2) or "").strip()
            start = m.end()
            end = inline[idx + 1].start() if idx + 1 < len(inline) else len(text)
            body = text[start:end].strip()
            sections.append((_norm_section_header(raw_h), raw_h, body))
        return sections
    sections = []
    for idx, m in enumerate(matches):
        raw_h = (m.group(1) or m.group(2) or m.group(3) or "").strip()
        start = m.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(text)
        body = text[start:end].strip()
        sections.append((_norm_section_header(raw_h), raw_h, body))
    return sections


def _match_when(item: dict[str, Any], when: Any) -> bool:
    """선언적 규칙의 when 조건({field: value | [values]})을 평가한다(NFC·유니코드 공백 정규화 적용)."""
    if not when:
        return True
    if not isinstance(when, dict):
        return True
    for k, expected in when.items():
        actual = item.get(k)
        actual_s = _normalize_guard_text(actual) if actual is not None else ""
        if isinstance(expected, (list, tuple, set)):
            allowed = {_normalize_guard_text(x) for x in expected}
            if actual_s not in allowed:
                return False
        elif isinstance(expected, bool):
            if bool(actual) is not expected:
                return False
        else:
            if actual_s != _normalize_guard_text(expected):
                return False
    return True


MAX_DECL_REGEX_LEN = 1000
MAX_DECL_REGEX_DEPTH = 12
MAX_DECL_REPEAT_BOUND = 200


def _get_regex_parser():
    try:
        import re._parser as _rp  # type: ignore[import-not-found]
        return _rp
    except ImportError:  # pragma: no cover
        import sre_parse as _rp  # type: ignore[no-redef]
        return _rp


_CATEGORY_TESTS = {
    "DIGIT": str.isdecimal,
    "SPACE": str.isspace,
    "WORD": lambda ch: ch.isalnum() or ch == "_",
}


def _lead_token_has(tok: str, ch: str) -> bool:
    kind, _, body = tok.partition(":")
    if kind == "CAT":
        name = body.rsplit("_", 1)[-1]
        test = _CATEGORY_TESTS.get(name)
        return test is None or bool(test(ch)) != ("_NOT_" in body)
    lo, _, hi = body.partition("-")
    return int(lo) <= ord(ch) <= int(hi or lo)


def _lead_tokens_overlap(a: set[str], b: set[str]) -> bool:
    """두 분기의 첫 글자 집합(글자·범위·\\d 등)이 겹치는지 본다."""
    for x in a:
        for y in b:
            if x == y:
                return True
            if x.startswith("CAT:") and y.startswith("CAT:"):
                probe: Iterable[str] = "0a가_ !"
            else:
                bounded = min(
                    (t for t in (x, y) if not t.startswith("CAT:")),
                    key=lambda t: _lead_range(t)[1] - _lead_range(t)[0],
                )
                lo, hi = _lead_range(bounded)
                probe = map(chr, range(lo, hi + 1))
            if any(_lead_token_has(x, ch) and _lead_token_has(y, ch) for ch in probe):
                return True
    return False


def _lead_range(tok: str) -> tuple[int, int]:
    lo, _, hi = tok.partition(":")[2].partition("-")
    return int(lo), int(hi or lo)


def _branch_leading_signature(subpattern: Any, rp: Any) -> tuple[bool, set[str]]:
    """분기 하나가 빈 문자열과 매칭 가능한지와 첫 토큰 대표 집합을 근사 추정한다(ReDoS 중첩 분기 탐지용)."""
    can_empty = True
    tokens: set[str] = set()
    for op, av in subpattern:
        if op == rp.AT:
            continue
        if op == rp.ANY:
            tokens.add("__ANY__")
            can_empty = False
            break
        if op == rp.LITERAL:
            tokens.add(f"LIT:{av}")
            can_empty = False
            break
        if op == rp.NOT_LITERAL:
            tokens.add("__ANY__")
            can_empty = False
            break
        if op == rp.CATEGORY:
            tokens.add(f"CAT:{av}")
            can_empty = False
            break
        if op == rp.IN:
            for iop, iav in av:
                if iop == rp.NEGATE:
                    tokens.add("__ANY__")
                    break
                if iop == rp.LITERAL:
                    tokens.add(f"LIT:{iav}")
                elif iop == rp.RANGE:
                    tokens.add(f"RNG:{iav[0]}-{iav[1]}")
                elif iop == rp.CATEGORY:
                    tokens.add(f"CAT:{iav}")
            can_empty = False
            break
        if op in (rp.MAX_REPEAT, rp.MIN_REPEAT):
            mn, _mx, inner = av
            sub_empty, sub_toks = _branch_leading_signature(inner, rp)
            tokens.update(sub_toks)
            if mn == 0 or sub_empty:
                continue
            can_empty = False
            break
        if op == rp.SUBPATTERN:
            sub_empty, sub_toks = _branch_leading_signature(av[3], rp)
            tokens.update(sub_toks)
            if not sub_empty:
                can_empty = False
                break
        if op == rp.BRANCH:
            all_nonempty = True
            for b in av[1]:
                b_empty, b_toks = _branch_leading_signature(b, rp)
                tokens.update(b_toks)
                if b_empty:
                    all_nonempty = False
            if all_nonempty:
                can_empty = False
                break
        break
    return can_empty, tokens


def _check_redos_risk(pat: str, ctx: str) -> None:
    """선언적 가드 정규식의 정적 ReDoS(재앙적 백트래킹)·과도한 복잡도를 검사한다."""
    if len(pat) > MAX_DECL_REGEX_LEN:
        raise ValueError(
            f"{ctx}: 정규식 길이가 너무 깁니다({len(pat)}자 > 최대 {MAX_DECL_REGEX_LEN}자). "
            f"규칙을 여러 항목으로 나누어 작성하세요."
        )
    rp = _get_regex_parser()
    try:
        parsed = rp.parse(pat)
    except re.error as exc:
        raise ValueError(f"{ctx}: 잘못된 정규식 {pat!r} ({exc})") from exc

    maxrepeat = rp.MAXREPEAT

    def _walk(nodes: Any, in_repeat: bool, depth: int) -> None:
        if depth > MAX_DECL_REGEX_DEPTH:
            raise ValueError(
                f"{ctx}: 정규식 그룹 중첩 깊이({depth})가 한도({MAX_DECL_REGEX_DEPTH})를 초과했습니다: {pat!r}"
            )
        for op, av in nodes:
            if op == rp.GROUPREF or op == getattr(rp, "GROUPREF_EXISTS", None):
                raise ValueError(
                    f"{ctx}: 선언적 가드 정규식에서는 백레퍼런스(\\1 등)를 허용하지 않습니다(ReDoS 방지): {pat!r}"
                )
            if op in (rp.MAX_REPEAT, rp.MIN_REPEAT):
                mn, mx, inner = av
                if mn > MAX_DECL_REPEAT_BOUND or (mx != maxrepeat and mx > MAX_DECL_REPEAT_BOUND):
                    raise ValueError(
                        f"{ctx}: 정규식 반복 횟수({mn},{mx})가 안전 한도({MAX_DECL_REPEAT_BOUND})를 초과했습니다: {pat!r}"
                    )
                is_multi = (mx == maxrepeat) or (mx > 1)
                if in_repeat and is_multi:
                    raise ValueError(
                        f"{ctx}: ReDoS 위험이 있는 중첩 반복 정규식(예: (a+)+, (.*a){{N}})은 허용되지 않습니다: {pat!r}"
                    )
                # 반복 안의 분기(BRANCH) 중 겹치거나 빈 매칭 가능한 분기 탐지 (예: (a|a)+, (a|ab)+, (.*|.+)+)
                if is_multi:
                    _check_repeated_branches(inner)
                _walk(inner, in_repeat or is_multi, depth + 1)
            elif op == rp.SUBPATTERN:
                _walk(av[3], in_repeat, depth + 1)
            elif op == rp.BRANCH:
                for b in av[1]:
                    _walk(b, in_repeat, depth + 1)
            elif op in (rp.ASSERT, rp.ASSERT_NOT):
                _walk(av[1], in_repeat, depth + 1)

    def _check_repeated_branches(nodes: Any) -> None:
        for op, av in nodes:
            if op == rp.SUBPATTERN:
                _check_repeated_branches(av[3])
            elif op == rp.BRANCH:
                seen_toks: set[str] = set()
                has_any = False
                for b in av[1]:
                    b_empty, b_toks = _branch_leading_signature(b, rp)
                    if b_empty:
                        raise ValueError(
                            f"{ctx}: ReDoS 위험이 있는 빈 분기 반복 정규식은 허용되지 않습니다: {pat!r}"
                        )
                    if "__ANY__" in b_toks:
                        if has_any or seen_toks:
                            raise ValueError(
                                f"{ctx}: ReDoS 위험이 있는 와일드카드 중첩 분기 반복 정규식은 허용되지 않습니다: {pat!r}"
                            )
                        has_any = True
                    else:
                        if has_any or _lead_tokens_overlap(seen_toks, b_toks):
                            raise ValueError(
                                f"{ctx}: ReDoS 위험이 있는 중첩 선택 반복 정규식(예: (a|a)+, (a|ab)+)은 허용되지 않습니다: {pat!r}"
                            )
                        seen_toks.update(b_toks)

    _walk(parsed, False, 0)


def _safe_compile_regex(raw_pat: Any, ctx: str) -> re.Pattern[str]:
    """NFC 정규화 + ReDoS 정적 검증을 거쳐 선언적 가드 정규식을 안전하게 컴파일한다."""
    if not isinstance(raw_pat, str) or not raw_pat.strip():
        raise ValueError(f"{ctx}: 정규식 패턴이 비어 있거나 문자열이 아닙니다")
    pat = unicodedata.normalize("NFC", raw_pat)
    _check_redos_risk(pat, ctx)
    try:
        return re.compile(pat)
    except re.error as exc:
        raise ValueError(f"{ctx}: 잘못된 정규식 {pat!r} ({exc})") from exc


def _compile_regex_list(raw: Any, ctx: str) -> list[re.Pattern[str]]:
    if raw is None or raw == "":
        return []
    if isinstance(raw, str):
        items = [raw]
    elif isinstance(raw, list):
        items = raw
    else:
        raise ValueError(f"{ctx}: 문자열 또는 문자열 배열(list)이어야 합니다")
    out: list[re.Pattern[str]] = []
    for idx, pat in enumerate(items):
        out.append(_safe_compile_regex(pat, f"{ctx}[{idx}]"))
    return out


def _parse_int_opt(val: Any, ctx: str, *, allow_zero: bool = True) -> int | None:
    if val is None:
        return None
    if isinstance(val, bool) or not isinstance(val, int):
        raise ValueError(f"{ctx}: 정수(int)여야 합니다(현재 값: {val!r})")
    if allow_zero and val < 0:
        raise ValueError(f"{ctx}: 0 이상의 정수여야 합니다(현재 값: {val})")
    if not allow_zero and val <= 0:
        raise ValueError(f"{ctx}: 1 이상의 양의 정수여야 합니다(현재 값: {val})")
    return val


def compile_declarative_guards(schema_spec: dict[str, Any]) -> dict[str, Any]:
    """Auto-Ontology Plug-in Spec v2 선언적 `guards` 블록을 검증·컴파일한다.

    정규식 오류나 구조 오류가 있으면 ValueError를 발생시킨다.
    """
    if not isinstance(schema_spec, dict):
        raise ValueError("schema_spec은 dict여야 합니다")

    guards = schema_spec.get("guards")
    if guards is None:
        guards = {}
    if not isinstance(guards, dict):
        raise ValueError("guards 블록은 JSON 객체(dict)여야 합니다")

    ev = schema_spec.get("evidence") or {}
    ev_field = str(ev.get("field") or "q").strip() or "q"
    top_subquotes = schema_spec.get("subquotes") or {}
    top_gm = schema_spec.get("graph_mapping") or {}

    raw_fields = schema_spec.get("fields") or {}
    field_defs: dict[str, dict[str, Any]] = {}
    if isinstance(raw_fields, dict):
        for fn, fobj in raw_fields.items():
            if isinstance(fobj, dict):
                field_defs[str(fn)] = fobj
    elif isinstance(raw_fields, list):
        for fobj in raw_fields:
            if isinstance(fobj, dict) and fobj.get("name"):
                field_defs[str(fobj["name"])] = fobj

    cache_payload = {
        "ev": ev,
        "guards": guards,
        "subquotes": top_subquotes,
        "graph_mapping": top_gm,
        "pre_gate": schema_spec.get("pre_gate"),
        "field_defs": field_defs,
    }
    cache_key = hashlib.sha256(
        json.dumps(cache_payload, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()
    cached = _DECL_GUARD_CACHE.get(cache_key)
    if cached is not None:
        return cached

    spec_ver = guards.get("spec_version")
    if spec_ver is not None:
        sv_s = _normalize_guard_text(spec_ver)
        if not sv_s or sv_s.split(".", 1)[0] != "2":
            raise ValueError(
                f"guards.spec_version={spec_ver!r}은 지원하지 않는 버전입니다(지원 버전: '2.0')"
            )

    min_q = guards.get("min_quote_chars")
    if min_q is None:
        min_q = ev.get("min_len")
    min_q_int = _parse_int_opt(min_q, "guards.min_quote_chars", allow_zero=True)

    max_q = guards.get("max_quote_chars")
    if max_q is None:
        max_q = ev.get("max_len")
    max_q_int = _parse_int_opt(max_q, "guards.max_quote_chars", allow_zero=False)

    if min_q_int is not None and max_q_int is not None and min_q_int > max_q_int:
        raise ValueError(f"guards.min_quote_chars({min_q_int}) > max_quote_chars({max_q_int})")

    # 1. required_subquotes (dict 또는 list 형태 모두 지원 + top-level subquotes 통합)
    req_subquotes: list[dict[str, Any]] = []
    seen_sq_pairs: set[tuple[str, str]] = set()

    def _add_subquote(for_field: str | None, cfg: dict[str, Any], ctx: str, *, allow_dup: bool = False) -> None:
        sq_f = _normalize_guard_text(cfg.get("field"))
        if not sq_f:
            raise ValueError(
                f"{ctx}: 서브쿼트 field 이름이 비어 있습니다(예: {{\"field\": \"q_subject\", \"required\": true}})"
            )
        ff = _normalize_guard_text(for_field) if for_field is not None else (_normalize_guard_text(cfg.get("for_field")) or None)
        if ff == "":
            ff = None
        pair = (ff or "", sq_f)
        if pair in seen_sq_pairs:
            if allow_dup:
                return
            raise ValueError(f"{ctx}: 중복된 required_subquotes 선언입니다(대상={ff or '*'}, 서브쿼트={sq_f})")
        seen_sq_pairs.add(pair)
        min_c = _parse_int_opt(cfg.get("min_chars"), f"{ctx}.min_chars", allow_zero=True)
        max_c = _parse_int_opt(cfg.get("max_chars"), f"{ctx}.max_chars", allow_zero=False)
        if min_c is not None and max_c is not None and min_c > max_c:
            raise ValueError(f"{ctx}: min_chars({min_c}) > max_chars({max_c})")
        sn = cfg.get("support_need", 0.5)
        sn_float: float | None = None
        if sn is not None:
            if isinstance(sn, bool) or not isinstance(sn, (int, float)):
                raise ValueError(f"{ctx}.support_need: 0.0~1.0 사이의 숫자여야 합니다(현재 값: {sn!r})")
            sn_float = float(sn)
            if sn_float < 0.0 or sn_float > 1.0:
                raise ValueError(f"{ctx}.support_need: 0.0~1.0 범위여야 합니다(현재 값: {sn_float})")
        req_subquotes.append({
            "field": sq_f,
            "for_field": ff,
            "required": bool(cfg.get("required", ff is None)),
            "required_when_filled": bool(cfg.get("required_when_filled", True)),
            "must_be_in_q": bool(cfg.get("must_be_in_q", True)),
            "min_chars": min_c,
            "max_chars": max_c,
            "support_need": sn_float,
            "forbid_orphan": bool(cfg.get("forbid_orphan", False)),
            "when": cfg.get("when") if isinstance(cfg.get("when"), dict) else None,
        })

    raw_rsq = guards.get("required_subquotes")
    if isinstance(raw_rsq, dict):
        for tf, cfg in raw_rsq.items():
            if not _normalize_guard_text(tf):
                raise ValueError("guards.required_subquotes: 대상 필드 키가 비어 있습니다")
            if isinstance(cfg, str):
                _add_subquote(tf, {"field": cfg}, f"guards.required_subquotes.{tf}")
            elif isinstance(cfg, dict):
                _add_subquote(tf, cfg, f"guards.required_subquotes.{tf}")
            else:
                raise ValueError(f"guards.required_subquotes.{tf}: dict 또는 문자열이어야 합니다")
    elif isinstance(raw_rsq, list):
        for idx, entry in enumerate(raw_rsq):
            if isinstance(entry, str):
                _add_subquote(None, {"field": entry, "required": True}, f"guards.required_subquotes[{idx}]")
            elif isinstance(entry, dict):
                _add_subquote(entry.get("for_field"), entry, f"guards.required_subquotes[{idx}]")
            else:
                raise ValueError(f"guards.required_subquotes[{idx}]: dict 또는 문자열이어야 합니다")
    elif raw_rsq is not None:
        raise ValueError("guards.required_subquotes는 dict 또는 list여야 합니다")

    if isinstance(top_subquotes, dict):
        for tf, cfg in top_subquotes.items():
            if isinstance(cfg, dict) and cfg.get("field"):
                _add_subquote(tf, cfg, f"subquotes.{tf}", allow_dup=True)

    # 2. forbid_quote_regex
    forbid_quote_rules: list[dict[str, Any]] = []
    raw_fqr = guards.get("forbid_quote_regex") or []
    if not isinstance(raw_fqr, list):
        raise ValueError("guards.forbid_quote_regex는 list여야 합니다")
    for idx, entry in enumerate(raw_fqr):
        if isinstance(entry, str):
            comp = _safe_compile_regex(entry, f"guards.forbid_quote_regex[{idx}]")
            pat_s = comp.pattern
            forbid_quote_rules.append({
                "pattern": pat_s,
                "compiled": comp,
                "fields": [ev_field],
                "code": "decl_forbidden_quote",
                "detail": f"금지 문맥 패턴 일치: {pat_s[:40]}",
                "when": None,
                "unless_compiled": None,
            })
        elif isinstance(entry, dict):
            pat_raw = entry.get("pattern")
            if not isinstance(pat_raw, str) or not pat_raw.strip():
                raise ValueError(f"guards.forbid_quote_regex[{idx}]: pattern 누락 또는 빈 패턴")
            comp = _safe_compile_regex(pat_raw, f"guards.forbid_quote_regex[{idx}]")
            pat_s = comp.pattern
            unless_raw = entry.get("unless_regex")
            unless_comp = None
            if unless_raw is not None and unless_raw != "":
                unless_comp = _safe_compile_regex(unless_raw, f"guards.forbid_quote_regex[{idx}].unless_regex")
            f_list = entry.get("fields")
            if isinstance(f_list, list) and f_list:
                target_fields = [_normalize_guard_text(x) for x in f_list if _normalize_guard_text(x)]
            elif entry.get("field"):
                target_fields = [_normalize_guard_text(entry["field"])]
            else:
                target_fields = [ev_field]
            forbid_quote_rules.append({
                "pattern": pat_s,
                "compiled": comp,
                "fields": target_fields,
                "code": _normalize_guard_text(entry.get("code")) or "decl_forbidden_quote",
                "detail": _normalize_guard_text(entry.get("detail")) or f"금지 문맥 패턴 일치: {pat_s[:40]}",
                "when": entry.get("when") if isinstance(entry.get("when"), dict) else None,
                "unless_compiled": unless_comp,
            })
        else:
            raise ValueError(f"guards.forbid_quote_regex[{idx}]: 문자열 또는 dict여야 합니다")

    # 3. forbid_section_headers / allowed_section_headers
    raw_fsh = guards.get("forbid_section_headers") or []
    if not isinstance(raw_fsh, list):
        raise ValueError("guards.forbid_section_headers는 list여야 합니다")
    forbid_headers: list[str] = []
    for idx, h in enumerate(raw_fsh):
        if not isinstance(h, str) or not _norm_section_header(h):
            raise ValueError(f"guards.forbid_section_headers[{idx}]: 비어 있지 않은 섹션 헤더 문자열이어야 합니다")
        forbid_headers.append(_norm_section_header(h))

    raw_ash = guards.get("allowed_section_headers") or []
    if not isinstance(raw_ash, list):
        raise ValueError("guards.allowed_section_headers는 list여야 합니다")
    allowed_headers: list[str] = []
    for idx, h in enumerate(raw_ash):
        if not isinstance(h, str) or not _norm_section_header(h):
            raise ValueError(f"guards.allowed_section_headers[{idx}]: 비어 있지 않은 섹션 헤더 문자열이어야 합니다")
        allowed_headers.append(_norm_section_header(h))

    overlap_hdrs = sorted(set(forbid_headers) & set(allowed_headers))
    if overlap_hdrs:
        raise ValueError(
            f"guards.forbid_section_headers와 allowed_section_headers가 충돌합니다: {', '.join(overlap_hdrs)}"
        )

    # 4. max_items_per_unit
    raw_miu = guards.get("max_items_per_unit")
    max_items_cfg: dict[str, Any] | None = None
    if isinstance(raw_miu, int) and not isinstance(raw_miu, bool):
        if raw_miu <= 0:
            raise ValueError("guards.max_items_per_unit는 양의 정수여야 합니다")
        max_items_cfg = {"max": raw_miu, "multi_override_compiled": None, "multi_max": raw_miu}
    elif isinstance(raw_miu, dict):
        mx = _parse_int_opt(raw_miu.get("max", 1), "guards.max_items_per_unit.max", allow_zero=False)
        assert mx is not None
        mo_raw = raw_miu.get("multi_override_regex")
        mo_comp = None
        if mo_raw is not None and mo_raw != "":
            mo_comp = _safe_compile_regex(mo_raw, "guards.max_items_per_unit.multi_override_regex")
        mmx = _parse_int_opt(raw_miu.get("multi_max", mx), "guards.max_items_per_unit.multi_max", allow_zero=False)
        assert mmx is not None
        if mo_comp is not None and mmx < mx:
            raise ValueError(f"guards.max_items_per_unit.multi_max({mmx}) < max({mx})")
        max_items_cfg = {"max": mx, "multi_override_compiled": mo_comp, "multi_max": mmx}
    elif raw_miu is not None:
        raise ValueError("guards.max_items_per_unit는 정수 또는 dict여야 합니다")

    # 5. label_polarity_rules
    raw_lpr = guards.get("label_polarity_rules") or []
    if not isinstance(raw_lpr, list):
        raise ValueError("guards.label_polarity_rules는 list여야 합니다")
    polarity_rules: list[dict[str, Any]] = []
    for idx, rule in enumerate(raw_lpr):
        if not isinstance(rule, dict):
            raise ValueError(f"guards.label_polarity_rules[{idx}]: dict여야 합니다")
        lf = _normalize_guard_text(rule.get("label_field") or rule.get("field"))
        if not lf:
            raise ValueError(f"guards.label_polarity_rules[{idx}]: label_field 누락")
        labels_raw = rule.get("labels")
        if labels_raw is None and rule.get("label") is not None:
            labels_raw = [rule.get("label")]
        if not isinstance(labels_raw, list) or not labels_raw:
            raise ValueError(f"guards.label_polarity_rules[{idx}]: label 또는 labels 누락")
        labels = [_normalize_guard_text(x) for x in labels_raw if _normalize_guard_text(x)]
        if not labels:
            raise ValueError(f"guards.label_polarity_rules[{idx}]: 비어 있지 않은 label 값이 필요합니다")
        tf = _normalize_guard_text(rule.get("target_field") or rule.get("quote_field") or ev_field)
        scope = _normalize_guard_text(rule.get("scope") or "full").lower()
        if scope not in ("full", "final_clause"):
            raise ValueError(f"guards.label_polarity_rules[{idx}].scope: 'full' 또는 'final_clause'여야 합니다")
        cs_raw = rule.get("clause_split_regex")
        if cs_raw is not None and cs_raw != "":
            cs_comp = _safe_compile_regex(cs_raw, f"guards.label_polarity_rules[{idx}].clause_split_regex")
        else:
            cs_comp = re.compile(_DECL_DEFAULT_CLAUSE_SPLIT)
        tail_chars = _parse_int_opt(rule.get("tail_chars", 0), f"guards.label_polarity_rules[{idx}].tail_chars", allow_zero=True)
        assert tail_chars is not None
        polarity_rules.append({
            "label_field": lf,
            "labels": frozenset(labels),
            "target_field": tf,
            "scope": scope,
            "clause_split_compiled": cs_comp,
            "tail_chars": tail_chars,
            "require_regex": _compile_regex_list(rule.get("require_regex"), f"guards.label_polarity_rules[{idx}].require_regex"),
            "require_all_regex": _compile_regex_list(rule.get("require_all_regex"), f"guards.label_polarity_rules[{idx}].require_all_regex"),
            "forbid_regex": _compile_regex_list(rule.get("forbid_regex"), f"guards.label_polarity_rules[{idx}].forbid_regex"),
            "allow_if_regex": _compile_regex_list(rule.get("allow_if_regex"), f"guards.label_polarity_rules[{idx}].allow_if_regex"),
            "require_fields": [_normalize_guard_text(x) for x in (rule.get("require_fields") or []) if _normalize_guard_text(x)],
            "forbid_fields": [_normalize_guard_text(x) for x in (rule.get("forbid_fields") or []) if _normalize_guard_text(x)],
            "code": _normalize_guard_text(rule.get("code")),
            "detail": _normalize_guard_text(rule.get("detail")),
        })

    # 6. field_max_chars
    raw_fmc = guards.get("field_max_chars") or {}
    if not isinstance(raw_fmc, dict):
        raise ValueError("guards.field_max_chars는 dict여야 합니다")
    field_max_chars: dict[str, int] = {}
    for k, v in raw_fmc.items():
        fk = _normalize_guard_text(k)
        if not fk:
            raise ValueError("guards.field_max_chars: 필드 이름이 비어 있습니다")
        lim = _parse_int_opt(v, f"guards.field_max_chars.{fk}", allow_zero=False)
        assert lim is not None
        field_max_chars[fk] = lim

    # 6b. modal_preservation_rules (Plug-in Spec v2 확장: 법적 의무·양태 보존 잠금, 예: G_MODAL_LOCK)
    raw_mpr = guards.get("modal_preservation_rules") or []
    if not isinstance(raw_mpr, list):
        raise ValueError("guards.modal_preservation_rules는 list여야 합니다")
    modal_rules: list[dict[str, Any]] = []
    for idx, rule in enumerate(raw_mpr):
        if not isinstance(rule, dict):
            raise ValueError(f"guards.modal_preservation_rules[{idx}]: dict여야 합니다")
        sf = _normalize_guard_text(rule.get("source_field") or ev_field)
        tf = _normalize_guard_text(rule.get("target_field"))
        if not sf:
            raise ValueError(f"guards.modal_preservation_rules[{idx}]: source_field 누락")
        if not tf:
            raise ValueError(f"guards.modal_preservation_rules[{idx}]: target_field 누락")
        src_rxs = _compile_regex_list(
            rule.get("source_regex"),
            f"guards.modal_preservation_rules[{idx}].source_regex",
        )
        if not src_rxs:
            raise ValueError(f"guards.modal_preservation_rules[{idx}]: source_regex는 1개 이상 필요합니다")
        forbid_rxs = _compile_regex_list(
            rule.get("forbid_target_regex"),
            f"guards.modal_preservation_rules[{idx}].forbid_target_regex",
        )
        req_rxs = _compile_regex_list(
            rule.get("require_target_regex"),
            f"guards.modal_preservation_rules[{idx}].require_target_regex",
        )
        allow_rxs = _compile_regex_list(
            rule.get("allow_target_regex"),
            f"guards.modal_preservation_rules[{idx}].allow_target_regex",
        )
        if not forbid_rxs and not req_rxs:
            raise ValueError(
                f"guards.modal_preservation_rules[{idx}]: forbid_target_regex 또는 require_target_regex 중 하나 이상 필요합니다"
            )
        modal_rules.append({
            "source_field": sf,
            "target_field": tf,
            "source_regex": src_rxs,
            "forbid_target_regex": forbid_rxs,
            "require_target_regex": req_rxs,
            "allow_target_regex": allow_rxs,
            "when": rule.get("when") if isinstance(rule.get("when"), dict) else None,
            "code": _normalize_guard_text(rule.get("code")) or "decl_modal_preservation_violation",
            "detail": _normalize_guard_text(rule.get("detail"))
            or f"원문({sf})의 법적 의무·양태가 변환 결과({tf})에서 약화 또는 누락됨",
        })

    # 6c. pre_gate (선언적 0원 문서 사전 차단 규칙: guards.pre_gate 또는 최상위 pre_gate)
    raw_pg = guards.get("pre_gate") if guards.get("pre_gate") is not None else schema_spec.get("pre_gate")
    pre_gate_cfg: dict[str, Any] | None = None
    if raw_pg is not None:
        if not isinstance(raw_pg, dict):
            raise ValueError("pre_gate는 JSON 객체(dict)여야 합니다")
        pg_builtin = _normalize_guard_text(raw_pg.get("builtin"))
        pg_title_blk = _compile_regex_list(raw_pg.get("title_block_regex"), "pre_gate.title_block_regex")
        pg_lead_blk = _compile_regex_list(raw_pg.get("lead_block_regex"), "pre_gate.lead_block_regex")
        pg_req_act = _compile_regex_list(raw_pg.get("require_action_regex"), "pre_gate.require_action_regex")
        pg_lead_chars = _parse_int_opt(raw_pg.get("lead_chars", 350), "pre_gate.lead_chars", allow_zero=False)
        pg_act_chars = _parse_int_opt(raw_pg.get("action_chars", 1200), "pre_gate.action_chars", allow_zero=False)
        pre_gate_cfg = {
            "builtin": pg_builtin,
            "title_block_regex": pg_title_blk,
            "lead_block_regex": pg_lead_blk,
            "require_action_regex": pg_req_act,
            "lead_chars": pg_lead_chars or 350,
            "action_chars": pg_act_chars or 1200,
        }

    # 7. graph_mapping (guards.graph_mapping 또는 최상위 graph_mapping)
    raw_gm = guards.get("graph_mapping") or top_gm or {}
    if not isinstance(raw_gm, dict):
        raise ValueError("graph_mapping은 dict여야 합니다")
    gm_enabled = bool(raw_gm) and raw_gm.get("enabled", True) is not False
    graph_mapping = {
        "enabled": gm_enabled,
        "law_name_fields": [str(x).strip() for x in (raw_gm.get("law_name_fields") or []) if str(x).strip()],
        "article_fields": [str(x).strip() for x in (raw_gm.get("article_fields") or []) if str(x).strip()],
        "unit_key_fields": [str(x).strip() for x in (raw_gm.get("unit_key_fields") or []) if str(x).strip()],
        "extract_from_text_fields": [
            str(x).strip()
            for x in (raw_gm.get("extract_from_text_fields") if raw_gm.get("extract_from_text_fields") is not None else ([ev_field] if gm_enabled else []))
            if str(x).strip()
        ],
        "relation": str(raw_gm.get("relation") or "MAPS_TO_STATUTE").strip(),
        "node_kind": str(raw_gm.get("node_kind") or "custom_tag").strip(),
        "label_field": str(raw_gm.get("label_field") or "").strip(),
    }

    compiled = {
        "has_guards": bool(guards),
        "ev_field": ev_field,
        "min_quote_chars": min_q_int,
        "max_quote_chars": max_q_int,
        "required_subquotes": req_subquotes,
        "forbid_quote_regex": forbid_quote_rules,
        "forbid_section_headers": frozenset(forbid_headers),
        "allowed_section_headers": frozenset(allowed_headers),
        "max_items_per_unit": max_items_cfg,
        "label_polarity_rules": polarity_rules,
        "modal_preservation_rules": modal_rules,
        "pre_gate": pre_gate_cfg,
        "field_max_chars": field_max_chars,
        "graph_mapping": graph_mapping,
        "field_defs": field_defs,
    }
    if len(_DECL_GUARD_CACHE) > 256:
        _DECL_GUARD_CACHE.clear()
    _DECL_GUARD_CACHE[cache_key] = compiled
    return compiled


def validate_declarative_guards(
    schema_spec: dict[str, Any],
    item: dict[str, Any],
    source_text: str,
    *,
    items_in_row: list[dict[str, Any]] | None = None,
) -> list[dict[str, str]]:
    """Auto-Ontology Plug-in Spec v2 선언적 `guards` 블록에 따라 항목을 결정론 검증한다."""
    issues: list[dict[str, str]] = []
    if not isinstance(item, dict):
        return [{"code": "invalid_item", "field": "item", "detail": "항목이 dict가 아님"}]

    compiled = compile_declarative_guards(schema_spec)
    if not compiled["has_guards"]:
        return issues

    def add(code: str, field: str, detail: str) -> None:
        issues.append({"code": code, "field": field, "detail": detail})

    ev_field = compiled["ev_field"]
    norm_source = _normalize_guard_text(source_text, preserve_newlines=True) if source_text else ""
    q_val = _normalize_guard_text(item.get(ev_field))

    # 1. 기본 인용 길이(min_quote_chars / max_quote_chars) 및 원문 존재 검증
    min_q = compiled["min_quote_chars"]
    max_q = compiled["max_quote_chars"]
    if not q_val:
        add("decl_missing_quote", ev_field, f"근거 인용 {ev_field}가 비어 있음")
    else:
        if min_q is not None and len(q_val) < min_q:
            add("decl_short_quote", ev_field, f"인용 {ev_field}가 최소 길이 {min_q}자 미만({len(q_val)}자)")
        if max_q is not None and len(q_val) > max_q:
            add("decl_quote_too_long", ev_field, f"인용 {ev_field}가 최대 길이 {max_q}자 초과({len(q_val)}자)")
        if norm_source and not spans_in_text(q_val, norm_source)[0]:
            add("quote_not_in_source", ev_field, f"인용 {ev_field}가 원문에 그대로 없음")

    # 2. field_max_chars
    for fname, limit in compiled["field_max_chars"].items():
        val_s = _normalize_guard_text(item.get(fname))
        if val_s and len(val_s) > limit:
            add("decl_field_too_long", fname, f"{fname}이(가) 최대 길이 {limit}자 초과({len(val_s)}자)")

    # 3. required_subquotes
    field_defs = compiled["field_defs"]
    checked_subquote_fields: list[str] = []
    for sq in compiled["required_subquotes"]:
        if not _match_when(item, sq.get("when")):
            continue
        sq_f = sq["field"]
        for_f = sq.get("for_field")
        sq_val = _normalize_guard_text(item.get(sq_f))
        t_val = _normalize_guard_text(item.get(for_f)) if for_f else ""
        must_have = sq["required"] or (bool(t_val) and sq["required_when_filled"])

        if must_have and not sq_val:
            add("decl_missing_subquote", sq_f, f"{for_f or '항목'}의 필수 원문 서브쿼트 {sq_f} 누락(빈 문자열·공백 불가)")
            continue
        if sq["forbid_orphan"] and for_f and not t_val and sq_val:
            add("decl_orphan_subquote", sq_f, f"{for_f}가 비어 있는데 서브쿼트 {sq_f}가 채워짐")
            continue
        if sq_val:
            checked_subquote_fields.append(sq_f)
            if sq["min_chars"] is not None and len(sq_val) < sq["min_chars"]:
                add("decl_subquote_too_short", sq_f, f"{sq_f}가 최소 {sq['min_chars']}자 미만({len(sq_val)}자)")
            if sq["max_chars"] is not None and len(sq_val) > sq["max_chars"]:
                add("decl_subquote_too_long", sq_f, f"{sq_f}가 최대 {sq['max_chars']}자 초과({len(sq_val)}자)")
            if norm_source and not spans_in_text(sq_val, norm_source)[0]:
                add("decl_subquote_not_in_source", sq_f, f"{sq_f}가 원문에 그대로 없음")
            if sq["must_be_in_q"] and q_val and not spans_in_text(sq_val, q_val)[0]:
                add("decl_subquote_not_in_q", sq_f, f"{sq_f}가 인용 {ev_field} 안에 포함되지 않음")
            if for_f and t_val and sq["support_need"]:
                t_def = field_defs.get(for_f) or {}
                if t_def.get("type") == "string" and not isinstance(t_def.get("enum"), list):
                    if not text_supported(t_val, sq_val, need=float(sq["support_need"])):
                        add(
                            "decl_field_not_in_subquote",
                            for_f,
                            f"{for_f} 값이 원문 서브쿼트 {sq_f}로 받쳐지지 않음",
                        )

    # 4. forbid_quote_regex
    for rule in compiled["forbid_quote_regex"]:
        if not _match_when(item, rule.get("when")):
            continue
        for tf in rule["fields"]:
            val_s = _normalize_guard_text(item.get(tf))
            if not val_s:
                continue
            if rule["unless_compiled"] is not None and rule["unless_compiled"].search(val_s):
                continue
            if rule["compiled"].search(val_s):
                add(rule["code"], tf, rule["detail"])
                break

    # 5. forbid_section_headers / allowed_section_headers
    forbid_hdrs = compiled["forbid_section_headers"]
    allowed_hdrs = compiled["allowed_section_headers"]
    if forbid_hdrs or allowed_hdrs:
        sections = extract_text_sections(norm_source) if norm_source else []
        fields_to_scan = [ev_field] + [f for f in checked_subquote_fields if f != ev_field]
        for tf in fields_to_scan:
            val_s = _normalize_guard_text(item.get(tf))
            if not val_s:
                continue
            # 인용 문자열 자체에 금지 섹션 헤더 표지가 들어간 경우 즉시 차단
            direct_hit = False
            for m_h in _DECL_INLINE_BRACKET_RE.finditer(val_s):
                nh = _norm_section_header(m_h.group(1) or m_h.group(2))
                if nh in forbid_hdrs:
                    add("decl_forbidden_section_header", tf, f"금지 섹션 헤더([{m_h.group(1) or m_h.group(2)}])가 인용에 포함됨")
                    direct_hit = True
                    break
            if direct_hit:
                continue
            if sections:
                per_span = [
                    [nh for nh, _rh, body in sections if body and spans_in_text([sp], body)[0]]
                    for sp in split_spans(val_s)
                ]
                matched_secs = [nh for nh, _rh, body in sections if body and spans_in_text(val_s, body)[0]]
                if not matched_secs and all(per_span):
                    # Spans joined from several sections: judge them together.
                    matched_secs = sorted({nh for secs in per_span for nh in secs})
                if matched_secs:
                    if forbid_hdrs and all(nh in forbid_hdrs for nh in matched_secs):
                        add(
                            "decl_forbidden_section_header",
                            tf,
                            f"{tf}가 금지 구간({', '.join(matched_secs)})에서만 인용됨",
                        )
                    elif allowed_hdrs:
                        has_any_allowed = any(nh in allowed_hdrs for nh, _rh, _b in sections)
                        if has_any_allowed and not any(nh in allowed_hdrs for nh in matched_secs):
                            add(
                                "decl_outside_allowed_section",
                                tf,
                                f"{tf}가 허용 구간({', '.join(sorted(allowed_hdrs))}) 밖({', '.join(matched_secs)})에서 인용됨",
                            )

    # 6. max_items_per_unit
    miu = compiled["max_items_per_unit"]
    if miu is not None and items_in_row is not None:
        limit = miu["max"]
        if miu["multi_override_compiled"] is not None and norm_source and miu["multi_override_compiled"].search(norm_source):
            limit = miu["multi_max"]
        if len(items_in_row) > limit:
            add(
                "decl_max_items_exceeded",
                "items",
                f"단위당 최대 항목 상한({limit}건) 초과({len(items_in_row)}건 추출됨)",
            )

    # 7. label_polarity_rules
    for rule in compiled["label_polarity_rules"]:
        lbl_val = _normalize_guard_text(item.get(rule["label_field"]))
        if lbl_val not in rule["labels"]:
            continue
        for rf in rule["require_fields"]:
            rval = item.get(rf)
            is_missing = (
                rval is None
                or (isinstance(rval, str) and not _normalize_guard_text(rval))
                or (isinstance(rval, (list, dict)) and not rval)
            )
            if is_missing:
                add(
                    rule["code"] or "decl_label_missing_field",
                    rf,
                    rule["detail"] or f"{rule['label_field']}='{lbl_val}' 항목에는 {rf} 필드가 필수임",
                )
        for ff in rule["forbid_fields"]:
            fval = item.get(ff)
            is_present = (
                fval is not None
                and (
                    (isinstance(fval, str) and bool(_normalize_guard_text(fval)))
                    or (isinstance(fval, (list, dict)) and bool(fval))
                    or (not isinstance(fval, (str, list, dict)) and fval is not False)
                )
            )
            if is_present:
                add(
                    rule["code"] or "decl_label_forbidden_field",
                    ff,
                    rule["detail"] or f"{rule['label_field']}='{lbl_val}' 항목에는 {ff} 필드가 비어 있어야 함",
                )

        tf = rule["target_field"]
        raw_t = _normalize_guard_text(item.get(tf))
        if not raw_t:
            continue
        scan_t = raw_t
        if rule["scope"] == "final_clause":
            parts = rule["clause_split_compiled"].split(raw_t)
            scan_t = next((p.strip() for p in reversed(parts) if p.strip(" .。!?")), raw_t)
            if rule["tail_chars"] > 0:
                scan_t = scan_t[-rule["tail_chars"]:]

        if rule["require_regex"]:
            if not any(rx.search(scan_t) for rx in rule["require_regex"]):
                add(
                    rule["code"] or "decl_polarity_missing_required",
                    rule["label_field"],
                    rule["detail"] or f"{rule['label_field']}='{lbl_val}'에 필수 어미/표지 패턴이 {tf}에서 확인되지 않음",
                )
        if rule["require_all_regex"]:
            if not all(rx.search(scan_t) for rx in rule["require_all_regex"]):
                add(
                    rule["code"] or "decl_polarity_missing_required",
                    rule["label_field"],
                    rule["detail"] or f"{rule['label_field']}='{lbl_val}'의 필수 결합 패턴이 {tf}에서 누락됨",
                )
        if rule["forbid_regex"]:
            exempt = bool(rule["allow_if_regex"]) and any(rx.search(scan_t) for rx in rule["allow_if_regex"])
            if not exempt and any(rx.search(scan_t) for rx in rule["forbid_regex"]):
                add(
                    rule["code"] or "decl_polarity_forbidden_pattern",
                    rule["label_field"],
                    rule["detail"] or f"{rule['label_field']}='{lbl_val}'과 충돌하는 금지 어미/극성 패턴이 {tf}에서 감지됨",
                )

    # 8. modal_preservation_rules (원문 법적 의무·양태 보존 잠금, 예: G_MODAL_LOCK)
    for mrule in compiled["modal_preservation_rules"]:
        if not _match_when(item, mrule.get("when")):
            continue
        src_v = _normalize_guard_text(item.get(mrule["source_field"]))
        tgt_v = _normalize_guard_text(item.get(mrule["target_field"]))
        if not src_v or not tgt_v:
            continue
        if not any(rx.search(src_v) for rx in mrule["source_regex"]):
            continue
        exempt = bool(mrule["allow_target_regex"]) and any(rx.search(tgt_v) for rx in mrule["allow_target_regex"])
        if mrule["forbid_target_regex"] and not exempt:
            if any(rx.search(tgt_v) for rx in mrule["forbid_target_regex"]):
                add(mrule["code"], mrule["target_field"], mrule["detail"])
                continue
        if mrule["require_target_regex"] and not exempt:
            if not any(rx.search(tgt_v) for rx in mrule["require_target_regex"]):
                add(mrule["code"], mrule["target_field"], mrule["detail"])

    return issues


def extract_statute_refs(text: str) -> list[dict[str, str]]:
    """텍스트에서 명시적 unit_key 및 법령명+조문번호('「법령명」 제N조' / '법령명 제N조') 참조를 추출한다."""
    if not text:
        return []
    refs: list[dict[str, str]] = []
    seen: set[tuple[str, str, str]] = set()

    for m in _STATUTE_UNIT_KEY_RE.finditer(text):
        uk = m.group(0).rstrip(".,;:")
        key = (uk, "", "")
        if key not in seen:
            seen.add(key)
            refs.append({"unit_key": uk, "law_name": "", "article": ""})

    for m in _STATUTE_BRACKET_CITE_RE.finditer(text):
        lname = _WS_RE.sub(" ", m.group(1).strip())
        art = (m.group(2) or "").strip()
        key = ("", slug(lname), art)
        if lname and key not in seen:
            seen.add(key)
            refs.append({"unit_key": "", "law_name": lname, "article": art})

    for m in _STATUTE_BARE_CITE_RE.finditer(text):
        raw_l = _WS_RE.sub(" ", m.group(1).strip())
        cleaned = _STATUTE_LEAD_STRIP_RE.sub("", raw_l).strip()
        if not cleaned:
            cleaned = raw_l
        art = (m.group(2) or "").strip()
        key = ("", slug(cleaned), art)
        if len(cleaned) >= 2 and key not in seen:
            seen.add(key)
            refs.append({"unit_key": "", "law_name": cleaned, "article": art})

    return refs


def _match_statute_in_ledger(
    ledger: EvidenceLedger | None,
    *,
    unit_key: str = "",
    law_name: str = "",
    article: str = "",
) -> dict[str, Any] | None:
    """EvidenceLedger에서 unit_key 또는 (법령명, 조문번호)로 가장 정확한 공통 법령 노드를 찾는다."""
    if ledger is None:
        return None
    if unit_key:
        hit = ledger.by_key.get(unit_key)
        if hit is not None:
            return hit
        # prefix match (예: LAW:001805/제39조 -> LAW:001805/제39조/본문)
        for k, row in ledger.by_key.items():
            if k.startswith(unit_key + "/"):
                return row
    # A law cited without an article stays a law-level reference (LAW_REF).
    if law_name and article.strip():
        target_slug = slug(law_name)
        art_norm = article.strip()
        if art_norm and not art_norm.startswith("제"):
            art_norm = f"제{art_norm}"
        exact_art: list[dict[str, Any]] = []
        for row in ledger.by_key.values():
            r_slug = slug(str(row.get("law_name") or row.get("doc") or ""))
            if r_slug != target_slug:
                continue
            if str(row.get("article") or "").strip() == art_norm:
                exact_art.append(row)
        if exact_art:
            # '본문' 단위 우선, 없으면 첫 단위
            for r in exact_art:
                if str(r.get("unit") or "") == "본문":
                    return r
            return exact_art[0]
    return None


def resolve_graph_mapping(
    item: dict[str, Any],
    schema_spec: dict[str, Any],
    *,
    row_meta: dict[str, Any] | None = None,
    ledger: EvidenceLedger | None = None,
) -> list[dict[str, Any]]:
    """선언적 `graph_mapping` 규격에 따라 커스텀 태그 항목을 기존 공통 법령 그래프(`unit_key`/법령명+조문번호)에 매핑한다."""
    compiled = compile_declarative_guards(schema_spec)
    gm = compiled["graph_mapping"]
    if not gm["enabled"]:
        return []

    candidates: list[tuple[str, str, str, str]] = []  # (unit_key, law_name, article, source)
    meta = row_meta or {}

    # 1. 명시적 unit_key 필드
    for uk_f in gm["unit_key_fields"]:
        val = str(item.get(uk_f) or "").strip()
        if val:
            candidates.append((val, "", "", "unit_key_field"))

    # 2. 법령명 + 조문번호 필드 조합
    law_vals = [str(item.get(f) or "").strip() for f in gm["law_name_fields"] if str(item.get(f) or "").strip()]
    art_vals = [str(item.get(f) or "").strip() for f in gm["article_fields"] if str(item.get(f) or "").strip()]
    if law_vals:
        for idx, lw in enumerate(law_vals):
            art = art_vals[idx] if idx < len(art_vals) else (art_vals[0] if art_vals else "")
            if art and not art.startswith("제") and re.match(r"^\d", art):
                art = f"제{art}조" if "조" not in art else f"제{art}"
            candidates.append(("", lw, art, "law_article_fields"))

    # 3. 텍스트(q 등) 내 인라인 법령·조문 참조 자동 추출
    for tf in gm["extract_from_text_fields"]:
        txt = str(item.get(tf) or "").strip()
        if not txt:
            continue
        for ref in extract_statute_refs(txt):
            candidates.append((ref["unit_key"], ref["law_name"], ref["article"], "text_extract"))

    # 4. row_meta 폴백(행 자체에 법령 unit_key나 법령명/조문이 있는 경우)
    meta_uk = str(meta.get("unit_key") or "").strip()
    meta_id = str(meta.get("id") or "").strip()
    if meta_uk and _STATUTE_UNIT_KEY_RE.fullmatch(meta_uk):
        candidates.append((meta_uk, "", "", "row_meta"))
    elif meta_id and _SCHEMATAG_ID_RE.match(meta_id):
        m_id = _SCHEMATAG_ID_RE.match(meta_id)
        if m_id:
            mk = make_unit_key(m_id.group(1), m_id.group(2), m_id.group(3) or "", "본문")
            candidates.append((mk, str(meta.get("law") or ""), m_id.group(3) or "", "row_meta"))
    elif meta.get("law") and meta.get("art") and re.search(r"(?:법|시행령|시행규칙|조례|규칙)$", str(meta.get("law") or "").strip()):
        candidates.append(("", str(meta["law"]).strip(), str(meta["art"]).strip(), "row_meta"))

    out: list[dict[str, Any]] = []
    seen_targets: set[str] = set()
    rel = gm["relation"]
    for uk, lw, art, src in candidates:
        if art and not art.startswith("제") and re.match(r"^\d", art):
            art = f"제{art}조" if "조" not in art else f"제{art}"
        matched = _match_statute_in_ledger(ledger, unit_key=uk, law_name=lw, article=art)
        if matched is not None:
            resolved_uk = str(matched.get("unit_key") or "")
            target_key = resolved_uk
            human_key = str(matched.get("human_key") or resolved_uk)
            res_law = str(matched.get("law_name") or lw)
            res_art = str(matched.get("article") or art)
            eid = matched.get("eid")
            in_ledger = True
        elif uk:
            resolved_uk = uk
            target_key = uk
            human_key = uk
            res_law = lw
            res_art = art
            eid = None
            in_ledger = False
        elif lw:
            resolved_uk = None
            s_lw = slug(lw)
            target_key = f"LAW_REF:{s_lw}/{art}" if art else f"LAW_REF:{s_lw}"
            human_key = f"{s_lw}/{art}" if art else s_lw
            res_law = lw
            res_art = art
            eid = None
            in_ledger = False
        else:
            continue

        if target_key in seen_targets:
            continue
        seen_targets.add(target_key)
        out.append({
            "relation": rel,
            "target_key": target_key,
            "unit_key": resolved_uk,
            "human_key": human_key,
            "law_name": res_law,
            "article": res_art,
            "matched_in_ledger": in_ledger,
            "eid": eid,
            "source": src,
        })
    return out


# --- 정식 프로덕션 가드 ①: 행정정음 공공 UX 라이팅 (public_ux_writing_v2, B-2 ux_v24+ 승격) ---

_UX2_VALID_CRITERIA = frozenset({
    "C1_ONE_SIDED_CMD",
    "C2_WARNING_FIRST",
    "C3_COERCED_PLEDGE",
    "C4_RESULT_ONLY_NO_NEXT",
    "C5_HARD_MOMENT_NO_EMPATHY",
    "C6_JARGON_CODE_TYPO",
})
_UX2_PRINCIPLE_BY_CRIT = {
    "C1_ONE_SIDED_CMD": "존중·공감",
    "C2_WARNING_FIRST": "존중·공감",
    "C3_COERCED_PLEDGE": "존중·공감",
    "C4_RESULT_ONLY_NO_NEXT": "완결된 행동 안내",
    "C5_HARD_MOMENT_NO_EMPATHY": "존중·공감",
    "C6_JARGON_CODE_TYPO": "명확한 설명",
}
_UX2_RE_PROC = re.compile(r"처리\s*절차|처\s*리\s*절\s*차")
_UX2_RE_LAWNAME = re.compile(r"「[^」]{1,90}」")
_UX2_RE_LAW_TITLE_PLAIN = re.compile(
    r"[가-힣0-9·\s]{2,40}(?:처벌|벌칙|범죄|폭력|과태료)[^,.\n]{0,25}(?:법률|특례법|시행령|시행규칙|법(?=\s|제|\(|$))"
)
_UX2_RE_REQ_LIST = re.compile(
    r"(?:이하|이상|미만|초과|있|없|아닐|일|갖출|받은|해당할|속할|충족할|아니할)\s*것(?=[\s.,)」|]|$)"
)
_UX2_RE_GWIHA_ADDRESSEE = re.compile(r"귀하(?![가-힣])")
_UX2_RE_GWIHA_SUBJ = re.compile(r"귀하(?:께서는|께서|는)\s*\S")
_UX2_RE_C1_PURE = re.compile(
    r"하시오|(?:적|쓰|고르|붙이)으?시오|요망(?!\s*사항)|"
    r"(?:기재|기입|작성|적을|표기|제출|첨부|지참|표시|체크|서명|날인|기명날인|확인)\s*(?:하여야\s*)?할?\s*것(?=[\s.,)」|※]|$)|적을\s*것|"
    r"엄수|하지\s*말\s*것|(?<![가-힣])바람(?=[.\s|]|$)|(?<=기\s)바람|"
    r"귀하(?:께서는|께서|는)\s*\S|"
    r"(?:지참|제시|제출|신청|신고|방문|등록|작성|기재|첨부)(?:하여야|해야)\s*함|제출하면\s*된다|민원사무임"
)
_UX2_RE_C1_STRONG_CMD = re.compile(r"하시오|할\s*것|요망|엄수|해야\s*함|하여야\s*함")
_UX2_RE_C1_COERCIVE_CTX = re.compile(
    r"제한|불이익|처벌|과태료|벌금|박탈|상실|하여야\s*합니다|해야\s*합니다|할\s*수\s*없|금지|부과|취소|강제|고발"
)
_UX2_RE_WARN_CUE = re.compile(
    r"과태료(?:가|를|에|의|로)?\s*(?:부과|처|물|됩|될|대상)|\d+만\s*원\s*이하의\s*과태료|"
    r"징역|벌금(?!\s*등에\s*관한)|처벌(?:을\s*받|받|됩|될|에\s*처|할\s*수|대상)|고발(?:될|됩|할\s*수|합니다|조치)|수사의뢰|"
    r"환수(?:될|됩|되|하|할|조치|처분|합니다|함)|제재부가금|"
    r"(?:거짓|허위)(?:이나|으로|의|로)?\s*(?:기재|작성|신고|신청|제출|사실|진술|자료|서류|방법)|"
    r"부정\s*수급|반려(?:될|됩|되|합니다|할\s*수)|취소(?:될|됩|되며|되고|되거나|되어|할\s*수)|"
    r"압류(?:될|됩|처분|조치|합니다|할\s*수)|불이익(?:을\s*받|이\s*있|이\s*발생|처분)"
)
_UX2_RE_WARN_PROTECTIVE = re.compile(
    r"압류\s*금지|압류\s*방지|불이익(?:은|이)?\s*없|불이익을\s*받지\s*(?:않|아니)|"
    r"(?:과태료|벌금|처벌|가산세)[를을]?\s*(?:부과하지|처하지)\s*(?:않|아니)|면제|제외|환수금"
)
_UX2_RE_FORM_FOOTER = re.compile(
    r"귀하\s*(?:유\s*의\s*사\s*항|작\s*성\s*방\s*법|첨\s*부\s*서\s*류|신\s*청\s*인\s*제\s*출\s*서\s*류)|"
    r"유\s*의\s*사\s*항\s*1\.|작\s*성\s*방\s*법\s*[①1\.]|\d+\.\s*유\s*의\s*사\s*항|유\s*의\s*사\s*항\s*[가1①\-\*]"
)
_UX2_RE_C2_ROUTINE_RETURN = re.compile(
    r"(?:신고증|허가증|등록증|지정서|증명서|자격증|면허증)[을를]?\s*반납|폐업\s*신고를\s*하는\s*경우"
)
_UX2_RE_OBLIG_SRC = re.compile(r"(?:하여야|해야)\s*(?:함|합니다|한다)")
_UX2_RE_PERMISSIVE_RW = re.compile(r"(?:하실|할)\s*수\s*있습니다|하시면\s*됩니다")
_UX2_RE_OBLIG_RW = re.compile(
    r"해\s*주세요|해\s*주시기\s*바랍니다|하셔야\s*합니다|해야\s*합니다|하여야\s*합니다|"
    r"제출해\s*주세요|신고해\s*주세요|신청해\s*주세요|등록해\s*주세요|지켜\s*주시기"
)
_UX2_RE_C3_CUE = re.compile(
    r"이의(?:를)?\s*제기하지\s*(?:않겠|아니하겠|아니할\s*것|않을\s*것|않고|아니하고|않음을|않습니다|아니합니다)|"
    r"감수하겠|감수할\s*것|감수합니다|모든\s*책임|"
    r"위압\s*없이|강요\s*없이|일체의\s*(?:이의|청구|책임)|어떠한\s*(?:이의|청구|요구)|청구하지\s*(?:않겠|않을\s*것|아니할\s*것)|"
    r"책임은\s*[^.\n]{0,20}?(?:신청자|신청인|민원인|작성자|이용자|본인)에게\s*있|책임지지\s*(?:않|아니)|"
    r"(?:본인은|나는|신청인은|보증인은|위\s*사람은).{0,60}?(?:민[·ㆍ\s]*형사상|책임을\s*지겠|책임을\s*질\s*것)|"
    r"민[·ㆍ\s]*형사상(?:의)?\s*책임을\s*(?:질\s*것|지겠|감수)"
)
_UX2_RE_NEG_TITLE = re.compile(r"반려|불허가|불가|불승인|거부|부적합|기각|각하|불인정|부지급|불합격|불수리")
_UX2_RE_NOTICE_TITLE = re.compile(r"통지|통보|결정서|알림")
_UX2_RE_C4_EXCL = re.compile(r"신청서|신고서|청구서|대장|요청서|요청\s*상황")
_UX2_RE_REMEDY = re.compile(
    r"이의\s*신청|이의를\s*(?:신청|제기)|이의가\s*있|재심사|재심의|심사\s*(?:를\s*)?청구|심사청구|"
    r"불복|권리\s*구제|구제\s*절차|행정\s*심판|행정\s*소송|심판\s*청구|소송을\s*제기|보완|재신청|다시\s*신청|문의"
)
_UX2_RE_HARD_TITLE = re.compile(r"사망|장제|장례|실종|재난|재해|유족|유가족|장애|위기|피해자|학대|폭력|긴급지원|구조금|사산|산재")
_UX2_RE_HARD_EXCL = re.compile(
    r"투표|후보자|무사고|도서관자료|의료제품|사서함|고용장려금|포상금|시설|기관|지정|인가|설치|사업|업체|기업|"
    r"교육|자격|종사자|부담금|멸종|운영|전담|관리자|확인증|통지|통보|대장|결과|기각|보고|협의서|조사표|증명서|인증|"
    r"장애물|전파\s*장애|장애\s*보고|사고\s*(?:보고|발생|조사)|재해\s*(?:예방|위험|영향)|선박|항공|철도|가스|화약|원자력|위험물|"
    r"지급\s*정지|정지\s*해제|정지[·ㆍ]|해제\s*신청|변경\s*신고|"
    r"법인|단체|협회|조합|센터|"
    r"재발급|취소|신상\s*신고|변경|갱신|반납|카드|등록증|교부"
)
# '<benefit> <procedure> 청구서' asks to change a benefit already granted (정산·전환·분할 …), not for first help.
# Words that still mean a first claim are listed, so any other procedure noun counts as a follow-up.
_UX2_RE_BENEFIT_FOLLOWUP = re.compile(
    r"(?:연금|급여|수당|일시금|보상금|지원금)\)?\s+"
    r"(?!(?:미|선|재)?지급|지원|수급\s|수령\s|신청|청구|최초|신규|추가|긴급|우선|조기|사전|및|또는|등\s)"
    r"[가-힣]{2,}\s+(?:청구서|신청서|신고서)"
)


def _ux2_is_hard_moment(title: str) -> bool:
    """사망·유족·피해 등으로 처음 도움을 구하는 서식인지 제목으로 판정한다."""
    return bool(
        _UX2_RE_HARD_TITLE.search(title)
        and not _UX2_RE_HARD_EXCL.search(title)
        and not _UX2_RE_BENEFIT_FOLLOWUP.search(title)
    )


_UX2_RE_EMP_HELP = re.compile(
    r"(?<![가-힣])위로(?!금|보상)|애도|명복|힘드시|힘든\s*시기|상담|문의하시|문의\s*바|문의처|문의전화|"
    r"도와\s*드|도움을\s*(?:드|받으실)|콜센터|국번\s*없이|지원받을\s*수|129|1350"
)
_UX2_RE_C6_CUE = re.compile(
    r"(?<![가-힣])당해|익일|(?<![가-힣])상기(?!\s*(?:시키|하여\s*주|도|되))|유첨|지참|"
    r"(?<![안가-힣])내방(?!문|법|식|송)|에\s*의거|에\s*한하여|에\s*한함|에\s*한한다|"
    r"(?<![가-힣])불요(?=[)\]\s.,]|$)|필히|제반|(?<![가-힣])하기(?:의|와)|민원인은|"
    r"민원24|갈음|개서|\(약호\)|[A-Z]\d{3}[A-Z]?|(?<![가-힣A-Za-z])(?:byte|바이트)|(?<![취획납습터설소체])득하|"
    r"(?:을|를|기관|청|장|관서)\s*경유(?:하여|하는|하여야|한|해)|0000-0000"
)
_UX2_RE_FUEL = re.compile(r"휘발유|연료|LPG|엘피지|경유차|경유\s*자동차|디젤|등유|리터|ℓ|중유|유종")


def _ux2_norm_ws(s: str) -> str:
    return _WS_RE.sub(" ", _normalize_guard_text(s)).strip()


def _ux2_norm_loose(s: str) -> str:
    cleaned = re.sub(r"[\"'`‘’“”「」『』\[\]()]", "", _normalize_guard_text(s))
    return _WS_RE.sub(" ", cleaned).strip()


def _ux2_subquote_in_text(quote: str, text: str) -> bool:
    q = _ux2_norm_ws(quote)
    t = _ux2_norm_ws(text)
    if len(q) < 2:
        return False
    if q in t:
        return True
    q_ns = _WS_RE.sub("", q)
    t_ns = _WS_RE.sub("", t)
    return len(q_ns) >= 4 and q_ns in t_ns


def _ux2_val_in_subquote(val: str, quote: str) -> bool:
    v = _ux2_norm_ws(val)
    q = _ux2_norm_ws(quote)
    if not v or not q:
        return False
    if v in q:
        return True
    vl = _ux2_norm_loose(v)
    ql = _ux2_norm_loose(q)
    if len(vl) >= 2 and vl in ql:
        return True
    v_ns = _WS_RE.sub("", vl)
    q_ns = _WS_RE.sub("", ql)
    return len(v_ns) >= 2 and v_ns in q_ns


def _ux2_extract_snippet(text: str, start: int, end: int, pad: int = 45) -> str:
    lo = max(0, start - pad)
    hi = min(len(text), end + pad)
    seg = text[lo:hi]
    if lo > 0:
        m = re.search(r"[\n.!?]\s*", seg[:pad])
        if m:
            seg = seg[m.end():]
    if hi < len(text):
        m = re.search(r"[.!?\n]", seg[max(0, len(seg) - pad):])
        if m:
            seg = seg[:max(0, len(seg) - pad) + m.end()]
    return _ux2_norm_ws(seg)


def _ux2_doc_context(source_text: str, row_meta: dict[str, Any] | None = None) -> dict[str, Any]:
    meta = row_meta if isinstance(row_meta, dict) else {}
    text = _normalize_guard_text(source_text or meta.get("text") or "", preserve_newlines=True)
    raw_src = str(meta.get("source") or "").strip().lower()
    is_minwon = (
        "minwon" in raw_src
        or "[문서유형] 웹 민원안내문" in text
        or ("[사무명]" in text and "[근거법령]" in text)
    )
    title = _ux2_norm_ws(str(meta.get("title") or ""))
    if not title:
        m_t = re.search(r"\[(?:서식명|사무명|제목)\]\s*([^\n]+)", text)
        if m_t:
            title = _ux2_norm_ws(m_t.group(1))
    body_norm = _ux2_norm_ws(str(meta.get("body_norm") or ""))
    if not body_norm:
        m_b = re.search(r"\[본문\]\s*(.*)", text, re.S)
        body_norm = _ux2_norm_ws(m_b.group(1) if m_b else text)
    if "proc_pos" in meta and isinstance(meta["proc_pos"], int):
        proc_pos = meta["proc_pos"]
    else:
        m_p = _UX2_RE_PROC.search(body_norm)
        proc_pos = m_p.start() if m_p else -1
    if "is_apply" in meta and meta["is_apply"] is not None:
        is_apply = int(meta["is_apply"])
    else:
        is_apply = 0 if (
            not is_minwon
            and title
            and _UX2_RE_NEG_TITLE.search(title)
            and _UX2_RE_NOTICE_TITLE.search(title)
            and not _UX2_RE_C4_EXCL.search(title)
        ) else 1
    return {
        "source": "minwon" if is_minwon else "form",
        "title": title,
        "text": text,
        "body_norm": body_norm,
        "proc_pos": proc_pos,
        "is_apply": is_apply,
    }


def _ux2_c2_cutoff(ctx: dict[str, Any], scan_text: str) -> int:
    if ctx["source"] != "form" or ctx["is_apply"] != 1:
        return len(scan_text)
    limit = int(len(scan_text) * 0.45)
    m_foot = _UX2_RE_FORM_FOOTER.search(scan_text)
    if m_foot:
        limit = min(limit, m_foot.start())
    return limit


def prescan_public_ux_writing_v2(
    row_or_text: dict[str, Any] | str,
    *,
    row_meta: dict[str, Any] | None = None,
) -> list[dict[str, str]]:
    """행정정음 공공 UX 라이팅 v2 1단계($0, <1ms): 6대 기준 후보 구간을 결정론적으로 탐지한다.

    외부 호출용: 태깅 배치를 만드는 쪽에서 부르며, 이 저장소의 명령은 부르지 않는다.
    """
    if isinstance(row_or_text, dict):
        ctx = _ux2_doc_context(str(row_or_text.get("text") or ""), row_meta=row_or_text)
    else:
        ctx = _ux2_doc_context(str(row_or_text or ""), row_meta=row_meta)

    cands: list[dict[str, str]] = []
    source = ctx["source"]
    title = ctx["title"]
    text = ctx["text"]
    body_norm = ctx["body_norm"]
    proc_pos = ctx["proc_pos"]

    if source == "form":
        scan_text = body_norm[:proc_pos] if proc_pos >= 0 else body_norm
    else:
        t = re.sub(r"\[근거법령\].*", "", text, flags=re.S)
        t = re.sub(r"\[접수-처리\][^\n]*", "", t)
        scan_text = _ux2_norm_ws(t)

    # C1
    for m in _UX2_RE_C1_PURE.finditer(scan_text):
        snip = _ux2_extract_snippet(scan_text, m.start(), m.end())
        if _UX2_RE_REQ_LIST.search(snip) and not re.search(r"하시오|요망|엄수|하지\s*말\s*것|하여야\s*함|해야\s*함", snip):
            continue
        if _UX2_RE_GWIHA_SUBJ.search(snip) and not _UX2_RE_C1_STRONG_CMD.search(snip):
            if not _UX2_RE_C1_COERCIVE_CTX.search(snip):
                continue
        cands.append({"criterion": "C1_ONE_SIDED_CMD", "matched": m.group(0), "span": snip})
        break

    # C2
    c2_lim = _ux2_c2_cutoff(ctx, scan_text)
    scan_c2 = scan_text[:c2_lim]
    masked = _UX2_RE_LAWNAME.sub(lambda mm: " " * len(mm.group(0)), scan_c2)
    masked = _UX2_RE_LAW_TITLE_PLAIN.sub(lambda mm: " " * len(mm.group(0)), masked)
    for m in _UX2_RE_WARN_CUE.finditer(masked):
        snip = _ux2_extract_snippet(scan_text, m.start(), m.end())
        if _UX2_RE_WARN_PROTECTIVE.search(snip) or _UX2_RE_C2_ROUTINE_RETURN.search(snip):
            continue
        cands.append({"criterion": "C2_WARNING_FIRST", "matched": m.group(0), "span": snip})
        break

    # C3
    for m in _UX2_RE_C3_CUE.finditer(scan_text):
        snip = _ux2_extract_snippet(scan_text, m.start(), m.end(), pad=55)
        cands.append({"criterion": "C3_COERCED_PLEDGE", "matched": m.group(0), "span": snip})
        break

    # C4
    if source == "form":
        if _UX2_RE_NEG_TITLE.search(title) and _UX2_RE_NOTICE_TITLE.search(title) and not _UX2_RE_C4_EXCL.search(title):
            if not _UX2_RE_REMEDY.search(body_norm):
                m_sent = re.search(
                    r"[^.\n]{10,120}(?:통지|통보|결정|반려|불허가|불가|부지급|기각|불합격|알려드립니다|알립니다)[^.\n]{0,40}",
                    body_norm,
                )
                span = _ux2_norm_ws(m_sent.group(0)) if m_sent else title
                cands.append({"criterion": "C4_RESULT_ONLY_NO_NEXT", "matched": "부정통지 다음행동 누락", "span": span})

    # C5
    if _ux2_is_hard_moment(title):
        if not _UX2_RE_EMP_HELP.search(body_norm):
            cands.append({"criterion": "C5_HARD_MOMENT_NO_EMPATHY", "matched": "힘든순간 지원연계 부재", "span": title})

    # C6
    seen_j: set[str] = set()
    for m in _UX2_RE_C6_CUE.finditer(scan_text):
        tok = m.group(0).strip()
        if tok in seen_j:
            continue
        snip = _ux2_extract_snippet(scan_text, m.start(), m.end())
        if "경유" in tok and _UX2_RE_FUEL.search(snip):
            continue
        seen_j.add(tok)
        cands.append({"criterion": "C6_JARGON_CODE_TYPO", "matched": tok, "span": snip})
        if len(seen_j) >= 2:
            break

    return cands[:4]


def validate_public_ux_writing_v2(
    item: dict[str, Any],
    source_text: str,
    *,
    row_meta: dict[str, Any] | None = None,
    items_in_row: list[dict[str, Any]] | None = None,
) -> list[dict[str, str]]:
    """행정정음 공공 UX 라이팅 v2(B-2 ux_v24+ 실증 통과 규격) 결정론 검증기.

    검증 규칙(G1~G6):
      - G1: q_problem_span 원문 100% 일치 및 유효 대체문구(suggested_rewrite)
      - G2: 처리절차 도표 및 웹 민원안내문 [근거법령]/[접수-처리] 메타 구간 차단
      - G3: 수신처 '○○장 귀하', 정중한 소유격 '귀하의 신청', 법령 요건 목록('이하일 것') 제외
      - G4: 법령 고유명사('「...처벌에 관한 법률」'), 보호문구('압류금지'/'불이익 없음'),
            서명/유의사항 이후 구간 및 일상 '신고증 반납' 제외
      - G5: G_MODAL_LOCK — 원문 법정 의무('~하여야 함/해야 함')의 임의 표현 약화 차단
      - G6: C3 강제서약 동사 필수, C4 기관 부정통지서+불복부재 필수, C5 위기·유족 한정(받던 급여의 정산·전환/재발급/취소/법인 제외),
            C6 연료 '경유'·'킬로바이트' 제외
    """
    issues: list[dict[str, str]] = []
    if not isinstance(item, dict):
        return [{"code": "invalid_item", "field": "item", "detail": "항목이 dict가 아님"}]

    ctx = _ux2_doc_context(source_text, row_meta=row_meta)
    text = ctx["text"]
    body_norm = ctx["body_norm"]
    title = ctx["title"]
    source = ctx["source"]
    proc_pos = ctx["proc_pos"]

    crit = _normalize_guard_text(item.get("criterion"))
    q = _ux2_norm_ws(str(item.get("q_problem_span") or item.get("q") or ""))
    rw = _ux2_norm_ws(str(item.get("suggested_rewrite") or ""))
    ptype = _ux2_norm_ws(str(item.get("problem_type") or ""))

    def add(code: str, field: str, detail: str) -> None:
        issues.append({"code": code, "field": field, "detail": detail})

    if crit not in _UX2_VALID_CRITERIA:
        add("ux2_invalid_criterion", "criterion", f"허용되지 않는 기준 코드: {crit!r}")
        return issues

    expected_pr = _UX2_PRINCIPLE_BY_CRIT[crit]
    actual_pr = _normalize_guard_text(item.get("principle"))
    if actual_pr and actual_pr != expected_pr:
        add("ux2_principle_mismatch", "principle", f"{crit}는 원칙 '{expected_pr}'와 짝지어야 함(현재: {actual_pr!r})")

    if not q or len(q) < 2 or not _ux2_subquote_in_text(q, text):
        add("ux2_quote_not_in_text", "q_problem_span", "q_problem_span이 원문에 그대로 없음")
        return issues

    if not rw or len(rw) < 6 or rw == q:
        add("ux2_bad_rewrite", "suggested_rewrite", "suggested_rewrite가 비어 있거나 너무 짧거나 원문과 동일함")

    # G2: 처리절차 도표 차단
    if source == "form" and proc_pos >= 0:
        before_proc = body_norm[:proc_pos]
        after_proc = body_norm[proc_pos:]
        if _ux2_subquote_in_text(q, after_proc) and not _ux2_subquote_in_text(q, before_proc) and crit in ("C1_ONE_SIDED_CMD", "C6_JARGON_CODE_TYPO"):
            add("ux2_proc_diagram", "q_problem_span", "뒷면 처리절차 도표 구간의 문구는 검수 대상이 아님")

    # G2: 웹 민원안내문 메타 구간([근거법령], [접수-처리]) 차단
    if source == "minwon":
        m_law = re.search(r"\[근거법령\].*", text, re.S)
        m_proc = re.search(r"\[접수-처리\][^\n]*", text)
        meta_sections = ((m_law.group(0) if m_law else "") + " " + (m_proc.group(0) if m_proc else "")).strip()
        citizen_minwon = re.sub(r"\[근거법령\].*", "", text, flags=re.S)
        citizen_minwon = re.sub(r"\[접수-처리\][^\n]*", "", citizen_minwon)
        if meta_sections and _ux2_subquote_in_text(q, meta_sections) and not _ux2_subquote_in_text(q, citizen_minwon):
            if not (crit == "C6_JARGON_CODE_TYPO" and re.search(r"민원24|\(약호\)|[A-Z]\d{3}|0000-0000", q)):
                add("ux2_minwon_meta_section", "q_problem_span", "웹 민원안내문의 [근거법령]/[접수-처리] 메타 구간은 검수 대상이 아님")

    if crit == "C1_ONE_SIDED_CMD":
        # G5: G_MODAL_LOCK — 원문 의무('~하여야 함/해야 함') → 임의 표현 약화 차단
        if _UX2_RE_OBLIG_SRC.search(q) and _UX2_RE_PERMISSIVE_RW.search(rw) and not _UX2_RE_OBLIG_RW.search(rw):
            add("modal_obligation_downgrade", "suggested_rewrite", "원문 법정 의무('~하여야 함/해야 함')를 임의 표현으로 약화함 (G_MODAL_LOCK)")
        # G3: 수신처 '○○ 귀하', 소유격 '귀하의', 법령 요건 목록('이하일 것') 제외
        if _UX2_RE_GWIHA_ADDRESSEE.search(q) and not _UX2_RE_GWIHA_SUBJ.search(q) and not _UX2_RE_C1_PURE.search(q):
            add("ux2_addressee_or_possessive_gwiha", "q_problem_span", "수신처 '귀하' 또는 정중한 소유격 '귀하의'는 명령·일방통보가 아님")
        elif _UX2_RE_REQ_LIST.search(q) and not _UX2_RE_C1_PURE.search(q):
            add("ux2_req_list", "q_problem_span", "법령 요건 목록('~이하일 것' 등)은 명령체가 아님")
        elif not _UX2_RE_C1_PURE.search(q):
            add("ux2_c1_no_pure_cue", "q_problem_span", "명령·지시·음슴체 또는 주격 '귀하는/귀하께서는' 단서가 없음")
        elif _UX2_RE_GWIHA_SUBJ.search(q) and not _UX2_RE_C1_STRONG_CMD.search(q):
            if not _UX2_RE_C1_COERCIVE_CTX.search(q):
                add("ux2_gwiha_benign", "q_problem_span", "권위적·일방 통보 문맥이 없는 일반 '귀하' 안내 문장임")

    elif crit == "C2_WARNING_FIRST":
        # G4: 법령명·보호문구·일상 신고증 반납·서명/유의사항 이후 구간 제외
        q_clean = _UX2_RE_LAWNAME.sub("「법령명」", q)
        q_clean = _UX2_RE_LAW_TITLE_PLAIN.sub("법령명", q_clean)
        if not _UX2_RE_WARN_CUE.search(q_clean):
            add("ux2_c2_law_name_or_no_warn", "q_problem_span", "법령 고유명사 제외 시 실제 경고·처벌 단서가 없음")
        elif _UX2_RE_WARN_PROTECTIVE.search(q_clean) and not _UX2_RE_WARN_CUE.search(_UX2_RE_WARN_PROTECTIVE.sub("", q_clean)):
            add("ux2_c2_protective_phrase", "q_problem_span", "국민 보호 문구('압류금지', '불이익 없음' 등)는 경고가 아님")
        elif _UX2_RE_C2_ROUTINE_RETURN.search(q):
            add("ux2_c2_routine_return", "q_problem_span", "일상적인 신고증·허가증 반납 안내는 경고 최우선 배치가 아님")
        elif source == "form" and ctx["is_apply"] == 1:
            cz = body_norm[:proc_pos] if proc_pos >= 0 else body_norm
            lim = _ux2_c2_cutoff(ctx, cz)
            pos = _ux2_norm_ws(cz).find(q[:18])
            if pos < 0:
                pos = _WS_RE.sub("", cz).find(_WS_RE.sub("", q[:18]))
            is_victim_form = _ux2_is_hard_moment(title)
            if pos >= lim and not is_victim_form:
                add("ux2_c2_after_footer_cutoff", "q_problem_span", f"서식 후반부/유의사항 이후({pos}/{lim}) 경고는 앞배치 대상이 아님")

    elif crit == "C3_COERCED_PLEDGE":
        if not _UX2_RE_C3_CUE.search(q):
            add("ux2_c3_not_coercive_pledge", "q_problem_span", "강제서약·이의불제기 서약 동사나 면책 단서가 없음(단순 각서/조건절 예고 제외)")

    elif crit == "C4_RESULT_ONLY_NO_NEXT":
        if source != "form":
            add("ux2_c4_not_form", "criterion", "C4는 기관 발송 부정결과 통지 서식 전용 기준임")
        elif not title or not (_UX2_RE_NEG_TITLE.search(title) and _UX2_RE_NOTICE_TITLE.search(title)) or _UX2_RE_C4_EXCL.search(title):
            add("ux2_c4_not_neg_notice", "criterion", "기관 발송 부정결과 통지서가 아님(신청서/요청서/대장 제외)")
        elif _UX2_RE_REMEDY.search(body_norm):
            add("ux2_c4_has_remedy", "criterion", "본문에 이미 불복·보완·문의 안내가 포함되어 있음")

    elif crit == "C5_HARD_MOMENT_NO_EMPATHY":
        if not _ux2_is_hard_moment(title):
            add("ux2_c5_not_hard_moment", "criterion", "위기·사망·유족·피해 초기 민원이 아님(받던 급여의 정산·전환, 재발급·취소·지급정지·법인 서식 제외)")
        elif _UX2_RE_EMP_HELP.search(body_norm):
            add("ux2_c5_has_help_link", "criterion", "본문에 이미 위로 또는 상담·지원 연계 안내가 포함되어 있음")

    elif crit == "C6_JARGON_CODE_TYPO":
        if re.search(r"경유\s*기관|\*경유:|송부", q) and not _UX2_RE_C6_CUE.search(re.sub(r"경유\s*기관|\*경유:|송부", "", q)):
            add("ux2_c6_excluded_term", "q_problem_span", "처리절차 메타 용어('경유기관', '*경유:', '송부')는 제외 대상임")
        elif "경유" in q and _UX2_RE_FUEL.search(q) and not _UX2_RE_C6_CUE.search(q.replace("경유", "")):
            add("ux2_c6_fuel_diesel", "q_problem_span", "연료 '경유(디젤)'는 공급자 한자어가 아님")
        elif not _UX2_RE_C6_CUE.search(q) and ("오타" not in ptype and "오기" not in ptype):
            add("ux2_c6_no_jargon_cue", "q_problem_span", "공급자 한자어·폐지 사이트·내부약호·원시 byte·오타 단서가 없음")

    return issues


def guard_public_ux_writing_v2(
    row: dict[str, Any],
    raw_items: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """행정정음 공공 UX 라이팅 v2 배치 가드: (통과 항목 목록, 차단 항목+사유 목록)을 반환한다.

    외부 호출용: 태깅 결과를 한 행씩 거를 때 쓴다. 저장소의 명령은 항목 단위 validate_public_ux_writing_v2를 쓴다.
    """
    passed: list[dict[str, Any]] = []
    dropped: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str]] = set()
    src_text = str(row.get("text") or "")

    for idx, it in enumerate(raw_items or []):
        if not isinstance(it, dict):
            continue
        crit = _normalize_guard_text(it.get("criterion"))
        q = _ux2_norm_ws(str(it.get("q_problem_span") or it.get("q") or ""))
        rw = _ux2_norm_ws(str(it.get("suggested_rewrite") or ""))
        ptype = _ux2_norm_ws(str(it.get("problem_type") or ""))
        reason = _ux2_norm_ws(str(it.get("reason") or ""))

        iss = validate_public_ux_writing_v2(it, src_text, row_meta=row)
        if iss:
            dropped.append({
                "idx": idx,
                "criterion": crit,
                "q_problem_span": q,
                "drop_code": iss[0]["code"],
                "issues": iss,
                "item": it,
            })
            continue

        dkey = (crit, "SINGLETON") if crit in ("C4_RESULT_ONLY_NO_NEXT", "C5_HARD_MOMENT_NO_EMPATHY") else (crit, _ux2_norm_loose(q)[:40])
        if dkey in seen_keys:
            dropped.append({
                "idx": idx,
                "criterion": crit,
                "q_problem_span": q,
                "drop_code": "ux2_duplicate",
                "item": it,
            })
            continue
        seen_keys.add(dkey)

        out_it = {
            "criterion": crit,
            "principle": _UX2_PRINCIPLE_BY_CRIT[crit],
            "problem_type": ptype,
            "q_problem_span": q,
            "reason": reason,
            "suggested_rewrite": rw,
            "q": _ux2_norm_ws(str(it.get("q") or q)),
        }
        for opt_k in ("basis_law", "basis_article"):
            if opt_k in it and it[opt_k] is not None:
                out_it[opt_k] = _ux2_norm_ws(str(it[opt_k]))
        passed.append(out_it)
    return passed, dropped


# --- 정식 프로덕션 가드 ②: 보도자료 정책 메타 v2.0 (press_policy_meta_v20, B-2 press_v23+ 승격) ---

_PRESS20_TITLE_BLOCK = re.compile(
    r"보도\s*설명|설명\s*자료|해명\s*자료|사실은\s*이렇습니다|보도에\s*대한|"
    r"인사\s*발령|부고|현장\s*방문|현장\s*점검|정상\s*회담|순방|축사|"
    r"개최|성료|시상식|기념식|기념\s*행사|포럼|세미나|워크숍|간담회|업무\s*협약|MOU|협약\s*체결|"
    r"캠페인|인식\s*주간|박람회|전시회|설명회|발대식|출범식|개소식|콘서트|페스티벌|무상\s*교육|"
    r"집중\s*단속|특별\s*단속|일제\s*단속|단속\s*실시|안전\s*점검|합동\s*점검|일제\s*점검|집중\s*점검|"
    r"조사\s*계획|실태\s*조사|추진\s*실적|시행\s*\d+\s*(?:년|주년)|누적\s*성과|동향|수출입|통계|"
    r"기술\s*개발|품종\s*개발|개발\s*성공|연구\s*결과|임상|계약\s*체결|"
    r"신청\s*마감|재원\s*소진|유튜브|누리집\s*개편|안내서\s*초안|"
    r"국무회의\s*(?:의결|통과)|본회의\s*통과|상임위\s*의결|전체회의\s*의결|"
    r"종합\s*계획\s*수립|추진\s*방안|활성화\s*방안|제도\s*개선\s*방안|운영\s*방안\s*발표|"
    r"특보|위기\s*경보|수기|취업률|우수\s*사례|선정\s*결과|수상자|수상작|"
    r"지자체\s*선정|대상\s*선정|최종\s*선정|선정\s*통보|선정\s*발표|"
    r"돌파|넘어(?:\s|서|$|[,.!])|초과\s*달성|"
    # Courtesy calls, prevention campaigns and price reports are noise, unless the title goes on to an offer.
    r"(?:면담|예방|물가)(?!.{0,30}(?:신청|접수|모집|융자|바우처|쿠폰|무료|입법\s*예고|지원\s*(?:사업|대상|금|$)))"
)
_PRESS20_LEAD_BLOCK = re.compile(
    r"보도\s*설명|해명\s*자료|보도\s*내용에\s*대한|사실은\s*이렇습니다|"
    r"업무\s*협약(?:\(MOU\))?을\s*체결|MOU를?\s*체결|"
    r"간담회를\s*개최|포럼을\s*개최|워크숍을\s*개최|시상식을\s*개최|기념식을\s*개최|설명회를\s*개최|박람회를\s*개최|"
    r"현장을\s*방문|현장\s*방문에\s*나|집중\s*단속에\s*나|특별\s*단속을\s*실시|안전\s*점검을\s*실시|"
    r"시행\s*\d+\s*(?:년|주년)을\s*맞아|시행\s*이후\s*.*실적|"
    r"국무회의에서\s*의결|국무회의를\s*통과|국회\s*본회의를\s*통과|상임위\s*전체회의.*의결|"
    r"신청을\s*마감|예산\s*소진으로\s*마감|재원\s*소진|"
    r"선정되었다고|선정\s*통보|대상\s*지자체\s*선정|공모.*한\s*결과"
)
_PRESS20_ACTION_NEED = re.compile(
    r"신청|접수|모집|공모|시행|입법\s*예고|행정\s*예고|리콜|결함\s*시정|지원\s*사업|발급|청약|바우처|보조금"
)
_PRESS20_VALID_TYPES = frozenset({"지원·공모·모집", "법령·제도 시행", "입법·행정예고", "리콜·결함시정"})
_PRESS20_PNAME_BAD = re.compile(
    r"단속|점검|조사\s*계획|종합\s*계획|추진\s*방안|활성화\s*방안|보완\s*방안|운영\s*방안|개선\s*방안|"
    r"행사|주간|시상|협약|MOU|포럼|간담회|설명회|안내서|초안|실적|동향|통계|유튜브|개편|캠페인|무상\s*교육"
)
_PRESS20_DATE_HAS_MD = re.compile(r"\d{1,2}\s*월|\d{1,2}\.\s*\d{1,2}|상시|연중|즉시|수시")
_PRESS20_YEAR_ONLY = re.compile(r"^['‘’]?\d{2,4}년(?:도)?(?:부터|까지|중|예정|시행)?$|^올해|^금년|^내년|^작년|^지난해")
_PRESS20_DATE_POS_CUE = re.compile(
    r"시행|적용|신청|접수|모집|공모|예고|개시|발급|지원|개통|운영|실시|접수처|청약|지급|교환|환불|시정|리콜"
)
_PRESS20_DATE_BAD_CUE = re.compile(
    r"의결|통과|발표|개최|체결|발족|단속|점검|마감|소진|진행되었|실적|목표|추진할\s*계획|수립|"
    r"공포\s*후|공포일로부터|시행할\s*계획|예정이다|예정입니다|전망"
)
_PRESS20_DATE_TENTATIVE = re.compile(r"시행될\s*예정|예정으로|예정이며")
_PRESS20_TARGET_BAD_END = re.compile(
    r"(?:있도록|하도록|위하여|위해|한다|된다|있다|합니다|됩니다|경우|직위|대상으로|하는\s*것|내용)\.?$"
)
_PRESS20_TARGET_GENERIC = re.compile(
    r"^(?:국민|일반\s*국민|전\s*국민|대한민국\s*국민|관계자|전\s*부처|중앙부처|기관|패류|선박|현장|차량|제품|어선|유조선|화물선)$"
)
_PRESS20_TARGET_INANIMATE_END = re.compile(
    r"(?:행위|사건|절차|제도|사업|항목|방안|내용|분야|품목|물질|데이터|계획|기준|규정|법령|지침|고시|"
    r"예산|자금|비용|기계|장비|설비|차량|선박|패류|해역|현장|건물|시설물)$"
)
_PRESS20_TARGET_SECONDARY_PROC = re.compile(
    r"이의\s*신청\s*절차|크라우드\s*펀딩|부지급\s*안내|채용\s*또는\s*[가-힣]+(?:의)?\s*(?:임대|대여|사용|구매|납품|계약)|부당(?:하게|한)\s*(?:청탁|압력|강요|요구)|청탁[·ㆍ\s]*압력"
)
# '<val> 치료 비용도 지원 대상': the supported thing is an expense, so <val> is not the recipient.
_PRESS20_TARGET_EXPENSE_TAIL = re.compile(
    r"^\s*(?:[가-힣]+\s*){0,2}(?:비용|비|시술|구입|수리|교체)(?:도|은|는|이|가)\s*(?:지원|보장|급여|신청)\s*(?:대상|범위|항목)"
)
_PRESS20_TARGET_ROLE_CUE = re.compile(
    r"대상(?:은|자|으로|기관|이|을)?|지원\s*대상|신청\s*(?:대상|자격|하려면|가능|할\s*수)|"
    r"참가\s*(?:대상|자격|자를|할\s*수)|참여(?:하는|할\s*수|가능|를\s*원하는)|응모할\s*수|"
    r"모집|선발|신고하도록|신고\s*의무|준수해야|부담한다|밀착\s*지원|지원합니다|지원하기\s*위해|지원\s*받|"
    r"마련하도록|신청\s*할\s*수|이용할\s*수|혜택을\s*받|지급\s*대상|수혜\s*대상"
)
_PRESS20_CHAN_BAD = re.compile(
    r"korea\.kr|으로\s*문의|문의처|유튜브|youtube|보도자료|안내서|고시\)|게재|페이스북|인스타그램|블로그",
    re.I,
)
_PRESS20_CHAN_APPLY_VERB = re.compile(
    r"신청|접수|제출|등록|발급|예약|청구|신고|응모|참여|청약|입력|공고되어|모집"
)
_PRESS20_CHAN_INQUIRY_ONLY = re.compile(
    r"자세한\s*(?:사항|내용)|확인\s*(?:가능|할\s*수)|안내\s*받을\s*수|문의(?:하|는|처)"
)
_PRESS20_PNAME_STOP = frozenset({
    "사업", "제도", "지원", "안내", "공고", "모집", "시행", "개정", "개정안", "년도",
    "2020", "2021", "2022", "2023", "2024", "2025", "2026",
})


def _press20_extract_parts(row_or_text: dict[str, Any] | str, title: str = "") -> tuple[str, str]:
    if isinstance(row_or_text, dict):
        txt = _normalize_guard_text(row_or_text.get("text") or row_or_text.get("body") or "", preserve_newlines=True)
        fallback_title = _normalize_guard_text(title or row_or_text.get("title") or "")
    else:
        txt = _normalize_guard_text(row_or_text or "", preserve_newlines=True)
        fallback_title = _normalize_guard_text(title or "")
    m_title = re.search(r"\[제목\]\s*(.+?)(?=\[부처\]|\[본문\]|\n|$)", txt)
    t = _ux2_norm_ws(m_title.group(1)) if m_title else _ux2_norm_ws(fallback_title)
    m_body = re.search(r"\[본문\]\s*(.*)", txt, re.S)
    b = m_body.group(1).strip() if m_body else txt
    return t, b


def press_policy_pre_gate(row_or_text: dict[str, Any] | str, *, title: str = "") -> tuple[bool, str]:
    """보도자료 메타 v2.0 0원 프리게이트: 보도설명·인사·행사·MOU·단속·실적·선정·돌파/넘어를 API 호출 전 차단한다."""
    t, body = _press20_extract_parts(row_or_text, title=title)
    lead = body[:350]
    m1 = _PRESS20_TITLE_BLOCK.search(t)
    if m1:
        return False, f"PRE_TITLE_BLOCK:{m1.group(0)}"
    m2 = _PRESS20_LEAD_BLOCK.search(lead)
    if m2:
        return False, f"PRE_LEAD_BLOCK:{m2.group(0)}"
    if not _PRESS20_ACTION_NEED.search(t + " " + body[:1200]):
        return False, "PRE_NO_ACTION_CUE"
    return True, "PASS_PREGATE"


def run_pre_gate(schema_spec: dict[str, Any], row: dict[str, Any] | str) -> tuple[bool, str]:
    """스키마의 `pre_gate`(선언적 또는 내장)를 API 호출 전에 무비용($0)으로 실행한다."""
    compiled = compile_declarative_guards(schema_spec)
    pg = compiled.get("pre_gate")
    if not pg:
        return True, "NO_PREGATE"
    if pg["builtin"] in ("press_policy_meta_v20", "press_policy_meta@2.0"):
        return press_policy_pre_gate(row)
    t, body = _press20_extract_parts(row)
    lead = body[:pg["lead_chars"]]
    for rx in pg["title_block_regex"]:
        m = rx.search(t)
        if m:
            return False, f"PRE_TITLE_BLOCK:{m.group(0)}"
    for rx in pg["lead_block_regex"]:
        m = rx.search(lead)
        if m:
            return False, f"PRE_LEAD_BLOCK:{m.group(0)}"
    if pg["require_action_regex"]:
        hay = t + " " + body[:pg["action_chars"]]
        if not any(rx.search(hay) for rx in pg["require_action_regex"]):
            return False, "PRE_NO_ACTION_CUE"
    return True, "PASS_PREGATE"


def _press20_check_effective_date(val: str, subq: str, body: str) -> str | None:
    if not (_ux2_subquote_in_text(subq, body) and _ux2_val_in_subquote(val, subq)):
        return "eff_quote_fail"
    if _PRESS20_YEAR_ONLY.search(val) or not _PRESS20_DATE_HAS_MD.search(val):
        return "eff_no_md"
    if not _PRESS20_DATE_POS_CUE.search(subq):
        return "eff_no_pos_cue"
    if _PRESS20_DATE_BAD_CUE.search(subq):
        if not re.search(
            r"신청\s*기간|접수\s*기간|모집\s*기간|공모\s*기간|예고\s*기간|부터\s*(?:시행|신청|접수|모집|개시|발급|지원)",
            subq,
        ):
            return "eff_bad_cue"
    if _PRESS20_DATE_TENTATIVE.search(subq) and not re.search(r"신청|접수|모집|공모|예고", subq):
        return "eff_tentative"
    return None


def _press20_check_target(val: str, subq: str, body: str, policy_name: str) -> str | None:
    if not (_ux2_subquote_in_text(subq, body) and _ux2_val_in_subquote(val, subq)):
        return "tgt_quote_fail"
    if len(val) > 35 or _PRESS20_TARGET_BAD_END.search(val) or _PRESS20_TARGET_GENERIC.search(val):
        return "tgt_form_or_generic"
    if _PRESS20_TARGET_INANIMATE_END.search(val) or _PRESS20_TARGET_EXPENSE_TAIL.search(subq.partition(val)[2]):
        return "tgt_inanimate_end"
    if _PRESS20_TARGET_SECONDARY_PROC.search(subq) and not any(k in policy_name for k in ("이의신청", "크라우드")):
        return "tgt_secondary_proc"
    if not _PRESS20_TARGET_ROLE_CUE.search(subq):
        return "tgt_no_role_cue"
    return None


def _press20_check_apply_channel(val: str, subq: str, body: str) -> str | None:
    if not (_ux2_subquote_in_text(subq, body) and _ux2_val_in_subquote(val, subq)):
        return "ch_quote_fail"
    if len(val) > 80 or _PRESS20_CHAN_BAD.search(val):
        return "ch_bad_domain"
    if not _PRESS20_CHAN_APPLY_VERB.search(subq):
        return "ch_no_apply_verb"
    if _PRESS20_CHAN_INQUIRY_ONLY.search(subq) and not re.search(r"신청|접수|제출|등록|발급|예약|응모|청약", subq):
        return "ch_inquiry_only"
    return None


def _press20_check_related_law(val: str, subq: str, body: str) -> str | None:
    if not (_ux2_subquote_in_text(subq, body) and _ux2_val_in_subquote(val, subq)):
        return "law_quote_fail"
    if not re.search(r"법|시행령|시행규칙|조례|규정|고시|훈령|예규|지침", val):
        return "law_not_statute"
    return None


def guard_press_policy_meta_v20(
    row_or_text: dict[str, Any] | str,
    raw_items: list[dict[str, Any]] | dict[str, Any],
    *,
    is_actionable_policy: bool = True,
    reject_reason: str = "",
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """보도자료 정책 메타 v2.0 프리게이트 + 칸별 서브쿼트 부분 칸 강등 가드.

    - 프리게이트(노이즈 보도자료)는 0원으로 전체 차단한다.
    - `target`·`effective_date`·`apply_channel`·`related_law` 중 일부 칸만 역할단서/서브쿼트 미충족이면
      해당 칸만 빈 문자열로 강등(`slot_clears` 기록)하고 나머지 정확한 칸은 보존한다.
    - 강등 후 `effective_date`와 `apply_channel`이 모두 비어 있으면 항목을 최종 차단한다.
    외부 호출용: 태깅 결과를 한 행씩 거를 때 쓰며, 이 저장소의 명령은 부르지 않는다.
    """
    ok_pre, why_pre = press_policy_pre_gate(row_or_text)
    if not ok_pre:
        return [], [{"idx": -1, "drop_code": why_pre}]

    if isinstance(raw_items, dict):
        if raw_items.get("is_actionable_policy") is False:
            return [], [{
                "idx": -1,
                "drop_code": "MODEL_NON_ACTIONABLE",
                "reason": str(raw_items.get("reject_reason") or ""),
            }]
        items_list = raw_items.get("items") or []
    else:
        if not is_actionable_policy:
            return [], [{"idx": -1, "drop_code": "MODEL_NON_ACTIONABLE", "reason": reject_reason}]
        items_list = raw_items or []

    title, body = _press20_extract_parts(row_or_text)
    head_zone = title + " " + body[:500]
    passed: list[dict[str, Any]] = []
    dropped: list[dict[str, Any]] = []

    for idx, raw_it in enumerate(items_list):
        if not isinstance(raw_it, dict):
            continue
        it = {
            k: _ux2_norm_ws(str(raw_it.get(k) or ""))
            for k in (
                "policy_type", "policy_name", "q_policy_name",
                "effective_date", "q_effective_date",
                "target", "q_target",
                "apply_channel", "q_apply_channel",
                "related_law", "q_related_law",
            )
        }
        slot_clears: list[str] = []

        def rej(code: str) -> None:
            dropped.append({
                "idx": idx,
                "policy_name": it["policy_name"],
                "drop_code": code,
                "slot_clears": list(slot_clears),
                "item": dict(it),
            })

        if it["policy_type"] not in _PRESS20_VALID_TYPES:
            rej("DROP_INVALID_POLICY_TYPE"); continue
        if not it["policy_name"] or len(it["policy_name"]) > 55:
            rej("DROP_BAD_POLICY_NAME"); continue
        if _PRESS20_PNAME_BAD.search(it["policy_name"]):
            rej("DROP_GENRE_POLICY_NAME"); continue
        if it["policy_name"].endswith("개정안") and it["policy_type"] != "입법·행정예고" and not it["effective_date"]:
            rej("DROP_UNCONFIRMED_BILL"); continue
        if not (_ux2_subquote_in_text(it["q_policy_name"], body) and _ux2_val_in_subquote(it["policy_name"], it["q_policy_name"])):
            rej("DROP_Q_POLICY_NAME_FAIL"); continue
        pn_tokens = [w for w in re.findall(r"[가-힣A-Za-z0-9]{2,}", it["policy_name"]) if w not in _PRESS20_PNAME_STOP]
        if pn_tokens and not any(tok in head_zone for tok in pn_tokens):
            rej("DROP_NOT_IN_HEAD_LEAD"); continue

        # Slot 1: effective_date (부분 칸 강등)
        if it["effective_date"]:
            err = _press20_check_effective_date(it["effective_date"], it["q_effective_date"], body)
            if err:
                slot_clears.append(err)
                it["effective_date"] = ""
                it["q_effective_date"] = ""
        else:
            it["q_effective_date"] = ""

        # Slot 2: target (부분 칸 강등)
        if it["target"]:
            err = _press20_check_target(it["target"], it["q_target"], body, it["policy_name"])
            if err:
                slot_clears.append(err)
                it["target"] = ""
                it["q_target"] = ""
        else:
            it["q_target"] = ""

        # Slot 3: apply_channel (부분 칸 강등)
        if it["apply_channel"]:
            err = _press20_check_apply_channel(it["apply_channel"], it["q_apply_channel"], body)
            if err:
                slot_clears.append(err)
                it["apply_channel"] = ""
                it["q_apply_channel"] = ""
        else:
            it["q_apply_channel"] = ""

        # Slot 4: related_law (부분 칸 강등)
        if it["related_law"]:
            err = _press20_check_related_law(it["related_law"], it["q_related_law"], body)
            if err:
                slot_clears.append(err)
                it["related_law"] = ""
                it["q_related_law"] = ""
        else:
            it["q_related_law"] = ""

        if not it["effective_date"] and not it["apply_channel"]:
            rej("DROP_NO_EFF_OR_CHANNEL"); continue

        # 근거 q 합성(기존 q가 유효하면 보존, 없거나 강등으로 변했으면 살아남은 서브쿼트 합산)
        raw_q = _ux2_norm_ws(str(raw_it.get("q") or ""))
        if raw_q and _ux2_subquote_in_text(raw_q, body) and _ux2_subquote_in_text(it["q_policy_name"], raw_q):
            it["q"] = raw_q
        else:
            uniq_qs: list[str] = []
            for qk in ("q_policy_name", "q_effective_date", "q_target", "q_apply_channel", "q_related_law"):
                qv = it[qk]
                if qv and qv not in uniq_qs:
                    uniq_qs.append(qv)
            it["q"] = SEP.join(uniq_qs)

        it["slot_clears"] = slot_clears
        passed.append(it)
    return passed, dropped


def validate_press_policy_meta_v20(
    item: dict[str, Any],
    source_text: str,
    *,
    row_meta: dict[str, Any] | None = None,
    items_in_row: list[dict[str, Any]] | None = None,
) -> list[dict[str, str]]:
    """보도자료 정책 메타 v2.0 엄격 검증기 (`validate_schema_item` 및 `ontology-schema check` 연동)."""
    issues: list[dict[str, str]] = []
    if not isinstance(item, dict):
        return [{"code": "invalid_item", "field": "item", "detail": "항목이 dict가 아님"}]

    def add(code: str, field: str, detail: str) -> None:
        issues.append({"code": code, "field": field, "detail": detail})

    src_title = str((row_meta or {}).get("title") or "")
    ok_pre, why_pre = press_policy_pre_gate(source_text, title=src_title)
    if not ok_pre:
        add("press20_pre_gate_blocked", "policy_name", f"비대상 보도자료 프리게이트 차단({why_pre})")
        return issues

    title, body = _press20_extract_parts(source_text, title=src_title)
    head_zone = title + " " + body[:500]
    ptype = _ux2_norm_ws(str(item.get("policy_type") or ""))
    pname = _ux2_norm_ws(str(item.get("policy_name") or ""))
    q_pname = _ux2_norm_ws(str(item.get("q_policy_name") or ""))
    eff = _ux2_norm_ws(str(item.get("effective_date") or ""))
    q_eff = _ux2_norm_ws(str(item.get("q_effective_date") or ""))
    tgt = _ux2_norm_ws(str(item.get("target") or ""))
    q_tgt = _ux2_norm_ws(str(item.get("q_target") or ""))
    ch = _ux2_norm_ws(str(item.get("apply_channel") or ""))
    q_ch = _ux2_norm_ws(str(item.get("q_apply_channel") or ""))
    rlaw = _ux2_norm_ws(str(item.get("related_law") or ""))
    q_rlaw = _ux2_norm_ws(str(item.get("q_related_law") or ""))

    if ptype not in _PRESS20_VALID_TYPES:
        add("press20_invalid_policy_type", "policy_type", f"허용되지 않는 policy_type: {ptype!r}")
    if not pname or len(pname) > 55:
        add("press20_bad_policy_name", "policy_name", "policy_name이 비어 있거나 55자 초과")
    elif _PRESS20_PNAME_BAD.search(pname):
        add("press20_genre_policy_name", "policy_name", "행사·단속·점검·실적·미확정 방안 명칭은 정책명이 아님")
    elif pname.endswith("개정안") and ptype != "입법·행정예고" and not eff:
        add("press20_unconfirmed_bill", "policy_name", "확정 시행일·입법예고 없는 개정안은 추출 불가")

    if not (_ux2_subquote_in_text(q_pname, body) and _ux2_val_in_subquote(pname, q_pname)):
        add("press20_q_policy_name_fail", "q_policy_name", "q_policy_name이 [본문]에 없거나 policy_name을 받치지 못함")
    else:
        pn_tokens = [w for w in re.findall(r"[가-힣A-Za-z0-9]{2,}", pname) if w not in _PRESS20_PNAME_STOP]
        if pn_tokens and not any(tok in head_zone for tok in pn_tokens):
            add("press20_not_in_head_lead", "policy_name", "제목·도입 500자에 없는 부수 안내('한편~' 등)임")

    if eff:
        err = _press20_check_effective_date(eff, q_eff, body)
        if err:
            add(f"press20_{err}", "q_effective_date", f"effective_date/q_effective_date 검증 실패({err})")
    if tgt:
        err = _press20_check_target(tgt, q_tgt, body, pname)
        if err:
            add(f"press20_{err}", "q_target", f"target/q_target 역할·형태 검증 실패({err})")
    if ch:
        err = _press20_check_apply_channel(ch, q_ch, body)
        if err:
            add(f"press20_{err}", "q_apply_channel", f"apply_channel/q_apply_channel 신청동사·문의URL 검증 실패({err})")
    if rlaw:
        err = _press20_check_related_law(rlaw, q_rlaw, body)
        if err:
            add(f"press20_{err}", "q_related_law", f"related_law/q_related_law 검증 실패({err})")

    if not eff and not ch:
        add("press20_no_eff_or_channel", "effective_date", "확정 시행일/신청기간(effective_date) 또는 실제 신청처(apply_channel) 중 최소 1개 필수")

    return issues


def _common_quote_issues(
    spec: dict[str, Any],
    item: dict[str, Any],
    source_text: str,
    found: list[dict[str, str]],
    *,
    quote_located: bool,
) -> list[dict[str, str]]:
    """전용 검증기·guards가 없는 스키마도 거치는 공통 검사: 빈 원문, 빈 인용, 원문 일치."""
    if not isinstance(item, dict):
        return []
    if not str(source_text or "").strip():
        return [{"code": "source_text_empty", "field": "text", "detail": "대조할 원문이 비어 있음"}]
    ev = spec.get("evidence") if isinstance(spec.get("evidence"), dict) else {}
    ev_field = str(ev.get("field") or "q")
    if any(x["field"] == ev_field for x in found):
        return []
    q = item.get(ev_field)
    if not split_spans(q):
        return [{"code": "missing_quote", "field": ev_field, "detail": f"근거 인용 {ev_field}가 비어 있음"}]
    if not quote_located and not spans_in_text(q, source_text)[0]:
        return [{"code": "quote_not_in_source", "field": ev_field, "detail": f"인용 {ev_field}가 원문에 없음"}]
    return []


def validate_schema_item(
    schema_name: str,
    item: dict[str, Any],
    source_text: str,
    *,
    items_in_row: list[dict[str, Any]] | None = None,
    schema_spec: dict[str, Any] | None = None,
    row_meta: dict[str, Any] | None = None,
    quote_located: bool = False,
) -> list[dict[str, str]]:
    """스키마별 결정론 검증기 라우터 (하드코딩 검증기 + 선언적 guards + 모든 스키마 공통 인용 검사).

    quote_located=True면 호출자가 이미 장부에서 인용 위치를 찾은 것으로 보고 원문 대조만 건너뛴다.
    """
    issues: list[dict[str, str]] = []
    spec = schema_spec if isinstance(schema_spec, dict) else get_schema_spec(schema_name)
    # Aliases (schema_id, file stem) must run the same validator as the schema they resolve to.
    key = str((spec or {}).get("name") or schema_name or "").strip().lower()
    if key in ("deadline_fee_appeal_v11", "deadline-fee-appeal@1.1", "deadline_fee_appeal@1.1"):
        issues.extend(validate_deadline_fee_appeal_v11(item, source_text))
    elif key in ("expc_holding_v20", "expc_holding@2.0"):
        issues.extend(validate_expc_holding_v20(item, source_text, items_in_row=items_in_row))
    elif key in ("public_ux_writing_v2", "public-ux-writing@2.4", "public_ux_writing@2.4", "public-ux-writing@2.0"):
        issues.extend(validate_public_ux_writing_v2(item, source_text, row_meta=row_meta, items_in_row=items_in_row))
    elif key in ("press_policy_meta_v20", "press_policy_meta@2.0", "press-policy-meta@2.0"):
        issues.extend(validate_press_policy_meta_v20(item, source_text, row_meta=row_meta, items_in_row=items_in_row))

    if spec and isinstance(spec.get("guards"), dict) and spec["guards"]:
        seen = {(x["code"], x["field"]) for x in issues}
        for iss in validate_declarative_guards(spec, item, source_text, items_in_row=items_in_row):
            if (iss["code"], iss["field"]) not in seen:
                seen.add((iss["code"], iss["field"]))
                issues.append(iss)
    if spec:
        issues.extend(_common_quote_issues(spec, item, source_text, issues, quote_located=quote_located))
    return issues


def guard(
    cell: str,
    value: dict[str, Any] | None,
    q: Any,
    source_text: str,
    *,
    items_in_row: list[dict[str, Any]] | None = None,
    schema_spec: dict[str, Any] | None = None,
) -> list[dict[str, str]]:
    """v2 호환 단일 원문 가드: [{flag, detail}]. 하드코딩(v1.1/v2.0) 및 선언적 guards 자동 연동."""
    flags: list[dict[str, str]] = []
    if not split_spans(q):
        flags.append({"flag": "no_quote", "detail": "인용 없음"})
        return flags
    ok, miss = spans_in_text(q, source_text)
    if not ok:
        flags.append({"flag": "quote_not_in_source", "detail": "; ".join(m[:40] for m in miss)})
    fm = field_support(cell, value, q)
    if fm:
        flags.append({"flag": "cite_missing", "detail": ",".join(fm)})
    if isinstance(value, dict):
        merged = dict(value)
        if "q" not in merged and isinstance(q, str):
            merged["q"] = q
        for iss in validate_schema_item(
            cell,
            merged,
            source_text,
            items_in_row=items_in_row,
            schema_spec=schema_spec,
        ):
            if iss["code"] == "quote_not_in_source":
                continue  # already reported above
            flags.append({"flag": f"schema:{iss['code']}", "detail": f"{iss['field']}: {iss['detail']}"})
    return flags


def feedback(flags: list[dict[str, str]]) -> str:
    """재추출 1회에 붙일 한국어 지시(인용 보완)."""
    lines: list[str] = []
    for f in flags:
        if f["flag"] == "quote_not_in_source":
            lines.append("- 다음 인용 구간이 원문에 그대로 없다. 원문에서 띄어쓰기·기호까지 그대로 복사하라: " + f["detail"])
        elif f["flag"] == "cite_missing":
            lines.append(
                "- 다음 칸의 근거가 인용 q에 없다. 그 칸을 받치는 원문 구간을 ' / '로 이어 q에 더 실어라"
                "(값을 지어내지 말고, 근거가 없으면 칸을 UNK·빈 목록으로): " + f["detail"]
            )
        elif f["flag"] == "no_quote":
            lines.append("- 값을 채운 칸에 인용 q가 없다. 원문 구간을 실어라.")
    return "\n".join(lines)


# --- v3 통합 기계 근거 대조 (근-1~4 + 선택적 칸 받침) ------------------------------

def _proviso_left_out(
    category: str,
    fields: dict[str, Any],
    spans: list[str],
    source_text: str,
    schema_spec: dict[str, Any] | None = None,
) -> bool:
    """condition 칸이 있는 스키마에서, 인용 직후 단서('다만'/'단,')가 있는데 condition을 비웠으면 True."""
    spec = schema_spec if isinstance(schema_spec, dict) else get_schema_spec(category)
    raw_fields = (spec or {}).get("fields") or []
    names = set(raw_fields) if isinstance(raw_fields, dict) else {f.get("name") for f in raw_fields if isinstance(f, dict)}
    if "condition" not in names or str(fields.get("condition") or "").strip():
        return False
    _head, found, tail = qnorm(source_text).partition(qnorm_quote(spans[-1]))
    return bool(found) and tail.lstrip(".").startswith(("다만", "단,"))


def check_record(
    ledger: EvidenceLedger,
    record: dict[str, Any],
    check_fields: bool = False,
    *,
    items_in_row: list[dict[str, Any]] | None = None,
    schema_spec: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """JSONL 태그 레코드 1건에 대해 근-1~4 기계 근거 대조를 수행한다.

    감사(LLM) 앞단 관문으로 동작하도록 설계: mech == 'fail'이면 감사/인용 확인 호출을 건너뛸 수 있다.
    """
    tag_id = str(record.get("tag_id") or record.get("id") or "")
    category = str(record.get("category") or record.get("task") or "")
    unit_key_hint = record.get("unit_key")
    q = record.get("cite") if record.get("cite") is not None else record.get("q")
    spans = split_spans(q)

    non_binding_target = (
        is_non_binding_key(unit_key_hint)
        or is_non_binding_key(tag_id)
        or is_non_binding_key(record.get("identity"))
        or is_non_binding_row(record)
    )
    unit = None if non_binding_target else ledger.unit_for_tag(tag_id, unit_key=unit_key_hint)
    out: dict[str, Any] = {
        "tag_id": tag_id,
        "category": category,
        "unit_key": unit["unit_key"] if unit else unit_key_hint,
        "eid": unit["eid"] if unit else None,
        "unit_sha": unit["sha"] if unit else None,
        "spans": [],
        "issues": [],
        "cite_missing": [],
    }
    if non_binding_target:
        out["issues"].append("근-1: 비구속 보충 컨텍스트(PRESS/context_only)는 구속력 있는 근거 단위로 사용할 수 없음")
    elif not unit:
        out["issues"].append("근-1: 태그의 단위가 장부에 없음")
    elif (
        unit_key_hint
        and "/" in str(unit_key_hint)
        and unit_key_hint not in (unit["unit_key"], unit.get("human_key"))
    ):
        out["issues"].append(f"참고: 적힌 단위 {unit_key_hint}가 장부에 없어 {unit['unit_key']}로 대조함")
    if not spans:
        out["issues"].append("근-2: 인용 구간이 없음")

    for s in spans:
        where, keys = ledger.locate(s, unit)
        out["spans"].append({
            "span": s,
            "where": where,
            "found_in": keys,
            "eids": [ledger.by_key[k]["eid"] for k in keys if k in ledger.by_key],
        })
        if where in ("missing", "empty", "ellipsis_degenerate", "ellipsis_too_short", "span_too_short"):
            if where.startswith("ellipsis"):
                reason = "생략 구간 조각이 너무 짧음"
            elif where == "span_too_short":
                reason = "인용 구간이 너무 짧음(최소 2자)"
            else:
                reason = "원문에 없는 구간"
            out["issues"].append(f"근-2: {reason} ⟦{s[:40]}⟧")
        elif where == "article":
            out["issues"].append(f"근-3: 같은 조문 다른 항·호·목에만 있음 ⟦{s[:40]}⟧")
        elif where == "no_unit":
            out["issues"].append(f"참고: 구간은 {', '.join(keys[:2])}에 있음(단위 키를 이 단위로 고치면 됨)")
        elif where == "elsewhere":
            out["issues"].append(f"근-4: 다른 조문에만 있음 ⟦{s[:40]}⟧")
        if where == "unit" and ELLIPSIS_RE.search(s):
            if _ellipsis_crosses_sentence(qnorm(unit["text"]), EvidenceLedger._parse_pieces(s)[0]):
                out["issues"].append(f"근-5: 생략 표기가 문장 경계를 넘음 ⟦{s[:40]}⟧")

    if check_fields and spans and category and isinstance(record.get("fields"), dict):
        if unit and _proviso_left_out(category, record["fields"], spans, unit["text"], schema_spec):
            out["issues"].append("참고: 인용 바로 뒤에 단서('다만')가 이어지는데 condition이 비어 있음")
        # Note only: canonical document lists legitimately carry quotes shorter than evidence.min_len.
        min_len = ((schema_spec or get_schema_spec(category) or {}).get("evidence") or {}).get("min_len")
        if isinstance(min_len, int) and len(join_spans(spans)) < min_len:
            out["issues"].append(f"참고: 인용이 스키마 최소 길이({min_len}자)보다 짧음")
        fm = field_support(category, record["fields"], spans)
        if fm:
            out["cite_missing"] = fm
        if unit and unit.get("text"):
            merged_fields = dict(record["fields"])
            merged_fields.setdefault("q", join_spans(spans))
            s_issues = validate_schema_item(
                category,
                merged_fields,
                unit["text"],
                items_in_row=items_in_row,
                schema_spec=schema_spec,
                quote_located=True,  # 근-2~4 already judged where the quote is
            )
            if s_issues:
                out["schema_issues"] = s_issues
                for iss in s_issues:
                    out["issues"].append(f"스-1: [{iss['code']}] {iss['field']}: {iss['detail']}")

    fail = any(i.startswith(("근-1", "근-2", "스-1")) for i in out["issues"])
    warn = any(i.startswith(("근-3", "근-4", "근-5")) for i in out["issues"])
    out["mech"] = "fail" if fail else ("warn" if warn else "pass")
    out["skip_llm_audit"] = out["mech"] == "fail"
    return out


def check_records(
    ledger: EvidenceLedger,
    records: list[dict[str, Any]],
    check_fields: bool = False,
    *,
    schema_spec: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """JSONL 태그 목록 전체에 대해 기계 근거 대조를 수행한다(단위별 항목 상한 검증 포함)."""
    def unit_of(r: dict[str, Any]) -> str:
        unit = ledger.unit_for_tag(str(r.get("tag_id") or r.get("id") or ""), unit_key=r.get("unit_key"))
        return str(unit["unit_key"] if unit else r.get("unit_key") or "")

    grouped: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    if check_fields:
        for r in records:
            cat = str(r.get("category") or r.get("task") or "")
            uk = unit_of(r)
            if cat and uk and isinstance(r.get("fields"), dict):
                grouped[(cat, uk)].append(r["fields"])
    out: list[dict[str, Any]] = []
    for r in records:
        cat = str(r.get("category") or r.get("task") or "")
        row_items = grouped.get((cat, unit_of(r))) if (check_fields and cat) else None
        out.append(
            check_record(
                ledger,
                r,
                check_fields=check_fields,
                items_in_row=row_items,
                schema_spec=schema_spec,
            )
        )
    return out


def _self_test() -> bool:
    rec = {
        "kind": "law_article",
        "law_name": "시험법",
        "article_no": "3",
        "branch": "",
        "title": "신고",
        "effective_date": "20260101",
        "body": "제3조(신고) 영업 신고에 관한 사항은 다음과 같다.",
        "items": [
            {"no": "1", "text": "1. 일반음식점 영업", "subitems": [{"no": "가", "text": "가. 한식점"}]}
        ],
        "paragraphs": [
            {"no": "①", "text": "① 영업을 하려는 자는 시장․군수에게 신고하여야 한다. <개정 2024. 1. 2.>"},
            {
                "no": "②",
                "text": "② 제1항에 따라 신고한 자가 폐업하면 알려야 한다.",
                "items": ["1. 폐업한 경우"],
            },
        ],
    }
    led = EvidenceLedger(build_ledger([rec]))
    cases = [
        ("시험법/제3조/①/1", "⟦영업을 하려는 자는⟧ ⟦시장·군수에게 신고하여야 한다⟧", "pass"),
        ("시험법/제3조/①/2", "영업을 하려는 자는 … 신고하여야 한다", "pass"),
        ("시험법/제3조/②/1", "영업을 하려는 자는", "warn"),
        ("시험법/제3조/①/3", "허가를 받아야 한다", "fail"),
        ("시험법/제9조/①/1", "영업을 하려는 자는", "fail"),
        ("시험법/제3조/②1호/1", "폐업한 경우", "pass"),
        ("시험법/제3조/①/4", "신고하여야 한다 … 영업을 하려는", "fail"),
        ("시험법/제3조/①/5", "영 … 다", "fail"),  # 무의미 짧은 생략 차단
        ("시험법/제3조/본문1호가목/1", "한식점", "pass"),  # 항 없는 호·목 보존
    ]
    ok = 0
    for tag, cite, want in cases:
        got = check_record(led, {"tag_id": tag, "category": "apply_duty", "cite": cite})["mech"]
        ok += got == want
        print(("통과" if got == want else "실패"), tag, cite, "→", got, f"(기대 {want})")
    print(f"{ok}/{len(cases)}")
    return ok == len(cases)


def main() -> None:
    use_utf8_stdio()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd")

    p_b = sub.add_parser("build", help="조문/정부24 JSONL에서 근거 장부(ledger.jsonl) 발급")
    p_b.add_argument("src", help="입력 JSONL 경로")
    p_b.add_argument("--out", required=True, help="출력 ledger.jsonl 경로")

    p_c = sub.add_parser("check", help="태그 JSONL에 대해 근-1~4 기계 근거 대조 실행")
    p_c.add_argument("--ledger", required=True)
    p_c.add_argument("--tags", required=True, help="태그 JSONL 경로")
    p_c.add_argument("--out", required=True, help="출력 checks.jsonl 경로")
    p_c.add_argument("--check-fields", action="store_true", help="인-1·인-2 칸 받침 검사도 함께 실행")

    p_m = sub.add_parser("from-mcp", help="법제처 원문 MCP get_article JSON 응답을 law_article JSONL로 변환")
    p_m.add_argument("files", nargs="+")
    p_m.add_argument("--level", default="")
    p_m.add_argument("--retrieved", default="")
    p_m.add_argument("--out", help="출력 파일(생략 시 stdout)")

    ap.add_argument("--self-test", action="store_true")
    a = ap.parse_args()

    if a.self_test:
        sys.exit(0 if _self_test() else 1)

    try:
        if a.cmd == "build":
            rows = build_ledger(load_jsonl(a.src))
            atomic_write_jsonl(a.out, rows)
            print(f"근거 {len(rows)}건 발급 → {a.out}")
        elif a.cmd == "check":
            led = EvidenceLedger(iter_jsonl(a.ledger))
            res = check_records(led, load_jsonl(a.tags), check_fields=a.check_fields)
            atomic_write_jsonl(a.out, res)
            cnt = Counter(r["mech"] for r in res)
            print(f"태그 {len(res)}건: " + ", ".join(f"{k} {v}" for k, v in cnt.items()))
        elif a.cmd == "from-mcp":
            recs = [
                convert_law_mcp(json.loads(Path(f).read_text(encoding="utf-8")), a.level, a.retrieved)
                for f in a.files
            ]
            if a.out:
                atomic_write_jsonl(a.out, recs)
            else:
                for r in recs:
                    sys.stdout.write(json.dumps(r, ensure_ascii=False) + "\n")
        else:
            ap.print_help(sys.stderr)
            sys.exit(2)
    except (ValueError, RuntimeError, OSError, json.JSONDecodeError) as exc:
        sys.exit(f"오류: {exc}")


if __name__ == "__main__":
    main()
