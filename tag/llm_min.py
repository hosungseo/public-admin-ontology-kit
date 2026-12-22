"""Minimal LLM helpers vendored for the public repo (check, quotes, call, repair, jev).

Kept in this repo so it has no import outside itself.
Keys are read from environment variables only and never printed:
  JEV_API_KEY   - Jev agreement-score API (typesafe.ai)
"""
import json, os, re, subprocess, tempfile, urllib.request

SYSTEM = "주어진 원문만 근거로 규칙에 따라 JSON으로 응답한다. 도구를 사용하지 않는다."
# Lean flags for `claude -p`: no tools, no user MCP servers / skills (set CLAUDE_LEAN=0 to disable).
NOTOOLS = (['--tools', '', '--strict-mcp-config', '--disable-slash-commands', '--setting-sources', 'project']
           if os.environ.get('CLAUDE_LEAN', '1') != '0' else [])


def check(schema, value, path='$'):
    """Minimal JSON Schema check: type, enum, required, properties, items. Returns an error string or None."""
    t = schema.get('type')
    types = {'object': dict, 'array': list, 'string': str, 'integer': int, 'number': (int, float), 'boolean': bool}
    if t and not isinstance(value, types[t]):
        return f'{path}: type {t}'
    if 'enum' in schema and value not in schema['enum']:
        return f'{path}: not in enum'
    if isinstance(value, dict):
        for k in schema.get('required', []):
            if k not in value:
                return f'{path}.{k}: required'
        for k, sub in schema.get('properties', {}).items():
            if k in value and (err := check(sub, value[k], f'{path}.{k}')):
                return err
    if isinstance(value, list) and 'items' in schema:
        for i, v in enumerate(value):
            if err := check(schema['items'], v, f'{path}[{i}]'):
                return err
    return None


def quotes(value, fields):
    """Yield every string under the named fields, at any depth."""
    if isinstance(value, dict):
        for k, v in value.items():
            if k in fields and isinstance(v, str):
                yield v
            else:
                yield from quotes(v, fields)
    elif isinstance(value, list):
        for v in value:
            yield from quotes(v, fields)


def call(model, effort, text):
    """Claude CLI call (model:effort specs). Returns (parsed json, usd)."""
    cmd = ['claude', '-p', '--model', model, '--effort', effort, '--system-prompt', SYSTEM, '--max-turns', '1',
           '--output-format', 'json', '--no-session-persistence'] + NOTOOLS
    r = subprocess.run(cmd, input=text, capture_output=True, text=True, encoding='utf-8', timeout=600, cwd=tempfile.gettempdir())
    d = json.loads(r.stdout)
    msg = re.sub(r"\A```(?:json)?\s*|\s*```\Z", "", (d.get('result') or '').strip(), flags=re.I)
    try:
        return json.loads(msg), d.get('total_cost_usd', 0)
    except ValueError as exc:
        exc.usd = d.get('total_cost_usd', 0)  # an unreadable reply is billed too
        raise


def repair(values, n):
    """Map model keys like 'N3', 'n 3', 'item3' back to N1..Nn."""
    if not isinstance(values, dict):
        return {}
    fixed = {}
    for k, v in values.items():
        m = re.search(r'(\d+)\s*$', str(k))
        if m and 1 <= int(m.group(1)) <= n:
            fixed[f'N{int(m.group(1))}'] = v
    return fixed


def jev(question, row):
    """Jev agreement score (0..1) for one row. Requires JEV_API_KEY."""
    key = os.environ.get('JEV_API_KEY')
    if not key:
        raise RuntimeError('JEV_API_KEY not set')
    body = json.dumps({'model': 'jev-latest', 'state': {'원문': row['text'], '앞문맥': row.get('context', '')},
                       'questions': {'q': {'type': 'noul', 'instructions': question}}}, ensure_ascii=False).encode()
    req = urllib.request.Request('https://api.typesafe.ai/v1/systemone', body,
                                 {'Content-Type': 'application/json', 'Authorization': f'Bearer {key}'})
    return json.loads(urllib.request.urlopen(req, timeout=60).read())['answers']['q']['noul']
