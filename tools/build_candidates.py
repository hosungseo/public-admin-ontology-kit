"""Build data/candidate/: values that did NOT pass an audit gate (grade 후보, needs checking).

Every output row carries: id, task, cell, subject_id, subject_name, value, q, as_of, src, grade='후보',
audit_id (item-level audit record, if this item was sampled), gate_id, candidate_reason, by.

candidate_reason values:
  gate_failed:<cell>        the cell's audit gate failed (불통과)
  gate_conditional:<cell>   the cell's audit gate is conditional (조건부), not adopted
  audit_wrong               this item was judged wrong (틀림) in an audit sample
  not_audited               no audit gate has been run for this cell yet (감사 전)
  proviso_demoted           a proviso (단서) in the source was missed, demoted by the code guard
  lane_candidate            the extraction run itself graded the item 후보 (low agreement score)

Phone numbers, e-mail addresses and resident-number patterns inside rows are masked
(the row then has q_masked=true, so q no longer matches the source verbatim).

Usage (all source paths are arguments; nothing is read outside them):
  python3 tools/build_candidates.py --snap11 SNAPSHOT_V1_1_DIR --services GOV24_SERVICES_DIR \
      --runs SCHEMA_RUNS_DIR --app-links FINAL.jsonl [FINAL.jsonl ...] \
      --gap-cards CARDS_FINAL.jsonl --gap-src GAP_SOURCE_CARDS.jsonl --out data/candidate
"""
import argparse, glob, gzip, json, os, re, sys
from collections import Counter, defaultdict

AS_OF_LAW = '2026-12-10'
AS_OF_G24 = '2026-12-09'
PART_BYTES = 45 * 1024 * 1024  # gzip part size, well under GitHub's 100MB file limit
LAW_PROVIDER = '법제처 국가법령정보'
G24_LICENSE = '정부24 이용허락범위 확인 필요'

PII = [(re.compile(r'(?<!\d)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\s*-\s*[1-4]\d{6}(?!\d)'), '[주민번호 가림]'),
       (re.compile(r'[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}'), '[메일 가림]'),
       (re.compile(r'(?<!\d)(?:0\d{1,2}|1[5-9]\d{2})[-.)\s]\s?\d{3,4}(?:[-.\s]\d{4})?(?!\d)'), '[전화번호 가림]')]
PII_HITS = Counter()


def mask(obj):
    """Mask PII patterns in every string. Returns (new object, changed?)."""
    if isinstance(obj, str):
        s = obj
        for rx, rep in PII:
            s, n = rx.subn(rep, s)
            if n:
                PII_HITS[rep] += n
        return s, s != obj
    if isinstance(obj, list):
        out = [mask(v) for v in obj]
        return [v for v, _ in out], any(c for _, c in out)
    if isinstance(obj, dict):
        out = {k: mask(v) for k, v in obj.items()}
        return {k: v for k, (v, _) in out.items()}, any(c for _, c in out.values())
    return obj, False


class Writer:
    def __init__(self, out_dir, task):
        self.dir, self.task, self.part, self.n, self.f = out_dir, task, 0, 0, None
        self.files, self.reasons = [], Counter()

    def _open(self):
        self.part += 1
        name = f'{self.task}.part{self.part:02d}.jsonl.gz'
        self.files.append(name)
        self.raw = open(os.path.join(self.dir, name), 'wb')
        self.f = gzip.GzipFile(filename='', mode='wb', fileobj=self.raw, mtime=0)

    def write(self, row):
        if self.f is None or self.raw.tell() > PART_BYTES:
            if self.f:
                self.f.close(); self.raw.close()
            self._open()
        row, changed = mask(row)
        if changed:
            row['q_masked'] = True
        row['grade'] = '후보'
        self.f.write((json.dumps(row, ensure_ascii=False) + '\n').encode())
        self.n += 1; self.reasons[row['candidate_reason']] += 1

    def close(self):
        if self.f:
            self.f.close(); self.raw.close()
        return {'files': self.files, 'rows': self.n, 'reasons': dict(self.reasons)}


def load_audits(snap11):
    """(cell, row_id, item_path) -> (audit_id, verdict); cell -> (gate_id, verdict)."""
    items = {}
    for line in open(os.path.join(snap11, 'audit_v11.jsonl'), encoding='utf-8'):
        d = json.loads(line)
        items[(d['cell'], d['row_id'], str(d['item_path']))] = (d['audit_id'], d.get('verdict'))
    gates = {g['cell']: (g['gate_id'], g['verdict']) for g in json.load(open(os.path.join(snap11, 'gates_v11.json'), encoding='utf-8'))}
    return items, gates


def gate_reason(gates, cell):
    gid, verdict = gates[cell]
    return gid, ('gate_failed:' if verdict.startswith('불통과') else 'gate_conditional:') + cell


def law_src(row_id, law, art):
    m = re.match(r'LAW:(\d+):[^@]+@(\d{8})', row_id)
    eff = f'{m.group(2)[:4]}-{m.group(2)[4:6]}-{m.group(2)[6:]}' if m else None
    return {'kind': 'law', 'provider': LAW_PROVIDER, 'law_id': m.group(1) if m else None, 'law': law, 'art': art,
            'effective': eff}


def build_laws(runs, audits, gates, w):
    """apply_duty / penalty / delegation full runs: adopted+candidate items (none of these passed a gate)."""
    plan = [('apply_duty', 'apply_duty/full_eco'), ('penalty', 'penalty/full_eco'), ('delegation', 'delegation/full_solar')]
    for task, run in plan:
        for line in open(os.path.join(runs, run, 'results.jsonl'), encoding='utf-8'):
            x = json.loads(line)
            if x['grade'] not in ('adopted', 'candidate'):
                continue
            ig, pm = x.get('item_grades') or [], x.get('proviso_missed') or []
            for n, it in enumerate(x['items']):
                aud = audits.get((task, x['id'], str(n)))
                if task in gates:
                    gid, reason = gate_reason(gates, task)
                else:
                    gid, reason = None, 'not_audited'
                if aud and aud[1] == '틀림':
                    reason = 'audit_wrong'
                elif n < len(pm) and pm[n]:
                    reason = 'proviso_demoted'
                elif task not in gates and n < len(ig) and ig[n] == 'candidate':
                    reason = 'lane_candidate'
                w.write({'id': f'{task}:{x["id"]}#{n}', 'task': task, 'cell': task, 'subject_id': x['id'],
                         'subject_name': f'{x.get("law", "")} {x.get("art", "")}'.strip(),
                         'value': {k: v for k, v in it.items() if k != 'q'}, 'q': it.get('q', ''),
                         'as_of': AS_OF_LAW, 'src': law_src(x['id'], x.get('law'), x.get('art')),
                         'audit_id': aud[0] if aud else None, 'gate_id': gid, 'candidate_reason': reason,
                         'by': ','.join(v.split(':', 1)[-1] for v in x.get('voters', []))})


def g24_cell(layer, path, rec):
    if layer == 'manifestation' and path.startswith('proof'):
        return 'g24_proof'
    if layer == 'work' and path.startswith('target'):
        return 'g24_target'
    if layer == 'manifestation' and path.startswith('paths'):
        return 'g24_paths'
    if (layer == 'role' and rec.get('role') == 'INTAKE') or (layer == 'item' and rec.get('type') == 'intake_office'):
        return 'g24_intake'
    return None


def walk(obj, path=''):
    """Yield (path, dict) for every dict that carries a non-empty quote q."""
    if isinstance(obj, dict):
        if isinstance(obj.get('q'), str) and obj['q'].strip():
            yield path, obj
            return
        for k, v in obj.items():
            yield from walk(v, f'{path}.{k}' if path else k)
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from walk(v, f'{path}[{i}]')


def build_g24(services, audits, gates, w, rel):
    """Gov24 service cards: every quoted cell except the confirmed income unit. Relation cells go to `rel`."""
    for f in sorted(glob.glob(os.path.join(services, '*.jsonl'))):
        recs = [json.loads(l) for l in open(f, encoding='utf-8')]
        sid = next((r.get('service_id') for r in recs if r.get('service_id')), None)
        name = next((r.get('service_name') for r in recs if r.get('service_name')), None)
        url = f'https://www.gov.kr/portal/rcvfvrSvc/dtlEx/{sid}'
        for r in recs:
            layer = r.get('layer')
            if layer in ('sources', 'review'):
                continue
            if layer == 'role':
                items = [(r.get('edge_id'), r)]
            elif layer == 'item':
                items = [(r.get('item_id'), r)]
            else:
                items = list(walk(r))
            for path, it in items:
                if layer == 'work' and path == 'cond.income':
                    it = {k: v for k, v in it.items() if k != 'unit'}  # unit is in data/confirmed
                cell = g24_cell(layer, path or '', r if layer in ('role', 'item') else it)
                key_path = path
                aud = audits.get((cell, sid, key_path)) if cell else None
                if cell:
                    gid, reason = gate_reason(gates, cell)
                else:
                    gid, reason = None, 'not_audited'
                if aud and aud[1] == '틀림':
                    reason = 'audit_wrong'
                shape = re.sub(r'\[\d+\]', '[]', path) if layer not in ('role', 'item') else r.get('role') or r.get('type')
                is_rel = layer == 'work' and path.startswith('relation')
                row = {'id': f'g24:{sid}:{layer}:{path}', 'task': 'gov24_relations' if is_rel else 'gov24_services',
                       'cell': f'{layer}.{shape}',
                       'subject_id': sid, 'subject_name': name,
                       'value': {k: v for k, v in it.items() if k not in ('q', 'label', 'layer')}, 'q': it.get('q', ''),
                       'as_of': AS_OF_G24, 'src': {'kind': 'gov24', 'provider': '정부24', 'service_id': sid, 'url': url,
                                                    'snapshot': AS_OF_G24, 'license': G24_LICENSE, 'quote_src': it.get('src')},
                       'audit_id': aud[0] if aud else None, 'gate_id': gid, 'candidate_reason': reason, 'by': it.get('by')}
                (rel if is_rel else w).write(row)


def build_app_links(paths, w, rel):
    """Application-link lane: forms, docs, orgs per application event; rels go to the relations file."""
    for p in paths:
        for line in open(p, encoding='utf-8'):
            x = json.loads(line)
            if x.get('row_grade') == '기각' or x.get('verdict') == '기각':
                continue
            grades = x.get('grades') or {}
            for field, vals in (x.get('item') or {}).items():
                if field not in ('forms', 'docs', 'orgs', 'rels') or not isinstance(vals, list):
                    continue
                for n, it in enumerate(vals):
                    if not isinstance(it, dict):
                        continue
                    g = (grades.get(field) or [None] * (n + 1))[n] if n < len(grades.get(field) or []) else None
                    reason = 'lane_candidate' if (g or x.get('row_grade')) == '후보' else 'not_audited'
                    row = {'id': f'app:{x["id"]}:{field}[{n}]', 'task': 'relations' if field == 'rels' else 'app_links',
                           'cell': f'app_links.{field}', 'subject_id': x['id'], 'subject_name': None,
                           'value': {k: v for k, v in it.items() if k != 'q'}, 'q': it.get('q', ''), 'as_of': AS_OF_LAW,
                           'src': {'kind': 'law', 'provider': LAW_PROVIDER, 'event_id': x['id']},
                           'audit_id': None, 'gate_id': None, 'candidate_reason': reason, 'by': x.get('via')}
                    (rel if field == 'rels' else w).write(row)


def build_gap_cards(cards, src_cards, w):
    """Local-ordinance support cards (1,807): card fields re-checked against the ordinance text."""
    src = {c['id']: c for c in map(json.loads, open(src_cards, encoding='utf-8'))}
    for line in open(cards, encoding='utf-8'):
        x = json.loads(line)
        if x.get('verdict') == '기각':
            continue
        s = src.get(x['id'], {})
        args = (s.get('coord') or {}).get('args') or {}
        it = x.get('item') or {}
        q = ' / '.join(v for v in (it.get('q_who'), it.get('q_give')) if v)
        w.write({'id': f'ordin_card:{x["id"]}', 'task': 'ordinance_cards', 'cell': 'ordinance_card', 'subject_id': x['id'],
                 'subject_name': s.get('label'), 'value': {k: v for k, v in it.items() if not k.startswith('q_')} | {
                     'quotes': {k: v for k, v in it.items() if k.startswith('q_')}, 'lane_verdict': x.get('verdict')},
                 'q': q, 'as_of': AS_OF_LAW,
                 'src': {'kind': 'ordinance', 'provider': LAW_PROVIDER, 'basis': s.get('basis'), 'org': s.get('org'),
                         'ordinance_mst': args.get('mst'), 'article_no': args.get('no')},
                 'audit_id': None, 'gate_id': None,
                 'candidate_reason': 'lane_candidate' if x.get('verdict') != '채택' else 'not_audited', 'by': x.get('via')})


def main():
    for _s in (sys.stdin, sys.stdout, sys.stderr):  # Korean Windows pipes default to CP949
        getattr(_s, 'reconfigure', lambda **_: None)(encoding='utf-8')
    ap = argparse.ArgumentParser()
    ap.add_argument('--snap11', required=True); ap.add_argument('--services', required=True)
    ap.add_argument('--runs', required=True); ap.add_argument('--app-links', nargs='+', required=True)
    ap.add_argument('--gap-cards', required=True); ap.add_argument('--gap-src', required=True)
    ap.add_argument('--out', default='data/candidate')
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    for f in glob.glob(os.path.join(a.out, '*.jsonl.gz')):
        os.remove(f)
    audits, gates = load_audits(a.snap11)
    W = {t: Writer(a.out, t) for t in ('law_maps', 'gov24_services', 'app_links', 'relations', 'ordinance_cards', 'shared_docs')}
    build_laws(a.runs, audits, gates, W['law_maps'])
    build_g24(a.services, audits, gates, W['gov24_services'], W['relations'])
    build_app_links(a.app_links, W['app_links'], W['relations'])
    build_gap_cards(a.gap_cards, a.gap_src, W['ordinance_cards'])
    for line in open(os.path.join(a.snap11, 'candidates.jsonl'), encoding='utf-8'):  # shared_docs items dropped by audit
        d = json.loads(line)
        d.pop('grade', None); reason = d.pop('exclude_reason', None)
        d.update({'cell': 'shared_docs', 'audit_id': None, 'gate_id': 'GATE-SD-ITEM-v22',
                  'candidate_reason': reason if reason == 'audit_wrong' else f'{reason or "excluded"}'})
        W['shared_docs'].write(d)
    os.makedirs(os.path.join(a.out, 'audit'), exist_ok=True)
    with open(os.path.join(a.out, 'audit', 'audit_v11.jsonl'), 'w', encoding='utf-8') as f:
        for line in open(os.path.join(a.snap11, 'audit_v11.jsonl'), encoding='utf-8'):
            f.write(json.dumps(mask(json.loads(line))[0], ensure_ascii=False) + '\n')
    with open(os.path.join(a.out, 'audit', 'gates_v11.json'), 'w', encoding='utf-8') as f:
        json.dump(json.load(open(os.path.join(a.snap11, 'gates_v11.json'), encoding='utf-8')), f, ensure_ascii=False, indent=1)
    man = {'as_of': {'law': AS_OF_LAW, 'gov24': AS_OF_G24}, 'grade': '후보',
           'meaning': '후보는 감사 관문을 통과하지 않은 값이다. 확인 필요.',
           'gov24_license': G24_LICENSE, 'pii_masked': dict(PII_HITS),
           'tasks': {t: w.close() for t, w in W.items()}}
    json.dump(man, open(os.path.join(a.out, 'manifest.json'), 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
    print(json.dumps({t: v['rows'] for t, v in man['tasks'].items()} | {'pii': man['pii_masked']}, ensure_ascii=False))


if __name__ == '__main__':
    main()
