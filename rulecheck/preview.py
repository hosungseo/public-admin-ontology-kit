"""개정 미리보기: what an already promulgated, not yet effective amendment will newly ask a rule's owner to look at.

Two reference dates are compared: today and a later one. Each amendment that takes effect in between is one step,
and the ordinary checker is run on that step alone, so places that are already off today never mix in.
"""
import datetime as dt
import difflib
import html
import re
from collections import Counter

from .check import ORGS, WHOLE, Checker, _alt, _has, _url, cut, josa, ymd
from .cite import cites, sentence
from .law import ARTREF, LawError, clean, norm
from .units import art_key, body_of, squash, strip_tags, unit_label, units

SURE = {1: '번호·이름이 달라짐', 2: '내규에 적힌 말이 바뀜', 3: '가리킨 글이 바뀜', 4: '따로 둠: 가리킨 글의 이름·번호만 바뀜'}
KIND = {'삭제된 조문': '삭제', '없는 조문': '삭제', '삭제된 항·호·목': '삭제', '없는 항·호·목': '삭제',
        '옮겨 간 조문': '이동', '옮겨 간 항·호·목': '이동', '내용이 달라졌을 수 있음': '내용 변경'}
LATER = re.compile(r'\[\s*시행일\s*:?\s*(\d{4})\.\s*(\d{1,2})\.\s*(\d{1,2})\.?\s*\]([^\n\[]*)')
# Words too common in statutes to say anything about what the rule relies on.
COMMON = set('''경우 사항 다음 각호 해당 해당하는 관한 따라 따른 대하여 대한 필요한 필요 있는 있다 한다 하는 하여야 수 및 또는 그 이 등 등을 등의 위한 위하여
통하여 관련 관계 관하여 정하는 정한 바에 바 것 자 자는 사람 사람은 제1항 이하 이상 이내 이를 같은 같다 한정한다 포함한다 말한다 대통령령 대통령령으로 법률 법 법에 영 영에 규칙 규정 규정에 의한 의하여 기준 업무 기관
중앙행정기관 중앙행정기관의 장 장은 장이 장의 장에게 지방자치단체 지방자치단체의 행정기관 행정기관의 공무원 국가 방법 절차 내용 실시 설치 운영 관리 여부 그밖에 밖에 때에는 때 경우에는 경우에 없는 없다 아니하다 아니한 하며 하고 되는 된 할 하려는 받은 받아'''.split())
JOSA = re.compile(r'(에게|에서|으로|부터|까지|하여야|하여|하는|한다|하고|하며|이나|에는|로서|에|은|는|이|가|을|를|의|와|과|로|도|만|인|할|한|된|등)$')


def next_year(d):
    y, m, k = int(d[:4]) + 1, int(d[4:6]), int(d[6:])
    try:
        return dt.date(y, m, k).strftime('%Y%m%d')
    except ValueError:
        return f'{y}0228'


def plain(t):
    """Statute text without revision marks and without the trailing [시행일: …] notes."""
    t = LATER.sub('', t or '')
    return strip_tags(re.sub(r'\[(?:본조|종전|제목|전문)[^\]]*\]', '', t)).strip()


def ro(w):
    """The particle 로/으로 for a word: 로 after a vowel or ㄹ."""
    c = re.sub(r'[^가-힣]', '', w)[-1:]
    return '으로' if c and (ord(c) - 44032) % 28 not in (0, 8) else '로'


def waiting(t, unit, a, b):
    """[(date, what)] parts of an article that the page prints already but that take effect between a and b."""
    out = []
    for y, m, d, w in LATER.findall(t or ''):
        d = '%s%02d%02d' % (y, int(m), int(d))
        if a < d <= b and (not unit[0] or f'제{unit[0]}항' in w or '항' not in w):
            out.append((d, w.strip()))
    return out


def unit_text(art, k):
    """Text of the cited unit, or None."""
    if not art or art['deleted']:
        return None
    if k == WHOLE:
        return plain(art['text'])
    u = units(plain(art['text']))
    if not _has(u, k):
        return None
    x = k if k in u else _alt(u, k)
    return u[x] if x in u else body_of(u[WHOLE])


def on_day(clause, ef, jo):
    """Does this 시행일 article bring the 조 into force on that day? None = the wording does not tell."""
    days = lambda t: {'%s%02d%02d' % (y, int(m), int(d)) for y, m, d in re.findall(r'(\d{4})년\s*(\d{1,2})월\s*(\d{1,2})일', t)}
    head, _, rest = re.sub(r'부칙\s*제\s*\d+\s*조', '', clause).partition('다만')
    lead, *items = re.split(r'\n\s*\d+\.\s*(?=\S)', rest)
    whole = False
    for t in items or [lead]:
        for m in re.finditer(ARTREF + r'(\s*제\s*\d+\s*[항호])?', t):
            if art_key(m.group(1), m.group(2)) == jo:
                if ef in (days(t) or days(lead)):
                    return True
                whole = whole or not m.group(3)
    if ef in days(head):
        return not whole
    return False if days(head) or '공포한 날' in head else None


def words(t):
    return re.findall(r'\d[\d,.]*\s*[가-힣%]*|[가-힣A-Za-z]+', t)


def stem(w):
    w = re.sub(r'\s', '', w)
    s = JOSA.sub('', w)
    return s if len(s) >= 2 else w


def changed(old, new):
    """(removed words, added words)"""
    a, b = words(old), words(new)
    r, d = [], []
    for op, i, j, k, m in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if op != 'equal':
            r += a[i:j]
            d += b[k:m]
    return r, d


def mask(t):
    """Hide agency names, law names and article numbers: what is left tells whether the substance moved."""
    t = re.sub(r'「[^」]*」|같은\s*(?:법|영)(?:\s*시행(?:령|규칙))?', '「」', t)
    t = re.sub(r'제\s*\d+\s*[조항호](?:\s*의\s*\d+)?|제\s*\d+\s*[장절]', '#', t)
    return squash(re.sub(r'[가-힣]{2,}(?:부|처|청)(?=(?:장관|장|차관|령|와|과|에|의|은|는|이|가|ㆍ|및|\s|,|$))(?:장관|장|차관|령)?', '@', t))


FIGURE = re.compile(r'\d+\s*분의\s*\d+|\d[\d,.]*\s*(?:퍼센트|%|개월|시간|만원|억원|천원|제곱미터|킬로미터|미터|[년월일주배명인원회급점세분])')


def figures(t):
    """Amounts, periods and ratios, without 조·항·호 numbers and dates of revision."""
    return {re.sub(r'[\s,]', '', x).replace('%', '퍼센트') for x in FIGURE.findall(re.sub(r'제\s*\d+\s*[조항호](?:\s*의\s*\d+)?|(?:19|20)\d\d\s*년(?:\s*\d+월)?(?:\s*\d+일)?', ' ', strip_tags(t)))}


def overlap(quote, removed):
    """Words the amendment takes out that the rule's own sentence also uses."""
    # The names of cited laws and the numbers of articles are not words of the rule itself.
    q = re.sub(r'「[^」]*」|제\s*\d+\s*[조항호](?:\s*의\s*\d+)?', ' ', quote)
    have = {stem(w) for w in words(q)}
    out = []
    for w in removed:
        s = stem(w)
        if s in have and len(s) >= 2 and s not in COMMON and w not in COMMON and s not in out and not re.fullmatch(r'제?\d+(?:조|항|호|의)?', s):
            out.append(s)
    return out


def show(old, new, n=420):
    """The lines that differ, so that a long article does not hide the change."""
    f = lambda t: [x.strip() for x in re.sub(r'(?<=[.>\])다])\s*(?=[①-⑳]\s*\S)', '\n', t).split('\n') if x.strip()]
    a, b = f(old), f(new)
    key = lambda l: re.sub(r'^[①-⑳]', '', squash(l))  # a paragraph that only gets another number has not changed
    sa, sb = {key(x) for x in a}, {key(x) for x in b}
    x, y = [l for l in a if key(l) not in sb], [l for l in b if key(l) not in sa]
    if not x and not y:
        return cut(old, n), cut(new, n)  # only the numbers of 항 move
    return cut('\n'.join(x) or '(지금은 없음. 새로 들어가는 글)', n), cut('\n'.join(y) or '(왼쪽 글이 빠짐)', n)


class Step(Checker):
    """The ordinary checker on one amendment: 'then' is the text before it, 'now' the text after it."""

    class _Law:
        def __init__(self, law, name, prev, nxt):
            self.law, self.date = law, nxt['ef']
            self.v = dict(name=name, abbr='', vers=[prev, nxt], cur=nxt, gap=None)

        def versions(self, n):
            return self.v

        def at(self, n, d):
            return self.v['vers'][0]

        def text(self, ver):
            return self.law.text(ver)

        def future(self, n):
            return None, {}

        def settle(self, *a):
            return False  # Preview has done it for both versions

        def later_parts(self, *a):
            return []

        ahead_days = later_parts

    def __init__(self, law, name, prev, nxt):
        super().__init__(self._Law(law, name, prev, nxt))
        self._n = name

    def resolve(self, n):
        return dict(state='same', name=self._n)

    def _bridge(self, *a):
        return False


class _Now:
    """A rule whose wording is taken to be as old as the text before the step."""

    def __init__(self, rule, date):
        self.arts, self.name, self.date = rule.arts, rule.name, date

    def since(self, *a):
        return self.date


class Preview:
    def __init__(self, law, until=None, log=lambda s: None):
        self.law, self.until, self.log = law, until or next_year(law.date), log
        self.ck = Checker(law, log=log)
        self.stats = Counter()
        self.unread, self.unresolved = {}, {}
        self.part = {}  # places where the page shows a later part in advance, so that before and after look the same
        self._up, self._gone, self._org = {}, {}, None
        self._twins = {}  # (law, day) -> the acts that take effect on that day, oldest first
        self._day = {}

    # --- what is coming ------------------------------------------------------
    def upcoming(self, name):
        """Versions promulgated by today that take effect later, oldest first."""
        if name not in self._up:
            r = {}
            for w in self.law.coming(name):
                if w['ef'] <= self.until and w['mst'] not in [x['mst'] for x in self._twins.setdefault((name, w['ef']), [])]:
                    self._twins[name, w['ef']].append(w)
                if w['ef'] <= self.until and (w['ef'] not in r or r[w['ef']]['pub'] <= w['pub']):  # one day, two acts: the later one holds both
                    r[w['ef']] = w
            if name in self.law.cut_lists:
                self.stats['시행 예정 목록이 잘린 법령'] += 1
            self._up[name] = [r[k] for k in sorted(r)]
        return self._up[name]

    def behind(self, law, w, jo):
        """The acts that change this 조 on w['ef'], oldest first. `w` stands for the whole day, and several acts may start on it."""
        ts = sorted(self._twins.get((law, w['ef']), []), key=lambda x: (x['pub'], int(x['mst'])))
        if len(ts) < 2:
            return [w]
        a = self.law.text(w).get(jo) or {}
        text = a.get('page') or a.get('text', '')
        mark = lambda x: not text or f'{x["pub"][:4]}. {int(x["pub"][4:6])}. {int(x["pub"][6:])}.' in text
        c = []
        for x in ts:
            m = re.search(r'제\s*1\s*조\s*\(시행일\)[^\n]*(?:\n\s*\d+\.[^\n]*)*|이\s*(?:법|영|규칙)은[^\n]*시행한다[^\n]*(?:\n\s*\d+\.[^\n]*)*', self.supp_text(x))
            if mark(x) and on_day(m.group(0) if m else '', w['ef'], jo) is not False:
                c.append(x)
        if len({x['pub'] for x in c}) < len(c):  # promulgated on one day: only the amending sentences tell them apart
            c = [x for x in c if self.names(x, jo)] or c
        return c or [w]

    def names(self, ver, jo):
        """Is this 조 named in the act's amending sentences, outside the wording they quote?"""
        t = clean(self.law.page(f'lsRvsDocInfoR.do?lsiSeq={ver["mst"]}&efYd={ver["ef"]}', immutable=True)).split('【제정·개정문】')[-1]
        if ver.get('type') != '타법개정':  # an amendment made by another act sits in that act's 부칙
            t = re.split(r'\n\s*부\s*칙', t)[0]
        t = re.sub(r'“[^”]*”|"[^"]*"|「[^」]*」', ' ', t)
        return any(jo in [art_key(*x) for x in re.findall(ARTREF, l)] for l in t.split('\n') if not re.match(r'\s*' + ARTREF + r'\s*\(', l) and re.match(r'\s*(?:제\s*\d+\s*조|(?:법률|대통령령|총리령|[가-힣]+령)\s*제)', l) and re.search(r'다\.?\s*$', l))

    def before(self, law, w):
        """The text the act behind `w` really amended.

        A page of an act promulgated earlier but effective later does not show what acts promulgated after it
        have already changed, so comparing it with today's text would report those changes as undone.
        """
        k = lambda x: (x['pub'], int(x['mst']), x['ef'])
        v = self.law.versions(law)
        c = [x for x in v['vers'] + self.upcoming(law) if x['ef'] <= w['ef'] and k(x) < k(w)]
        return max(c, key=k) if c else v['cur']

    def last(self, law, w):
        """The version in force just before `w`, whichever act came first."""
        k = lambda x: (x['ef'], x['pub'], int(x['mst']))
        c = [x for x in self.law.versions(law)['vers'] + self.upcoming(law) if x['ef'] < w['ef']]
        return max(c, key=k) if c else self.law.versions(law)['cur']

    def pending(self, law, ver):
        """True if the same act has parts that take effect after `ver`: its page then already prints those parts."""
        return bool(self.law.later_parts(law, ver))

    def fix(self, law, ver, jo):
        if self.law.settle(law, ver, jo):
            self.stats['나뉘어 시행되는 법이라 그날 글을 따로 받은 조문'] += 1

    def touched(self, law, w, jo):
        """Does this 조 change on w['ef']? For an act that takes effect in parts, ask for that day's own list first."""
        prev = self.before(law, w)
        if not (self.pending(law, prev) or self.pending(law, w) or prev['mst'] == w['mst']):
            a, b, z = (self.law.text(x).get(jo) for x in (prev, w, self.last(law, w)))
            # Some pages do hold what acts promulgated later have changed, and then it is the version in force
            # just before that must differ. A real change differs from both.
            return bool(a) and (not b or all(not x or squash(plain(x['text'])) != squash(plain(b['text'])) for x in (a, z)))
        k = (law, w['ef'])
        if k not in self._day:
            self._day[k] = self.law.day_list(law, w['ef'])
        if self._day[k] is not None and jo not in self._day[k]:
            return False
        self.fix(law, prev, jo)
        self.fix(law, w, jo)
        return True

    def title(self, ver):
        """The law's own name in that version."""
        m = re.search(r'id="lsNm"[^>]*value="([^"]+)"', self.law.page(f'lsInfoR.do?lsiSeq={ver["mst"]}&efYd={ver["ef"]}', immutable=True))
        return norm(html.unescape(m.group(1))) if m else ver['name']

    def repeal(self, name):
        """The version row that repeals this law within the window, or None."""
        if name not in self._gone:
            h = [x for x in self.law.history_names(name) if '폐지' in str(x.get('제개정')) and str(x.get('공포일자', '')) <= self.law.date < str(x.get('ef_yd', '')) <= self.until]
            self._gone[name] = min(h, key=lambda x: x['ef_yd']) if h else None
        return self._gone[name]

    def supp_text(self, ver):
        """The 부칙 of the act behind this version."""
        s = self.law.page(f'lsInfoR.do?lsiSeq={ver["mst"]}&efYd={ver["ef"]}', immutable=True)
        t = re.sub(r'[ \t\r\xa0]+', ' ', html.unescape(re.sub(r'<[^>]+>', '', re.sub(r'<br\s*/?>|</p>|</div>', '\n', s[max(s.find('부칙 영역'), 0):]))))
        b = [x for x in re.split(r'부\s*칙\s*(?=<)', t) if re.match(r'<[^>]*제\s*0*' + re.escape(ver['no'].lstrip('0') or '-') + r'호', x)]
        return b[-1] if b else ''

    def supp(self, ver, jo):
        """(name of the act that caused the amendment, 부칙 articles on this 조 that may delay or soften it)"""
        b = self.supp_text(ver)
        if not b:
            return '', []
        why = re.match(r'<[^>]*>\s*[(（]([^)）]+)[)）]', b)
        out = []
        for m in re.finditer(r'제\s*\d+\s*조(?:\s*의\s*\d+)?\s*\(([^)]*(?:적용례|경과조치|특례|시행일)[^)]*)\)([^\n]*(?:\n(?!\s*제\s*\d+\s*조(?:\s*의\s*\d+)?\s*\()[^\n]*)*)', b):
            if jo in [art_key(*x) for x in re.findall(r'제\s*(\d+)\s*조(?:\s*의\s*(\d+))?', m.group(2))]:
                out.append(cut(re.sub(r'\s+', ' ', m.group(0)), 200))
        return (why.group(1).strip() if why else ''), out[:3]

    # --- one rule ----------------------------------------------------------------
    def check(self, rule):
        cs, names, unc = cites(rule.arts)
        self.stats['내규'] += 1
        self.stats['인용'] += len(cs)
        self.stats['별표·서식 인용(보지 않음)'] += len(unc)
        out, cur, last = [], {}, {}
        for n in dict.fromkeys([c.name for c in cs] + [x[1] for x in names if not x[3]]):
            if not re.search(r'(법|법률|령|규칙|규정|특례|직제)$', n) or squash(n) == squash(rule.name):
                continue
            try:
                r = self.ck.resolve(n)
                if r['state'] == 'unknown':
                    self.stats['법령 목록에서 못 찾은 이름'] += 1
                    if any(c.name == n for c in cs):  # cited by article, so it was meant as a statute
                        self.unresolved[(rule.name, n)] = dict(rule=rule.name, name=n)
                        self.unread[(rule.name, n)] = '법령 목록에서 찾지 못함'
                    continue
                if r['state'] == 'gone' and not str(r.get('date', '')) > self.law.date:
                    continue
                g = self.repeal(r['name'])
                if g:
                    last[r['name']] = g['ef_yd']
                    out += self._law_row(rule, names, cs, n, r['name'], '폐지', dict(ef=g['ef_yd'], pub=g.get('공포일자', ''), mst=g['MST']), '', f'「{r["name"]}」이 {ymd(g["ef_yd"])} 폐지될 예정입니다({g["제개정"]}). 대신할 법령이 있는지 확인해 주십시오.')
                if r['state'] == 'gone' or not self.upcoming(r['name']):
                    continue
                cur[n] = r['name']
                v = self.law.versions(r['name']) or self.law.versions(n)
                now = self.title(v['cur'])
                for w in self.upcoming(r['name']):
                    t, was = self.title(w), self.title(self.before(r['name'], w))
                    if squash(t) not in (squash(was), squash(now)) and (squash(n) == squash(was) or r['state'] in ('same', 'abbr')):
                        out += self._law_row(rule, names, cs, n, was, '이름 변경', w, t, f'법령 이름이 「{was}」에서 「{t}」{ro(t)} 바뀔 예정입니다.')
                        break
            except LawError as e:
                self._fail(rule, n, e)
        for c in cs:
            if c.name in cur:
                try:
                    out += self._cite(rule, c, cur[c.name], last.get(cur[c.name], '9'))
                except LawError as e:
                    self._fail(rule, c.name, e)
        try:
            out += self._orgs(rule)
        except LawError as e:
            self._fail(rule, '정부조직법', e)
        seen, res = set(), []
        for f in out:
            k = (f['art'], f['kind'], f['law'], f['law_at'], f['law_date'])
            if k not in seen:
                seen.add(k)
                res.append(dict(f, rule=rule.name, org=rule.org, rule_seq=rule.seq))
        return res

    def _fail(self, rule, name, e):
        if '멈춤' in str(e):
            raise e
        self.stats['확인 못 한 법령'] += 1
        self.unread.setdefault((rule.name, name), str(e)[:80])

    def _row(self, rule, art, kind, tier, law, at, w, why, old, new, quote, **ex):
        self.stats[SURE[tier]] += 1
        return dict(art=art, kind=kind, tier=tier, sure=SURE[tier], law=law, law_at=at, law_date=w['ef'], pub=w.get('pub', ''), why=why, before=old, after=new, rule_quote=quote, url=_url(w), **ex)

    def _law_row(self, rule, names, cs, n, law, kind, w, new, why):
        """A whole law changes its name or ends: one row per rule, listing the articles that name it."""
        at = {a: p for a, x, p, old in reversed(names) if x == n and not old} or {c.art: c.pos for c in reversed(cs) if c.name == n}
        if not at:
            return []
        ks = [k for k in rule.arts if k in at]
        t = strip_tags(rule.arts[ks[0]]['text'])
        if len(ks) > 1:
            why += f' 이 내규의 {len(ks)}개 조에 나옵니다: {", ".join(unit_label(k) for k in ks)}.'
        return [self._row(rule, ks[0], kind, 1, law, '', w, why, f'「{law}」', f'「{new}」' if new else '(폐지)', sentence(t, at[ks[0]], at[ks[0]] + len(n)), arts=ks)]

    def _cite(self, rule, c, law, end):
        v = self.law.versions(law) or self.law.versions(c.name)
        self.stats['시행 예정 개정이 있는 법령의 인용'] += 1
        up = [w for w in self.upcoming(law) if w['ef'] < end and self.touched(law, w, c.jo)]
        if not up:
            a = self.law.text(v['cur']).get(c.jo)
            for d, what in waiting(a and a['text'], c.unit, self.law.date, self.until):
                self.part[(rule.name, c.art, law, unit_label(c.jo, c.unit), d)] = cut(what, 200)
            return []
        self.stats['가리킨 조가 바뀌는 인용'] += 1
        if self.pending(law, v['cur']):
            self.fix(law, v['cur'], c.jo)
        now = self.ck._cite(rule, c)
        if now and now.group == '규칙':
            self.stats['이미 오늘 확인할 곳(여기서는 뺌)'] += 1
            return []
        t0 = unit_text(self.law.text(v['cur']).get(c.jo), c.unit)
        if t0 is None:
            self.stats['오늘 원문에서 자리를 못 찾은 인용'] += 1
            return []
        rt = strip_tags(rule.arts[c.art]['text'])
        q, at = sentence(rt, c.pos, c.end), unit_label(c.jo, c.unit)
        out = []
        for w in up:
            prev = self.before(law, w)
            a, b = self.law.text(prev).get(c.jo), self.law.text(w).get(c.jo)
            old, new = unit_text(a, c.unit), unit_text(b, c.unit)
            if old is None:
                continue
            if new is not None and squash(new) in (squash(old), squash(unit_text(self.law.text(self.last(law, w)).get(c.jo), c.unit) or '-')):
                if c.unit == WHOLE and c.jo in (self._day.get((law, w['ef'])) or ()):  # listed as changed, yet both texts read the same: say so
                    self.part[(rule.name, c.art, law, at, w['ef'])] = '법제처 변경 목록에는 있으나 앞뒤 글이 같게 나옵니다. 법제처 원문에서 확인해 주십시오.'
                continue
            f = Step(self.law, law, prev, w)._cite(_Now(rule, prev['ef']), c)
            kind = KIND.get(f.kind) if f else None
            acts = self.behind(law, w, c.jo)
            day, w = w, acts[-1]  # from here on `w` only says which act to show
            by, sup = self.supp(w, c.jo)
            ex = dict(by=by, supp=sup, how=c.how)
            say = (f' 「{by}」에 따른 개정입니다.' if by and squash(by) != squash(law) else '') + (' 부칙에 이 조문의 시행일·적용례·경과조치가 있습니다.' if sup else '') + (' 내규에 약칭 풀이가 없어 제1조에 적힌 법령으로 보았습니다.' if c.how == '추정' else '') + (' 나중에 공포된 다른 개정이 먼저 시행되어, 왼쪽 글이 오늘 글과 다를 수 있습니다.' if squash(old) != squash(t0) else '')
            if len(acts) > 1:
                say += f' 같은 날 시행되는 개정 {len(acts)}개가 함께 고칩니다: ' + ', '.join(f'{ymd(x["pub"])} 공포 제{x["no"].lstrip("0")}호' for x in acts) + '.'
            if kind == '삭제' or new is None and kind != '이동':
                out.append(self._row(rule, c.art, '삭제', 1, law, at, w, f'{josa(at, "이", "가")} 삭제될 예정입니다.' + say, cut(old, 420), cut(plain(b['text']), 200) if b and b['deleted'] else f'(시행 뒤에는 {josa(at, "이", "가")} 없음)', q, **ex))
                break
            if kind == '이동':
                x = f' 그때 {josa(at, "은", "는")} 다른 내용이 됩니다.' if new is not None else ''
                out.append(self._row(rule, c.art, '이동', 1, law, at, w, f'{at}의 내용이 {f.now}{ro(f.now)} 옮겨 갈 예정입니다.{x}' + say, cut(old, 420), self._there(day, f.now) or cut(f.law_quote, 420), q, now=f.now, **ex))
                break
            if len(squash(new)) < 5:
                out.append(self._row(rule, c.art, '삭제', 1, law, at, w, f'{at}의 글이 없어질 예정입니다.' + say, cut(old, 420), new, q, **ex))
                break
            r, d = changed(old, new)
            left = {stem(y) for y in words(new)}
            hit = overlap(q, [x for x in r if stem(x) not in left])
            # Figures: look in the whole rule article. One may stay elsewhere in the text and still have changed here
            # (6개월 -> 7급은 1년, 8급은 6개월).
            num = sorted((figures(old) ^ figures(new) and figures(' '.join(r))) & figures(rt if len(rt) < 4000 else q))
            hit = num + [x for x in hit if x not in num and not x[0].isdigit()]
            x, y = show(old, new)
            ttl = a['title'] and b['title'] and squash(a['title']) != squash(b['title'])
            if ttl and c.title and squash(c.title) == squash(a['title']):
                hit = hit or [a['title']]
            why = f'{at}의 글이 바뀔 예정입니다.' + (f' 조 제목이 「{a["title"]}」에서 「{b["title"]}」{ro(b["title"])} 바뀝니다.' if ttl else '')
            if hit:
                why += f' 바뀌면서 빠지는 말 가운데 내규에도 적힌 말: {", ".join(hit[:6])}.'
            elif mask(old) == mask(new):
                why += ' 기관·법령 이름이나 조 번호만 달라집니다.'
                ex['light'] = True
            if f and kind == '내용 변경':
                why += ' 앞뒤 글이 많이 다릅니다.'
                ex['big'] = True
            out.append(self._row(rule, c.art, '내용 변경', 2 if hit or f else 4 if ex.get('light') else 3, law, at, w, why + say, x, y, q, hit=hit, **ex))
        return out

    def _there(self, w, label):
        """Text at the place the content moves to."""
        m = re.match(r'제(\d+)조(?:의(\d+))?(?:제(\d+)항)?(?:제(\d+)호(?:의(\d+))?)?([가-힣])?', label)
        t = unit_text(self.law.text(w).get(art_key(m.group(1), m.group(2))), (m.group(3) or '', art_key(m.group(4), m.group(5)) if m.group(4) else '', m.group(6) or '')) if m else None
        return f'[{label}] ' + cut(t, 420) if t else ''

    # --- agency names ----------------------------------------------------------------
    def _org_changes(self):
        """[(version, names that leave 정부조직법, names that enter it)]"""
        if self._org is None:
            self._org = []
            done = {r['old'] for r in ORGS if r['since'] <= self.law.date}  # changed before today: the ordinary check reports it
            pick = lambda x: set(re.findall(r'(?:^|(?<=[\s,ㆍ]))(?:\d+\.\s*)?([가-힣]{2,}(?:부|처|청))(?=$|\n|[을를]\s*둔다|장관은|장은)', '\n'.join(plain(a['text']) for a in self.law.text(x).values()))) - {'행정각부', '소속청', '각부', '중앙행정기관'}
            for w in self.upcoming('정부조직법'):
                prev = self.before('정부조직법', w)
                for jo in set(self.law.text(prev)) | set(self.law.text(w)):
                    self.touched('정부조직법', w, jo)  # puts that day's own wording in place when the act takes effect in parts
                a, b = pick(prev) - done, pick(w)
                if a - b:
                    self._org.append((w, sorted(a - b), sorted(b - a)))
        return self._org

    def _orgs(self, rule):
        out = []
        for w, gone, new in self._org_changes():
            for n in gone:
                ks, first = [], None
                for k, a in rule.arts.items():
                    t = re.sub(r'「[^」]*」', lambda m: ' ' * len(m.group(0)), strip_tags(a['text']))
                    m = re.search(r'(?<![가-힣])(?:관할\s*)?(?:지방|고등|대)?' + n + r'(?!\s*(?:장관)?\s*(?:훈령|예규|고시|공고|령|부령|지침))', t)
                    if m:
                        ks.append(k)
                        first = first or sentence(strip_tags(a['text']), m.start(), m.end())
                if ks:
                    out.append(self._row(rule, ks[0], '이름 변경', 1, '정부조직법', '', w, f'‘{n}’ 이름이 「정부조직법」에서 없어질 예정입니다.' + (f' 그때 새로 나오는 이름: {", ".join(new)}. 어느 기관이 그 일을 맡는지 확인해 주십시오.' if new else '') + (f' 이 내규의 {len(ks)}개 조에 나옵니다: {", ".join(map(unit_label, ks))}.' if len(ks) > 1 else ''), n, ', '.join(new), first, arts=ks, org_name=n))
        return out


def next_month_end(d):
    y, m = divmod(int(d[:4]) * 12 + int(d[4:6]), 12)  # y, m + 1 is the month after d
    return '%04d%02d31' % (y, m + 1)


def order(fs, date=''):
    """What takes effect by the end of next month comes first, by date; the rest by kind, then date."""
    soon = next_month_end(date) if date else ''
    num = lambda f: int(f['art'].split('의')[0].split('#')[0] or 0)
    return sorted(fs, key=lambda f: ((0, f['law_date'], f['tier']) if f['law_date'] <= soon and f['tier'] < 4 else (1, f['tier'], f['law_date']), f['org'], f['rule'], num(f)))
