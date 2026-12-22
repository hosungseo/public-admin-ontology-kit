"""Extract statute citations (law, 조, 항, 호, 목) from the articles of one internal rule."""
import json
import pathlib
import re
from dataclasses import dataclass

from .law import base, norm
from .units import art_key, squash, strip_tags

DATA = pathlib.Path(__file__).parent / 'data'
NAMES = {squash(n): n for n in (DATA / 'lawnames.txt').read_text(encoding='utf-8').split('\n') if n}
for _k, _v in json.loads((DATA / 'abbr.json').read_text(encoding='utf-8')).items():
    NAMES.setdefault(squash(_k), _k)
MAXN = max(map(len, NAMES))

JO = r'제\s*(\d+)\s*조(?:\s*의\s*(\d+))?'
TOK = re.compile(
    r'\s*(?:(?P<jo>' + JO.replace('(\\d+)', '(?:\\d+)') + r')(?P<ttl>\s*[(（][^)）]{1,60}[)）])?'
    r'|제\s*(?P<h>\d+)\s*항|제\s*(?P<o>\d+)\s*호(?!\s*서식)(?:\s*의\s*(?P<ob>\d+))?|(?P<m>[가나다라마바사아자차카타파하])\s*목(?![가-힣]*적)'
    r'|(?P<fill>각\s*호\s*외의\s*부분|각\s*[호목](?:의\s*어느\s*하나)?|단서|본문|전단|후단|부터|까지|내지|및|또는|이나|나|와|과|,|ㆍ|·|・|･))')
QUOTED = re.compile(r'[「｢『]([^」｣』\n]{2,80})[」｣』]')
ALIAS = re.compile(r'[「｢]([^」｣\n]{2,80})[」｣]\s*[(（]\s*이하\s*(?:이\s*\S+에서\s*)?["“”\'‘’「]?\s*([가-힣A-Za-z ㆍ·]{1,25}?)\s*["“”\'‘’」]?\s*(?:이?라|으?로)\s*(?:고\s*)?(?:한다|약칭한다|칭한다|함|한\s*다)')
SAME_ALIAS = re.compile(r'(?:같은\s*법|동법|법)\s*(시행령|시행규칙)\s*[(（]\s*이하\s*["“”\'‘’「]?\s*([가-힣 ]{1,15}?)\s*["“”\'‘’」]?\s*이?라')
SAME = re.compile(r'(?:같은|동)\s*(법률?\s*시행령|법률?\s*시행규칙|법률?|시행령|시행규칙|영|규칙|규정)$')
OLD_CTX = re.compile(r'(?:종전의?|구|舊|개정\s*전의?|폐지된)\s*[(（]?\s*$')
OLD_AFTER = re.compile(r'^\s*[(（][^)）]{0,60}(?:개정되기\s*전|폐지되기\s*전|개정\s*전의|이전의\s*것)')


@dataclass(frozen=True)
class Cite:
    art: str        # article of the internal rule
    name: str       # law name as written (aliases expanded)
    jo: str
    unit: tuple     # (항, 호, 목)
    title: str      # title written next to the citation, if any
    how: str        # 이름 | 약칭 | 같은법 | 추정
    pos: int
    end: int


def aliases(arts):
    al = {}
    for a in arts.values():
        t = strip_tags(a['text'])
        for m in ALIAS.finditer(t):
            # "「A법」 및 「B법」(이하 "법"이라 한다)" names a group: not usable for one law.
            grp = re.search(r'[」｣]\s*(?:제[^「｢]{0,20})?(?:및|또는|,|ㆍ|·|와|과)\s*(?:같은\s*법\s*시행\S+\s*)?$', t[:m.start()])
            k = squash(m.group(2))
            if k not in al:
                al[k] = None if grp and re.search(r'(법령|등|법률들|법규)$', k) else norm(m.group(1))
        for m in SAME_ALIAS.finditer(t):
            prev = [x.group(1) for x in QUOTED.finditer(t[:m.start()])]
            if prev:
                al.setdefault(squash(m.group(2)), base(norm(prev[-1])) + ' ' + m.group(1))
    guess = set()
    if '법' not in al and '1' in arts:
        c = [norm(m.group(1)) for m in QUOTED.finditer(arts['1']['text'])]
        c = [x for x in c if re.search(r'(법|법률|특례)$', base(x))]
        if c:
            al['법'] = base(c[0])
            guess.add('법')
    law = al.get('법')
    if law and re.search(r'(법|법률)$', law):
        for k, s in (('영', ' 시행령'), ('법시행령', ' 시행령'), ('시행령', ' 시행령'), ('규칙', ' 시행규칙'), ('법시행규칙', ' 시행규칙'), ('시행규칙', ' 시행규칙')):
            if k not in al:
                al[k] = law + s
                if '법' in guess or k in ('영', '규칙', '시행령', '시행규칙'):
                    guess.add(k)
    return al, guess


def _suffix(pre, table, limit):
    """Longest key of `table` that ends `pre` (spaces ignored) at a word boundary."""
    i, s, best = len(pre), '', None
    while i > 0 and len(s) < limit:
        i -= 1
        c = pre[i]
        if c in '\n「」｢｣()（）,;':
            break
        s = squash(c) + s
        if s in table and squash(c) and (i == 0 or not re.match(r'[가-힣]', pre[i - 1])):
            best = s
    return best


def _strip_paren(p):
    p = p.rstrip()
    if p.endswith((')', '）')):
        d = 0
        for i in range(len(p) - 1, -1, -1):
            d += p[i] in ')）'
            d -= p[i] in '(（'
            if d == 0:
                return p[:i].rstrip()
    return p


def _chain(t, i):
    """Parse a chain that starts at i. Returns ([(jo, unit, title, start, end)], end)."""
    st = ['', '', '', '']
    toks, e = [], i
    while True:
        m = TOK.match(t, e)
        if not m or m.end() == e:
            break
        g = m.lastgroup
        if m.group('jo'):
            a = re.match(JO, m.group('jo').strip())
            st = [art_key(*a.groups()), '', '', '']
            ttl = (m.group('ttl') or '').strip(' ()（）')
            if re.search(r'이하|이라|말한다|같다|\d', ttl):
                ttl = ''
            toks.append((0, tuple(st), ttl, m.start(), m.end()))
        elif m.group('h'):
            st = [st[0], str(int(m.group('h'))), '', '']
            toks.append((1, tuple(st), '', m.start(), m.end()))
        elif m.group('o'):
            st = [st[0], st[1], art_key(m.group('o'), m.group('ob')), '']
            toks.append((2, tuple(st), '', m.start(), m.end()))
        elif m.group('m'):
            if not st[2]:
                break
            st = st[:3] + [m.group('m')]
            toks.append((3, tuple(st), '', m.start(), m.end()))
        e = m.end()
    out = []
    for j, (lv, s, ttl, a, b) in enumerate(toks):
        if j + 1 < len(toks) and toks[j + 1][0] > lv and toks[j + 1][1][:lv + 1] == s[:lv + 1]:
            if ttl:
                out.append((s[0], ('', '', ''), ttl, a, b))
            continue
        out.append((s[0], s[1:], ttl, a, b))
    return out, (toks[-1][4] if toks else i)


START = re.compile(JO + r'|(?:같은|동)\s*(?P<lv>조|항|호)(?=\s*(?:제\s*\d+\s*[항호]|[가나다라마바사아자차카타파하]\s*목))')


def cites(arts):
    """-> (citations, names, uncovered). names: [(art, name, pos, old_context)]; uncovered: 별표·서식 mentions."""
    al, guess = aliases(arts)
    out, names, unc = [], [], []
    for k, a in arts.items():
        t = strip_tags(a['text'])
        head = re.match(r'\s*' + JO + r'(?:\s*[(（\[【][^)）\]】]*[)）\]】])?', t)
        pos = head.end() if head else 0
        ment = []  # (pos, name)
        for m in QUOTED.finditer(t):
            n = norm(m.group(1))
            old = bool(OLD_CTX.search(t[:m.start()]) or OLD_AFTER.match(t[m.end():]))
            ment.append((m.start(), n, old))
            names.append((k, n, m.start(), old))
        for m in re.finditer(r'(?:[」｣]|(?<![가-힣])(?:법|영|규칙|시행령|시행규칙))\s*(?:제\s*\d+\s*조\S*\s*)?((?:별표|별지)\s*(?:제?\s*\d+)?(?:\s*의\s*\d+)?(?:\s*호)?(?:\s*서식)?)', t):
            unc.append((k, m.group(0).strip()))
        last = None  # (name or None, jo, unit, how)
        while True:
            m = START.search(t, pos)
            if not m:
                break
            i = m.start()
            if m.group('lv'):
                pos = m.end()
                if not last or not last[0]:
                    continue
                lv = m.group('lv')
                nm, jo, u, how = last
                x = TOK.match(t, pos)
                st = {'조': (jo, '', ''), '항': (jo, u[0], ''), '호': (jo, u[0], u[1])}[lv]
                sub, e = _sub(t, pos, st)
                for (jo2, u2, a1, b1) in sub:
                    out.append(Cite(k, nm, jo2, u2, '', how, i, b1))
                if sub:
                    last = (nm, sub[-1][0], sub[-1][1], how)
                pos = max(e, pos)
                continue
            pre = _strip_paren(t[:i])
            pre = re.sub(r'(?<=[가-힣])\s*["“”\'‘’]$', '', pre)  # ‘복무규칙’ 제23조
            pre = re.sub(r'(?<=[」｣])\s*(?:상의?|의)$', '', pre)
            nm, how, old = None, '', False
            q = re.search(r'[「｢]([^」｣\n]{2,80})[」｣]\s*(시행령|시행규칙)?$', pre)
            s = SAME.search(pre)
            if q:
                nm, how = norm(q.group(1)) + (' ' + q.group(2) if q.group(2) else ''), '이름'
                old = bool(OLD_CTX.search(pre[:q.start()]) or OLD_AFTER.match(t[q.end():]))
            elif s:
                prev = [x for x in ment if x[0] < i and re.search(r'(법|법률|령|규칙|규정|특례)$', x[1])]
                if prev:
                    b, w = prev[-1][1], re.sub(r'\s', '', s.group(1))
                    old = prev[-1][2]
                    how = '같은법'
                    if w.endswith('시행령') or w == '영':
                        nm = b if w == '영' and re.search(r'(령|규정)$', b) else base(b) + ' 시행령'
                    elif w.endswith('규칙'):
                        nm = base(b) + ' 시행규칙'
                    elif w.startswith('법'):
                        nm = base(b)
                    else:
                        nm = b
            else:
                x = _suffix(pre, al, 30)
                y = _suffix(pre, NAMES, MAXN)
                if y and len(y) > len(x or ''):
                    nm, how = NAMES[y], '이름'
                    ment.append((i - 1, nm, False))
                elif x and not re.search(r'(?:이|본)\s+\S{1,6}$', pre[-10:]):
                    nm, how = al[x], '추정' if x in guess else '약칭'
                    if nm:
                        ment.append((i - 1, nm, False))
                if ment:
                    ment.sort(key=lambda z: z[0])
            ch, e = _chain(t, i)
            if nm and not old:
                for jo, u, ttl, a1, b1 in ch:
                    out.append(Cite(k, nm, jo, u, ttl, how, i, b1))
            if ch:
                last = (nm if not old else None, ch[-1][0], ch[-1][1], how)
            pos = max(e, m.end())
    seen, res = set(), []
    for c in out:
        key = (c.art, c.name, c.jo, c.unit)
        if key in seen:
            continue
        seen.add(key)
        res.append(c)
    return res, names, unc


def _sub(t, i, st):
    """항/호/목 chain that continues an earlier article (같은 조 제2항 ...)."""
    jo, h, o = st
    fake = '제' + jo.replace('의', '조의') + ('' if '의' in jo else '조') + (f'제{h}항' if h else '') + (f'제{o.split("의")[0]}호' + (f'의{o.split("의")[1]}' if '의' in o else '') if o else '')
    s = fake + t[i:i + 200]
    ch, e = _chain(s, 0)
    d = i - len(fake)
    ch = [(a, u, max(x + d, i), y + d) for a, u, _, x, y in ch if y > len(fake)]
    return ch, e + d


def sentence(t, a, b, width=220):
    """Verbatim sentence of `t` around [a,b)."""
    s = max(t.rfind('\n', 0, a) + 1, *(x.end() for x in re.finditer(r'다\.\s+', t[:a])), 0) if a else 0
    m = re.search(r'다\.|\n', t[b:])
    e = b + (m.end() if m else len(t) - b)
    if e - s > width:
        s2, e2 = max(s, a - width // 2), min(e, max(b, max(s, a - width // 2) + width))
        while s < s2 < a and not t[s2 - 1].isspace():
            s2 += 1
        while b < e2 < e and not t[e2].isspace():
            e2 += 1
        return ('…' if s2 > s else '') + t[s2:e2].strip() + ('…' if e2 < e else '')
    return t[s:e].strip()
