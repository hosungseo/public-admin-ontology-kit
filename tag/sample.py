"""Sample current-version clauses from laws.db for the two pilots. Run where the laws.db source DB is available; usage: python3 sample.py LAWS_DB OUT.jsonl. Verbatim copy, no LLM."""
import sqlite3, json, random, sys, re
db = sqlite3.connect(sys.argv[1]); out = sys.argv[2]; random.seed(20261210)
ASOF = '20261210'
def current(where, args=()):
    q = f"""select law_id, mst, max(efyd) efyd, name, kind from versions
            where efyd <= ? and status='현행' and {where} group by law_id"""
    return db.execute(q, (ASOF, *args)).fetchall()
def arts(mst, efyd):
    return db.execute("""select a.art_no, a.title, t.body from arts a join texts t on t.hash=a.hash
        where a.mst=? and a.efyd=? and a.is_heading=0""", (mst, efyd)).fetchall()
def rows(laws, pat, per_law, n, extra=None):
    pool = []
    for law_id, mst, efyd, name, kind in laws:
        hits = [(no, ti, b) for no, ti, b in arts(mst, efyd) if b and re.search(pat, b) and len(b) < 2500
                and (extra is None or re.search(extra, b))]
        random.shuffle(hits)
        for no, ti, b in hits[:per_law]:
            pool.append({'id': f'LAW:{law_id}:{no}@{efyd}', 'law': name, 'kind': kind, 'art': no,
                         'title': ti or '', 'text': b})
    random.shuffle(pool); return pool[:n]
mois = current("ministry='행정안전부'")
names = ['식품위생법', '식품위생법 시행령', '식품위생법 시행규칙', '다중이용업소의 안전관리에 관한 특별법',
         '다중이용업소의 안전관리에 관한 특별법 시행령', '주류 면허 등에 관한 법률', '옥외광고물 등의 관리와 옥외광고산업 진흥에 관한 법률',
         '국민건강증진법', '부가가치세법', '소방시설 설치 및 관리에 관한 법률', '하수도법', '폐기물관리법', '농수산물의 원산지 표시 등에 관한 법률']
rest = current("name in (%s)" % ','.join('?'*len(names)), names)
P = r'신고|허가|과태료|등록|인가|지정'
a = rows(mois, P, 2, 80)
b = rows(rest, P, 12, 80, extra=r'영업|식품접객|음식|다중이용업|주류|원산지|광고물|금연|사업자')
for fn, rs in (('mois', a), ('restaurant', b)):
    with open(f'{out}/{fn}_rows.jsonl', 'w', encoding='utf-8') as f:
        for r in rs: f.write(json.dumps(r, ensure_ascii=False) + '\n')
print(len(mois), len(a), len(rest), [r[3] for r in rest], len(b))
