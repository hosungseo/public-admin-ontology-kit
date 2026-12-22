"""Schema-swappable tagging frame (pilot).

Same source text, same verification; only the schema file changes.
  python3 schematag.py --schema ../schemas/x.json --rows rows.jsonl --out DIR [--limit N]
Pipeline: first model (schema routing.first, no tools, batch) -> schema check + verbatim quote guard + min quote length (code)
          -> Jev agreement score (row level) -> escalate model only for check failures (and Jev < threshold if routing.retry_low_jev)
          -> grade (adopted / candidate / rejected / no_extraction_unverified).
Cache key = row id + sha256(compiled prompt, row schema, models, judge, frame version, text): rerun tags only changed clauses.
v0.5: Jev is scored per item (item_jevs; row jev = min, grade adopted only if every item adopted, graph Tag nodes use the item grade);
      fix_format never repairs quotes containing an ellipsis; reverify also rejects keys outside the item schema;
      normalized cache key (FRAME_KEY_VER 0.5) with automatic fallback to the v0.4 / v0.3 keys (deviation from the design, which made
      legacy lookup opt-in: production caches depend on it) and --migrate-cache to re-append them under the new key;
      reserve()/settle() budget reservation before every paid step (first model, escalation, Jev); jev_usd counted in the run total.
      Row ids are used as given (the engine registry coordinate); canon_id lowercasing from the design is intentionally NOT implemented.
LLM helpers come from llm_min.py (vendored, no import outside this repo). Keys: see lanes.py / llm_min.py.
"""
import argparse, hashlib, json, os, random, re, sys, threading, time
try:
    import fcntl
except ImportError:
    fcntl = None  # type: ignore[assignment]
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
import llm_min as hl  # noqa: E402
import lanes  # noqa: E402

_REPO_ROOT = Path(__file__).resolve().parent.parent
_DEFAULT_LEDGER = (_REPO_ROOT / 'runs' / 'spend_ledger.jsonl'
                   if (_REPO_ROOT / 'schemas').is_dir()
                   else Path.cwd() / 'runs' / 'spend_ledger.jsonl')
LEDGER = Path(os.environ.get('SCHEMATAG_LEDGER') or _DEFAULT_LEDGER)
TASK_OG_CAP, OG_FLOOR, UP_DAY_KRW = 15.0, 3.0, 5000
MAX_ERROR_LOGS = 20


class _ExtractError(RuntimeError):
    """Raised when all extraction attempts for a batch fail (prevents cache poisoning). `usd` = cost already billed."""
    usd = 0.0


class CircuitBreaker:
    """Thread-safe circuit breaker for unattended batch tagging runs.

    Trips on fatal errors (auth/config/4xx), `max_same` consecutive identical errors,
    or `max_consecutive` consecutive errors of any kind, applying exponential backoff
    before tripping and capping stderr error log volume.
    """

    def __init__(self, max_consecutive=5, max_same=3, max_logs=MAX_ERROR_LOGS, sleep_fn=time.sleep):
        self.max_consecutive = max(1, int(max_consecutive))
        self.max_same = max(1, min(int(max_same), self.max_consecutive))
        self.max_logs = max(1, int(max_logs))
        self._sleep = sleep_fn
        self._lock = threading.Lock()
        self.consecutive = 0
        self.same_count = 0
        self.last_sig = None
        self.tripped = False
        self.trip_reason = ''
        self.total_errors = 0
        self.logged = 0
        self.suppressed = 0

    def record_ok(self):
        with self._lock:
            self.consecutive = 0
            self.same_count = 0
            self.last_sig = None

    def record_error(self, exc, fatal=False):
        sig = f'{type(exc).__name__}:{str(exc)[:160]}'
        backoff = 0.0
        with self._lock:
            self.total_errors += 1
            self.consecutive += 1
            if sig == self.last_sig:
                self.same_count += 1
            else:
                self.last_sig = sig
                self.same_count = 1
            if self.logged < self.max_logs:
                self.logged += 1
                print(f'batch error ({self.consecutive}): {sig}', file=sys.stderr, flush=True)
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
        if backoff > 0 and self._sleep is not None:
            self._sleep(backoff)

    def summary(self):
        with self._lock:
            return {
                'tripped': self.tripped,
                'reason': self.trip_reason,
                'total_errors': self.total_errors,
                'suppressed_logs': self.suppressed,
            }


def ledger(add_og=0.0, add_up=0.0, run=''):
    """Cross-process append-only spend ledger (flock). Returns (task OpenGateway USD, Upstage KRW today)."""
    day = time.strftime('%Y-%m-%d')
    with LOCK_LEDGER:
        Path(LEDGER).parent.mkdir(parents=True, exist_ok=True)
        with open(LEDGER, 'a+', encoding='utf-8') as f:
            if fcntl is not None:
                fcntl.flock(f, fcntl.LOCK_EX)
            if add_og or add_up:
                f.write(json.dumps({'t': round(time.time()), 'day': day, 'og': add_og, 'up_krw': add_up * lanes.KRW_PER_USD, 'run': run}) + '\n'); f.flush()
            f.seek(0); og = up = 0.0
            for l in f:
                try:
                    d = json.loads(l)
                except ValueError:
                    continue
                og += d.get('og', 0); up += d.get('up_krw', 0) if d.get('day') == day else 0
            if fcntl is not None:
                fcntl.flock(f, fcntl.LOCK_UN)
    return og, up


LOCK_LEDGER = threading.Lock()


def call_model(spec, text):
    """Route a 'model' spec: og:/upstage: -> HTTP lanes, else Claude CLI 'model:effort'."""
    if spec.startswith(('og:', 'upstage:', 'oai:')):
        return lanes.call_api(spec, text)
    m, e = spec.split(':'); return hl.call(m, e, text)


def fix_format(item, text, fields):
    """Code repair of common format slips (seen with Solar): wrapped quotes/brackets around a verbatim quote,
    a single item object instead of {'items': [...]}, enum-ish whitespace. Only repairs when the result is verbatim."""
    if isinstance(item, dict) and 'items' not in item and fields & set(item):
        one = dict(item); item.clear(); item['items'] = [one]
    its = item.get('items') if isinstance(item, dict) else None
    if not isinstance(its, list):
        return
    for it in its:
        if not isinstance(it, dict):
            continue
        for f in fields:
            q = it.get(f)
            if isinstance(q, str) and q not in text:
                # An ellipsis marks an omission: never repair such a quote (it fails the verbatim guard unless verbatim already).
                if '…' in q or '..' in q:
                    continue
                w = q.strip(' "\'[]「」『』“”‘’').strip()  # wrappers only, no dots
                cands = [q.strip(), w]
                if w.endswith('.') and not w.endswith('..'):
                    cands.append(w[:-1].rstrip())  # exactly one trailing period
                for c in cands:
                    if c and c in text:
                        it[f] = c; break
        for k, v in list(it.items()):
            if isinstance(v, str) and k not in fields:
                it[k] = v.strip()


SPAN_SEP = ' / '
MIN_SPAN = 4  # shorter joined pieces match the source by chance


def quote_spans(q, text):
    """Pieces of a quote joined with ' / '; a quote that is verbatim as a whole (or has no joiner) is one piece."""
    return [q] if q in text or SPAN_SEP not in q else [p.strip() for p in q.split(SPAN_SEP)]


def bad_quotes(item, fields, text, joined=None):
    """Quotes that are not verbatim in the text. Only the `joined` field may link several verbatim pieces with ' / '."""
    bad = [q for q in hl.quotes(item, fields - {joined}) if q and q not in text]
    for q in hl.quotes(item, {joined} & fields):
        spans = quote_spans(q, text)
        if q and any(p not in text or (len(spans) > 1 and len(p) < MIN_SPAN) for p in spans):
            bad.append(q)
    return bad


def extract(spec, prompt, schema, fields, batch, joined=None):
    """llm_min-style extract with a pluggable model route (same checks: schema, verbatim quotes)."""
    payload = {f'N{i}': {k: v for k, v in r.items() if k != 'id'} for i, r in enumerate(batch, 1)}
    text = (prompt + '\n\n결과는 {"N1": 항목, "N2": 항목, ...} 형태의 JSON 객체 하나로만 답한다. 키는 N 번호만 쓴다.\n\n'
            + json.dumps(payload, ensure_ascii=False))
    values, usd, last_exc = None, 0.0, None
    for attempt in range(2):
        try:
            raw, u = call_model(spec, text); usd += u or 0
            values = hl.repair(raw, len(batch)); break
        except lanes.FatalLaneError as exc:
            exc.usd = usd
            raise
        except Exception as exc:
            last_exc = exc; usd += getattr(exc, 'usd', 0) or 0
            if attempt == 0:
                time.sleep(0.5)
            continue
    if values is None:
        err = _ExtractError(f'{type(last_exc).__name__}: {last_exc}'); err.usd = usd
        raise err from last_exc
    out = []
    for i, r in enumerate(batch, 1):
        item = values.get(f'N{i}')
        if item is None:
            out.append({'id': r['id'], 'status': 'missing', 'item': None}); continue
        fix_format(item, r['text'], fields)
        if err := hl.check(schema, item):
            out.append({'id': r['id'], 'status': 'schema_fail', 'item': item, 'error': err}); continue
        bad = bad_quotes(item, fields, r['text'], joined)
        out.append({'id': r['id'], 'status': 'guard_fail' if bad else 'valid', 'item': item, **({'bad_quotes': bad} if bad else {})})
    return out, usd


PROVISO = re.compile(r'다만[,，]|제외한다|그러하지 아니하다|예외로 한다|그러하지 않는다|적용하지 아니한다')
SEG_SPLIT = re.compile(r'(?=[①-⑳])|(?<=\n)|(?=\s\d{1,2}\.\s)')
PAREN = re.compile(r'\([^()]*\)')
WORD = re.compile(r'[가-힣]{2,}')


def _blank_parens(t):
    """Replace parenthesised text with spaces (same length) so '(…은 제외한다)' is not a proviso."""
    while PAREN.search(t):
        t = PAREN.sub(lambda m: ' ' * len(m.group(0)), t)
    return t


def proviso_missed(text, quote, item=None, cfg=None):
    """True when the paragraph/item (항·호) holding the quote has a proviso sentence the item ignores.
    Carbon EGM review 3, narrowed by audit (2026-12-10): parenthetical '제외한다' is not a proviso; a quote that starts
    at/after a proviso marker in its own sentence IS the proviso; the proviso sentence must mention the item's key words
    (cfg['keys'] field values) or, for cfg['require_regex'], match it. cfg None -> no keyword filter (penalty)."""
    if not quote or quote not in text:
        return False
    i = text.index(quote)
    pos, seg_a, seg = 0, 0, text
    for g in SEG_SPLIT.split(text):
        if pos <= i < pos + len(g):
            seg_a, seg = pos, g; break
        pos += len(g)
    plain = _blank_parens(seg)
    qa, qb = i - seg_a, i - seg_a + len(quote)
    hits = []
    for m in PROVISO.finditer(plain):
        # sentence holding the marker
        s0 = max(plain.rfind('. ', 0, m.start()) + 2, 0) if plain.rfind('. ', 0, m.start()) >= 0 else 0
        e0 = plain.find('.', m.end()); e0 = len(plain) if e0 < 0 else e0 + 1
        if qa < e0 and qb > s0:   # quote overlaps the proviso sentence: the item is about the proviso itself
            return False
        hits.append(seg[s0:e0])
    if not hits:
        return False
    if not cfg:
        return True
    words = set()
    for k in cfg.get('keys', []):
        words |= {w for w in WORD.findall(str((item or {}).get(k, ''))) if w not in ('의무', '임의', '기타', '또는') and w not in cfg.get('stop', [])}
    rx = re.compile(cfg['require_regex']) if cfg.get('require_regex') else None
    for h in hits:
        if words and any(w in h for w in words):
            return True
        if rx and rx.search(h):
            return True
    return False


def proviso_missed_joined(text, quote, item=None, cfg=None):
    """proviso_missed() for quotes joined with ' / ': a piece that quotes the proviso itself clears the item."""
    spans = quote_spans(quote, text)
    if len(spans) > 1 and any(PROVISO.search(_blank_parens(p)) for p in spans):
        return False
    return any(proviso_missed(text, p, item, cfg) for p in spans)


def _extract_subquote_fields(schema_spec):
    """Collect subquote field names from top-level `subquotes` and declarative `guards.required_subquotes`."""
    out = set()
    sq = schema_spec.get('subquotes') or {}
    if isinstance(sq, dict):
        for cfg in sq.values():
            if isinstance(cfg, dict) and cfg.get('field'):
                out.add(str(cfg['field']).strip())
    guards = schema_spec.get('guards') or {}
    if isinstance(guards, dict):
        rsq = guards.get('required_subquotes')
        if isinstance(rsq, dict):
            for cfg in rsq.values():
                if isinstance(cfg, str) and cfg.strip():
                    out.add(cfg.strip())
                elif isinstance(cfg, dict) and cfg.get('field'):
                    out.add(str(cfg['field']).strip())
        elif isinstance(rsq, list):
            for entry in rsq:
                if isinstance(entry, str) and entry.strip():
                    out.add(entry.strip())
                elif isinstance(entry, dict) and entry.get('field'):
                    out.add(str(entry['field']).strip())
    return out


def compile_schema(s):
    """Schema file -> (prompt text, JSON Schema for one row's answer)."""
    props, req, lines = {}, [], []
    for name, f in s['fields'].items():
        if f['type'] == 'enum':
            props[name] = {'type': 'string', 'enum': f['enum']}
        elif f['type'] == 'array':
            props[name] = {'type': 'array', 'items': f.get('items', {'type': 'string'})}
        elif f['type'] in ('boolean', 'integer', 'number'):
            props[name] = {'type': f['type']}
        else:
            props[name] = {'type': 'string'}
        if f.get('required'):
            req.append(name)
        opts = f" 값: {' | '.join(f['enum'])}" if f['type'] == 'enum' else (
            f" 배열 원소 값: {' | '.join(f['items']['enum'])}" if f['type'] == 'array' and isinstance(f.get('items'), dict) and 'enum' in f['items'] else ''
        )
        lines.append(f"- {name}: {f['desc']}{opts}{' (필수)' if f.get('required') else ''}")
    ev = s['evidence']
    props[ev['field']] = {'type': 'string'}
    req.append(ev['field'])
    lines.append(f"- {ev['field']}: 근거 인용. {ev['rule']}. 고치거나 줄이지 않는다 (필수)")
    item = {'type': 'object', 'required': req, 'properties': props}
    row_schema = {'type': 'object', 'required': ['items'], 'properties': {'items': {'type': 'array', 'items': item}}}
    prompt = (f"과제: {s['title']}\n{s['instructions']}\n각 원문마다 {{\"items\": [항목, ...]}}로 답한다. "
              f"한 조문에 여러 건이면 항목을 여러 개 둔다.\n항목 칸:\n" + '\n'.join(lines))
    guards = s.get('guards')
    if isinstance(guards, dict) and guards:
        g_hints = []
        if guards.get('min_quote_chars') is not None or guards.get('max_quote_chars') is not None:
            mn = guards.get('min_quote_chars', ev.get('min_len', 1))
            mx = guards.get('max_quote_chars', '')
            g_hints.append(f"- 인용 길이({ev['field']}): 최소 {mn}자" + (f", 최대 {mx}자 이내" if mx else ""))
        if guards.get('forbid_section_headers'):
            hdrs = ', '.join(str(x) for x in guards['forbid_section_headers'])
            g_hints.append(f"- 금지 구간(인용 불가): {hdrs}")
        if guards.get('max_items_per_unit') is not None:
            miu = guards['max_items_per_unit']
            lim = miu.get('max', 1) if isinstance(miu, dict) else miu
            g_hints.append(f"- 단위당 최대 추출 항목 수: {lim}건")
        if guards.get('required_subquotes'):
            sqs = sorted(_extract_subquote_fields({'guards': guards}))
            if sqs:
                g_hints.append(f"- 필수 원문 서브쿼트(원문·{ev['field']} 내 원형 그대로 복사): {', '.join(sqs)}")
        if guards.get('modal_preservation_rules'):
            g_hints.append("- 법적 의무·양태 보존 규칙(modal_preservation_rules): 원문의 법정 의무('~하여야 함/해야 함')를 임의 표현('~하실 수 있습니다/하시면 됩니다')으로 약화 금지")
        if g_hints:
            prompt += "\n[자동 가드 규격]\n" + "\n".join(g_hints)
    return prompt, row_schema


def apply_postrules(items, rules, ev_f='q', text='', jev_fn=None, notes_out=None):
    """Apply schema postrules (drop_unless, drop_if, set_if, jev_recheck, dedupe, merge_alternatives) to items."""
    keep = []
    notes = notes_out if notes_out is not None else []
    hit = lambda it, c: (not _hit(it, c)) if c.get('negate') else _hit(it, c)
    # An omitted optional field counts as '' (models leave empty fields out).
    _hit = lambda it, c: (c.get('equals') is None or it.get(c['field'], '' if c['equals'] == '' else None) == c['equals']) and \
        (c.get('regex') is None or re.search(c['regex'], str(it.get(c['field'], '')))) and \
        (c.get('max_len') is None or len(str(it.get(c['field'], ''))) > c['max_len'])
    for n, it_orig in enumerate(items):
        it = dict(it_orig)
        drop = False
        for ru in (rules or []):
            if ru['type'] == 'drop_unless' and not re.search(ru['regex'], str(it.get(ru['field'], ''))):
                notes.append(f"drop_unless#{n}:{ru['field']}"); drop = True; break
            if ru['type'] == 'drop_if' and hit(it, ru):
                notes.append(f"drop#{n}:{ru['field']}"); drop = True; break
            if ru['type'] == 'set_if' and all(hit(it, c) for c in ru['when']):
                notes.append(f"set#{n}:{ru['set']}"); it.update(ru['set'])
            if ru['type'] == 'jev_recheck' and jev_fn is not None and all(hit(it, c) for c in ru['when']):
                sc = jev_fn(ru['question'], text, it)
                notes.append(f"recheck#{n}:{sc}")
                if sc is not None and sc < ru['below']:
                    it.update(ru['set'])
        if not drop:
            keep.append(it)
    for ru in (rules or []):
        if ru['type'] == 'dedupe':
            seen_d, uniq = set(), []
            for it in keep:
                k = json.dumps(it, ensure_ascii=False, sort_keys=True)
                if k in seen_d:
                    notes.append('dedupe'); continue
                seen_d.add(k); uniq.append(it)
            keep = uniq
        if ru['type'] == 'merge_alternatives':
            merged, seen = [], {}
            for it in keep:
                k = (it.get(ru['group_by']), it.get('cited_article'))
                if k in seen and it.get('sanction') in ru['parts'] and seen[k].get('sanction') in ru['parts'] and '또는' in str(it.get(ev_f, '')) + str(seen[k].get(ev_f, '')):
                    a = seen[k]; a['sanction'] = ru['merged']
                    a['max_amount'] = ' 또는 '.join(x for x in (a.get('max_amount'), it.get('max_amount')) if x)
                    notes.append('merge_alternatives'); continue
                seen[k] = it; merged.append(it)
            keep = merged
    return keep


FRAME_KEY_VER = '0.5'


class _Stop(Exception):
    """Budget reservation failed: the affected rows are not cached so the next run retries them."""


def _load_citation_guard():
    repo_root = str(Path(__file__).resolve().parent.parent)
    if repo_root not in sys.path:
        sys.path.insert(0, repo_root)
    from governance import citation_guard as _cg
    return _cg


def check_subquotes(items, schema_spec, text, ev_f='q', row_meta=None):
    """Verify schema-declared subquote fields, hardcoded validators, and Plug-in Spec v2 declarative guards."""
    subquotes = schema_spec.get('subquotes') or {}
    errors = []
    if isinstance(subquotes, dict):
        for idx, it in enumerate(items):
            q_val = str(it.get(ev_f) or '')
            for target_f, cfg in subquotes.items():
                if not isinstance(cfg, dict):
                    continue
                sq_f = str(cfg.get('field') or '').strip()
                if not sq_f:
                    continue
                t_val = str(it.get(target_f) or '').strip()
                sq_val = str(it.get(sq_f) or '').strip()
                if t_val and cfg.get('required_when_filled', True):
                    if not sq_val:
                        errors.append(f'$.items[{idx}].{sq_f}: missing mandatory subquote for {target_f}')
                        continue
                    if sq_val not in text:
                        errors.append(f'$.items[{idx}].{sq_f}: subquote not verbatim in text')
                    if cfg.get('must_be_in_q', True) and q_val and sq_val not in q_val:
                        errors.append(f'$.items[{idx}].{sq_f}: subquote not contained in {ev_f}')
    schema_key = str(schema_spec.get('name') or f"{schema_spec.get('schema_id', '')}@{schema_spec.get('version', '')}").strip()
    has_decl_guards = isinstance(schema_spec.get('guards'), dict) and bool(schema_spec['guards'])
    if schema_key or has_decl_guards:
        try:
            _cg = _load_citation_guard()
            for idx, it in enumerate(items):
                for iss in _cg.validate_schema_item(
                    schema_key,
                    it,
                    text,
                    items_in_row=items,
                    schema_spec=schema_spec,
                    row_meta=row_meta,
                ):
                    msg = f"$.items[{idx}].{iss['field']}: [{iss['code']}] {iss['detail']}"
                    if msg not in errors:
                        errors.append(msg)
        except ImportError:
            pass
    return errors


def load_cache(path):
    """Read cache.jsonl under a shared flock; skip torn lines (no trailing newline / bad JSON)."""
    cache = {}
    if not Path(path).exists():
        return cache
    with open(path, 'r', encoding='utf-8') as f:
        if fcntl is not None:
            fcntl.flock(f, fcntl.LOCK_SH)
        for l in f:
            if not l.endswith('\n'):
                continue
            try:
                d = json.loads(l); cache[d['key']] = d
            except (ValueError, KeyError, TypeError):
                continue
        if fcntl is not None:
            fcntl.flock(f, fcntl.LOCK_UN)
    return cache


def main():
    for _s in (sys.stdin, sys.stdout, sys.stderr):  # Korean Windows pipes default to CP949
        getattr(_s, 'reconfigure', lambda **_: None)(encoding='utf-8')
    ap = argparse.ArgumentParser()
    ap.add_argument('--schema', required=True); ap.add_argument('--rows', required=True); ap.add_argument('--out', required=True)
    ap.add_argument('--limit', type=int); ap.add_argument('--batch', type=int, default=8); ap.add_argument('--par', type=int, default=16)
    ap.add_argument('--run-tag', default='', help='label only (not in cache key since v0.4)'); ap.add_argument('--variance-tag', default='', help='put in cache key to force an independent repeat run')
    ap.add_argument('--no-jev', action='store_true', help='skip the Jev agreement score (one-key mode; all items graded candidate)')
    ap.add_argument('--grade-only', action='store_true', help='no model calls; grade cached rows, others not_run')
    ap.add_argument('--migrate-cache', action='store_true', help='re-append records found only under the v0.4/v0.3 key under the v0.5 key, then continue')
    ap.add_argument('--first'); ap.add_argument('--escalate'); ap.add_argument('--key-escalate', help='escalate model name used only in the cache key (keep cache when the escalate model changes)')
    ap.add_argument('--max-consecutive-errors', type=int, default=5, help='abort unattended batch run after N consecutive batch errors (same-error threshold <= 3)')
    a = ap.parse_args()
    s = json.loads(Path(a.schema).read_text(encoding='utf-8')); out = Path(a.out); out.mkdir(parents=True, exist_ok=True)
    prompt, row_schema = compile_schema(s)
    (out / 'compiled_prompt.txt').write_text(prompt, encoding='utf-8'); (out / 'compiled_schema.json').write_text(json.dumps(row_schema, ensure_ascii=False, indent=1), encoding='utf-8')
    rows = [json.loads(l) for l in open(a.rows, encoding='utf-8') if l.strip()][:a.limit]
    R = s['routing']; budget = R['budget_usd']; ev_f = s['evidence']['field']
    subq_fields = _extract_subquote_fields(s)
    fields = {ev_f} | subq_fields
    joined_f = ev_f if s['evidence'].get('multi_span') else None  # evidence.rule asks for ' / ' between separate spans
    M = s.get('models') or {'first': R['first'], 'escalate': R['escalate']}  # 'models'/'model_choice' extras are not part of the key
    first_m = a.first or M['first']; up_m = a.escalate or M['escalate']
    retry_low_jev = R.get('retry_low_jev', False); thr = (s.get('judge') or {}).get('threshold', 0.7)
    guards_block = s.get('guards') if isinstance(s.get('guards'), dict) else {}
    min_q = guards_block.get('min_quote_chars') if guards_block.get('min_quote_chars') is not None else s['evidence'].get('min_len', 15)
    org_fields = s.get('graph', {}).get('org_fields', [])
    JEV_USD = (s.get('judge') or {}).get('cost_usd_est', 0.001)
    allowed_keys = set(row_schema['properties']['items']['items']['properties'])
    key_up = a.key_escalate or up_m
    sha = lambda o, **kw: hashlib.sha256(json.dumps(o, ensure_ascii=False, **kw).encode()).hexdigest()[:16]
    ckey_v03 = lambda text: sha(([s['postrules']] if s.get('postrules') else []) + [prompt, row_schema, first_m, key_up, a.run_tag, retry_low_jev, s.get('judge'), '0.3', text])
    ckey_v04 = lambda text: sha({'postrules': s.get('postrules'), 'prompt': prompt, 'row_schema': row_schema, 'first': first_m,
        'escalate': key_up, 'variance_tag': a.variance_tag, 'retry_low_jev': retry_low_jev, 'judge': s.get('judge'),
        'frame': '0.4', 'text': text}, sort_keys=True)
    def ckey(text):
        obj = {'frame': FRAME_KEY_VER, 'first': first_m, 'escalate': key_up, 'judge': s.get('judge') or {}, 'min_q': min_q,
               'postrules': s.get('postrules') or [], 'prompt': prompt, 'retry_low_jev': bool(retry_low_jev), 'row_schema': row_schema,
               'text': text, 'variance_tag': a.variance_tag or ''}
        if guards_block:
            obj['guards'] = guards_block
        return sha(obj, sort_keys=True, separators=(',', ':'))

    def answered(key):
        """Cache record under key; 'missing' records written by older versions are not answers."""
        x = cache.get(key)
        return x if x and x.get('status') != 'missing' else None

    def cached(r):
        return answered(f"{r['id']}|{ckey(r['text'])}") or answered(f"{r['id']}|{ckey_v04(r['text'])}") or answered(f"{r['id']}|{ckey_v03(r['text'])}")
    cache_f = out / 'cache.jsonl'
    cache = load_cache(cache_f)

    def append_cache(recs):
        """One flock'd append of whole lines (no partial lines under the lock)."""
        if not recs:
            return
        with open(cache_f, 'a', encoding='utf-8') as f:
            if fcntl is not None:
                fcntl.flock(f, fcntl.LOCK_EX)
            f.write(''.join(json.dumps(x, ensure_ascii=False) + '\n' for x in recs)); f.flush()
            if fcntl is not None:
                fcntl.flock(f, fcntl.LOCK_UN)
    migrated = 0
    if a.migrate_cache:
        recs = []
        for r in rows:
            nk = f"{r['id']}|{ckey(r['text'])}"
            if answered(nk):
                continue
            old = answered(f"{r['id']}|{ckey_v04(r['text'])}") or answered(f"{r['id']}|{ckey_v03(r['text'])}")
            if old:
                recs.append({**old, 'key': nk}); cache[nk] = recs[-1]
        append_cache(recs); migrated = len(recs); print(f'migrated {migrated} cache records', flush=True)
    todo = [r for r in rows if not cached(r)]
    if a.grade_only:
        todo = []
    pre_gate_blocked = 0
    has_pre_gate = bool(guards_block.get('pre_gate') or s.get('pre_gate'))
    if has_pre_gate and todo:
        try:
            _cg_pg = _load_citation_guard()
        except ImportError:
            _cg_pg = None
        if _cg_pg is not None:
            kept_todo, pg_recs = [], []
            for r in todo:
                ok_pg, why_pg = _cg_pg.run_pre_gate(s, r)
                if not ok_pg:
                    pre_gate_blocked += 1
                    rec = {
                        'id': r['id'],
                        'status': 'valid',
                        'item': {'items': []},
                        'voters': ['pre_gate'],
                        'pre_gate_blocked': why_pg,
                        'key': f"{r['id']}|{ckey(r['text'])}",
                    }
                    cache[rec['key']] = rec
                    pg_recs.append(rec)
                else:
                    kept_todo.append(r)
            append_cache(pg_recs)
            todo = kept_todo
    print(f'rows {len(rows)} cached {len(rows) - len(todo) - pre_gate_blocked} pre_gate_blocked {pre_gate_blocked} to_tag {len(todo)}', flush=True)
    by_id = {r['id']: r for r in rows}
    spend = {'haiku': 0.0, 'sonnet': 0.0, 'jev_usd': 0.0, 'reserved': 0.0, 'reserved_og': 0.0, 'jev_calls': 0, 'jev_errors': 0, 'stopped_by_budget': 0}
    lock = threading.Lock(); probe = threading.Lock()  # probe: serialize until one batch cost is known
    jev_q = f"과제: {s['title']}. " + str((s.get('judge') or {}).get('question') or '')
    total_usd = lambda: spend['haiku'] + spend['sonnet'] + spend['jev_usd']

    def _led(spec, usd):
        if spec.startswith('og:'): ledger(add_og=usd, run=f'{a.out}|{spec}')
        elif spec.startswith('upstage:'): ledger(add_up=usd, run=f'{a.out}|{spec}')

    def reserve(est, spec=''):
        """Reserve est USD before a paid step. Lock order: thread lock -> LOCK_LEDGER -> file flock (inside ledger())."""
        with lock:
            og = spec.startswith('og:'); up = spec.startswith('upstage:')
            og_total, up_today = ledger() if (og or up) else (0.0, 0.0)
            if total_usd() + spend['reserved'] + est > budget:
                return False
            if og and (og_total + spend['reserved_og'] + est > TASK_OG_CAP or spend.get('low_balance')):
                return False
            if up and up_today >= UP_DAY_KRW:
                return False
            spend['reserved'] += est
            if og: spend['reserved_og'] += est
            return True

    def settle(est, actual, bucket, spec=''):
        """Release a reservation and book the actual cost (ledger only for real OpenGateway/Upstage spend)."""
        if actual > 0:
            _led(spec, actual)  # takes LOCK_LEDGER itself; never called while holding `lock`
        with lock:
            spend['reserved'] -= est
            if spec.startswith('og:'): spend['reserved_og'] -= est
            spend[bucket] += actual

    rules = s.get('postrules', [])

    def _jev_recheck_fn(question, text, it):
        if not reserve(JEV_USD):
            raise _Stop()
        sc = jev_raw(question, text, it)
        settle(JEV_USD, JEV_USD if sc is not None else 0.0, 'jev_usd')
        return sc

    def postrules(r, item, rules=rules):
        """Schema 'postrules' (code checks after validation): delegates to apply_postrules() and records item['_rules']."""
        notes = []
        item['items'] = apply_postrules(item['items'], rules, ev_f=ev_f, text=r['text'], jev_fn=_jev_recheck_fn, notes_out=notes)
        if notes:
            item['_rules'] = notes

    def reverify(r, x):
        """Schema + extra keys + verbatim quote + min length check again after code rules changed values (Carbon review #2)."""
        body = {'items': x['item']['items']}
        if err := hl.check(row_schema, body):
            x['status'] = 'reverify_fail'; x['error'] = err; return False
        for n, it in enumerate(body['items']):
            if extra := set(it) - allowed_keys:  # hl.check ignores additionalProperties
                x['status'] = 'reverify_fail'; x['error'] = f'$.items[{n}]: extra keys {sorted(extra)}'; return False
        bad = bad_quotes(body, fields, r['text'], joined_f)
        if bad or any(len(it.get(ev_f, '')) < min_q for it in body['items']):
            x['status'] = 'reverify_fail'; x['bad_quotes'] = bad; return False
        if sq_errs := check_subquotes(body['items'], s, r['text'], ev_f=ev_f, row_meta=r):
            x['status'] = 'reverify_fail'; x['error'] = '; '.join(sq_errs[:3]); return False
        return True

    def jev_raw(question, text, it):
        try:
            return hl.jev(question, {'text': text, 'context': '추출 항목: ' + json.dumps(it, ensure_ascii=False)})
        except Exception:
            return None

    def jev_items(r, items):
        """Score each item separately (scores kept outside the item dicts). Reserves n_items * JEV_USD first."""
        if not items:
            return []
        if a.no_jev:  # one-key mode: no agreement score, so every item stays 'candidate'
            return [None] * len(items)
        est = len(items) * JEV_USD
        if not reserve(est):
            raise _Stop()
        scores, ok_calls = [], 0
        try:
            for it in items:
                try:
                    sc = hl.jev(jev_q, {'text': r['text'], 'context': '추출: ' + json.dumps({'items': [it]}, ensure_ascii=False)})
                    ok_calls += 1
                    with lock:
                        spend['jev_calls'] += 1
                except RuntimeError as exc:
                    if 'not set' in str(exc):
                        raise lanes.FatalLaneError(str(exc)) from exc
                    sc = None
                    with lock:
                        spend['jev_errors'] += 1
                except Exception:
                    sc = None
                    with lock:
                        spend['jev_errors'] += 1
                scores.append(sc)
        finally:
            settle(est, ok_calls * JEV_USD, 'jev_usd')
        return scores

    def set_jev(r, x):
        scores = jev_items(r, x['item']['items'])
        x['item_jevs'] = scores
        x['jev'] = min(scores) if scores and all(sc is not None for sc in scores) else None

    def low_jev(x):
        sc = x.get('item_jevs') or []
        return bool(x['item']['items']) and any(v is None or v < thr for v in sc)

    breaker = CircuitBreaker(max_consecutive=a.max_consecutive_errors, max_same=min(3, max(1, a.max_consecutive_errors)))

    def work(batch):
        if breaker.tripped:
            return
        try:
            _work(batch)
            breaker.record_ok()
        except lanes.FatalLaneError as e:
            breaker.record_error(e, fatal=True)
        except Exception as e:
            breaker.record_error(e, fatal=False)

    def _work(batch):
        held = False
        if spend.get('n_batches_done', 0) == 0:  # no cost estimate yet: let one batch measure it before the others reserve
            probe.acquire(); held = True
            if spend.get('n_batches_done', 0) > 0:
                probe.release(); held = False
        try:
            with lock:
                spend['batches'] = spend.get('batches', 0) + 1
                check_bal = spend['batches'] % 5 == 1
                if spend.get('low_balance'):
                    spend['stopped_by_budget'] += len(batch); return
            if check_bal and (first_m.startswith('og:') or up_m.startswith('og:')):  # only OpenGateway lanes care about its balance
                try:
                    bal = lanes.og_balance()  # checked only, never written to summaries
                    if bal < OG_FLOOR:
                        with lock:
                            spend['low_balance'] = True; spend['stopped_by_budget'] += len(batch)
                        return
                except Exception:
                    pass
            _tag(batch)
        finally:
            if held:
                probe.release()

    def _tag(batch):
        payload = [{'id': r['id'], 'text': r['text'], 'law': r.get('law', ''), 'art': r.get('art', '')} for r in batch]
        est = spend.get('avg_batch_usd', 0.002)
        if not reserve(est, first_m):
            with lock:
                spend['stopped_by_budget'] += len(batch)
            return
        usd = 0.0
        try:
            h, usd = extract(first_m, prompt, row_schema, fields, payload, joined_f)
        except Exception as e:
            usd = getattr(e, 'usd', 0.0)
            raise
        finally:
            settle(est, usd, 'haiku', first_m)
        with lock:
            n = spend.get('n_batches_done', 0) + 1; spend['n_batches_done'] = n
            spend['avg_batch_usd'] = max(0.0005, (spend.get('avg_batch_usd', 0.002) * (n - 1) + usd * 1.5) / n)  # 1.5x margin
        res, dropped = {}, set()
        for x in h:
            r = by_id[x['id']]
            x['voters'] = [first_m]
            try:
                if x['status'] == 'valid' and any(len(it.get(ev_f, '')) < min_q for it in x['item']['items']):
                    x['status'] = 'short_quote'
                if x['status'] == 'valid':
                    postrules(r, x['item']); reverify(r, x)
                if x['status'] == 'valid':
                    set_jev(r, x)
            except _Stop:
                dropped.add(x['id']); continue
            res[x['id']] = x
        up = [by_id[i] for i, x in res.items() if x['status'] != 'valid' or (retry_low_jev and low_jev(x))]
        if up:
            est2 = max(0.002 * len(up), spend.get('avg_up_usd', 0.0))
            if not reserve(est2, up_m):
                dropped.update(r['id'] for r in up)
                for r in up: res.pop(r['id'], None)
                up = []
        up_err = None
        if up:
            sp, usd2 = [], 0.0
            try:
                sp, usd2 = extract(up_m, prompt, row_schema, fields,
                                   [{'id': r['id'], 'text': r['text'], 'law': r.get('law', ''), 'art': r.get('art', '')} for r in up], joined_f)
            except Exception as e:  # keep the rows the first model answered; raised again after they are saved
                up_err = e; usd2 = getattr(e, 'usd', 0.0)
                for r in up: res.pop(r['id'], None)
            finally:
                settle(est2, usd2, 'sonnet', up_m)
            with lock:
                spend['avg_up_usd'] = (spend.get('avg_up_usd', 0.0) * spend.get('n_up', 0) + usd2) / (spend.get('n_up', 0) + 1); spend['n_up'] = spend.get('n_up', 0) + 1
            for y in sp:
                prev = res[y['id']]
                if y['status'] == 'valid':
                    y['voters'] = [first_m, up_m]; y['haiku_status'] = prev['status']; y['haiku_item'] = prev.get('item'); y['haiku_jev'] = prev.get('jev')
                    y['agree'] = prev.get('item') == y['item']
                    try:
                        postrules(by_id[y['id']], y['item']); reverify(by_id[y['id']], y)
                        if y['status'] == 'valid':
                            set_jev(by_id[y['id']], y)
                    except _Stop:
                        dropped.add(y['id']); res.pop(y['id'], None); continue
                    res[y['id']] = y
                else:
                    prev['sonnet_status'] = y['status']
        # A row the model skipped is not an answer: leave it uncached (not_run) so the next run asks again.
        skipped = [i for i, x in res.items() if x['status'] == 'missing' or (x['status'] != 'valid' and x.get('sonnet_status') == 'missing')]
        for i in skipped: res.pop(i)
        recs = []
        for i, x in res.items():
            x['key'] = f"{i}|{ckey(by_id[i]['text'])}"; recs.append(x)
        with lock:
            for x in recs: cache[x['key']] = x
            spend['stopped_by_budget'] += len(dropped)
            append_cache(recs)  # lock -> file flock only
        if up_err is not None:
            raise up_err
        if skipped and not recs:
            raise _ExtractError(f'model answered none of the {len(skipped)} rows')

    t0 = time.time()
    with ThreadPoolExecutor(a.par) as ex:
        list(ex.map(work, [todo[i:i + a.batch] for i in range(0, len(todo), a.batch)]))
    if breaker.suppressed:
        print(f'schematag: suppressed {breaker.suppressed} additional batch error lines', file=sys.stderr, flush=True)
    if breaker.tripped:
        print(f'schematag: circuit breaker tripped ({breaker.trip_reason})', file=sys.stderr, flush=True)
    # grade + graph
    nodes, edges, results = {}, [], []
    for r in rows:
        x = cached(r)
        if not x:
            results.append({'id': r['id'], 'grade': 'not_run'}); continue
        if x['status'] == 'valid' and isinstance(x.get('item'), dict):
            x = dict(x)
            if s.get('graderules'):  # code-only rules applied at grade time: not in the cache key, so old caches stay valid
                x['item'] = json.loads(json.dumps(x['item'])); n0 = len(x['item']['items'])
                postrules(r, x['item'], rules=s['graderules'])
                if len(x['item']['items']) != n0:
                    x.pop('item_jevs', None)
            reverify(r, x)  # cached rows are re-checked at grade time too (no model call)
        ok = x['status'] == 'valid'
        items = (x.get('item') or {}).get('items', []) if ok else []
        rule_notes = x['item'].get('_rules') if isinstance(x.get('item'), dict) else None
        j = x.get('jev')
        ije = x.get('item_jevs')
        if not (isinstance(ije, list) and len(ije) == len(items)):
            ije = [j] * len(items)  # old caches: row-level score only
        igr = ['adopted' if (sc is not None and sc >= thr) else 'candidate' for sc in ije]
        pflag = [proviso_missed_joined(r['text'], it.get(s['evidence']['field'], ''), it, s.get('proviso_guard', {'keys': []}) if s.get('proviso_guard') is not None else None) for it in items]
        igr = ['candidate' if pf else g for g, pf in zip(igr, pflag)]  # proviso guard (code, no model call)
        grade = 'rejected' if not ok else 'no_extraction_unverified' if not items else 'adopted' if all(g == 'adopted' for g in igr) else 'candidate'
        results.append({'id': r['id'], 'law': r.get('law', ''), 'art': r.get('art', ''), 'grade': grade, 'status': x['status'],
                        'voters': x.get('voters'), 'jev': j, 'jev_error': bool(items) and ok and j is None, 'items': items,
                        'item_grades': igr, 'item_jevs': ije, **({'proviso_missed': pflag} if any(pflag) else {}), **({'rules': rule_notes} if rule_notes else {})})
        if grade in ('adopted', 'candidate'):
            src = f"src:{r['id']}"; nodes[src] = {'id': src, 'type': 'SourceClause', 'work': r['id'].split('@')[0], 'law': r.get('law', ''), 'art': r.get('art', ''), 'valid_from': r['id'].split('@')[-1], 'asof': (s.get('scope') or {}).get('asof')}
            has_gm = bool((guards_block.get('graph_mapping') or s.get('graph_mapping')))
            _cg_mod = None
            if has_gm:
                try:
                    _cg_mod = _load_citation_guard()
                except ImportError:
                    _cg_mod = None
            for n, it in enumerate(items, 1):
                tid = f"{s['schema_id']}@{s['version']}:{r['id']}#{n}"
                own = {'id': tid, 'type': 'Tag', 'schema': f"{s['schema_id']}@{s['version']}", 'grade': igr[n - 1]}
                nodes[tid] = {**own, **{k: v for k, v in it.items() if k not in own}}  # item fields never replace node keys
                edges.append({'from': tid, 'rel': 'EVIDENCED_BY', 'to': src, 'quote': it.get(ev_f)})
                for fld in org_fields:
                    if it.get(fld):
                        aid = f"org:{it[fld]}"; nodes.setdefault(aid, {'id': aid, 'type': 'Org', 'name': it[fld]})
                        edges.append({'from': tid, 'rel': 'HANDLED_BY', 'field': fld, 'to': aid})
                if _cg_mod is not None:
                    for mp in _cg_mod.resolve_graph_mapping(it, s, row_meta=r):
                        ref_id = mp['target_key']
                        nodes.setdefault(ref_id, {
                            'id': ref_id,
                            'type': 'StatuteRef',
                            'unit_key': mp['unit_key'],
                            'human_key': mp['human_key'],
                            'law': mp['law_name'],
                            'art': mp['article'],
                        })
                        edges.append({'from': tid, 'rel': mp['relation'], 'to': ref_id, 'source': mp['source']})
    with open(out / 'results.jsonl', 'w', encoding='utf-8') as f:
        for x in results: f.write(json.dumps(x, ensure_ascii=False) + '\n')
    with open(out / 'graph.jsonl', 'w', encoding='utf-8') as f:
        for n in nodes.values(): f.write(json.dumps({'node': n}, ensure_ascii=False) + '\n')
        for e in edges: f.write(json.dumps({'edge': e}, ensure_ascii=False) + '\n')
    from collections import Counter
    summ = {'schema': f"{s['schema_id']}@{s['version']}", 'rows': len(rows), 'tagged_now': len(todo), 'pre_gate_blocked': pre_gate_blocked, 'seconds': round(time.time() - t0),
            'grades': Counter(x['grade'] for x in results), 'status': Counter(x.get('status') for x in results),
            'item_grades': Counter(g for x in results for g in x.get('item_grades', [])),
            'tags': sum(len(x.get('items', [])) for x in results if x['grade'] in ('adopted', 'candidate')),
            'models': {'first': first_m, 'escalate': up_m, 'run_tag': a.run_tag}, 'gates': {k: g.log[-5:] for k, g in lanes.GATES.items()},
            'lane_usage': lanes.USAGE, 'circuit_breaker': breaker.summary(),
            'spend_usd_this_run': {k: round(v, 4) if isinstance(v, float) else v for k, v in spend.items()}}
    (out / 'summary.json').write_text(json.dumps(summ, ensure_ascii=False, indent=1), encoding='utf-8'); print(json.dumps(summ, ensure_ascii=False))
    return summ


def exit_code(summ):
    """2 when the breaker stopped the run or errors left every row untagged, so an unattended pipeline does not go on."""
    cb = summ['circuit_breaker']
    return 2 if cb['tripped'] or (cb['total_errors'] and set(summ['grades']) == {'not_run'}) else 0


if __name__ == '__main__':
    sys.exit(exit_code(main()))
