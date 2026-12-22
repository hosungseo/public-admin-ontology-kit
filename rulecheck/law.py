"""Slow, cached, keyless client for the public law.go.kr pages and the official lawmcp endpoint."""
import datetime as dt
import hashlib
import html
import json
import os
import pathlib
import re
import threading
import time
import urllib.error
import urllib.request

from .units import art_key, is_deleted, squash, title_of

BASE = 'https://www.law.go.kr'
FAR = '20991231'  # every date already fixed by a promulgated act


class LawError(RuntimeError):
    pass


class NotFound(LawError):
    pass


def norm(n):
    return re.sub(r'\s+', ' ', re.sub(r'[·・･‧∙]', 'ㆍ', n)).strip()


def base(n):
    return re.sub(r'\s*시행(령|규칙)$', '', n)


class Law:
    """date = 기준일 (YYYYMMDD). Answers that depend on the date are cached under that date."""

    def __init__(self, date=None, cache='cache', seed=None, gap=0.5, offline=False):
        self.date = date or dt.date.today().strftime('%Y%m%d')
        self.dir = pathlib.Path(cache)
        self.dir.mkdir(parents=True, exist_ok=True)
        seed = seed or os.environ.get('RULECHECK_SEED_CACHE')
        self.seed = pathlib.Path(seed) if seed else None  # read-only extra cache for dated page versions
        self.gap, self.offline = gap, offline
        self.lock, self.last = threading.Lock(), 0.0
        self.calls = 0
        self.fails = 0
        self._ver, self._txt, self._soon = {}, {}, {}
        self._settled, self.cut_lists = set(), set()

    # --- transport -------------------------------------------------------
    def _get(self, req):
        if self.offline:
            raise LawError('offline: not in cache')
        if self.fails >= 3:
            raise LawError('법제처 호출이 3번 이어서 실패해 멈춤')
        err = None
        for t in range(3):
            with self.lock:
                w = self.last + self.gap - time.time()
                if w > 0:
                    time.sleep(w)
                self.last = time.time()
                self.calls += 1
            try:
                with urllib.request.urlopen(req, timeout=45) as r:
                    s = r.read().decode('utf8', 'replace')
                self.fails = 0
                return s
            except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
                err = e
                time.sleep(2 * (t + 1))
        self.fails += 1
        raise LawError(str(err))

    def _put(self, f, s):
        tmp = f.with_suffix(f'.tmp{threading.get_ident()}')
        tmp.write_text(s, encoding='utf-8')
        tmp.replace(f)

    def page(self, path, immutable=False):
        url = BASE + '/LSW/' + path
        key = url if immutable else url + '#' + self.date
        f = self.dir / ('page_' + hashlib.sha1(key.encode()).hexdigest() + '.html')
        if f.exists():
            return f.read_text(encoding='utf-8')
        if immutable and self.seed:
            g = self.seed / ('page_' + hashlib.sha1(url.encode()).hexdigest() + '.html')
            if g.exists():
                return g.read_text(encoding='utf-8')
        s = self._get(urllib.request.Request(url, headers={'User-Agent': 'rulecheck/0.1'}))
        self._put(f, s)
        return s

    def call(self, name, **a):
        k = hashlib.sha1((name + json.dumps(a, sort_keys=True, ensure_ascii=False) + '#' + self.date).encode()).hexdigest()
        f = self.dir / f'{name}_{k}.json'
        if f.exists():
            return json.loads(f.read_text(encoding='utf-8'))
        body = json.dumps(dict(jsonrpc='2.0', id=1, method='tools/call', params=dict(name=name, arguments=a))).encode()
        for t in range(3):
            d = json.loads(self._get(urllib.request.Request(BASE + '/lawmcp', body, {
                'Content-Type': 'application/json', 'Accept': 'application/json, text/event-stream'})))
            msg = d.get('error', {}).get('message', '')
            if '법제처 API 오류' not in msg:
                break
            time.sleep(1.5 * (t + 1))
        if msg:
            if '찾지 못했다' not in msg:
                raise LawError(msg[:200])
            o = {'없음': True}
        else:
            txt = d['result']['content'][0]['text']
            try:
                o = json.loads(txt)
            except ValueError:
                raise LawError(txt[:200])
            if '확인 불가' in str(o.get('결과', '')):
                raise LawError('법제처 조회 실패')
        self._put(f, json.dumps(o, ensure_ascii=False))
        return o

    # --- laws --------------------------------------------------------------
    def versions(self, name):
        """dict(name, abbr, asked, vers=[{ef, mst, name}] oldest first (name is today's name unless the list says otherwise), cur) or None when no such law."""
        if name in self._ver:
            return self._ver[name]
        o = self.call('compare_law_versions', law_name=name, from_date='19900101', to_date=self.date, no='1')
        r = None
        if o.get('법령명'):
            rows = []
            s = (o.get('시작_시점') or {}).get('시행본')
            for v in ([s] if s else []) + (o.get('사이에_시행된_개정') or []):
                rows.append(dict(ef=v['ef_yd'], pub=v.get('공포일자', ''), mst=v['mst'], name=norm(v.get('법령명') or o['법령명']), type=v.get('제개정구분', '')))
            e = (o.get('끝_시점') or {}).get('시행본')
            if e:
                cur = dict(ef=e['ef_yd'], pub=e.get('공포일자', ''), mst=e['mst'], name=norm(o['법령명']), type=e.get('제개정구분', ''), no=e.get('공포번호', ''))
                if not rows or rows[-1]['mst'] != cur['mst'] or rows[-1]['ef'] != cur['ef']:
                    rows.append(cur)
                r = dict(name=norm(o['법령명']), abbr=norm(o.get('약칭') or ''), id=o.get('법령ID'), vers=rows, cur=cur, gap=(rows[0]['ef'], rows[1]['ef']) if o.get('사이에_시행된_개정_일부') and s and len(rows) > 1 else ('', rows[0]['ef']) if o.get('사이에_시행된_개정_일부') else None)
        self._ver[name] = r
        return r

    def history_names(self, name):
        """Exact-name rows in the full (historic) law list; evidence that the name was once official."""
        o = self.call('search_law_name', query=name, include_history=True, display=100)
        return [x for x in o.get('결과') or [] if isinstance(x, dict) and squash(x.get('법령명', '')) == squash(name)]

    def at(self, name, date):
        v = self.versions(name)
        if v and v['gap'] and v['gap'][0] <= date < v['gap'][1]:
            # The official list is cut at 50 versions; ask for this one date instead.
            o = self.call('get_law_as_of_date', law_name=name, date=date, no='1')
            w = o.get('적용버전') or {}
            return dict(ef=w['ef_yd'], pub=w.get('공포일자', ''), mst=w['mst'], name=norm(o.get('당시_법령명') or o['법령명']), type=w.get('제개정구분', '')) if w.get('mst') else None
        c = [x for x in v['vers'] if x['ef'] <= date] if v else []
        return c[-1] if c else None

    def text(self, ver):
        """Articles of one law version: {art: {title,text,deleted,moved_to,moved_from}}"""
        k = (ver['mst'], ver['ef'])
        if k not in self._txt:
            self._txt[k] = parse_page(self.page(f'lsInfoR.do?lsiSeq={k[0]}&efYd={k[1]}', immutable=True))
            if not self._txt[k]:
                raise LawError(f'법령 본문을 읽지 못함: {ver["name"]}')
        return self._txt[k]

    def coming(self, name):
        """Versions promulgated by the reference date that take effect after it."""
        if name not in self._soon:
            o = self.call('compare_law_versions', law_name=name, from_date=self.date, to_date=FAR, no='1')
            rows = (o.get('사이에_시행된_개정') or []) + [(o.get('끝_시점') or {}).get('시행본') or {}]
            self._soon[name] = [dict(ef=v['ef_yd'], pub=v.get('공포일자', ''), mst=v['mst'], name=norm(o['법령명']), type=v.get('제개정구분', ''), no=v.get('공포번호', ''))
                                for v in rows if v.get('mst') and v.get('공포일자', '') <= self.date < v['ef_yd']]
            if o.get('사이에_시행된_개정_일부'):
                self.cut_lists.add(name)
        return self._soon[name]

    def later_parts(self, name, ver):
        """Days after ver['ef'] on which further parts of the same act take effect. The page of `ver` prints those parts already."""
        v = self.versions(name)
        return sorted({x['ef'] for x in (v['vers'] if v else []) + self.coming(name) if x['mst'] == ver['mst'] and x['ef'] > ver['ef']})

    def ahead_days(self, name, ver):
        """Days whose changes the page of `ver` may already print: up to the act's last part, other acts in between included."""
        later = self.later_parts(name, ver)
        if not later:
            return []
        return sorted({x['ef'] for x in self.versions(name)['vers'] + self.coming(name) if ver['ef'] < x['ef'] <= later[-1]})

    def day_list(self, name, ef):
        """The 조 that 법제처 lists as changed on that day, or None if it gives no table (some amendments made by another act)."""
        d = self.call('compare_law_versions', law_name=name, date=ef).get('대비')
        if not isinstance(d, dict) or not d:
            return None
        t = ' '.join([str(x.get('조문', '')) for x in d.get('변경조문') or []] + [json.dumps(v, ensure_ascii=False) for k, v in d.items() if '생략' in k or '번호만' in k])
        return {art_key(*x) for x in re.findall(r'제\s*(\d+)\s*조(?:\s*의\s*(\d+))?', t)}

    def settle(self, name, ver, jo):
        """Put one 조 as it stands on ver['ef'] into the shared text of that version. True if it was asked for."""
        k = (ver['mst'], ver['ef'], jo)
        if k in self._settled:
            return False
        later = [self.day_list(name, d) for d in self.ahead_days(name, ver)]
        if not any(js is None or jo in js for js in later):
            return False
        o = self.call('get_law_as_of_date', law_name=name, date=ver['ef'], no=jo)
        self._settled.add(k)
        w = o.get('적용버전') or {}
        if (w.get('mst'), w.get('ef_yd')) != (ver['mst'], ver['ef']):
            return False
        t = self.text(ver)
        if o.get('조문_원문'):
            x = dated(o['조문_원문'])
            p = t.get(jo) or {}
            t[jo] = dict(title=title_of(x), text=x, deleted=is_deleted(x), moved=p.get('moved', []), page=p.get('text', ''))
            return True
        if o.get('결과') == '없음':
            t.pop(jo, None)
        return False

    def future(self, name):
        """Text of the latest promulgated but not yet effective version, if any."""
        o = self.call('get_law_as_of_date', law_name=name, date='20991231')
        v, c = o.get('적용버전') or {}, o.get('현행_시행본') or {}
        if v.get('ef_yd') and v['ef_yd'] > self.date and (v.get('mst'), v.get('ef_yd')) != (c.get('mst'), c.get('ef_yd')):
            x = dict(ef=v['ef_yd'], mst=v['mst'], name=norm(o.get('법령명', name)))
            return x, self.text(x)
        return None, {}

    # --- administrative rules ------------------------------------------------
    def find_rule(self, name):
        o = self.call('search_admin_rules', query=name, display=100)
        rows = [x for x in o.get('행정규칙') or [] if x.get('현행연혁') == '현행']
        hit = [x for x in rows if squash(x['이름']) == squash(name)]
        if not hit:  # 공공기관 규정 are kept in another list, with "(기관) " before the name
            o = self.call('search_institution_rules', query=re.sub(r'^\([^)]*\)\s*', '', name), display=100)
            more = [x for v in o.values() if isinstance(v, list) for x in v if isinstance(x, dict) and x.get('이름') and x.get('현행연혁', '현행') == '현행']
            hit = [x for x in more if squash(name) in (squash(x['이름']), squash(re.sub(r'^\([^)]*\)\s*', '', x['이름'])))]
            for x in more:
                x['일련번호'] = 'P' + str(x['일련번호'])
            rows += more
        return hit, rows

    # 'P' + number = 공공기관 규정, number alone = 행정규칙. The two lists number independently and do overlap.
    @staticmethod
    def rule_page(kind, seq):
        return f'schlPubRul{kind}.do?schlPubRulSeq={seq[1:]}' if seq.startswith('P') else f'admRul{kind}.do?admRulSeq={seq}'

    def rule_history(self, seq):
        """Newest first: [{seq,name,eff,date}]"""
        s = self.page(self.rule_page('HstListR', seq))
        out = []
        for m in re.finditer(r"ViewHst\('[YN]','(\d+)'[^>]*?>\s*\d+\.\s*(.*?)<br.*?\[시행 ([\d. ]+)\]\s*\[(.*?)\]", s, re.S):
            d = re.findall(r'\d+', m.group(3))[:3]
            out.append(dict(seq='P' * seq.startswith('P') + m.group(1), name=html.unescape(m.group(2)).strip(), eff='%04d%02d%02d' % tuple(map(int, d))))
        return out

    def rule_text(self, seq):
        return parse_page(self.page(self.rule_page('InfoR', seq), immutable=True), whole=True)


def circled(n):
    return chr(0x2460 + n - 1) if 1 <= n <= 20 else chr(0x3251 + n - 21) if n <= 35 else f'<{n}>'


def dated(o):
    """Article JSON of the as-of-date lookup -> plain text laid out like the page text."""
    out = [o.get('본문') or '']

    def walk(x):
        for a in ('항', '호', '목'):
            for y in x.get(a) or []:
                if y.get('내용'):
                    out.append(re.sub(r'^\s*<(\d+)>', lambda m: circled(int(m.group(1))), y['내용']))  # <16> stands for ⑯
                walk(y)
    walk(o)
    return re.sub(r'[ \t]+', ' ', '\n'.join(x.strip() for x in out if x.strip())).replace('"', '“')


def clean(x):
    x = re.sub(r'<br\s*/?>|</p>|</tr>', '\n', x)
    x = html.unescape(re.sub(r'<[^>]+>', '', x))
    return re.sub(r'\s*\n\s*', '\n', re.sub(r'[ \t\r\xa0]+', ' ', x)).strip()


def parse_page(s, whole=False):
    """law.go.kr body page -> articles. whole: a text not divided into 조 becomes one unit '0' (본문)."""
    cut = s.find('부칙 영역')
    b = re.sub(r'<!--.*?-->', '', s[:cut] if cut > 0 else s, flags=re.S)
    p = re.split(r'<a name="J(\d+)(?:-(\d+))?:(\d+)"[^>]*></a>', b)
    out = {}
    for i in range(1, len(p) - 3, 4):
        m = re.search(r'<div class="lawcon">(.*?)</div>', p[i + 3], re.S)
        if not m:
            continue
        t = clean(m.group(1))
        h = re.match(r'제\s*(\d+)\s*조(?:\s*의\s*(\d+))?', t)
        if not h:
            continue
        # Trust the heading: 제13조의3 is anchored J13:3 or J13-3:0 on some pages and J13-0:3 on 행정규칙 pages.
        k = art_key(*h.groups())
        # Notes such as "[종전 제5조의4는 제5조의5로 이동 <2025. 1. 1.>]" live inside the article text.
        a = dict(title=title_of(t), text=t, deleted=is_deleted(t), moved=moves(t))
        if k in out:
            out[k].setdefault('alt', []).append(a)
        else:
            out[k] = a
    if whole and not out:
        t = '\n'.join(clean(x) for x in re.findall(r'<div class="lawcon">(.*?)</div>', b, re.S)).strip()
        if len(t) > 50:
            out['0'] = dict(title='', text=t, deleted=False, moved=[])
    return out


ARTREF = r'제\s*(\d+)\s*조(?:\s*의\s*(\d+))?'


def moves(t):
    """[(from, to, yyyymmdd)] for the old occupant of this article number."""
    r = []
    for m in re.finditer(r'종전\s*' + ARTREF + r'[은는]\s*' + ARTREF + r'(?:으)?로\s*이동\s*<\s*([\d. ]+)>', t):
        d = [int(x) for x in re.findall(r'\d+', m.group(5))[:3]]
        r.append((art_key(m.group(1), m.group(2)), art_key(m.group(3), m.group(4)), '%04d%02d%02d' % tuple(d) if len(d) == 3 else ''))
    m = re.match(r'\s*제\s*\d+\s*조(?:\s*의\s*\d+)?\s*\[?\s*' + ARTREF + r'(?:으)?로\s*이동\s*<\s*([\d. ]+)>', t)
    if m:
        d = [int(x) for x in re.findall(r'\d+', m.group(3))[:3]]
        r.append(('', art_key(m.group(1), m.group(2)), '%04d%02d%02d' % tuple(d) if len(d) == 3 else ''))
    return r
