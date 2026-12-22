"""Pluggable yes/no judge models for the audit step.

Pick a judge with AUDIT_JUDGE (gemini | claude | solar). If unset, the first judge whose
API key is present is used, in that order. Model names can be overridden per judge.

  judge    key env var          model env var (default)
  gemini   GEMINI_API_KEY       GEMINI_MODEL   (gemini-2.5-flash)
  claude   ANTHROPIC_API_KEY    CLAUDE_MODEL   (claude-sonnet-5-5)
  solar    UPSTAGE_API_KEY      SOLAR_MODEL    (solar-pro2)

Keys are read from the environment only and never printed. Standard library only.
"""
import json, os, random, re, time, urllib.error, urllib.request

SYSTEM = "주어진 원문만 근거로 규칙에 따라 JSON으로 응답한다. 도구를 사용하지 않는다."
JUDGES = {
    'gemini': ('GEMINI_API_KEY', 'GEMINI_MODEL', 'gemini-2.5-flash'),
    'claude': ('ANTHROPIC_API_KEY', 'CLAUDE_MODEL', 'claude-sonnet-5-5'),
    'solar': ('UPSTAGE_API_KEY', 'SOLAR_MODEL', 'solar-pro2'),
}


class JudgeConfigError(RuntimeError):
    pass


class JudgeFatalError(RuntimeError):
    """Non-retryable judge HTTP/auth error (e.g., HTTP 400/401/403/404)."""


def _post(url, headers, body, timeout=300, max_retries=4):
    payload = json.dumps(body, ensure_ascii=False).encode()
    for attempt in range(max_retries):
        req = urllib.request.Request(url, payload, {'Content-Type': 'application/json', **headers})
        try:
            return json.loads(urllib.request.urlopen(req, timeout=timeout).read())
        except urllib.error.HTTPError as e:
            if e.code in (400, 401, 403, 404):
                raise JudgeFatalError(f'HTTP {e.code} from judge endpoint') from e
            if e.code in (429, 503, 529) and attempt + 1 < max_retries:
                time.sleep(min(60.0, (2 ** attempt) + random.uniform(0.2, 1.0)))
                continue
            raise
    raise RuntimeError('judge post retries exhausted')


def _parse(msg):
    msg = re.sub(r"\A```(?:json)?\s*|\s*```\Z", "", (msg or '').strip(), flags=re.I)
    try:
        return json.loads(msg)
    except json.JSONDecodeError:
        m = re.search(r'\{.*\}', msg, re.S)
        if not m:
            raise
        return json.loads(m.group(0))


def _gemini(key, model, text):
    url = f'https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent'
    d = _post(url, {'x-goog-api-key': key}, {
        'systemInstruction': {'parts': [{'text': SYSTEM}]},
        'contents': [{'role': 'user', 'parts': [{'text': text}]}],
        'generationConfig': {'temperature': 0, 'responseMimeType': 'application/json'}})
    cands = d.get('candidates') if isinstance(d, dict) else None
    if not cands or not isinstance(cands, list):
        raise ValueError(f'Gemini returned no candidates: {str(d)[:160]}')
    content = (cands[0] or {}).get('content') if isinstance(cands[0], dict) else None
    parts = (content or {}).get('parts') if isinstance(content, dict) else None
    if not parts or not isinstance(parts, list):
        raise ValueError(f'Gemini returned empty/blocked content: {str(cands[0])[:160]}')
    return _parse(''.join(p.get('text', '') for p in parts if isinstance(p, dict)))


def _claude(key, model, text):
    d = _post('https://api.anthropic.com/v1/messages', {'x-api-key': key, 'anthropic-version': '2023-06-01'}, {
        'model': model, 'max_tokens': 8192, 'system': SYSTEM, 'messages': [{'role': 'user', 'content': text}]})
    blocks = d.get('content') if isinstance(d, dict) else None
    if not blocks or not isinstance(blocks, list):
        raise ValueError(f'Claude returned empty content: {str(d)[:160]}')
    return _parse(''.join(b.get('text', '') for b in blocks if isinstance(b, dict) and b.get('type') == 'text'))


def _solar(key, model, text):
    d = _post('https://api.upstage.ai/v1/chat/completions', {'Authorization': f'Bearer {key}'}, {
        'model': model, 'temperature': 0, 'response_format': {'type': 'json_object'},
        'messages': [{'role': 'system', 'content': SYSTEM}, {'role': 'user', 'content': text}]})
    choices = d.get('choices') if isinstance(d, dict) else None
    if not choices or not isinstance(choices, list) or not isinstance(choices[0], dict):
        raise ValueError(f'Solar returned no choices: {str(d)[:160]}')
    msg = (choices[0].get('message') or {}).get('content')
    if not isinstance(msg, str) or not msg.strip():
        raise ValueError(f'Solar returned empty message content: {str(choices[0])[:160]}')
    return _parse(msg)


CALL = {'gemini': _gemini, 'claude': _claude, 'solar': _solar}


def resolve(env=None):
    """Return (judge name, key, model) or raise JudgeConfigError with a clear message."""
    env = os.environ if env is None else env
    name = (env.get('AUDIT_JUDGE') or '').strip().lower()
    if name:
        if name not in JUDGES:
            raise JudgeConfigError(f"AUDIT_JUDGE={name!r} is not one of {', '.join(JUDGES)}")
        key_var, model_var, default = JUDGES[name]
        if not (env.get(key_var) or '').strip():
            raise JudgeConfigError(f'AUDIT_JUDGE={name} needs {key_var} to be set')
        return name, env[key_var].strip(), env.get(model_var) or default
    for name, (key_var, model_var, default) in JUDGES.items():
        if (env.get(key_var) or '').strip():
            return name, env[key_var].strip(), env.get(model_var) or default
    raise JudgeConfigError('No audit judge key found. Set one of GEMINI_API_KEY, ANTHROPIC_API_KEY, '
                           'UPSTAGE_API_KEY (optionally AUDIT_JUDGE=gemini|claude|solar).')


def ask(text, env=None):
    """Call the configured judge. Returns (parsed json, label 'judge:model')."""
    name, key, model = resolve(env)
    return CALL[name](key, model, text), f'{name}:{model}'
