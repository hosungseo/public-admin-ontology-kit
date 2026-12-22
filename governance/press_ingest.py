#!/usr/bin/env python3
"""보도자료(gov-press-md) 비구속 보충 컨텍스트 수집·정규화·SQLite FTS5 색인 모듈.

gov-press-md 디렉토리의 보도자료 마크다운을 읽어 불변 키(PRESS:<news_item_id>/<loc>)와
비구속 격리 속성(source_role='context_only', non_binding=True)을 부여한다.

핵심 안전 원칙:
  1. PRESS 레코드는 반드시 source_role='context_only', non_binding=True로 고정된다.
  2. SQLite 전용 테이블(press_docs, press_fts)에 격리 저장하며, DB 제약(CHECK)으로
     구속력 있는 층(tags_fts / units_fts) 혼입을 원천 차단한다.
  3. 그래프 투영은 전체 무차별 적재가 아니라 기존 LAW/ORDIN/ADMRUL/G24 노드와
     실제로 매칭되는 비(非)스텁 보도자료만 선택적 투영(INFERRED)한다.
  4. 부처명(ministry) 롱테일 노이즈(가상현실·가입부 등)는 중앙행정기관 화이트리스트로
     정규화해 검증된 기관만 AGENCY 노드와 연결한다.

외부 패키지 의존성 없이 Python 3.11+ 표준 라이브러리와 SQLite FTS5만 사용한다.
서호성 개인 실험 도구 · 행정안전부 공식 서비스 아님.

실행:
  python3 -m governance.press_ingest ingest --press-dir <dir> --out-jsonl press.jsonl [--out-db press.db]
  python3 -m governance.press_ingest build-db --press-dir <dir> --out-db press.db
  python3 -m governance.press_ingest search "<질의>" --db press.db [--k 5] [--agency 교육부]
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import re
import sqlite3
import sys
import unicodedata
from pathlib import Path
from urllib.parse import quote as _url_quote
from typing import Any, Iterator

try:
    from . import DISCLAIMER, citation_guard as cg
except ImportError:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import citation_guard as cg  # type: ignore[no-redef]
    DISCLAIMER = "서호성 개인 실험 도구 · 행정안전부 공식 서비스 아님"

SOURCE_ROLE = cg.SOURCE_ROLE_CONTEXT_ONLY  # "context_only"
NON_BINDING = True
PRESS_NOTICE = "비구속 보충 컨텍스트(보도자료) 전용 — 법령 원문·소관부처 공식 회신을 대체하거나 구속력 있는 근거로 인용할 수 없음"

STUB_MAX_CHARS = 350
STUB_MIN_NON_STUB_CHARS = 40
STUB_PHRASES: tuple[str, ...] = (
    "자세한 내용은 첨부",
    "자세한 사항은 첨부",
    "첨부파일을 참고",
    "첨부 파일을 참고",
    "첨부자료를 참고",
    "첨부 자료를 참고",
    "첨부를 참고",
    "붙임을 참고",
    "붙임 자료를 참고",
    "별첨을 참고",
    "보도자료 원문은 첨부",
)

# 공식 중앙행정기관·헌법기관·주요 위원회 화이트리스트(정부조직법 현행 + 2020~2026 개편 이전 명칭 포함)
CANONICAL_AGENCIES: frozenset[str] = frozenset({
    # 부
    "기획재정부",
    "재정경제부",
    "교육부",
    "과학기술정보통신부",
    "외교부",
    "통일부",
    "법무부",
    "국방부",
    "행정안전부",
    "국가보훈부",
    "문화체육관광부",
    "농림축산식품부",
    "산업통상자원부",
    "산업통상부",
    "보건복지부",
    "환경부",
    "기후에너지환경부",
    "고용노동부",
    "여성가족부",
    "성평등가족부",
    "국토교통부",
    "해양수산부",
    "중소벤처기업부",
    # 처·실
    "국무조정실",
    "국무총리비서실",
    "인사혁신처",
    "법제처",
    "식품의약품안전처",
    "국가보훈처",
    "기획예산처",
    "국가데이터처",
    "지식재산처",
    # 청
    "국세청",
    "관세청",
    "조달청",
    "통계청",
    "병무청",
    "방위사업청",
    "경찰청",
    "소방청",
    "문화재청",
    "국가유산청",
    "농촌진흥청",
    "산림청",
    "특허청",
    "기상청",
    "행정중심복합도시건설청",
    "새만금개발청",
    "해양경찰청",
    "질병관리청",
    "재외동포청",
    "우주항공청",
    # 위원회·헌법기관·독립기관
    "공정거래위원회",
    "금융위원회",
    "국민권익위원회",
    "개인정보보호위원회",
    "방송통신위원회",
    "방송미디어통신위원회",
    "원자력안전위원회",
    "국가인권위원회",
    "감사원",
    "저출산고령사회위원회",
    "경제사회노동위원회",
    "경제사회발전노사정위원회",
    "탄소중립녹색성장위원회",
    "국민통합위원회",
    "중앙선거관리위원회",
    "대법원",
    "헌법재판소",
    # 주요 소속·산하 공식 보도 주체(gov-press-md 상위 검증 기관)
    "통상교섭본부",
    "무역위원회",
    "국가기술표준원",
    "국립환경과학원",
    "국립생태원",
    "화학물질안전원",
})

# 흔한 약칭·복합 표기 정규화 사전
AGENCY_ALIASES: dict[str, str] = {
    "기재부": "기획재정부",
    "과기정통부": "과학기술정보통신부",
    "과기부": "과학기술정보통신부",
    "행안부": "행정안전부",
    "문체부": "문화체육관광부",
    "농식품부": "농림축산식품부",
    "농림부": "농림축산식품부",
    "산자부": "산업통상자원부",
    "산업부": "산업통상자원부",
    "복지부": "보건복지부",
    "고용부": "고용노동부",
    "노동부": "고용노동부",
    "여가부": "여성가족부",
    "국토부": "국토교통부",
    "해수부": "해양수산부",
    "중기부": "중소벤처기업부",
    "보훈부": "국가보훈부",
    "보훈처": "국가보훈처",
    "국조실": "국무조정실",
    "인사처": "인사혁신처",
    "식약처": "식품의약품안전처",
    "공정위": "공정거래위원회",
    "금융위": "금융위원회",
    "권익위": "국민권익위원회",
    "개보위": "개인정보보호위원회",
    "방통위": "방송통신위원회",
    "원안위": "원자력안전위원회",
    "인권위": "국가인권위원회",
    "방사청": "방위사업청",
    "농진청": "농촌진흥청",
    "행복청": "행정중심복합도시건설청",
    "새만금청": "새만금개발청",
    "해경청": "해양경찰청",
    "해경": "해양경찰청",
    "질병청": "질병관리청",
    "동포청": "재외동포청",
    "우주청": "우주항공청",
    "선관위": "중앙선거관리위원회",
    "저출산위": "저출산고령사회위원회",
    "경사노위": "경제사회노동위원회",
    "탄녹위": "탄소중립녹색성장위원회",
}

_WS_RE = re.compile(r"\s+")
_DOT_RE = re.compile(r"[ㆍ·∙•‧․]")
_AGENCY_SPLIT_RE = re.compile(r"[·ㆍ∙•‧․,/+&]+")
_PATH_DATE_RE = re.compile(r"(?:^|[\\/])(\d{4}-\d{2}-\d{2})(?:[\\/]|$)")
_YAML_KV_RE = re.compile(r"^([A-Za-z0-9_.-]+)\s*:\s*(.*)$")
_META_BULLET_RE = re.compile(r"^-\s*(?:부처|배포일|NewsItemId|원문|첨부)\s*:")
_CROSS_LAW_CITE_RE = re.compile(r"「([^」]{2,60})」\s*(제\d+조(?:의\d+)?)?")
_STATUTE_SUFFIX_RE = re.compile(r"(?:법|법률|시행령|시행규칙|조례|규칙|규정|기준|특례법|기본법|특별법)$")
_ANNOUNCE_CUE_RE = re.compile(
    r"(?:시행|개정|입법예고|행정예고|공포|발표|확대|신설|추진|개시|모집|접수\s*시작|지원\s*시작|신청\s*접수|도입)"
)
_WORD_RE = re.compile(r"[가-힣\u4e00-\u9fffA-Za-z0-9]+")
_HANGUL_3PLUS_RE = re.compile(r"^[가-힣]{3,}$")
_PRESS_FOOTER_H2_RE = re.compile(r"^##\s*(?:출처|첨부|붙임|참고\s*자료|담당\s*부서)(?:\s|$|:)")
_RIGHT_ATTACHED_OK_RE = re.compile(
    r"^(?:은|는|이|가|을|를|의|에|으로|로|과|와|및|등|도|만|부터|까지|상|중|개정|제정|폐지|위반|준수|적용|제\d)"
)
_PRESS_STOP = frozenset({
    "어디", "누가", "누구", "무엇", "언제", "어떻", "얼마", "하나", "인가요", "있나", "되나",
    "관한", "대한", "경우", "때는", "합니다", "한다", "해야", "하여야", "있습니다", "있다", "없다",
    "따라", "따른", "위해", "위한", "통해", "대해", "관련", "사항", "내용", "기준", "방법",
    "밝혔다", "전했다", "설명했다", "예정이다", "계획이다", "보도자료",
})
_SKIP_DIRS = frozenset({".git", "docs", "scripts", "__pycache__", "node_modules"})


def _norm_key(text: str | None) -> str:
    s = unicodedata.normalize("NFC", text or "")
    s = _DOT_RE.sub("·", s)
    return _WS_RE.sub("", s).lower()


def _clean_text(text: str | None, max_len: int = 240) -> str:
    s = _WS_RE.sub(" ", (text or "").strip())
    if len(s) <= max_len:
        return s
    return s[: max_len - 1].rstrip() + "…"


def _press_fts_tokenize(text: str) -> str:
    """SQLite FTS5 unicode61용 한국어 토큰화 문자열(어절 + 2음절보호 어간 + 한글 3자 이상 2-gram)."""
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


def _sanitize_http_url(url: Any) -> str:
    s = str(url or "").strip()
    if s.startswith(("http://", "https://")):
        return s
    return ""


_PARTICLE_GRAMS = frozenset({
    "으로", "에게", "에서", "부터", "까지", "이며", "이고", "이나",
    "에는", "에도", "에만", "에서는", "으로의",
})


def _press_fts_query(query: str) -> str:
    """질의를 SQLite FTS5 MATCH 표현식으로 안전하게 변환한다(대괄호 증발 방지·숫자 2-gram 억제·2단계 예산)."""
    raw_words = _WORD_RE.findall(query or "")
    primary_terms: list[str] = []
    gram_terms: list[str] = []
    seen: set[str] = set()

    for w in raw_words:
        wl = w.lower()
        stem = cg.strip_particle(wl)
        base = stem if len(stem) >= 2 else wl
        for c in (wl, stem):
            if c and len(c) >= 2 and c not in seen and c not in _PRESS_STOP:
                seen.add(c)
                primary_terms.append(f'"{c.replace(chr(34), "")}"')
        if _HANGUL_3PLUS_RE.match(base) and base not in _PRESS_STOP:
            for i in range(len(base) - 1):
                g2 = base[i:i + 2]
                if g2 not in _PARTICLE_GRAMS and g2 not in _PRESS_STOP and g2 not in seen:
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


def normalize_agencies(raw_ministry: str | None) -> list[str]:
    """보도자료 raw ministry 문자열을 공식 중앙행정기관 화이트리스트 기준으로 정규화한다.

    - 복합 부처('환경부·국토부', '보건복지부, 교육부')를 분리해 각 공식 기관으로 매핑한다.
    - '가상현실', '가입부', '회의실', '미분류', '아동·청' 등 오파싱 롱테일 라벨은 빈 목록([])을 반환해 차단한다.
    """
    raw = unicodedata.normalize("NFC", (raw_ministry or "").strip())
    if not raw:
        return []
    # 괄호 부연('산림청(국립산림과학원)') 제거 후 확인
    stripped_paren = re.sub(r"\([^)]*\)", "", raw).strip()
    exact_cand = AGENCY_ALIASES.get(stripped_paren, stripped_paren)
    if exact_cand in CANONICAL_AGENCIES:
        return [exact_cand]

    parts = [p.strip() for p in _AGENCY_SPLIT_RE.split(stripped_paren) if p.strip()]
    out: list[str] = []
    seen: set[str] = set()
    for part in parts:
        cand = AGENCY_ALIASES.get(part, part)
        if cand in CANONICAL_AGENCIES and cand not in seen:
            seen.add(cand)
            out.append(cand)
    return out


def detect_stub(body: str, attachment_count: int = 0) -> bool:
    """첨부 의존 요약 스텁 여부 판별(본문 < 350자 + 첨부 안내 문구, 또는 < 40자)."""
    cleaned = _WS_RE.sub(" ", (body or "").strip())
    if len(cleaned) < STUB_MIN_NON_STUB_CHARS:
        return True
    if len(cleaned) < STUB_MAX_CHARS:
        if any(phrase in cleaned for phrase in STUB_PHRASES):
            return True
        if attachment_count > 0 and len(cleaned) < 120 and ("첨부" in cleaned or "붙임" in cleaned):
            return True
    return False


def _unquote_yaml_value(raw_val: str) -> Any:
    s = raw_val.strip()
    if not s:
        return ""
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        inner = s[1:-1]
        return inner.replace('\\"', '"').replace("\\\\", "\\")
    if len(s) >= 2 and s[0] == "'" and s[-1] == "'":
        return s[1:-1].replace("''", "'")
    if re.fullmatch(r"-?\d+", s):
        return int(s)
    if s.lower() == "true":
        return True
    if s.lower() == "false":
        return False
    return s


def _parse_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """외부 PyYAML 의존 없이 단순 키-값 YAML frontmatter(--- ... ---)를 파싱한다."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, text
    end_idx = None
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            end_idx = i
            break
    if end_idx is None:
        return {}, text

    fm: dict[str, Any] = {}
    for line in lines[1:end_idx]:
        m = _YAML_KV_RE.match(line.strip())
        if m:
            fm[m.group(1)] = _unquote_yaml_value(m.group(2))
    rest = "\n".join(lines[end_idx + 1:])
    return fm, rest


def _extract_press_body(markdown_after_fm: str) -> str:
    """gov-press-md 본문(## 본문 ~ ## 출처/## 첨부)을 추출하며 본문 내 H2 소제목(## 1. 배경 등)은 보존한다(P2-1)."""
    lines = markdown_after_fm.splitlines()
    body_start = None
    body_end = len(lines)
    for i, line in enumerate(lines):
        s = line.strip()
        if s == "## 본문":
            body_start = i + 1
            continue
        if body_start is not None and _PRESS_FOOTER_H2_RE.match(s):
            body_end = i
            break

    if body_start is not None:
        return "\n".join(lines[body_start:body_end]).strip()

    # ## 본문 헤더가 없는 변형 MD 폴백: 상단 # 제목과 메타 불릿, 하단 ## 출처/첨부 제거
    filtered: list[str] = []
    for line in lines:
        s = line.strip()
        if _PRESS_FOOTER_H2_RE.match(s):
            break
        if s.startswith("# ") and not filtered:
            continue
        if not filtered and _META_BULLET_RE.match(s):
            continue
        filtered.append(line)
    return "\n".join(filtered).strip()


def _split_paragraphs(body: str) -> list[tuple[str, str]]:
    """본문을 문단 단위 (para:<해시6자>, text) 목록으로 분할한다."""
    paras = [p.strip() for p in re.split(r"\n\s*\n+", body or "") if p.strip()]
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for p in paras:
        h6 = hashlib.sha256(cg.qnorm(p).encode("utf-8")).hexdigest()[:6]
        loc = f"para:{h6}"
        suffix = 2
        while loc in seen:
            loc = f"para:{h6}_{suffix}"
            suffix += 1
        seen.add(loc)
        out.append((loc, p))
    return out


def parse_press_markdown(
    text: str,
    *,
    relpath: str = "",
    split_paragraphs: bool = False,
) -> list[dict[str, Any]]:
    """보도자료 MD 문자열 1건을 비구속 PRESS 레코드(1건 또는 문단 분할 복수 건)로 파싱한다.

    news_item_id가 없으면 빈 목록을 반환한다.
    모든 반환 레코드는 반드시 source_role='context_only', non_binding=True로 고정된다.
    """
    fm, rest = _parse_frontmatter(text or "")
    nid = str(fm.get("news_item_id") or "").strip()
    if not nid:
        return []

    title = unicodedata.normalize("NFC", str(fm.get("title") or "").strip())
    raw_ministry = unicodedata.normalize("NFC", str(fm.get("ministry") or "").strip())
    agencies = normalize_agencies(raw_ministry)
    norm_agency = agencies[0] if agencies else ""

    approve_date = str(fm.get("approve_date") or "").strip()
    pub_date = cg.fmt_date(approve_date)
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", pub_date):
        m_path = _PATH_DATE_RE.search(relpath or "")
        if m_path:
            pub_date = m_path.group(1)

    raw_att = fm.get("attachment_count", 0)
    try:
        attachment_count = int(raw_att)
    except (TypeError, ValueError):
        attachment_count = 0

    body = _extract_press_body(rest)
    is_stub = detect_stub(body, attachment_count=attachment_count)
    original_url = _sanitize_http_url(fm.get("original_url"))
    grouping_code = str(fm.get("grouping_code") or "").strip()
    source = str(fm.get("source") or "gov-press-md").strip()

    agency_for_hk = norm_agency or raw_ministry or "미분류"
    title_slug = cg.slug(title)[:48] or nid
    base_human_key = f"{agency_for_hk}/{pub_date or 'unknown'}/{title_slug}"

    units: list[tuple[str, str]]
    if split_paragraphs and body and not is_stub:
        units = _split_paragraphs(body) or [("body", body)]
    elif body:
        units = [("body", body)]
    else:
        units = [("meta", title)]

    records: list[dict[str, Any]] = []
    for loc, utext in units:
        uk = cg.make_unit_key("PRESS", nid, loc=loc)
        hk = base_human_key if loc in ("body", "meta") else f"{base_human_key}/{loc}"
        records.append({
            "unit_key": uk,
            "doc_key": f"PRESS:{nid}",
            "human_key": hk,
            "src_type": "PRESS",
            "kind": "press_release",
            "doc_id": nid,
            "news_item_id": nid,
            "loc": loc,
            "source_role": SOURCE_ROLE,
            "non_binding": NON_BINDING,
            "title": title,
            "pub_date": pub_date,
            "approve_date": approve_date,
            "raw_ministry": raw_ministry,
            "norm_agency": norm_agency,
            "agencies": list(agencies),
            "grouping_code": grouping_code,
            "original_url": original_url,
            "attachment_count": attachment_count,
            "source": source,
            "is_stub": is_stub,
            "sha": cg.sha(utext or title),
            "body": utext,
            "source_relpath": relpath,
        })
    return records


def _iter_md_files(press_dir: Path) -> Iterator[Path]:
    """gov-press-md 루트(data/ 하위 포함) 또는 임의 디렉토리의 보도자료 MD를 결정론적으로 순회.

    심볼릭 링크를 통한 루트 디렉토리 외부 이탈을 차단한다.
    """
    root_resolved = press_dir.resolve()
    scan_root = (press_dir / "data") if (press_dir / "data").is_dir() else press_dir
    for p in sorted(scan_root.rglob("*.md")):
        if p.name.lower() == "readme.md":
            continue
        try:
            if not p.resolve().is_relative_to(root_resolved):
                continue
        except OSError:
            continue
        rel_parts = p.relative_to(press_dir).parts
        if any(part in _SKIP_DIRS for part in rel_parts[:-1]):
            continue
        yield p


def iter_press_dir(
    press_dir: str | Path,
    *,
    limit: int | None = None,
    skip_stubs: bool = False,
    since_date: str | None = None,
    until_date: str | None = None,
    split_paragraphs: bool = False,
) -> Iterator[dict[str, Any]]:
    """gov-press-md 디렉토리에서 보도자료 레코드를 스트리밍 파싱한다(news_item_id/unit_key 중복 제거)."""
    root = Path(press_dir)
    if not root.exists():
        return
    seen_keys: set[str] = set()
    emitted = 0
    for md_path in _iter_md_files(root):
        relpath = md_path.relative_to(root).as_posix()
        try:
            raw_text = md_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        recs = parse_press_markdown(raw_text, relpath=relpath, split_paragraphs=split_paragraphs)
        for rec in recs:
            if skip_stubs and rec["is_stub"]:
                continue
            pd = rec.get("pub_date") or ""
            if since_date and pd and pd < since_date:
                continue
            if until_date and pd and pd > until_date:
                continue
            uk = rec["unit_key"]
            if uk in seen_keys:
                continue
            seen_keys.add(uk)
            yield rec
            emitted += 1
            if limit is not None and emitted >= limit:
                return


def load_press_dir(
    press_dir: str | Path,
    *,
    limit: int | None = None,
    skip_stubs: bool = False,
    since_date: str | None = None,
    until_date: str | None = None,
    split_paragraphs: bool = False,
) -> list[dict[str, Any]]:
    """gov-press-md 디렉토리의 보도자료 레코드를 목록으로 적재한다."""
    return list(
        iter_press_dir(
            press_dir,
            limit=limit,
            skip_stubs=skip_stubs,
            since_date=since_date,
            until_date=until_date,
            split_paragraphs=split_paragraphs,
        )
    )


def normalize_press_record(raw: dict[str, Any]) -> dict[str, Any] | None:
    """외부 JSONL/dict 레코드를 표준 비구속 PRESS 레코드로 정규화한다(강제 context_only/non_binding=True)."""
    nid = str(raw.get("news_item_id") or raw.get("doc_id") or "").strip()
    uk = str(raw.get("unit_key") or "").strip()
    if not nid and uk.upper().startswith("PRESS:"):
        nid = uk.split(":", 1)[1].split("/", 1)[0].strip()
    if not nid:
        return None

    loc = str(raw.get("loc") or "").strip()
    if not loc and "/" in uk:
        loc = uk.split("/", 1)[1].strip()
    body = str(raw.get("body") or raw.get("text") or "").strip()
    if not loc:
        loc = "body" if body else "meta"

    uk_canon = cg.make_unit_key("PRESS", nid, loc=loc)
    raw_ministry = unicodedata.normalize("NFC", str(raw.get("raw_ministry") or raw.get("ministry") or "").strip())
    agencies_in = raw.get("agencies")
    if isinstance(agencies_in, list) and agencies_in:
        agencies = [a for a in (AGENCY_ALIASES.get(str(x).strip(), str(x).strip()) for x in agencies_in) if a in CANONICAL_AGENCIES]
    else:
        agencies = normalize_agencies(raw_ministry or str(raw.get("norm_agency") or ""))
    norm_agency = agencies[0] if agencies else ""

    title = unicodedata.normalize("NFC", str(raw.get("title") or "").strip())
    pub_date = cg.fmt_date(raw.get("pub_date") or raw.get("approve_date") or raw.get("effective"))
    raw_att = raw.get("attachment_count", 0)
    try:
        attachment_count = int(raw_att)
    except (TypeError, ValueError):
        attachment_count = 0
    is_stub = bool(raw["is_stub"]) if "is_stub" in raw else detect_stub(body, attachment_count=attachment_count)
    agency_for_hk = norm_agency or raw_ministry or "미분류"
    human_key = str(raw.get("human_key") or f"{agency_for_hk}/{pub_date or 'unknown'}/{cg.slug(title)[:48] or nid}")

    return {
        "unit_key": uk_canon,
        "doc_key": f"PRESS:{nid}",
        "human_key": human_key,
        "src_type": "PRESS",
        "kind": "press_release",
        "doc_id": nid,
        "news_item_id": nid,
        "loc": loc,
        "source_role": SOURCE_ROLE,
        "non_binding": NON_BINDING,
        "title": title,
        "pub_date": pub_date,
        "approve_date": str(raw.get("approve_date") or ""),
        "raw_ministry": raw_ministry,
        "norm_agency": norm_agency,
        "agencies": agencies,
        "grouping_code": str(raw.get("grouping_code") or ""),
        "original_url": _sanitize_http_url(raw.get("original_url") or raw.get("url")),
        "attachment_count": attachment_count,
        "source": str(raw.get("source") or "gov-press-md"),
        "is_stub": is_stub,
        "sha": str(raw.get("sha") or cg.sha(body or title)),
        "body": body,
        "source_relpath": str(raw.get("source_relpath") or ""),
        "matched_targets": list(raw.get("matched_targets") or []),
    }


def load_press_jsonl(path: str | Path) -> list[dict[str, Any]]:
    """press.jsonl 또는 press.jsonl.gz 파일을 스트리밍으로 읽어 정규화된 비구속 PRESS 목록으로 반환한다."""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for r in cg.iter_jsonl(path):
        rec = normalize_press_record(r)
        if rec and rec["unit_key"] not in seen:
            seen.add(rec["unit_key"])
            out.append(rec)
    return out


def load_press_source(
    *,
    press_dir: str | Path | None = None,
    press_jsonl: str | Path | None = None,
    limit: int | None = None,
    skip_stubs: bool = False,
) -> list[dict[str, Any]]:
    """press_jsonl 및/또는 press_dir에서 중복 없이 비구속 PRESS 레코드를 로드한다."""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    if press_jsonl:
        for rec in load_press_jsonl(press_jsonl):
            if skip_stubs and rec["is_stub"]:
                continue
            if rec["unit_key"] not in seen:
                seen.add(rec["unit_key"])
                out.append(rec)
                if limit is not None and len(out) >= limit:
                    return out
    if press_dir:
        rem = (limit - len(out)) if limit is not None else None
        if rem is None or rem > 0:
            for rec in iter_press_dir(press_dir, limit=rem, skip_stubs=skip_stubs):
                if rec["unit_key"] not in seen:
                    seen.add(rec["unit_key"])
                    out.append(rec)
    return out


# --- 선택적 투영(Selective Projection) 대상 매칭 -----------------------------

def classify_press_relation(title: str, body: str = "") -> str:
    """보도자료 제목·본문 성격을 ANNOUNCES(시행·개정·발표·모집) 또는 EXPLAINS(해설·배경)로 분류한다."""
    if _ANNOUNCE_CUE_RE.search(title or ""):
        return "ANNOUNCES"
    head = (body or "")[:200]
    if _ANNOUNCE_CUE_RE.search(head) and ("시행" in head or "개정" in head or "발표" in head):
        return "ANNOUNCES"
    return "EXPLAINS"


class PressTargetMatcher:
    """수만 건 보도자료 선택적 투영을 위한 사전 구축 문자 트라이(1회 구축 → 보도자료당 O(|본문|) 1회 스캔)."""

    def __init__(
        self,
        doc_by_norm_name: dict[str, str],
        service_by_norm_name: dict[str, str],
        article_keys: set[str] | None = None,
        min_name_len: int = 3,
    ) -> None:
        self.doc_by_norm_name = doc_by_norm_name
        self.service_by_norm_name = service_by_norm_name
        self.article_keys = article_keys or set()
        self.min_name_len = min_name_len
        self._trie: dict[str, Any] = {}
        self._max_depth: int = 0

        entries: list[tuple[int, int, str, str, str]] = []
        for norm_name, doc_id in doc_by_norm_name.items():
            if len(norm_name) >= min_name_len and not doc_id.startswith("PRESS:"):
                entries.append((0, -len(norm_name), norm_name, doc_id, "law_name"))
        for norm_svc, svc_id in service_by_norm_name.items():
            if len(norm_svc) >= min_name_len and not svc_id.startswith("PRESS:"):
                entries.append((1, -len(norm_svc), norm_svc, svc_id, "service_name"))

        # 결정론적 우선순위(law_name → service_name, 긴 이름 우선, 사전순)
        entries.sort()
        for rank_idx, (_phase, _neg_len, key, target_id, match_kind) in enumerate(entries):
            node = self._trie
            for ch in key:
                nxt = node.get(ch)
                if nxt is None:
                    nxt = {}
                    node[ch] = nxt
                node = nxt
            term = node.get("")
            if term is None:
                term = []
                node[""] = term
            term.append((rank_idx, target_id, match_kind, key))
            if len(key) > self._max_depth:
                self._max_depth = len(key)

    @staticmethod
    def _norm_with_word_starts(text: str) -> tuple[str, list[bool]]:
        """공백·구두점 정규화 문자열과 각 정규화 문자 위치의 좌측 단어 경계(is_word_start) 배열을 함께 생성한다."""
        s = unicodedata.normalize("NFC", text or "")
        s = _DOT_RE.sub("·", s).lower()
        chars: list[str] = []
        starts: list[bool] = []
        boundary = True
        for ch in s:
            if ch.isspace():
                boundary = True
                continue
            is_alnum = ("가" <= ch <= "힣") or ("\u4e00" <= ch <= "\u9fff") or ch.isalnum()
            chars.append(ch)
            starts.append(boundary or not is_alnum)
            boundary = not is_alnum
        return "".join(chars), starts

    @staticmethod
    def _right_boundary_ok(matched_key: str, norm_text: str, end_pos: int, starts: list[bool]) -> bool:
        n_len = len(norm_text)
        if end_pos >= n_len:
            return True
        tail = norm_text[end_pos:]
        # '식품위생법 시행령'에서 상위 '식품위생법' 중복 오매칭 차단
        if not matched_key.endswith(("시행령", "시행규칙")) and tail.startswith(("시행령", "시행규칙")):
            return False
        if starts[end_pos]:
            return True
        return _RIGHT_ATTACHED_OK_RE.match(tail) is not None

    def match(self, record: dict[str, Any]) -> list[dict[str, str]]:
        title = str(record.get("title") or "")
        body = str(record.get("body") or "")
        combined = f"{title}\n{body}"
        norm_combined, word_starts = self._norm_with_word_starts(combined)
        if not norm_combined:
            return []

        rel = classify_press_relation(title, body)
        matches: list[dict[str, str]] = []
        seen_targets: set[str] = set()

        def _add(target_id: str, match_kind: str) -> None:
            if target_id and target_id not in seen_targets:
                seen_targets.add(target_id)
                matches.append({"target_id": target_id, "rel": rel, "match_kind": match_kind})

        # 1) 꺾쇠 인용 「법령명」 제N조 — 가장 정밀한 매칭
        for cited_law, cited_art in _CROSS_LAW_CITE_RE.findall(combined):
            cited_clean = _WS_RE.sub(" ", cited_law).strip()
            if not _STATUTE_SUFFIX_RE.search(cited_clean):
                continue
            target_doc = self.doc_by_norm_name.get(_norm_key(cited_clean))
            if not target_doc or target_doc.startswith("PRESS:"):
                continue
            if cited_art and f"{target_doc}/{cited_art}" in self.article_keys:
                _add(f"{target_doc}/{cited_art}", "cite_bracket_article")
            else:
                _add(target_doc, "cite_bracket_law")

        # 2) 사전 구축 트라이 스캔(좌측 단어 경계 + 최장 일치 + 시행령/시행규칙 접미사 보호, P2-1)
        if self._trie:
            trie_hits: dict[int, tuple[str, str]] = {}
            n_len = len(norm_combined)
            root = self._trie
            start_idx = 0
            while start_idx < n_len:
                if not word_starts[start_idx]:
                    start_idx += 1
                    continue
                ch0 = norm_combined[start_idx]
                node = root.get(ch0)
                if node is None:
                    start_idx += 1
                    continue
                best_terms = None
                best_end = -1
                term0 = node.get("")
                if term0 is not None:
                    valid0 = [
                        t for t in term0
                        if self._right_boundary_ok(t[3], norm_combined, start_idx + 1, word_starts)
                    ]
                    if valid0:
                        best_terms = valid0
                        best_end = start_idx + 1
                end_idx = min(n_len, start_idx + self._max_depth)
                for j in range(start_idx + 1, end_idx):
                    node = node.get(norm_combined[j])
                    if node is None:
                        break
                    term = node.get("")
                    if term is not None:
                        valid = [
                            t for t in term
                            if self._right_boundary_ok(t[3], norm_combined, j + 1, word_starts)
                        ]
                        if valid:
                            best_terms = valid
                            best_end = j + 1
                if best_terms is not None and best_end > start_idx:
                    for rank_idx, tid, mkind, _key in best_terms:
                        trie_hits.setdefault(rank_idx, (tid, mkind))
                    start_idx = best_end
                else:
                    start_idx += 1
            for rank_idx in sorted(trie_hits):
                tid, mkind = trie_hits[rank_idx]
                _add(tid, mkind)

        return matches


def match_press_targets(
    record: dict[str, Any],
    *,
    doc_by_norm_name: dict[str, str],
    service_by_norm_name: dict[str, str],
    article_keys: set[str] | None = None,
    min_name_len: int = 3,
    matcher: PressTargetMatcher | None = None,
) -> list[dict[str, str]]:
    """보도자료 1건이 기존 규범 그래프 노드(LAW/ORDIN/ADMRUL/G24)와 매칭되는 대상 목록을 찾는다."""
    m = matcher or PressTargetMatcher(
        doc_by_norm_name=doc_by_norm_name,
        service_by_norm_name=service_by_norm_name,
        article_keys=article_keys,
        min_name_len=min_name_len,
    )
    return m.match(record)


# --- SQLite 전용 context_only FTS5 + press_targets 테이블 저장·조회 ------------

def init_press_sqlite(conn: sqlite3.Connection) -> None:
    """비구속 보도자료 전용 테이블(press_docs, press_fts, press_targets)을 초기화한다.

    CHECK 제약으로 source_role='context_only' 및 non_binding=1을 DB 레벨에서 강제한다.
    """
    conn.executescript("""
        DROP TABLE IF EXISTS press_targets;
        DROP TABLE IF EXISTS press_fts;
        DROP TABLE IF EXISTS press_docs;
        CREATE TABLE press_docs (
            rowid          INTEGER PRIMARY KEY AUTOINCREMENT,
            unit_key       TEXT UNIQUE NOT NULL,
            doc_key        TEXT NOT NULL,
            news_item_id   TEXT NOT NULL,
            loc            TEXT NOT NULL,
            human_key      TEXT NOT NULL DEFAULT '',
            title          TEXT NOT NULL DEFAULT '',
            pub_date       TEXT NOT NULL DEFAULT '',
            raw_ministry   TEXT NOT NULL DEFAULT '',
            norm_agency    TEXT NOT NULL DEFAULT '',
            agencies_json  TEXT NOT NULL DEFAULT '[]',
            original_url   TEXT NOT NULL DEFAULT '',
            is_stub        INTEGER NOT NULL DEFAULT 0,
            source_role    TEXT NOT NULL DEFAULT 'context_only' CHECK (source_role = 'context_only'),
            non_binding    INTEGER NOT NULL DEFAULT 1 CHECK (non_binding = 1),
            sha            TEXT NOT NULL DEFAULT '',
            body           TEXT NOT NULL DEFAULT '',
            matched_json   TEXT NOT NULL DEFAULT '[]'
        );
        CREATE INDEX idx_press_docs_news_id ON press_docs(news_item_id);
        CREATE INDEX idx_press_docs_agency ON press_docs(norm_agency);
        CREATE INDEX idx_press_docs_date ON press_docs(pub_date);
        CREATE INDEX idx_press_docs_stub ON press_docs(is_stub);
        CREATE TABLE press_targets (
            unit_key   TEXT NOT NULL,
            target_key TEXT NOT NULL,
            doc_prefix TEXT NOT NULL,
            PRIMARY KEY (unit_key, target_key)
        );
        CREATE INDEX idx_press_targets_target ON press_targets(target_key);
        CREATE INDEX idx_press_targets_prefix ON press_targets(doc_prefix);
        CREATE VIRTUAL TABLE press_fts USING fts5(tokens, tokenize='unicode61');
    """)
    conn.commit()


def save_press_sqlite(
    conn: sqlite3.Connection,
    records: list[dict[str, Any]],
    *,
    matched_by_unit: dict[str, list[str]] | None = None,
) -> int:
    """보도자료 레코드 목록을 SQLite press_docs + press_fts + press_targets 전용 테이블에 적재한다."""
    init_press_sqlite(conn)
    if not records:
        return 0
    matched_map = matched_by_unit or {}
    cur = conn.cursor()
    for raw in records:
        rec = normalize_press_record(raw)
        if rec is None:
            continue
        uk = rec["unit_key"]
        # P1-3 ①: 중복 unit_key 교체 시 기존 rowid의 press_fts 고아 행과 press_targets 매핑을 선삭제
        old = cur.execute("SELECT rowid FROM press_docs WHERE unit_key = ?", (uk,)).fetchone()
        if old is not None:
            cur.execute("DELETE FROM press_fts WHERE rowid = ?", (old[0],))
            cur.execute("DELETE FROM press_targets WHERE unit_key = ?", (uk,))

        targets = matched_map.get(uk)
        if targets is None:
            targets = list(rec.get("matched_targets") or [])
        dedup_targets = list(dict.fromkeys(str(t).strip() for t in targets if str(t).strip()))

        cur.execute(
            """INSERT OR REPLACE INTO press_docs
               (unit_key, doc_key, news_item_id, loc, human_key, title, pub_date,
                raw_ministry, norm_agency, agencies_json, original_url, is_stub,
                source_role, non_binding, sha, body, matched_json)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'context_only', 1, ?, ?, ?)""",
            (
                uk,
                rec["doc_key"],
                rec["news_item_id"],
                rec["loc"],
                rec["human_key"],
                rec["title"],
                rec["pub_date"],
                rec["raw_ministry"],
                rec["norm_agency"],
                json.dumps(rec["agencies"], ensure_ascii=False),
                rec["original_url"],
                1 if rec["is_stub"] else 0,
                rec["sha"],
                rec["body"],
                json.dumps(dedup_targets, ensure_ascii=False),
            ),
        )
        rid = cur.lastrowid
        fts_text = " ".join(filter(None, [
            uk,
            rec["title"],
            rec["norm_agency"],
            rec["raw_ministry"],
            rec["body"],
        ]))
        cur.execute("INSERT INTO press_fts(rowid, tokens) VALUES (?, ?)", (rid, _press_fts_tokenize(fts_text)))
        if dedup_targets:
            cur.executemany(
                "INSERT OR IGNORE INTO press_targets(unit_key, target_key, doc_prefix) VALUES (?, ?, ?)",
                [(uk, t, t.split("/", 1)[0]) for t in dedup_targets],
            )
    conn.commit()
    total_row = conn.execute("SELECT COUNT(*) FROM press_docs").fetchone()
    return int(total_row[0]) if total_row else 0


def _row_to_context_dict(row: tuple[Any, ...], *, full_body: bool = False) -> dict[str, Any]:
    (
        unit_key,
        doc_key,
        news_item_id,
        loc,
        human_key,
        title,
        pub_date,
        raw_ministry,
        norm_agency,
        agencies_json,
        original_url,
        is_stub,
        source_role,
        non_binding,
        sha,
        body,
        matched_json,
    ) = row
    out: dict[str, Any] = {
        "kind": "press_context",
        "unit_key": unit_key,
        "doc_key": doc_key,
        "news_item_id": news_item_id,
        "loc": loc,
        "human_key": human_key,
        "title": title,
        "pub_date": pub_date,
        "norm_agency": norm_agency,
        "raw_ministry": raw_ministry,
        "agencies": json.loads(agencies_json or "[]"),
        "original_url": original_url,
        "is_stub": bool(is_stub),
        "source_role": SOURCE_ROLE,
        "non_binding": True,
        "binding": False,
        "confidence": "INFERRED",
        "matched_targets": json.loads(matched_json or "[]"),
        "sha": sha,
        "snippet": _clean_text(body, max_len=240),
        "notice": PRESS_NOTICE,
    }
    if full_body:
        out["body"] = body
    return out


def _target_exists_clause(tkey: str) -> tuple[str, list[Any]]:
    escaped = tkey.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    prefix = tkey.split("/", 1)[0]
    if "/" not in tkey:
        # 문서 수준 키(예: LAW:001592)는 doc_prefix 일치 또는 정확 일치로 인덱스 즉시 조회
        return (
            "EXISTS (SELECT 1 FROM press_targets pt WHERE pt.unit_key = d.unit_key "
            "AND (pt.target_key = ? OR pt.doc_prefix = ?))",
            [tkey, prefix],
        )
    # 하위 경로 키(예: G24:999000000003/card, LAW:001592/제37조)는 정확 일치·상위 문서 일치·하위 항/호 일치 지원
    ancestors: list[str] = []
    parts = tkey.split("/")
    for i in range(1, len(parts)):
        ancestors.append("/".join(parts[:i]))
    placeholders = ", ".join("?" for _ in [tkey, *ancestors])
    return (
        f"EXISTS (SELECT 1 FROM press_targets pt WHERE pt.unit_key = d.unit_key "
        f"AND (pt.target_key IN ({placeholders}) OR pt.target_key LIKE ? ESCAPE '\\'))",
        [tkey, *ancestors, f"{escaped}/%"],
    )


def search_press_sqlite(
    conn: sqlite3.Connection,
    query: str,
    *,
    k: int = 5,
    include_stubs: bool = False,
    agency: str | None = None,
    target_key: str | None = None,
) -> list[dict[str, Any]]:
    """SQLite press_fts 전용 테이블에서 비구속 보충 컨텍스트(PRESS)만 검색한다."""
    k = max(1, min(int(k), 20))
    match_expr = _press_fts_query(query)
    if not match_expr:
        return []
    # 정밀 우선 2단계(21사이클): 모든 어절을 포함하는 AND 질의로 먼저 좁혀 bm25 전수 정렬 비용을 줄이고,
    # k건을 못 채우면 기존 OR 질의로 넓힌다(대형 보도자료 코퍼스 지연 4초대 → 수백 ms).
    and_expr = _press_fts_and_query(query)
    if and_expr and and_expr != match_expr:
        strict = _search_press_match(conn, and_expr, k=k, include_stubs=include_stubs, agency=agency, target_key=target_key)
        if len(strict) >= k:
            return strict
        seen = {h.get("unit_key") for h in strict}
        loose = _search_press_match(conn, match_expr, k=k, include_stubs=include_stubs, agency=agency, target_key=target_key)
        return (strict + [h for h in loose if h.get("unit_key") not in seen])[:k]
    return _search_press_match(conn, match_expr, k=k, include_stubs=include_stubs, agency=agency, target_key=target_key)


def _press_fts_and_query(query: str) -> str:
    """어절별 (원형 OR 조사 제거형) 묶음을 AND로 결합한 정밀 MATCH 표현식."""
    groups: list[str] = []
    for w in _WORD_RE.findall(query or ""):
        wl = w.lower().replace('"', "")
        stem = cg.strip_particle(wl)
        alts = [c for c in dict.fromkeys((wl, stem)) if c and len(c) >= 2 and c not in _PRESS_STOP]
        if alts:
            groups.append("(" + " OR ".join(f'"{c}"' for c in alts) + ")")
    if len(groups) < 2:
        return ""
    return " AND ".join(groups[:8])


def _search_press_match(
    conn: sqlite3.Connection,
    match_expr: str,
    *,
    k: int,
    include_stubs: bool,
    agency: str | None,
    target_key: str | None,
) -> list[dict[str, Any]]:
    where = ["press_fts MATCH ?", "d.source_role = 'context_only'", "d.non_binding = 1"]
    params: list[Any] = [match_expr]
    if not include_stubs:
        where.append("d.is_stub = 0")
    if agency:
        norm_ag = normalize_agencies(agency)
        ag_val = norm_ag[0] if norm_ag else agency.strip()
        where.append("(d.norm_agency = ? OR d.raw_ministry = ?)")
        params.extend([ag_val, agency.strip()])

    tkey = (target_key or "").strip()
    if tkey:
        clause, t_params = _target_exists_clause(tkey)
        where.append(clause)
        params.extend(t_params)

    sql = f"""
        SELECT d.unit_key, d.doc_key, d.news_item_id, d.loc, d.human_key,
               d.title, d.pub_date, d.raw_ministry, d.norm_agency, d.agencies_json,
               d.original_url, d.is_stub, d.source_role, d.non_binding, d.sha,
               d.body, d.matched_json
        FROM press_fts
        JOIN press_docs d ON d.rowid = press_fts.rowid
        WHERE {' AND '.join(where)}
        ORDER BY bm25(press_fts) ASC, d.pub_date DESC
        LIMIT ?
    """
    params.append(k)
    try:
        rows = conn.execute(sql, params).fetchall()
    except sqlite3.OperationalError:
        return []

    return [_row_to_context_dict(row, full_body=False) for row in rows]


def get_press_sqlite(conn: sqlite3.Connection, key_or_id: str) -> dict[str, Any] | None:
    """PRESS:<news_item_id>/<loc>, PRESS:<news_item_id>, 또는 <news_item_id>로 보도자료 원문을 조회한다."""
    q = (key_or_id or "").strip()
    if not q:
        return None
    try:
        row = conn.execute(
            """SELECT unit_key, doc_key, news_item_id, loc, human_key,
                      title, pub_date, raw_ministry, norm_agency, agencies_json,
                      original_url, is_stub, source_role, non_binding, sha,
                      body, matched_json
               FROM press_docs
               WHERE source_role = 'context_only' AND non_binding = 1
                 AND (unit_key = ? OR doc_key = ? OR news_item_id = ?)
               ORDER BY CASE loc WHEN 'body' THEN 0 WHEN 'meta' THEN 1 ELSE 2 END
               LIMIT 1""",
            (q, q, q),
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    if not row:
        return None
    return _row_to_context_dict(row, full_body=True)


def list_press_by_target_sqlite(
    conn: sqlite3.Connection,
    target_key: str,
    *,
    limit: int = 5,
    include_stubs: bool = False,
) -> list[dict[str, Any]]:
    """특정 규범 키(LAW/ORDIN/ADMRUL/G24)에 선택적 투영으로 연결된 보도자료 컨텍스트를 press_targets 인덱스로 즉시 조회한다."""
    tkey = (target_key or "").strip()
    if not tkey:
        return []
    limit = max(1, min(int(limit), 20))
    clause, t_params = _target_exists_clause(tkey)
    where = ["d.source_role = 'context_only'", "d.non_binding = 1", clause]
    if not include_stubs:
        where.append("d.is_stub = 0")
    try:
        rows = conn.execute(
            f"""SELECT d.unit_key, d.doc_key, d.news_item_id, d.loc, d.human_key,
                       d.title, d.pub_date, d.raw_ministry, d.norm_agency, d.agencies_json,
                       d.original_url, d.is_stub, d.source_role, d.non_binding, d.sha,
                       d.body, d.matched_json
                FROM press_docs d
                WHERE {' AND '.join(where)}
                ORDER BY d.pub_date DESC, d.news_item_id DESC
                LIMIT ?""",
            [*t_params, limit],
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    return [_row_to_context_dict(row, full_body=False) for row in rows]


def press_stats_sqlite(conn: sqlite3.Connection) -> dict[str, int]:
    """press_docs 테이블 통계(전체, 스텁, 매칭 건수)를 반환한다."""
    try:
        row = conn.execute(
            """SELECT COUNT(*),
                      COALESCE(SUM(CASE WHEN is_stub = 1 THEN 1 ELSE 0 END), 0),
                      COALESCE(SUM(CASE WHEN matched_json != '[]' THEN 1 ELSE 0 END), 0)
               FROM press_docs
               WHERE source_role = 'context_only' AND non_binding = 1"""
        ).fetchone()
    except sqlite3.OperationalError:
        return {"total": 0, "stubs": 0, "matched": 0}
    return {"total": int(row[0]), "stubs": int(row[1]), "matched": int(row[2])}


# --- CLI 진입점 ---------------------------------------------------------------

def main() -> None:
    cg.use_utf8_stdio()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_in = sub.add_parser("ingest", help="gov-press-md 디렉토리를 파싱해 JSONL 및/또는 SQLite FTS5에 적재")
    p_in.add_argument("--press-dir", required=True, help="gov-press-md 루트 또는 데이터 디렉토리")
    p_in.add_argument("--out-jsonl", help="출력 JSONL 경로")
    p_in.add_argument("--out-db", help="출력 SQLite DB 경로")
    p_in.add_argument("--limit", type=int, default=None)
    p_in.add_argument("--skip-stubs", action="store_true")
    p_in.add_argument("--since-date", default=None)
    p_in.add_argument("--until-date", default=None)
    p_in.add_argument("--split-paragraphs", action="store_true")

    p_db = sub.add_parser("build-db", help="press-dir 또는 press-jsonl에서 SQLite press_docs/press_fts 생성")
    p_db.add_argument("--press-dir", default=None)
    p_db.add_argument("--press-jsonl", default=None)
    p_db.add_argument("--out-db", required=True)
    p_db.add_argument("--limit", type=int, default=None)
    p_db.add_argument("--skip-stubs", action="store_true")

    p_q = sub.add_parser("search", help="SQLite press_fts 전용 테이블에서 비구속 보충 컨텍스트 검색")
    p_q.add_argument("query")
    p_q.add_argument("--db", required=True)
    p_q.add_argument("--k", type=int, default=5)
    p_q.add_argument("--include-stubs", action="store_true")
    p_q.add_argument("--agency", default=None)
    p_q.add_argument("--target-key", default=None)

    a = ap.parse_args()
    try:
        if a.cmd == "ingest":
            if not Path(a.press_dir).is_dir():
                raise FileNotFoundError(f"보도자료 디렉토리를 찾을 수 없습니다: {a.press_dir}")
            recs = load_press_dir(
                a.press_dir,
                limit=a.limit,
                skip_stubs=a.skip_stubs,
                since_date=a.since_date,
                until_date=a.until_date,
                split_paragraphs=a.split_paragraphs,
            )
            if not recs:
                raise ValueError("적재할 보도자료가 0건이라 기존 출력 파일을 그대로 둡니다.")
            if a.out_jsonl:
                cg.atomic_write_jsonl(a.out_jsonl, recs)
            if a.out_db:
                Path(a.out_db).parent.mkdir(parents=True, exist_ok=True)
                con = sqlite3.connect(a.out_db)
                try:
                    save_press_sqlite(con, recs)
                finally:
                    con.close()
            stubs = sum(1 for r in recs if r["is_stub"])
            norm_ag = sum(1 for r in recs if r["norm_agency"])
            print(json.dumps({
                "ingested": len(recs),
                "stubs": stubs,
                "normalized_agency": norm_ag,
                "source_role": SOURCE_ROLE,
                "non_binding": NON_BINDING,
                "disclaimer": DISCLAIMER,
            }, ensure_ascii=False))
        elif a.cmd == "build-db":
            recs = load_press_source(
                press_dir=a.press_dir,
                press_jsonl=a.press_jsonl,
                limit=a.limit,
                skip_stubs=a.skip_stubs,
            )
            if not recs:
                raise ValueError("적재할 보도자료가 0건이라 기존 DB를 그대로 둡니다.")
            Path(a.out_db).parent.mkdir(parents=True, exist_ok=True)
            con = sqlite3.connect(a.out_db)
            try:
                cnt = save_press_sqlite(con, recs)
                st = press_stats_sqlite(con)
            finally:
                con.close()
            print(json.dumps({"saved": cnt, "stats": st, "disclaimer": DISCLAIMER}, ensure_ascii=False))
        elif a.cmd == "search":
            db_p = Path(a.db).resolve()
            if not db_p.is_file():
                raise FileNotFoundError(f"보도자료 SQLite DB를 찾을 수 없습니다: {a.db}")
            con = sqlite3.connect(f"file:{_url_quote(str(db_p), safe='/')}?mode=ro", uri=True)
            try:
                hits = search_press_sqlite(
                    con,
                    a.query,
                    k=a.k,
                    include_stubs=a.include_stubs,
                    agency=a.agency,
                    target_key=a.target_key,
                )
            finally:
                con.close()
            print(json.dumps({
                "query": a.query,
                "source_role": SOURCE_ROLE,
                "non_binding": NON_BINDING,
                "results": hits,
                "disclaimer": DISCLAIMER,
            }, ensure_ascii=False, indent=2))
    except (FileNotFoundError, ValueError, RuntimeError, sqlite3.Error, OSError) as exc:
        sys.exit(f"오류: {exc}")


if __name__ == "__main__":
    main()
