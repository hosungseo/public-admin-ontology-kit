"""Offline regression tests for schematag.py v0.5 (no network, no model calls). Run: python3 tag/test_schematag.py"""
import contextlib, copy, io, json, sys, tempfile, threading, time, traceback
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
import schematag as st  # noqa: E402

REAL_LEDGER = st.LEDGER
REAL_LEDGER_SIZE = REAL_LEDGER.stat().st_size if REAL_LEDGER.exists() else None
TMP = Path(tempfile.mkdtemp(prefix='schematag_test_'))
st.LEDGER = TMP / 'ledger.jsonl'  # never touch the real RUNS/spend_ledger.jsonl
CALLS = []  # (spec, kind)
STATE = {}


def reset(**kw):
    CALLS.clear(); STATE.clear(); STATE.update(kw)


def payload_of(text):
    return json.loads(text.rsplit('\n\n', 1)[1])


def call_api_stub(spec, text):
    """Default model: one item per row quoting the first 20 chars. STATE['models'][spec](n, row) overrides; STATE['usd'] is the cost."""
    CALLS.append((spec, 'model'))
    time.sleep(STATE.get('sleep', 0))
    out = {}
    for k, row in payload_of(text).items():
        fn = STATE.get('models', {}).get(spec)
        out[k] = fn(row) if fn else {'items': [{'kind': 'A', 'q': row['text'][:20]}]}
    return out, STATE.get('usd', 0.0)


def jev_stub(question, row):
    CALLS.append(('jev', 'jev'))
    fn = STATE.get('jev')
    return fn(row) if fn else 0.9


_ORIG_CALL_API = st.lanes.call_api
_ORIG_OG_BALANCE = st.lanes.og_balance
_ORIG_JEV = st.hl.jev


def setup_module(module=None):
    st.lanes.call_api = call_api_stub
    st.lanes.og_balance = lambda: 100.0
    st.hl.jev = jev_stub


def teardown_module(module=None):
    st.lanes.call_api = _ORIG_CALL_API
    st.lanes.og_balance = _ORIG_OG_BALANCE
    st.hl.jev = _ORIG_JEV


if __name__ == '__main__':
    setup_module()

TEXT = '가나다라마바사아자차카타파하 가나다라마바사아자차카타파하 입니다'


def schema(**over):
    s = {'schema_id': 't', 'version': '1', 'title': 'T', 'instructions': 'x',
         'fields': {'kind': {'type': 'enum', 'enum': ['A', 'B', 'M'], 'desc': 'k', 'required': True}, 'sanction': {'type': 'string', 'desc': 's'},
                    'max_amount': {'type': 'string', 'desc': 'm'}, 'cited_article': {'type': 'string', 'desc': 'c'}, 'grp': {'type': 'string', 'desc': 'g'}},
         'evidence': {'field': 'q', 'rule': 'verbatim', 'min_len': 5},
         'routing': {'first': 'og:t/first', 'escalate': 'og:t/up', 'budget_usd': 10.0, 'retry_low_jev': False},
         'judge': {'question': 'ok?', 'threshold': 0.7}, 'scope': {'asof': '2026-01-01'}}
    s.update(over)
    return s


def mkrows(n, text=TEXT):
    return [{'id': f'LAW:{i}:1@20240101', 'text': text + str(i), 'law': 'L', 'art': '1'} for i in range(n)]


def run(sch, rows, out, *args):
    d = TMP / out; d.mkdir(exist_ok=True)
    (d / 'schema.json').write_text(json.dumps(sch, ensure_ascii=False), encoding='utf-8'); (d / 'rows.jsonl').write_text(''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in rows), encoding='utf-8')
    old = sys.argv
    sys.argv = ['schematag', '--schema', str(d / 'schema.json'), '--rows', str(d / 'rows.jsonl'), '--out', str(d / 'out'), *args]
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            summ = st.main()
    finally:
        sys.argv = old
    res = [json.loads(l) for l in open(d / 'out/results.jsonl', encoding='utf-8')]
    graph = [json.loads(l) for l in open(d / 'out/graph.jsonl', encoding='utf-8')]
    return summ, res, graph, d / 'out'


# ---- §1 fix_format
def _extract_q(q, text):
    st.call_model = lambda spec, t: ({'N1': {'items': [{'kind': 'A', 'q': q}]}}, 0.0)
    try:
        schema_ = st.compile_schema(schema())[1]
        out, _ = st.extract('og:x', 'p', schema_, {'q'}, [{'id': 'r', 'text': text, 'law': 'L', 'art': '1'}])
    finally:
        st.call_model = _orig_call_model
    return out[0]


_orig_call_model = st.call_model


def test_ellipsis_rejected():
    r = _extract_q('"과태료를 부과한다..."', '과태료를 부과한다.')
    assert r['status'] == 'guard_fail', r
    r = _extract_q('과태료를 부과한다…', '과태료를 부과한다.')
    assert r['status'] == 'guard_fail', r


def test_ellipsis_verbatim_in_source_ok():
    assert _extract_q('과태료를... 부과한다.', '과태료를... 부과한다.')['status'] == 'valid'


def test_single_trailing_period_repaired():
    r = _extract_q("'과태료를 부과한다.'", '과태료를 부과한다')
    assert r['status'] == 'valid' and r['item']['items'][0]['q'] == '과태료를 부과한다', r
    assert _extract_q("'과태료를 부과한다..'", '과태료를 부과한다')['status'] == 'guard_fail'


# ---- §2
def test_set_if_invalid_enum_and_extra_key_escalate():
    for setv in ({'kind': 'INVALID'}, {'typo_field': 'x'}):
        reset(models={'og:t/up': lambda row: {'items': [{'kind': 'B', 'q': row['text'][:20]}]}})
        sch = schema(postrules=[{'type': 'set_if', 'when': [{'field': 'kind', 'equals': 'A'}], 'set': setv}])
        summ, res, _, out = run(sch, mkrows(1), 'setif' + next(iter(setv)))
        assert ('og:t/up', 'model') in CALLS, CALLS
        x = json.loads(open(out / 'cache.jsonl', encoding='utf-8').readline())
        assert x['haiku_status'] == 'reverify_fail' and x['status'] == 'valid' and x['voters'] == ['og:t/first', 'og:t/up'], x
        assert res[0]['grade'] == 'adopted'


def test_extra_key_without_escalate_model_is_rejected():
    reset(models={'og:t/up': lambda row: {'items': [{'kind': 'A', 'q': row['text'][:20]}]}})
    sch = schema(postrules=[{'type': 'set_if', 'when': [{'field': 'kind', 'equals': 'A'}], 'set': {'typo_field': 'x'}}])
    _, res, _, _ = run(sch, mkrows(1), 'setif_rej')
    assert res[0]['grade'] == 'rejected' and res[0]['status'] == 'reverify_fail', res


def test_merge_alternatives_uses_evidence_field():
    t = '과태료 백만원 또는 과징금 이백만원을 부과한다 ' * 2
    two = lambda row: {'items': [{'kind': 'A', 'sanction': 'A', 'cited_article': '1', 'grp': 'g', 'quote': t, 'max_amount': '1'},
                                 {'kind': 'A', 'sanction': 'B', 'cited_article': '1', 'grp': 'g', 'quote': t, 'max_amount': '2'}]}
    reset(models={'og:t/first': two})
    sch = schema(evidence={'field': 'quote', 'rule': 'verbatim', 'min_len': 5})
    sch['fields']['kind'] = sch['fields']['kind']
    sch['postrules'] = [{'type': 'merge_alternatives', 'group_by': 'grp', 'parts': ['A', 'B'], 'merged': 'M'}]
    # sanction is a free string in this test schema, merged value 'M' is fine
    _, res, _, _ = run(sch, [{'id': 'LAW:1:1@20240101', 'text': t, 'law': 'L', 'art': '1'}], 'merge')
    assert len(res[0]['items']) == 1 and res[0]['items'][0]['sanction'] == 'M' and res[0]['items'][0]['max_amount'] == '1 또는 2', res[0]


# ---- §3
def test_item_level_jev_grades():
    two = lambda row: {'items': [{'kind': 'A', 'q': row['text'][:15]}, {'kind': 'B', 'q': row['text'][16:30]}]}
    reset(models={'og:t/first': two}, jev=lambda row: 0.9 if row['context'].count('가나다라마바사아자차카타파하') and '"kind": "A"' in row['context'] else 0.4)
    summ, res, graph, out = run(schema(), mkrows(1), 'itemjev')
    r = res[0]
    assert r['item_grades'] == ['adopted', 'candidate'] and r['item_jevs'] == [0.9, 0.4] and r['jev'] == 0.4 and r['grade'] == 'candidate', r
    tags = {g['node']['id'].rsplit('#', 1)[1]: g['node']['grade'] for g in graph if 'node' in g and g['node']['type'] == 'Tag'}
    assert tags == {'1': 'adopted', '2': 'candidate'}, tags
    assert summ['item_grades'] == {'adopted': 1, 'candidate': 1}, summ['item_grades']
    c = json.loads(open(out / 'cache.jsonl', encoding='utf-8').readline())
    assert all(set(it) <= {'kind', 'q'} for it in c['item']['items']), 'scores must not live inside item dicts'


def test_retry_low_jev_any_item_below_or_none():
    two = lambda row: {'items': [{'kind': 'A', 'q': row['text'][:15]}, {'kind': 'B', 'q': row['text'][16:30]}]}
    reset(models={'og:t/first': two}, jev=lambda row: 0.9 if '"kind": "A"' in row['context'] else 0.4)
    sch = schema(); sch['routing']['retry_low_jev'] = True
    run(sch, mkrows(1), 'retry')
    assert ('og:t/up', 'model') in CALLS


def test_old_cache_fallback_without_item_jevs():
    reset()
    _, _, _, out = run(schema(), mkrows(1), 'oldjev')
    recs = [json.loads(l) for l in open(out / 'cache.jsonl', encoding='utf-8')]
    for x in recs:
        x.pop('item_jevs', None); x['jev'] = 0.5
    (out / 'cache.jsonl').write_text(''.join(json.dumps(x, ensure_ascii=False) + '\n' for x in recs), encoding='utf-8')
    n = len(CALLS)
    d = TMP / 'oldjev'
    sys.argv = ['x', '--schema', str(d / 'schema.json'), '--rows', str(d / 'rows.jsonl'), '--out', str(out)]
    with contextlib.redirect_stdout(io.StringIO()):
        st.main()
    assert len(CALLS) == n, 'no new calls'
    r = json.loads(open(out / 'results.jsonl', encoding='utf-8').readline())
    assert r['item_grades'] == ['candidate'] and r['item_jevs'] == [0.5] and r['grade'] == 'candidate', r


# ---- §4
def test_run_tag_not_in_key():
    reset(); sch = schema(); rows = mkrows(3)
    d = TMP / 'tagkey'
    run(sch, rows, 'tagkey', '--run-tag', 'A')
    n = len(CALLS)
    summ, _, _, _ = run(sch, rows, 'tagkey', '--run-tag', 'B')
    assert summ['tagged_now'] == 0 and len(CALLS) == n, summ


def test_shuffled_schema_key_order_same_key():
    reset(); sch = schema(); rows = mkrows(2)
    run(sch, rows, 'shuf')
    n = len(CALLS)
    sh = {k: sch[k] for k in reversed(list(sch))}
    for k in ('routing', 'judge', 'evidence', 'scope'):
        sh[k] = {kk: sch[k][kk] for kk in reversed(list(sch[k]))}
    summ, _, _, _ = run(sh, rows, 'shuf')
    assert summ['tagged_now'] == 0 and len(CALLS) == n, summ


def test_judge_none_vs_empty_and_postrules_none_vs_empty_same_key():
    reset(); sch = schema(); rows = mkrows(1)
    sch['postrules'] = []
    run(sch, rows, 'norm')
    n = len(CALLS)
    sch2 = schema()  # no postrules key at all
    summ, _, _, _ = run(sch2, rows, 'norm')
    assert summ['tagged_now'] == 0 and len(CALLS) == n


def _keys(sch, rows, out_name, run_tag=''):
    prompt, row_schema = st.compile_schema(sch)
    R = sch['routing']; M = {'first': R['first'], 'escalate': R['escalate']}
    return prompt, row_schema, M, R


def test_legacy_v04_and_v03_cache_hit_and_migrate():
    import hashlib
    reset(); sch = schema(); rows = mkrows(2)
    _, _, _, out = run(sch, rows, 'legacy')
    prompt, row_schema, M, R = _keys(sch, rows, 'legacy')
    sha = lambda o, **kw: hashlib.sha256(json.dumps(o, ensure_ascii=False, **kw).encode()).hexdigest()[:16]
    v04 = lambda t: sha({'postrules': sch.get('postrules'), 'prompt': prompt, 'row_schema': row_schema, 'first': M['first'], 'escalate': M['escalate'],
                         'variance_tag': '', 'retry_low_jev': R['retry_low_jev'], 'judge': sch.get('judge'), 'frame': '0.4', 'text': t}, sort_keys=True)
    v03 = lambda t: sha([prompt, row_schema, M['first'], M['escalate'], 'tagx', R['retry_low_jev'], sch.get('judge'), '0.3', t])
    recs = [json.loads(l) for l in open(out / 'cache.jsonl', encoding='utf-8')]
    by = {r['id']: r for r in rows}
    old = []
    for i, x in enumerate(recs):  # row 0 -> v0.4 key, row 1 -> v0.3 key (run tag 'tagx')
        x['key'] = f"{x['id']}|{(v04 if i == 0 else v03)(by[x['id']]['text'])}"; old.append(x)
    (out / 'cache.jsonl').write_text(''.join(json.dumps(x, ensure_ascii=False) + '\n' for x in old), encoding='utf-8')
    n = len(CALLS)
    summ, res, _, _ = run(sch, rows, 'legacy', '--run-tag', 'tagx')
    assert summ['tagged_now'] == 0 and len(CALLS) == n and all(r['grade'] != 'not_run' for r in res), summ
    # grade-only also hits
    summ, res, _, _ = run(sch, rows, 'legacy', '--run-tag', 'tagx', '--grade-only')
    assert all(r['grade'] != 'not_run' for r in res)
    before = len((out / 'cache.jsonl').read_text(encoding='utf-8').splitlines())
    run(sch, rows, 'legacy', '--run-tag', 'tagx', '--migrate-cache')
    assert len((out / 'cache.jsonl').read_text(encoding='utf-8').splitlines()) == before + 2
    run(sch, rows, 'legacy', '--run-tag', 'tagx', '--migrate-cache')  # idempotent
    assert len((out / 'cache.jsonl').read_text(encoding='utf-8').splitlines()) == before + 2
    cache = st.load_cache(out / 'cache.jsonl')
    assert all(any(k.startswith(r['id']) and k != old_k for k in cache) for r in rows for old_k in [f"{r['id']}|{v04(r['text'])}"])


def test_load_cache_skips_torn_lines():
    p = TMP / 'torn.jsonl'
    p.write_text(json.dumps({'key': 'a|1', 'status': 'valid'}) + '\n' + 'not json\n' + json.dumps({'key': 'b|2'}), encoding='utf-8')  # last line has no newline
    c = st.load_cache(p)
    assert list(c) == ['a|1'], c


def test_concurrent_cache_appends_no_torn_lines():
    # Two threads append batches with the same flock'd pattern main() uses; every line must parse.
    import fcntl
    p = TMP / 'conc.jsonl'; p.write_text('', encoding='utf-8')

    def w(tag):
        for i in range(200):
            with open(p, 'a', encoding='utf-8') as f:
                fcntl.flock(f, fcntl.LOCK_EX); f.write(''.join(json.dumps({'key': f'{tag}{i}{j}', 'pad': 'x' * 500}) + '\n' for j in range(3))); f.flush(); fcntl.flock(f, fcntl.LOCK_UN)
    ts = [threading.Thread(target=w, args=(t,)) for t in 'ab']; [t.start() for t in ts]; [t.join() for t in ts]
    assert len(st.load_cache(p)) == 1200


# ---- §5
def test_budget_par16_not_exceeded_and_unwritten_rows_retry():
    reset(usd=0.005, sleep=0.05)
    sch = schema(); sch['routing']['budget_usd'] = 0.02
    rows = mkrows(16)
    summ, res, _, out = run(sch, rows, 'budget', '--batch', '1', '--par', '16')
    sp = summ['spend_usd_this_run']
    total = sp['haiku'] + sp['sonnet'] + sp['jev_usd']
    assert total <= 0.02 + 1e-9, sp
    assert sp['stopped_by_budget'] > 0 and sp['jev_usd'] > 0, sp
    done = [r for r in res if r['grade'] != 'not_run']
    assert 0 < len(done) < 16
    assert len(open(out / 'cache.jsonl', encoding='utf-8').read().splitlines()) == len(done), 'stopped rows must not be cached'
    # ledger writes only to the temp ledger; jev cost is not in the ledger
    led = [json.loads(l) for l in open(st.LEDGER, encoding='utf-8')]
    assert abs(sum(d['og'] for d in led) - sp['haiku']) < 1e-9, (led, sp)
    # next run with a larger budget finishes the rest
    sch['routing']['budget_usd'] = 5.0
    summ2, res2, _, _ = run(sch, rows, 'budget', '--batch', '1', '--par', '16')
    assert summ2['tagged_now'] == 16 - len(done) and all(r['grade'] != 'not_run' for r in res2), summ2


def test_jev_cost_counted_in_budget():
    reset(); sch = schema(); sch['routing']['budget_usd'] = 0.0035; sch['judge']['cost_usd_est'] = 0.001
    summ, res, _, _ = run(sch, mkrows(8), 'jevbudget', '--batch', '1', '--par', '1')
    sp = summ['spend_usd_this_run']
    assert sp['jev_usd'] <= 0.0035 + 1e-9 and sp['stopped_by_budget'] > 0, sp
    assert abs(sp['jev_usd'] - 0.001 * sp['jev_calls']) < 1e-9, sp


def test_real_ledger_untouched():
    # Other production runs may append concurrently, so check that none of our test runs leaked into it.
    if REAL_LEDGER.exists():
        assert str(TMP) not in REAL_LEDGER.read_text(encoding='utf-8')


def test_proviso_guard():
    pm = st.proviso_missed
    t = "① 영업자는 신고하여야 한다. 다만, 소규모 영업자는 그러하지 아니하다.\n② 시장은 이를 공고한다."
    assert pm(t, "영업자는 신고하여야 한다") is True                      # penalty-style (no keyword filter)
    assert pm(t, "영업자는 신고하여야 한다. 다만, 소규모 영업자는 그러하지 아니하다") is False
    assert pm(t, "시장은 이를 공고한다") is False                         # proviso in another paragraph
    assert pm("법인은 등록하여야 한다.", "법인은 등록하여야 한다") is False


def test_proviso_quote_is_the_proviso():
    # (a) quote starts after the marker in the same sentence -> the item is the proviso itself
    t = "① 영업자는 신고하여야 한다. 다만, 휴업하려는 자는 시장에게 미리 신고하여야 한다."
    assert st.proviso_missed(t, "휴업하려는 자는 시장에게 미리 신고하여야 한다") is False


def test_proviso_parenthesis_not_proviso():
    # (b) '(… 제외한다)' inside parentheses is not a proviso
    t = "① 사업자(소규모 사업자는 제외한다)는 등록하여야 한다."
    assert st.proviso_missed(t, "는 등록하여야 한다") is False
    t2 = "다음 각 호의 서류를 제출한다. 1. 등기사항증명서 2. 사업계획서(소규모 사업은 제외한다)"
    assert st.proviso_missed(t2, "2. 사업계획서") is False


def test_proviso_keyword_filter():
    # (c) proviso sentence must mention the item's key words
    t = "① 영업자는 시장에게 신고하여야 한다. 다만, 국가가 운영하는 시설은 그러하지 아니하다."
    cfg = {'keys': ['duty_holder', 'receiver', 'kind']}
    item_hit = {'duty_holder': '영업자', 'receiver': '시장', 'kind': '신고(의무)'}
    assert st.proviso_missed(t, "영업자는 시장에게 신고하여야 한다", item_hit, cfg) is False  # proviso shares no key word
    t2 = "① 영업자는 시장에게 신고하여야 한다. 다만, 소규모 영업자는 신고하지 아니할 수 있으며 그러하지 아니하다."
    assert st.proviso_missed(t2, "영업자는 시장에게 신고하여야 한다", item_hit, cfg) is True


def test_proviso_delegation_regex():
    # (d) delegation: only when the proviso itself delegates or names the matter
    cfg = {'keys': ['matter'], 'require_regex': '(대통령령|총리령|부령|조례|규칙|고시)(으로|로) 정하'}
    it = {'matter': '수수료 금액', 'to': '대통령령'}
    t = "① 수수료는 대통령령으로 정한다. 다만, 국가기관은 그러하지 아니하다."
    assert st.proviso_missed(t, "수수료는 대통령령으로 정한다", it, cfg) is False
    t2 = "① 수수료는 대통령령으로 정한다. 다만, 감면 대상은 부령으로 정하는 바에 따르며 그러하지 아니하다."
    assert st.proviso_missed(t2, "수수료는 대통령령으로 정한다", it, cfg) is True

if __name__ == '__main__':
    fails = 0
    for name, fn in list(globals().items()):
        if name.startswith('test_') and callable(fn):
            try:
                fn(); print('PASS', name)
            except Exception:
                fails += 1; print('FAIL', name); traceback.print_exc()
    print('FAILED' if fails else 'ALL PASSED', f'({fails} failures)'); sys.exit(1 if fails else 0)
