"""Select current-version clause rows from laws.db for full runs and new schema samples. Run where the laws.db source DB is available; usage: python3 select_all.py LAWS_DB OUT.jsonl. Verbatim, no LLM."""
import sqlite3, json, random, sys, re
db = sqlite3.connect(sys.argv[1]); out = sys.argv[2]; random.seed(20261210); ASOF = '20261210'


def current(where='1', args=()):
    return db.execute(f"""select law_id, mst, max(efyd) efyd, name, kind from versions
        where efyd <= ? and status='현행' and {where} group by law_id""", (ASOF, *args)).fetchall()


def arts(mst, efyd):
    return db.execute("""select a.art_no, a.title, t.body from arts a join texts t on t.hash=a.hash
        where a.mst=? and a.efyd=? and a.is_heading=0""", (mst, efyd)).fetchall()


def rows(laws, pat, extra=None, per_law=None, maxlen=2500):
    pool = []
    for law_id, mst, efyd, name, kind in laws:
        hits = [(no, ti, b) for no, ti, b in arts(mst, efyd) if b and re.search(pat, b) and len(b) < maxlen
                and (extra is None or re.search(extra, b))]
        if per_law:
            random.shuffle(hits); hits = hits[:per_law]
        pool += [{'id': f'LAW:{law_id}:{no}@{efyd}', 'law': name, 'kind': kind, 'art': no, 'title': ti or '', 'text': b} for no, ti, b in hits]
    return pool


def dump(name, rs):
    with open(f'{out}/{name}.jsonl', 'w', encoding='utf-8') as f:
        for r in rs: f.write(json.dumps(r, ensure_ascii=False) + '\n')
    print(name, len(rs))


P = r'신고|허가|과태료|등록|인가|지정'
names = ['식품위생법', '식품위생법 시행령', '식품위생법 시행규칙', '다중이용업소의 안전관리에 관한 특별법',
         '다중이용업소의 안전관리에 관한 특별법 시행령', '주류 면허 등에 관한 법률', '옥외광고물 등의 관리와 옥외광고산업 진흥에 관한 법률',
         '국민건강증진법', '부가가치세법', '소방시설 설치 및 관리에 관한 법률', '하수도법', '폐기물관리법', '농수산물의 원산지 표시 등에 관한 법률']
dump('restaurant_full', rows(current("name in (%s)" % ','.join('?' * len(names)), names), P,
                             extra=r'영업|식품접객|음식|다중이용업|주류|원산지|광고물|금연|사업자'))
dump('mois_full', rows(current("ministry='행정안전부'"), P))
allc = current()
samp = lambda rs, n=100: (random.shuffle(rs), rs[:n])[1]
dump('s1_apply_duty_pool', rs1 := rows(allc, r'신청|신고', extra=r'이내|까지|기한|미리|지체 없이|즉시'))
dump('s1_apply_duty_sample', samp(list(rs1)))
dump('s2_penalty_pool', rs2 := rows(allc, r'과태료|벌금|징역'))
dump('s2_penalty_sample', samp(list(rs2)))
dump('s3_delegation_pool', rs3 := rows(allc, r'(대통령령|총리령|부령|조례|규칙)으로 정'))
dump('s3_delegation_sample', samp(list(rs3)))
dump('s4_shared_docs_pool', rs4 := rows(allc, r'서류', extra=r'제출|첨부'))
dump('s4_shared_docs_sample', samp(list(rs4)))
