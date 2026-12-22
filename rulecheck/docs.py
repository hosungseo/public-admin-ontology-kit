"""Read internal rules from files, or from law.go.kr by name."""
import pathlib
import re
import shutil
import subprocess
import unicodedata
import xml.etree.ElementTree as ET
import zipfile

from .check import ORGS, Rule
from .units import squash, split_articles

EXT = ('.hwpx', '.docx', '.txt', '.md', '.pdf')
MAX = 60_000_000
NAME_START = re.compile(r'(?:' + '|'.join(o['old'] for o in ORGS) + r'|「|(?:법|영|규칙|같은\s*법|시행령|시행규칙)\s+제\s*\d|제\s*\d+\s*조)')


class ReadError(RuntimeError):
    pass


def _local(t):
    return t.rsplit('}', 1)[-1]


def _xml(z, n):
    if z.getinfo(n).file_size > MAX:
        raise ReadError('파일 안의 글이 너무 큼')
    b = z.read(n)
    if b'<!DOCTYPE' in b[:2000]:
        raise ReadError('지원하지 않는 XML')
    return ET.fromstring(b)


def _paras(root, ptag, ttag, breaks):
    """Paragraph texts in document order. Table cells come out as their own lines."""
    out = []

    def walk(e, buf):
        for c in e:
            t = _local(c.tag)
            if t == ptag:
                b = []
                walk(c, b)
                out_line(b)
            elif t == ttag:
                buf.append(''.join(c.itertext()))
            elif t in breaks:
                buf.append(breaks[t])
            elif t in ('delText', 'instrText', 'footNote', 'endNote'):
                continue
            elif t == 'tbl':
                if buf:
                    out_line(buf)
                    buf.clear()
                walk(c, buf)
            else:
                walk(c, buf)

    def out_line(b):
        s = ''.join(b)
        if s.strip():
            out.extend(s.split('\n'))
    walk(root, [])
    return out


def read_text(p):
    p = pathlib.Path(p)
    x = p.suffix.lower()
    try:
        if x == '.hwpx':
            with zipfile.ZipFile(p) as z:
                ns = sorted((n for n in z.namelist() if re.search(r'section\d+\.xml$', n)), key=lambda n: int(re.search(r'(\d+)\.xml$', n).group(1)))
                if not ns:
                    raise ReadError('본문을 찾지 못함')
                t = '\n'.join('\n'.join(_paras(_xml(z, n), 'p', 't', {'lineBreak': '\n', 'tab': ' '})) for n in ns)
        elif x == '.docx':
            with zipfile.ZipFile(p) as z:
                t = '\n'.join(_paras(_xml(z, 'word/document.xml'), 'p', 't', {'br': '\n', 'tab': ' '}))
        elif x == '.pdf':
            if not shutil.which('pdftotext'):
                raise ReadError('PDF를 읽으려면 pdftotext(poppler)가 필요함')
            r = subprocess.run(['pdftotext', '-enc', 'UTF-8', '-nopgbrk', '--', str(p.resolve()), '-'], capture_output=True, timeout=120)
            t = _unwrap(r.stdout.decode('utf8', 'replace'))
            if len(re.findall(r'[가-힣]', t)) < 50:
                raise ReadError('글자가 없는 PDF(스캔본으로 보임)')
        elif x in ('.txt', '.md'):
            b = p.read_bytes()
            for enc in ('utf-8-sig', 'cp949', 'utf-16'):
                try:
                    t = b.decode(enc)
                    break
                except UnicodeDecodeError:
                    continue
            else:
                raise ReadError('글자 코드를 알 수 없음')
            if x == '.md':
                t = re.sub(r'(?m)^\s*(?:#{1,6}|>|[-*+](?=\s))\s*', '', t)
                t = re.sub(r'\*\*|__|`|\\(?=[.\[\]()<>])', '', t)
        else:
            raise ReadError('지원하지 않는 형식')
    except (zipfile.BadZipFile, KeyError, ET.ParseError) as e:
        raise ReadError(f'파일을 열지 못함: {type(e).__name__}')
    return unicodedata.normalize('NFC', t)


def _unwrap(t):
    """PDF lines break mid-sentence; join them unless a new unit starts."""
    out = []
    for l in t.split('\n'):
        l = l.strip()
        if not l or re.fullmatch(r'[-–\s\d/]+', l):
            continue
        new = re.match(r'(제\s*\d+\s*조(?:\s*의\s*\d+)?\s*[(（\[【①]|제\s*\d+\s*[장절]|[①-⑳]|\d{1,2}\s*\.\s|[가-하]\s*\.\s|부\s*칙|\[?별[표지]|<)', l)
        if out and not new and not re.search(r'(다\.|[>\])])$', out[-1]):
            # The PDF does not say whether a line end was a space; add one where a name we look for would start.
            out[-1] += (' ' if re.search(r'[.,」)]$', out[-1]) or NAME_START.match(l) else '') + l
        else:
            out.append(l)
    return '\n'.join(out)


def guess_date(text, tail):
    """Latest date in the 부칙 or revision marks: the wording is at least this old or older."""
    ds = []
    for m in re.finditer(r'((?:19|20)\d{2})\s*[.년]\s*(\d{1,2})\s*[.월]\s*(\d{1,2})', text[:600] + '\n' + tail):
        y, a, b = map(int, m.groups())
        if 1 <= a <= 12 and 1 <= b <= 31:
            ds.append('%04d%02d%02d' % (y, a, b))
    return max(ds) if ds else ''


def from_file(p, today, date=None):
    p = pathlib.Path(p)
    t = read_text(p)
    arts, tail = split_articles(t)
    if not arts:
        head = t[:len(t) - len(tail)] if tail else t
        if len(re.findall(r'[가-힣]', head)) < 50:
            raise ReadError('읽을 글이 거의 없음')
        arts = {'0': dict(title='', text=head.strip())}  # not divided into 조
    d = date or guess_date(t.split('제1조')[0], tail)
    if d > today:
        d = today
    return Rule(unicodedata.normalize('NFC', p.stem), arts, date=d, tail=tail)


def history(law, seq, limit=12):
    """(date, squashed text) newest first, for wording-age lookups."""
    for h in law.rule_history(seq)[:limit]:
        a = law.rule_text(h['seq'])
        if not a:
            return
        yield h['eff'], squash('\n'.join(x['text'] for x in a.values()))


def from_law(law, name=None, seq=None, org=''):
    if not seq:
        hit, near = law.find_rule(name)
        if not hit:
            raise ReadError('법제처에서 같은 이름의 현행 행정규칙·공공기관 규정을 찾지 못함' + (': 비슷한 이름 ' + ', '.join(x['이름'] for x in near[:5]) if near else ''))
        if len(hit) > 1:
            raise ReadError('같은 이름이 여러 개: ' + ', '.join(f'{x["이름"]}({x["소관"]}, {x["일련번호"]})' for x in hit[:8]) + ' → --seq 로 고르세요')
        seq, org, name = hit[0]['일련번호'], hit[0].get('소관', ''), hit[0]['이름']
    arts = law.rule_text(seq)
    if not arts:
        raise ReadError('본문이 없음(첨부 파일로만 올라온 규칙일 수 있음)')
    hs = law.rule_history(seq)
    me = next((h for h in hs if h['seq'] == seq), None)
    return Rule(name or (me or {}).get('name', seq), arts, org=org, date=(me or {}).get('eff', ''), seq=seq,
                url='https://www.law.go.kr/LSW/' + law.rule_page('InfoP', seq), history=history(law, seq))
