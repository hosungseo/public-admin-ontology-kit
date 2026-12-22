"""Rule-only checks. No model is called here."""
import json
import re
from collections import Counter
from dataclasses import asdict, dataclass, field

from .cite import DATA, cites, sentence
from .law import LawError, base, norm
from .units import body_of, grams, is_deleted, sim, squash, strip_tags, unit_label, units

ORGS = json.loads((DATA / 'orgs.json').read_text(encoding='utf-8'))
WHOLE = ('', '', '')


@dataclass
class Finding:
    rule: str
    org: str
    art: str
    kind: str
    group: str       # 규칙 | 판단
    sure: str        # 높음 | 보통 | 담당자 확인 필요
    law: str
    law_at: str      # e.g. 제6조제2항
    why: str
    now: str         # where the content is now, if known
    rule_quote: str
    law_quote: str
    law_date: str = ''
    url: str = ''
    rule_seq: str = ''
    extra: dict = field(default_factory=dict)

    def dict(self):
        return asdict(self)


def ymd(d):
    return f'{d[:4]}. {int(d[4:6])}. {int(d[6:])}.' if d and len(d) == 8 else (d or '')


def josa(w, a, b):
    """Pick the particle for a word that ends with (a) or without (b) a final consonant."""
    c = re.sub(r'[^가-힣]', '', w)[-1:]
    return w + (a if c and (ord(c) - 44032) % 28 else b)


def cut(t, n=260):
    t = t.strip()
    return t if len(t) <= n else t[:n] + '…(줄임)'


class Rule:
    """One internal rule. history: callable yielding (date, squashed full text) newest first, or None."""

    def __init__(self, name, arts, org='', date='', seq='', url='', history=None, tail=''):
        self.name, self.arts, self.org, self.date, self.seq, self.url, self.tail = name, arts, org, date, seq, url, tail
        self._hist, self._h = history, []

    def since(self, text, pos, end):
        """Date of the oldest known version that already had this wording (no gap in between)."""
        k = squash(strip_tags(text)[max(0, pos - 12):end + 6])
        d = self.date
        if not self._hist:
            return d
        i = 0
        while True:
            if i >= len(self._h):
                x = next(self._hist, None)
                if x is None:
                    return d
                self._h.append(x)
            if k not in self._h[i][1]:
                return d
            d = self._h[i][0]
            i += 1


class Checker:
    def __init__(self, law, log=lambda s: None):
        self.law, self.log = law, log
        self.names = {}
        self.stats = Counter()
        self.unresolved = {}
        self.unread = {}
        self.orgs = None
        self.org_error = ''

    # --- names ------------------------------------------------------------
    def resolve(self, n):
        """-> dict(state, name, ev). state: same|abbr|renamed|gone|near|unknown"""
        if n in self.names:
            return self.names[n]
        v = self.law.versions(n)
        k = squash(n)
        r = None
        if v:
            ab = squash(v['abbr'])
            if squash(v['name']) == k:
                r = dict(state='same', name=v['name'])
            elif ab and k in (ab, squash(base(v['abbr'])) + k[len(squash(base(n))):]):
                r = dict(state='abbr', name=v['name'])
            else:
                if re.search(r'(법|법률)$', n) and v['name'] != base(v['name']):
                    v = self.law.versions(base(v['name'])) or v  # an act was cited but the lookup answered with its decree
        if not r:
            h = self.law.history_names(n) if re.search(r'(법|법률|령|규칙|규정|특례|직제|조례)$', n) else []
            if h:
                x = max(h, key=lambda y: (y.get('ef_yd') or '', y.get('MST') or ''))
                if '폐지' in str(x.get('제개정')):
                    r = dict(state='gone', name=x['법령명'], ev=f'「{x["법령명"]}」은 {ymd(x["ef_yd"])} 폐지된 것으로 법제처 연혁에 나옵니다({x["제개정"]}).', date=x['ef_yd'])
                elif v and (v := self._heir(v, h)):
                    r = dict(state='renamed', name=v['name'], ev=f'법제처 연혁에 「{x["법령명"]}」({ymd(x["ef_yd"])} 시행본)이 있고, 현행 이름은 「{v["name"]}」입니다.', date='')
        if not r and v and squash(v['vers'][0]['name']) == k:
            r = dict(state='renamed', name=v['name'], ev=f'옛 이름은 「{v["vers"][0]["name"]}」({ymd(v["vers"][0]["ef"])} 시행본)이고, 현행 이름은 「{v["name"]}」입니다.', date='')
        if not r and v and sim(n, v['name']) >= 0.8 and bool(re.search(r'시행(령|규칙)$', n)) == bool(re.search(r'시행(령|규칙)$', v['name'])):
            r = dict(state='near', name=v['name'], ev=f'법제처에 「{n}」이라는 이름은 없고, 가장 가까운 현행 이름은 「{v["name"]}」입니다.')
        self.names[n] = r or dict(state='unknown', name=n)
        return self.names[n]

    def _heir(self, v, h):
        """The lookup may answer an old name with some other law; accept only a law whose history holds that very version."""
        ids = {str(x.get('MST')) for x in h}
        for n in dict.fromkeys((v['name'], base(v['name']), re.sub(r'^.*? 소관 ', '', base(v['name'])))):
            w = v if n == v['name'] else self.law.versions(n)
            if w and (w['gap'] or ids & {str(x['mst']) for x in w['vers']}):
                return w
        return None

    # --- one rule -----------------------------------------------------------
    def check(self, rule):
        out = []
        cs, names, unc = cites(rule.arts)
        self.stats['내규'] += 1
        self.stats['조문'] += len(rule.arts)
        self.stats['인용'] += len(cs)
        self.stats['별표·서식 인용(보지 않음)'] += len(unc)
        out += self._names(rule, cs, names)
        for c in cs:
            try:
                f = self._cite(rule, c)
            except LawError as e:
                if '멈춤' in str(e):
                    raise
                self.stats['확인 못 한 인용'] += 1
                self._failed(rule, e)
                self._unres(rule, c.art, c.name, unit_label(c.jo, c.unit), str(e)[:80])
                continue
            if f:
                out.append(f)
        out += self._org_names(rule)
        for f in out:
            f.rule, f.org, f.rule_seq = rule.name, rule.org, rule.seq
        return _dedup(_merge_orgs(out))

    def _failed(self, rule, e):
        """Something could not be fetched: a place that does not show up this time is unread, not settled."""
        self.unread.setdefault((rule.name, rule.seq), str(e)[:80])

    def _unres(self, rule, art, name, at, why):
        self.unresolved.setdefault((rule.name, name), dict(rule=rule.name, art=art, name=name, at=at, why=why))

    def _names(self, rule, cs, names):
        out, done = [], set()
        for art, n, pos, old in names:
            if old or (art, n) in done or squash(n) == squash(rule.name):
                continue
            done.add((art, n))
            if not re.search(r'(법|법률|령|규칙|규정|특례|직제|조례)$', n) or re.search(r'조례$', n):
                self.stats['법령이 아닌 이름(보지 않음)'] += 1
                continue
            try:
                r = self.resolve(n)
            except LawError as e:
                if '멈춤' in str(e):
                    raise
                self._failed(rule, e)
                self._unres(rule, art, n, '', str(e)[:80])
                continue
            t = strip_tags(rule.arts[art]['text'])
            if r['state'] == 'unknown':
                self._unres(rule, art, n, '', '법령 목록에서 찾지 못함(훈령·예규·고시이거나 이름이 다를 수 있음)')
                continue
            if r['state'] in ('renamed', 'gone') and re.search(r'(구|종전의?|옛)\s*$', t[:pos]) or re.match(r'[^」]*」?\s*(폐지\s*법률|\(폐지)', t[pos + len(n):pos + len(n) + 14]):
                self.stats['옛 법령을 일부러 적은 문장(알리지 않음)'] += 1
                continue
            if r['state'] in ('renamed', 'gone', 'near'):
                kind = {'renamed': '법령 이름이 바뀜', 'gone': '폐지된 법령', 'near': '법령 이름 표기가 다름'}[r['state']]
                # Ask by today's name: a lookup by the old name can answer with the decree
                v = (self.law.versions(r['name']) or self.law.versions(n)) if r['state'] != 'gone' else None
                out.append(Finding('', '', art, kind, '규칙', '보통' if r['state'] == 'near' else '높음', r['name'], '', r['ev'],
                                   f'「{r["name"]}」' if r['state'] != 'gone' else '', sentence(t, pos, pos + len(n) + 2), r['ev'],
                                   v['cur']['ef'] if v else r.get('date', ''), _url(v['cur']) if v else '', extra=dict(cited=n)))
        return out

    def _cite(self, rule, c):
        r = self.resolve(c.name)
        if r['state'] in ('unknown', 'gone'):
            self.stats['확인 못 한 인용'] += r['state'] == 'unknown'
            if r['state'] == 'unknown':
                self._unres(rule, c.art, c.name, unit_label(c.jo, c.unit), '법령 목록에서 찾지 못함')
            return None
        law = r['name']
        v = self.law.versions(law) or self.law.versions(c.name)
        self._settle(law, v['cur'], c.jo)
        cur = self.law.text(v['cur'])
        self.stats['현행 법령과 맞춰 본 인용'] += 1
        rt = strip_tags(rule.arts[c.art]['text'])
        q = sentence(rt, c.pos, c.end)
        at = unit_label(c.jo, c.unit)
        guess = c.how == '추정'

        def mk(kind, why, now='', lq='', sure='높음', group='규칙', **ex):
            if guess and group == '규칙':
                sure = '보통'
                why += ' 내규에 약칭 풀이가 없어 제1조에 적힌 법령으로 보았습니다.'
            return Finding('', '', c.art, kind, group, sure if group == '규칙' else '담당자 확인 필요', law, at, why, now, q, lq,
                           v['cur']['ef'], _url(v['cur']), extra=dict(how=c.how, since=D, **ex))

        a = cur.get(c.jo)
        D = ''
        empty = a is not None and not a['deleted'] and len(squash(re.sub(r'\[[^\]]*\]', '', body_of(a['text'])))) < 5
        problem = a is None or a['deleted'] or empty
        uc = units(a['text']) if a and not problem else {}
        miss = not problem and c.unit != WHOLE and not _has(uc, c.unit)
        D = rule.since(rule.arts[c.art]['text'], c.pos, c.end)
        ov = self.law.at(law, D) if D else None
        slip = re.match(r'(\d{1,2})(?!\d|\s*[조항호목년월일.])', rt[c.end:])
        if slip and c.unit == WHOLE and f'{c.jo}의{slip.group(1)}' in cur:
            to = f'{c.jo}의{slip.group(1)}'
            return mk('조 번호 표기가 다름', f'내규에는 「{unit_label(c.jo)}{slip.group(1)}」로 적혀 있습니다. 현행 법령의 {unit_label(to)}({cur[to]["title"]})를 가리킨 것으로 보입니다.', unit_label(to), cut(cur[to]['text']), '보통')

        # Nothing changed since the wording was written, and the target exists: done.
        if not problem and not miss and (not ov or (ov['mst'], ov['ef']) == (v['cur']['mst'], v['cur']['ef'])):
            return self._title(c, a, cur, mk)
        try:
            if ov:
                self._settle(law, ov, c.jo)
            old = self.law.text(ov) if ov else {}
        except LawError:
            old, ov = {}, None
        o = old.get(c.jo)
        if o and (o['deleted'] or len(squash(body_of(o['text']))) < 5):
            o = None
        if problem or miss:
            self._settle_all(law, v['cur'])  # the content may have gone to any other 조
        bridging = self._bridge(v, D, c, cur) if ov else False
        lim = '보통' if bridging else '높음'
        was = f'이 문구가 들어온 때({ymd(D)})' if D else ''

        if problem:
            to = self._moved(c.jo, a, o, cur, D)
            if to:
                n, tl = cur[to], self._inner(o, c.unit, cur[to], to)
                return mk('옮겨 간 조문', f'{at}에 있던 내용이 지금은 {tl}({n["title"]})에 있습니다.', tl, cut(n['text']), lim)
            fv, ft = self.law.future(law)
            if c.jo in ft and not ft[c.jo]['deleted'] and not o:
                self.stats['시행 예정 조문을 가리킴(알리지 않음)'] += 1
                return None
            if a is not None and a['deleted']:
                return mk('삭제된 조문', f'{josa(unit_label(c.jo), "은", "는")} 현행 법령에서 삭제되어 있습니다.', '', cut(a['text']))
            last = [k for k in cur if '의' not in k]
            near = [f'{unit_label(k)}({x["title"]})' for k, x in cur.items() if k.split('의')[0] == c.jo.split('의')[0]][:5]
            lq = f'현행 「{law}」에 {josa(unit_label(c.jo), "이", "가")} 없습니다. ' + (f'같은 번호대: {", ".join(near)}. ' if near else '') + f'마지막 조: {unit_label(last[-1]) if last else ""}'
            return mk('없는 조문', f'현행 법령에 {josa(unit_label(c.jo), "이", "가")} 없습니다.' + (f' {was}에는 있었습니다({o["title"]}).' if o else ''), '', lq)

        if o:  # both sides have the article: is it still the same article?
            same_title = squash(o['title']) and squash(o['title']) == squash(a['title'])
            s = sim(body_of(o['text']), body_of(a['text']))
            if s < 0.5 and not same_title:
                self._settle_all(law, v['cur'])
                if self._fits_now(q, o, a):
                    self.stats['지금 조문 제목과 내규 문구가 맞음(알리지 않음)'] += 1
                    return self._title(c, a, cur, mk)
                to = self._moved(c.jo, a, o, cur, D)
                if to and to != c.jo:
                    n, tl = cur[to], self._inner(o, c.unit, cur[to], to)
                    return mk('옮겨 간 조문', f'{was}에 {josa(unit_label(c.jo), "은", "는")} 「{o["title"]}」이었는데, 그 내용은 지금 {tl}에 있고 현행 {josa(unit_label(c.jo), "은", "는")} 「{a["title"]}」입니다.', tl, cut(a['text'], 160) + '\n―\n' + cut(n['text'], 160), lim)
                if s < 0.3:
                    return mk('내용이 달라졌을 수 있음', f'{was}에 {josa(unit_label(c.jo), "은", "는")} 「{o["title"]}」이었고 지금은 「{a["title"]}」입니다. 같은 내용이 옮겨 간 곳은 찾지 못했습니다.', '', cut(a['text']), group='판단', old=cut(o['text'], 600))
        if c.unit == WHOLE:
            return self._title(c, a, cur, mk)

        uo = units(o['text']) if o else {}
        lab = '항' if c.unit[0] and not c.unit[1] else ('호' if not c.unit[2] else '목')
        ot = uo.get(c.unit) or uo.get(_alt(uo, c.unit) or ('?',))
        if o and o.get('page') and ov['pub'] <= D:  # the rule may have been written for a part that was promulgated but not yet in force
            up = units(o['page'])
            pt = up.get(c.unit) or up.get(_alt(up, c.unit) or ('?',))
            if pt and _meant(q, ot or '', pt):
                ot, was = pt, f'{was}에 이미 공포되어 있던 글'
        if miss:
            if ot and len(squash(ot)) >= 12:
                to, s2 = _best(ot, uc, c.unit)
                if s2 >= 0.7:
                    return mk('옮겨 간 항·호·목', f'{was}의 {at} 내용이 지금은 {unit_label(c.jo, to)}에 있습니다.', unit_label(c.jo, to), cut(uc[to]), lim)
            fv, ft = self.law.future(law)
            if not ot and c.jo in ft and _has(units(ft[c.jo]['text']), c.unit):
                self.stats['시행 예정 조문을 가리킴(알리지 않음)'] += 1
                return None
            return mk('없는 항·호·목', f'현행 {unit_label(c.jo)}에 ' + josa(at[len(unit_label(c.jo)):], '이', '가') + ' 없습니다.' + (f' {was}에는 있었습니다.' if ot else ''), '', cut(a['text']), '높음' if ot else '보통')
        nk = c.unit if c.unit in uc else _alt(uc, c.unit)
        nt = uc.get(nk, '')
        if re.match(r'\s*삭\s*제', nt):
            if ot and not re.match(r'\s*삭\s*제', ot) and len(squash(ot)) >= 12:
                to, s2 = _best(ot, uc, c.unit)
                if s2 >= 0.7:
                    return mk('옮겨 간 항·호·목', f'{was}의 {at} 내용이 지금은 {unit_label(c.jo, to)}에 있습니다.', unit_label(c.jo, to), cut(uc[to]), lim)
            return mk('삭제된 항·호·목', f'{josa(at, "은", "는")} 현행 법령에서 삭제되어 있습니다.', '', cut(a['text']))
        if ot and len(squash(ot)) >= 12 and not re.match(r'\s*삭\s*제', ot):
            s = sim(ot, nt)
            if s < 0.55:
                to, s2 = _best(ot, uc, c.unit)
                if s2 >= 0.7 and s2 - s >= 0.3 and _nearer(rt[c.end:c.end + 45], nt, uc[to]):
                    self.stats['지금 항·호 글과 내규 문구가 맞음(알리지 않음)'] += 1
                    return None
                if s2 >= 0.7 and s2 - s >= 0.3:
                    return mk('옮겨 간 항·호·목', f'{was}의 {at} 내용이 지금은 {unit_label(c.jo, to)}에 있고, 현행 {josa(at, "은", "는")} 다른 내용입니다.', unit_label(c.jo, to), f'[현행 {at}] {cut(nt, 160)}\n[{unit_label(c.jo, to)}] {cut(uc[to], 160)}', lim)
                if s < 0.3:
                    return mk('내용이 달라졌을 수 있음', f'{was}의 {josa(at, "과", "와")} 지금의 {josa(at, "은", "는")} 글이 많이 다릅니다.', '', cut(nt), group='판단', old=cut(ot, 600))
        return self._title(c, a, cur, mk)

    def _settle(self, law, ver, jo):
        """An act may take effect in parts, and its page prints the later parts from the first day: use that day's own text."""
        if self.law.settle(law, ver, jo):
            self.stats['나뉘어 시행되는 법이라 그날 글을 따로 받은 조문'] += 1

    def _settle_all(self, law, ver):
        for d in self.law.ahead_days(law, ver):
            for jo in sorted(self.law.day_list(law, d) or ()):
                self._settle(law, ver, jo)

    def _title(self, c, a, cur, mk):
        """The rule wrote a title beside the number, e.g. 제38조(인건비 기준); compare it with current titles."""
        if not c.title or squash(c.title) == squash(a['title']) or not a['title']:
            return None
        hit = [k for k, x in cur.items() if squash(x['title']) == squash(c.title)]
        if len(hit) == 1 and hit[0] != c.jo:
            return mk('옮겨 간 조문', f'내규가 적은 제목 「{c.title}」은 지금 {unit_label(hit[0])}의 제목이고, {unit_label(c.jo)}의 제목은 「{a["title"]}」입니다.', unit_label(hit[0]), cut(a['text'], 160) + '\n―\n' + cut(cur[hit[0]]['text'], 160))
        return None

    def _moved(self, jo, a, o, cur, D):
        """Current home of the old article `jo`, or None."""
        cand = None
        for fr, to, d in (a or {}).get('moved', []):
            if fr in ('', jo) and to in cur and to != jo and (not D or not d or d > D or (o and not is_same(o, a))):
                cand = to
        if o:
            sc = sorted(((sim(body_of(o['text']), body_of(x['text'])) + (0.15 if squash(x['title']) == squash(o['title']) and o['title'] else 0), k) for k, x in cur.items() if k != jo and not x['deleted']), reverse=True)
            sn = next((s for s, k in sc if k == cand), 0) if cand else 0
            if sn >= 0.35 and sc[0][0] - sn < 0.1:  # a move note is only a hint: articles may have moved more than once
                return cand
            if sc and sc[0][0] >= 0.7 and (len(sc) < 2 or sc[0][0] - sc[1][0] >= 0.05):
                return sc[0][1]
            return None
        return cand

    @staticmethod
    def _fits_now(q, o, a):
        """The rule's sentence speaks of today's article title, not of the old one."""
        k = lambda t: re.sub(r'(의|등|및)$', '', squash(re.sub(r'(의 (구성|설치|수립|운영|작성|지정|신고).*|\s*등)$', '', t)))
        new, old, s = k(a['title']), k(o['title']), squash(q)
        return len(new) >= 4 and new in s and not (len(old) >= 2 and old in s and old not in new)

    @staticmethod
    def _inner(o, unit, n, to):
        if o and unit != WHOLE:
            t = units(o['text']).get(unit)
            if t and len(squash(t)) >= 12:
                k, s = _best(t, units(n['text']), ('?', unit[1] and '?', unit[2] and '?'))
                if s >= 0.7:
                    return unit_label(to, k)
        return unit_label(to)

    def _bridge(self, v, D, c, cur):
        """True if a version already promulgated by D but effective later equals today's article."""
        for x in v['vers']:
            if x['pub'] and x['pub'] <= D < x['ef']:
                try:
                    t = self.law.text(x)
                except LawError:
                    continue
                if c.jo in t and c.jo in cur and sim(t[c.jo]['text'], cur[c.jo]['text']) > 0.9:
                    return True
        return False

    # --- agency names --------------------------------------------------------
    def _load_orgs(self):
        """Keep a rename only if today's statute text really has the new name (and 정부조직법 lacks the old one)."""
        self.orgs = []
        go = self.law.versions('정부조직법')
        gt = '\n'.join(x['text'] for x in self.law.text(go['cur']).values())
        for r in ORGS:
            try:
                v = self.law.versions(r['basis'])
                L = self.law.text(v['cur'])
            except (LawError, TypeError) as e:
                self.org_error = f'기관 이름표의 {r["basis"]}: {e}'[:80]
                continue
            hit = []
            for n in r['new']:
                pats = [r'(?m)^\s*\d+\.\s*' + n + r'\s*$', r'(?m)^[^\n]*\(' + n + r'\)[^\n]*', r'[^\n]*(?<![가-힣])' + n + r'[을를][^\n]*둔다[^\n]*', r'[^\n]*(?<![가-힣])' + n + r'[^\n]*']
                m = next(((k, m.group(0).strip()) for p in pats for k, x in L.items() for m in [re.search(p, x['text'])] if m), None)
                if m:
                    hit.append((n, *m))
            if len(hit) == len(r['new']) and not re.search(r'(?<![가-힣])' + r['old'] + r'(?![가-힣]*문)', gt):
                self.orgs.append(dict(r, law=v['name'], cur=v['cur'], hit=hit))
            else:
                self.log(f'기관 이름표에서 뺌(현행 법령으로 확인 안 됨): {r["old"]}')

    def _org_names(self, rule):
        if self.orgs is None:
            self._load_orgs()
        if self.org_error:
            self._failed(rule, self.org_error)
        out = []
        for art, a in rule.arts.items():
            t = strip_tags(a['text'])
            hide = [(m.start(), m.end()) for m in re.finditer(r'[「｢『][^」｣』]*[」｣』]', t)]
            for r in self.orgs:
                for m in re.finditer(('' if r.get('prefix') else r'(?<![가-힣])') + r['old'] + r'(?=(장관|차관|청장|장|차장)?(소속|및|또는|과|와|이|가|은|는|을|를|의|에|에서|에게|으로|로|등|훈령|예규|고시|공고|령|부령)?(?![가-힣])|(장관|청장|장)[이가은는을를의에과와])', t):
                    if any(x <= m.start() < y for x, y in hide):
                        continue
                    aft, bef = t[m.end():m.end() + 14], t[max(0, m.start() - 12):m.start()]
                    if re.match(r'\s*(?:장관)?\s*(?:훈령|예규|고시|공고|령|부령|지침)', aft) or re.search(r'(?:구|종전의?|옛|\(구\)|前|전)\s*[(（]?\s*$', bef) or re.match(r'\s*[(（]\s*(?:현|現)', aft):
                        continue
                    n = '·'.join(r['new'])
                    q = '\n'.join(f'제{k.replace("의", "조의") if "의" in k else k + "조"}: {cut(x, 120)}' for _, k, x in r['hit'])
                    why = f'‘{r["old"]}’{"이라는" if (ord(r["old"][-1]) - 44032) % 28 else "라는"} 이름은 현행 「{r["law"]}」에 없고, 지금 이름은 {n}입니다.' + (' 맡은 일에 따라 나뉘었으므로 어느 기관인지 골라야 합니다.' if r.get('split') else '') + (' ' + r['note'] + '.' if r.get('note') else '') + ' 이름만 맞춰 본 것이니, 그 일을 지금도 이 기관이 맡는지는 관련 조문에서 확인해 주십시오.'
                    out.append(Finding('', '', art, '기관 이름이 바뀜', '규칙', '높음', r['law'], unit_label(r['hit'][0][1]), why, n,
                                       sentence(t, m.start(), m.end()), q, r['cur']['ef'], _url(r['cur']), extra=dict(cited=r['old'])))
                    break
        return out


def _merge_orgs(fs):
    """One entry per old agency name and rule; the articles are listed in it."""
    out, first = [], {}
    for f in fs:
        k = f.extra.get('cited') if f.kind == '기관 이름이 바뀜' else None
        if k is None or k not in first:
            out.append(f)
            if k is not None:
                first[k] = f
                f.extra['arts'] = [f.art]
        else:
            first[k].extra['arts'].append(f.art)
    for f in first.values():
        a = [unit_label(x) for x in f.extra['arts']]
        if len(a) > 1:
            f.why += f' 이 내규의 {len(a)}개 조에 나옵니다: {", ".join(a)}.'
    return out


def is_same(o, a):
    return squash(o['title']) == squash(a['title']) or sim(body_of(o['text']), body_of(a['text'])) >= 0.5


def _alt(u, k):
    """Same 호·목 under some 항, when the rule left the 항 out (or wrote 제1항 for an undivided article)."""
    h, o, m = k
    if not h and o:
        for x in u:
            if x[1] == o and x[2] == m:
                return x
    if h == '1' and not any(x[0] for x in u):
        return ('', o, m) if ('', o, m) in u else None
    return None


def _has(u, k):
    if k in u:
        return True
    if k[0] == '1' and k[1] == '' and not any(x[0] or x[1] for x in u):
        return True  # undivided article cited as 제1항
    return _alt(u, k) is not None and not (k[0] == '1' and k[1] == '')


def _best(text, uc, k):
    lv = 1 if not k[1] else (2 if not k[2] else 3)
    c = [(sim(text, t), x) for x, t in uc.items() if x != k and x != WHOLE and (1 if not x[1] else (2 if not x[2] else 3)) == lv]
    return max(c, key=lambda z: z[0])[::-1] if c else (WHOLE, 0)


def _url(ver):
    return f'https://www.law.go.kr/LSW/lsInfoP.do?lsiSeq={ver["mst"]}&efYd={ver["ef"]}'


def _dedup(fs):
    seen, out = set(), []
    for f in fs:
        k = (f.rule, f.art, f.kind, f.law, f.law_at, f.extra.get('cited', ''))
        if k not in seen:
            seen.add(k)
            out.append(f)
    return out


def _nonum(t):
    return re.sub(r'제\d+[조항호](?:의\d+)?', '', squash(t))


def _meant(q, then, coming):
    """The rule's sentence shares more words with the text that was about to take effect than with the text of that day."""
    s, a, b = grams(_nonum(q)), grams(_nonum(then)), grams(_nonum(coming))
    return len(s & (b - a)) > len(s & (a - b))


def _nearer(after, now, to):
    """The words right after the citation already match the current text at that number, and hardly the text that moved away."""
    if not re.match(r'\s*(의|에|에서|에\s*따[라른]|에\s*의)', after):  # "제3항 및 제4항…": the words belong to several numbers
        return False
    s, a, b = grams(_nonum(re.split(r'[.\n]', after)[0])), grams(_nonum(now)), grams(_nonum(to))
    return len(s & (a - b)) >= 4 and len(s & (a - b)) >= 3 * max(1, len(s & (b - a)))
