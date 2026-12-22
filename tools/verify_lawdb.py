#!/usr/bin/env python3
"""Verify law-sourced snapshot quotes against laws.db itself (not the extraction input rows).

Opens laws.db read-only (sqlite URI mode=ro). For each sampled value with subject_id
LAW:<law_id>:<art_no>@<efyd>, loads the article body for that law version and checks
that `q` is an exact substring.

Usage (run where laws.db lives, a local laws.db copy):
  python3 verify_lawdb.py --db LAWS_DB --sample SAMPLE.jsonl --out REPORT.json
  python3 verify_lawdb.py --make-sample --snapshot data/confirmed --n 100 --seed 20261210 > SAMPLE.jsonl
"""
import argparse, json, random, re, sqlite3, sys
from pathlib import Path

LAW_FILES = ('shared_docs.jsonl',)


def make_sample(a):
    vals = []
    for fn in LAW_FILES:
        p = Path(a.snapshot) / fn
        if p.exists():
            vals += [r for r in map(json.loads, open(p, encoding='utf-8')) if r.get('grade') == '확정']
    for r in random.Random(a.seed).sample(vals, a.n):
        print(json.dumps({'id': r['id'], 'subject_id': r['subject_id'], 'q': r['q'], 'population': len(vals)}, ensure_ascii=False))


def verify(a):
    db = sqlite3.connect(f'file:{Path(a.db).expanduser()}?mode=ro&immutable=1', uri=True)  # read-only, no -shm writes
    S = [json.loads(l) for l in open(a.sample, encoding='utf-8')]
    out, ok = [], 0
    for s in S:
        m = re.match(r'LAW:(\d+):(.+)@(\d{8})$', s['subject_id'])
        law_id, art, efyd = m.groups()
        body = db.execute("""select t.body from versions v join arts a on a.mst=v.mst and a.efyd=v.efyd
                             join texts t on t.hash=a.hash where v.law_id=? and v.efyd=? and a.art_no=? and a.is_heading=0""",
                          (law_id, efyd, art)).fetchall()
        hit = any(s['q'] in (b or '') for (b,) in body)
        ok += hit
        out.append({'id': s['id'], 'found_article': bool(body), 'match': hit})
    res = {'source': 'laws.db (read-only)', 'n': len(S), 'population': S[0]['population'] if S else 0, 'matched': ok, 'items': out}
    Path(a.out).write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding='utf-8')
    print(f'verify_lawdb: {ok}/{len(S)} exact match against laws.db')
    sys.exit(0 if ok == len(S) else 1)


if __name__ == '__main__':
    for _s in (sys.stdin, sys.stdout, sys.stderr):  # Korean Windows pipes default to CP949
        getattr(_s, 'reconfigure', lambda **_: None)(encoding='utf-8')
    ap = argparse.ArgumentParser()
    ap.add_argument('--make-sample', action='store_true'); ap.add_argument('--snapshot'); ap.add_argument('--n', type=int, default=100)
    ap.add_argument('--seed', type=int, default=20261210); ap.add_argument('--db'); ap.add_argument('--sample'); ap.add_argument('--out')
    a = ap.parse_args()
    make_sample(a) if a.make_sample else verify(a)
