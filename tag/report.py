"""Build runs/REPORT.md tables from run folders (no model calls)."""
import json, sys
from collections import defaultdict
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
from compare_runs import load, stats  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent / 'runs'


def cost_by_run():
    c = defaultdict(float)
    for l in open(ROOT / 'spend_ledger.jsonl', encoding='utf-8'):
        d = json.loads(l)
        c[d.get('run', '').split('|')[0].replace('runs/', '')] += d['og'] + d['up_krw'] / 1400
    return c


def table(runs):
    cost = cost_by_run()
    out = ['| 실행 | 행 | 채택 | 후보 | 기각 | 추출 없음 | 태그 | 인용 일치 | Jev 평균 | 비용(USD, 장부) | 예/아니오 |', '|' + '---|' * 11]
    for r in runs:
        p = ROOT / r
        if not (p / 'summary.json').exists():
            out.append(f'| {r} | (진행 중) |' + ' |' * 9); continue
        res, summ, cache = load(p); s = stats(r, res, summ, cache)
        fs = json.loads((p / 'final_summary.json').read_text(encoding='utf-8')) if (p / 'final_summary.json').exists() else None
        yn = f"아니오율 {fs['no_rate_by_field']}, 내림 {fs['demoted_rows']}" if fs else '-'
        usd = cost.get(r) or s['usd']
        out.append(f"| {r} | {s['rows']} | {s['adopted']} | {s['candidate']} | {s['rejected']} | {s['empty']} | {s['tags']} | {s['quote_ok']} | {s['jev_mean']} | {usd:.3f} | {yn} |")
    return '\n'.join(out)


if __name__ == '__main__':
    print(table(sys.argv[1:]))
