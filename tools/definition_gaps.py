#!/usr/bin/env python3
"""Definition-gap (정의 갈림) rates over gov24 service cards: income unit, household, residence basis.

Denominator = services where the condition actually applies (st == "V").
Usage: python3 tools/definition_gaps.py --services DIR [--top 100]
"""
import argparse, glob, json, os
from pathlib import Path


def unknown(field, c):
    if field == "income":
        return c.get("unit") in ("불명", "", None)
    if field == "household":
        k = c.get("kind") or []
        return not k or ("MULTI_CHILD" in k and c.get("min_children") is None)
    if field == "region":
        return c.get("basis") in ("불명", "해당 없음", "", None)


def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--services", required=True); ap.add_argument("--top", type=int, default=100)
    a = ap.parse_args()
    agg = {f: {"top": [0, 0], "all": [0, 0]} for f in ("income", "household", "region")}
    for p in sorted(glob.glob(os.path.join(a.services, "*.jsonl"))):
        rank = int(Path(p).name.split("_", 1)[0])
        w = next(json.loads(l) for l in open(p, encoding="utf-8") if '"layer": "work"' in l)
        for f in agg:
            c = w["cond"][f]
            if c.get("st") != "V":
                continue
            u = unknown(f, c)
            for scope in (["top", "all"] if rank <= a.top else ["all"]):
                agg[f][scope][0] += u; agg[f][scope][1] += 1
    print(json.dumps(agg))


if __name__ == "__main__":
    main()
