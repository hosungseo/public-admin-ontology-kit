"""Per-field yes/no check of adopted items with a model other than the extractor.
Judge model: set AUDIT_JUDGE=gemini|claude|solar and the matching key (see audit/judges.py).
  python3 yesno.py --run runs/apply_duty/full_eco --schema apply_duty [--reviews REVIEWS.jsonl --reviews-in REVIEWS_IN.json]
Questions: audit/yesno_questions.md (schema tagging section). Asked only for items in adopted rows (to save Claude quota).
Any 'no', or an asked item the judge did not answer -> the row drops to candidate. Audit reviews with verdict 틀림 also drop their rows to candidate.
Writes <run>/yesno.jsonl (answers, cached) and <run>/final_results.jsonl + final_summary.json. Source results.jsonl is not modified.
"""
import argparse, hashlib, json, random, sys, threading, time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'tag'))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import llm_min as hl  # noqa: E402
import judges  # noqa: E402

Q = {  # field -> (question, answer that means the value is ok/wrong per TAG_RULES)
    'apply_duty': [('kind', "판정기준 v1.5(의-1~5): 원문이 '~신고하여야 한다'이면('○○하려는 자'가 앞에 붙어도) 신고(의무)이고, 사유 발생 시 반드시 신청해야 하면 신청(의무), '~신청할 수 있다' 또는 '○○하려는 자는 신청/제출하여야 한다'이면 신청(임의), 제출·보고는 제출·보고, 처분·계획 공고·고시·통보는 통지, 납부·반납은 납부·반납이다. 추출된 kind 값이 원문 및 이 기준과 맞으면 예, 틀리면 아니오"),
                   ('target', "판정기준 v1.5(의-6): 의무 주체에 국민·기업·단체가 포함되면 '국민·기업', 행정기관이 국민·신청인 또는 불특정 일반(공고·고시)에게 알리면 '기관→국민', 행정기관끼리만이면 '기관 간'이다. 추출된 target이 원문과 맞으면 예, 틀리면 아니오")],
    'delegation': [('matter_type', "판정기준 v1.5(위-1/3): '대통령령(부령·조례 등)으로 정하는 바에 따라 ~한다'처럼 기준·금액·범위 등 유형어 없는 포괄 행위 위임은 matter_type='절차·서식'이어야 하고, 유형어가 명시된 위임은 해당 유형이어야 한다. 추출된 to와 matter_type이 원문과 맞으면 예, 틀리면 아니오")],
    'shared_docs': [('doc', "doc이 원문에서 실제로 내거나 첨부하는 서류 이름인가? (기재사항·신청서 서식 자체면 아니오)"),
                    ('sharing', "sharing이 '공동이용 확인 명시'이면 원문에 행정정보 공동이용·담당 공무원 확인 문구가 실제로 있는가? 다른 값이면 그 값이 원문과 모순되지 않는가?")],
    'penalty': [('max_amount', "max_amount가 원문 문자열의 금액·형량과 같은가? (원문에 없으면 빈 문자열이어야 예)")],
}
BATCH = 25
MODEL = None  # set in main() from audit/judges.py
MAX_ERROR_LOGS = 20


def parse_verdict(val):
    """Normalize a judge field verdict into 'yes', 'no', or 'undecided'.

    Missing keys, None, empty strings, or ambiguous strings MUST return 'undecided'
    (never silently default to 'yes').
    """
    if val is None or not isinstance(val, str):
        return 'undecided'
    s = val.strip()
    if not s:
        return 'undecided'
    if s.startswith('아니'):
        return 'no'
    if s == '예' or s.startswith(('예,', '예.', '예 ', '예(', '네,', '네.', '네 ')) or s == '네':
        return 'yes'
    return 'undecided'


def evaluate_answer(schema, ans):
    """Evaluate a judge answer dict against Q[schema].

    Returns (yesno_tag, demote_to_candidate, field_verdicts_dict).
    Any 'no' OR missing/unparseable ('undecided') verdict demotes to candidate.
    """
    if not isinstance(ans, dict):
        return 'no_answer', True, {}
    verdicts = {f: parse_verdict(ans.get(f)) for f, _ in Q[schema]}
    no = [f for f, v in verdicts.items() if v == 'no']
    undecided = [f for f, v in verdicts.items() if v == 'undecided']
    if no and undecided:
        return f"no:{','.join(no)};undecided:{','.join(undecided)}", True, verdicts
    if no:
        return 'no:' + ','.join(no), True, verdicts
    if undecided:
        return 'undecided:' + ','.join(undecided), True, verdicts
    return 'yes', False, verdicts


def _load_cache_safe(cache_f):
    done = {}
    if not cache_f.exists():
        return done
    with open(cache_f, 'r', encoding='utf-8') as f:
        for line in f:
            if not line.endswith('\n'):
                continue
            try:
                d = json.loads(line)
                if isinstance(d, dict) and 'id' in d and 'n' in d:
                    done[(d['id'], d['n'])] = d
            except (ValueError, KeyError, TypeError):
                continue
    return done


class _CircuitBreaker:
    """Thread-safe circuit breaker for unattended judge batches."""

    def __init__(self, max_consecutive=5, max_same=3):
        self.max_consecutive = max_consecutive
        self.max_same = max_same
        self._lock = threading.Lock()
        self.consecutive = 0
        self.same_count = 0
        self.last_sig = None
        self.tripped = False
        self.trip_reason = ''
        self.logged = 0
        self.suppressed = 0

    def record_ok(self):
        with self._lock:
            self.consecutive = 0
            self.same_count = 0
            self.last_sig = None

    def record_error(self, exc, fatal=False):
        sig = f'{type(exc).__name__}:{str(exc)[:120]}'
        backoff = 0.0
        with self._lock:
            self.consecutive += 1
            if sig == self.last_sig:
                self.same_count += 1
            else:
                self.last_sig = sig
                self.same_count = 1
            if self.logged < MAX_ERROR_LOGS:
                self.logged += 1
                print(f'yesno batch error ({self.consecutive}): {sig}', file=sys.stderr, flush=True)
            else:
                self.suppressed += 1
            if fatal:
                self.tripped = True
                self.trip_reason = f'fatal:{sig}'
            elif self.same_count >= self.max_same:
                self.tripped = True
                self.trip_reason = f'same_error_x{self.same_count}:{sig}'
            elif self.consecutive >= self.max_consecutive:
                self.tripped = True
                self.trip_reason = f'consecutive_errors_x{self.consecutive}:{sig}'
            else:
                backoff = min(30.0, (2 ** (self.consecutive - 1)) + random.uniform(0.1, 0.5))
        if backoff > 0:
            time.sleep(backoff)


def item_key(schema, text, item):
    """Hash of everything the verdict depends on: a cached answer is reused only while it matches."""
    return hashlib.sha256(json.dumps([Q.get(schema), MODEL, text, item], ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:16]


def ask(schema, batch):
    qs = Q[schema]
    lines = '\n'.join(f'- {f}: {q}' for f, q in qs)
    payload = {f'N{i}': {'원문': b['text'], '항목': b['item']} for i, b in enumerate(batch, 1)}
    # Built outside the f-string: Python 3.11 rejects a backslash inside a replacement field.
    slots = ', '.join('"%s": "예|아니오"' % f for f, _ in qs)
    text = (f"각 항목을 원문과 대조해 칸마다 예/아니오로 답한다.\n질문:\n{lines}\n"
            f'답 형식: {{"N1": {{{slots}}}, ...}} JSON 하나만.\n\n'
            + json.dumps(payload, ensure_ascii=False))
    raw, _ = judges.ask(text)
    return hl.repair(raw, len(batch)), 0.0


def main():
    for _s in (sys.stdin, sys.stdout, sys.stderr):  # Korean Windows pipes default to CP949
        getattr(_s, 'reconfigure', lambda **_: None)(encoding='utf-8')
    ap = argparse.ArgumentParser()
    ap.add_argument('--run', required=True)
    ap.add_argument('--schema', required=True)
    ap.add_argument('--rows', required=True)
    ap.add_argument('--reviews')
    ap.add_argument('--reviews-in')
    ap.add_argument('--par', type=int, default=4)
    ap.add_argument('--sample', type=int, default=300)
    ap.add_argument('--max-consecutive-errors', type=int, default=5)
    a = ap.parse_args()
    if a.schema not in Q:
        if not a.reviews:
            sys.exit(f"yesno: 질문표에 없는 스키마입니다: {a.schema} (사용 가능: {', '.join(Q)})")
        print(f'yesno: {a.schema}는 질문표가 없어 감사 결과(--reviews)만 반영합니다', file=sys.stderr, flush=True)
    global MODEL
    try:
        name, _, model = judges.resolve()
    except judges.JudgeConfigError as e:
        sys.exit(f'yesno: {e}')
    MODEL = f'{name}:{model}'
    run = Path(a.run)
    if not (run / 'results.jsonl').exists():
        sys.exit(f'yesno: results.jsonl not found in {run}')
    if not Path(a.rows).exists():
        sys.exit(f'yesno: rows file not found: {a.rows}')
    with open(run / 'results.jsonl', encoding='utf-8') as f:
        res = [json.loads(l) for l in f if l.strip()]
    with open(a.rows, encoding='utf-8') as f:
        text = {d['id']: d['text'] for d in (json.loads(l) for l in f if l.strip())}
    cache_f = run / 'yesno.jsonl'
    todo = [{'id': x['id'], 'n': n, 'text': text[x['id']], 'item': {k: v for k, v in it.items()},
             'h': item_key(a.schema, text[x['id']], it)}
            for x in res if x['grade'] == 'adopted' and a.schema in Q for n, it in enumerate(x['items'])]
    cur = {(t['id'], t['n']): t['h'] for t in todo}
    done = {k: d for k, d in _load_cache_safe(cache_f).items() if d.get('h') is not None and d['h'] == cur.get(k)}
    no_ans = set()  # asked in this run, no usable answer
    random.Random(1210).shuffle(todo)  # random sample of adopted items only; rest marked unverified
    todo = [t for t in todo[:a.sample] if (t['id'], t['n']) not in done]
    usd = 0.0
    breaker = _CircuitBreaker(max_consecutive=max(1, a.max_consecutive_errors), max_same=min(3, max(1, a.max_consecutive_errors)))
    if todo:
        batches = [todo[i:i + BATCH] for i in range(0, len(todo), BATCH)]
        write_lock = threading.Lock()

        def _run_batch(batch):
            if breaker.tripped:
                return None
            try:
                ans, u = ask(a.schema, batch)
                if any(isinstance(v, dict) and v for v in ans.values()):
                    breaker.record_ok()
                else:
                    breaker.record_error(ValueError('judge answered none of the items'))
                return (batch, ans, u)
            except (judges.JudgeConfigError, judges.JudgeFatalError) as e:
                breaker.record_error(e, fatal=True)
                return None
            except Exception as e:
                breaker.record_error(e, fatal=False)
                return (batch, {}, 0.0)

        with ThreadPoolExecutor(a.par) as ex, open(cache_f, 'a', encoding='utf-8') as f:
            for item_res in ex.map(_run_batch, batches):
                if item_res is None:
                    continue
                batch, ans, u = item_res
                usd += u
                with write_lock:
                    for i, b in enumerate(batch, 1):
                        val = ans.get(f'N{i}')
                        if not isinstance(val, dict) or not val:
                            no_ans.add((b['id'], b['n']))
                            continue  # do not poison yesno.jsonl cache with missing API responses
                        d = {'id': b['id'], 'n': b['n'], 'h': b['h'], 'ans': val, 'model': MODEL}
                        done[(b['id'], b['n'])] = d
                        f.write(json.dumps(d, ensure_ascii=False) + '\n')
                    f.flush()
        if breaker.suppressed:
            print(f'yesno: suppressed {breaker.suppressed} additional error lines', file=sys.stderr, flush=True)
        if breaker.tripped:
            sys.exit(f'yesno aborted by circuit breaker: {breaker.trip_reason}')
    bad_rev = set()
    if a.reviews:
        with open(a.reviews_in, encoding='utf-8') as f:
            src = {d['n']: d for d in json.load(f)}
        with open(a.reviews, encoding='utf-8') as f:
            for l in f:
                if not l.strip():
                    continue
                v = json.loads(l)
                if v.get('verdict') == '틀림' and v.get('n') in src:
                    s = src[v['n']]; bad_rev.add((s['row_id'], s['doc'], s['q']))
    out, c, ci = [], Counter(), Counter()
    undecided_items = 0
    for x in res:
        x = dict(x)
        if x['grade'] in ('adopted', 'candidate'):
            notes, its = [], []
            for n, it in enumerate(x['items']):
                it = dict(it); g = x['grade']  # item-level grade starts from the row grade
                ans = (done.get((x['id'], n)) or {}).get('ans')
                if g == 'adopted' and a.schema in Q:
                    if (x['id'], n) not in done and (x['id'], n) not in no_ans:
                        it['yesno'] = 'unverified'
                    else:
                        tag, demote, verdicts = evaluate_answer(a.schema, ans)
                        it['yesno'] = tag
                        if demote:
                            g = 'candidate'
                        if 'undecided' in verdicts.values() or tag == 'no_answer':
                            undecided_items += 1
                if (x['id'], it.get('doc'), it.get('q')) in bad_rev:
                    g = 'candidate'; it['audit'] = 'wrong'
                if g != x['grade']:
                    notes.append(f'#{n}:{it.get("yesno") or it.get("audit")}')
                it['item_grade'] = g; ci[g] += 1; its.append(it)
            x['items'] = its
            if any(it.get('yesno') == 'unverified' for it in its):
                x['yesno_unverified'] = True
            if notes:
                x['yesno'] = notes
            if x['grade'] == 'adopted' and not any(it['item_grade'] == 'adopted' for it in its):
                x['grade'] = 'candidate'; x['demoted_by'] = 'yesno_or_audit'
        c[x['grade']] += 1; out.append(x)
    with open(run / 'final_results.jsonl', 'w', encoding='utf-8') as f:
        for x in out:
            f.write(json.dumps(x, ensure_ascii=False) + '\n')
    asked = [d for d in done.values() if isinstance(d.get('ans'), dict)]
    no_rate = {}
    undecided_by_field = {}
    for f, _ in Q.get(a.schema, []):
        vs = [parse_verdict(d['ans'].get(f)) for d in asked]
        decided = [v for v in vs if v in ('yes', 'no')]
        no_rate[f] = round(sum(v == 'no' for v in decided) / max(1, len(decided)), 3)
        undecided_by_field[f] = sum(v == 'undecided' for v in vs)
    summ = {'grades': c, 'item_grades': ci, 'no_rate_by_field': no_rate, 'undecided_by_field': undecided_by_field,
            'undecided_items': undecided_items, 'unverified_rows': sum(1 for x in out if x.get('yesno_unverified')),
            'asked_items': len(done), 'yesno_model': MODEL,
            'demoted_rows': sum(1 for x in out if x.get('demoted_by')),
            'demoted_items': sum(1 for x in out for it in x.get('items', []) if it.get('item_grade') == 'candidate' and x['grade'] != 'candidate' or it.get('item_grade') == 'candidate' and x.get('demoted_by')),
            'audit_wrong_items': len(bad_rev)}
    (run / 'final_summary.json').write_text(json.dumps(summ, ensure_ascii=False, indent=1), encoding='utf-8')
    print(json.dumps(summ, ensure_ascii=False))
    if todo and len(no_ans) == len(todo):
        sys.exit(f'yesno: 판정 모델이 물어본 {len(todo)}건에 하나도 답하지 않아 모두 후보로 내렸습니다')


if __name__ == '__main__':
    main()
