"""Compare repeated runs / models on the same rows.
  python3 compare_runs.py runs/restaurant sample_eco_r1 sample_eco_r2 sample_eco_r3 [--key kind]
Prints per-run stats and cross-run stability: same grade class (has items vs empty), same multiset of key-field values.
Quote match = final quotes found verbatim in source / all final quotes (rejected rows count their bad quotes).
"""
import json, sys
from collections import Counter
from itertools import combinations
from pathlib import Path


def load(d):
    d = Path(d)
    res = {json.loads(l)['id']: json.loads(l) for l in open(d / 'results.jsonl', encoding='utf-8')}
    summ = json.loads((d / 'summary.json').read_text(encoding='utf-8'))
    cache = [json.loads(l) for l in open(d / 'cache.jsonl', encoding='utf-8')]
    return res, summ, cache


def stats(name, res, summ, cache, qf='q'):
    g = Counter(x['grade'] for x in res.values())
    shown = [it for x in res.values() if x['grade'] in ('adopted', 'candidate') for it in x['items']]
    bad = sum(len(c.get('bad_quotes', [])) for c in cache if c['status'] == 'guard_fail')
    jevs = [x['jev'] for x in res.values() if x.get('jev') is not None]
    u = summ.get('lane_usage', {})
    return {'run': name, 'rows': len(res), 'adopted': g['adopted'], 'candidate': g['candidate'], 'rejected': g['rejected'],
            'empty': g['no_extraction_unverified'], 'tags': len(shown), 'tags_per_row': round(len(shown) / max(1, len(res)), 2),
            'quote_ok': f"{len(shown)}/{len(shown) + bad}", 'jev_mean': round(sum(jevs) / len(jevs), 3) if jevs else None,
            'usd': round(u.get('og_usd', 0) + u.get('upstage_usd_est', 0), 4), 'sec': summ.get('seconds'),
            'escalated': sum(1 for c in cache if len(c.get('voters') or []) > 1 or c.get('sonnet_status'))}


def sig(x, key):
    if x['grade'] in ('rejected', 'not_run'):
        return ('X',)
    return tuple(sorted(str(it.get(key)) for it in x.get('items', [])))


def main():
    for _s in (sys.stdin, sys.stdout, sys.stderr):  # Korean Windows pipes default to CP949
        getattr(_s, 'reconfigure', lambda **_: None)(encoding='utf-8')
    base, runs = Path(sys.argv[1]), [a for i, a in enumerate(sys.argv[2:], 2) if not a.startswith('--') and sys.argv[i - 1] != '--key']
    key = sys.argv[sys.argv.index('--key') + 1] if '--key' in sys.argv else 'kind'
    data = {r: load(base / r) for r in runs}
    rows = []
    for r, (res, summ, cache) in data.items():
        rows.append(stats(r, res, summ, cache))
    for s in rows:
        print(json.dumps(s, ensure_ascii=False))
    ids = set.intersection(*(set(d[0]) for d in data.values()))
    for a, b in combinations(runs, 2):
        ra, rb = data[a][0], data[b][0]
        same_empty = sum((len(ra[i].get('items', [])) > 0) == (len(rb[i].get('items', [])) > 0) for i in ids)
        same_sig = sum(sig(ra[i], key) == sig(rb[i], key) for i in ids)
        print(f"{a} vs {b}: has-items agree {same_empty}/{len(ids)}, same {key} multiset {same_sig}/{len(ids)}")


if __name__ == '__main__':
    main()
