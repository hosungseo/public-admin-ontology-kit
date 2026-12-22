#!/usr/bin/env python3
"""기관 공식 답변 넣기: 기관이 가진 답변을 표(CSV)나 JSONL로 두면 검색과 조문 읽기에 함께 나온다.

키트에는 답변 자료가 들어 있지 않다. data/replies/ 폴더에 .csv나 .jsonl 파일을 넣으면 그대로 쓴다.
다른 곳에 두려면 환경변수 ONTOLOGY_REPLIES 또는 --replies로 폴더나 파일을 알려 준다.

칸: 번호, 기관, 답변은 꼭 적는다. 답한날, 규정, 조문, 질문, 근거는 있으면 적는다.
규정과 조문을 적으면 그 조문을 읽을 때 답변이 옆에 붙는다. 모양은 examples/replies_sample/(지어낸 예시)를 본다.

  python3 -m governance.replies check                     # data/replies/를 살핀다
  python3 -m governance.replies check examples/replies_sample
  python3 -m governance.serve replies "숙박비 영수증" --replies examples/replies_sample
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

from governance import citation_guard as cg
from governance import source_search

DEFAULT_DIR = Path("data/replies")
ENV_PATH = "ONTOLOGY_REPLIES"
REQUIRED = ("번호", "기관", "답변")
COLUMNS = (*REQUIRED, "답한날", "규정", "조문", "질문", "근거")
_ARTICLE = re.compile(r"제?\s*(\d+)\s*조(?:\s*의\s*(\d+))?")
_CONTACT = re.compile(r"(?<!\d)0\d{1,2}[-.) ]?\d{3,4}[- .]?\d{4}(?!\d)|[\w.+-]+@[\w-]+\.[\w.]+|(?<!\d)\d{6}-[1-4]\d{6}(?!\d)")


def default_path() -> Path | None:
    """환경변수 → 지금 폴더의 data/replies → 키트 폴더의 data/replies."""
    if env := os.environ.get(ENV_PATH):
        return Path(env)
    for base in (Path.cwd(), source_search.REPO_ROOT):
        if (base / DEFAULT_DIR).is_dir():
            return base / DEFAULT_DIR
    return None


def files_in(path: Path) -> list[Path]:
    if path.is_file():
        return [path]
    if not path.is_dir():
        raise source_search.SourceError(f"답변 폴더나 파일이 없습니다: {path}")
    return sorted(p for p in path.iterdir() if p.suffix.lower() in (".csv", ".jsonl") and not p.name.startswith((".", "~")))


def article_no(text: str) -> str:
    """'5조 제2항', '제5조의2'처럼 적은 것을 조 단위(제5조, 제5조의2)로 맞춘다."""
    m = _ARTICLE.search(text or "")
    return f"제{m.group(1)}조" + (f"의{m.group(2)}" if m.group(2) else "") if m else ""


def rule_name(text: str) -> str:
    return re.sub(r"[\s「」『』·ㆍ・]", "", text or "")


def _raw_rows(path: Path) -> list[tuple[int, dict[str, Any]]]:
    text = source_search.read_text_file(path)
    if path.suffix.lower() == ".csv":
        reader = csv.DictReader(io.StringIO(text))
        reader.fieldnames = [(c or "").strip() for c in reader.fieldnames or []]
        if absent := [c for c in REQUIRED if c not in reader.fieldnames]:
            raise source_search.SourceError(
                f"{path.name}: 첫 줄에 {', '.join(absent)} 열이 없습니다. 첫 줄은 열 이름이고 쉼표로 나눕니다({','.join(COLUMNS)}). "
                f"지금 첫 줄: {','.join(reader.fieldnames)[:80]}")
        out = []
        for r in reader:
            if r.get(None):  # an unquoted comma would silently cut the answer short
                raise source_search.SourceError(f"{path.name} {reader.line_num}번째 줄: 칸이 열보다 많습니다. 쉼표가 든 답변은 큰따옴표로 감싸세요")
            if any(str(v or "").strip() for v in r.values()):
                out.append((reader.line_num, r))
        return out
    out = []
    for n, line in enumerate(text.splitlines(), 1):
        if line.strip():
            try:
                row = json.loads(line)
            except ValueError as exc:
                raise source_search.SourceError(f"{path.name} {n}번째 줄: JSON이 아닙니다") from exc
            if not isinstance(row, dict):
                raise source_search.SourceError(f"{path.name} {n}번째 줄: 칸 이름과 값이 있는 JSON이 아닙니다")
            out.append((n, row))
    return out


def load(path: str | Path) -> list[dict[str, str]]:
    """답변을 모두 읽는다. 꼭 있어야 하는 칸이 비었거나 번호가 겹치면 어느 줄인지 알리고 멈춘다."""
    out: list[dict[str, str]] = []
    seen: dict[str, str] = {}
    for f in files_in(Path(path)):
        for n, raw in _raw_rows(f):
            where = f"{f.name} {n}번째 줄"
            row = {c: source_search._clean(raw.get(c)) for c in COLUMNS}
            if row["답한날"] and not re.search(r"\d", row["답한날"]):
                raise source_search.SourceError(f"{where}: 답한날 칸에 날짜가 아닌 글이 있습니다. 쉼표가 든 답변은 큰따옴표로 감싸세요")
            if missing := [c for c in REQUIRED if not row[c]]:
                raise source_search.SourceError(f"{where}: {', '.join(missing)} 칸이 비었습니다")
            if row["번호"] in seen:
                raise source_search.SourceError(f"{where}: 번호 {row['번호']}가 {seen[row['번호']]}과 겹칩니다")
            seen[row["번호"]] = where
            out.append(row)
    return out


def as_evidence(row: dict[str, str]) -> dict[str, Any]:
    """검색 결과와 인용 검사가 쓰는 모양."""
    when = f", {row['답한날']}" if row["답한날"] else ""
    return {
        "kind": "agency_reply", "state": "기관 답변", "tag_id": row["번호"], "identity": f"REPLY:{row['번호']}",
        "unit_key": f"REPLY:{row['번호']}", "source": f"공식 답변 {row['번호']} ({row['기관']}{when})",
        "target": " ".join(x for x in (row["규정"], row["조문"]) if x) or "정한 조문 없음", "title": "",
        "agency_cite": row["답변"] + (f" (근거: {row['근거']})" if row["근거"] else ""),
        "source_cite": row["질문"], "fields": {},
        "rule": rule_name(row["규정"]), "article": article_no(row["조문"]),
    }


class ReplyStore:
    """답변 파일을 읽어 두고, 파일이 바뀌면 다시 읽는다."""

    def __init__(self, path: str | Path | None = None):
        self._given = Path(path) if path else None
        self._sig: Any = None
        self._rows: list[dict[str, Any]] = []

    def rows(self) -> list[dict[str, Any]]:
        path = self._given or default_path()
        if path is None:
            return []
        sig = [(str(f), f.stat().st_mtime_ns, f.stat().st_size) for f in files_in(path)]
        if sig != self._sig:
            self._rows, self._sig = [as_evidence(r) for r in load(path)], sig
        return [dict(r) for r in self._rows]

    def for_article(self, name: str, article: str) -> list[dict[str, Any]]:
        rule, art = rule_name(name), article_no(article)
        return [r for r in self.rows() if rule and art and r["rule"] == rule and r["article"] == art]


def check(path: Path) -> str:
    rows = load(path)
    lines = [f"답변 {len(rows)}건을 읽었습니다({path})."]
    if path.is_dir() and (skipped := sorted(p.name for p in path.iterdir() if p.is_file() and p not in files_in(path) and not p.name.startswith((".", "~")) and p.suffix.lower() != ".md")):
        lines.append(f"- 읽지 않은 파일: {', '.join(skipped)}. CSV나 JSONL만 읽습니다. 엑셀 파일은 CSV로 저장해 넣으세요.")
    source = source_search.default_index()
    known = set()
    if source:
        known = {(rule_name(n), article_no(a)) for n, a in source.con.execute("SELECT DISTINCT d.name, a.art FROM articles a JOIN docs d USING(doc)")}
        lines.append(f"견준 원문 색인: {source.label}")
    for r in rows:
        if _CONTACT.search(" ".join(r.values())):
            lines.append(f"- {r['번호']}: 전화번호·이메일·주민등록번호처럼 보이는 글자가 있습니다. 지우고 넣으세요.")
        if not (r["규정"] and article_no(r["조문"])):
            lines.append(f"- {r['번호']}: 규정이나 조문이 없어 답변 찾기에만 나옵니다.")
        elif source and (rule_name(r["규정"]), article_no(r["조문"])) not in known:
            lines.append(f"- {r['번호']}: 원문 색인에 {r['규정']} {article_no(r['조문'])}가 없어 조문 옆에 붙지 않습니다.")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> None:
    cg.use_utf8_stdio()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["check"])
    ap.add_argument("path", nargs="?", help="답변 폴더나 파일(생략하면 data/replies)")
    a = ap.parse_args(argv)
    path = Path(a.path) if a.path else default_path()
    if path is None:
        sys.exit("넣은 답변이 없습니다. data/replies/ 폴더를 만들고 examples/replies_sample/과 같은 모양의 파일을 넣으세요.")
    try:
        print(check(path))
    except (source_search.SourceError, OSError) as exc:
        sys.exit(f"오류: {exc}")


if __name__ == "__main__":
    main()
