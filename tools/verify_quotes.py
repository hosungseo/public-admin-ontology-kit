#!/usr/bin/env python3
"""Verify snapshot quotes character-by-character against source text.

Draws N random values (fixed seed) from the "확정" files and checks that each
`q` occurs verbatim (exact substring, no normalization) in the source text.

Usage:
  python3 tools/verify_quotes.py --snapshot data/confirmed \
      --law-rows ROWS.jsonl --g24 GOV24_SNAPSHOT.json [--n 100] [--seed 20261210]
Exit 0 only when every sampled value matches.
"""
import argparse, json, random, sys
from pathlib import Path


def main():
    for _s in (sys.stdin, sys.stdout, sys.stderr):  # Korean Windows pipes default to CP949
        getattr(_s, 'reconfigure', lambda **_: None)(encoding='utf-8')
    ap = argparse.ArgumentParser()
    ap.add_argument("--snapshot", required=True)
    ap.add_argument("--law-rows", required=True)
    ap.add_argument("--g24", required=True)
    ap.add_argument("--n", type=int, default=100)
    ap.add_argument("--seed", type=int, default=20261210)
    ap.add_argument("--report")
    a = ap.parse_args()
    snap = Path(a.snapshot)
    vals = []
    for fn in ("shared_docs.jsonl", "gov24_income_unit.jsonl"):
        for l in open(snap / fn, encoding="utf-8"):
            r = json.loads(l)
            if r["grade"] == "확정":
                vals.append(r)
    rng = random.Random(a.seed)
    sample = rng.sample(vals, a.n)
    law = {}
    for l in open(a.law_rows, encoding="utf-8"):
        r = json.loads(l); law[r["id"]] = r["text"]
    g24 = json.load(open(a.g24, encoding="utf-8"))["rows"]
    out, ok = [], 0
    for r in sample:
        if r["task"] == "shared_docs":
            texts = [law.get(r["subject_id"], "")]
        else:
            texts = [v for v in g24.get(r["subject_id"], {}).values() if isinstance(v, str)]
        hit = any(r["q"] in t for t in texts)
        pos = next((t.find(r["q"]) for t in texts if r["q"] in t), -1)
        ok += hit
        out.append({"id": r["id"], "match": hit, "offset": pos, "q_len": len(r["q"])})
    res = {"seed": a.seed, "n": a.n, "population": len(vals), "matched": ok, "rate": ok / a.n,
           "by_task": {t: sum(1 for r, o in zip(sample, out) if r["task"] == t) for t in ("shared_docs", "gov24_services")},
           "items": out}
    if a.report:
        Path(a.report).write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"verify_quotes: {ok}/{a.n} exact match (seed {a.seed}, population {len(vals)}, by task {res['by_task']})")
    sys.exit(0 if ok == a.n else 1)


if __name__ == "__main__":
    main()
