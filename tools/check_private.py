#!/usr/bin/env python3
"""Find personal data that plain grep rules miss: an official's name with a rank, receipt numbers, 050x numbers.

Matches are reported as place and rule only. The matched text is never printed, so the log itself stays publishable.

  python3 tools/check_private.py             # files on disk (git-tracked and untracked, ignored ones skipped)
  python3 tools/check_private.py --history   # plus every blob and commit message reachable from any ref
Exit code 0 = nothing found.
"""
from __future__ import annotations

import argparse
import gzip
import os
import re
import subprocess
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SURNAMES = ("김이박최정강조윤장임한오서신권황안송류유전홍고문양손배백허남심노하곽성차주우구민나진지엄채원천방공현함변염여추도소석선설마길"
            "연위표명기반왕금옥육인맹제모탁국어은편용")
RANKS = "주무관|사무관|서기관|행정관|감독관|조사관|연구관|연구사|주사보|서기보"
CHIEFS = "팀장|과장|계장|국장|실장"
# A three-syllable word ending in one of these is a noun with a particle ("서류를 주무관"), not a name.
PARTICLE = "을를에게의로와과"
NAME = rf"[{SURNAMES}][가-힣][가-힣]"
RULES = (
    ("official-name", re.compile(rf"(?<![가-힣]){NAME}(?<![{PARTICLE}])\s?(?:{RANKS})(?![가-힣]{{0,2}}(?:과|실|팀)\b)")),
    ("official-name", re.compile(rf"(?<![가-힣]){NAME}(?<![{PARTICLE}국실팀])\s(?:{CHIEFS})(?![가-힣])")),
    ("official-name", re.compile(rf"(?<![가-힣])(?:{RANKS}|담당자|작성자)\s?[:：(]?\s?{NAME}(?=\s?[,)(/☎]|\s?\[(?:연락처|전화))")),
    ("receipt-number", re.compile(r"(?<![0-9A-Za-z])[1-9][A-Z]{2}-?[0-9]{4}-?[0-9]{6,8}(?![0-9])")),
    ("receipt-number", re.compile(r"(?:접수|신청|민원)\s?번호\s*[:：(]?\s*[0-9][0-9A-Z]{1,3}-[0-9]{4}")),
    ("050x-number", re.compile(r"(?<![0-9])050[0-9][-. )]{1,2}[0-9]{3,4}[-. ][0-9]{4}(?![0-9])")),
)


def scan(label: str, raw: bytes) -> list[tuple[str, int, str]]:
    if raw[:2] == b"\x1f\x8b":
        try:
            raw = gzip.decompress(raw)
        except (OSError, EOFError):
            return [(label, 0, "unreadable-gzip")]
    elif b"\0" in raw[:4096]:
        return []
    text = raw.decode("utf-8", errors="replace")
    return [(label, text.count("\n", 0, m.start()) + 1, rule) for rule, rx in RULES for m in rx.finditer(text)]


def scan_file(rel: str) -> list[tuple[str, int, str]]:
    path = ROOT / rel
    return scan(rel, path.read_bytes()) if path.is_file() else []


def scan_object(item: tuple[str, str]) -> list[tuple[str, int, str]]:
    sha, name = item
    raw = subprocess.run(["git", "cat-file", "-p", sha], cwd=ROOT, capture_output=True, check=True).stdout
    return scan(f"{sha[:10]}:{name}", raw)


def git(*args: str) -> str | None:
    p = subprocess.run(["git", "-c", "core.quotepath=off", *args], cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
    return p.stdout if p.returncode == 0 else None


def disk_files() -> list[str]:
    listed = git("ls-files", "-z", "--cached", "--others", "--exclude-standard")
    if listed is not None:
        return sorted(set(filter(None, listed.split("\0"))))
    return sorted(os.path.relpath(os.path.join(d, f), ROOT) for d, _, names in os.walk(ROOT) for f in names
                  if not f.endswith(".pyc"))


def history_objects() -> list[tuple[str, str]]:
    out = []
    for line in (git("rev-list", "--objects", "--all") or "").splitlines():
        sha, _, name = line.partition(" ")
        out.append((sha, name or "commit"))
    kinds = subprocess.run(["git", "cat-file", "--batch-check=%(objecttype)"], cwd=ROOT, text=True, encoding="utf-8", check=True,
                           input="".join(s + "\n" for s, _ in out), capture_output=True).stdout.split()
    return [item for item, kind in zip(out, kinds, strict=True) if kind in ("blob", "commit", "tag")]


def main() -> int:
    for _s in (sys.stdin, sys.stdout, sys.stderr):  # Korean Windows pipes default to CP949
        getattr(_s, 'reconfigure', lambda **_: None)(encoding='utf-8')
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--history", action="store_true")
    a = ap.parse_args()
    with ProcessPoolExecutor(min(4, os.cpu_count() or 1)) as pool:
        tree = [h for hits in pool.map(scan_file, disk_files(), chunksize=4) for h in hits]
        hist = [h for hits in pool.map(scan_object, history_objects(), chunksize=4) for h in hits] if a.history else []
    for place, line, rule in tree + hist:
        print(f"private: {place}:{line} {rule}", file=sys.stderr)
    print(f"check_private: tree={len(tree)} history={len(hist)}")
    return 1 if tree or hist else 0


if __name__ == "__main__":
    sys.exit(main())
