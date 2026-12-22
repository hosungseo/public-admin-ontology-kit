"""API model lanes for schematag (OpenGateway, Upstage) with adaptive concurrency.

Model spec strings (schema "models" field):
  og:<provider/model>        OpenGateway chat completions (cost from usage.cost)
  upstage:<model>            Upstage chat completions (cost estimated from tokens)
  oai:<model>                any OpenAI-compatible endpoint: OPENAI_API_KEY, OPENAI_BASE_URL (default api.openai.com/v1)
  claude-haiku-5-5:low       Claude CLI via llm_min.call (kept for compatibility; not used in bulk runs)
Keys come from environment variables OG_API_KEY / UPSTAGE_API_KEY and are never printed.
"""
import json, os, random, re, threading, time, urllib.error, urllib.request
_lock = threading.Lock()
from pathlib import Path

SYSTEM = "주어진 원문만 근거로 규칙에 따라 JSON으로 응답한다. 도구를 사용하지 않는다."
OG_BASE = 'https://apis.opengateway.ai/v1'
UP_BASE = 'https://api.upstage.ai/v1'
UP_USD_PER_MTOK = (0.10, 0.40)  # solar-mini-4-5 list price (aggregators; promo 0.01/0.04 not assumed) -> daily KRW cap is conservative
KRW_PER_USD = 1400


class FatalLaneError(RuntimeError):
    """Non-retryable lane error (missing API key or HTTP 400/401/403/404)."""


def _key(var):
    v = os.environ.get(var)
    if not v:
        raise FatalLaneError(f'{var} not set')
    return v.strip()


class RateLimited(Exception):
    pass


class Gate:
    """AIMD concurrency gate: halve on 429/529, +1 after `grow_after` consecutive successes."""

    MAX_LOG = 200

    def __init__(self, start, lo=6, hi=32, grow_after=4):
        self.limit, self.lo, self.hi, self.grow_after = start, lo, hi, grow_after
        self.inflight, self.ok_run, self.cv = 0, 0, threading.Condition()
        self.log = []

    def __enter__(self):
        with self.cv:
            while self.inflight >= self.limit:
                self.cv.wait()
            self.inflight += 1

    def __exit__(self, *a):
        with self.cv:
            self.inflight -= 1
            self.cv.notify_all()

    def _append_log(self, entry):
        self.log.append(entry)
        if len(self.log) > self.MAX_LOG:
            del self.log[:-self.MAX_LOG]

    def ok(self):
        with self.cv:
            self.ok_run += 1
            if self.ok_run >= self.grow_after and self.limit < self.hi:
                self.limit += 1; self.ok_run = 0; self._append_log((round(time.time()), 'up', self.limit))

    def throttled(self):
        with self.cv:
            self.limit = max(self.lo, self.limit // 2); self.ok_run = 0
            self._append_log((round(time.time()), 'down', self.limit))


# One queue/concurrency gate per model.
START = {'og:deepseek/deepseek-v4.1-flash-eco': (24, 48), 'og:z-ai/glm-5.3-flash': (24, 48),
         'og:qwen/qwen4-35b-a3b': (48, 96), 'upstage:solar-mini-4-5': (8, 64)}
GATES = {}


def gate_for(spec):
    with _lock:
        if spec not in GATES:
            st, hi = START.get(spec, (6, 24)); GATES[spec] = Gate(st, hi=hi, grow_after=8 if spec.startswith('upstage') else 4)
        return GATES[spec]
USAGE = {'og_usd': 0.0, 'upstage_usd_est': 0.0, 'calls': 0, 'throttled': 0, 'errors': 0}


def _post(url, key, body, timeout=300):
    req = urllib.request.Request(url, json.dumps(body, ensure_ascii=False).encode(),
                                 {'Content-Type': 'application/json', 'Authorization': f'Bearer {key}'})
    try:
        return json.loads(urllib.request.urlopen(req, timeout=timeout).read())
    except urllib.error.HTTPError as e:
        if e.code in (429, 529, 503):
            raise RateLimited(e.code)
        if e.code in (400, 401, 403, 404):
            raise FatalLaneError(f'HTTP {e.code} from {url}') from e
        raise


def _parse(msg):
    msg = re.sub(r"\A```(?:json)?\s*|\s*```\Z", "", (msg or '').strip(), flags=re.I)
    try:
        return json.loads(msg)
    except json.JSONDecodeError:
        m = re.search(r'\{.*\}', msg, re.S)
        if not m:
            raise ValueError(f'No JSON object found in lane response: {msg[:120]!r}')
        return json.loads(m.group(0))


def call_api(spec, text):
    """Returns (parsed json, usd). Retries throttling with backoff while shrinking the gate."""
    prov, model = spec.split(':', 1)
    gate = gate_for(spec)
    if prov == 'og':
        url, key = OG_BASE, _key('OG_API_KEY')
    elif prov == 'oai':
        url, key = os.environ.get('OPENAI_BASE_URL', 'https://api.openai.com/v1').rstrip('/'), _key('OPENAI_API_KEY')
    else:
        url, key = UP_BASE, _key('UPSTAGE_API_KEY')
    body = {'model': model, 'messages': [{'role': 'system', 'content': SYSTEM}, {'role': 'user', 'content': text}],
            'response_format': {'type': 'json_object'}, 'temperature': 0}
    for attempt in range(8):
        try:
            with gate:
                d = _post(url + '/chat/completions', key, body)
        except RateLimited:
            gate.throttled()
            with _lock:
                USAGE['throttled'] += 1
            time.sleep(min(60.0, (2 ** attempt) + random.uniform(0.5, 1.5))); continue
        except Exception:
            with _lock:
                USAGE['errors'] += 1
            raise
        gate.ok()
        u = d.get('usage') or {}
        if prov in ('og', 'oai'):
            usd = float(u.get('cost') or 0)  # OpenAI-compatible endpoints without usage.cost report 0
        else:
            usd = (u.get('prompt_tokens', 0) * UP_USD_PER_MTOK[0] + u.get('completion_tokens', 0) * UP_USD_PER_MTOK[1]) / 1e6
        with _lock:
            USAGE['calls'] += 1
            USAGE['upstage_usd_est' if prov == 'upstage' else 'og_usd'] += usd
        choices = d.get('choices') if isinstance(d, dict) else None
        if not choices or not isinstance(choices, list) or not isinstance(choices[0], dict):
            with _lock:
                USAGE['errors'] += 1
            err = ValueError(f'Lane returned no choices: {str(d)[:160]}')
            err.usd = usd
            raise err
        try:
            return _parse((choices[0].get('message') or {}).get('content')), usd
        except Exception as exc:
            exc.usd = usd  # an unreadable reply is billed too
            raise
    with _lock:
        USAGE['errors'] += 1
    raise RuntimeError('throttled out')


def og_balance():
    req = urllib.request.Request(OG_BASE + '/credits', headers={'Authorization': f"Bearer {_key('OG_API_KEY')}"})
    return float(json.loads(urllib.request.urlopen(req, timeout=30).read())['available_balance'])
