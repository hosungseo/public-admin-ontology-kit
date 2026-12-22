"""Two-model cross-check over finished runs (no new model calls).
  python3 crosscheck.py --a runs/mois/full_eco --b runs/mois/full_qwen --key kind --out runs/mois/full_xcheck
Per row: both models give the same multiset of <key> values (and both quote-verified) -> 'agree'.
  agree & Jev >= thr -> adopted; agree & Jev < thr -> adopted_by_agreement (owner rule: same -> adopt, flagged)
  agree but either side missed a proviso (다만 ...) -> candidate (two models can miss the same exception).
  differ -> take the side with higher Jev (None counts as 0) -> candidate (needs review).
Both empty -> no_extraction_agreed. Quotes stay those of the chosen side (already verbatim-checked).
"""
import argparse, json, sys
from collections import Counter
from pathlib import Path


def load(d):
    p = Path(d) / 'results.jsonl'
    if not p.exists():
        raise FileNotFoundError(f'results.jsonl not found in {d}')
    with open(p, encoding='utf-8') as f:
        return {r['id']: r for r in (json.loads(l) for l in f if l.strip())}


def sig(x, key):
    if x is None or x.get('grade') in ('rejected', 'not_run'):
        return None
    items = x.get('items', [])
    vals = []
    for it in items:
        if not isinstance(it, dict) or key not in it:
            return None  # missing comparison key must never falsely agree as ('None',)
        v = it.get(key)
        if v is None or (isinstance(v, str) and not v.strip()):
            return None
        vals.append(str(v))
    return tuple(sorted(vals))


def main():
    for _s in (sys.stdin, sys.stdout, sys.stderr):  # Korean Windows pipes default to CP949
        getattr(_s, 'reconfigure', lambda **_: None)(encoding='utf-8')
    ap = argparse.ArgumentParser()
    ap.add_argument('--a', required=True)
    ap.add_argument('--b', required=True)
    ap.add_argument('--key', default='kind')
    ap.add_argument('--out', required=True)
    ap.add_argument('--thr', type=float, default=0.7)
    a = ap.parse_args()
    try:
        A, B = load(a.a), load(a.b)
    except (OSError, ValueError, KeyError) as exc:
        sys.exit(f'crosscheck 오류: {exc}')
    out = Path(a.out); out.mkdir(parents=True, exist_ok=True)
    res = []
    for i in dict.fromkeys([*A, *B]):
        xa, xb = A.get(i), B.get(i)
        sa, sb = sig(xa, a.key), sig(xb, a.key)
        if sa is not None and sa == sb:
            if not sa:
                g, pick = 'no_extraction_agreed', (xa or xb)
            else:
                pick = xa if (xa.get('jev') or 0) >= (xb.get('jev') or 0) else xb
                g = 'adopted' if (pick.get('jev') or 0) >= a.thr else 'adopted_by_agreement'
                if any(xa.get('proviso_missed') or []) or any(xb.get('proviso_missed') or []):
                    g = 'candidate'
            agree = True
        else:
            cands = [x for x in (xa, xb) if x and x.get('grade') not in ('rejected', 'not_run')]
            pick = max(cands, key=lambda x: x.get('jev') or 0) if cands else (xa or xb)
            g = 'rejected' if not cands else ('candidate' if pick.get('items') else 'no_extraction_disputed')
            agree = False
        base = xa or xb or {}
        res.append({'id': i, 'law': base.get('law'), 'art': base.get('art'), 'grade': g, 'agree': agree,
                    'from': a.a if pick is xa else a.b, 'jev': pick.get('jev') if pick else None,
                    'items': pick.get('items', []) if pick else [],
                    'a_sig': sa, 'b_sig': sb})
    with open(out / 'results.jsonl', 'w', encoding='utf-8') as f:
        for x in res:
            f.write(json.dumps(x, ensure_ascii=False) + '\n')
    shown = [x for x in res if x['grade'] in ('adopted', 'adopted_by_agreement', 'candidate')]
    summ = {'a': a.a, 'b': a.b, 'key': a.key, 'rows': len(res), 'grades': Counter(x['grade'] for x in res),
            'agree_rate': round(sum(x['agree'] for x in res) / max(1, len(res)), 3),
            'tags': sum(len(x['items']) for x in shown)}
    (out / 'summary.json').write_text(json.dumps(summ, ensure_ascii=False, indent=1), encoding='utf-8')
    print(json.dumps(summ, ensure_ascii=False))


if __name__ == '__main__':
    main()
