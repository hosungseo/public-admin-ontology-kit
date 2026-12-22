#!/usr/bin/env python3
"""원문 검색: 법령·조례·행정규칙·기관 내규를 조문 단위로 넣고 색인 검색과 정규식 검색으로 찾는다.

쓰는 순서:
  1) 자료 모으기   기관 내규는 txt·md 폴더로 준비한다. 법령·조례·행정규칙은 fetch로 법제처에서 내려받는다(인증키 필요).
  2) build         모은 자료를 조문으로 나누어 색인 파일 하나를 만든다.
  3) find / grep   낱말로 찾기 / 정규식으로 빠짐없이 찾기. 말을 바꿔 가며 여러 번 쓴다.
  4) read          조문 전문을 읽는다. 답과 인용은 읽은 조문으로만 쓴다.

예:
  python3 -m governance.source_search find "출장 여비 정산"
  python3 -m governance.source_search grep "여비" "정산" --kind 내규
  python3 -m governance.source_search build --folder 우리내규 --org "우리기관" --out data/source/index.db

색인 파일을 만들지 않았으면 함께 든 작은 예시 자료(examples/source_sample)로 동작한다.
표준 라이브러리만 쓰고, 네트워크를 쓰는 명령은 fetch 하나뿐이다.
"""
from __future__ import annotations

import argparse
import json
import math
import multiprocessing
import os
import re
import sqlite3
import sys
import time
import unicodedata
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import Counter
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Iterator

from governance import citation_guard as cg

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB = Path("data/source/index.db")
SAMPLE_DIR = Path("examples/source_sample")
ENV_DB = "ONTOLOGY_SOURCE_DB"
ENV_KEY = "LAW_OC"

SCHEMA_VERSION = "1"
SHARD_FROM = 200_000          # split the word index once a corpus is this large
SHARDS = 6
POOL_FROM = 100_000           # scan with several processes once this many articles must be read
MAX_WORKERS = 4
MAX_N = 200
DEFAULT_N = 20
READ_CHARS = 6000
MAX_READ_IDS = 20
MAX_PATTERNS = 6
MAX_PATTERN_CHARS = 300
SCAN_SECONDS = 60.0
CHUNK_CHARS = 1500

_WORD = re.compile(r"[가-힣]+|[A-Za-z]+|\d+")
_NESTED = re.compile(r"\((?:[^()\\]|\\.)*(?<!\\)[+*](?:[^()\\]|\\.)*\)\s*(?:[+*]|\{\d*,)")


class SourceError(ValueError):
    """User-facing problem with an input, a pattern or the index file."""


def tokens(text: str) -> str:
    """Hangul runs become overlapping two-letter pieces, so 조사 and 띄어쓰기 differences still match."""
    out: list[str] = []
    for w in _WORD.findall(text or ""):
        if "가" <= w[0] <= "힣":
            out += [w[i:i + 2] for i in range(len(w) - 1)] or [w]
        else:
            out.append(w.lower())
    return " ".join(out)


# --- splitting documents into articles ---------------------------------------

_ART = re.compile(
    r"^[ \t#*]*제\s?(\d{1,4})\s?조(?:\s?의\s?(\d{1,3}))?(?P<gap>\s*)(?:[(\[〔（](?P<title>[^)\]〕）\n]{1,80})[)\]〕）])?(?P<rest>[^\n]*)",
    re.M,
)
_CHAPTER = re.compile(r"^[ \t#*]*제\s?\d+\s?[편장절관](?:\s?의\s?\d+)?(?=[\s(:]|$)[^\n]{0,60}$", re.M)
_ADDENDA = re.compile(r"^[ \t#*]*부\s{0,4}칙(?=[\s<(\[〈]|$)[^\n]{0,80}$", re.M)
_ANNEX = re.compile(r"^[ \t#*]*(?:[\[<【〔(]\s*)?(?P<label>(?:별표|별지|서식)\s*(?:제?\s*\d+(?:\s*의\s*\d+)?)?\s*(?:호)?(?:\s*서식)?)\s*(?P<close>[\]>】〕)])?(?P<rest>[^\n]{0,80})$", re.M)
_PARTICLE = re.compile(r"^(?:에|의|를|을|와|과|및|로|은|는|부터|까지|ㆍ|·|,|제)")
_EFFECTIVE = re.compile(r"시행\s*(?:일\s*[:：]?)?\s*(\d{4})[.\-년]\s*(\d{1,2})[.\-월]\s*(\d{1,2})")


def _split_numbered(text: str, prefix: str = "") -> list[dict[str, str]]:
    """Split one numbered run (main text, or one 부칙) at its 제N조 headings."""
    heads: list[tuple[int, str, str]] = []
    last = (0, 0)
    for m in _ART.finditer(text):
        num = (int(m[1]), int(m[2] or 0))
        rest = m["rest"]
        if num <= last:
            continue  # a wrapped line that merely mentions an earlier article
        if m["title"] is None and (not (m["gap"] or not rest.strip()) or _PARTICLE.match(rest.strip())):
            continue
        if m["title"] is not None and _PARTICLE.match(rest):
            continue
        heads.append((m.start(), f"제{num[0]}조" + (f"의{num[1]}" if num[1] else ""), (m["title"] or "").strip()))
        last = num
    out: list[dict[str, str]] = []
    lead = _CHAPTER.sub("", text[: heads[0][0]] if heads else text).strip()
    if lead and (not heads or len(lead) > 30):
        if heads or prefix:
            out.append({"art": f"{prefix} 머리말".strip() if heads else prefix, "title": "", "body": lead})
        else:
            out += _split_paragraphs(lead)
    for i, (start, art, title) in enumerate(heads):
        end = heads[i + 1][0] if i + 1 < len(heads) else len(text)
        body = _CHAPTER.sub("", text[start:end]).strip()
        out.append({"art": f"{prefix} {art}".strip(), "title": title, "body": body})
    return out


def _split_paragraphs(text: str) -> list[dict[str, str]]:
    """A document without 제N조 headings is kept in order as pieces of about 1,500 letters."""
    pieces: list[str] = []
    for para in re.split(r"\n\s*\n", text):
        para = para.strip()
        while len(para) > CHUNK_CHARS * 2:
            cut = para.rfind("\n", CHUNK_CHARS // 2, CHUNK_CHARS)
            cut = cut if cut > 0 else CHUNK_CHARS
            pieces.append(para[:cut].strip())
            para = para[cut:].strip()
        if para and pieces and len(pieces[-1]) + len(para) < CHUNK_CHARS:
            pieces[-1] += "\n\n" + para
        elif para:
            pieces.append(para)
    return [{"art": f"{i}부분", "title": p.split("\n", 1)[0].strip(" #*")[:40], "body": p} for i, p in enumerate(pieces, 1)]


def split_document(text: str) -> list[dict[str, str]]:
    """Split a rule into articles, 부칙 and 별표·별지. Chapter heading lines are left out; every other line is kept."""
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n").replace("\ufeff", "")
    marks: list[tuple[int, str, str]] = []
    for m in _ADDENDA.finditer(text):
        marks.append((m.start(), "add", re.sub(r"\s+", " ", re.sub(r"부\s*칙", "부칙", m[0].strip(" \t#*")))))
    for m in _ANNEX.finditer(text):
        if m["close"] or not m["rest"].strip():
            marks.append((m.start(), "annex", re.sub(r"\s+", " ", m["label"]).strip() + "\n" + m["rest"].strip(" )]>】〕")))
    marks.sort()
    out = _split_numbered(text[: marks[0][0]] if marks else text)
    for i, (start, sort, label) in enumerate(marks):
        part = text[start: marks[i + 1][0] if i + 1 < len(marks) else len(text)]
        if sort == "add":
            out += _split_numbered(part, label)
        else:
            art, title = label.split("\n", 1)
            out.append({"art": art, "title": title, "body": part.strip()})
    return [a for a in out if a["body"]]


# --- readers: every reader yields article rows -------------------------------

def _nfc(text: str) -> str:
    """macOS may hand over Hangul as separate letters (NFD), which no search would match."""
    return unicodedata.normalize("NFC", text)


def _clean(v: Any) -> str:
    return re.sub(r"\s+", " ", str(v or "")).strip()


def read_text_file(path: Path) -> str:
    raw = path.read_bytes()
    for enc in ("utf-8-sig", "cp949"):
        try:
            return _nfc(raw.decode(enc))
        except UnicodeDecodeError:
            pass
    raise SourceError(f"{path.name}: 글자 인코딩을 알 수 없습니다. UTF-8 텍스트로 다시 저장하세요.")


def rows_from_folder(folder: Path, org: str = "", kind: str = "내규", skipped: list[str] | None = None) -> Iterator[dict[str, str]]:
    """기관 내규 폴더(txt·md, 하위 폴더 포함). 파일 이름이 규정 이름이 된다."""
    if not folder.is_dir():
        raise SourceError(f"폴더가 없습니다: {folder}")
    for p in sorted(folder.rglob("*")):
        rel = p.relative_to(folder)
        if not p.is_file() or any(x.startswith(".") for x in rel.parts):
            continue
        if p.suffix.lower() not in (".txt", ".md"):
            if skipped is not None:
                skipped.append(rel.as_posix())
            continue
        text = read_text_file(p)
        m = _EFFECTIVE.search(text[:600])
        eff = f"{m[1]}{int(m[2]):02d}{int(m[3]):02d}" if m else ""
        arts = split_document(text)
        if not arts and skipped is not None:
            skipped.append(rel.as_posix() + " (빈 파일)")
        for a in arts:
            yield {"key": "SRC:" + _nfc(rel.with_suffix("").as_posix()), "kind": kind, "name": _nfc(p.stem), "org": _nfc(org), "eff": eff, **a}


def rows_from_jsonl(path: str) -> Iterator[dict[str, str]]:
    """조문 한 줄에 JSON 하나: name과 body는 꼭 있어야 하고 kind·org·eff·art·title·key는 있으면 쓴다. '-'는 표준 입력."""
    fh = sys.stdin if path == "-" else open(path, encoding="utf-8-sig")
    try:
        for n, line in enumerate(fh, 1):
            if not line.strip():
                continue
            try:
                r = json.loads(line)
            except ValueError as exc:
                raise SourceError(f"{path} {n}번째 줄: JSON이 아닙니다") from exc
            if not isinstance(r, dict) or not _clean(r.get("name")) or not str(r.get("body") or "").strip():
                raise SourceError(f"{path} {n}번째 줄: name과 body가 있어야 합니다")
            name = _clean(r["name"])
            yield {
                "key": _clean(r.get("key")) or "SRC:" + name, "kind": _clean(r.get("kind")) or "내규", "name": name,
                "org": _clean(r.get("org")), "eff": re.sub(r"\D", "", str(r.get("eff") or ""))[:8],
                "art": _clean(r.get("art")), "title": _clean(r.get("title")), "body": str(r["body"]).strip(),
            }
    finally:
        if fh is not sys.stdin:
            fh.close()


def _parse_xml(raw: bytes) -> ET.Element:
    if b"<!DOCTYPE" in raw[:2000] or b"<!ENTITY" in raw:
        raise SourceError("허용하지 않는 XML 선언이 있습니다")
    try:
        root = ET.fromstring(raw)
    except ET.ParseError as exc:
        raise SourceError("XML로 읽을 수 없는 응답입니다") from exc
    if root.tag == "Response" and root.findtext("result"):
        raise SourceError("법제처 응답: " + _clean(root.findtext("result")) + " " + _clean(root.findtext("msg")))
    return root


def _text(el: ET.Element | None, name: str) -> str:
    return (el.findtext(name) or "").strip() if el is not None else ""


def rows_from_law_xml(raw: bytes) -> list[dict[str, str]]:
    """법제처 국가법령정보 공동활용의 법령(law)·자치법규(ordin)·행정규칙(admrul) 본문 XML 하나를 조문으로 읽는다."""
    root = _parse_xml(raw)
    law, ordin, rule = root.find("기본정보"), root.find("자치법규기본정보"), root.find("행정규칙기본정보")
    out: list[dict[str, str]] = []
    if ordin is not None:
        sort = _text(ordin, "자치법규종류")
        meta = {"key": "ORDIN:" + _text(ordin, "자치법규ID"), "kind": "조례" if sort in ("C0001", "조례") else "조례규칙",
                "name": _text(ordin, "자치법규명"), "org": _text(ordin, "지자체기관명"), "eff": _text(ordin, "시행일자")}
        for el in root.iter("조"):
            body = _text(el, "조내용")
            if _text(el, "조문여부") == "Y" and body:
                m = _ART.match(body)
                art = f"제{m[1]}조" + (f"의{m[2]}" if m[2] else "") if m else _text(el, "조문번호")
                out.append({**meta, "art": art, "title": _text(el, "조제목"), "body": body})
    elif rule is not None:
        meta = {"key": "ADMRUL:" + _text(rule, "행정규칙일련번호"), "kind": "행정규칙", "name": _text(rule, "행정규칙명"),
                "org": _text(rule, "소관부처명"), "eff": _text(rule, "시행일자")}
        text = "\n".join((el.text or "").strip() for el in root.iter("조문내용"))
        out = [{**meta, **a} for a in split_document(text)]
    elif law is not None and root.find("조문") is not None:
        meta = {"key": "LAW:" + _text(law, "법령ID"), "kind": "법령", "name": _text(law, "법령명_한글"),
                "org": _text(law, "소관부처"), "eff": _text(law, "시행일자")}
        for el in root.iter("조문단위"):
            if _text(el, "조문여부") != "조문":
                continue
            lines = [(x.text or "").strip() for x in el.iter() if x.tag in ("조문내용", "항내용", "호내용", "목내용")]
            sub = _text(el, "조문가지번호")
            art = f"제{_text(el, '조문번호')}조" + (f"의{sub}" if sub and sub != "0" else "")
            out.append({**meta, "eff": _text(el, "조문시행일자") or meta["eff"], "art": art,
                        "title": _text(el, "조문제목"), "body": "\n".join(x for x in lines if x)})
    else:
        raise SourceError("법령·자치법규·행정규칙 본문 XML이 아닙니다")
    return [r for r in out if r["body"] and r["name"]]


def rows_from_xml_folder(folder: Path, skipped: list[str] | None = None) -> Iterator[dict[str, str]]:
    if not folder.is_dir():
        raise SourceError(f"폴더가 없습니다: {folder}")
    for p in sorted(folder.rglob("*.xml")):
        try:
            rows = rows_from_law_xml(p.read_bytes())
        except SourceError as exc:
            if skipped is not None:
                skipped.append(f"{p.name} ({exc})")
            continue
        if not rows and skipped is not None:
            skipped.append(f"{p.name} (조문 없음)")
        yield from rows


def sample_rows(folder: Path) -> Iterator[dict[str, str]]:
    for p in sorted(folder.glob("*.jsonl")):
        yield from rows_from_jsonl(str(p))
    for d in sorted(p for p in folder.iterdir() if p.is_dir()):
        yield from rows_from_folder(d, org=d.name)


# --- build -------------------------------------------------------------------

def _token_row(r: tuple[int, str, str, str, str, str]) -> tuple[int, str, str, str, str]:
    i, kind, name, org, title, body = r
    return i, _kind_token(kind), tokens(name) + " " + tokens(org), tokens(title), tokens(body)


def _kind_token(kind: str) -> str:
    return "k" + "".join(_WORD.findall(kind)).lower()


def _write(con: sqlite3.Connection, rows: Iterable[dict[str, str]], procs: int = 1) -> dict[str, int]:
    con.executescript("""
        CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE docs(doc INTEGER PRIMARY KEY, key TEXT, kind TEXT, name TEXT, org TEXT, eff TEXT);
        CREATE TABLE articles(id INTEGER PRIMARY KEY, doc INTEGER, art TEXT, title TEXT, body TEXT, eff TEXT);
    """)
    docs: dict[tuple[str, str, str, str], int] = {}
    batch: list[tuple[Any, ...]] = []
    n = 0
    for r in rows:
        k = (r["key"], r["kind"], r["name"], r["org"])
        d = docs.get(k)
        if d is None:
            d = docs[k] = len(docs) + 1
            con.execute("INSERT INTO docs VALUES (?,?,?,?,?,?)", (d, *k, r.get("eff") or ""))
        n += 1
        batch.append((n, d, r.get("art") or "", r.get("title") or "", r["body"], r.get("eff") or ""))
        if len(batch) >= 5000:
            con.executemany("INSERT INTO articles VALUES (?,?,?,?,?,?)", batch)
            batch.clear()
    con.executemany("INSERT INTO articles VALUES (?,?,?,?,?,?)", batch)
    if not n:
        raise SourceError("넣을 조문이 없습니다. 자료 폴더와 파일 형식(txt·md·xml·jsonl)을 확인하세요.")
    con.execute("CREATE INDEX articles_doc ON articles(doc)")
    shards = SHARDS if n >= SHARD_FROM else 1
    for s in range(shards):
        con.execute(f"CREATE VIRTUAL TABLE words{s} USING fts5(kind, name, title, body, content='')")
    con.commit()
    src = con.execute("SELECT a.id, d.kind, d.name, d.org, a.title, a.body FROM articles a JOIN docs d USING(doc) ORDER BY a.id")
    pool = multiprocessing.get_context("spawn").Pool(procs) if procs > 1 and n >= POOL_FROM else None
    try:
        while chunk := src.fetchmany(20_000):  # bounded: the corpus never sits in memory whole
            toks = pool.map(_token_row, chunk, 1000) if pool else [_token_row(r) for r in chunk]
            for s in range(shards):
                con.executemany(f"INSERT INTO words{s}(rowid, kind, name, title, body) VALUES (?,?,?,?,?)", [t for t in toks if t[0] % shards == s])
    finally:
        if pool:
            pool.terminate()
            pool.join()
    for s in range(shards):
        con.execute(f"INSERT INTO words{s}(words{s}) VALUES ('optimize')")
    con.executemany("INSERT INTO meta VALUES (?,?)", [
        ("schema", SCHEMA_VERSION), ("shards", str(shards)), ("articles", str(n)), ("docs", str(len(docs))),
        ("built", datetime.now().astimezone().isoformat(timespec="seconds")),
    ])
    con.commit()
    return {"docs": len(docs), "articles": n}


def build_index(rows: Iterable[dict[str, str]], out: str | Path, procs: int = MAX_WORKERS) -> dict[str, int]:
    """Build a new index file and swap it in only after it is complete."""
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(f"{out.name}.{os.getpid()}.tmp")
    tmp.unlink(missing_ok=True)
    try:
        con = sqlite3.connect(tmp)
        try:
            con.executescript("PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF;")
            stats = _write(con, rows, procs)
        finally:
            con.close()
        try:
            os.replace(tmp, out)
        except PermissionError as exc:
            raise SourceError(f"{out}를 바꿀 수 없습니다. 이 색인을 쓰는 프로그램(MCP 서버 등)을 끄고 다시 하세요.") from exc
    finally:
        tmp.unlink(missing_ok=True)
    return stats


# --- search ------------------------------------------------------------------

def _compile(patterns: Iterable[str]) -> list[re.Pattern[str]]:
    pats = [_nfc(p) for p in patterns if isinstance(p, str) and p.strip()]
    if not pats:
        raise SourceError("정규식을 하나 이상 적으세요")
    if len(pats) > MAX_PATTERNS:
        raise SourceError(f"정규식은 {MAX_PATTERNS}개까지입니다")
    out = []
    for p in pats:
        if len(p) > MAX_PATTERN_CHARS:
            raise SourceError(f"정규식이 너무 깁니다({MAX_PATTERN_CHARS}자까지)")
        if _NESTED.search(p):
            raise SourceError(f"반복 안에 반복이 든 정규식은 끝나지 않을 수 있어 받지 않습니다: {p}")
        try:
            out.append(re.compile(p))
        except re.error as exc:
            raise SourceError(f"정규식 오류({exc}): {p}") from exc
    return out


def _snippet(text: str, pat: re.Pattern[str] | None, chars: int) -> str:
    flat = re.sub(r"\s+", " ", text)
    m = pat.search(flat) if pat else None
    start = max(0, m.start() - chars // 3) if m else 0
    cut = flat[start:start + chars]
    return ("…" if start else "") + cut + ("…" if start + chars < len(flat) else "")


def _connect(path: str) -> sqlite3.Connection:
    con = sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True, check_same_thread=False)
    con.execute("PRAGMA query_only=ON")
    return con


def _scan(con: sqlite3.Connection, lo: int, hi: int, names: dict[int, str], pats: list[re.Pattern[str]],
          deadline: float, by_doc: bool) -> tuple[list[tuple[int, int, int]], int, bool]:
    """Return ([(-heading hits, id, doc)], articles read, finished)."""
    hits: list[tuple[int, int, int]] = []
    seen = 0
    if by_doc:
        rows: Iterable[Any] = (r for d in names for r in con.execute("SELECT id, doc, art, title, body FROM articles WHERE doc=?", (d,)))
    else:
        rows = con.execute("SELECT id, doc, art, title, body FROM articles WHERE id BETWEEN ? AND ?", (lo, hi))
    for i, d, art, title, body in rows:
        seen += 1
        if not seen % 256 and time.time() > deadline:
            return hits, seen, False
        name = names.get(d)
        if name is None:
            continue
        head = f"{name} {art} {title}"
        full = f"{head}\n{body}"
        if all(p.search(full) for p in pats):
            hits.append((-sum(1 for p in pats if p.search(head)), i, d))
    return hits, seen, True


def _scan_job(job: tuple[str, int, int, str, str, str, list[str], float]) -> tuple[list[tuple[int, int, int]], int, bool]:
    path, lo, hi, kind, org, name, patterns, deadline = job
    con = _connect(path)
    try:
        return _scan(con, lo, hi, _doc_names(con, kind, org, name), [re.compile(p) for p in patterns], deadline, False)
    finally:
        con.close()


def _kinds(kind: str) -> list[str]:
    return [k.strip() for k in (kind or "").split(",") if k.strip()]


def _doc_names(con: sqlite3.Connection, kind: str, org: str, name: str) -> dict[int, str]:
    """Documents passing the filters. Spaces are ignored in both the filter and the name."""
    ks = set(_kinds(kind))
    po = _compile([re.sub(r"\s", "", org)])[0] if org else None
    pn = _compile([re.sub(r"\s", "", name)])[0] if name else None
    out = {}
    for d, k, n, o in con.execute("SELECT doc, kind, name, org FROM docs"):
        flat = re.sub(r"\s", "", n)
        if (not ks or k in ks) and (not pn or pn.search(flat)) and (not po or po.search(flat + " " + re.sub(r"\s", "", o))):
            out[d] = n
    return out


class SourceIndex:
    """Read-only view of one index file, or of rows held in memory (the small sample)."""

    def __init__(self, path: str | Path | None = None, rows: Iterable[dict[str, str]] | None = None, label: str = ""):
        self.path = str(path) if path else None
        self.label = label or (self.path or "메모리")
        self._pool: ProcessPoolExecutor | None = None
        if self.path:
            if not Path(self.path).is_file():
                raise SourceError(f"색인 파일이 없습니다: {self.path}")
            self.con = _connect(self.path)
        else:
            self.con = sqlite3.connect(":memory:", check_same_thread=False)
            _write(self.con, rows or [])
        try:
            self.meta = dict(self.con.execute("SELECT key, value FROM meta"))
        except sqlite3.DatabaseError as exc:
            self.con.close()
            raise SourceError(f"원문 색인 파일이 아닙니다: {self.path}") from exc
        if self.meta.get("schema") != SCHEMA_VERSION:
            self.con.close()
            raise SourceError("색인 형식이 다릅니다. build로 다시 만드세요.")
        self.articles = int(self.meta["articles"])
        self.shards = int(self.meta["shards"])

    def close(self) -> None:
        if self._pool:
            self._pool.shutdown(cancel_futures=True)
        self.con.close()

    def stats(self) -> dict[str, Any]:
        kinds = [{"kind": k, "docs": d, "articles": a} for k, d, a in self.con.execute(
            "SELECT d.kind, COUNT(DISTINCT d.doc), COUNT(*) FROM articles a JOIN docs d USING(doc) GROUP BY d.kind ORDER BY 3 DESC")]
        lo, hi = self.con.execute("SELECT MIN(NULLIF(eff,'')), MAX(eff) FROM docs WHERE eff < '9999'").fetchone()
        return {"index": self.label, "built": self.meta["built"], "docs": int(self.meta["docs"]), "articles": self.articles,
                "kinds": kinds, "effective_from": lo or "", "effective_to": hi or ""}

    def _row(self, i: int) -> dict[str, Any] | None:
        r = self.con.execute(
            "SELECT a.id, d.key, d.kind, d.name, d.org, COALESCE(NULLIF(a.eff,''), d.eff), a.art, a.title, a.body "
            "FROM articles a JOIN docs d USING(doc) WHERE a.id=?", (i,)).fetchone()
        return dict(zip(("id", "key", "kind", "name", "org", "eff", "art", "title", "body"), r)) if r else None

    def _hit(self, i: int, pat: re.Pattern[str] | None, chars: int) -> dict[str, Any]:
        r = self._row(i)
        assert r is not None
        r["snippet"] = _snippet(r.pop("body"), pat, chars)
        return r

    def find(self, query: str, kind: str = "", org: str = "", name: str = "", n: int = DEFAULT_N, chars: int = 120) -> dict[str, Any]:
        """Rank articles by shared two-letter pieces (BM25); names weigh 6, titles 3, text 1."""
        n = max(1, min(int(n), MAX_N))
        query, org, name = _nfc(query), _nfc(org), _nfc(name)
        terms = list(dict.fromkeys(tokens(query).split()))[:60]
        if not terms:
            raise SourceError("찾을 낱말을 적으세요")
        match = "{name title body} : (" + " OR ".join(f'"{t}"' for t in terms) + ")"
        if _kinds(kind):
            match += " AND {kind} : (" + " OR ".join(f'"{_kind_token(k)}"' for k in _kinds(kind)) + ")"
        if org:
            ot = tokens(org).split()
            if not ot:
                raise SourceError("org에는 지역이나 기관 이름을 적으세요")
            match += " AND {name} : (" + " AND ".join(f'"{t}"' for t in ot) + ")"
        pn = _compile([re.sub(r"\s", "", name)])[0] if name else None
        limit = 5000 if pn else n

        def one(s: int) -> list[tuple[float, int]]:
            con = _connect(self.path) if self.path and self.shards > 1 else self.con
            try:
                return con.execute(
                    f"SELECT bm25(words{s},0,6,3,1) AS score, rowid FROM words{s} WHERE words{s} MATCH ? ORDER BY score LIMIT ?",
                    (match, limit)).fetchall()
            finally:
                if con is not self.con:
                    con.close()

        if self.shards > 1:
            with ThreadPoolExecutor(MAX_WORKERS) as ex:
                ranked = sorted(x for part in ex.map(one, range(self.shards)) for x in part)
        else:
            ranked = sorted(one(0))
        words = sorted((w for w in _WORD.findall(query) if len(w) > 1), key=len, reverse=True)
        pat = re.compile("|".join(map(re.escape, words))) if words else None
        hits = []
        for _, i in ranked:
            h = self._hit(i, pat, chars)
            if pn and not pn.search(re.sub(r"\s", "", h["name"])):
                continue
            hits.append(h)
            if len(hits) == n:
                break
        return {"mode": "find", "query": query, "hits": hits, "searched": self.articles}

    def grep(self, patterns: str | Iterable[str], kind: str = "", org: str = "", name: str = "", n: int = DEFAULT_N,
             offset: int = 0, chars: int = 120, seconds: float = SCAN_SECONDS) -> dict[str, Any]:
        """Read every article in scope and keep those matching all patterns. Reports the full count, not just the page shown."""
        n, offset = max(1, min(int(n), MAX_N)), max(0, int(offset))
        plist = [patterns] if isinstance(patterns, str) else list(patterns)
        pats = _compile(plist)
        names = _doc_names(self.con, kind, org, name)
        deadline = time.time() + max(1.0, float(seconds))
        if len(names) == int(self.meta["docs"]):
            scope = self.articles
        else:
            sizes = dict(self.con.execute("SELECT doc, COUNT(*) FROM articles GROUP BY doc"))
            scope = sum(sizes.get(d, 0) for d in names)
        if self.path and scope >= POOL_FROM:
            if self._pool is None:
                self._pool = ProcessPoolExecutor(min(MAX_WORKERS, os.cpu_count() or 1), mp_context=multiprocessing.get_context("spawn"))
            step = math.ceil(self.articles / 16)
            jobs = [(self.path, lo, lo + step - 1, kind, org, name, [p.pattern for p in pats], deadline) for lo in range(1, self.articles + 1, step)]
            parts = list(self._pool.map(_scan_job, jobs))
        else:
            parts = [_scan(self.con, 1, self.articles, names, pats, deadline, scope < self.articles // 2)]
        found = sorted(h for p in parts for h in p[0])
        kinds = dict(self.con.execute("SELECT doc, kind FROM docs"))
        by_kind = Counter(kinds[d] for _, _, d in found)
        return {
            "mode": "grep", "patterns": [p.pattern for p in pats], "total": len(found), "docs": len({d for _, _, d in found}),
            "by_kind": dict(by_kind.most_common()), "offset": offset, "searched": scope,
            "complete": all(p[2] for p in parts), "hits": [self._hit(i, pats[0], chars) for _, i, _ in found[offset:offset + n]],
        }

    def read(self, ids: Iterable[int], chars: int = READ_CHARS, offset: int = 0) -> dict[str, Any]:
        want = list(dict.fromkeys(int(i) for i in ids))
        if not want:
            raise SourceError("읽을 조문 번호를 적으세요")
        if len(want) > MAX_READ_IDS:
            raise SourceError(f"한 번에 {MAX_READ_IDS}개까지 읽을 수 있습니다")
        chars, offset = max(200, min(int(chars), 16000)), max(0, int(offset))
        out, missing = [], []
        for i in want:
            r = self._row(i)
            if r is None:
                missing.append(i)
                continue
            r["length"] = len(r["body"])
            r["text"] = r.pop("body")[offset:offset + chars]
            r["offset"] = offset
            r["more"] = offset + chars < r["length"]
            out.append(r)
        return {"mode": "read", "articles": out, "missing": missing}


def evidence_from_article(r: dict[str, Any]) -> dict[str, Any]:
    """The part of an article that was actually shown, in the shape check_citations expects."""
    return {
        "kind": "source_article", "state": "원문", "unit_key": f"{r['key']}/{r['art']}" if r["art"] else r["key"],
        "source": f"{r['name']} {r['art']}".strip(), "title": r["title"], "text": r["text"],
    }


def default_index() -> SourceIndex | None:
    """--source-db가 없을 때: 환경변수 → data/source/index.db → 함께 든 예시 자료."""
    env = os.environ.get(ENV_DB)
    if env:
        return SourceIndex(env)
    for base in dict.fromkeys((Path.cwd(), REPO_ROOT)):
        if (base / DEFAULT_DB).is_file():
            return SourceIndex(base / DEFAULT_DB)
    folder = REPO_ROOT / SAMPLE_DIR
    if folder.is_dir():
        return SourceIndex(rows=sample_rows(folder), label="예시 자료(examples/source_sample)")
    return None


# --- text output shared by the CLI and MCP -----------------------------------

def _date(eff: str) -> str:
    return f"{eff[:4]}-{eff[4:6]}-{eff[6:8]}" if len(eff) == 8 else ""


def _head(r: dict[str, Any]) -> str:
    eff = _date(r["eff"])
    return " | ".join(x for x in (r["kind"], r["name"], f"{r['art']} {r['title']}".strip(), r["org"], f"시행 {eff}" if eff else "") if x)


def format_text(out: dict[str, Any], label: str = "") -> str:
    lines: list[str] = []
    if out["mode"] == "read":
        for r in out["articles"]:
            ref = f"[{r['ref']}] " if r.get("ref") else ""
            lines.append(f"{ref}{r['id']} | {_head(r)}")
            lines.append(r["text"])
            if r["more"]:
                lines.append(f"(전체 {r['length']:,}자 가운데 {r['offset'] + len(r['text']):,}자까지. 이어 읽기: offset={r['offset'] + len(r['text'])})")
            for a in r.get("agency_replies") or []:
                aref = f"[{a['ref']}] " if a.get("ref") else ""
                lines.append(f"  ↳ {aref}이 조문에 대한 {a['source']}: {_clean(a['agency_cite'])}")
            lines.append("")
        if out.get("note"):
            lines.append(out["note"])
        if out["missing"]:
            lines.append("없는 번호: " + ", ".join(map(str, out["missing"])))
        return "\n".join(lines).rstrip()
    if out["mode"] == "grep":
        kinds = ", ".join(f"{k} {v:,}" for k, v in out["by_kind"].items())
        lines.append(f"맞은 조문 {out['total']:,}개(규정 {out['docs']:,}개{'; ' + kinds if kinds else ''}) · 훑은 범위 {out['searched']:,}개 조문")
        if not out["complete"]:
            lines.append("※ 시간이 다 되어 일부만 훑었습니다. 개수와 목록이 빠짐없는 것이 아닙니다. 종류·기관·이름으로 범위를 좁혀 다시 찾으세요.")
        shown = len(out["hits"])
        if out["total"] > out["offset"] + shown:
            lines.append(f"{out['offset'] + 1}~{out['offset'] + shown}번째만 보여 줍니다. 더 보려면 offset={out['offset'] + shown}")
    elif not out["hits"]:
        lines.append("맞은 조문 0개")
    lines += [f"{h['id']} | {_head(h)} | {h['snippet']}" for h in out["hits"]]
    if not out["hits"]:
        lines.append(f"찾아본 자료({label or '현재 색인'}, 조문 {out['searched']:,}개)에 없다는 뜻이지 그런 규정이 없다는 뜻이 아닙니다. 다른 말로 바꾸거나 범위를 넓혀 다시 찾으세요.")
    return "\n".join(lines)


# --- download from 법제처 -----------------------------------------------------

DRF = "https://www.law.go.kr/DRF/"
TARGETS = {"law": ("법령일련번호", "MST"), "ordin": ("자치법규일련번호", "MST"), "admrul": ("행정규칙일련번호", "ID")}


def _get(path: str, key: str, **params: Any) -> bytes:
    url = f"{DRF}{path}?" + urllib.parse.urlencode({"OC": key, "type": "XML", **params})
    try:
        with urllib.request.urlopen(url, timeout=60) as r:
            return r.read()
    except OSError as exc:
        raise SourceError(f"법제처 연결 실패({type(exc).__name__})") from None  # the URL holds the key


def fetch(target: str, out: Path, key: str, query: str = "", org: str = "", limit: int = 0, delay: float = 0.5,
          get: Any = _get, log: Any = print) -> dict[str, int]:
    """Save one XML per rule. Files already saved are skipped, so an interrupted run can simply be repeated."""
    serial, idname = TARGETS[target]
    out.mkdir(parents=True, exist_ok=True)
    params: dict[str, Any] = {"target": target, "display": 100}
    if query:
        params["query"] = query
    if org:
        params["org"] = org
    serials: list[str] = []
    page, total = 1, 0
    while True:
        root = _parse_xml(get("lawSearch.do", key, page=page, **params))
        total = int(_text(root, "totalCnt") or 0)
        got = [s for el in root if (s := _text(el, serial))]
        serials += got
        if not got or page * 100 >= total or (limit and len(serials) >= limit):
            break
        page += 1
        time.sleep(delay)
    serials = list(dict.fromkeys(serials))[: limit or None]
    log(f"목록 {total:,}건 가운데 {len(serials):,}건을 받습니다")
    saved = kept = failed = streak = 0
    for s in serials:
        p = out / f"{target}_{re.sub(r'[^0-9A-Za-z]', '', s)}.xml"
        if p.is_file():
            kept += 1
            continue
        try:
            raw = get("lawService.do", key, target=target, **{idname: s})
            _parse_xml(raw)
        except SourceError as exc:
            failed, streak = failed + 1, streak + 1
            log(f"실패 {s}: {exc}")
            if streak >= 3:
                raise SourceError("같은 실패가 세 번 이어져 멈췄습니다. 이미 받은 파일은 남아 있으니 나중에 같은 명령으로 이어 받으세요.") from exc
            continue
        streak = 0
        tmp = p.with_suffix(".part")
        tmp.write_bytes(raw)
        os.replace(tmp, p)
        saved += 1
        time.sleep(delay)
    return {"listed": total, "saved": saved, "already": kept, "failed": failed}


# --- command line ------------------------------------------------------------

def main(argv: list[str] | None = None) -> None:
    cg.use_utf8_stdio()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("find", help="낱말로 찾기(관련도 순)")
    f.add_argument("query")
    g = sub.add_parser("grep", help="정규식으로 빠짐없이 찾기(여러 개면 모두 맞는 조문)")
    g.add_argument("patterns", nargs="+")
    g.add_argument("--offset", type=int, default=0)
    g.add_argument("--seconds", type=float, default=SCAN_SECONDS)
    for p in (f, g):
        p.add_argument("--kind", default="", help="종류(쉼표로 여러 개): 법령,조례,조례규칙,행정규칙,내규")
        p.add_argument("--org", default="", help="지역이나 기관 이름(grep에서는 정규식)")
        p.add_argument("--name", default="", help="규정 이름 정규식")
        p.add_argument("-n", type=int, default=DEFAULT_N)
        p.add_argument("--chars", type=int, default=120, help="미리보기 글자 수")
    r = sub.add_parser("read", help="조문 전문 읽기")
    r.add_argument("ids", nargs="+", type=int)
    r.add_argument("--offset", type=int, default=0)
    s = sub.add_parser("stats", help="색인에 든 자료 보기")
    for p in (f, g, r, s):
        p.add_argument("--db", default=None, help=f"색인 파일(생략하면 {ENV_DB} → {DEFAULT_DB} → 예시 자료)")
        p.add_argument("--json", dest="as_json", action="store_true")
    b = sub.add_parser("build", help="색인 만들기(자료를 모두 적으면 새로 만들어 바꿔 끼움)")
    b.add_argument("--folder", action="append", default=[], help="기관 내규 폴더(txt·md)")
    b.add_argument("--org", default="", help="--folder 자료의 기관 이름")
    b.add_argument("--kind", default="내규", help="--folder 자료의 종류 이름(기본 내규)")
    b.add_argument("--xml", action="append", default=[], help="fetch로 받은 폴더")
    b.add_argument("--jsonl", action="append", default=[], help="조문 JSONL 파일(-는 표준 입력)")
    b.add_argument("--sample", action="store_true", help="함께 든 예시 자료도 넣기")
    b.add_argument("--out", default=str(DEFAULT_DB))
    b.add_argument("--procs", type=int, default=MAX_WORKERS)
    d = sub.add_parser("fetch", help="법제처 공동활용에서 본문 내려받기(네트워크 사용)")
    d.add_argument("target", choices=list(TARGETS), help="law 법령 · ordin 자치법규 · admrul 행정규칙")
    d.add_argument("--out", required=True)
    d.add_argument("--query", default="", help="이름에 든 말(생략하면 전체)")
    d.add_argument("--org", default="", help="법제처 기관 코드")
    d.add_argument("--limit", type=int, default=0)
    d.add_argument("--delay", type=float, default=0.5, help="요청 사이 쉬는 초")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "build":
            skipped: list[str] = []

            def rows() -> Iterator[dict[str, str]]:
                for x in a.folder:
                    yield from rows_from_folder(Path(x), a.org, a.kind, skipped)
                for x in a.xml:
                    yield from rows_from_xml_folder(Path(x), skipped)
                for x in a.jsonl:
                    yield from rows_from_jsonl(x)
                if a.sample:
                    yield from sample_rows(REPO_ROOT / SAMPLE_DIR)

            st = build_index(rows(), a.out, a.procs)
            print(f"규정 {st['docs']:,}개, 조문 {st['articles']:,}개 → {a.out}")
            if skipped:
                print(f"넣지 못한 파일 {len(skipped)}개: " + ", ".join(skipped[:10]) + (" …" if len(skipped) > 10 else ""))
                print("HWP·PDF·DOCX는 읽지 않습니다. 텍스트(txt·md)로 저장한 뒤 다시 만드세요.")
            return
        if a.cmd == "fetch":
            key = os.environ.get(ENV_KEY, "").strip()
            if not key:
                raise SourceError(f"환경변수 {ENV_KEY}에 법제처 국가법령정보 공동활용 인증값을 넣으세요(open.law.go.kr에서 신청).")
            print(json.dumps(fetch(a.target, Path(a.out), key, a.query, a.org, a.limit, a.delay), ensure_ascii=False))
            return
        idx = SourceIndex(a.db) if a.db else default_index()
        if idx is None:
            raise SourceError("원문 색인이 없습니다. build로 먼저 만드세요.")
        try:
            if a.cmd == "stats":
                print(json.dumps(idx.stats(), ensure_ascii=False, indent=2))
                return
            if a.cmd == "find":
                out = idx.find(a.query, a.kind, a.org, a.name, a.n, a.chars)
            elif a.cmd == "grep":
                out = idx.grep(a.patterns, a.kind, a.org, a.name, a.n, a.offset, a.chars, a.seconds)
            else:
                out = idx.read(a.ids, offset=a.offset)
            print(json.dumps(out, ensure_ascii=False, indent=2) if a.as_json else format_text(out, idx.label))
        finally:
            idx.close()
    except (SourceError, sqlite3.Error, OSError) as exc:
        sys.exit(f"오류: {exc}")


if __name__ == "__main__":
    main()
