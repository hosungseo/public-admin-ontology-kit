#!/usr/bin/env python3
"""$0 결정론 공공 그래프 브리지 빌더 및 초경량 읽기 전용 저장소.

외부 유료 API 호출($0, Jev=0) 없이 로컬 원천 SQLite(읽기 전용 ?mode=ro)에서
다음 두 가지 고정밀 결정론 브리지를 재현 가능하게 구축한다:

  1. 법정민원 ↔ 법령 별지서식 1:1 매칭 (v3 3중 가드)
     - G1: '신청서' 컬럼에 ': 별지' 앞 법령·행정규칙명이 명시되었는데 forms.db에 없으면 타 법령 폴백 금지
       (명시 이름은 낱말 경계로만 맞춘다: 하수도법을 수도법으로 읽지 않음)
     - G2: (법령명, 별지번호) 일치라도 제목 2-gram Jaccard 유사도 < 0.20 (T1) / < 0.25 (T2/T2B)면 개정 드리프트로 차단.
       번호는 맞아도 같은 법에 제목이 뚜렷이 가까운 서식이 있으면 그 서식(T1R), 행위(승계·연기 등)가 어긋나면 드롭
     - G3: 민원명에 발급/재발급/교부/통지/증명/확인서가 없으면 T3/T4에서 등록증·허가증·통지서 등 발급 서식 매칭 차단
     - 수수료·처리기간·작성유의·담당공무원 확인사항은 forms.db 원문 텍스트에서 직접 정규식 추출

  2. 법령·조문 ↔ 행정규칙(고시·훈령·예규) 제1조(목적/근거) 1-hop 위임 연결 + 상투어 denylist
     - index.db(rules.head) 또는 admrul-all.db(versions/arts/texts)의 제1조 구간만 엄격 절단해 파싱
     - '「법령명」 제N조(의M)' 및 '같은 법 시행령/시행규칙 제N조(의M)' 결정론 추출
     - 재검토기한 상투어('훈령·예규 등의 발령 및 관리에 관한 규정') 기본 denylist 차단
     - StatuteCatalog(저장소 카탈로그 + forms.db + 선택적 lawids.db/expc_index.db)로 6자리 LAW:<id> 정규화

서호성 개인 실험 도구 · 행정안전부 공식 서비스 아님.
클린 클론 환경(원천 DB·runs/ 부재)에서는 오류 없이 graceful fallback하며,
코드·추적 파일에는 개인 절대경로를 하드코딩하지 않는다.

환경변수(모두 선택 사항, CLI 플래그가 우선):
  ONTOLOGY_FORMS_DB        forms.db 경로
  ONTOLOGY_MINWON_DB       minwon_info_20251231.db 경로
  ONTOLOGY_ADMRUL_INDEX_DB admrul index.db(rules 테이블) 경로
  ONTOLOGY_ADMRUL_DB       admrul-all.db(versions/arts/texts 테이블) 경로
  ONTOLOGY_LAWIDS_DB       법령 ID 마스터 SQLite(law 테이블) 경로
  ONTOLOGY_EXPC_INDEX_DB   expc_index.db(expc_law_nodes 테이블) 경로
  ONTOLOGY_BRIDGES_DB      출력/조회 bridges.sqlite 경로 (기본 runs/canonical/deterministic_bridges/bridges.sqlite)

실행 예:
  python3 -m governance.deterministic_bridges build \\
      --forms-db <forms.db> --minwon-db <minwon.db> \\
      --admrul-index-db <index.db> --admrul-db <admrul-all.db> \\
      --out-db runs/canonical/deterministic_bridges/bridges.sqlite
  python3 -m governance.deterministic_bridges status
  python3 -m governance.deterministic_bridges lookup --unit-key LAW:007867/제25조 --query "의료급여"
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import tempfile
import threading
import unicodedata
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

try:
    from . import DISCLAIMER, citation_guard as cg
except ImportError:
    import citation_guard as cg  # type: ignore[no-redef]
    DISCLAIMER = "서호성 개인 실험 도구 · 행정안전부 공식 서비스 아님"

KST = timezone(timedelta(hours=9))
BRIDGE_SCHEMA_VERSION = "deterministic-bridges/1.0"
DEFAULT_BRIDGES_DB = Path("runs/canonical/deterministic_bridges/bridges.sqlite")
DEFAULT_CANONICAL_ROOT = Path("runs/canonical")
DEFAULT_EXPC_INDEX_DB = Path("runs/expc_index.db")

_LAW_GO_KR_BASE = "https://www.law.go.kr"
_MIDDLE_DOT_RE = re.compile(r"[ㆍ·∙•‧․]")
_WS_RE = re.compile(r"\s+")
_LAW_KEY_RE = re.compile(r"^LAW:(\d+)$")
_UNIT_LAW_ART_RE = re.compile(r"^LAW:(\d+)(?:/(제\d+조(?:의\d+)?))?")
_LOCAL_PREFIXES = ("ORDIN:", "ORDANNEX:", "BOKJI:L:")

# --- v3 민원 ↔ 법령 별지서식 정규식 ------------------------------------------
FORM_NO_PATTERNS = (
    re.compile(r"별지\s*서식\s*(?:제\s*)?(\d+)\s*(?:-\s*(\d+))?\s*호(?:\s*의\s*(\d+))?"),
    re.compile(r"별지\s*(?:제\s*)?(\d+)\s*(?:-\s*(\d+))?\s*호(?:\s*의\s*(\d+))?\s*(?:서식)?"),
    re.compile(r"(?:^|[,\s:\[\(])제\s*(\d+)\s*(?:-\s*(\d+))?\s*호(?:\s*의\s*(\d+))?(?:\s*서식|[,\s\]\)])"),
)
COLON_LAW_RE = re.compile(
    r"([가-힣0-9·ㆍ\s\(\)]{2,65}?(?:시행규칙|시행령|법률|법|규칙|규정|예규|고시|훈령|요령|지침))\s*[:：]\s*별지"
)
CERT_ONLY_RE = re.compile(
    r"(등록증|허가증|신고증|신고필증|등록필증|허가필증|지정서|인증서|승인서|인가서|인가증|면허증|자격증|수료증|합격증|증명서|확인서|통지서|통보서|대장)$"
)
MW_ISSUE_RE = re.compile(r"(발급|재발급|교부|통지|증명|확인서)")
MW_APPLY_RE = re.compile(r"(신청서|신고서|청구서|신청|신고|청구|승인|인가|허가|등록)")
# Acts that name a different procedure when the requested form and the matched title disagree on them
FORM_ACT_RE = re.compile(r"승계|연기|연장|휴업|폐업|재개업|해산|합병|갱신|재발급|말소|철회|취소")
_HANJA_PAREN_RE = re.compile(r"\([\u4e00-\u9fff·ㆍ\s]+\)")

# --- 행정규칙 제1조(목적) 직접 파서 정규식 & 기본 denylist --------------------
BRACKET_LAW_RE = re.compile(
    r"[「『]([^」』]{2,55})[」』](?:\s*\([^)]{0,30}\))?\s*"
    r"((?:제\s*\d+\s*조(?:\s*의\s*\d+)?(?:\s*제\s*\d+\s*항)?(?:\s*제\s*\d+\s*호)?(?:\s*[ㆍ·,]\s*|\s*및\s*|\s*내지\s*|\s*부터\s*|\s*까지\s*)*)+)?"
)
SAME_SUBLAW_RE = re.compile(
    r"(?:같은\s*법|동법)\s*(시행령|시행규칙)(?:\s*\([^)]{0,30}\))?\s*"
    r"((?:제\s*\d+\s*조(?:\s*의\s*\d+)?(?:\s*제\s*\d+\s*항)?(?:\s*[ㆍ·,]\s*|\s*및\s*|\s*내지\s*|\s*부터\s*|\s*까지\s*)*)+)?"
)
SAME_BOTH_SUBLAW_RE = re.compile(
    r"(?:같은\s*법|동법)\s*(시행령)(?:\s*\([^)]{0,30}\))?\s*(?:및|ㆍ|·|,)\s*(시행규칙)(?:\s*\([^)]{0,30}\))?(?!\s*제\s*\d+\s*조)"
)
ART_SINGLE_RE = re.compile(r"제\s*(\d+)\s*조(?:\s*의\s*(\d+))?")
ART_RANGE_RE = re.compile(
    r"제\s*(\d+)\s*조(?:\s*의\s*(\d+))?(?:\s*제\s*\d+\s*[항호])*\s*(?:부터|내지)\s*"
    r"제\s*(\d+)\s*조(?:\s*의\s*(\d+))?"
)
# '제N조(제목)' heading that opens a new article: only after a sentence end, a <개정>/[시행] mark or a chapter title
NEXT_ART_HEAD_RE = re.compile(r"\s제\s*\d+\s*조(?:\s*의\s*\d+)?\s*[(【]")
ART_BODY_END_RE = re.compile(
    r"(?:[.>〉\]]|(?:다|함|음|것)|(?:다|함|음|것)?[.>〉\]]?\s+제\s*\d+\s*[장절](?:\s+\S+){0,8}|삭\s*제)\s*$"
)
ADMRUL_KIND_SUFFIX_RE = re.compile(
    r"(대통령훈령|국무총리훈령|고시|훈령|예규|지침|규정|세칙|공고|요령)$"
)
_WORD_TOK_RE = re.compile(r"[가-힣A-Za-z0-9]{2,}")
_QUERY_STOP = frozenset({
    "법률", "시행령", "시행규칙", "규정", "기준", "관한", "대한", "사항", "신청",
    "신고", "방법", "절차", "서류", "제출", "별지", "서식", "관련", "안내", "어떻게",
    "무엇", "어디", "언제", "누가", "경우", "따라", "따른", "위해", "위한", "대해",
})

# 재검토기한 상투어 등 실질 위임 근거가 아닌 행정규칙 관리 규정(정규화 기준)
DEFAULT_ADMRUL_DENYLIST: frozenset[str] = frozenset({
    "훈령예규등의발령및관리에관한규정",
})


def _ro_connect(db_path: Path) -> sqlite3.Connection:
    """크로스플랫폼 읽기 전용(?mode=ro) SQLite 연결."""
    return sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, check_same_thread=False)


def norm_law(s: str | None) -> str:
    if not s:
        return ""
    out = unicodedata.normalize("NFC", s)
    out = re.sub(r"\([^)]*\)", "", out)
    out = re.sub(r"[「」『』\[\]<>《》·ㆍ∙•‧․\s\-\._,:;]", "", out)
    return out.strip()


def norm_title(s: str | None) -> str:
    if not s:
        return ""
    out = unicodedata.normalize("NFC", s)
    out = re.sub(r"\[별지\s*제[^\]]+\]", "", out)
    out = re.sub(r"별지\s*(?:서식\s*)?(?:제\s*)?\d+\s*호(?:의\s*\d+)?(?:\s*서식)?", "", out)
    out = re.sub(r"[\s\(\)\[\]「」『』·ㆍ∙•‧․\-\.,/_:;]", "", out)
    return out.strip()


def token_jaccard(a: str, b: str) -> float:
    na, nb = norm_title(a), norm_title(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    sa = {na[i : i + 2] for i in range(max(1, len(na) - 1))}
    sb = {nb[i : i + 2] for i in range(max(1, len(nb) - 1))}
    return len(sa & sb) / max(1, len(sa | sb))


def _trim_text(text: str, max_len: int) -> str:
    s = _WS_RE.sub(" ", (text or "").strip())
    if len(s) <= max_len:
        return s
    return s[: max_len - 1].rstrip() + "…"


def _normalize_law_url(url: str | None) -> str:
    u = str(url or "").strip()
    if not u:
        return ""
    if u.startswith("/LSW/"):
        return _LAW_GO_KR_BASE + u
    return u


def _clean_admrul_kind(raw_kind: str | None, version_kind: str | None = "") -> str:
    vk = str(version_kind or "").strip()
    if vk:
        return vk
    rk = str(raw_kind or "").strip()
    if not rk:
        return ""
    m = ADMRUL_KIND_SUFFIX_RE.search(rk)
    return m.group(1) if m else rk


def _extract_law_and_art_from_unit_key(unit_key: str | None) -> tuple[str, str]:
    uk = str(unit_key or "").strip()
    m = _UNIT_LAW_ART_RE.match(uk)
    if not m:
        return "", ""
    return f"LAW:{m.group(1)}", (m.group(2) or "")


def _query_terms(text: str | None) -> set[str]:
    if not text:
        return set()
    toks: set[str] = set()
    for w in _WORD_TOK_RE.findall(unicodedata.normalize("NFC", text)):
        wl = w.lower()
        if wl in _QUERY_STOP:
            continue
        toks.add(wl)
        # 3자 이상 한글 복합어는 간단한 끝 조사 제거와 2-gram으로 매칭 강건성 확보
        if re.fullmatch(r"[가-힣]{3,}", wl):
            for suf in ("에서", "으로", "에게", "부터", "까지", "하는", "되는", "의", "을", "를", "이", "가", "은", "는", "에", "도", "과", "와"):
                if wl.endswith(suf) and len(wl) - len(suf) >= 2:
                    base = wl[: -len(suf)]
                    if base not in _QUERY_STOP:
                        toks.add(base)
                    break
    return toks


def _overlap_score(q_terms: set[str], target_text: str) -> int:
    if not q_terms or not target_text:
        return 0
    tn = _MIDDLE_DOT_RE.sub("·", unicodedata.normalize("NFC", target_text)).lower()
    return sum(1 for t in q_terms if t in tn)


# --- 법령 카탈로그 구축 (StatuteCatalog + 선택적 외부 마스터 DB) --------------

def _register_law_entry(
    norm_to_entry: dict[str, tuple[str, str]],
    law_key: str,
    law_name: str,
) -> None:
    lk = str(law_key or "").strip()
    nm = _WS_RE.sub(" ", str(law_name or "").strip())
    if not _LAW_KEY_RE.match(lk) or not nm:
        return
    nl = norm_law(nm)
    if nl:
        norm_to_entry.setdefault(nl, (lk, nm))


def build_law_catalog(
    *,
    repo_root: str | Path | None = None,
    forms_db: str | Path | None = None,
    lawids_db: str | Path | None = None,
    expc_index_db: str | Path | None = None,
    canonical_root: str | Path | None = None,
    include_repo_catalog: bool = True,
) -> dict[str, tuple[str, str]]:
    """정규화 법령명 → ('LAW:<6자리>', 정식명) 결정론적 카탈로그를 구축한다."""
    norm_to_entry: dict[str, tuple[str, str]] = {}

    # 1) 저장소 내장 StatuteCatalog (ledger + confirmed/snapshot + candidate/law_maps + 내장 약칭)
    try:
        from . import expc_ingest as _ei
    except ImportError:  # pragma: no cover
        import expc_ingest as _ei  # type: ignore[no-redef]

    cat = _ei.StatuteCatalog()
    if include_repo_catalog:
        root = Path(repo_root) if repo_root else Path(__file__).resolve().parent.parent
        if root.is_dir():
            cat.load_repo_catalog(root)
    if forms_db and Path(forms_db).is_file():
        con = _ro_connect(Path(forms_db))
        try:
            tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if "laws" in tables:
                for lid, name in con.execute("SELECT law_id, name FROM laws").fetchall():
                    if lid and name:
                        cat.register_law(str(lid), str(name))
        finally:
            con.close()
    if lawids_db and Path(lawids_db).is_file():
        cat.load_lawids_db(lawids_db)
    if expc_index_db and Path(expc_index_db).is_file():
        con = _ro_connect(Path(expc_index_db))
        try:
            tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if "expc_law_nodes" in tables:
                for node_key, law_name in con.execute(
                    "SELECT node_key, law_name FROM expc_law_nodes WHERE node_kind='law'"
                ).fetchall():
                    m = _LAW_KEY_RE.match(str(node_key or ""))
                    if m and law_name:
                        cat.register_law(m.group(1), str(law_name))
        finally:
            con.close()
    if canonical_root and Path(canonical_root).is_dir():
        croot = Path(canonical_root)
        for batch in ("sanction_detail", "analog_reg_ai_replace"):
            vdir = croot / batch / "versions"
            active_p = vdir / "ACTIVE"
            if not active_p.is_file():
                continue
            ver = active_p.read_text(encoding="utf-8").strip()
            dbp = vdir / ver / "index.db"
            if not dbp.is_file():
                continue
            con = _ro_connect(dbp)
            try:
                tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                if "graph_nodes" in tables:
                    for nid, lbl in con.execute("SELECT node_id, label FROM graph_nodes WHERE kind='law'").fetchall():
                        m = _LAW_KEY_RE.match(str(nid or ""))
                        if m and lbl:
                            cat.register_law(m.group(1), str(lbl))
            except sqlite3.Error:
                pass
            finally:
                con.close()

    cat.load_builtin_aliases()
    cat.build_indexes()
    for _k, (lk, lname) in cat.norm_to_law.items():
        _register_law_entry(norm_to_entry, lk, lname)
    for alias_norm, target in getattr(cat, "alias_to_law", {}).items():
        if isinstance(target, tuple) and len(target) == 2:
            lk, lname = target
            na = norm_law(alias_norm)
            if na and _LAW_KEY_RE.match(str(lk)):
                norm_to_entry.setdefault(na, (str(lk), str(lname)))
    return norm_to_entry


# --- Part 1: 민원 ↔ 법령 별지서식 (v3 3중 가드) -------------------------------

def parse_form_nos(text: str | None) -> list[tuple[int, int]]:
    if not text:
        return []
    out: list[tuple[int, int]] = []
    for pat in FORM_NO_PATTERNS:
        for m in pat.finditer(text):
            no = int(m.group(1))
            br = int(m.group(3)) if m.group(3) else (int(m.group(2)) if m.group(2) else 0)
            if (no, br) not in out:
                out.append((no, br))
    return out


def parse_basis_laws_with_forms(basis: str | None) -> list[tuple[str, list[tuple[int, int]]]]:
    if not basis:
        return []
    segs = re.split(r"(?:^|\s)\d+\.\s+|[;\n]+", basis)
    out: list[tuple[str, list[tuple[int, int]]]] = []
    for seg in segs:
        seg = seg.strip()
        if not seg:
            continue
        fnos = parse_form_nos(seg)
        seg_clean = re.sub(r"\s*\([^)]*(?:제\s*\d+\s*조|별지|별표)[^)]*\).*$", "", seg).strip()
        seg_clean = re.sub(r"\s*(?:제\s*\d+\s*조|별지|별표).*$", "", seg_clean).strip()
        seg_clean = re.sub(r"\s*\(\s*$", "", seg_clean).strip()
        if seg_clean and len(seg_clean) >= 2:
            out.append((seg_clean, fnos))
    return out


def extract_form_snippets(text: str | None) -> dict[str, Any]:
    """forms.db 원문 텍스트에서 처리기간·수수료·작성유의·담당공무원 확인사항·공동이용 동의서를 결정론 추출한다."""
    if not text:
        return {}
    res: dict[str, Any] = {}
    t_flat = re.sub(r"[ \t]+", " ", text)
    m = re.search(r"처리\s*기간\s*[:：\|]?\s*([^\n\|]{1,40})", t_flat)
    if m:
        v = m.group(1).strip(" |·:-")
        if re.search(r"(즉시|\d+\s*일|\d+\s*개월|\d+\s*시간|당일|근무시간)", v):
            res["period"] = v[:60]
    m = re.search(r"수\s*수\s*료\s*[:：\|]?\s*([^\n\|]{1,60})", t_flat)
    if m:
        v = m.group(1).strip(" |·:-")
        if re.search(r"(없음|무료|\d[\d,]*\s*원|수입인지|수입증지|조례|면제)", v):
            res["fee"] = v[:70]
    m = re.search(r"(?:작\s*성\s*방\s*법|유\s*의\s*사\s*항|기\s*재\s*요\s*령)([^\n]*(?:\n[^\n]+){0,6})", text)
    if m:
        res["guide"] = re.sub(r"\s+", " ", m.group(0)).strip()[:220]
    m = re.search(r"담당\s*공무원\s*확인\s*사항([^\n]*(?:\n[^\n]+){0,4})", text)
    if m:
        res["officer_check"] = re.sub(r"\s+", " ", m.group(0)).strip()[:180]
    if re.search(r"행정정보\s*공동이용\s*동의서", text):
        res["has_consent"] = True
    return res


def format_form_no(no_i: int, br_i: int) -> str:
    if no_i <= 0:
        return "별지서식"
    return f"별지 제{no_i}호" + (f"의{br_i}" if br_i else "") + "서식"


def _title_variants(title: str) -> list[str]:
    """제목 원형, 괄호·영문 병기를 뺀 꼴, 한 서식에 묶인 서식명 각각을 비교용으로 돌려준다."""
    base = re.sub(r"\s*(?:시행규칙|시행령)\s*$", "", re.sub(r"[A-Za-z][A-Za-z ,./&'-]*", " ", title or ""))
    flat, prev = base, ""
    while flat != prev:
        prev = flat
        flat = re.sub(r"\([^()]*\)|\[[^\[\]]*\]", " ", flat)
    return [v for v in dict.fromkeys([base, flat, *re.split(r",|(?<=서)[ㆍ·]", flat)]) if len(norm_title(v)) >= 4]


def _names_requested_form(requests: Iterable[str], title: str) -> bool:
    """괄호·병기·묶음 표기를 걷어 내면 요청 서식명과 같은 서식인지 본다."""
    for a in (v for req in requests for v in _title_variants(req)):
        for b in _title_variants(title):
            na, nb = norm_title(a), norm_title(b)
            if token_jaccard(a, b) >= 0.60 or (min(len(na), len(nb)) >= 6 and (na in nb or nb in na)):
                return True
    return False


def _check_formno_drift(
    cand: dict[str, Any],
    same_law_forms: list[dict[str, Any]],
    fc_head: str,
    name_s: str,
) -> tuple[dict[str, Any] | None, str]:
    """별지번호가 가리킨 서식이 개정으로 다른 서식이 되었는지 본다. 반환: (쓸 서식 | None, 가드 사유)."""
    requests = [fc_head, name_s]
    if _names_requested_form(requests, cand["title"]):
        return cand, ""

    def _sim(c: dict[str, Any]) -> float:
        return max(token_jaccard(r, c["title"]) for r in requests)

    req_text = f"{fc_head} {name_s}"
    req_acts = set(FORM_ACT_RE.findall(req_text))
    must_have = req_acts | ({"변경"} if "변경" in req_text else set())
    closer = max(
        (
            c for c in same_law_forms
            if not CERT_ONLY_RE.search(c["title"]) and all(w in c["title"] for w in must_have)
        ),
        key=_sim,
        default=None,
    )
    sim = _sim(cand)
    if closer is not None and _sim(closer) >= 0.60 and _sim(closer) - sim >= 0.25:
        return closer, "G2_renumbered_form_replaced"
    cand_acts = set(FORM_ACT_RE.findall(cand["title"]))
    # A title listing several forms ("등록확인서, 증명서, …") names acts of its siblings too
    if sim < 0.35 and "," not in cand["title"] and (req_acts or cand_acts) and not (req_acts & cand_acts):
        return None, "G2_low_sim_act_mismatch"
    return cand, ""


ADMRUL_ANNEX_FORM_HEAD_RE = re.compile(r"별지\s*(?:서식\s*)?(?:제\s*)?(\d+)\s*호(?:\s*의\s*(\d+))?")


def load_admrul_form_index(admrul_db: Path | None) -> dict[str, dict[tuple[int, int], dict[str, Any]]]:
    """admrul-all.db의 annex 파트에서 행정규칙 별지서식(번호·제목)을 규칙명(정규화)별로 읽는다.

    규칙명마다 시행일이 가장 늦은 판(mst)만 쓰고, 본문 머리의 '[별지 제N호(의M)서식]' 표기가
    number 컬럼(NNNN:MM)과 일치하는 서식만 채택한다(별표·부칙 혼입 차단). '삭제' 서식은 제외.
    """
    if not admrul_db or not Path(admrul_db).is_file():
        return {}
    con = _ro_connect(Path(admrul_db))
    try:
        tables = {str(r[0]) for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"versions", "parts", "texts"} <= tables:
            return {}
        latest: dict[str, tuple[str, str, str, str]] = {}
        for mst, name, kind, eff in con.execute("SELECT mst, name, kind, effective_date FROM versions"):
            nn = norm_law(str(name or ""))
            if len(nn) < 4:
                continue
            cur = latest.get(nn)
            if cur is None or (str(eff or ""), str(mst)) > (cur[3], cur[0]):
                latest[nn] = (str(mst), str(name or ""), str(kind or ""), str(eff or ""))
        by_mst = {v[0]: (k, v) for k, v in latest.items()}
        out: dict[str, dict[tuple[int, int], dict[str, Any]]] = defaultdict(dict)
        for mst, title, number, body in con.execute(
            """SELECT p.mst, p.title, p.number, substr(t.body, 1, 200)
               FROM parts p JOIN texts t ON t.hash = p.hash
               WHERE p.part = 'annex'"""
        ):
            hit = by_mst.get(str(mst))
            if hit is None:
                continue
            title_s = str(title or "").strip()
            if not title_s or title_s.startswith("삭제"):
                continue
            m_num = re.fullmatch(r"(\d{1,4}):(\d{1,2})", str(number or "").strip())
            if not m_num:
                continue
            no_i, br_i = int(m_num.group(1)), int(m_num.group(2))
            m_head = ADMRUL_ANNEX_FORM_HEAD_RE.search(unicodedata.normalize("NFC", str(body or "")))
            if not m_head or int(m_head.group(1)) != no_i or int(m_head.group(2) or 0) != br_i:
                continue
            nn, (v_mst, v_name, v_kind, _eff) = hit
            out[nn].setdefault((no_i, br_i), {
                "mst": v_mst,
                "rule_name": v_name,
                "kind": v_kind,
                "norm_law": nn,
                "no_i": no_i,
                "br_i": br_i,
                "title": title_s,
            })
        return dict(out)
    finally:
        con.close()


def _word_suffixes(raw: str) -> list[str]:
    """'신청서명 + 법령명' 문자열에서 낱말 경계로 시작하는 접미를 긴 것부터 정규화해 돌려준다(하수도법→수도법 방지)."""
    return [norm_law(raw[m.start():]) for m in re.finditer(r"(?<![^\s()·ㆍ])[^\s()·ㆍ]", raw)]


def _match_admrul_formno(
    explicit_raw: list[str],
    fc_nos: list[tuple[int, int]],
    fc_head: str,
    name_s: str,
    wants_apply_form: bool,
    admrul_forms: dict[str, dict[tuple[int, int], dict[str, Any]]] | None,
) -> tuple[dict[str, Any] | None, str]:
    """행정규칙 별지서식 결정론 매칭. 반환: (매칭 서식 | None, 가드 드롭 사유)."""
    if not admrul_forms:
        return None, "G1_blocked_admrul_crosslaw_fallback"
    rule_nl: str | None = None
    for raw in explicit_raw:
        # '신청서명 + 규칙명'으로 붙어 나오므로 가장 긴 접미 규칙명을 채택(정확 일치만)
        for suf in _word_suffixes(raw):
            if len(suf) >= 6 and suf in admrul_forms:
                rule_nl = suf
                break
        if rule_nl:
            break
    if not rule_nl:
        return None, "G1R_admrul_name_not_in_corpus"
    table = admrul_forms[rule_nl]
    for no_i, br_i in fc_nos:
        cand = table.get((no_i, br_i))
        if cand is None:
            continue
        sim = max(token_jaccard(fc_head, cand["title"]), token_jaccard(name_s, cand["title"]))
        if wants_apply_form and CERT_ONLY_RE.search(cand["title"]) and not CERT_ONLY_RE.search(fc_head):
            return None, "G3_blocked_cert_in_admrul_formno"
        if sim >= 0.25:
            return cand, ""
        return None, "G2_low_sim_admrul_formno"
    return None, "G1R_admrul_formno_missing"


def _build_minwon_form_links(
    forms_db: Path,
    minwon_db: Path,
    admrul_forms: dict[str, dict[tuple[int, int], dict[str, Any]]] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    fdb = _ro_connect(forms_db)
    try:
        law_id_to_name = {
            str(lid): str(nm or "")
            for lid, nm in fdb.execute("SELECT law_id, name FROM laws").fetchall()
        }
        by_law_no: dict[tuple[str, int, int], list[dict[str, Any]]] = defaultdict(list)
        by_law_title: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
        by_law_all: dict[str, list[dict[str, Any]]] = defaultdict(list)
        known_nl: set[str] = set()
        active_forms = 0
        for lid, key, no, branch, gubun, title, hwp_url, pdf_url, deleted, text_chars, text in fdb.execute(
            "SELECT law_id, key, no, branch, gubun, title, hwp_url, pdf_url, deleted, text_chars, text FROM forms"
        ).fetchall():
            if deleted:
                continue
            active_forms += 1
            lid_s = str(lid or "")
            lname = law_id_to_name.get(lid_s, "")
            nl = norm_law(lname)
            if not nl:
                continue
            gubun_s = str(gubun or "")
            title_s = str(title or "")
            if not (gubun_s in ("서식", "별지") or "서식" in gubun_s or "서식" in title_s):
                continue
            known_nl.add(nl)
            try:
                no_i = int(str(no).lstrip("0") or "0")
            except (TypeError, ValueError):
                no_i = -1
            try:
                br_i = int(str(branch).lstrip("0") or "0")
            except (TypeError, ValueError):
                br_i = 0
            rec = {
                "law_id": lid_s,
                "key": str(key or ""),
                "law_name": lname,
                "norm_law": nl,
                "no_i": no_i,
                "br_i": br_i,
                "title": title_s,
                "norm_title": norm_title(title_s),
                "hwp_url": _normalize_law_url(hwp_url),
                "pdf_url": _normalize_law_url(pdf_url),
                "text_chars": int(text_chars or 0),
                "text": str(text or ""),
            }
            if no_i > 0:
                by_law_no[(nl, no_i, br_i)].append(rec)
            if rec["norm_title"]:
                by_law_title[(nl, rec["norm_title"])].append(rec)
            by_law_all[nl].append(rec)
    finally:
        fdb.close()

    mdb = _ro_connect(minwon_db)
    try:
        cols = {str(r[1]) for r in mdb.execute("PRAGMA table_info(minwon)").fetchall()}
        required = {"id", "사무명", "근거법령", "신청서"}
        missing_cols = sorted(required - cols)
        if missing_cols:
            raise ValueError(f"minwon 테이블 필수 컬럼 누락: {missing_cols}")

        def _col_expr(cname: str) -> str:
            return f'"{cname}"' if cname in cols else "''"

        sql = (
            f'SELECT id, {_col_expr("분류번호")}, "사무명", {_col_expr("소관부처")}, '
            f'"근거법령", "신청서", {_col_expr("구비서류")} FROM minwon ORDER BY id ASC'
        )
        mw_rows = mdb.execute(sql).fetchall()
    finally:
        mdb.close()

    stats: Counter[str] = Counter()
    guard_drops: Counter[str] = Counter()
    links: list[dict[str, Any]] = []

    for rid, code, name, org, basis, form_col, docs_raw in mw_rows:
        stats["total_minwon"] += 1
        name_s = str(name or "").strip()
        fc = str(form_col or "").strip()
        fc_nos = parse_form_nos(fc)
        basis_pairs = parse_basis_laws_with_forms(str(basis or ""))
        basis_laws = [x[0] for x in basis_pairs]

        # G1: '신청서' 컬럼에 ': 별지' 앞 법령·행정규칙명이 명시되었는지 확인
        fc_plain = _HANJA_PAREN_RE.sub("", fc)
        explicit_fc_raw = [m.group(1).strip() for m in COLON_LAW_RE.finditer(fc_plain)]
        explicit_fc_nl: list[str] = []
        explicit_fc_is_non_law_rule = False
        explicit_fc_unknown_law = False
        for raw_c in explicit_fc_raw:
            nc = norm_law(raw_c)
            suffixes = _word_suffixes(raw_c)
            best: str | None = None
            for bl in basis_laws:
                nbl = norm_law(bl)
                if nbl and nbl in suffixes and (best is None or len(nbl) > len(best)):
                    best = nbl
            if not best:
                best = next((suf for suf in suffixes if len(suf) >= 4 and suf in known_nl), None)
            if best:
                # A Hanja-glossed Act name never parsed before and fell back to its own enforcement rule; keep that
                if fc_plain != fc and best not in known_nl and best + "시행규칙" in known_nl:
                    best += "시행규칙"
                if best in known_nl:
                    explicit_fc_nl.append(best)
                else:
                    explicit_fc_is_non_law_rule = True
            elif re.search(r"(고시|훈령|예규|지침|요령|규정)$", nc):
                explicit_fc_is_non_law_rule = True
            else:
                explicit_fc_unknown_law = True
        if explicit_fc_unknown_law and not explicit_fc_nl and not explicit_fc_is_non_law_rule:
            guard_drops["G1_blocked_unknown_explicit_law"] += 1
            continue

        fc_head = re.split(r"[:：]\s*별지", fc)[0]
        for bl in basis_laws:
            if bl and bl in fc_head:
                fc_head = fc_head.replace(bl, "")
        fc_head = fc_head.strip()

        match: dict[str, Any] | None = None
        tier: str | None = None
        adm_link: dict[str, Any] | None = None
        is_mw_issue = bool(MW_ISSUE_RE.search(name_s))
        wants_apply_form = (not is_mw_issue) and bool(MW_APPLY_RE.search(fc_head) or MW_APPLY_RE.search(name_s))

        # T1: 명시 법령 + 별지번호 (+ G2 유사도 >= 0.20 + G3 신청서→발급증/지정서 오매칭 차단)
        if fc_nos and explicit_fc_nl:
            for nl in explicit_fc_nl:
                for no_i, br_i in fc_nos:
                    cands = by_law_no.get((nl, no_i, br_i))
                    if cands:
                        cand = max(
                            cands,
                            key=lambda c: max(token_jaccard(fc_head, c["title"]), token_jaccard(name_s, c["title"])),
                        )
                        sim = max(token_jaccard(fc_head, cand["title"]), token_jaccard(name_s, cand["title"]))
                        if wants_apply_form and CERT_ONLY_RE.search(cand["title"]) and not CERT_ONLY_RE.search(fc_head):
                            guard_drops["G3_blocked_cert_in_formno"] += 1
                        elif sim >= 0.20:
                            match, drift = _check_formno_drift(cand, by_law_all[nl], fc_head, name_s)
                            if drift:
                                guard_drops[drift] += 1
                            if match:
                                tier = "T1R_same_law_closer_title" if drift else "T1_explicit_law_formno"
                        else:
                            guard_drops["G2_low_sim_formno_drift"] += 1
                        break
                if match:
                    break
        elif fc_nos and explicit_fc_is_non_law_rule:
            # T5: '신청서' 컬럼이 명시한 행정규칙(고시·훈령·예규 등) 자체의 별지번호 (모법으로 번지지 않음)
            ad_match = _match_admrul_formno(explicit_fc_raw, fc_nos, fc_head, name_s, wants_apply_form, admrul_forms)
            if ad_match[0] is not None:
                adm_link = ad_match[0]
            else:
                guard_drops[ad_match[1]] += 1
        elif fc_nos:
            # T2: 근거법령 + 별지번호 (+ G2 유사도 >= 0.25 + G3 차단)
            bnls = sorted(
                list(dict.fromkeys(norm_law(x) for x in basis_laws if norm_law(x))),
                key=lambda x: (
                    0 if x.endswith("시행규칙") else (1 if x.endswith("규칙") else (2 if x.endswith("시행령") else 3))
                ),
            )
            exp_nls = list(bnls)
            for nl in bnls:
                if not nl.endswith(("시행규칙", "시행령", "규칙", "규정")):
                    exp_nls.extend([nl + "시행규칙", nl + "시행령"])
                elif nl.endswith("시행령"):
                    exp_nls.append(nl[:-3] + "시행규칙")
            for nl in list(dict.fromkeys(exp_nls)):
                for no_i, br_i in fc_nos:
                    cands = by_law_no.get((nl, no_i, br_i))
                    if cands:
                        cand = max(
                            cands,
                            key=lambda c: max(token_jaccard(fc_head, c["title"]), token_jaccard(name_s, c["title"])),
                        )
                        sim = max(token_jaccard(fc_head, cand["title"]), token_jaccard(name_s, cand["title"]))
                        if wants_apply_form and CERT_ONLY_RE.search(cand["title"]) and not CERT_ONLY_RE.search(fc_head):
                            guard_drops["G3_blocked_cert_in_formno"] += 1
                        elif sim >= 0.25:
                            match, drift = _check_formno_drift(cand, by_law_all[nl], fc_head, name_s)
                            if drift:
                                guard_drops[drift] += 1
                            if match:
                                tier = "T1R_same_law_closer_title" if drift else "T2_basis_law_formno"
                        else:
                            guard_drops["G2_low_sim_basis_formno"] += 1
                        break
                if match:
                    break

        # T2B: 근거법령 문구 내 [별지 제N호]
        if not match and not explicit_fc_is_non_law_rule:
            for bl, fnos in basis_pairs:
                if not fnos:
                    continue
                nl = norm_law(bl)
                for no_i, br_i in fnos:
                    cands = by_law_no.get((nl, no_i, br_i))
                    if cands:
                        cand = max(cands, key=lambda c: token_jaccard(name_s, c["title"]))
                        sim = token_jaccard(name_s, cand["title"])
                        if wants_apply_form and CERT_ONLY_RE.search(cand["title"]) and not CERT_ONLY_RE.search(fc_head):
                            guard_drops["G3_blocked_cert_in_formno"] += 1
                        elif sim >= 0.25:
                            match, drift = _check_formno_drift(cand, by_law_all[nl], fc_head, name_s)
                            if drift:
                                guard_drops[drift] += 1
                            if match:
                                tier = "T1R_same_law_closer_title" if drift else "T2B_basis_seg_formno"
                        else:
                            guard_drops["G2_low_sim_basis_seg"] += 1
                        break
                if match:
                    break

        # T3/T4: 동일 법령 제목 일치 또는 고유사도(>= 0.65) (+ G3 발급서식 오매칭 차단)
        if not match and not explicit_fc_is_non_law_rule:
            bnls = list(dict.fromkeys(norm_law(x) for x in basis_laws if norm_law(x)))
            exp_nls = list(bnls)
            for nl in bnls:
                if not nl.endswith(("시행규칙", "시행령", "규칙", "규정")):
                    exp_nls.extend([nl + "시행규칙", nl + "시행령"])
            nt_fc = norm_title(fc_head)
            nt_mw = norm_title(name_s)
            for nl in list(dict.fromkeys(exp_nls)):
                if nt_fc and len(nt_fc) >= 4 and (nl, nt_fc) in by_law_title:
                    match, tier = by_law_title[(nl, nt_fc)][0], "T3_title_exact"
                    break
                if nt_mw and len(nt_mw) >= 4:
                    for suf in ("신청서", "신고서", "청구서", "교부신청서", "발급신청서", "등록신청서", "허가신청서", ""):
                        if (nl, nt_mw + suf) in by_law_title:
                            c = by_law_title[(nl, nt_mw + suf)][0]
                            if not is_mw_issue and CERT_ONLY_RE.search(c["title"]):
                                guard_drops["G3_blocked_cert_match"] += 1
                                continue
                            match, tier = c, "T3_mwname_exact"
                            break
                    if match:
                        break
            if not match and (nt_fc or nt_mw):
                best_sc, best_c = 0.0, None
                for nl in bnls:
                    for c in by_law_all.get(nl, []):
                        if not is_mw_issue and CERT_ONLY_RE.search(c["title"]):
                            continue
                        sc = max(
                            token_jaccard(fc_head, c["title"]) if nt_fc else 0.0,
                            token_jaccard(name_s, c["title"]),
                        )
                        if sc > best_sc:
                            best_sc, best_c = sc, c
                if best_sc >= 0.65 and best_c:
                    match, tier = best_c, "T4_same_law_high_sim_guarded"

        if adm_link is not None:
            stats["matched_total"] += 1
            stats["T5_admrul_explicit_formno"] += 1
            sim = round(max(token_jaccard(fc_head, adm_link["title"]), token_jaccard(name_s, adm_link["title"])), 3)
            links.append({
                "minwon_id": int(rid),
                "code": str(code or ""),
                "mw_name": name_s,
                "mw_name_norm": norm_title(name_s),
                "mw_org": str(org or ""),
                "form_law_id": "",
                "law_key": f"ADMRUL:{adm_link['mst']}",
                "form_law_name": adm_link["rule_name"],
                "law_norm": adm_link["norm_law"],
                "form_key": f"ADMRUL:{adm_link['mst']}/별지{adm_link['no_i']}-{adm_link['br_i']}",
                "form_no": format_form_no(adm_link["no_i"], adm_link["br_i"]),
                "form_title": adm_link["title"],
                "match_tier": "T5_admrul_explicit_formno",
                "title_sim": sim,
                "hwp_url": "",
                "pdf_url": "",
                "period": "",
                "fee": "",
                "guide_snip": "",
                "officer_check": "",
                "has_consent": 0,
                "backfill_docs": 0,
            })
            continue

        if match and tier:
            stats["matched_total"] += 1
            stats[tier] += 1
            snips = extract_form_snippets(match["text"])
            sim = round(max(token_jaccard(fc_head, match["title"]), token_jaccard(name_s, match["title"])), 3)
            docs_empty = not str(docs_raw or "").strip() or "DB미기재" in str(docs_raw or "")
            backfill_docs = bool(docs_empty and (snips.get("officer_check") or snips.get("has_consent")))
            if match["hwp_url"] or match["pdf_url"]:
                stats["has_download_url"] += 1
            if snips.get("guide"):
                stats["has_guide"] += 1
            if snips.get("officer_check"):
                stats["has_officer_check"] += 1
            if snips.get("has_consent"):
                stats["has_consent"] += 1
            if backfill_docs:
                stats["backfill_missing_docs"] += 1
            form_no = format_form_no(match["no_i"], match["br_i"])
            law_key = f"LAW:{match['law_id']}" if match["law_id"] else ""
            links.append({
                "minwon_id": int(rid),
                "code": str(code or ""),
                "mw_name": name_s,
                "mw_name_norm": norm_title(name_s),
                "mw_org": str(org or ""),
                "form_law_id": match["law_id"],
                "law_key": law_key,
                "form_law_name": match["law_name"],
                "law_norm": match["norm_law"],
                "form_key": match["key"],
                "form_no": form_no,
                "form_title": match["title"],
                "match_tier": tier,
                "title_sim": sim,
                "hwp_url": match["hwp_url"],
                "pdf_url": match["pdf_url"],
                "period": str(snips.get("period") or ""),
                "fee": str(snips.get("fee") or ""),
                "guide_snip": str(snips.get("guide") or ""),
                "officer_check": str(snips.get("officer_check") or ""),
                "has_consent": 1 if snips.get("has_consent") else 0,
                "backfill_docs": 1 if backfill_docs else 0,
            })

    total = stats["total_minwon"]
    summary = {
        "active_forms_scanned": active_forms,
        "stats": dict(stats),
        "guard_drops": dict(guard_drops),
        "overall_match_pct": round(stats["matched_total"] / max(1, total) * 100, 2),
    }
    return links, summary


# --- Part 2: 법령·조문 ↔ 행정규칙 제1조(목적) 직접 파서 + denylist ------------

def expand_articles(seg: str | None) -> list[tuple[str, str]]:
    """'제3조, 제5조부터 제8조까지'를 (조문, 근거) 목록으로 펼친다.

    범위의 가운데 조문은 정수 조문만 채우고('range_expanded'), 끝이 가지조문이라 펼칠 수 없는 범위는
    양 끝에 'range_endpoint'를 표시한다.
    """
    text = seg or ""
    ranges = {m.start(): m for m in ART_RANGE_RE.finditer(text)}
    out: dict[str, str] = {}
    unexpanded_end = ""
    for a in ART_SINGLE_RE.finditer(text):
        art = f"제{a.group(1)}조" + (f"의{a.group(2)}" if a.group(2) else "")
        rm = ranges.get(a.start())
        open_range = bool(rm and (rm.group(2) or rm.group(4)))
        out.setdefault(art, "range_endpoint" if open_range or art == unexpanded_end else "")
        unexpanded_end = ""
        if open_range:
            unexpanded_end = f"제{rm.group(3)}조" + (f"의{rm.group(4)}" if rm.group(4) else "")
        elif rm:
            for n in range(int(rm.group(1)) + 1, int(rm.group(3))):
                out.setdefault(f"제{n}조", "range_expanded")
    return list(out.items())


def _cut_at_next_article(art1: str) -> str:
    """제1조 본문만 남긴다. 본문 속 '「법」 제9조(근무시간 등)' 같은 제목 병기 인용에서는 자르지 않는다."""
    for m in NEXT_ART_HEAD_RE.finditer(art1):
        body = art1[: m.start()].rstrip()
        # '제1조의N(제목)' can only be a citation right after a law name or a list connector
        is_art1_branch = re.match(r"\s제\s*1\s*조\s*의", m.group(0)) and not re.search(r"(?:[」』),]|및|법|령|규칙)$", body)
        if is_art1_branch or ART_BODY_END_RE.search(body):
            return body
    return art1


def parse_art1_basis(
    text: str | None,
    *,
    denylist: Iterable[str] | None = None,
) -> list[tuple[str, str, str]]:
    """제1조(목적/근거) 또는 '1./Ⅰ. 목적' 구간에서만 (법령명, 조문번호 또는 '', 발췌) 튜플을 결정론 추출한다."""
    return [row[:3] for row in _parse_art1_rows(text, denylist=denylist)]


def _parse_art1_rows(
    text: str | None,
    *,
    denylist: Iterable[str] | None = None,
) -> list[tuple[str, str, str, str]]:
    """parse_art1_basis와 같되 넷째 값으로 조문 범위 표시(expand_articles)를 붙인다."""
    if not text:
        return []
    deny_set = DEFAULT_ADMRUL_DENYLIST if denylist is None else {norm_law(x) for x in denylist if norm_law(x)}

    m_art1 = re.search(r"(?:^|\s)제\s*1\s*조\s*\(", text)
    if m_art1:
        sub = text[m_art1.start():]
        m2 = re.search(r"(?:^|\s)제\s*2\s*조(?:의\d+)?\s*\(", sub)
        art1 = _cut_at_next_article(sub[: m2.start()] if m2 else sub[:600])
    else:
        m_purp = re.search(r"(?:^|\s)(?:Ⅰ|I|1)\s*[\.\)]\s*목\s*적", text)
        if not m_purp:
            # 제1조/목적 구획이 없는 본문형 공고·예규의 단순 '참조' 인용 혼입 차단
            return []
        sub = text[m_purp.start():]
        m_next = re.search(r"(?:^|\s)(?:(?:Ⅱ|II|2)\s*[\.\)]\s*[가-힣]|제\s*2\s*조(?:의\d+)?\s*\()", sub)
        art1 = sub[: m_next.start()] if m_next else sub[:500]
    art1_snip = _trim_text(art1, 300)

    out: list[tuple[str, str, str, str]] = []
    bracket_hits = list(BRACKET_LAW_RE.finditer(art1))
    last_base_law: str | None = None
    for m in bracket_hits:
        lname = _WS_RE.sub(" ", m.group(1)).strip()
        nl = norm_law(lname)
        arts_seg = m.group(2) or ""
        base = re.sub(r"\s*(?:시행령|시행규칙)$", "", lname).strip()
        if nl not in deny_set and re.search(r"(법률|법)$", base):
            last_base_law = base
        if nl and nl not in deny_set:
            for a, span in expand_articles(arts_seg) or [("", "")]:
                out.append((lname, a, art1_snip, span))

        start_after = m.end()
        next_pos = len(art1)
        for nb in bracket_hits:
            if nb.start() > start_after:
                next_pos = nb.start()
                break
        between = art1[start_after:next_pos]
        if last_base_law:
            both_spans: list[tuple[int, int]] = []
            for bm in SAME_BOTH_SUBLAW_RE.finditer(between):
                both_spans.append((bm.start(), bm.end()))
                out.append((f"{last_base_law} {bm.group(1)}", "", art1_snip, ""))
                out.append((f"{last_base_law} {bm.group(2)}", "", art1_snip, ""))
            for sm in SAME_SUBLAW_RE.finditer(between):
                if any(s0 <= sm.start() < s1 for s0, s1 in both_spans):
                    continue
                sub_lname = f"{last_base_law} {sm.group(1)}"
                for a, span in expand_articles(sm.group(2)) or [("", "")]:
                    out.append((sub_lname, a, art1_snip, span))

    out.extend(_parse_alias_citations(art1, bracket_hits, deny_set, art1_snip, existing=out))
    return out


ALIAS_DEF_RE = re.compile(
    r"^\s*\(\s*이하\s*[\"“”'‘’「『]\s*([가-힣]{1,8})\s*[\"“”'‘’」』]\s*(?:이?라|로)\s*한다\s*\)"
)


def _parse_alias_citations(
    art1: str,
    bracket_hits: list[re.Match[str]],
    deny_set: Iterable[str],
    art1_snip: str,
    *,
    existing: list[tuple[str, str, str, str]],
) -> list[tuple[str, str, str, str]]:
    """'「X법」(이하 "법"이라 한다)' 약칭 정의 뒤의 '법 시행규칙 제N조'·'법 제N조' 인용을 결정론 추출한다.

    가드: 약칭은 브래킷 법령명 바로 뒤 괄호에서 정의된 것만, 사용은 정의 뒤에서만, 앞 글자가 한글이거나
    '같은'·'동'으로 시작하는 경우(SAME_SUBLAW 영역)는 제외, 약칭 단독 인용은 조문 번호가 있을 때만 채택.
    """
    deny = set(deny_set)
    seen = {(norm_law(a), b) for a, b, *_ in existing}
    out: list[tuple[str, str, str, str]] = []
    for m in bracket_hits:
        lname = _WS_RE.sub(" ", m.group(1)).strip()
        nl = norm_law(lname)
        if not nl or nl in deny:
            continue
        close = art1.find("」", m.start())
        if close < 0:
            close = art1.find("』", m.start())
        if close < 0:
            continue
        dm = ALIAS_DEF_RE.match(art1[close + 1:])
        if not dm:
            continue
        alias = dm.group(1)
        is_base = bool(re.search(r"(법률|법)$", lname)) and not re.search(r"(시행령|시행규칙)$", lname)
        use_re = re.compile(
            r"(?<![가-힣])" + re.escape(alias) + r"\s*(시행령|시행규칙)?\s*"
            r"((?:제\s*\d+\s*조(?:\s*의\s*\d+)?(?:\s*제\s*\d+\s*항)?(?:\s*제\s*\d+\s*호)?(?:\s*[ㆍ·,]\s*|\s*및\s*|\s*내지\s*|\s*부터\s*|\s*까지\s*)*)+)?"
        )
        tail_start = close + 1 + dm.end()
        for um in use_re.finditer(art1, tail_start):
            prefix = art1[max(0, um.start() - 3): um.start()]
            if re.search(r"(같은|동)\s*$", prefix):
                continue
            sub_kind = um.group(1)
            arts = expand_articles(um.group(2))
            if sub_kind:
                if not is_base:
                    continue
                target = f"{lname} {sub_kind}"
            else:
                if not arts:
                    continue
                target = lname
            if norm_law(target) in deny:
                continue
            for a, span in arts or [("", "")]:
                key = (norm_law(target), a)
                if key in seen:
                    continue
                seen.add(key)
                out.append((target, a, art1_snip, span))
    return out


def _iter_admrul_rows(
    *,
    admrul_index_db: Path | None,
    admrul_db: Path | None,
) -> tuple[list[tuple[str, str, str, str, str, str]], str]:
    """index.db(우선, admrul-all.db kind 보강) 또는 admrul-all.db 단독에서 행정규칙 제1조 텍스트를 읽는다."""
    ver_meta: dict[str, tuple[str, str]] = {}
    if admrul_db and admrul_db.is_file():
        adb = _ro_connect(admrul_db)
        try:
            tables = {r[0] for r in adb.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if "versions" in tables:
                for mst, kind, ministry in adb.execute("SELECT mst, kind, ministry FROM versions").fetchall():
                    ver_meta[str(mst)] = (str(kind or ""), str(ministry or ""))
        finally:
            adb.close()

    rows: list[tuple[str, str, str, str, str, str]] = []
    if admrul_index_db and admrul_index_db.is_file():
        idb = _ro_connect(admrul_index_db)
        try:
            for mst, rid, rname, rkind, rmin, head in idb.execute(
                "SELECT mst, rule_id, name, kind, ministry, head FROM rules ORDER BY mst ASC"
            ).fetchall():
                mst_s = str(mst or "")
                vk, vm = ver_meta.get(mst_s, ("", ""))
                rows.append((
                    mst_s,
                    str(rid or ""),
                    str(rname or ""),
                    _clean_admrul_kind(rkind, vk),
                    str(vm or rmin or ""),
                    str(head or ""),
                ))
        finally:
            idb.close()
        return rows, "index_db" + ("+admrul_db_meta" if ver_meta else "")

    if admrul_db and admrul_db.is_file():
        adb = _ro_connect(admrul_db)
        try:
            art_heads: dict[str, list[str]] = defaultdict(list)
            for mst, art_no, body in adb.execute(
                "SELECT a.mst, a.art_no, t.body FROM arts a JOIN texts t ON a.hash = t.hash "
                "WHERE a.seq <= 3 ORDER BY a.mst ASC, a.seq ASC"
            ).fetchall():
                art_heads[str(mst)].append(f"{art_no or ''} {body or ''}".strip())
            for mst, rid, rname, rkind, rmin in adb.execute(
                "SELECT mst, rule_id, name, kind, ministry FROM versions ORDER BY mst ASC"
            ).fetchall():
                mst_s = str(mst or "")
                head = " ".join(art_heads.get(mst_s, []))[:900]
                rows.append((
                    mst_s,
                    str(rid or ""),
                    str(rname or ""),
                    _clean_admrul_kind(rkind),
                    str(rmin or ""),
                    head,
                ))
        finally:
            adb.close()
        return rows, "admrul_db_only"

    return [], "none"


def _build_admrul_links(
    *,
    admrul_index_db: Path | None,
    admrul_db: Path | None,
    law_catalog: dict[str, tuple[str, str]],
    denylist: Iterable[str] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    raw_rules, source_mode = _iter_admrul_rows(admrul_index_db=admrul_index_db, admrul_db=admrul_db)
    deny_set = DEFAULT_ADMRUL_DENYLIST if denylist is None else {norm_law(x) for x in denylist if norm_law(x)}

    stats: Counter[str] = Counter()
    node_map: dict[str, dict[str, Any]] = {}
    link_rows: list[dict[str, Any]] = []
    matched_laws: set[str] = set()
    matched_arts: set[str] = set()

    for mst, rid, rname, rkind, rmin, head in raw_rules:
        stats["total_rules_scanned"] += 1
        # denied 건수 집계(정규화 전 후 비교)
        raw_pairs = _parse_art1_rows(head, denylist=())
        seen_pair: set[tuple[str, str]] = set()
        for lname, art, art1_snip, span in raw_pairs:
            nl = norm_law(lname)
            if not nl:
                continue
            if nl in deny_set:
                stats["denied_boilerplate_links"] += 1
                continue
            entry = law_catalog.get(nl)
            if entry is None:
                stats["unmatched_catalog_links"] += 1
                continue
            law_key, canon_name = entry
            if (law_key, art) in seen_pair:
                continue
            seen_pair.add((law_key, art))
            article_key = f"{law_key}/{art}" if art else ""
            if mst not in node_map:
                node_map[mst] = {
                    "mst": mst,
                    "rule_id": rid,
                    "name": rname,
                    "kind": rkind,
                    "ministry": rmin,
                    "art1_snip": art1_snip,
                }
            matched_laws.add(law_key)
            if article_key:
                matched_arts.add(article_key)
                stats["links_with_explicit_art"] += 1
            stats["matched_links"] += 1
            link_rows.append({
                "mst": mst,
                "law_key": law_key,
                "law_name": canon_name,
                "law_norm": nl,
                "art": art,
                "article_key": article_key,
                "match_basis": f"art1_{span}" if span else "art1_direct_parse",
            })

    summary = {
        "source_mode": source_mode,
        "catalog_laws": len(law_catalog),
        "denylist_size": len(deny_set),
        "total_rules_scanned": stats["total_rules_scanned"],
        "matched_distinct_rules": len(node_map),
        "matched_rules_pct": round(len(node_map) / max(1, stats["total_rules_scanned"]) * 100, 2),
        "matched_distinct_laws": len(matched_laws),
        "matched_distinct_articles": len(matched_arts),
        "total_links": stats["matched_links"],
        "links_with_explicit_art": stats["links_with_explicit_art"],
        "denied_boilerplate_links": stats["denied_boilerplate_links"],
        "unmatched_catalog_links": stats["unmatched_catalog_links"],
    }
    return list(node_map.values()), link_rows, summary


# --- SQLite 빌더 (원자적 생성, 개인 경로 미저장) -----------------------------

def _init_bridge_schema(conn: sqlite3.Connection) -> None:
    conn.executescript("""
        CREATE TABLE bridge_meta (
            k TEXT PRIMARY KEY,
            v TEXT NOT NULL
        );

        CREATE TABLE minwon_form_links (
            minwon_id     INTEGER PRIMARY KEY,
            code          TEXT NOT NULL DEFAULT '',
            mw_name       TEXT NOT NULL DEFAULT '',
            mw_name_norm  TEXT NOT NULL DEFAULT '',
            mw_org        TEXT NOT NULL DEFAULT '',
            form_law_id   TEXT NOT NULL DEFAULT '',
            law_key       TEXT NOT NULL DEFAULT '',
            form_law_name TEXT NOT NULL DEFAULT '',
            law_norm      TEXT NOT NULL DEFAULT '',
            form_key      TEXT NOT NULL DEFAULT '',
            form_no       TEXT NOT NULL DEFAULT '',
            form_title    TEXT NOT NULL DEFAULT '',
            match_tier    TEXT NOT NULL DEFAULT '',
            title_sim     REAL NOT NULL DEFAULT 0.0,
            hwp_url       TEXT NOT NULL DEFAULT '',
            pdf_url       TEXT NOT NULL DEFAULT '',
            period        TEXT NOT NULL DEFAULT '',
            fee           TEXT NOT NULL DEFAULT '',
            guide_snip    TEXT NOT NULL DEFAULT '',
            officer_check TEXT NOT NULL DEFAULT '',
            has_consent   INTEGER NOT NULL DEFAULT 0,
            backfill_docs INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX idx_mf_law_key ON minwon_form_links(law_key);
        CREATE INDEX idx_mf_law_norm ON minwon_form_links(law_norm);
        CREATE INDEX idx_mf_mw_norm ON minwon_form_links(mw_name_norm);
        CREATE INDEX idx_mf_code ON minwon_form_links(code);

        CREATE TABLE admrul_nodes (
            mst       TEXT PRIMARY KEY,
            rule_id   TEXT NOT NULL DEFAULT '',
            name      TEXT NOT NULL DEFAULT '',
            kind      TEXT NOT NULL DEFAULT '',
            ministry  TEXT NOT NULL DEFAULT '',
            art1_snip TEXT NOT NULL DEFAULT ''
        );

        CREATE TABLE admrul_law_links (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            mst         TEXT NOT NULL,
            law_key     TEXT NOT NULL,
            law_name    TEXT NOT NULL,
            law_norm    TEXT NOT NULL,
            art         TEXT NOT NULL DEFAULT '',
            article_key TEXT NOT NULL DEFAULT '',
            match_basis TEXT NOT NULL DEFAULT 'art1_direct_parse'
        );
        CREATE INDEX idx_al_law_key ON admrul_law_links(law_key);
        CREATE INDEX idx_al_article_key ON admrul_law_links(article_key);
        CREATE INDEX idx_al_law_norm_art ON admrul_law_links(law_norm, art);
        CREATE INDEX idx_al_mst ON admrul_law_links(mst);
    """)


def build_bridges_db(
    out_db: str | Path,
    *,
    forms_db: str | Path | None = None,
    minwon_db: str | Path | None = None,
    admrul_index_db: str | Path | None = None,
    admrul_db: str | Path | None = None,
    lawids_db: str | Path | None = None,
    expc_index_db: str | Path | None = None,
    canonical_root: str | Path | None = None,
    repo_root: str | Path | None = None,
    include_repo_catalog: bool = True,
    extra_denylist: Iterable[str] | None = None,
) -> dict[str, Any]:
    """읽기 전용 원천 DB들로부터 bridges.sqlite를 원자적으로 생성한다(개인 경로 미기록)."""
    out_path = Path(out_db)
    f_path = Path(forms_db) if forms_db else None
    m_path = Path(minwon_db) if minwon_db else None
    ai_path = Path(admrul_index_db) if admrul_index_db else None
    ad_path = Path(admrul_db) if admrul_db else None
    # Omitted sources are skipped (clean clone); a source that was named must exist
    for label, src in (
        ("forms_db", forms_db), ("minwon_db", minwon_db), ("admrul_index_db", admrul_index_db),
        ("admrul_db", admrul_db), ("lawids_db", lawids_db), ("expc_index_db", expc_index_db),
    ):
        if src and not Path(src).is_file():
            raise FileNotFoundError(f"지정한 {label} 파일이 없습니다: {src}")

    minwon_links: list[dict[str, Any]] = []
    minwon_summary: dict[str, Any] = {"skipped": True, "reason": "forms_db_or_minwon_db_missing"}
    if f_path and f_path.is_file() and m_path and m_path.is_file():
        ad_forms = load_admrul_form_index(ad_path) if (ad_path and ad_path.is_file()) else {}
        minwon_links, minwon_summary = _build_minwon_form_links(f_path, m_path, admrul_forms=ad_forms)

    deny_set = set(DEFAULT_ADMRUL_DENYLIST)
    if extra_denylist:
        deny_set.update(norm_law(x) for x in extra_denylist if norm_law(x))

    admrul_nodes: list[dict[str, Any]] = []
    admrul_links: list[dict[str, Any]] = []
    admrul_summary: dict[str, Any] = {"skipped": True, "reason": "admrul_db_missing"}
    if (ai_path and ai_path.is_file()) or (ad_path and ad_path.is_file()):
        catalog = build_law_catalog(
            repo_root=repo_root,
            forms_db=f_path if (f_path and f_path.is_file()) else None,
            lawids_db=lawids_db,
            expc_index_db=expc_index_db,
            canonical_root=canonical_root,
            include_repo_catalog=include_repo_catalog,
        )
        admrul_nodes, admrul_links, admrul_summary = _build_admrul_links(
            admrul_index_db=ai_path if (ai_path and ai_path.is_file()) else None,
            admrul_db=ad_path if (ad_path and ad_path.is_file()) else None,
            law_catalog=catalog,
            denylist=deny_set,
        )

    if not (minwon_links or admrul_links) and out_path.is_file():
        raise ValueError(f"브리지가 0건이라 기존 파일을 덮어쓰지 않습니다: {out_path}")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    built_at = datetime.now(KST).isoformat(timespec="seconds")
    report = {
        "schema_version": BRIDGE_SCHEMA_VERSION,
        "built_at": built_at,
        "external_api_cost_usd": 0.0,
        "jev_calls": 0,
        "minwon_forms": minwon_summary,
        "admrul_basis": admrul_summary,
        "counts": {
            "minwon_form_links": len(minwon_links),
            "admrul_nodes": len(admrul_nodes),
            "admrul_law_links": len(admrul_links),
        },
        "disclaimer": DISCLAIMER,
    }

    fd, tmp_name = tempfile.mkstemp(prefix=".bridges_", suffix=".sqlite", dir=str(out_path.parent))
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        conn = sqlite3.connect(str(tmp_path))
        try:
            _init_bridge_schema(conn)
            conn.executemany(
                "INSERT INTO bridge_meta(k, v) VALUES (?, ?)",
                [
                    ("schema_version", BRIDGE_SCHEMA_VERSION),
                    ("built_at", built_at),
                    ("minwon_form_links_count", str(len(minwon_links))),
                    ("admrul_nodes_count", str(len(admrul_nodes))),
                    ("admrul_law_links_count", str(len(admrul_links))),
                    ("summary_json", json.dumps(report, ensure_ascii=False)),
                ],
            )
            if minwon_links:
                conn.executemany(
                    """INSERT INTO minwon_form_links(
                        minwon_id, code, mw_name, mw_name_norm, mw_org,
                        form_law_id, law_key, form_law_name, law_norm,
                        form_key, form_no, form_title, match_tier, title_sim,
                        hwp_url, pdf_url, period, fee, guide_snip, officer_check,
                        has_consent, backfill_docs
                    ) VALUES (
                        :minwon_id, :code, :mw_name, :mw_name_norm, :mw_org,
                        :form_law_id, :law_key, :form_law_name, :law_norm,
                        :form_key, :form_no, :form_title, :match_tier, :title_sim,
                        :hwp_url, :pdf_url, :period, :fee, :guide_snip, :officer_check,
                        :has_consent, :backfill_docs
                    )""",
                    minwon_links,
                )
            if admrul_nodes:
                conn.executemany(
                    """INSERT INTO admrul_nodes(mst, rule_id, name, kind, ministry, art1_snip)
                       VALUES (:mst, :rule_id, :name, :kind, :ministry, :art1_snip)""",
                    admrul_nodes,
                )
            if admrul_links:
                conn.executemany(
                    """INSERT INTO admrul_law_links(mst, law_key, law_name, law_norm, art, article_key, match_basis)
                       VALUES (:mst, :law_key, :law_name, :law_norm, :art, :article_key, :match_basis)""",
                    admrul_links,
                )
            conn.commit()
        finally:
            conn.close()
        os.replace(tmp_path, out_path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise

    report["db_bytes"] = out_path.stat().st_size
    return report


# --- 초경량 읽기 전용 조회 스토어 (0-RAM, 클린 클론 graceful fallback) -------

class DeterministicBridgeStore:
    """bridges.sqlite에 대한 0-RAM 읽기 전용 조회 래퍼."""

    def __init__(self, db_path: str | Path | None = None):
        self.db_path = Path(db_path) if db_path else None
        self.available: bool = bool(self.db_path and self.db_path.is_file())
        self.error: str | None = None if self.available else "bridges_db_missing"
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        self._tables: set[str] = set()
        self._meta: dict[str, str] = {}
        self._law_form_counts: dict[str, int] = {}

    def open(self) -> sqlite3.Connection | None:
        if not self.available or self.db_path is None:
            return None
        with self._lock:
            if self._conn is not None:
                return self._conn
            try:
                con = _ro_connect(self.db_path)
                tables = {
                    str(r[0])
                    for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                }
                if not tables & {"admrul_law_links", "minwon_form_links"}:
                    con.close()
                    self.available = False
                    self.error = "bridges_schema_missing"
                    return None
                if "bridge_meta" in tables:
                    self._meta = {
                        str(k): str(v)
                        for k, v in con.execute("SELECT k, v FROM bridge_meta").fetchall()
                    }
                self._tables = tables
                self._conn = con
                return con
            except (sqlite3.Error, OSError) as exc:
                self.available = False
                self.error = f"{type(exc).__name__}: {exc}"
                return None

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except sqlite3.Error:
                    pass
                self._conn = None

    def status(self) -> dict[str, Any]:
        con = self.open()
        if con is None:
            return {
                "available": False,
                "reason": self.error or "bridges_db_missing",
                "minwon_form_links": 0,
                "admrul_nodes": 0,
                "admrul_law_links": 0,
            }
        with self._lock:
            return {
                "available": True,
                "schema_version": self._meta.get("schema_version", BRIDGE_SCHEMA_VERSION),
                "built_at": self._meta.get("built_at", ""),
                "minwon_form_links": int(self._meta.get("minwon_form_links_count", "0") or 0),
                "admrul_nodes": int(self._meta.get("admrul_nodes_count", "0") or 0),
                "admrul_law_links": int(self._meta.get("admrul_law_links_count", "0") or 0),
            }

    def lookup_admrul(
        self,
        *,
        law_key: str = "",
        law_name: str = "",
        art: str = "",
        query: str = "",
        limit: int = 2,
        allow_law_level_fallback: bool = True,
    ) -> list[dict[str, Any]]:
        """법령/조문 키에 연결된 핵심 하위 행정규칙(고시·훈령·예규)을 초경량 조회한다."""
        limit = max(0, min(int(limit), 20))
        if limit == 0:
            return []
        con = self.open()
        if con is None or "admrul_law_links" not in self._tables or "admrul_nodes" not in self._tables:
            return []

        lk = str(law_key or "").strip()
        ln = norm_law(law_name)
        art_s = str(art or "").strip()
        if not lk and not ln:
            return []

        q_terms = _query_terms(query)
        rows: list[tuple[int, str, str, str, str, str, str, str]] = []
        with self._lock:
            try:
                if art_s and lk:
                    ak = f"{lk}/{art_s}"
                    for mst, name, kind, ministry, l_key, l_name, l_art, l_ak in con.execute(
                        """SELECT n.mst, n.name, n.kind, n.ministry, l.law_key, l.law_name, l.art, l.article_key
                           FROM admrul_law_links l
                           JOIN admrul_nodes n ON n.mst = l.mst
                           WHERE l.article_key = ?""",
                        (ak,),
                    ).fetchall():
                        rows.append((0, str(mst), str(name), str(kind), str(ministry), str(l_key), str(l_name), str(l_art)))
                elif art_s and ln:
                    for mst, name, kind, ministry, l_key, l_name, l_art, l_ak in con.execute(
                        """SELECT n.mst, n.name, n.kind, n.ministry, l.law_key, l.law_name, l.art, l.article_key
                           FROM admrul_law_links l
                           JOIN admrul_nodes n ON n.mst = l.mst
                           WHERE l.law_norm = ? AND l.art = ?""",
                        (ln, art_s),
                    ).fetchall():
                        rows.append((0, str(mst), str(name), str(kind), str(ministry), str(l_key), str(l_name), str(l_art)))

                # 조문 지정 시 타 조문 규칙은 오귀속 방지를 위해 섞지 않고, 조문 미지정(법령 수준) 근거만 보조 조회
                if (not rows) and (not art_s or allow_law_level_fallback):
                    if lk:
                        for mst, name, kind, ministry, l_key, l_name, l_art in con.execute(
                            """SELECT n.mst, n.name, n.kind, n.ministry, l.law_key, l.law_name, l.art
                               FROM admrul_law_links l
                               JOIN admrul_nodes n ON n.mst = l.mst
                               WHERE l.law_key = ? AND l.art = ''""",
                            (lk,),
                        ).fetchall():
                            rows.append((1, str(mst), str(name), str(kind), str(ministry), str(l_key), str(l_name), str(l_art)))
                    elif ln:
                        for mst, name, kind, ministry, l_key, l_name, l_art in con.execute(
                            """SELECT n.mst, n.name, n.kind, n.ministry, l.law_key, l.law_name, l.art
                               FROM admrul_law_links l
                               JOIN admrul_nodes n ON n.mst = l.mst
                               WHERE l.law_norm = ? AND l.art = ''""",
                            (ln,),
                        ).fetchall():
                            rows.append((1, str(mst), str(name), str(kind), str(ministry), str(l_key), str(l_name), str(l_art)))
            except sqlite3.Error:
                return []

        scored: list[tuple[int, int, int, str, dict[str, Any]]] = []
        seen_mst: set[str] = set()
        for pri, mst, name, kind, ministry, l_key, l_name, l_art in rows:
            if mst in seen_mst:
                continue
            seen_mst.add(mst)
            ov = _overlap_score(q_terms, name)
            # 조문이 지정된 카드에서 법령 수준 폴백은 질의어와 규칙명이 겹칠 때만 노출(실질어 없는 질의 포함, 오귀속 방지)
            if art_s and pri == 1 and ov == 0:
                continue
            scored.append((
                pri,
                -ov,
                len(name),
                mst,
                {
                    "mst": mst,
                    "name": name,
                    "kind": kind,
                    "ministry": ministry,
                    "law_key": l_key,
                    "law_name": l_name,
                    "art": l_art,
                    "article_key": f"{l_key}/{l_art}" if (l_key and l_art) else "",
                },
            ))
        scored.sort(key=lambda x: (x[0], x[1], x[2], x[3]))
        return [x[4] for x in scored[:limit]]

    def search_admrul_by_query(
        self,
        query: str,
        law_anchors: Iterable[str],
        *,
        limit: int = 1,
        min_overlap: int = 2,
    ) -> list[dict[str, Any]]:
        """질의의 법령명 앵커 + 행정규칙명 어휘 겹침으로 (규칙, 모법 조문) 링크를 직접 찾는다.

        Tier 2 태그 행이 없는 조문(예: 고시 위임 조문)도 스탠드얼론 브리지 카드로 서빙하기 위한 조회다.
        오귀속 방지 가드:
          G1 질의에 명시된 법령명(앵커)과 같은 모법 링크만 채택(타 법령 링크로 번지지 않음)
          G2 질의에 '제N조'가 있으면 같은 조문 링크만 채택
          G3 법령명·행정규칙 종류어를 뺀 실질 어휘가 min_overlap개 이상 겹치고, 질의 어휘의 과반이 규칙명에
             있거나 규칙명 어휘의 과반이 질의에 있을 것(문장형 질의의 요청 표현 때문에 떨어지지 않게)
          G4 조문이 명시된(art != '') 링크만 반환 — 카드 unit_key가 곧 조문 단위 article_key
        """
        limit = max(0, min(int(limit), 5))
        anchors = [a for a in (norm_law(x) for x in law_anchors) if len(a) >= 3]
        if limit == 0 or not anchors or not query:
            return []
        con = self.open()
        if con is None or "admrul_law_links" not in self._tables or "admrul_nodes" not in self._tables:
            return []

        anchor_set = set(anchors)
        kind_words = {
            "고시", "훈령", "예규", "지침", "규정", "세칙", "공고", "요령", "대통령훈령", "국무총리훈령",
            "행정규칙", "고시명", "훈령명", "예규명", "지침명", "규정명",
        }
        terms: set[str] = set()
        for raw_w in _WORD_TOK_RE.findall(unicodedata.normalize("NFC", query)):
            wl = raw_w.lower()
            if re.fullmatch(r"[가-힣]{3,}", wl):
                for suf in ("에서", "으로", "에게", "부터", "까지", "하는", "되는", "의", "을", "를", "이", "가", "은", "는", "에", "도", "과", "와"):
                    if wl.endswith(suf) and len(wl) - len(suf) >= 2:
                        wl = wl[: -len(suf)]
                        break
            if (
                wl in _QUERY_STOP
                or wl in kind_words
                or norm_law(wl) in anchor_set
                or wl.isdigit()
                or re.fullmatch(r"제\d+조(?:의\d+)?", wl)
                or len(wl) < 2
            ):
                continue
            terms.add(wl)
        if len(terms) < min_overlap:
            return []
        q_arts = {f"제{m.group(1)}조" + (f"의{m.group(2)}" if m.group(2) else "") for m in ART_SINGLE_RE.finditer(query)}

        cands: list[tuple[int, int, int, str, dict[str, Any]]] = []
        seen: set[tuple[str, str]] = set()
        with self._lock:
            try:
                for anc in anchors:
                    rows = con.execute(
                        """SELECT n.mst, n.name, n.kind, n.ministry, l.law_key, l.law_name, l.law_norm, l.art
                           FROM admrul_law_links l
                           JOIN admrul_nodes n ON n.mst = l.mst
                           WHERE (l.law_norm = ? OR l.law_norm IN (? || '시행령', ? || '시행규칙')) AND l.art != ''""",
                        (anc, anc, anc),
                    ).fetchall()
                    for mst, name, kind, ministry, l_key, l_name, l_norm, l_art in rows:
                        key = (str(mst), f"{l_key}/{l_art}")
                        if key in seen:
                            continue
                        seen.add(key)
                        if q_arts and str(l_art) not in q_arts:
                            continue
                        ov = _overlap_score(terms, str(name))
                        name_words = {
                            w for w in _WORD_TOK_RE.findall(unicodedata.normalize("NFC", str(name)).lower())
                            if w not in _QUERY_STOP and w not in kind_words
                        }
                        named = sum(1 for w in name_words if any(t in w for t in terms))
                        if ov < min_overlap or (ov * 2 < len(terms) and named * 2 <= len(name_words)):
                            continue
                        exact_law = 0 if str(l_norm) == anc else 1
                        cands.append((-ov, exact_law, len(str(name)), key[1], {
                            "mst": str(mst), "name": str(name), "kind": str(kind),
                            "ministry": str(ministry), "law_key": str(l_key), "law_name": str(l_name),
                            "art": str(l_art), "article_key": key[1], "overlap": ov,
                        }))
            except sqlite3.Error:
                return []
        cands.sort(key=lambda x: (x[0], x[1], x[2], x[3]))
        out: list[dict[str, Any]] = []
        seen_ak: set[str] = set()
        for c in cands:
            if c[3] in seen_ak:
                continue
            seen_ak.add(c[3])
            out.append(c[4])
            if len(out) >= limit:
                break
        return out

    def lookup_forms(
        self,
        *,
        law_key: str = "",
        law_name: str = "",
        query: str = "",
        limit: int = 2,
        require_query_overlap: bool = False,
        require_query_overlap_if_many: bool = False,
    ) -> list[dict[str, Any]]:
        """법령 키(또는 시행규칙 확장)에 매칭된 법정 별지서식을 초경량 조회한다."""
        limit = max(0, min(int(limit), 20))
        if limit == 0:
            return []
        con = self.open()
        if con is None or "minwon_form_links" not in self._tables:
            return []

        lk = str(law_key or "").strip()
        ln = norm_law(law_name)
        if not lk and not ln:
            return []

        rows: list[tuple[Any, ...]] = []
        with self._lock:
            try:
                if lk:
                    rows = con.execute(
                        """SELECT minwon_id, mw_name, law_key, form_law_name, form_key, form_no, form_title,
                                  match_tier, title_sim, hwp_url, pdf_url
                           FROM minwon_form_links
                           WHERE law_key = ?
                           ORDER BY title_sim DESC, minwon_id ASC
                           LIMIT 80""",
                        (lk,),
                    ).fetchall()
                if not rows and ln:
                    cand_norms = [ln]
                    if not ln.endswith(("시행규칙", "규칙", "시행령")):
                        cand_norms.append(ln + "시행규칙")
                    elif ln.endswith("시행령"):
                        cand_norms.append(ln[:-3] + "시행규칙")
                    ph = ", ".join("?" for _ in cand_norms)
                    rows = con.execute(
                        f"""SELECT minwon_id, mw_name, law_key, form_law_name, form_key, form_no, form_title,
                                   match_tier, title_sim, hwp_url, pdf_url
                            FROM minwon_form_links
                            WHERE law_norm IN ({ph})
                            ORDER BY title_sim DESC, minwon_id ASC
                            LIMIT 80""",
                        cand_norms,
                    ).fetchall()
            except sqlite3.Error:
                return []

        if not rows:
            return []

        q_terms = _query_terms(query)
        need_overlap = require_query_overlap or (require_query_overlap_if_many and len(rows) > 2)
        scored: list[tuple[int, float, int, dict[str, Any]]] = []
        seen_form: set[tuple[str, str]] = set()
        for mw_id, mw_name, l_key, fl_name, f_key, f_no, f_title, tier, tsim, hwp_url, pdf_url in rows:
            fk = (str(l_key), str(f_key))
            if fk in seen_form:
                continue
            seen_form.add(fk)
            ov = _overlap_score(q_terms, f"{mw_name} {f_title}")
            if need_overlap and ov == 0:
                continue
            scored.append((
                -ov,
                -float(tsim or 0.0),
                int(mw_id),
                {
                    "minwon_id": int(mw_id),
                    "mw_name": str(mw_name or ""),
                    "law_key": str(l_key or ""),
                    "form_law_name": str(fl_name or ""),
                    "form_key": str(f_key or ""),
                    "form_no": str(f_no or ""),
                    "form_title": str(f_title or ""),
                    "match_tier": str(tier or ""),
                    "title_sim": float(tsim or 0.0),
                    "hwp_url": str(hwp_url or ""),
                    "pdf_url": str(pdf_url or ""),
                },
            ))
        scored.sort(key=lambda x: (x[0], x[1], x[2]))
        return [x[3] for x in scored[:limit]]

    def enrich_unit_links(
        self,
        unit_key: str | None,
        *,
        law_name: str = "",
        query: str = "",
        max_admrul: int = 2,
        max_forms: int = 2,
    ) -> dict[str, list[dict[str, Any]]]:
        """unit_key(중앙 법령 LAW:<id>[/제N조]) 기준 관련 행정규칙·법정 별지서식을 초경량 반환한다."""
        uk = str(unit_key or "").strip()
        if not self.available or not uk or uk.startswith(_LOCAL_PREFIXES):
            return {"admrul": [], "forms": []}
        lk, art = _extract_law_and_art_from_unit_key(uk)
        if not lk and not law_name:
            return {"admrul": [], "forms": []}
        admruls = self.lookup_admrul(
            law_key=lk,
            law_name=law_name,
            art=art,
            query=query,
            limit=max_admrul,
            allow_law_level_fallback=bool(query),
        )
        forms = self.lookup_forms(
            law_key=lk,
            law_name=law_name,
            query=query,
            limit=max_forms,
            require_query_overlap=bool(art),
            require_query_overlap_if_many=True,
        )
        return {"admrul": admruls, "forms": forms}

    def format_compact_labels(
        self,
        unit_key: str | None,
        *,
        law_name: str = "",
        query: str = "",
        max_admrul: int = 2,
        max_forms: int = 2,
        max_label_chars: int = 44,
    ) -> tuple[list[str], list[str]]:
        """AutoRAG 2.0 Tier 2 팩트카드 부착용 초경량 문자열 목록(행정규칙명, 별지번호+서식명)을 만든다."""
        data = self.enrich_unit_links(
            unit_key,
            law_name=law_name,
            query=query,
            max_admrul=max_admrul,
            max_forms=max_forms,
        )
        admrul_labels: list[str] = []
        for a in data["admrul"]:
            name = str(a.get("name") or "").strip()
            kind = str(a.get("kind") or "").strip()
            if not name:
                continue
            raw = f"{name} ({kind})" if kind and kind not in name else name
            admrul_labels.append(_trim_text(raw, max_label_chars))
        form_labels: list[str] = []
        for f in data["forms"]:
            fno = str(f.get("form_no") or "").strip()
            ftitle = str(f.get("form_title") or f.get("mw_name") or "").strip()
            if not fno and not ftitle:
                continue
            raw = f"{fno} {ftitle}".strip()
            form_labels.append(_trim_text(raw, max_label_chars))
        return admrul_labels, form_labels


def attach_bridges_to_graph(
    g: Any,
    bridges_db: str | Path,
    *,
    only_matching_nodes: bool = True,
    max_per_node: int = 20,
) -> dict[str, int]:
    """KnowledgeGraph에 bridges.sqlite의 행정규칙 위임(IMPLEMENTS_*) 및 별지서식(HAS_FORM) 엣지를 적재한다."""
    counts = {
        "admrul_nodes_added": 0, "admrul_edges_added": 0, "form_nodes_added": 0, "form_edges_added": 0,
        "admrul_links_truncated": 0, "form_links_truncated": 0,
    }
    bp = Path(bridges_db)
    if not bp.is_file():
        return counts

    con = _ro_connect(bp)
    try:
        tables = {str(r[0]) for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        existing_laws = {
            nid for nid, nd in g.nodes.items()
            if nd.get("kind") == "law" and _LAW_KEY_RE.match(nid)
        }
        if only_matching_nodes and not existing_laws:
            return counts

        if "admrul_law_links" in tables and "admrul_nodes" in tables:
            per_target: Counter[str] = Counter()
            sql = (
                "SELECT n.mst, n.rule_id, n.name, n.kind, n.ministry, l.law_key, l.law_name, l.art, l.article_key "
                "FROM admrul_law_links l JOIN admrul_nodes n ON n.mst = l.mst"
            )
            params: list[Any] = []
            if only_matching_nodes:
                ph = ", ".join("?" for _ in existing_laws)
                sql += f" WHERE l.law_key IN ({ph})"
                params.extend(sorted(existing_laws))
            sql += " ORDER BY CASE WHEN l.article_key != '' THEN 0 ELSE 1 END, n.mst ASC"
            for mst, rid, name, kind, ministry, lkey, lname, art, akey in con.execute(sql, params).fetchall():
                target = str(akey) if (akey and str(akey) in g.nodes) else str(lkey)
                if only_matching_nodes and target not in g.nodes:
                    continue
                if target not in g.nodes:
                    g._upsert_node(str(lkey), "law", str(lname or lkey), src_type="LAW", confidence="EXTRACTED")
                if max_per_node > 0 and per_target[target] >= max_per_node:
                    counts["admrul_links_truncated"] += 1
                    continue
                per_target[target] += 1
                anid = f"ADMRUL:{mst}"
                is_new = anid not in g.nodes
                g._upsert_node(
                    anid,
                    "admrul",
                    str(name or mst),
                    src_type="ADMRUL",
                    doc_id=str(mst),
                    confidence="EXTRACTED",
                    meta={"rule_id": str(rid or ""), "kind": str(kind or ""), "ministry": str(ministry or "")},
                )
                if is_new:
                    counts["admrul_nodes_added"] += 1
                rel = "IMPLEMENTS_ARTICLE" if (akey and target == str(akey)) else "IMPLEMENTS_LAW"
                g._add_edge(anid, target, rel, "EXTRACTED", evidence="제1조 위임근거 파싱")
                g._add_edge(target, anid, "HAS_ADMRUL", "EXTRACTED", evidence=f"ADMRUL:{mst}")
                counts["admrul_edges_added"] += 2

        if "minwon_form_links" in tables:
            per_law_form: Counter[str] = Counter()
            sql_f = (
                "SELECT minwon_id, mw_name, form_law_id, law_key, form_law_name, form_key, form_no, form_title, hwp_url, pdf_url "
                "FROM minwon_form_links"
            )
            params_f: list[Any] = []
            if only_matching_nodes:
                ph = ", ".join("?" for _ in existing_laws)
                sql_f += f" WHERE law_key IN ({ph})"
                params_f.extend(sorted(existing_laws))
            sql_f += " ORDER BY title_sim DESC, minwon_id ASC"
            for mw_id, mw_name, flid, lkey, flname, fkey, fno, ftitle, hwp_url, pdf_url in con.execute(
                sql_f, params_f
            ).fetchall():
                target = str(lkey)
                if only_matching_nodes and target not in g.nodes:
                    continue
                if target not in g.nodes:
                    g._upsert_node(target, "law", str(flname or target), src_type="LAW", confidence="EXTRACTED")
                if max_per_node > 0 and per_law_form[target] >= max_per_node:
                    counts["form_links_truncated"] += 1
                    continue
                per_law_form[target] += 1
                fnid = f"FORM:{flid}/{fkey}"
                is_new = fnid not in g.nodes
                g._upsert_node(
                    fnid,
                    "form",
                    f"{fno} {ftitle}".strip(),
                    src_type="FORM",
                    doc_id=str(flid),
                    confidence="EXTRACTED",
                    meta={
                        "form_no": str(fno or ""),
                        "minwon_id": int(mw_id),
                        "mw_name": str(mw_name or ""),
                        "hwp_url": str(hwp_url or ""),
                        "pdf_url": str(pdf_url or ""),
                    },
                )
                if is_new:
                    counts["form_nodes_added"] += 1
                g._add_edge(target, fnid, "HAS_FORM", "EXTRACTED", evidence=f"minwon:{mw_id}")
                counts["form_edges_added"] += 1
    finally:
        con.close()
    return counts


# --- CLI ---------------------------------------------------------------------

def main() -> None:
    cg.use_utf8_stdio()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_build = sub.add_parser("build", help="로컬 원천 DB(읽기 전용)에서 bridges.sqlite 구축 ($0)")
    p_build.add_argument("--forms-db", default=os.environ.get("ONTOLOGY_FORMS_DB"))
    p_build.add_argument("--minwon-db", default=os.environ.get("ONTOLOGY_MINWON_DB"))
    p_build.add_argument("--admrul-index-db", default=os.environ.get("ONTOLOGY_ADMRUL_INDEX_DB"))
    p_build.add_argument("--admrul-db", default=os.environ.get("ONTOLOGY_ADMRUL_DB"))
    p_build.add_argument("--lawids-db", default=os.environ.get("ONTOLOGY_LAWIDS_DB"))
    p_build.add_argument("--expc-index-db", default=os.environ.get("ONTOLOGY_EXPC_INDEX_DB"))
    p_build.add_argument("--canonical-root", default=None)
    p_build.add_argument("--no-canonical-catalog", action="store_true")
    p_build.add_argument("--no-repo-catalog", action="store_true")
    p_build.add_argument("--deny-law", action="append", default=[], help="추가 행정규칙 상투어 denylist 법령명")
    p_build.add_argument(
        "--out-db",
        default=os.environ.get("ONTOLOGY_BRIDGES_DB") or str(DEFAULT_BRIDGES_DB),
        help=f"출력 bridges.sqlite 경로 (기본 {DEFAULT_BRIDGES_DB})",
    )

    p_status = sub.add_parser("status", help="bridges.sqlite 상태 요약")
    p_status.add_argument("--bridges-db", default=os.environ.get("ONTOLOGY_BRIDGES_DB") or str(DEFAULT_BRIDGES_DB))

    p_lookup = sub.add_parser("lookup", help="법령/조문 키 기준 하위 행정규칙 및 별지서식 초경량 조회")
    p_lookup.add_argument("--bridges-db", default=os.environ.get("ONTOLOGY_BRIDGES_DB") or str(DEFAULT_BRIDGES_DB))
    p_lookup.add_argument("--unit-key", default="")
    p_lookup.add_argument("--law-name", default="")
    p_lookup.add_argument("--query", default="")
    p_lookup.add_argument("--limit", type=int, default=5)

    a = ap.parse_args()
    try:
        if a.cmd == "build":
            repo_root = Path(__file__).resolve().parent.parent
            expc_idx = a.expc_index_db
            if not expc_idx and (repo_root / DEFAULT_EXPC_INDEX_DB).is_file():
                expc_idx = str(repo_root / DEFAULT_EXPC_INDEX_DB)
            croot = None
            if not a.no_canonical_catalog:
                croot = a.canonical_root or (
                    str(repo_root / DEFAULT_CANONICAL_ROOT) if (repo_root / DEFAULT_CANONICAL_ROOT).is_dir() else None
                )
            rep = build_bridges_db(
                a.out_db,
                forms_db=a.forms_db,
                minwon_db=a.minwon_db,
                admrul_index_db=a.admrul_index_db,
                admrul_db=a.admrul_db,
                lawids_db=a.lawids_db,
                expc_index_db=expc_idx,
                canonical_root=croot,
                repo_root=repo_root,
                include_repo_catalog=not a.no_repo_catalog,
                extra_denylist=a.deny_law,
            )
            print(json.dumps(rep, ensure_ascii=False, indent=2))
            return

        store = DeterministicBridgeStore(a.bridges_db)
        try:
            if a.cmd == "status":
                out = store.status()
                out["disclaimer"] = DISCLAIMER
                print(json.dumps(out, ensure_ascii=False, indent=2))
                return
            if a.cmd == "lookup":
                if not a.unit_key and not a.law_name:
                    sys.exit("오류: --unit-key 또는 --law-name 중 하나를 지정하세요.")
                res = store.enrich_unit_links(
                    a.unit_key,
                    law_name=a.law_name,
                    query=a.query,
                    max_admrul=a.limit,
                    max_forms=a.limit,
                )
                print(json.dumps({
                    "unit_key": a.unit_key,
                    "law_name": a.law_name,
                    "query": a.query,
                    "available": store.available,
                    **res,
                    "disclaimer": DISCLAIMER,
                }, ensure_ascii=False, indent=2))
                return
        finally:
            store.close()
    except (FileNotFoundError, ValueError, KeyError, RuntimeError, sqlite3.Error, OSError) as exc:
        sys.exit(f"오류: {exc}")


if __name__ == "__main__":
    main()
