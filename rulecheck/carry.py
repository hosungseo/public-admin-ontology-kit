"""지난 점검 이어받기: keep what the owner already decided, but only while the texts they read are still the same.

Every finding carries a fingerprint of the full rule article and the full statute article behind it (not of the shortened
quotes on screen). An earlier decision is taken over only if both are unchanged. Whatever cannot be shown to be unchanged
is asked again; whatever could not be read this time is called unread, not fixed.
"""
import csv
import hashlib
import io
import json
import pathlib
import re
import xml.etree.ElementTree as ET
import zipfile
from collections import Counter, defaultdict

from .judge import exact
from .units import art_key, body_of, unit_label

NEW, SAME, CHANGED, ABSENT, UNREAD = '새로 생김', '그대로', '글이 바뀌어 다시 확인', '이번에 안 나옴', '이번에 못 읽음'
ID, DONE, MEMO = '식별값', '확인 결과(담당자)', '메모'
HERE = pathlib.Path(__file__).parent


class CarryError(RuntimeError):
    pass


def _h(*a):
    return hashlib.sha256('\x1f'.join(map(str, a)).encode()).hexdigest()[:24]


def tool_version():
    """Changes whenever the program or its tables change, so nobody has to remember to raise a number."""
    fs = sorted(p for p in [*HERE.glob('*.py'), *(HERE / 'data').iterdir()] if p.is_file())
    return _h(*(hashlib.sha256(p.read_bytes().replace(b'\r\n', b'\n')).hexdigest() for p in fs))[:12]


def rule_print(a):
    """Fingerprint of one rule article without its own number, so that a renumbered article is still recognised."""
    return _h(exact(a.get('title', '')), exact(body_of(a['text'])))


def stamp(ck, rule, fs):
    """Attach fingerprints to findings of one rule."""
    for f in fs:
        arts = f.extra.get('arts') or [f.art]
        try:
            f.extra['fp'] = dict(rule=[rule_print(rule.arts[k]) for k in arts], law=_law_print(ck, f))
        except Exception:  # no fingerprint: the decision will simply be asked again
            f.extra['fp'] = None


def _law_print(ck, f):
    if f.kind in ('기관 이름이 바뀜', '법령 이름이 바뀜', '법령 이름 표기가 다름', '폐지된 법령'):
        return _h(f.kind, f.law if f.kind != '기관 이름이 바뀜' else '', f.now, f.law_date if f.kind == '폐지된 법령' else '')
    t = ck.law.text(ck.law.versions(f.law)['cur'])
    ks = [art_key(*x) for x in re.findall(r'제(\d+)조(?:의(\d+))?', f.law_at + ' ' + f.now)]
    return _h(f.law_at, f.now, *(exact(t[k]['text']) if k in t else '없음' for k in ks), exact(f.extra.get('old', '')))


def identify(fs):
    """A letter first: a spreadsheet would read 12e45678 as a number."""
    n = Counter()
    for f in fs:
        k = (f['rule'], f['rule_seq'], f['art'], f['kind'], f['law'], f['law_at'], (f['extra'] or {}).get('cited', ''), f['rule_quote'], f['law_quote'] if f['group'] != '규칙' else '')
        n[k] += 1
        f['id'] = 'k' + _h(*k, n[k])[:15]


# --- the earlier result ---------------------------------------------------------
def _decode(b):
    if b[:2] in (b'\xff\xfe', b'\xfe\xff'):
        return b.decode('utf-16')
    for e in ('utf-8-sig', 'cp949'):
        try:
            return b.decode(e)
        except UnicodeDecodeError:
            continue
    raise CarryError('글자 코드를 알 수 없음')


def _xlsx(p):
    """Rows of every sheet of an .xlsx, with the standard library only."""
    q = lambda t: t.rsplit('}', 1)[-1]
    text = lambda e: ''.join(x.text or '' for x in e.iter() if q(x.tag) == 't')
    with zipfile.ZipFile(p) as z:
        if any(i.file_size > 80_000_000 for i in z.infolist()):
            raise CarryError('파일이 너무 큼')
        names = z.namelist()
        ss = [text(e) for e in ET.fromstring(z.read('xl/sharedStrings.xml')) if q(e.tag) == 'si'] if 'xl/sharedStrings.xml' in names else []
        for n in sorted(x for x in names if re.match(r'xl/worksheets/sheet\d+\.xml$', x)):
            rows = []
            for r in (e for e in ET.fromstring(z.read(n)).iter() if q(e.tag) == 'row'):
                row = {}
                for c in r:
                    m = re.match(r'([A-Z]+)', c.get('r', ''))
                    i = 0
                    for ch in m.group(1) if m else '':
                        i = i * 26 + ord(ch) - 64
                    i = i - 1 if m else len(row)
                    v = next((x.text or '' for x in c if q(x.tag) == 'v'), '')
                    row[i] = ss[int(v)] if c.get('t') == 's' and v else text(c) if c.get('t') == 'inlineStr' else v
                rows.append([row.get(i, '') for i in range(max(row, default=-1) + 1)])
            yield rows


def _tables(d):
    for p in sorted(d.iterdir()):
        if p.name.startswith(('.', '~$')) or p.suffix.lower() not in ('.csv', '.txt', '.tsv', '.xlsx'):
            continue
        try:
            if p.suffix.lower() == '.xlsx':
                sheets = list(_xlsx(p))
            else:
                t = _decode(p.read_bytes())
                h = t.split('\n', 1)[0]
                sheets = [list(csv.reader(io.StringIO(t, newline=''), delimiter=max('\t;,', key=h.count)))]
        except (OSError, csv.Error, zipfile.BadZipFile, ET.ParseError, KeyError, ValueError, IndexError) as e:
            raise CarryError(f'{p.name}을 읽지 못함: {type(e).__name__}')
        for rows in sheets:
            i = next((i for i, r in enumerate(rows[:10]) if any(c.strip().startswith('확인 결과') for c in r)), None)
            if i is not None:
                head = [c.strip() for c in rows[i]]
                yield p.name, [dict(zip(head, r)) for r in rows[i + 1:]]


def load(folder):
    """-> dict(items, date, tool, lost). items: earlier findings with `done`, `memo`. lost: notes whose finding is not known."""
    d = pathlib.Path(folder).expanduser()
    j = d / '확인할곳.json'
    if not j.is_file():
        raise CarryError(f'지난 결과 폴더에 확인할곳.json이 없음: {d}')
    try:
        o = json.loads(j.read_text(encoding='utf-8'))
        fs = o['findings']
    except (ValueError, KeyError, TypeError):
        raise CarryError('지난 확인할곳.json을 읽지 못함')
    if any('id' not in f for f in fs):  # written before fingerprints existed
        identify(fs)
    left = o.get('지난_점검에서_남은_것') or []
    items = {}
    for f in fs:
        items[f['id']] = dict(f, done=set(), memo=set())
    for f in left:  # not seen or not read last time: still remembered
        items.setdefault(f['id'], dict(f, done={f['done']} - {''}, memo={f['memo']} - {''}))
    rough = defaultdict(list)
    for f in fs:
        rough[_rough(f['rule'], unit_label(f['art']), f['kind'], f['law'], f['law_at'], f['rule_quote'])].append(f['id'])
    lost, seen = [], False
    for name, rows in _tables(d):
        seen = True
        for r in rows:
            a, b = (re.sub(r"^'(?=[=+\-@\t])", '', str(r.get(k) or '').strip()) for k in (next((k for k in r if k and k.startswith('확인 결과')), ''), MEMO))
            i = str(r.get(ID) or '').strip()
            if i not in items:
                c = rough.get(_rough(*(str(r.get(k) or '') for k in ('내규', '내규 조문', '종류', '법령', '법령 조문', '내규 원문'))), [])
                i = c[0] if len(c) == 1 else None
            if not (a or b):
                continue
            if i is None:
                lost.append(dict(file=name, rule=str(r.get('내규') or ''), art=str(r.get('내규 조문') or ''), done=a, memo=b))
                continue
            items[i]['done'] |= {a} - {''}
            items[i]['memo'] |= {b} - {''}
    if fs and not seen:
        raise CarryError('지난 결과 폴더에서 담당자가 적은 표(CSV나 xlsx)를 찾지 못함')
    return dict(items=list(items.values()), date=o.get('기준일', ''), tool=o.get('도구판', ''), lost=lost)


def _rough(*a):
    """Characters a spreadsheet may replace or drop when it saves in another code page are left out."""
    return tuple(re.sub(r'[^0-9A-Za-z가-힣]', '', x)[:120] for x in a)


# --- matching ----------------------------------------------------------------------
def _overlap(a, b):
    x, y = exact(a), exact(b)
    return bool(x and y) and (x in y or y in x)


def _key(f):
    return (f['rule'], f['kind'], f['law'], f['law_at'], (f['extra'] or {}).get('cited', ''))


def _same_place(o, f):
    """The same remark on the same, unchanged texts."""
    p, q = (o['extra'] or {}).get('fp'), (f['extra'] or {}).get('fp')
    if not p or not q or p != q or _key(o) != _key(f):
        return False
    # A model may say something else about the same two articles next time: compare what it pointed at.
    return f['group'] == '규칙' or f['kind'] == '내용이 달라졌을 수 있음' or _overlap(o['rule_quote'], f['rule_quote']) and _overlap(o['law_quote'], f['law_quote'])


def compare(prev, fs, rules, bad, unread, judged, date=''):
    """Set f['carry'] on every finding and return the earlier items that did not come back.

    rules: {name: {rule_print}} read this time. unread: {name: reason} rules with a statute that could not be fetched."""
    old, used, tool = prev['items'], set(), tool_version()
    note = lambda o: (' / '.join(sorted(o['done'])), ' / '.join(sorted(o['memo'])))
    for f in fs:
        c = [o for o in old if o['id'] not in used and _same_place(o, f)]
        c = [o for o in c if o['art'] == f['art']] or c
        ok = c and len({note(o) for o in c}) == 1 and all(len(o['done']) < 2 and len(o['memo']) < 2 for o in c)
        if ok:
            o = c[0]
            used.add(o['id'])
            c0 = o.get('carry') or {}
            if c0.get('state') == CHANGED and not any(note(o)):  # asked again last time and not answered yet
                f['carry'] = dict(state=CHANGED, done='', memo='', last=c0['last'], why='글이 바뀐 뒤 아직 판단이 적히지 않았습니다.')
                continue
            f['carry'] = dict(state=SAME, done=note(o)[0], memo=note(o)[1], last='', why='' if o['art'] == f['art'] else f'내규 조 번호가 {unit_label(o["art"])}에서 바뀌었습니다. 글은 그대로입니다.')
    # What is left may be the same place with another text. The earlier decision is shown, never taken over.
    for f in fs:
        if 'carry' in f:
            continue
        c = [o for o in old if o['id'] not in used and _key(o) == _key(f)]
        c = [o for o in c if o['art'] == f['art']] or (c if len(c) == 1 else [])
        if f['group'] != '규칙' and len(c) > 1:
            c = [o for o in c if _overlap(o['rule_quote'], f['rule_quote'])]
        if not c:
            f['carry'] = dict(state=NEW, done='', memo='', last='', why='')
            continue
        used |= {o['id'] for o in c}
        p, q = (c[0]['extra'] or {}).get('fp') or {}, (f['extra'] or {}).get('fp') or {}
        w = [n for n, k in (('내규 글', 'rule'), ('법령 글', 'law')) if p.get(k) != q.get(k)]
        why = '지난 결과에 글의 지문이 없어 그대로인지 알 수 없습니다.' if not p or not q else f'지난번과 달라진 것: {", ".join(w)}.' if w else '지난번에 적은 판단이 서로 다르거나 가리킨 곳이 달라 다시 봐야 합니다.'
        f['carry'] = dict(state=CHANGED, done='', memo='', last=' | '.join(dict.fromkeys(x for o in c for x in note(o) if x)), why=why)
    out = []
    for o in old:
        if o['id'] in used:
            continue
        r, p = o['rule'], (o['extra'] or {}).get('fp') or {}
        model = o['group'] != '규칙' and o['kind'] != '내용이 달라졌을 수 있음'
        if r not in rules:
            s, w = UNREAD, f'내규를 읽지 못했습니다({bad[r]}).' if r in bad else '이번에 이 이름의 내규를 넣지 않았습니다. 파일 이름이 바뀌었는지 봐 주십시오.'
        elif r in unread:
            s, w = UNREAD, f'이 내규가 가리키는 법령 가운데 받지 못한 것이 있습니다({unread[r]}).'
        elif model and not judged:
            s, w = UNREAD, '모델이 찾은 곳인데 이번에는 모델에 묻지 않았습니다.'
        else:
            s = ABSENT
            w = '모델이 찾은 곳은 돌릴 때마다 달라질 수 있습니다. 고쳐졌다는 뜻이 아닙니다.' if model else \
                '내규 글은 그대로입니다. 법령이 바뀌었거나 도구가 달라져서일 수 있습니다.' if p.get('rule') and set(p['rule']) <= rules[r] else '내규 글이 바뀌었거나 그 조가 없어졌습니다.'
        if prev['tool'] != tool and s == ABSENT:
            w += ' 지난번과 도구 판이 다릅니다.'
        out.append({**{k: v for k, v in o.items() if k != 'carry'}, 'done': note(o)[0], 'memo': note(o)[1], 'state': s, 'gone_why': w})
    return out


def counts(fs, gone):
    c = Counter(f['carry']['state'] for f in fs) + Counter(o['state'] for o in gone)
    return {k: c[k] for k in (NEW, SAME, CHANGED, ABSENT, UNREAD)}
