import json, sys
from collections import Counter
d = sys.argv[1]
rows = {json.loads(l)['id']: json.loads(l) for l in open(f'{d}/../{sys.argv[2]}', encoding='utf-8')}
c = [json.loads(l) for l in open(f'{d}/cache.jsonl', encoding='utf-8')]
hs = Counter(x.get('haiku_status', x['status']) if len(x.get('voters', [])) > 1 or x.get('sonnet_status') else x['status'] for x in c)
esc = sum(len(x.get('voters', [])) > 1 or bool(x.get('sonnet_status')) for x in c)
q_tot = q_ok = 0
for x in c:
    for it in ((x.get('item') or {}).get('items') or []) if isinstance(x.get('item'), dict) else []:
        q_tot += 1; q_ok += it.get('q', '') in rows[x['id']]['text']
print(json.dumps({'haiku_first_status': hs, 'escalated_to_sonnet': esc, 'final_quotes': q_tot, 'final_quote_verbatim': q_ok}, ensure_ascii=False))
